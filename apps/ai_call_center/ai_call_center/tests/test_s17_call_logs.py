"""S1-7 proofs: ``calls.start_call_log`` and ``calls.end_call_log`` (call-logs.md, contract ``acc-receptionist/1``).

In-process checks of the write paths (``call_logs.write_start`` / ``write_end``, which the keyed methods run
inside the journal), the TP and CRM Call Log guards, the hook wiring, and the Insights, Flow and event
protections of A-7. Sessions are created through the real receptionist start path (committed, as in CALL-01);
everything a test commits is removed in cleanup. Contacts are synthetic (``@example.test``); nothing is sent.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import frappe
from crm.fcrm.doctype.crm_call_log import crm_call_log as crm_call_log_doctype
from frappe.model.document import Document
from frappe.utils import now_datetime, validate_phone_number

from ai_call_center import call_guard, events, hooks, insights_security, sessions, upstream_guard
from ai_call_center.api import call_logs, calls
from ai_call_center.boundary import (
	PUBLISHED_METHODS,
	InvalidRequest,
	PolicyRefused,
	ProtectedRecordError,
	trusted_write,
)
from ai_call_center.flow_transport import (
	FLOW_RESULT_FIELDS,
	TICKET_CONTEXT,
	TICKET_DETAIL,
	method_content_refusal,
)
from ai_call_center.sessions import AI_TRUSTED_RUNTIME
from ai_call_center.tests.support import http, unique
from ai_call_center.tests.test_call01_log_call import CALL_ID_PREFIX, CALL_LOG, SUMMARY_TEXT, CallTestCase
from ai_call_center.tests.test_upstream_method_guard import as_user, identity_filter_over

CRM_CALL_LOG = call_logs.CRM_CALL_LOG
CRM_PREFIX = call_logs.CRM_PREFIX
CRM_DEAL = "CRM Deal"
GRANT = call_logs.GRANT
CRM_CALL_LOG_ONLY_FIELDS = frozenset(
	{
		"receiver",
		"caller",
		"duration",
		"start_time",
		"end_time",
		"telephony_medium",
		"reference_doctype",
		"reference_docname",
		"recording_url",
		"note",
	}
)
KEYED_PATH = "/api/method/ai_call_center.api.calls."
RUNTIME_USER = "Administrator"  # the in-process caller; a real caller is the AI Trusted Runtime user
OUTCOME = "resolved_by_ai"
REDACTED = "Caller asked about opening hours."
AI_RUNTIME_USER = "ai-runtime-guard@example.test"  # a non-Administrator principal, for the guard only


BASE = datetime.now(UTC).replace(microsecond=0)  # whole seconds, fixed per run: durations are exact


def minutes_ago(minutes: float) -> datetime:
	return BASE - timedelta(seconds=minutes * 60)


class CallLogTestCase(CallTestCase):
	def setUp(self) -> None:
		super().setUp()
		frappe.set_user("Administrator")
		self.addCleanup(self.remove_crm_rows)

	@staticmethod
	def remove_crm_rows() -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		names = frappe.get_all(CRM_CALL_LOG, filters={"id": ["like", f"{CRM_PREFIX}%"]}, pluck="name")
		for name in names:
			frappe.delete_doc(CRM_CALL_LOG, name, ignore_permissions=True, force=True, delete_permanently=True)
		frappe.db.commit()

	def new_session(self) -> str:
		"""A committed AI Session whose external reference is a call key (``acc-call-...``)."""
		session_id, _token = self.started(ref=unique("acc-call"))
		return session_id

	def connect(self, session_id: str, started_at: datetime) -> None:
		call_logs.write_start(session_id, started_at, runtime_user=RUNTIME_USER)

	def end(
		self,
		session_id: str,
		*,
		ended_at: datetime,
		status: str = "Completed",
		staff_user: str | None = None,
		ticket_id: str | None = None,
		started_at: datetime | None = None,
	) -> None:
		call_logs.write_end(
			session_id,
			ended_at=ended_at,
			status=status,
			outcome=OUTCOME,
			redacted=REDACTED,
			redactions=0,
			ticket_id=ticket_id,
			staff_user=staff_user,
			started_at=started_at,
		)

	@staticmethod
	def tp(session_id: str) -> Any:
		return frappe.db.get_value(CALL_LOG, call_logs.tp_name(session_id), "*", as_dict=True)

	@staticmethod
	def crm(session_id: str) -> Any:
		return frappe.db.get_value(CRM_CALL_LOG, call_logs.crm_name(session_id), "*", as_dict=True)

	def deal_listing(self, contact: str) -> str:
		"""A CRM Deal whose ``contacts`` table lists ``contact``; left uncommitted, so the cleanup rolls it back."""
		statuses = frappe.get_all("CRM Deal Status", filters={"type": "Open"}, pluck="name", limit=1)
		if not statuses:  # no Open status here: any non-Lost one (a Lost deal needs a lost_reason)
			statuses = frappe.get_all(
				"CRM Deal Status", filters={"type": ["!=", "Lost"]}, pluck="name", limit=1
			)
		deal = frappe.get_doc(
			{
				"doctype": CRM_DEAL,
				"status": statuses[0] if statuses else "Qualification",
				"contacts": [{"contact": contact, "is_primary": 1}],
			}
		).insert(ignore_permissions=True)
		return str(deal.name)

	def grant(self, session_id: str, ticket: str, staff_user: str, status: str = "consumed") -> None:
		"""An AI Handoff Grant of this session (``consumed``: what ``handoff.complete`` leaves).

		``AIHandoffGrant.before_insert`` stamps the inserting user as grantee and ``pending``, so the fixture
		inserts the row and then sets the grantee and terminal status as ``request_grant`` and ``consume`` do."""
		values = {
			"doctype": GRANT,
			"session": session_id,
			"ticket": ticket,
			"token_hash": unique("grant"),
			"expires_at": now_datetime() + timedelta(hours=1),
		}
		with trusted_write():
			doc = frappe.get_doc(values).insert(ignore_permissions=True)
		terminal: dict[str, Any] = {"staff_user": staff_user, "status": status}
		if status == "consumed":
			terminal["consumed_at"] = now_datetime()
		frappe.db.set_value(GRANT, doc.name, terminal, update_modified=False)
		frappe.db.commit()


class TestCallLogStart(CallLogTestCase):
	def test_connect_writes_both_rows_in_progress(self) -> None:
		session_id = self.new_session()
		started = minutes_ago(2)
		self.connect(session_id, started)
		tp, crm = self.tp(session_id), self.crm(session_id)
		self.assertEqual(tp.name, f"{CALL_ID_PREFIX}{session_id}")
		self.assertEqual(crm.name, f"{CRM_PREFIX}{session_id}")
		for row in (tp, crm):
			self.assertEqual(row.status, "In Progress")
			self.assertEqual(row.type, "Incoming")
			self.assertEqual(row.telephony_medium, "Manual")
			self.assertEqual(row.medium, "AI Receptionist")
			self.assertEqual(row.receiver, RUNTIME_USER)
			self.assertFalse(row.caller)
			self.assertIsNone(row.end_time)
			self.assertFalse(row.recording_url)  # recording_url is empty by design

	def test_tp_and_crm_sides_are_the_contract_values(self) -> None:
		session_id = self.new_session()
		self.connect(session_id, minutes_ago(2))
		tp, crm = self.tp(session_id), self.crm(session_id)
		self.assertEqual((tp["from"], tp["to"]), ("Caller", "AI Receptionist"))
		self.assertEqual((crm["from"], crm["to"]), ("0", "0"))

	def test_placeholder_numbers_pass_phone_validation_and_labels_fail(self) -> None:
		self.assertTrue(validate_phone_number(call_logs.PLACEHOLDER_NUMBER))
		self.assertFalse(validate_phone_number("Caller"))
		self.assertFalse(validate_phone_number("AI Receptionist"))

	def test_second_start_under_another_key_is_refused(self) -> None:
		session_id = self.new_session()
		self.connect(session_id, minutes_ago(2))
		with self.assertRaises(PolicyRefused):
			self.connect(session_id, minutes_ago(1))

	def test_started_at_is_required_for_the_start_and_the_end_field(self) -> None:
		self.assertTrue(calls._timestamp().required)  # end_call_log declares started_at with this field


class TestCallLogEnd(CallLogTestCase):
	def test_end_sets_status_full_duration_and_end_time(self) -> None:
		session_id = self.new_session()
		connected = minutes_ago(10)
		self.connect(session_id, connected)
		self.end(session_id, ended_at=minutes_ago(5))
		tp, crm = self.tp(session_id), self.crm(session_id)
		for row in (tp, crm):
			self.assertEqual(row.status, "Completed")
			self.assertEqual(int(row.duration), 300)  # connect to end, whole seconds
			self.assertIsNotNone(row.end_time)
			self.assertEqual(row.receiver, RUNTIME_USER)  # no staff joined: the runtime user stays
			self.assertFalse(row.recording_url)

	def test_crm_reference_stays_empty_without_a_verified_deal(self) -> None:
		session_id = self.new_session()
		self.connect(session_id, minutes_ago(10))
		self.end(session_id, ended_at=minutes_ago(5))
		crm = self.crm(session_id)
		self.assertFalse(crm.reference_doctype)
		self.assertFalse(crm.reference_docname)

	def test_end_is_monotonic(self) -> None:
		session_id = self.new_session()
		self.connect(session_id, minutes_ago(10))
		self.end(session_id, ended_at=minutes_ago(5))
		with self.assertRaises(PolicyRefused):
			self.end(session_id, ended_at=minutes_ago(4), status="Failed")
		self.assertEqual(self.tp(session_id).status, "Completed")

	def test_summary_comment_is_on_the_tp_row_not_the_crm_row(self) -> None:
		session_id = self.new_session()
		self.connect(session_id, minutes_ago(10))
		self.end(session_id, ended_at=minutes_ago(5))
		tp_comments = frappe.get_all(
			"Comment",
			filters={
				"reference_doctype": CALL_LOG,
				"reference_name": call_logs.tp_name(session_id),
				"comment_type": "Info",
				"content": ["like", f"{SUMMARY_TEXT}%"],
			},
			pluck="name",
		)
		crm_comments = frappe.get_all(
			"Comment",
			filters={"reference_doctype": CRM_CALL_LOG, "reference_name": call_logs.crm_name(session_id)},
			pluck="name",
		)
		self.assertEqual(len(tp_comments), 1)
		self.assertEqual(crm_comments, [])  # CRM notes are never used for call content

	def test_staff_receiver_needs_a_consumed_grant(self) -> None:
		session_id = self.new_session()
		self.connect(session_id, minutes_ago(10))
		with self.assertRaises(PolicyRefused):
			self.end(session_id, ended_at=minutes_ago(5), staff_user=RUNTIME_USER)
		# Refused before the first write: both rows are still In Progress.
		self.assertEqual(self.tp(session_id).status, "In Progress")
		self.assertEqual(self.crm(session_id).status, "In Progress")

	def test_ticket_must_belong_to_the_session(self) -> None:
		session_id = self.new_session()
		self.connect(session_id, minutes_ago(10))
		with self.assertRaises(PolicyRefused):
			self.end(session_id, ended_at=minutes_ago(5), ticket_id="TKT-00000000")
		self.assertEqual(self.tp(session_id).status, "In Progress")

	def test_a_linked_ticket_gets_the_content_free_call_log_timeline_note(self) -> None:
		"""call-logs.md §4 fallback: one note on the ticket timeline names the TP Call Log, and nothing more."""
		session_id, _session = self.verified_session()
		ticket = self.session_ticket(session_id)
		self.connect(session_id, minutes_ago(10))
		self.end(session_id, ended_at=minutes_ago(5), ticket_id=ticket)
		pointer = call_logs.timeline_pointer(call_logs.tp_name(session_id))
		notes = frappe.get_all(
			"Comment",
			filters={"comment_type": "Info", "reference_doctype": "HD Ticket", "reference_name": ticket},
			pluck="content",
		)
		self.assertEqual(notes.count(pointer), 1, notes)
		self.assertNotIn(REDACTED, pointer)
		self.assertIn(call_logs.tp_name(session_id), pointer)

	def test_lost_start_is_repaired_by_the_end(self) -> None:
		session_id = self.new_session()
		self.end(session_id, ended_at=minutes_ago(1), status="Failed", started_at=minutes_ago(4))
		tp, crm = self.tp(session_id), self.crm(session_id)
		self.assertIsNotNone(tp)
		self.assertIsNotNone(crm)  # exactly one row per call
		self.assertEqual(tp.status, "Failed")
		self.assertEqual(int(tp.duration), 180)
		self.assertEqual(int(crm.duration), 180)

	def test_end_without_rows_needs_the_connect_time(self) -> None:
		session_id = self.new_session()
		with self.assertRaises(InvalidRequest):
			self.end(session_id, ended_at=minutes_ago(1))
		self.assertIsNone(self.tp(session_id))
		self.assertIsNone(self.crm(session_id))

	def test_a_transient_end_failure_is_retried_while_the_session_is_open(self) -> None:
		session_id = self.new_session()
		self.connect(session_id, minutes_ago(10))
		frappe.db.commit()  # the connect is committed, as the keyed start endpoint commits it
		real_finalize = call_logs._finalize
		failures: list[int] = []

		def flaky(doctype: str, name: str, values: dict[str, Any], links: list[dict[str, str]]) -> None:
			if not failures:
				failures.append(1)
				raise frappe.QueryDeadlockError("transient")
			real_finalize(doctype, name, values, links)

		with patch.object(call_logs, "_finalize", side_effect=flaky):
			with self.assertRaises(frappe.QueryDeadlockError):
				self.end(session_id, ended_at=minutes_ago(5), started_at=minutes_ago(10))
		frappe.db.rollback()  # the failed request's transaction is rolled back, so nothing of it is kept
		self.assertEqual(self.tp(session_id).status, "In Progress")
		state = frappe.db.get_value(sessions.SESSION_DOCTYPE, session_id, "state")
		self.assertNotEqual(state, "ended")  # end_session has not run: the worker may retry the same end
		self.end(session_id, ended_at=minutes_ago(5), started_at=minutes_ago(10))
		tp, crm = self.tp(session_id), self.crm(session_id)
		self.assertEqual((tp.status, crm.status), ("Completed", "Completed"))
		self.assertEqual(int(tp.duration), 300)


class TestCallLogGuards(CallLogTestCase):
	def test_crm_guard_refuses_an_ai_write_outside_trusted_write(self) -> None:
		session_id = self.new_session()
		self.connect(session_id, minutes_ago(2))
		doc = frappe.get_doc(CRM_CALL_LOG, call_logs.crm_name(session_id))
		frappe.session.user = AI_RUNTIME_USER
		self.addCleanup(frappe.set_user, "Administrator")
		with patch("ai_call_center.call_guard.frappe.get_roles", return_value=[AI_TRUSTED_RUNTIME]):
			with self.assertRaises(ProtectedRecordError):
				call_guard.guard_crm_call_log_write(doc, "on_trash")
			with self.assertRaises(ProtectedRecordError):
				call_guard.guard_crm_call_log_write(doc, "before_validate")
			with trusted_write():
				call_guard.guard_crm_call_log_write(doc, "before_validate")  # the app's own write passes

	def test_crm_guard_is_wired_for_validate_trash_and_rename(self) -> None:
		wiring = hooks.doc_events["CRM Call Log"]
		self.assertEqual(
			wiring["before_validate"], "ai_call_center.call_guard.guard_crm_call_log_write"
		)
		self.assertEqual(wiring["on_trash"], "ai_call_center.call_guard.guard_crm_call_log_write")
		self.assertEqual(wiring["before_rename"], "ai_call_center.call_guard.guard_crm_call_log_write")

	def test_both_methods_are_published_through_the_boundary(self) -> None:
		self.assertIn("ai_call_center.api.calls.start_call_log", PUBLISHED_METHODS)
		self.assertIn("ai_call_center.api.calls.end_call_log", PUBLISHED_METHODS)

	def test_placeholder_number_resolves_no_contact_in_crm(self) -> None:
		from crm.integrations import api as crm_integrations_api

		result = crm_integrations_api.find_contact_by_phone_number(call_logs.PLACEHOLDER_NUMBER)
		self.assertFalse((result or {}).get("name"))


class TestCallLogProtections(CallLogTestCase):
	def test_insights_protects_both_call_logs(self) -> None:
		self.assertIn("TP Call Log", insights_security.NATIVE_PROTECTED_TABLES)
		self.assertIn("CRM Call Log", insights_security.NATIVE_PROTECTED_TABLES)

	def test_call_log_entities_are_not_outward_pass_through(self) -> None:
		# Only HD Ticket names pass through to n8n unhashed; call-log rows never become outward events.
		self.assertNotIn(CRM_CALL_LOG, events.ENTITY_ID_PASS_THROUGH)
		self.assertNotIn(CALL_LOG, events.ENTITY_ID_PASS_THROUGH)

	def test_flow_result_fields_carry_no_call_log_content(self) -> None:
		published = set().union(*FLOW_RESULT_FIELDS.values())
		for forbidden in ("recording_url", "from", "to", "transcript", "phone_number", "email"):
			self.assertNotIn(forbidden, published)

	def test_call_log_fields_are_positively_excluded_from_flow_results(self) -> None:
		"""A-7, positive form: the published Flow sets hold none of the call-log fields, and a ticket result that
		carries one of them is refused by the egress shape check (``method_content_refusal``)."""
		published = set().union(*FLOW_RESULT_FIELDS.values())
		self.assertFalse(CRM_CALL_LOG_ONLY_FIELDS & published)
		self.assertFalse({CALL_LOG, CRM_CALL_LOG} & set(FLOW_RESULT_FIELDS))
		for target in (TICKET_DETAIL, TICKET_CONTEXT):
			fields = FLOW_RESULT_FIELDS[target]
			aliases = {"assigned_to", "assignable"} & fields  # alias lists: empty lists pass the alias rule
			# A nested object (next_appointment) is None when there is none, which the shape check always allows.
			published_data = {
				field: [] if field in aliases else None if field == "next_appointment" else "x"
				for field in fields
			}
			envelope = {"status": "committed", "correlation_id": "c", "data": published_data}
			content = {"action": target, "title": "t", "result": envelope}
			self.assertFalse(method_content_refusal(content, target), target)  # the published shape passes
			for field in sorted(CRM_CALL_LOG_ONLY_FIELDS):
				leaked = {**published_data, field: "x"}
				leaked_content = {"action": target, "title": "t", "result": {**envelope, "data": leaked}}
				self.assertTrue(method_content_refusal(leaked_content, target), (target, field))


class TestCallLogIdentityFilters(CallLogTestCase):
	"""call-logs.md §5: CRM's formatter identity filters hold for new CRM Call Log rows (placeholder numbers)."""

	def restricted_sales(self) -> tuple[Any, Any, Any]:
		"""A Sales User who may read one synthetic Contact only (User Permission), and one they may not read."""
		sales = self.residue.user("s17crm", ["Sales User"])
		allowed = frappe.get_doc(
			{"doctype": "Contact", "first_name": unique("s17ok"), "phone_nos": [{"phone": "+12025550181"}]}
		).insert(ignore_permissions=True)
		hidden = frappe.get_doc(
			{"doctype": "Contact", "first_name": unique("s17no"), "phone_nos": [{"phone": "+12025550182"}]}
		).insert(ignore_permissions=True)
		permission = frappe.get_doc(
			{"doctype": "User Permission", "user": sales.user, "allow": "Contact", "for_value": allowed.name}
		).insert(ignore_permissions=True)
		frappe.db.commit()  # committed, as reissue_keys does for the other identity tests; removed in cleanup
		self.addCleanup(self.remove_committed, permission.doctype, permission.name)
		self.addCleanup(self.remove_committed, "Contact", hidden.name)
		self.addCleanup(self.remove_committed, "Contact", allowed.name)
		return sales, allowed, hidden

	@staticmethod
	def remove_committed(doctype: str, name: str) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		frappe.delete_doc(doctype, name, ignore_permissions=True, force=True, delete_permanently=True)
		frappe.db.commit()

	@staticmethod
	def names_any_contact(contact: Any) -> Any:
		"""A stand-in native that names ``contact`` whoever asks (what CRM did before its own permission checks)."""

		def native(call: Any, phone_number: Any) -> dict[str, Any]:
			return {"name": contact.name, "full_name": contact.first_name, "image": None}

		return native

	def test_the_formatter_names_no_contact_for_a_placeholder_call(self) -> None:
		sales, _allowed, hidden = self.restricted_sales()
		session_id = self.new_session()
		self.connect(session_id, minutes_ago(2))
		name = call_logs.crm_name(session_id)
		unknown = {"label": "Unknown", "image": None}
		with identity_filter_over(
			crm_call_log_doctype,
			"get_call_contact",
			upstream_guard._filtered_call_contact,
			self.names_any_contact(hidden),
		) as installed:
			with as_user(sales.user):
				self.assertFalse(frappe.has_permission("Contact", ptype="read", doc=hidden.name))
				# Not vacuous: the unfiltered stand-in does name the hidden Contact for the placeholder number.
				named = installed.__wrapped__({}, call_logs.PLACEHOLDER_NUMBER)
				self.assertEqual(named.get("name"), hidden.name)
				call = crm_call_log_doctype.get_call_log(name)  # the native formatter, its helper patched above
		self.assertEqual(call["_caller"], unknown)

	def test_crm_get_call_log_wrapper_serves_the_placeholder_row_through_the_filter(self) -> None:
		sales, _allowed, hidden = self.restricted_sales()
		session_id = self.new_session()
		self.connect(session_id, minutes_ago(2))
		name = call_logs.crm_name(session_id)
		self.assertEqual(
			hooks.override_whitelisted_methods.get("crm.fcrm.doctype.crm_call_log.crm_call_log.get_call_log"),
			"ai_call_center.upstream_guard.crm_get_call_log",
		)
		with identity_filter_over(
			crm_call_log_doctype,
			"get_call_contact",
			upstream_guard._filtered_call_contact,
			self.names_any_contact(hidden),
		):
			with as_user(sales.user):
				call = upstream_guard.crm_get_call_log(name=name)
		self.assertEqual(call["_caller"], {"label": "Unknown", "image": None})
		self.assertEqual((call["from"], call["to"]), (call_logs.PLACEHOLDER_NUMBER, call_logs.PLACEHOLDER_NUMBER))
		self.assertFalse(call.get("recording_url"))
		self.assertNotIn(hidden.first_name, repr(call))  # no hidden Contact name anywhere in the formatted row


