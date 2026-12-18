"""MIS-02 tests: native dashboards, `AI Operations KPIs` and `AI Staffing Suggestion`.

Each test maps to an item of the closed acceptance list in document 12 §3 "MIS-02 closed
acceptance list (OC-19)" (ids in the test docstrings). Expected values are literals taken from that
list and document 13, not production constants.

Isolation: same contract as ``test_api.TestAICallCenter`` - ``Database.commit`` is patched to a
no-op and every test is rolled back, so the synthetic fixture rows (AI Session, AI Operation,
AI Action Log, TP Call Log when installed, Appointment, HD Ticket, test users) are never committed and
the WF-02 residue check stays at zero. Fixture rows are dated in January 2001 so no other site data
falls in the range. The protected rows (AI Session, AI Operation, AI Action Log) are written inside
``boundary.trusted_write()``, the only way main's controllers accept a write.

Clocks (P8): ``AI Session`` columns are naive UTC; every other source is naive site-local. Fixture
helpers ``_at`` (site clock) and ``_utc`` (UTC clock) build the stored values; expected figures are
literals that do not depend on the CI site's system timezone.
"""

from __future__ import annotations

import datetime
import json
import os
from unittest.mock import patch

import frappe
from frappe.desk.query_report import run as run_report
from frappe.modules.import_file import import_file_by_path
from frappe.tests.utils import FrappeTestCase
from frappe.utils import now_datetime

from ai_call_center import boundary, mis, seeding
from ai_call_center.ai_call_center.report.ai_operations_kpis import ai_operations_kpis
from ai_call_center.ai_call_center.report.ai_staffing_suggestion import ai_staffing_suggestion
from ai_call_center.tests.support import reset_ai_request_state

KPIS = "AI Operations KPIs"
STAFFING = "AI Staffing Suggestion"
MANAGER = "AI Operations Manager"
REPORT_ROLES = {"System Manager", "AI Operations Manager"}
CARDS = {
	"AI Operations Committed": ("AI Operation", [["AI Operation", "status", "=", "committed"]]),
	"AI Operations Pending or Unknown": (
		"AI Operation",
		[["AI Operation", "status", "in", ["pending", "unknown"]]],
	),
	"Open HD Tickets": ("HD Ticket", [["HD Ticket", "status_category", "in", ["Open", "Paused"]]]),
}
CHARTS = {"AI Activity per Day": "day", "AI Activity per Week": "week"}
DASHBOARD = "AI Operations"

# P8 least privilege: the manager role reads only what the MIS reports read (`kind`, `status`, and
# `creation`/`modified`/`name`); every other row-level field is permlevel 1 (System Manager only).
HIDDEN_OPERATION_FIELDS = {
	"principal_id",
	"request_type",  # S1-9: escalation request metadata, not read by any MIS report
	"session_id",
	"idempotency_key",
	"identity_key",
	"request_fingerprint",
	"target_name",
	"external_ref",
	"result_redacted",
	"last_error",
	"correlation_id",
	"events",
}
HIDDEN_ACTION_LOG_FIELDS = {"actor", "target_name", "reason", "allowed_diff", "details", "correlation_id"}
HIDDEN_FIELDS = {"AI Operation": HIDDEN_OPERATION_FIELDS, "AI Action Log": HIDDEN_ACTION_LOG_FIELDS}
# The child DocType is listable on its own (`frappe.get_list("AI Operation Event", parent_doctype=...)`
# checks only the parent's read permission and filters child fields by the child fields' own permlevels
# against the parent's levels), so every data field of the child is permlevel 1 as well.
HIDDEN_EVENT_FIELDS = {
	"event_id",
	"event_type",
	"schema_version",
	"occurred_at",
	"correlation_id",
	"entity_type",
	"entity_id",
	"metadata",
	"delivery_status",
}

MONDAY = datetime.date(2001, 1, 8)  # fixture window [2001-01-08, 2001-01-15)
NEXT_MONDAY = datetime.date(2001, 1, 15)
SESSION_RANGE = {"from_date": "2001-01-08", "to_date": "2001-01-15", "grouping": "total"}

# S3-15 (scripts/acceptance/acc_dss_history_seed.py EXPECTED_DEFAULT): the DSS history seed fixture.
S3_15_EXPECTED = (
	("Monday", 4, 4, 144, 36.0, 20.0, 0.5, 360.0, 1),
	("Tuesday", 4, 4, 160, 40.0, 15.0, 0.75, 450.0, 2),
	("Wednesday", 4, 2, 48, 12.0, 30.0, 0.5, 180.0, 1),
	("Thursday", 4, 1, 30, None, None, None, None, None),
	("Friday", 4, 4, 360, 90.0, 12.0, 0.5, 540.0, 2),
	("Saturday", 4, 4, 40, None, None, None, None, None),
	("Sunday", 4, 0, 0, None, None, None, None, None),
)


def _unique(prefix: str) -> str:
	return f"{prefix}-{frappe.generate_hash(length=10)}"


def _make_user(prefix: str, roles: list[str]) -> str:
	user = frappe.get_doc(
		{
			"doctype": "User",
			"email": f"{_unique(prefix)}@example.test",
			"first_name": "MIS",
			"last_name": "Test",
			"send_welcome_email": 0,
		}
	)
	for role in roles:
		user.append("roles", {"role": role})
	return user.insert(ignore_permissions=True).name


def _at(day: datetime.date, hour: int = 10, minute: int = 0) -> datetime.datetime:
	"""Naive system-timezone datetime of ``day hour:minute`` in America/Jamaica."""
	return mis.to_system_naive(day) + datetime.timedelta(hours=hour, minutes=minute)


def _utc(day: datetime.date, hour: int = 10, minute: int = 0, second: int = 0) -> datetime.datetime:
	"""Naive UTC datetime of ``day hour:minute:second`` counted from America/Jamaica midnight."""
	return mis.to_utc_naive(day) + datetime.timedelta(hours=hour, minutes=minute, seconds=second)


def _move(doctype: str, name: str, fieldname: str, value: datetime.datetime) -> None:
	frappe.db.set_value(doctype, name, fieldname, value, update_modified=False)


def _total(rows: list[dict], key: str) -> dict:
	matches = [r for r in rows if r["period"] == "Total" and r["metric_key"] == key]
	assert len(matches) == 1, (key, matches)
	return matches[0]


def _period(rows: list[dict], period: str, key: str) -> dict:
	matches = [r for r in rows if r["period"] == period and r["metric_key"] == key]
	assert len(matches) == 1, (period, key, matches)
	return matches[0]


