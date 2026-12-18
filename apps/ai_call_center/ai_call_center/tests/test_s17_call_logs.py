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
from frappe.utils import validate_phone_number

from ai_call_center import call_guard, events, hooks, insights_security
from ai_call_center.api import call_logs, calls
from ai_call_center.boundary import (
	PUBLISHED_METHODS,
	InvalidRequest,
	PolicyRefused,
	ProtectedRecordError,
	trusted_write,
)
from ai_call_center.flow_transport import FLOW_RESULT_FIELDS
from ai_call_center.sessions import AI_TRUSTED_RUNTIME
from ai_call_center.tests.support import unique
from ai_call_center.tests.test_call01_log_call import CALL_ID_PREFIX, CALL_LOG, CallTestCase, SUMMARY_TEXT

CRM_CALL_LOG = call_logs.CRM_CALL_LOG
CRM_PREFIX = call_logs.CRM_PREFIX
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

	def test_start_timestamp_is_optional_only_for_the_end_repair(self) -> None:
		self.assertTrue(calls._timestamp().required)
		self.assertFalse(calls._timestamp(required=False).required)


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
		self.assertIn("ai_call_center.api.call_logs.start_call_log", PUBLISHED_METHODS)
		self.assertIn("ai_call_center.api.call_logs.end_call_log", PUBLISHED_METHODS)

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