class TestCallLogKeyedHttp(CallLogTestCase):
	"""The keyed ``@ai_method`` HTTP path (call-logs.md §3-§4): own Idempotency-Key, replay, lost start."""

	def keyed(
		self, method: str, session: dict[str, str], *, key: str, body: dict[str, Any], who: Any = None
	) -> Any:
		headers = {
			**(who or self.runtime).auth,
			**session,
			**self.residue.correlation(method),
			"Idempotency-Key": key,
		}
		return http("POST", f"{KEYED_PATH}{method}", headers=headers, json_body=body)

	@staticmethod
	def committed(response: Any) -> dict[str, Any]:
		assert response.status == 200, response.body
		assert response.message["status"] == "committed", response.message
		return response.message

	@staticmethod
	def start_body(started: datetime) -> dict[str, Any]:
		return {"direction": "inbound", "started_at": started.isoformat()}

	@staticmethod
	def end_body(
		ended: datetime, *, status: str = "Completed", started: datetime | None = None
	) -> dict[str, Any]:
		body: dict[str, Any] = {
			"ended_at": ended.isoformat(),
			"status": status,
			"outcome": OUTCOME,
			"summary": REDACTED,
		}
		if started is not None:
			body["started_at"] = started.isoformat()
		return body

	def rows_as_committed(self, session_id: str) -> tuple[Any, Any]:
		frappe.db.rollback()  # read what the HTTP request committed on its own connection
		return self.tp(session_id), self.crm(session_id)

	def test_a_mismatched_idempotency_key_is_refused_before_any_write(self) -> None:
		session_id, session = self.session()
		call_key = call_logs._call_key(session_id)
		refused_start = self.keyed(
			"start_call_log", session, key=unique("start"), body=self.start_body(minutes_ago(2))
		)
		self.assertError(refused_start, 400, "invalid_request")
		wrong_verb = self.keyed(
			"end_call_log",
			session,
			key=f"start-{call_key}",
			body=self.end_body(minutes_ago(1), started=minutes_ago(2)),
		)
		self.assertError(wrong_verb, 400, "invalid_request")  # the key is the call's own form, per verb
		self.assertEqual(self.rows_as_committed(session_id), (None, None))

	def test_a_same_key_replay_returns_the_stored_result_and_a_changed_body_conflicts(self) -> None:
		session_id, session = self.session()
		call_key = call_logs._call_key(session_id)
		start_key = f"start-{call_key}"
		first = self.committed(
			self.keyed("start_call_log", session, key=start_key, body=self.start_body(minutes_ago(2)))
		)
		second = self.committed(
			self.keyed("start_call_log", session, key=start_key, body=self.start_body(minutes_ago(2)))
		)
		self.assertEqual(first["operation_id"], second["operation_id"])
		self.assertEqual(first["data"], second["data"])
		self.assertEqual(first["data"]["call_log_id"], call_logs.tp_name(session_id))
		tp, crm = self.rows_as_committed(session_id)
		self.assertEqual((tp.status, crm.status), ("In Progress", "In Progress"))
		changed = self.keyed("start_call_log", session, key=start_key, body=self.start_body(minutes_ago(1)))
		self.assertError(changed, 409, "idempotency_conflict")
		end_key = f"end-{call_key}"
		end_body = self.end_body(minutes_ago(1), started=minutes_ago(2))
		ended = self.committed(self.keyed("end_call_log", session, key=end_key, body=end_body))
		replayed = self.committed(self.keyed("end_call_log", session, key=end_key, body=end_body))
		self.assertEqual(ended["operation_id"], replayed["operation_id"])
		self.assertEqual(ended["data"], replayed["data"])
		tp, crm = self.rows_as_committed(session_id)
		self.assertEqual((tp.status, crm.status), ("Completed", "Completed"))

	def test_a_lost_start_is_repaired_through_the_end_endpoint(self) -> None:
		session_id, session = self.session()
		call_key = call_logs._call_key(session_id)
		# No start was ever sent: the end carries the connect time and creates both rows, once.
		data = self.committed(
			self.keyed(
				"end_call_log",
				session,
				key=f"end-{call_key}",
				body=self.end_body(minutes_ago(1), status="Failed", started=minutes_ago(4)),
			)
		)["data"]
		self.assertEqual(data["status"], "Failed")
		tp, crm = self.rows_as_committed(session_id)
		self.assertIsNotNone(tp)
		self.assertIsNotNone(crm)
		self.assertEqual((tp.status, crm.status), ("Failed", "Failed"))
		self.assertEqual((int(tp.duration), int(crm.duration)), (180, 180))
		self.assertEqual(tp.receiver, self.runtime.user)  # no staff joined: the runtime user stays

	def test_an_end_without_started_at_is_refused_and_writes_nothing(self) -> None:
		"""started_at is required (400 without it): a never-connected call has no connect time and no rows."""
		session_id, session = self.session()
		call_key = call_logs._call_key(session_id)
		refused = self.keyed(
			"end_call_log", session, key=f"end-{call_key}", body=self.end_body(minutes_ago(1))
		)
		self.assertError(refused, 400, "invalid_request")
		self.assertEqual(self.rows_as_committed(session_id), (None, None))

	def test_a_session_expiry_refusal_is_terminal_and_not_retryable(self) -> None:
		session_id, session = self.session()
		call_key = call_logs._call_key(session_id)
		self.committed(
			self.keyed(
				"start_call_log", session, key=f"start-{call_key}", body=self.start_body(minutes_ago(10))
			)
		)
		expired_at = sessions.utcnow() - timedelta(hours=1)
		frappe.db.rollback()  # fresh snapshot: the start was committed by the HTTP request (MariaDB 1020 otherwise)
		frappe.db.set_value(sessions.SESSION_DOCTYPE, session_id, "expires_at", expired_at)
		frappe.db.commit()
		refused = self.keyed(
			"end_call_log",
			session,
			key=f"end-{call_key}",
			body=self.end_body(minutes_ago(5), started=minutes_ago(10)),
		)
		message = self.assertError(refused, 401, "session_expired")
		self.assertFalse(message["retryable"])  # terminal: the worker must not retry this end
		tp, crm = self.rows_as_committed(session_id)
		self.assertEqual((tp.status, crm.status), ("In Progress", "In Progress"))

	def test_a_receptionist_or_staff_caller_is_refused_before_any_write(self) -> None:
		session_id, session = self.session()
		call_key = call_logs._call_key(session_id)
		sales = self.residue.user("s17http", ["Sales User"])
		for who in (self.ai, sales):  # the receptionist and a staff user, not the AI Trusted Runtime
			start = self.keyed(
				"start_call_log",
				session,
				key=f"start-{call_key}",
				body=self.start_body(minutes_ago(2)),
				who=who,
			)
			self.assertError(start, 403, "forbidden")
			end = self.keyed(
				"end_call_log",
				session,
				key=f"end-{call_key}",
				body=self.end_body(minutes_ago(1), started=minutes_ago(2)),
				who=who,
			)
			self.assertError(end, 403, "forbidden")
		self.assertEqual(self.rows_as_committed(session_id), (None, None))