def _free_weekday_slot() -> str:
	start = now_datetime().date()
	for offset in range(1, 14):
		day = start + datetime.timedelta(days=offset)
		if day.weekday() >= 5:
			continue
		for minutes in range(9 * 60, 17 * 60, 30):
			slot = datetime.datetime.combine(day, datetime.time(minutes // 60, minutes % 60))
			value = slot.strftime("%Y-%m-%d %H:%M:%S")
			if not frappe.db.exists("Appointment", {"scheduled_time": value}):
				return value
	raise AssertionError("no free appointment slot in the booking window")


class MISTestCase(FrappeTestCase):
	def setUp(self) -> None:
		frappe.set_user("Administrator")
		reset_ai_request_state()
		# The permission tests run in-process: ``check_permission`` on a protected record (AI Session) stores
		# its denial in ``frappe.local.ai_protected_denial`` and keeps it for the rest of the process.
		self.addCleanup(reset_ai_request_state)
		commit_patch = patch.object(type(frappe.local.db), "commit", lambda *args, **kwargs: None)
		commit_patch.start()
		self.addCleanup(commit_patch.stop)

	def tearDown(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")

	# --- synthetic fixture rows ------------------------------------------------------------------

	@staticmethod
	def _operation(kind: str, status: str, created: datetime.datetime) -> str:
		with boundary.trusted_write():
			doc = frappe.get_doc(
				{
					"doctype": "AI Operation",
					"session_id": _unique("sess"),
					"kind": kind,
					"idempotency_key": _unique("idem"),
					"request_fingerprint": _unique("hash"),
					"status": status,
				}
			).insert(ignore_permissions=True)
		_move("AI Operation", doc.name, "creation", created)
		return doc.name

	@staticmethod
	def _action_log(created: datetime.datetime) -> str:
		with boundary.trusted_write():
			doc = frappe.get_doc(
				{
					"doctype": "AI Action Log",
					"actor": "Administrator",
					"actor_type": "system",
					"action": _unique("mis_fixture"),
					"result_code": "ok",
					"outcome": "success",
				}
			).insert(ignore_permissions=True)
		_move("AI Action Log", doc.name, "creation", created)
		return doc.name

	@staticmethod
	def _sensitive_rows(created: datetime.datetime) -> tuple[str, str]:
		"""One committed booking AI Operation and one AI Action Log row, every protected field filled
		(the contact id / updated values / verified identifiers of a real journal row).

		``AI Operation.target_name`` is a Dynamic Link on ``target_doctype``, so the Contact it names
		is created here (rolled back with the test): the fixture depends neither on a record another
		test left behind nor on test order."""
		contact = frappe.get_doc(
			{"doctype": "Contact", "first_name": _unique("jane"), "last_name": "Roe"}
		).insert(ignore_permissions=True)
		with boundary.trusted_write():
			op = frappe.get_doc(
				{
					"doctype": "AI Operation",
					"principal_id": "ai-trusted-runtime@example.test",
					"session_id": _unique("sess"),
					"kind": mis.BOOK_KIND,
					"request_type": "callback",
					"idempotency_key": _unique("idem"),
					"identity_key": _unique("ident"),
					"request_fingerprint": _unique("hash"),
					"status": "committed",
					"target_doctype": "Contact",
					"target_name": contact.name,
					"external_ref": _unique("ext"),
					"result_redacted": json.dumps(
						{
							"contact_id": contact.name,
							"mobile_no": "555-0142",
							"verification_marker": "m-1",
						}
					),
					"last_error": "upstream said: jane.roe@example.test",
					"correlation_id": _unique("corr"),
				}
			)
			op.append(
				"events",
				{
					"event_id": _unique("evt"),
					"event_type": "appointment.booked",
					"schema_version": 1,
					"occurred_at": created,
					"entity_type": "Contact",
					"entity_id": contact.name,
					"metadata": json.dumps({"kind": mis.BOOK_KIND}),
					"delivery_status": "pending",
				},
			)
			op.insert(ignore_permissions=True)
			log = frappe.get_doc(
				{
					"doctype": "AI Action Log",
					"actor": "ai-trusted-runtime@example.test",
					"actor_type": "system",
					"action": _unique("mis_fixture"),
					"target_doctype": "Contact",
					"target_name": contact.name,
					"reason": "verified Jane Roe",
					"allowed_diff": json.dumps({"verified_contact": contact.name}),
					"result_code": "ok",
					"outcome": "success",
					"correlation_id": _unique("corr"),
					"details": json.dumps({"verified_customer": "Jane Roe"}),
				}
			).insert(ignore_permissions=True)
		_move("AI Operation", op.name, "creation", created)
		_move("AI Action Log", log.name, "creation", created)
		return op.name, log.name

	@staticmethod
	def _session(started: datetime.datetime, minutes: float | None, outcome: str | None) -> str:
		"""A synthetic ``AI Session`` whose naive-UTC ``started_at`` is ``started`` and whose
		``ended_at`` is ``minutes`` later (``None``: not ended)."""
		with boundary.trusted_write():
			doc = frappe.get_doc(
				{
					"doctype": "AI Session",
					"service_user": "mis-fixture@example.test",
					"state": "anonymous" if minutes is None else "ended",
				}
			).insert(ignore_permissions=True)
		ended = None if minutes is None else started + datetime.timedelta(minutes=minutes)
		for fieldname, value in (("started_at", started), ("ended_at", ended), ("outcome", outcome)):
			frappe.db.set_value("AI Session", doc.name, fieldname, value, update_modified=False)
		return doc.name

	@staticmethod
	def _call_log(created: datetime.datetime) -> str | None:
		"""A synthetic ``TP Call Log`` (CRM); ``None`` where the DocType is not installed."""
		if not frappe.db.exists("DocType", "TP Call Log"):
			return None
		doc = frappe.get_doc(
			{
				"doctype": "TP Call Log",
				"id": _unique("mis-call"),
				"from": "555-0100",
				"to": "555-0199",
				"status": "Completed",
				"type": "Incoming",
			}
		).insert(ignore_permissions=True)
		_move("TP Call Log", doc.name, "creation", created)
		return doc.name

	@staticmethod
	def _closed_appointment(scheduled: datetime.datetime) -> str:
		seeding.seed()
		doc = frappe.get_doc(
			{
				"doctype": "Appointment",
				"appointment_with": "Customer",
				"party": "Demo Clinic - Patient A",
				"customer_name": "Demo Clinic - Patient A",
				"customer_email": "patient.a@example.test",
				"scheduled_time": _free_weekday_slot(),
				"status": "Open",
			}
		).insert(ignore_permissions=True)
		_move("Appointment", doc.name, "scheduled_time", scheduled)
		frappe.db.set_value("Appointment", doc.name, "status", "Closed", update_modified=False)
		return doc.name


class TestNativeArtifacts(MISTestCase):
	def test_a1_reports_are_standard_script_reports_for_management_roles(self) -> None:
		"""A1, A2: both Script Reports exist, standard, never prepared, roles = management roles."""
		for name in (KPIS, STAFFING):
			report = frappe.get_doc("Report", name)
			self.assertEqual(report.report_type, "Script Report")
			self.assertEqual(report.is_standard, "Yes")
			self.assertEqual(report.ref_doctype, "AI Operation")
			self.assertEqual(report.module, "AI Call Center")
			self.assertEqual(report.prepared_report, 0)
			self.assertEqual(report.disable_prepared_report_automation, 1)
			self.assertEqual({r.role for r in report.roles}, REPORT_ROLES)

	def test_a3_number_cards(self) -> None:
		"""A3: three standard Document Type count cards with the documented filters."""
		for name, (doctype, filters) in CARDS.items():
			card = frappe.get_doc("Number Card", name)
			self.assertEqual(
				(card.type, card.document_type, card.function), ("Document Type", doctype, "Count")
			)
			self.assertEqual(json.loads(card.filters_json), filters)
			self.assertEqual((card.is_standard, card.module), (1, "AI Call Center"))

	def test_a4_charts_are_report_charts_and_dashboard_lists_everything(self) -> None:
		"""A4, A5: Report-type charts over `AI Operations KPIs`; the dashboard holds 3 cards + 2 charts."""
		for name, grouping in CHARTS.items():
			chart = frappe.get_doc("Dashboard Chart", name)
			self.assertEqual(
				(chart.chart_type, chart.report_name, chart.use_report_chart), ("Report", KPIS, 1)
			)
			self.assertEqual(json.loads(chart.filters_json), {"grouping": grouping})
			self.assertEqual(chart.roles, [])
			self.assertEqual((chart.is_standard, chart.module), (1, "AI Call Center"))
		dashboard = frappe.get_doc("Dashboard", DASHBOARD)
		self.assertEqual({c.card for c in dashboard.cards}, set(CARDS))
		self.assertEqual({c.chart for c in dashboard.charts}, set(CHARTS))

	def test_a6_manager_role_and_read_only_docperm(self) -> None:
		"""A6: role `AI Operations Manager` has desk access; its DocPerm is read+report only."""
		seeding.seed()
		self.assertEqual(frappe.db.get_value("Role", MANAGER, "desk_access"), 1)
		for doctype in ("AI Operation", "AI Action Log"):
			perms = [p for p in frappe.get_meta(doctype).permissions if p.role == MANAGER]
			self.assertEqual(len(perms), 1, doctype)
			perm = perms[0]
			self.assertEqual((perm.read, perm.report), (1, 1), doctype)
			for ptype in ("write", "create", "delete", "export", "print", "email", "share"):
				self.assertEqual(perm.get(ptype), 0, (doctype, ptype))
		# AI Session records stay System Manager only. The manager gets authorized aggregates through
		# mis.session_rows (owner decision 2026-12-03), never a DocPerm on the DocType (docs/12 §3).
		self.assertEqual({p.role for p in frappe.get_meta("AI Session").permissions}, {"System Manager"})

	def test_a8_row_level_fields_are_permlevel_one_and_manager_has_no_such_grant(self) -> None:
		"""A8 (P8 least privilege): exactly the row-level fields are permlevel 1; every field the MIS
		reports read stays at permlevel 0; only System Manager has a permlevel-1 permission."""
		for doctype, hidden in HIDDEN_FIELDS.items():
			meta = frappe.get_meta(doctype)
			raised = {f.fieldname for f in meta.fields if f.permlevel}
			self.assertEqual(raised, hidden, doctype)
			self.assertEqual({f.permlevel for f in meta.fields if f.fieldname in hidden}, {1}, doctype)
			if doctype == "AI Operation":
				for fieldname in ("kind", "status"):
					self.assertEqual(meta.get_field(fieldname).permlevel, 0, fieldname)
			level_one = [p for p in meta.permissions if p.permlevel]
			self.assertEqual([(p.role, p.permlevel) for p in level_one], [("System Manager", 1)], doctype)
			self.assertEqual((level_one[0].read, level_one[0].write), (1, 0), doctype)
			self.assertEqual(
				[p.role for p in meta.permissions if p.role == MANAGER and not p.permlevel],
				[MANAGER],
				doctype,
			)
		# The child table's own fields: every data field is permlevel 1 (a direct child listing is
		# filtered by the child fields' permlevels), and the child has no permission rows of its own.
		child = frappe.get_meta("AI Operation Event")
		self.assertEqual({f.fieldname for f in child.fields}, HIDDEN_EVENT_FIELDS)
		self.assertEqual(
			{f.fieldname: f.permlevel for f in child.fields}, dict.fromkeys(HIDDEN_EVENT_FIELDS, 1)
		)
		self.assertEqual(list(child.permissions), [])
		self.assertEqual(frappe.get_meta("AI Operation").get_field("events").permlevel, 1)

	def test_a7_artifact_import_is_idempotent(self) -> None:
		"""A7: re-importing every shipped JSON skips (unchanged) and leaves exactly one record each."""
		module_path = frappe.get_module_path("AI Call Center")
		paths = []
		for folder in ("report", "number_card", "dashboard_chart", "ai_call_center_dashboard"):
			base = os.path.join(module_path, folder)
			for name in sorted(os.listdir(base)):
				candidate = os.path.join(base, name, f"{name}.json")
				if os.path.exists(candidate):
					paths.append(candidate)
		self.assertEqual(len(paths), 3 + 3 + 2 + 1)  # reports incl. NOD-02b AI Team Queue
		for path in paths:
			with open(path, encoding="utf-8") as f:
				doc = json.load(f)
			before = frappe.db.get_value(doc["doctype"], doc["name"], "modified")
			self.assertFalse(import_file_by_path(path), path)
			self.assertEqual(frappe.db.count(doc["doctype"], {"name": doc["name"]}), 1)
			self.assertEqual(frappe.db.get_value(doc["doctype"], doc["name"], "modified"), before)
		seeding.seed()
		seeding.seed()
		self.assertEqual(frappe.db.count("Role", {"name": MANAGER}), 1)


class TestAccess(MISTestCase):
	def _run(self, user: str, report: str) -> dict:
		frappe.set_user(user)
		try:
			filters = {"from_date": str(MONDAY), "to_date": str(NEXT_MONDAY), "grouping": "day"}
			if report == STAFFING:
				filters = {"to_date": str(NEXT_MONDAY), "shift_minutes": 480, "target_utilization": 0.75}
			return run_report(report, filters=json.dumps(filters), ignore_prepared_report=True)
		finally:
			frappe.set_user("Administrator")

	def test_b1_manager_and_system_manager_can_run_both_reports(self) -> None:
		"""B1: AI Operations Manager and System Manager run both reports via query_report.run."""
		for roles in ([MANAGER], ["System Manager"]):
			user = _make_user("mis-mgr", roles)
			for report in (KPIS, STAFFING):
				result = self._run(user, report)
				self.assertTrue(result["result"], (roles, report))

	def test_b2_ai_receptionist_and_plain_staff_are_refused(self) -> None:
		"""B2: AI Receptionist, AI Trusted Runtime, plain agent (Agent), Sales User and a role-less user are refused."""
		for roles in (["AI Receptionist"], ["AI Trusted Runtime"], ["Agent"], ["Sales User"], []):
			user = _make_user("mis-deny", roles)
			for report in (KPIS, STAFFING):
				with self.assertRaises(frappe.PermissionError, msg=(roles, report)):
					self._run(user, report)

	def test_b3_guest_is_refused(self) -> None:
		"""B3: Guest cannot run either report."""
		for report in (KPIS, STAFFING):
			with self.assertRaises(frappe.PermissionError):
				self._run("Guest", report)

	def test_b4_direct_execute_requires_management_role(self) -> None:
		"""B4: calling the report modules directly (no query_report gate) is refused too."""
		for roles in (["AI Receptionist"], ["Agent"]):
			frappe.set_user(_make_user("mis-direct", roles))
			with self.assertRaises(frappe.PermissionError):
				ai_operations_kpis.execute({"from_date": str(MONDAY), "to_date": str(NEXT_MONDAY)})
			with self.assertRaises(frappe.PermissionError):
				ai_staffing_suggestion.execute({"to_date": str(NEXT_MONDAY)})
			frappe.set_user("Administrator")

	def test_b5_card_and_chart_visibility(self) -> None:
		"""B5: AI cards/charts visible to managers only; HD Ticket card follows HD Ticket read."""
		manager = _make_user("mis-mgr", [MANAGER])
		receptionist = _make_user("mis-deny", ["AI Receptionist"])
		agent = _make_user("mis-deny", ["Agent"])

		def can(doctype: str, name: str, user: str) -> bool:
			return bool(frappe.has_permission(doctype, "read", doc=name, user=user))

		for card in ("AI Operations Committed", "AI Operations Pending or Unknown"):
			self.assertTrue(can("Number Card", card, manager), card)
			self.assertFalse(can("Number Card", card, receptionist), card)
			self.assertFalse(can("Number Card", card, agent), card)
		self.assertFalse(can("Number Card", "Open HD Tickets", manager))  # no HD Ticket read
		self.assertFalse(can("Number Card", "Open HD Tickets", receptionist))
		self.assertTrue(can("Number Card", "Open HD Tickets", agent))  # own permitted tickets
		for chart in CHARTS:
			self.assertTrue(can("Dashboard Chart", chart, manager), chart)
			self.assertFalse(can("Dashboard Chart", chart, receptionist), chart)
			self.assertFalse(can("Dashboard Chart", chart, agent), chart)

	def test_b6_card_result_uses_caller_permissions(self) -> None:
		"""B6: the native card value is computed with the caller's read permission."""
		from frappe.desk.doctype.number_card.number_card import get_result

		card = frappe.get_doc("Number Card", "AI Operations Committed").as_dict()
		frappe.set_user(_make_user("mis-deny", ["AI Receptionist"]))
		with self.assertRaises(frappe.PermissionError):
			get_result(card, card["filters_json"])

	def test_b7_unreadable_source_is_null_not_error(self) -> None:
		"""B7: a manager without HD Ticket read gets backlog = null with a reason, no error."""
		frappe.set_user(_make_user("mis-mgr", [MANAGER]))
		rows, context = mis.kpi_rows(
			{"from_date": str(MONDAY), "to_date": str(NEXT_MONDAY), "grouping": "total"}
		)
		backlog = _total(rows, "open_ticket_backlog")
		self.assertIsNone(backlog["value"])
		self.assertIn("may not read HD Ticket", backlog["note"])
		self.assertIn("HD Ticket", context["unavailable"])
		self.assertEqual(_total(rows, "bookings_committed")["value"], 0)  # AI Operation readable
		# AI Session: the manager gets the authorized aggregate (owner decision 2026-12-03), so no
		# unavailable reason; with no sessions in the range the counts are 0 and the rates null.
		self.assertNotIn("AI Session", context["unavailable"])
		for key in ("interactions_completed", "sessions_total"):
			self.assertEqual(_total(rows, key)["value"], 0, key)
		for key in ("ai_resolution_rate", "average_handling_minutes"):
			self.assertIsNone(_total(rows, key)["value"], key)
			self.assertNotIn("may not read", _total(rows, key)["note"], key)

	def _assert_fields_hidden(self, doctype: str, name: str, hidden: set[str], visible: bool = False) -> None:
		"""``frappe.client.get`` (what ``/api/resource/<doctype>/<name>`` and Desk run: get_doc, then the
		field-level read filter) and ``frappe.get_list`` return no value for any hidden field."""
		doc = frappe.client.get(doctype, name)
		rows = frappe.get_list(doctype, filters={"name": name}, fields=["*"])
		self.assertEqual(len(rows), 1, doctype)
		# A parent listing never carries a child table: no `events` key at all, whoever asks.
		self.assertNotIn("events", rows[0], doctype)
		for fieldname in sorted(hidden):
			if visible:
				self.assertTrue(doc.get(fieldname), (doctype, fieldname))
			else:
				self.assertFalse(doc.get(fieldname), (doctype, fieldname))
				self.assertFalse(rows[0].get(fieldname), (doctype, fieldname))
		# An explicit request for a hidden column is refused or returned without a value.
		explicit = sorted(hidden - {"events"})
		try:
			listed = frappe.get_list(doctype, filters={"name": name}, fields=["name", *explicit])
		except frappe.PermissionError:
			self.assertFalse(visible, doctype)
		else:
			for fieldname in explicit:
				self.assertEqual(bool(listed[0].get(fieldname)), visible, (doctype, fieldname))

	def _assert_event_fields_hidden(self, operation: str) -> None:
		"""Listing the child DocType directly (``GET /api/resource/AI Operation Event?parent=AI Operation``,
		which runs ``frappe.get_list(..., parent_doctype=...)``) checks only the parent's read permission,
		so the child fields' own permlevels must hide every value from the manager."""
		filters = {"parent": operation, "parenttype": "AI Operation"}
		# The parent document's `events` rows (what Desk and `frappe.client.get` return).
		doc = frappe.client.get("AI Operation", operation)
		for event in doc.get("events") or []:
			for fieldname in sorted(HIDDEN_EVENT_FIELDS):
				self.assertFalse(event.get(fieldname), ("events", fieldname))
		rows = frappe.get_list(
			"AI Operation Event", parent_doctype="AI Operation", filters=filters, fields=["*"]
		)
		self.assertEqual(len(rows), 1)
		for row in rows:
			for fieldname in sorted(HIDDEN_EVENT_FIELDS):
				self.assertFalse(row.get(fieldname), ("AI Operation Event", fieldname))
		# Naming the columns is refused or returned without a value (either is accepted).
		explicit = sorted(HIDDEN_EVENT_FIELDS)
		try:
			listed = frappe.get_list(
				"AI Operation Event",
				parent_doctype="AI Operation",
				filters=filters,
				fields=["name", *explicit],
			)
		except frappe.PermissionError:
			pass
		else:
			for row in listed:
				for fieldname in explicit:
					self.assertFalse(row.get(fieldname), ("AI Operation Event", fieldname))

	def test_a9_session_credentials_are_permlevel_one_for_system_manager_only(self) -> None:
		"""A9 (owner decision 2026-12-03, defence in depth): AI Session token_hash and token_salt are
		permlevel 1; only System Manager holds a permlevel-1 row; the manager holds no AI Session row."""
		meta = frappe.get_meta("AI Session")
		self.assertEqual({f.fieldname for f in meta.fields if f.permlevel}, {"token_hash", "token_salt"})
		self.assertEqual({f.permlevel for f in meta.fields if f.permlevel}, {1})
		level_one = [p for p in meta.permissions if p.permlevel]
		self.assertEqual([(p.role, p.permlevel) for p in level_one], [("System Manager", 1)])
		self.assertEqual((level_one[0].read, level_one[0].write, level_one[0].export), (1, 0, 1))
		self.assertEqual({p.role for p in meta.permissions if not p.permlevel}, {"System Manager"})
		self.assertNotIn(MANAGER, {p.role for p in meta.permissions})

	def test_b8_manager_reads_no_row_level_field(self) -> None:
		"""B8 (P8): `AI Operations Manager` still reads the rows (kind, status) but no value of
		`result_redacted`, `allowed_diff`, `details`, `last_error`, the keys or the `events` table,
		neither through the parent nor by listing the child DocType `AI Operation Event` directly
		(`entity_id` is the target, e.g. a Contact id)."""
		op, log = self._sensitive_rows(_at(MONDAY, 10))
		frappe.set_user(_make_user("mis-mgr", [MANAGER]))
		self._assert_fields_hidden("AI Operation", op, HIDDEN_OPERATION_FIELDS)
		self._assert_event_fields_hidden(op)
		self._assert_fields_hidden("AI Action Log", log, HIDDEN_ACTION_LOG_FIELDS)
		self.assertEqual(frappe.client.get("AI Operation", op).kind, mis.BOOK_KIND)
		self.assertEqual(frappe.client.get("AI Operation", op).status, "committed")
		self.assertEqual(frappe.client.get("AI Action Log", log).outcome, "success")

	def test_b9_system_manager_keeps_row_level_fields(self) -> None:
		"""B9 (P8): System Manager (permlevel-1 read) sees every field, as before the change."""
		op, log = self._sensitive_rows(_at(MONDAY, 10))
		target = frappe.db.get_value("AI Operation", op, "target_name")
		self.assertTrue(target)
		frappe.set_user(_make_user("mis-sysmgr", ["System Manager"]))
		self._assert_fields_hidden("AI Operation", op, HIDDEN_OPERATION_FIELDS, visible=True)
		self._assert_fields_hidden("AI Action Log", log, HIDDEN_ACTION_LOG_FIELDS, visible=True)
		events = frappe.client.get("AI Operation", op).get("events")
		self.assertEqual(len(events), 1)
		self.assertEqual(events[0].entity_id, target)

	def test_b10_manager_reports_count_rows_with_protected_fields(self) -> None:
		"""B10 (P8): both reports still run for the manager and count rows whose protected fields
		it cannot read (the reports select only kind, status, creation and modified)."""
		self._sensitive_rows(_at(MONDAY, 10))
		manager = _make_user("mis-mgr", [MANAGER])
		frappe.set_user(manager)
		rows, _ = mis.kpi_rows({"from_date": str(MONDAY), "to_date": str(NEXT_MONDAY), "grouping": "total"})
		self.assertEqual(_total(rows, "bookings_committed")["value"], 1)
		self.assertEqual(_total(rows, "ai_actions_audited")["value"], 1)
		frappe.set_user("Administrator")
		for report in (KPIS, STAFFING):
			self.assertTrue(self._run(manager, report)["result"], report)


class TestKPIs(MISTestCase):
	def _fixtures(self) -> None:
		tue = MONDAY + datetime.timedelta(days=1)
		self._operation(mis.BOOK_KIND, "committed", _at(MONDAY, 0, 0))  # first instant: included
		self._operation(mis.BOOK_KIND, "committed", _at(MONDAY, 11))
		self._operation(mis.BOOK_KIND, "committed", _at(tue))
		self._operation(mis.BOOK_KIND, "failed", _at(tue, 12))
		self._operation(mis.BOOK_KIND, "unknown", _at(tue, 13))
		self._operation(mis.BOOK_KIND, "pending", _at(tue, 14))
		self._operation(mis.CREATE_TICKET_KIND, "committed", _at(MONDAY, 15))
		self._operation(mis.CREATE_TICKET_KIND, "committed", _at(tue, 15))
		self._operation(mis.CREATE_TICKET_KIND, "failed", _at(tue, 16))
		self._operation("test.other", "committed", _at(tue, 17))
		self._operation(mis.BOOK_KIND, "committed", _at(NEXT_MONDAY, 0, 0))  # range end: excluded
		self._operation(mis.BOOK_KIND, "committed", _at(MONDAY, 0, 0) - datetime.timedelta(seconds=1))
		for created in (_at(MONDAY), _at(tue), _at(tue, 18)):
			self._action_log(created)
		for created in (_at(MONDAY), _at(tue)):
			self._call_log(created)
		self._closed_appointment(_at(tue, 9))
		# Sessions are naive UTC; Jamaica is UTC-5 all year, so Monday 2001-01-08 (Jamaica) is
		# [2001-01-08 05:00:00, 2001-01-09 05:00:00) UTC. Completed and in range: five sessions.
		self._session(datetime.datetime(2001, 1, 8, 5, 0, 0), 10, "resolved_by_ai")  # first instant: Mon
		self._session(datetime.datetime(2001, 1, 8, 10, 0, 0), 20, "escalated")  # Mon
		self._session(datetime.datetime(2001, 1, 9, 4, 59, 59), 30, "unknown")  # last second of Mon
		self._session(datetime.datetime(2001, 1, 9, 15, 0, 0), 30, "abandoned")  # Tue
		self._session(datetime.datetime(2001, 1, 15, 4, 59, 59), 5, "unresolved")  # last second: Sun 14th
		self._session(datetime.datetime(2001, 1, 8, 4, 59, 59), 10, "resolved_by_ai")  # Sun 7th: before
		self._session(datetime.datetime(2001, 1, 15, 5, 0, 0), 10, "resolved_by_ai")  # range end: after
		self._session(datetime.datetime(2001, 1, 10, 15, 0, 0), None, None)  # not ended: not completed

	def test_c1_counts_match_fixture_rows_and_definitions(self) -> None:
		"""C1 (E2E-19 slice-local): totals over the fixture window equal the hand-counted literals."""
		self._fixtures()
		rows, context = mis.kpi_rows({"from_date": "2001-01-08", "to_date": "2001-01-15", "grouping": "day"})
		self.assertEqual(_total(rows, "bookings_committed")["value"], 3)
		success = _total(rows, "booking_success_rate")
		self.assertEqual((success["value"], success["numerator"], success["denominator"]), (75.0, 3, 4))
		self.assertIn("2 pending/unknown booking attempt(s) excluded", success["note"])
		self.assertEqual(_total(rows, "tickets_created_by_ai")["value"], 2)
		self.assertEqual(_total(rows, "operations_uncertain")["value"], 2)
		self.assertEqual(_total(rows, "ai_actions_audited")["value"], 3)
		if frappe.db.exists("DocType", "TP Call Log"):
			self.assertEqual(_total(rows, "call_logs")["value"], 2)
		else:  # CALL-01 (TP Call Log) is not on main: null with the reason, never zero
			self.assertIsNone(_total(rows, "call_logs")["value"])
			self.assertIn("TP Call Log is not installed", _total(rows, "call_logs")["note"])
		self.assertEqual(_total(rows, "appointments_closed")["value"], 1)
		# AI Session KPIs (UTC column, Jamaica days): five completed sessions in range, four of them
		# with a known final outcome (resolved_by_ai, escalated, abandoned, unresolved).
		self.assertEqual(_total(rows, "interactions_completed")["value"], 5)
		resolution = _total(rows, "ai_resolution_rate")
		self.assertEqual(
			(resolution["value"], resolution["numerator"], resolution["denominator"]), (25.0, 1, 4)
		)
		escalation = _total(rows, "escalation_rate")
		self.assertEqual(
			(escalation["value"], escalation["numerator"], escalation["denominator"]), (25.0, 1, 4)
		)
		handling = _total(rows, "average_handling_minutes")
		self.assertEqual((handling["value"], handling["numerator"], handling["denominator"]), (19.0, 95.0, 5))
		self.assertEqual(context["timezone"], "America/Jamaica")
		self.assertEqual(context["metric_version"], "mis-02/v1")
		self.assertIsNotNone(context["freshness"]["AI Operation"])

	def test_c2_per_day_buckets_and_half_open_range(self) -> None:
		"""C2: day buckets in America/Jamaica; [from, to) includes 00:00 of from, excludes 00:00 of to."""
		self._fixtures()
		rows, _ = mis.kpi_rows({"from_date": "2001-01-08", "to_date": "2001-01-15", "grouping": "day"})
		self.assertEqual(_period(rows, "2001-01-08", "bookings_committed")["value"], 2)
		self.assertEqual(_period(rows, "2001-01-09", "bookings_committed")["value"], 1)
		self.assertEqual(_period(rows, "2001-01-14", "bookings_committed")["value"], 0)
		self.assertEqual(_period(rows, "2001-01-09", "booking_success_rate")["value"], 50.0)
		self.assertIsNone(_period(rows, "2001-01-10", "booking_success_rate")["value"])
		self.assertEqual(len({r["period"] for r in rows}), 7 + 1)
		# Session days follow the Jamaica day of the UTC instant: 04:59:59 UTC is still Monday.
		self.assertEqual(_period(rows, "2001-01-08", "interactions_completed")["value"], 3)
		self.assertEqual(_period(rows, "2001-01-09", "interactions_completed")["value"], 1)
		self.assertEqual(_period(rows, "2001-01-13", "interactions_completed")["value"], 0)
		self.assertEqual(_period(rows, "2001-01-14", "interactions_completed")["value"], 1)
		monday_resolution = _period(rows, "2001-01-08", "ai_resolution_rate")
		self.assertEqual((monday_resolution["value"], monday_resolution["denominator"]), (50.0, 2))
		week, _ = mis.kpi_rows({"from_date": "2001-01-08", "to_date": "2001-01-15", "grouping": "week"})
		self.assertEqual(_period(week, "2001-01-08", "bookings_committed")["value"], 3)
		self.assertEqual({r["period"] for r in week}, {"2001-01-08", "Total"})
		self.assertEqual(_period(week, "2001-01-08", "interactions_completed")["value"], 5)

	def test_c3_empty_range_zero_counts_null_rates(self) -> None:
		"""C3: no data -> counts 0 and rates null with an explanation (no division by zero)."""
		rows, _ = mis.kpi_rows({"from_date": "2000-03-01", "to_date": "2000-03-02", "grouping": "total"})
		self.assertEqual(_total(rows, "bookings_committed")["value"], 0)
		success = _total(rows, "booking_success_rate")
		self.assertIsNone(success["value"])
		self.assertIn("no booking attempt", success["note"])
		self.assertEqual(_total(rows, "interactions_completed")["value"], 0)
		self.assertIsNone(_total(rows, "ai_resolution_rate")["value"])
		self.assertIsNone(_total(rows, "average_handling_minutes")["value"])

	def test_c4_sources_from_later_slices_are_null_with_reason(self) -> None:
		"""C4 (OC-19): the OC-6 split and the follow-up outcome are null with a stated reason."""
		rows, context = mis.kpi_rows(
			{"from_date": "2000-03-01", "to_date": "2000-03-02", "grouping": "total"}
		)
		follow_up = _total(rows, "follow_up_outcome")
		self.assertIsNone(follow_up["value"])
		self.assertIn("AUTO-02", follow_up["note"])
		self.assertNotIn("AI Session", context["unavailable"])  # on main since SEC-02b
		self.assertEqual(_total(rows, "interactions_completed")["value"], 0)
		if not mis.has_appointment_cancel_field():  # BOOK-03 (OC-6) not installed
			for key in ("appointments_closed_not_ai_cancelled", "appointments_cancelled"):
				self.assertIsNone(_total(rows, key)["value"], key)
				self.assertIn("OC-6", _total(rows, key)["note"], key)
			self.assertIn("ai_cancelled_at", mis.METRICS_BY_KEY["appointments_cancelled"].definition)

	def test_c5_backlog_counts_open_tickets_as_of_now(self) -> None:
		"""C5: open backlog is point-in-time (Total row only) and counts a new open HD Ticket."""
		filters = {"from_date": "2000-03-01", "to_date": "2000-03-02", "grouping": "day"}
		before = _total(mis.kpi_rows(filters)[0], "open_ticket_backlog")["value"]
		frappe.get_doc(
			{
				"doctype": "HD Ticket",
				"subject": "MIS backlog fixture",
				"description": "Synthetic MIS-02 fixture.",
			}
		).insert(ignore_permissions=True)
		rows, _ = mis.kpi_rows(filters)
		self.assertEqual(_total(rows, "open_ticket_backlog")["value"], before + 1)
		self.assertFalse(
			[r for r in rows if r["metric_key"] == "open_ticket_backlog" and r["period"] != "Total"]
		)

	def test_c6_session_kpis_from_synthetic_sessions(self) -> None:
		"""C6 (OC-19 slice-local): session KPI definitions over synthetic AI Session rows."""
		start = _at(MONDAY)
		sessions = [
			{
				"started_at": start,
				"ended_at": start + datetime.timedelta(minutes=10),
				"outcome": "resolved_by_ai",
			},
			{"started_at": start, "ended_at": start + datetime.timedelta(minutes=20), "outcome": "escalated"},
			{"started_at": start, "ended_at": start + datetime.timedelta(minutes=30), "outcome": "unknown"},
			{"started_at": start, "ended_at": start, "outcome": "resolved_by_ai"},  # invalid end: excluded
			{"started_at": start, "ended_at": None, "outcome": "abandoned"},  # not completed
		]
		values = mis.session_values(sessions)
		self.assertEqual(values["interactions_completed"].value, 3)
		self.assertEqual(values["ai_resolution_rate"].value, 50.0)
		self.assertEqual((values["escalation_rate"].numerator, values["escalation_rate"].denominator), (1, 2))
		self.assertEqual(values["average_handling_minutes"].value, 20.0)
		self.assertIsNone(mis.session_values([])["ai_resolution_rate"].value)

	def test_c6b_appointment_values_follow_the_ai_cancel_marker(self) -> None:
		"""C6b (OC-6): Closed with ai_cancelled_at = cancelled by AI; Closed without = closed, not
		AI-cancelled (NOT "completed"); Open and Unverified are not counted; no marker field = null."""
		rows = [
			{"status": "Closed", "ai_cancelled_at": datetime.datetime(2001, 1, 8, 9, 0)},
			{"status": "Closed", "ai_cancelled_at": None},
			{"status": "Closed", "ai_cancelled_at": None},
			{"status": "Open", "ai_cancelled_at": None},
			{"status": "Unverified", "ai_cancelled_at": None},
		]
		values = mis.appointment_values(rows, has_cancel_field=True)
		self.assertEqual(values["appointments_closed"].value, 3)
		self.assertEqual(values["appointments_cancelled"].value, 1)
		self.assertEqual(values["appointments_closed_not_ai_cancelled"].value, 2)
		unmarked = mis.appointment_values(rows, has_cancel_field=False)
		self.assertEqual(unmarked["appointments_closed"].value, 3)
		self.assertIsNone(unmarked["appointments_cancelled"].value)
		self.assertIsNone(unmarked["appointments_closed_not_ai_cancelled"].value)

	def test_c6c_operation_values_count_only_final_booking_states(self) -> None:
		"""C6c (f): booking success = committed / (committed + failed) of kind booking.book; a pending or
		unknown attempt is excluded from the ratio and disclosed; tickets count only committed creates."""
		ops = [
			{"kind": "booking.book", "status": "committed"},
			{"kind": "booking.book", "status": "committed"},
			{"kind": "booking.book", "status": "failed"},
			{"kind": "booking.book", "status": "pending"},
			{"kind": "booking.book", "status": "unknown"},
			{"kind": "booking.cancel", "status": "committed"},
			{"kind": "ticket.create_ticket", "status": "committed"},
			{"kind": "ticket.create_ticket", "status": "failed"},
		]
		values = mis.operation_values(ops)
		success = values["booking_success_rate"]
		self.assertEqual((success.value, success.numerator, success.denominator), (66.67, 2, 3))
		self.assertIn("2 pending/unknown booking attempt(s) excluded", success.note)
		self.assertEqual(values["bookings_committed"].value, 2)
		self.assertEqual(values["tickets_created_by_ai"].value, 1)
		self.assertEqual(values["operations_uncertain"].value, 2)

	def test_c6d_source_read_is_bounded_not_truncated(self) -> None:
		"""C6d (e): a source with more rows than MAX_SOURCE_ROWS is refused with a message, never
		silently cut (a truncated count would be an approximate number presented as exact)."""
		for created in (_at(MONDAY), _at(MONDAY, 11), _at(MONDAY, 12)):
			self._action_log(created)
		filters = {"from_date": "2001-01-08", "to_date": "2001-01-15", "grouping": "total"}
		with patch.object(mis, "MAX_SOURCE_ROWS", 2), self.assertRaises(frappe.ValidationError) as caught:
			mis.kpi_rows(filters)
		self.assertIn("narrow the date range", str(caught.exception))
		with patch.object(mis, "MAX_SOURCE_ROWS", 3):
			self.assertEqual(_total(mis.kpi_rows(filters)[0], "ai_actions_audited")["value"], 3)

	def test_c7_invalid_filters_rejected(self) -> None:
		"""C7: from >= to, range > 366 days and unknown grouping are validation errors."""
		for filters in (
			{"from_date": "2001-01-08", "to_date": "2001-01-08"},
			{"from_date": "2001-01-09", "to_date": "2001-01-08"},
			{"from_date": "2000-01-01", "to_date": "2001-01-02"},
			{"from_date": "2001-01-08", "to_date": "2001-01-09", "grouping": "month"},
		):
			with self.assertRaises(frappe.ValidationError, msg=filters):
				mis.kpi_rows(filters)

	def test_c8_report_output_matches_library_and_chart(self) -> None:
		"""C8: the report run via query_report.run returns the same rows plus the Report chart."""
		self._fixtures()
		filters = {"from_date": "2001-01-08", "to_date": "2001-01-15", "grouping": "day"}
		result = run_report(KPIS, filters=json.dumps(filters), ignore_prepared_report=True)
		by_key = {(r["period"], r["metric_key"]): r["value"] for r in result["result"]}
		self.assertEqual(by_key[("Total", "bookings_committed")], 3)
		chart = result["chart"]
		self.assertEqual(len(chart["data"]["labels"]), 7)
		names = {d["name"]: d["values"] for d in chart["data"]["datasets"]}
		self.assertEqual(names["Bookings committed"], [2, 1, 0, 0, 0, 0, 0])
		# 5 completed sessions: Mon 3, Tue 1, Sun 14th 1 (bucketed by the Jamaica day of the UTC time).
		self.assertEqual(names["Completed interactions"], [3, 1, 0, 0, 0, 0, 1])
		self.assertIn("America/Jamaica", result["message"])


class TestStaffing(MISTestCase):
	WINDOW = (datetime.date(2001, 1, 1), datetime.date(2001, 1, 29))  # four Monday-start weeks

	def test_d1_known_fixture_gives_two_staff(self) -> None:
		"""D1 (document 13): 80 interactions x 10 min x 0.5 / (480 x 0.75) -> 2 staff."""
		self.assertEqual(mis.suggested_staff(80, 10, 0.5, 480, 0.75), (400.0, 2))

	def test_d2_formula_boundaries(self) -> None:
		"""D2: exact capacity rounds to 1, one minute over to 2, zero workload to 0."""
		self.assertEqual(mis.suggested_staff(72, 10, 0.5, 480, 0.75)[1], 1)  # 360 minutes
		self.assertEqual(mis.suggested_staff(361, 1, 1, 480, 0.75)[1], 2)
		self.assertEqual(mis.suggested_staff(10, 10, 0, 480, 0.75)[1], 0)

	def _sessions(self) -> list[dict]:
		sessions = []
		for week in range(4):  # Mondays: 80 sessions x 10 min, half escalated
			day = self.WINDOW[0] + datetime.timedelta(weeks=week)
			for i in range(80):
				start = _utc(day, 9) + datetime.timedelta(minutes=i)
				sessions.append(
					{
						"started_at": start,
						"ended_at": start + datetime.timedelta(minutes=10),
						"outcome": "escalated" if i % 2 else "resolved_by_ai",
					}
				)
		tue = self.WINDOW[0] + datetime.timedelta(days=1)  # one Tuesday only
		sessions.append({"started_at": _utc(tue), "ended_at": _utc(tue, 11), "outcome": "escalated"})
		for week in (0, 1):  # two Thursdays, outcomes all unknown
			thu = self.WINDOW[0] + datetime.timedelta(weeks=week, days=3)
			sessions.append({"started_at": _utc(thu), "ended_at": _utc(thu, 11), "outcome": "unknown"})
		return sessions

	def test_d3_rows_from_synthetic_sessions(self) -> None:
		"""D3 (E2E-20 slice-local): per-weekday inputs, assumptions and suggestion are disclosed."""
		rows = {r["weekday"]: r for r in mis.staffing_rows(self._sessions(), self.WINDOW, 480, 0.75)}
		monday = rows["Monday"]
		self.assertEqual(
			(
				monday["comparable_days"],
				monday["days_with_data"],
				monday["sample_sessions"],
				monday["expected_interactions"],
				monday["mean_handling_minutes"],
				monday["human_fraction"],
				monday["workload_minutes"],
				monday["suggested_staff"],
			),
			(4, 4, 320, 80.0, 10.0, 0.5, 400.0, 2),
		)
		self.assertIsNone(rows["Tuesday"]["suggested_staff"])
		self.assertIn("fewer than 2 comparable days", rows["Tuesday"]["note"])
		self.assertIsNone(rows["Wednesday"]["suggested_staff"])
		self.assertIsNone(rows["Thursday"]["suggested_staff"])
		self.assertIn("known final outcome", rows["Thursday"]["note"])

	def test_d4_repeated_input_same_output(self) -> None:
		"""D4: repeated input yields the same output (deterministic)."""
		sessions = self._sessions()
		self.assertEqual(
			mis.staffing_rows(sessions, self.WINDOW, 480, 0.75),
			mis.staffing_rows(list(sessions), self.WINDOW, 480, 0.75),
		)
		filters = {"to_date": "2001-01-31", "shift_minutes": 480, "target_utilization": 0.75}
		first = ai_staffing_suggestion.execute(dict(filters))[1]
		second = ai_staffing_suggestion.execute(dict(filters))[1]
		self.assertEqual(first, second)

	def test_d5_invalid_inputs_rejected(self) -> None:
		"""D5: utilization must be in (0, 1]; shift minutes in [1, 1440]."""
		for shift, util in ((480, 0), (480, -0.5), (480, 1.5), (0, 0.75), (1441, 0.75), (-1, 0.75)):
			with self.assertRaises(frappe.ValidationError, msg=(shift, util)):
				mis.validate_staffing_inputs(shift, util)
		self.assertEqual(mis.validate_staffing_inputs(480, 1), (480, 1.0))
		self.assertEqual(mis.validate_staffing_inputs(None, None), (480, 0.75))

	def test_d6_history_window_is_last_four_complete_weeks(self) -> None:
		"""D6: To Date 2001-02-07 (Wednesday) -> history [2001-01-08, 2001-02-05)."""
		self.assertEqual(
			mis.history_window(datetime.date(2001, 2, 7)),
			(datetime.date(2001, 1, 8), datetime.date(2001, 2, 5)),
		)

	def test_d7_manager_without_sessions_gets_no_recommendation_with_reason(self) -> None:
		"""D7 (OC-19, owner decision 2026-12-03): the manager reads the session aggregate, so the report
		runs; with no completed sessions in the window every weekday says why and none suggests."""
		frappe.set_user(_make_user("mis-mgr", [MANAGER]))
		_columns, rows, message = ai_staffing_suggestion.execute({"to_date": "2001-01-31"})
		self.assertEqual([r["weekday"] for r in rows], list(mis.WEEKDAYS))
		for row in rows:
			self.assertIsNone(row["suggested_staff"])
			self.assertNotIn("may not read", row["note"])
			self.assertIn("fewer than", row["note"])
		self.assertIn("480", message)
		self.assertIn("0.75", message)
		self.assertIn("AI sessions are not staff", message)

	def test_d8_reports_write_nothing(self) -> None:
		"""D8: running both reports (as a manager, via query_report.run) issues no write query."""
		frappe.set_user(_make_user("mis-mgr", [MANAGER]))
		writes_before = frappe.db.transaction_writes
		run_report(
			KPIS,
			filters=json.dumps({"from_date": "2001-01-08", "to_date": "2001-01-15", "grouping": "week"}),
			ignore_prepared_report=True,
		)
		run_report(
			STAFFING,
			filters=json.dumps({"to_date": "2001-01-31", "shift_minutes": 480, "target_utilization": 0.75}),
			ignore_prepared_report=True,
		)
		self.assertEqual(frappe.db.transaction_writes, writes_before)

	def test_d8b_staffing_from_stored_sessions(self) -> None:
		"""D8b (E2E-20): the report reads four weeks of stored AI Session rows (UTC) and suggests staff."""
		for week in range(4):  # Mondays 2001-01-01..: 8 sessions x 60 min each, half escalated
			day = self.WINDOW[0] + datetime.timedelta(weeks=week)
			for i in range(8):
				self._session(
					_utc(day, 9) + datetime.timedelta(minutes=i),
					60,
					"escalated" if i % 2 else "resolved_by_ai",
				)
		# 04:59:59 UTC on Monday 2001-01-08 is Sunday the 7th in Jamaica: not a Monday session.
		self._session(datetime.datetime(2001, 1, 8, 4, 59, 59), 60, "escalated")
		_columns, rows, _message = ai_staffing_suggestion.execute(
			{"to_date": "2001-01-29", "shift_minutes": 480, "target_utilization": 0.75}
		)
		monday = next(r for r in rows if r["weekday"] == "Monday")
		# expected 8, mean 60 min, human fraction 0.5: 240 workload minutes / 360 -> ceil(0.667) = 1
		self.assertEqual(
			(monday["sample_sessions"], monday["expected_interactions"], monday["workload_minutes"]),
			(32, 8.0, 240.0),
		)
		self.assertEqual(
			(monday["mean_handling_minutes"], monday["human_fraction"], monday["suggested_staff"]),
			(60.0, 0.5, 1),
		)
		sunday = next(r for r in rows if r["weekday"] == "Sunday")
		self.assertEqual(sunday["sample_sessions"], 1)
		self.assertIsNone(sunday["suggested_staff"])  # one comparable day with data

	def test_d9_timezone_round_trip(self) -> None:
		"""D9: a Jamaica-local midnight converts to system time and back to the same date."""
		for day in (datetime.date(2001, 1, 8), datetime.date(2026, 7, 1)):
			self.assertEqual(mis.to_report_date(mis.to_system_naive(day)), day)
			self.assertEqual(
				mis.to_report_date(mis.to_system_naive(day) - datetime.timedelta(seconds=1)),
				day - datetime.timedelta(days=1),
			)

	def test_d10_clock_conversions_are_explicit_literals(self) -> None:
		"""D10 (b): Jamaica midnight is 05:00 UTC all year (no DST); a site clock in another zone moves
		it by that zone's offset (America/New_York: 00:00 in January, 01:00 during DST). A stored UTC
		instant maps to its Jamaica day, a site-clock value to the Jamaica day of the site zone."""
		winter, summer = datetime.date(2001, 1, 8), datetime.date(2026, 7, 1)
		before, at = datetime.datetime(2001, 1, 8, 4, 59, 59), datetime.datetime(2001, 1, 8, 5, 0, 0)
		self.assertEqual(mis.to_utc_naive(winter), at)
		self.assertEqual(mis.to_utc_naive(summer), datetime.datetime(2026, 7, 1, 5, 0))
		with patch.object(mis, "get_system_timezone", lambda: "UTC"):
			self.assertEqual(mis.to_system_naive(winter), at)
			self.assertEqual(mis.to_report_date(before), datetime.date(2001, 1, 7))
		with patch.object(mis, "get_system_timezone", lambda: "America/New_York"):
			self.assertEqual(mis.to_system_naive(winter), datetime.datetime(2001, 1, 8, 0, 0))
			self.assertEqual(mis.to_system_naive(summer), datetime.datetime(2026, 7, 1, 1, 0))
			self.assertEqual(
				mis.to_report_date(datetime.datetime(2026, 7, 1, 0, 59, 59)), datetime.date(2026, 6, 30)
			)
			self.assertEqual(mis.to_report_date(datetime.datetime(2026, 7, 1, 1, 0, 0)), summer)
		# The UTC clock does not follow the site zone.
		with patch.object(mis, "get_system_timezone", lambda: "Asia/Tokyo"):
			self.assertEqual(mis.to_utc_naive(winter), at)
			self.assertEqual(mis.to_report_date(before, mis.UTC_CLOCK), datetime.date(2001, 1, 7))
			self.assertEqual(mis.to_report_date(at, mis.UTC_CLOCK), winter)
		with self.assertRaises(ValueError):
			mis.to_source_naive(winter, "local")

	def test_d9_s3_15_seed_fixture_arithmetic(self) -> None:
		"""D9 (S3-15): the DSS history seed fixture gives the pinned staffing table through mis.staffing_rows."""
		# (weekday, window weeks, completed per day, minutes cycle, outcome cycle, unended per day)
		patterns = (
			(0, (0, 1, 2, 3), 36, (20,), ("escalated", "resolved_by_ai"), 2),
			(1, (0, 1, 2, 3), 40, (10, 20), ("resolved_by_ai", "escalated", "escalated", "escalated"), 0),
			(2, (0, 2), 24, (30,), ("escalated", "escalated", "resolved_by_ai", "unresolved"), 0),
			(3, (1,), 30, (10,), ("escalated",), 0),
			(4, (0, 1, 2, 3), 90, (12,), ("escalated", "escalated", "escalated", "escalated", "resolved_by_ai", "resolved_by_ai", "resolved_by_ai", "abandoned", None), 0),
			(5, (0, 1, 2, 3), 10, (5,), (None,), 0),
			(6, (), 0, (1,), (None,), 0),
		)
		sessions: list[dict] = []
		for weekday, weeks, count, minutes, outcomes, unended in patterns:
			for week in weeks:
				day = self.WINDOW[0] + datetime.timedelta(weeks=week, days=weekday)
				for i in range(count):
					started = _utc(day, 8, 5 * i)
					ended = started + datetime.timedelta(minutes=minutes[i % len(minutes)])
					sessions.append(
						{"started_at": started, "ended_at": ended, "outcome": outcomes[i % len(outcomes)]}
					)
				for j in range(unended):
					sessions.append({"started_at": _utc(day, 18, j), "ended_at": None, "outcome": None})
		rows = mis.staffing_rows(sessions, self.WINDOW, 480, 0.75)
		fields = [
			(
				r["weekday"],
				r["comparable_days"],
				r["days_with_data"],
				r["sample_sessions"],
				r["expected_interactions"],
				r["mean_handling_minutes"],
				r["human_fraction"],
				r["workload_minutes"],
				r["suggested_staff"],
			)
			for r in rows
		]
		self.assertEqual(tuple(fields), S3_15_EXPECTED)
		notes = {r["weekday"]: r["note"] for r in rows}
		self.assertIn("fewer than 2 comparable days", notes["Thursday"])
		self.assertIn("fewer than 2 comparable days", notes["Sunday"])
		self.assertIn("known final outcome", notes["Saturday"])
		for name in ("Monday", "Tuesday", "Wednesday", "Friday"):
			self.assertEqual(notes[name], "")


class TestSessionAggregate(MISTestCase):
	"""Owner decision 2026-12-03 (E2E-19/20): AI Operations Manager gets authorized AI Session
	aggregates (counts, sums, rates) and no AI Session record, token or customer identifier."""

	SESSION_KEYS = (
		"interactions_completed",
		"sessions_total",
		"sessions_active",
		"verification_success_rate",
		"ai_resolution_rate",
		"escalation_rate",
		"average_handling_minutes",
	)

	def _sessions(self) -> dict[str, str]:
		"""Known sessions (naive UTC; Jamaica = UTC-5). Range [2001-01-08, 2001-01-15) in Jamaica:
		a, b, c, d, e and h start inside it (h is not ended); f and g start outside it."""
		names = {
			"a": self._session(datetime.datetime(2001, 1, 8, 5, 0, 0), 10, "resolved_by_ai"),
			"b": self._session(datetime.datetime(2001, 1, 8, 10, 0, 0), 20, "escalated"),
			"c": self._session(datetime.datetime(2001, 1, 9, 4, 59, 59), 30, "unknown"),
			"d": self._session(datetime.datetime(2001, 1, 9, 15, 0, 0), 30, "abandoned"),
			"e": self._session(datetime.datetime(2001, 1, 15, 4, 59, 59), 5, "unresolved"),
			"f": self._session(datetime.datetime(2001, 1, 8, 4, 59, 59), 10, "resolved_by_ai"),
			"g": self._session(datetime.datetime(2001, 1, 15, 5, 0, 0), 10, "resolved_by_ai"),
			"h": self._session(datetime.datetime(2001, 1, 10, 15, 0, 0), None, None),
		}
		# Credentials and identities a manager must never see (only the aggregate of verified_at leaves).
		frappe.db.set_value(
			"AI Session",
			names["a"],
			{
				"token_hash": "tok-hash-SECRET-1",
				"token_salt": "salt-SECRET-2",
				"verified_contact": "Jane Roe-contact",
				"verified_customer": "Jane Roe",
				"verified_at": datetime.datetime(2001, 1, 8, 5, 1, 0),
				"service_user": "receptionist-mis-fixture@example.test",
			},
			update_modified=False,
		)
		return names

	def test_e1_manager_gets_the_aggregates_of_the_fixture_sessions(self) -> None:
		"""E1: the manager's KPI values equal the hand-counted literals and the Administrator's values."""
		self._sessions()
		admin_rows, _ = mis.kpi_rows(dict(SESSION_RANGE))
		frappe.set_user(_make_user("mis-mgr", [MANAGER]))
		rows, context = mis.kpi_rows(dict(SESSION_RANGE))
		self.assertNotIn("AI Session", context["unavailable"])
		self.assertIsNotNone(context["freshness"]["AI Session"])
		self.assertEqual(_total(rows, "interactions_completed")["value"], 5)  # a, b, c, d, e
		self.assertEqual(_total(rows, "sessions_total")["value"], 6)  # a-e and h
		self.assertEqual(_total(rows, "sessions_active")["value"], 1)  # h: never ended
		verified = _total(rows, "verification_success_rate")
		self.assertEqual((verified["value"], verified["numerator"], verified["denominator"]), (16.67, 1, 6))
		resolution = _total(rows, "ai_resolution_rate")
		self.assertEqual(
			(resolution["value"], resolution["numerator"], resolution["denominator"]), (25.0, 1, 4)
		)
		escalation = _total(rows, "escalation_rate")
		self.assertEqual(
			(escalation["value"], escalation["numerator"], escalation["denominator"]), (25.0, 1, 4)
		)
		handling = _total(rows, "average_handling_minutes")
		self.assertEqual((handling["value"], handling["numerator"], handling["denominator"]), (19.0, 95.0, 5))
		for key in self.SESSION_KEYS:
			self.assertEqual(_total(rows, key), _total(admin_rows, key), key)

	def test_e2_aggregate_responses_carry_no_session_name_credential_or_customer(self) -> None:
		"""E2: the KPI and staffing responses contain no session name, token, salt, contact,
		customer or service user, although the aggregate read used those rows."""
		names = self._sessions()
		frappe.set_user(_make_user("mis-mgr", [MANAGER]))
		kpis = run_report(KPIS, filters=json.dumps(dict(SESSION_RANGE)), ignore_prepared_report=True)
		staffing = run_report(
			STAFFING,
			filters=json.dumps({"to_date": "2001-01-29", "shift_minutes": 480, "target_utilization": 0.75}),
			ignore_prepared_report=True,
		)
		text = json.dumps([kpis, staffing], default=str)
		self.assertTrue(kpis["result"])
		for needle in (
			*names.values(),
			"tok-hash-SECRET-1",
			"salt-SECRET-2",
			"Jane Roe",
			"receptionist-mis-fixture@example.test",
			"token_hash",
			"token_salt",
		):
			self.assertNotIn(needle, text)

	def test_e3_manager_cannot_read_ai_session_records(self) -> None:
		"""E3: no AI Session record through get_list, frappe.client.get / get_list (the calls behind
		/api/resource) or a document permission check; the aggregate read is the only path."""
		name = self._sessions()["a"]
		frappe.set_user(_make_user("mis-mgr", [MANAGER]))
		self.assertFalse(frappe.has_permission("AI Session", "read"))
		with self.assertRaises(frappe.PermissionError):
			frappe.get_list("AI Session", fields=["name"])
		with self.assertRaises(frappe.PermissionError):
			frappe.client.get_list("AI Session", fields=["name", "token_hash"])
		with self.assertRaises(frappe.PermissionError):
			frappe.client.get("AI Session", name)
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc("AI Session", name).check_permission("read")

	def test_e4_non_management_users_are_refused_the_aggregate_read(self) -> None:
		"""E4: the aggregate read and the staff evidence check the management role themselves."""
		self._sessions()
		for roles in (["AI Receptionist"], ["AI Trusted Runtime"], ["Agent"], []):
			frappe.set_user(_make_user("mis-deny", roles))
			with self.assertRaises(frappe.PermissionError, msg=roles):
				mis.session_rows(MONDAY, NEXT_MONDAY)
			with self.assertRaises(frappe.PermissionError, msg=roles):
				mis.staff_on_record()
		frappe.set_user("Administrator")

	def test_e5_manager_staffing_matches_system_manager_and_discloses_staff_evidence(self) -> None:
		"""E5 (E2E-20): the manager gets the same four-week suggestion as System Manager, with the
		assumptions and the staff on record (enabled Agent users) disclosed; sessions are not staff."""
		for week in range(4):  # Mondays from 2001-01-01: 8 sessions x 60 min each, half escalated
			day = datetime.date(2001, 1, 1) + datetime.timedelta(weeks=week)
			for i in range(8):
				self._session(
					_utc(day, 9) + datetime.timedelta(minutes=i),
					60,
					"escalated" if i % 2 else "resolved_by_ai",
				)
		filters = {"to_date": "2001-01-29", "shift_minutes": 480, "target_utilization": 0.75}
		_columns, admin_rows, _message = ai_staffing_suggestion.execute(dict(filters))
		frappe.set_user(_make_user("mis-mgr", [MANAGER]))
		before = mis.staff_on_record()["enabled_users_with_role"]
		frappe.set_user("Administrator")
		_make_user("mis-agent", [mis.STAFF_ROLE])
		frappe.set_user(_make_user("mis-mgr", [MANAGER]))
		_columns, rows, message = ai_staffing_suggestion.execute(dict(filters))
		self.assertEqual(rows, admin_rows)
		monday = next(r for r in rows if r["weekday"] == "Monday")
		self.assertEqual(monday["suggested_staff"], 1)
		self.assertEqual(mis.staff_on_record()["enabled_users_with_role"], before + 1)
		self.assertIn(f"{before + 1} enabled user(s) with role {mis.STAFF_ROLE}", message)
		self.assertIn("Assumptions (disclosed)", message)
		self.assertIn("AI sessions are not staff", message)
		self.assertIn("Peak suggested staff: 1", message)
