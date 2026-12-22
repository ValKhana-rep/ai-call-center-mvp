"""S1-10 (W10) proofs: call lifecycle events as ``AI Action Log`` rows (docs/receptionist/contracts/events.md).

Covers the seven proof obligations of events.md §6 (P1-P7), the MIS rollups and the A-6 split (events.md §5),
the reconciliation of ``call_logs`` with the CRM Call Log, and the Council C5 removal of ``interaction.completed``.

Isolation: like ``test_mis``, the writes run in the test transaction and are rolled back in ``tearDown``
(``Database.commit`` is patched to a no-op), so nothing is committed and the residue check stays at zero.
Expected values are literals from events.md, not production constants. Every person and number used here is
a synthetic canary that must never appear in a lifecycle row (P5).
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from ai_call_center import boundary, delivery, flow_transport, lifecycle, mis, sessions
from ai_call_center.api import calls
from ai_call_center.patches.v0_1 import refuse_interaction_completed_rows
from ai_call_center.tests.support import Principal, Residue, Response, http, reset_ai_request_state

LIFECYCLE = "call.lifecycle"
CANARIES = ("Canary Caller", "+18765550199", "canary-caller@example.test", "CANARY-TOKEN-S110")
MANAGER = "AI Operations Manager"
RECEPTIONIST = "AI Receptionist"

# events.md §2, Frappe-recorded table: the exact 15 names.
CONTRACT_EVENTS = (
	"call.requested",
	"call.connected",
	"escalation.requested",
	"staff.invited",
	"staff.joined",
	"hold.started",
	"hold.ended",
	"ai.recovered",
	"returned_to_ai",
	"escalation.unanswered",
	"call.ended",
	"staff.left",
	"escalation.capped",
	"hold.warned",
	"recovery.failed",
)

# One simulated full call: every Frappe-recorded event, in a legal order, with the fields events.md §2 lists.
FULL_CALL: tuple[tuple[str, dict], ...] = (
	("call.requested", {"admission_kind": "protocol", "max_call_s": 600}),
	("call.connected", {}),
	("escalation.requested", {"n": 1, "live_recipients": 1}),
	("staff.invited", {"attempt": 1}),
	("hold.started", {"kind": "initial"}),
	("hold.ended", {"kind": "initial", "how": "joined", "duration_ms": 9000}),
	("staff.joined", {"n": 1, "wait_ms": 12000, "attempt": 1}),
	("hold.started", {"kind": "staff"}),
	("hold.warned", {}),
	("hold.ended", {"kind": "staff", "how": "resume", "duration_ms": 4000}),
	("staff.left", {"how": "left"}),
	("ai.recovered", {"reason": "staff_left", "gap_ms": 900}),
	("escalation.requested", {"n": 2, "live_recipients": 0}),
	("escalation.unanswered", {"n": 2, "reason": "no_recipients", "waited_ms": 0}),
	("escalation.capped", {}),
	("returned_to_ai", {}),
	("recovery.failed", {"attempts": 2}),
	(
		"call.ended",
		{
			"reason": "guest_hangup",
			"by": "guest",
			"duration_ms": 60000,
			"ai_ms": 40000,
			"staff_ms": 12000,
			"hold_ms": 8000,
			"escalations": 2,
			"recovered": 1,
			"model_sessions": 1,
		},
	),
)


def _now() -> datetime.datetime:
	return datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=5)


def _unique(prefix: str) -> str:
	return f"{prefix}-{frappe.generate_hash(length=10)}"


def _make_user(prefix: str, roles: list[str]) -> str:
	user = frappe.get_doc(
		{
			"doctype": "User",
			"email": f"{_unique(prefix)}@example.test",
			"first_name": "Lifecycle",
			"last_name": "Test",
			"send_welcome_email": 0,
		}
	)
	for role in roles:
		user.append("roles", {"role": role})
	return user.insert(ignore_permissions=True).name


class LifecycleRulesTests(FrappeTestCase):
	"""Pure rules (events.md §2-§3): no session, no rows."""

	def test_recorded_events_are_the_contract_names(self) -> None:
		self.assertEqual(set(lifecycle.RECORDED_EVENTS), set(CONTRACT_EVENTS))
		self.assertEqual(len(lifecycle.RECORDED_EVENTS), 15)

	def test_every_event_in_the_full_call_is_accepted_by_the_rules(self) -> None:
		for event, data in FULL_CALL:
			self.assertEqual(lifecycle.check_data(event, data), data)

	def test_unknown_event_and_missing_or_extra_fields_are_refused(self) -> None:
		with self.assertRaises(boundary.InvalidRequest):
			lifecycle.check_data("interaction.completed", {})  # C5: removed, so unknown
		with self.assertRaises(boundary.InvalidRequest):
			lifecycle.check_data("staff.joined", {"n": 1, "wait_ms": 1})  # attempt missing
		with self.assertRaises(boundary.InvalidRequest):
			lifecycle.check_data("staff.joined", {"wait_ms": 1, "attempt": 1})  # n missing (events.md §2)
		with self.assertRaises(boundary.InvalidRequest):
			lifecycle.check_data("call.connected", {"ticket": "HD-0001"})  # not a listed field

	def test_values_must_be_listed_enums_or_bounded_integers(self) -> None:
		bad = (
			("hold.ended", {"kind": "initial", "how": "hangup", "duration_ms": 1}),  # enum outside the list
			("staff.invited", {"attempt": 3}),  # n of 1 or 2
			("staff.invited", {"attempt": True}),  # a bool is not an enum value here
			("staff.joined", {"n": 1, "wait_ms": -1, "attempt": 1}),  # below zero
			("staff.joined", {"n": 1, "wait_ms": 1.5, "attempt": 1}),  # not an integer
			("staff.joined", {"n": 1, "wait_ms": True, "attempt": 1}),  # a bool is not an integer
			("staff.joined", {"n": 1, "wait_ms": lifecycle.MAX_MS + 1, "attempt": 1}),  # above the cap
		)
		for event, data in bad:
			with self.subTest(event=event, data=data), self.assertRaises(boundary.InvalidRequest):
				lifecycle.check_data(event, data)

	def test_personal_text_has_no_field_to_live_in(self) -> None:
		# events.md §4: every field is an enum or an integer, so no name, number or e-mail fits.
		for event, rules in lifecycle.EVENT_FIELDS.items():
			for name, rule in rules.items():
				self.assertIsInstance(rule, (lifecycle.Enum, lifecycle.Whole), (event, name))

	def test_correlation_key_is_call_key_and_seq(self) -> None:
		self.assertEqual(lifecycle.correlation_id("acc-call-abc", 7), "acc-call-abc:7")

	def test_call_facts_split_joined_from_unanswered(self) -> None:
		joined = lifecycle.call_facts(
			[
				("escalation.requested", {"n": 1, "live_recipients": 1}),
				("staff.joined", {"n": 1, "wait_ms": 8000, "attempt": 1}),
				("call.ended", {"reason": "staff_hangup", "by": "staff"}),
			]
		)
		self.assertTrue(joined.escalated and joined.joined)
		self.assertFalse(joined.unanswered or joined.abandoned)
		self.assertEqual(joined.wait_ms, 8000)
		unanswered = lifecycle.call_facts(
			[
				("escalation.requested", {"n": 1, "live_recipients": 0}),
				("escalation.unanswered", {"n": 1, "reason": "no_recipients", "waited_ms": 0}),
				("call.ended", {"reason": "guest_hangup", "by": "guest"}),
			]
		)
		self.assertTrue(unanswered.escalated and unanswered.unanswered)
		self.assertFalse(unanswered.joined)
		self.assertTrue(unanswered.abandoned)  # ended by the guest before anyone joined


class LifecycleWriteTests(FrappeTestCase):
	def setUp(self) -> None:
		frappe.set_user("Administrator")
		reset_ai_request_state()
		self.addCleanup(reset_ai_request_state)
		commit_patch = patch.object(type(frappe.local.db), "commit", lambda *args, **kwargs: None)
		commit_patch.start()
		self.addCleanup(commit_patch.stop)
		self.session = self._session()

	def tearDown(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")

	@staticmethod
	def _session() -> str:
		with boundary.trusted_write():
			doc = frappe.get_doc(
				{
					"doctype": "AI Session",
					"service_user": "s110-fixture@example.test",
					"state": "anonymous",
					"channel": sessions.CHANNELS[0],
					"external_session_ref": _unique("acc-call"),
				}
			)
			doc.flags.ignore_links = True
			doc.insert(ignore_permissions=True)
		return str(doc.name)

	def _record(self, seq: int, event: str, data: dict, at: datetime.datetime | None = None) -> dict:
		return calls.record_event(self.session, event, seq, at or _now(), data)

	def _play(self, start: int = 1) -> None:
		for seq, (event, data) in enumerate(FULL_CALL, start=start):
			self._record(seq, event, data)

	def _rows(self) -> list[dict]:
		return frappe.get_all(
			"AI Action Log",
			filters={"action": LIFECYCLE, "target_name": self.session},
			fields=["name", "reason", "correlation_id", "details", "target_doctype"],
			order_by="creation asc, name asc",
		)

	def _call_key(self) -> str:
		return str(frappe.db.get_value(sessions.SESSION_DOCTYPE, self.session, "external_session_ref"))

	# P1 -----------------------------------------------------------------------------------------

	def test_p1_full_call_writes_exactly_one_row_per_event(self) -> None:
		self._play()
		rows = self._rows()
		self.assertEqual(len(rows), len(FULL_CALL))
		self.assertEqual({row["reason"] for row in rows}, set(CONTRACT_EVENTS))
		call_key = self._call_key()
		for seq, (row, (event, data)) in enumerate(zip(rows, FULL_CALL, strict=True), start=1):
			self.assertEqual(row["reason"], event)
			self.assertEqual(row["correlation_id"], f"{call_key}:{seq}")
			self.assertEqual(row["target_doctype"], sessions.SESSION_DOCTYPE)
			self.assertLessEqual(len(row["details"].encode("utf-8")), lifecycle.MAX_DETAILS_BYTES)
			details = json.loads(row["details"])
			self.assertEqual(details["data"], data)
			self.assertEqual((details["event"], details["call_key"], details["seq"]), (event, call_key, seq))
			self.assertEqual(details["v"], 1)

	def test_p1_refuses_invalid_events_and_future_timestamps(self) -> None:
		with self.assertRaises(boundary.InvalidRequest):
			self._record(1, "interaction.completed", {})
		with self.assertRaises(boundary.InvalidRequest):
			self._record(1, "staff.invited", {"attempt": 1}, _now() + datetime.timedelta(hours=1))
		self.assertEqual(self._rows(), [])

	def test_call_ended_provider_error_by_system_is_accepted_and_recorded(self) -> None:
		"""The server knows ``provider_error`` before the worker sends it; an unknown reason is still refused."""
		data = {
			"reason": "provider_error",
			"by": "system",
			"duration_ms": 60000,
			"ai_ms": 60000,
			"staff_ms": 0,
			"hold_ms": 0,
			"escalations": 0,
			"recovered": 0,
			"model_sessions": 1,
		}
		self.assertEqual(lifecycle.check_data("call.ended", data), data)
		self._record(1, "call.ended", data)
		rows = self._rows()
		self.assertEqual([row["reason"] for row in rows], ["call.ended"])
		self.assertEqual(json.loads(rows[0]["details"])["data"], data)
		with self.assertRaises(boundary.InvalidRequest) as refused:
			self._record(2, "call.ended", {**data, "reason": "provider_down"})
		self.assertEqual(refused.exception.reason, "event_data")
		self.assertEqual(len(self._rows()), 1)

	def test_worker_log_only_names_are_refused_and_never_recorded(self) -> None:
		"""events.md §2: the 23 worker-log-only names are disjoint from the Frappe-recorded names and each is refused."""
		self.assertEqual(len(lifecycle.WORKER_LOG_ONLY_EVENTS), 23)
		self.assertIn("finalization.completed", lifecycle.WORKER_LOG_ONLY_EVENTS)
		self.assertEqual(set(lifecycle.WORKER_LOG_ONLY_EVENTS) & set(lifecycle.RECORDED_EVENTS), set())
		for event in lifecycle.WORKER_LOG_ONLY_EVENTS:
			with self.assertRaises(boundary.InvalidRequest):
				self._record(1, event, {})
		self.assertEqual(self._rows(), [])

	def test_kpi_report_with_lifecycle_rows_passes_flow_egress(self) -> None:
		"""S1-10 (events.md §5): the AI Operations KPIs run with lifecycle rows passes the Flow report egress check."""
		from ai_call_center.ai_call_center.report.ai_operations_kpis import ai_operations_kpis

		self._play()
		window = {
			"from_date": str(mis.jamaica_today() - datetime.timedelta(days=1)),
			"to_date": str(mis.jamaica_today() + datetime.timedelta(days=2)),
			"grouping": "total",
		}
		columns, rows, _message, _chart, summary = ai_operations_kpis.execute(window)
		content = {"columns": columns, "rows": rows, "row_count": len(rows)}
		self.assertFalse(
			flow_transport.report_content_refusal(
				content, flow_transport.OPERATIONS_KPIS, via_call_api=False
			)
		)
		total = {row["metric_key"]: row["metric"] for row in rows if row["period"] == "Total"}
		labels = {item["label"] for item in summary}
		for key in ("escalated_joined", "escalated_unanswered", "callbacks_pending"):
			self.assertIn(total[key], labels)

	# P2 -----------------------------------------------------------------------------------------

	def test_p2_rows_are_append_only_for_everyone_including_administrator(self) -> None:
		self._record(1, "call.connected", {})
		row = self._rows()[0]
		doc = frappe.get_doc("AI Action Log", row["name"])
		doc.reason = "tampered"
		# Refused by the protected controller outside trusted_write (any user): guard_protected_write
		# raises ProtectedRecordError (a frappe.PermissionError) from before_validate and on_trash.
		with self.assertRaises(boundary.ProtectedRecordError):
			doc.save()
		with self.assertRaises(boundary.ProtectedRecordError):
			frappe.delete_doc("AI Action Log", row["name"], ignore_permissions=True, force=True)
		# The controller's before_rename throws (frappe.ValidationError): the name never changes.
		with self.assertRaises(frappe.ValidationError):
			frappe.rename_doc("AI Action Log", row["name"], _unique("s110-renamed"), force=True)
		self.assertEqual(frappe.db.get_value("AI Action Log", row["name"], "reason"), "call.connected")
		self.assertTrue(frappe.db.exists("AI Action Log", row["name"]))

	# P3 -----------------------------------------------------------------------------------------

	def test_p3_only_the_operations_manager_reads_lifecycle_rows_through_get_list(self) -> None:
		self._play()
		manager = _make_user("s110-mgr", [MANAGER])
		frappe.set_user(manager)
		try:
			self.assertEqual(
				len(frappe.get_list("AI Action Log", filters={"action": LIFECYCLE}, fields=["name"])),
				len(FULL_CALL),
			)
		finally:
			frappe.set_user("Administrator")
		for roles in (["AI Receptionist"], ["Agent"]):
			user = _make_user("s110-deny", roles)
			frappe.set_user(user)
			try:
				try:
					rows = frappe.get_list("AI Action Log", filters={"action": LIFECYCLE}, fields=["name"])
				except frappe.PermissionError:
					rows = []
				self.assertEqual(rows, [], roles)
			finally:
				frappe.set_user("Administrator")

	def test_p3_ai_actions_audited_excludes_lifecycle_rows(self) -> None:
		manager = _make_user("s110-mgr", [MANAGER])
		window = {
			"from_date": str(mis.jamaica_today() - datetime.timedelta(days=1)),
			"to_date": str(mis.jamaica_today() + datetime.timedelta(days=2)),
			"grouping": "total",
		}
		frappe.set_user(manager)
		try:
			before = _total(mis.kpi_rows(window)[0], "ai_actions_audited")["value"]
			self._play()
			after = _total(mis.kpi_rows(window)[0], "ai_actions_audited")["value"]
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(before, after)

	# P4 -----------------------------------------------------------------------------------------

	def test_p4_no_outward_delivery_rows_and_no_enqueue(self) -> None:
		before = (frappe.db.count("AI Event Delivery"), frappe.db.count("AI Operation Event"))
		with patch.object(
			delivery, "enqueue_delivery", side_effect=AssertionError("lifecycle must never enqueue")
		) as enqueue:
			self._play()
		enqueue.assert_not_called()
		after = (frappe.db.count("AI Event Delivery"), frappe.db.count("AI Operation Event"))
		self.assertEqual(before, after)
		self.assertEqual(len(self._rows()), len(FULL_CALL))

	# P5 -----------------------------------------------------------------------------------------

	def test_p5_no_personal_data_in_any_lifecycle_row(self) -> None:
		self._play()
		serialized = " ".join(
			json.dumps(frappe.get_doc("AI Action Log", row["name"]).as_dict(), default=str)
			for row in self._rows()
		)
		for canary in CANARIES:
			self.assertNotIn(canary, serialized)

	# P6 -----------------------------------------------------------------------------------------

	def test_p6_lifecycle_rows_are_not_mirrored_to_delivery_or_operations(self) -> None:
		# Insights and Flow exclusion of AI Action Log is proven by the existing insights_security and
		# flow_transport tests and by the S1-8 entry-point matrix; this checks the write path itself: a
		# lifecycle row is never an AI Operation (no operation, no operation event).
		self._play()
		self.assertEqual(frappe.db.count("AI Operation", {"session_id": self.session}), 0)

	# P7 -----------------------------------------------------------------------------------------

	def test_p7_replay_with_same_seq_writes_nothing_and_new_seq_is_a_new_row(self) -> None:
		first = self._record(1, "call.requested", {"admission_kind": "none", "max_call_s": 60})
		again = self._record(1, "call.requested", {"admission_kind": "none", "max_call_s": 60})
		self.assertEqual(first["recorded"], True)
		self.assertEqual(again["recorded"], False)
		self.assertEqual(len(self._rows()), 1)
		second = self._record(2, "call.requested", {"admission_kind": "none", "max_call_s": 60})
		self.assertEqual(second["recorded"], True)
		self.assertEqual(len(self._rows()), 2)

	# Ticket and MIS -------------------------------------------------------------------------------

	def test_details_ticket_is_null_without_a_committed_ticket_operation(self) -> None:
		self._record(1, "call.connected", {})
		self.assertIsNone(json.loads(self._rows()[0]["details"])["ticket"])

	def test_mis_splits_escalated_joined_from_unanswered_and_rates(self) -> None:
		window = {
			"from_date": str(mis.jamaica_today() - datetime.timedelta(days=1)),
			"to_date": str(mis.jamaica_today() + datetime.timedelta(days=2)),
			"grouping": "total",
		}
		self._play()  # call A: escalated, joined by staff, recovered, then a second escalation unanswered
		unanswered = self._session()  # call B: escalated, nobody answered, ended by the guest
		for seq, (event, data) in enumerate(
			(
				("escalation.requested", {"n": 1, "live_recipients": 0}),
				("escalation.unanswered", {"n": 1, "reason": "no_recipients", "waited_ms": 0}),
				(
					"call.ended",
					{
						"reason": "guest_hangup",
						"by": "guest",
						"duration_ms": 1000,
						"ai_ms": 1000,
						"staff_ms": 0,
						"hold_ms": 0,
						"escalations": 1,
						"recovered": 0,
						"model_sessions": 1,
					},
				),
			),
			start=1,
		):
			calls.record_event(unanswered, event, seq, _now(), data)
		manager = _make_user("s110-mgr", [MANAGER])
		frappe.set_user(manager)
		try:
			rows, _context = mis.kpi_rows(window)
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(_total(rows, "escalated_joined")["value"], 1)
		self.assertEqual(_total(rows, "escalated_unanswered")["value"], 2)
		self.assertEqual(_total(rows, "abandon_rate")["value"], 50.0)
		# events.md §5: escalation.unanswered rows (2) over escalation.requested rows (3)
		self.assertEqual(_total(rows, "unanswered_rate")["value"], 66.67)
		self.assertEqual(_total(rows, "recovery_rate")["value"], 50.0)
		self.assertEqual(_total(rows, "time_to_staff_join")["value"], 12.0)
		self.assertEqual(_total(rows, "hold_time_initial")["value"], 9.0)
		self.assertEqual(_total(rows, "hold_time_staff")["value"], 4.0)

	def test_p8_callbacks_pending_counts_only_open_front_desk_callback_tickets(self) -> None:
		window = {
			"from_date": str(mis.jamaica_today() - datetime.timedelta(days=1)),
			"to_date": str(mis.jamaica_today() + datetime.timedelta(days=2)),
			"grouping": "total",
		}
		before = _total(mis.kpi_rows(window)[0], "callbacks_pending")["value"]
		self._front_desk_ticket("callback", "requested")  # counted
		self._front_desk_ticket("warm_transfer", "transferred")  # not a callback waiting for a person
		rows, _context = mis.kpi_rows(window)
		self.assertEqual(_total(rows, "callbacks_pending")["value"], before + 1)
		self.assertEqual(
			[r["period"] for r in rows if r["metric_key"] == "callbacks_pending"], ["Total"]
		)

	@staticmethod
	def _front_desk_ticket(handoff_type: str, handoff_status: str) -> str:
		# Fixture written with db.set_value so no Helpdesk assignment or notification hook runs.
		doc = frappe.get_doc(
			{
				"doctype": "HD Ticket",
				"subject": _unique("s110-callback"),
				"description": "Synthetic S1-10 P8 fixture.",
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value(
			"HD Ticket",
			doc.name,
			{
				"agent_group": "Front Desk",
				"status": "Open",
				"ai_handoff_type": handoff_type,
				"ai_handoff_status": handoff_status,
			},
		)
		return str(doc.name)

	def test_call_logs_metric_counts_tp_rows_and_names_the_crm_rule(self) -> None:
		definition = next(m.definition for m in mis.METRICS if m.key == "call_logs")
		self.assertIn("NOT counted again", definition)
		self.assertEqual(next(m.source for m in mis.METRICS if m.key == "call_logs"), "TP Call Log")

	def test_mis_lifecycle_metric_keys_are_published_for_flow_rows(self) -> None:
		keys = {m.key for m in mis.METRICS}
		for key in (
			"escalated_joined",
			"escalated_unanswered",
			"callbacks_pending",
			"time_to_staff_join",
			"hold_time_initial",
			"hold_time_staff",
			"recovery_rate",
			"abandon_rate",
			"unanswered_rate",
		):
			self.assertIn(key, keys)


class InteractionCompletedRemovalTests(FrappeTestCase):
	"""Council C5: ``interaction.completed`` is removed from the Select options (no stored values or consumers)."""

	DOCTYPES = ("ai_event_delivery", "ai_operation_event")

	def tearDown(self) -> None:
		frappe.db.rollback()  # the migrate-patch tests insert rows; none may outlive their test

	def test_select_options_of_the_delivery_and_operation_event_no_longer_list_it(self) -> None:
		base = Path(__file__).resolve().parents[1] / "ai_call_center" / "doctype"
		for name in self.DOCTYPES:
			meta = json.loads((base / name / f"{name}.json").read_text(encoding="utf-8"))
			selects = [
				f
				for f in meta["fields"]
				if f.get("fieldtype") == "Select" and "ticket.created" in (f.get("options") or "")
			]
			self.assertEqual(len(selects), 1, name)
			options = selects[0]["options"].split("\n")
			self.assertNotIn("interaction.completed", options, name)
			self.assertIn("customer.updated", options, name)
			self.assertIn("callback.requested", options, name)

	def test_no_python_consumer_emits_or_reads_interaction_completed(self) -> None:
		package = Path(__file__).resolve().parents[1]
		offenders = [
			str(path.relative_to(package))
			for path in package.rglob("*.py")
			if path.name not in (Path(__file__).name, "refuse_interaction_completed_rows.py")  # the migrate guard
			and "interaction.completed" in path.read_text(encoding="utf-8")
		]
		self.assertEqual(offenders, [])

	def test_migrate_patch_passes_when_no_interaction_completed_row_exists(self) -> None:
		refuse_interaction_completed_rows.execute()  # no row: returns without raising

	def test_migrate_patch_stops_migrate_and_deletes_nothing_when_rows_exist(self) -> None:
		for doctype in ("AI Event Delivery", "AI Operation Event"):
			# db_insert skips the Select validation, which is how a pre-removal row is stored.
			frappe.get_doc(
				{
					"doctype": doctype,
					"name": _unique("s110-ic"),
					"event_type": "interaction.completed",
					"creation": frappe.utils.now(),
					"modified": frappe.utils.now(),
					"owner": "Administrator",
					"modified_by": "Administrator",
				}
			).db_insert()
		with self.assertRaises(frappe.ValidationError) as caught:
			refuse_interaction_completed_rows.execute()
		self.assertIn("AI Event Delivery: 1", str(caught.exception))
		self.assertIn("AI Operation Event: 1", str(caught.exception))
		for doctype in ("AI Event Delivery", "AI Operation Event"):
			self.assertEqual(frappe.db.count(doctype, {"event_type": "interaction.completed"}), 1, doctype)


class LifecycleHttpTests(FrappeTestCase):
	"""events.md §3 over HTTP: ``calls.record_call_event`` through the ``@ai_method`` boundary."""

	PATH = "/api/method/ai_call_center.api.calls.record_call_event"

	def setUp(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		reset_ai_request_state()
		self.addCleanup(reset_ai_request_state)
		self.residue = Residue()
		self.addCleanup(self.residue.cleanup)
		self.receptionist = self.residue.user("s110-ai", [RECEPTIONIST])
		self.runtime = self.residue.user("s110-rt", [sessions.AI_TRUSTED_RUNTIME])
		self.session, self.session_name = self._runtime_session()

	def _runtime_session(self) -> tuple[dict[str, str], str]:
		"""A committed anonymous session started by the trusted runtime (the owner), as handoff tests do."""
		frappe.set_user(self.runtime.user)
		try:
			doc, credential = sessions.start_session(
				channel="simulated",
				external_session_ref=_unique("acc-call"),
				service_user=self.receptionist.user,
			)
			frappe.db.commit()
		finally:
			frappe.set_user("Administrator")
		return {sessions.SESSION_HEADER: credential}, str(doc.name)

	@staticmethod
	def _body(seq: int = 1) -> dict:
		return {"event": "call.connected", "seq": seq, "at": _now().isoformat(), "data": {}}

	def _post(self, principal: Principal, headers: dict[str, str], body: dict, label: str) -> Response:
		return http(
			"POST",
			self.PATH,
			headers={**principal.auth, **headers, **self.residue.correlation(label)},
			json_body=body,
		)

	def _lifecycle_rows(self) -> list[dict]:
		frappe.db.rollback()  # fresh snapshot: the request committed its own transaction
		return frappe.get_all(
			"AI Action Log",
			filters={"action": LIFECYCLE, "target_name": self.session_name},
			fields=["name", "reason", "actor"],
		)

	def test_authorized_runtime_call_with_bound_session_records_the_row(self) -> None:
		response = self._post(self.runtime, self.session, self._body(), "lc-ok")
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.message["status"], "ok", response.message)
		self.assertEqual(response.message["data"]["recorded"], True)
		rows = self._lifecycle_rows()
		self.assertEqual([(r["reason"], r["actor"]) for r in rows], [("call.connected", self.runtime.user)])

	def test_non_trusted_runtime_caller_is_refused_and_writes_no_row(self) -> None:
		response = self._post(self.receptionist, self.session, self._body(), "lc-role")
		self.assertEqual(response.status, 403, response.body)
		message = response.message
		self.assertEqual(message["code"], "forbidden", message)
		frappe.db.rollback()
		audit = self.residue.audit_by_correlation(message["correlation_id"])
		self.assertEqual(len(audit), 1, audit)
		self.assertEqual((audit[0].reason, audit[0].actor), ("role_missing", self.receptionist.user))
		self.assertEqual(self._lifecycle_rows(), [])

	def test_unbound_session_is_refused_and_writes_no_row(self) -> None:
		response = self._post(self.runtime, {}, self._body(), "lc-unbound")
		self.assertEqual(response.status, 401, response.body)
		self.assertEqual(response.message["code"], "unauthenticated", response.message)
		self.assertEqual(self._lifecycle_rows(), [])

	def test_keep_alive_replay_over_http_writes_nothing(self) -> None:
		"""The worker's 4-minute keep-alive replays an event with the same seq: committed no-op, no row."""
		first = self._post(self.runtime, self.session, self._body(seq=1), "lc-replay-1")
		self.assertEqual(first.status, 200, first.body)
		again = self._post(self.runtime, self.session, self._body(seq=1), "lc-replay-2")
		self.assertEqual(again.status, 200, again.body)
		self.assertEqual(again.message["data"]["recorded"], False, again.message)
		self.assertEqual([r["reason"] for r in self._lifecycle_rows()], ["call.connected"])

	def test_worker_only_event_over_http_is_refused_and_writes_no_row(self) -> None:
		body = {**self._body(), "event": "finalization.completed"}
		response = self._post(self.runtime, self.session, body, "lc-worker-only")
		self.assertEqual(response.status, 400, response.body)
		self.assertEqual(self._lifecycle_rows(), [])

	def test_record_after_end_session_is_refused_and_writes_no_row(self) -> None:
		"""The worker flushes every queued event before end_session; a later write is refused (terminal)."""
		first = self._post(self.runtime, self.session, self._body(seq=1), "lc-end-1")
		self.assertEqual(first.status, 200, first.body)
		frappe.set_user(self.runtime.user)
		try:
			doc = frappe.get_doc(sessions.SESSION_DOCTYPE, self.session_name)
			sessions.end_session(doc, outcome="abandoned")
			frappe.db.commit()
		finally:
			frappe.set_user("Administrator")
		late = self._post(self.runtime, self.session, self._body(seq=2), "lc-end-2")
		self.assertEqual(late.status, 401, late.body)
		self.assertEqual(late.message["code"], "session_expired", late.message)
		self.assertEqual([r["reason"] for r in self._lifecycle_rows()], ["call.connected"])

	def test_session_expiry_refusal_is_terminal_and_writes_no_row(self) -> None:
		"""A write refused because the session expired is refused with 401 session_expired and nothing is written."""
		frappe.db.rollback()
		frappe.db.sql(
			"UPDATE `tabAI Session` SET `expires_at` = %s WHERE name = %s",
			(sessions.utcnow() - datetime.timedelta(minutes=1), self.session_name),
		)
		frappe.db.commit()
		response = self._post(self.runtime, self.session, self._body(seq=3), "lc-expired")
		self.assertEqual(response.status, 401, response.body)
		self.assertEqual(response.message["code"], "session_expired", response.message)
		self.assertEqual(self._lifecycle_rows(), [])


def _total(rows: list[dict], key: str) -> dict:
	matches = [r for r in rows if r["period"] == "Total" and r["metric_key"] == key]
	assert len(matches) == 1, (key, matches)
	return matches[0]