class TestCallLogPositivePaths(CallLogTestCase):
	"""call-logs.md §4: the CRM Deal reference and the staff receiver, on their positive paths."""

	def test_exactly_one_crm_deal_listing_the_verified_contact_is_referenced(self) -> None:
		session_id, _session = self.verified_session()
		deal = self.deal_listing(self.contact)
		self.connect(session_id, minutes_ago(10))
		self.end(session_id, ended_at=minutes_ago(5))
		crm = self.crm(session_id)
		self.assertEqual((crm.reference_doctype, crm.reference_docname), (CRM_DEAL, deal))
		self.assertEqual(crm.status, "Completed")
		self.assertEqual(self.tp(session_id).status, "Completed")

	def test_a_consumed_grant_makes_the_staff_user_the_receiver_on_both_rows(self) -> None:
		session_id, _session = self.session()
		ticket = self.session_ticket(session_id)
		staff = self.residue.user("s17staff", ["Sales User"])
		self.grant(session_id, ticket, staff.user)
		self.connect(session_id, minutes_ago(10))
		self.end(session_id, ended_at=minutes_ago(5), staff_user=staff.user)
		tp, crm = self.tp(session_id), self.crm(session_id)
		self.assertEqual((tp.receiver, crm.receiver), (staff.user, staff.user))
		self.assertEqual((tp.status, crm.status), ("Completed", "Completed"))


class TestCallLogReferenceAndReceiverRefusals(CallLogTestCase):
	"""call-logs.md §4: no CRM Deal reference when two Deals list the Contact, and no receiver unless a
	consumed grant of this session admitted the staff user."""

	def test_two_crm_deals_listing_the_contact_leave_the_reference_empty(self) -> None:
		session_id, _session = self.verified_session()
		self.deal_listing(self.contact)
		self.deal_listing(self.contact)
		self.connect(session_id, minutes_ago(10))
		self.end(session_id, ended_at=minutes_ago(5))
		crm = self.crm(session_id)
		self.assertFalse(crm.reference_doctype)  # two Deals: none is singled out
		self.assertFalse(crm.reference_docname)
		self.assertEqual((self.tp(session_id).status, crm.status), ("Completed", "Completed"))

	def assert_not_admitted(self, status: str, *, for_other_session: bool = False) -> None:
		"""A staff user holds a grant with ``status``; the end of this call names that user and is refused."""
		session_id, _session = self.session()
		grant_session = self.session()[0] if for_other_session else session_id
		staff = self.residue.user(f"s17{status}", ["Sales User"])
		self.grant(grant_session, self.session_ticket(grant_session), staff.user, status=status)
		self.connect(session_id, minutes_ago(10))
		with self.assertRaises(PolicyRefused):
			self.end(session_id, ended_at=minutes_ago(5), staff_user=staff.user)
		# Refused before the first write: both rows stay In Progress.
		self.assertEqual(self.tp(session_id).status, "In Progress")
		self.assertEqual(self.crm(session_id).status, "In Progress")

	def test_a_pending_grant_does_not_admit_the_staff_user(self) -> None:
		self.assert_not_admitted("pending")

	def test_a_revoked_grant_does_not_admit_the_staff_user(self) -> None:
		self.assert_not_admitted("revoked")

	def test_a_consumed_grant_of_another_session_does_not_admit_the_staff_user(self) -> None:
		self.assert_not_admitted("consumed", for_other_session=True)


class TestCallLogFinalize(CallLogTestCase):
	"""call-logs.md §4: ``_finalize`` retries once on a timestamp race, then ``db_set``s the fields."""

	def racing_saves(self, failures: int) -> list[str]:
		"""The first ``failures`` document saves raise a timestamp race; every other save is the real one."""
		real_save = Document.save
		attempts: list[str] = []

		def racing_save(doc: Any, *args: Any, **kwargs: Any) -> Any:
			attempts.append(doc.doctype)
			if len(attempts) <= failures:
				raise frappe.TimestampMismatchError
			return real_save(doc, *args, **kwargs)

		patcher = patch.object(Document, "save", racing_save)
		patcher.start()
		self.addCleanup(patcher.stop)
		return attempts

	def test_a_timestamp_race_is_retried_once_and_then_saved(self) -> None:
		session_id = self.new_session()
		self.connect(session_id, minutes_ago(10))
		attempts = self.racing_saves(1)
		self.end(session_id, ended_at=minutes_ago(5))
		self.assertEqual(attempts[:2], [CALL_LOG, CALL_LOG])  # the raced save, then its retry
		tp = self.tp(session_id)
		self.assertEqual((tp.status, int(tp.duration)), ("Completed", 300))

	def test_two_races_fall_back_to_db_set_of_the_final_fields(self) -> None:
		session_id = self.new_session()
		self.connect(session_id, minutes_ago(10))
		attempts = self.racing_saves(99)
		self.end(session_id, ended_at=minutes_ago(5))
		# One try and one retry per row, then the scalar fields are written with db_set.
		self.assertEqual(attempts.count(CALL_LOG), 2)
		self.assertEqual(attempts.count(CRM_CALL_LOG), 2)
		tp, crm = self.tp(session_id), self.crm(session_id)
		self.assertEqual((tp.status, crm.status), ("Completed", "Completed"))
		self.assertEqual((int(tp.duration), int(crm.duration)), (300, 300))
		self.assertIsNotNone(tp.end_time)
		self.assertIsNotNone(crm.end_time)
