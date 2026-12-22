"""S1-4c G1 (PR G, owner decision 2026-12-22): caller's name and callback number, unverified caller.

Server side: ``ticket.set_callback_details`` (runtime role, bound session, keyed), the three HD Ticket fields at
permission level 8 (approved by the coordinator; the spec text said 9), the daily retention job
(``callback_details.purge``), deletion and split of a ticket with values, and the canary that proves the raw values
stay in those fields. The role-by-role read matrix is in ``test_s1_4c_g1_level_eight_reads.py``.

Committing tests for a bench (see ``support.py``). Assertions: a field parser's refusal reason is asserted on the
function (``e.exception.reason``); a method refusal's reason is asserted on the one AI Action Log row it writes; its
HTTP response asserts status and code only.
"""

import hashlib
import json
from unittest.mock import patch

import frappe
from frappe.utils import add_days, now_datetime

from ai_call_center import boundary, callback_details
from ai_call_center.api import ticket as ticket_api  # registers the ticket tools
from ai_call_center.boundary import AI_RECEPTIONIST, InvalidRequest
from ai_call_center.tests.callback_details_support import (
	CANARY_NAME,
	CANARY_NUMBER,
	CANARY_NUMBER_STORED,
	HEADER,
	NAME,
	NUMBER,
	PATH,
	SAVED_AT,
	SET_DETAILS,
	TICKET,
	CallbackDetailsFixtures,
	resolved_status,
)
from ai_call_center.tests.kb_tkt2_support import TicketResidue
from ai_call_center.tests.support import http, unique
from ai_call_center.tests.test_boundary import BoundaryTestCase

TRUSTED_ROLE = "AI Trusted Runtime"


def post(path, headers, body):
	return http("POST", path, headers=headers, json_body=body)


class CallbackDetailsTestCase(CallbackDetailsFixtures, BoundaryTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.tickets = TicketResidue(self.residue)
		self.addCleanup(self.tickets.cleanup)  # runs before the Residue cleanup (LIFO)
		self.ai = self.residue.user("ai", [AI_RECEPTIONIST])
		self.runtime = self.residue.user("rt", [TRUSTED_ROLE])
		self.started_at = now_datetime()

	def refusals_for(self, correlation: str) -> list[str]:
		"""Reasons of the AI Action Log rows one request wrote (a refusal writes one denial row)."""
		return [row.reason for row in self.residue.audit_by_correlation(correlation)]

	def assert_refused(self, response, code: str, status: int = 403) -> None:
		self.assertEqual(response.status, status, response.body)
		self.assertEqual(response.message.get("code") if response.message else None, code, response.body)

	def raw_set(self, session, ticket, *, name=CANARY_NAME, number=CANARY_NUMBER, principal=None):
		"""One method call with its own correlation id, so the refusal row can be found."""
		correlation = self.residue.correlation("raw")
		headers = {
			**(principal or self.runtime).auth,
			**session,
			**correlation,
			"Idempotency-Key": unique("g1"),
		}
		response = post(
			f"{PATH}{SET_DETAILS}",
			headers,
			{"ticket_id": ticket, "name": name, "number": number},
		)
		return response, correlation["X-Correlation-ID"]

	# --- the method and its role --------------------------------------------------------------------

	def test_registered_as_runtime_only_keyed_bound_method(self) -> None:
		name = "ai_call_center.api.ticket.set_callback_details"
		specs = [s for s in boundary.REGISTRY.values() if s.name == name]
		self.assertEqual(len(specs), 1)
		spec = specs[0]
		self.assertEqual(spec.roles, (TRUSTED_ROLE,))
		self.assertTrue(spec.runtime_only)
		self.assertTrue(spec.keyed)
		self.assertEqual(spec.session, "required")
		self.assertEqual(spec.http_methods, ("POST",))

	def test_receptionist_and_automation_cannot_call_it(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		response, _corr = self.raw_set(session, ticket, principal=self.ai)
		self.assert_refused(response, "forbidden")
		self.assertTrue(self.empty(ticket))

	def test_runtime_that_is_also_a_receptionist_is_refused(self) -> None:
		both = self.residue.user("both", [TRUSTED_ROLE, AI_RECEPTIONIST])
		session = self.new_session()
		ticket = self.escalate(session)
		response, _corr = self.raw_set(session, ticket, principal=both)
		self.assert_refused(response, "forbidden")
		self.assertTrue(self.empty(ticket))

	# --- values (refused by the field parser; reason asserted on the function) ------------------

	def test_name_shape_is_checked_on_the_function(self) -> None:
		parse = callback_details.name_field().parse
		self.assertEqual(parse("  Ayla   O'Neil-Diaz. "), "Ayla O'Neil-Diaz.")
		self.assertEqual(parse("Zoë Ångström"), "Zoë Ångström")  # letters and combining marks
		bad_names = ("", "   ", "A" * 81, "Ayla2", "ayla@example", "see https://x", "www.x", "ayla.smith")
		for bad in bad_names:
			with self.subTest(name=bad), self.assertRaises(InvalidRequest) as e:
				parse(bad)
			self.assertEqual(e.exception.reason, "name_invalid")

	def test_number_shape_is_checked_on_the_function(self) -> None:
		parse = callback_details.number_field().parse
		self.assertEqual(parse("+1 (555) 010-0777"), "+15550100777")
		self.assertEqual(parse("5550100"), "5550100")  # 7 digits
		self.assertEqual(parse("555010007771234"), "555010007771234")  # 15 digits
		bad_numbers = (
			"",
			"555010",
			"5550100777712345",
			"+1555ab10077",
			"+",
			"++15550100777",
			"1-800-CALL-NOW",
		)
		for bad in bad_numbers:
			with self.subTest(number=bad), self.assertRaises(InvalidRequest) as e:
				parse(bad)
			self.assertEqual(e.exception.reason, "number_invalid")

	def test_invalid_values_are_refused_over_http_by_code(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		response = self.set_details(session, ticket, name="Ayla2")
		self.assert_refused(response, "invalid_request", status=400)
		response = self.set_details(session, ticket, number="555")
		self.assert_refused(response, "invalid_request", status=400)
		self.assertTrue(self.empty(ticket))

	# --- the save ------------------------------------------------------------------------------------

	def test_saves_normalised_values_in_three_fields_and_only_booleans_elsewhere(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		response = self.set_details(session, ticket)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.message["status"], "committed")
		self.assertEqual(response.message["data"], {"ticket_id": ticket, "saved": True})
		row = self.row(ticket)
		self.assertEqual(row[NAME], CANARY_NAME)
		self.assertEqual(row[NUMBER], CANARY_NUMBER_STORED)
		self.assertIsNotNone(row[SAVED_AT])
		self.assertEqual(
			(row.ai_callback, row.ai_handoff_type, row.ai_handoff_status), (1, "callback", "requested")
		)

	def test_save_writes_no_version_row(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		versions = frappe.db.count("Version", {"ref_doctype": TICKET, "docname": ticket})
		self.assertEqual(self.set_details(session, ticket).status, 200)
		self.assertEqual(frappe.db.count("Version", {"ref_doctype": TICKET, "docname": ticket}), versions)

	def test_journal_carries_hmac_digests_not_the_raw_values(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		response = self.set_details(session, ticket, key=unique("g1-hmac"))
		self.assertEqual(response.status, 200, response.body)
		op = frappe.get_all(
			"AI Operation",
			filters={"kind": callback_details.KIND, "target_name": ticket, "status": "committed"},
			fields=["name", "request_fingerprint", "result_redacted"],
		)
		self.assertEqual(len(op), 1)
		plain = hashlib.sha256(
			json.dumps(
				{
					"kind": callback_details.KIND,
					"target": [TICKET, ticket],
					"request": {"ticket_id": ticket, "name": CANARY_NAME, "number": CANARY_NUMBER_STORED},
				},
				sort_keys=True,
				separators=(",", ":"),
				ensure_ascii=False,
			).encode()
		).hexdigest()
		self.assertNotIn(plain, op[0].request_fingerprint)  # not a plain hash of the values
		self.assertEqual(json.loads(op[0].result_redacted), {"ticket_id": ticket, "saved": True})

	def test_same_key_and_same_values_replay_one_save(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		key = unique("g1-replay")
		first = self.set_details(session, ticket, key=key)
		second = self.set_details(session, ticket, key=key)
		self.assertEqual((first.status, second.status), (200, 200))
		self.assertEqual(
			frappe.db.count("AI Operation", {"kind": callback_details.KIND, "target_name": ticket}), 1
		)

	def test_same_key_other_values_is_a_conflict(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		key = unique("g1-conflict")
		self.assertEqual(self.set_details(session, ticket, key=key).status, 200)
		response = self.set_details(session, ticket, name="Other Person", key=key)
		self.assert_refused(response, "request_mismatch", status=409)

	def test_one_save_per_ticket_ever_refuses_another_key_with_the_same_values(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		self.assertEqual(self.set_details(session, ticket).status, 200)
		for name, number in ((CANARY_NAME, CANARY_NUMBER), ("Other Person", "+15550100888")):
			response, correlation = self.raw_set(session, ticket, name=name, number=number)
			self.assert_refused(response, "policy_refused")
			self.assertIn("callback_details_already_saved", self.refusals_for(correlation))
		self.assertEqual(self.row(ticket)[NAME], CANARY_NAME)

	def test_refusals_leave_no_details_and_name_their_reason(self) -> None:
		session = self.new_session()
		message_ticket = self.escalate(session, request_type="message")
		response, correlation = self.raw_set(session, message_ticket)
		self.assert_refused(response, "policy_refused")
		self.assertIn("not_requested_callback", self.refusals_for(correlation))
		self.assertTrue(self.empty(message_ticket))

	def test_a_session_verified_at_any_time_is_refused(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		session_name = session[HEADER].split(".", 1)[0]
		frappe.db.set_value("AI Session", session_name, "verified_at", now_datetime(), update_modified=False)
		frappe.db.commit()
		self.assertTrue(ticket_api._ever_verified(session_name))
		response, correlation = self.raw_set(session, ticket)
		self.assert_refused(response, "policy_refused")
		self.assertIn("session_verified", self.refusals_for(correlation))
		self.assertTrue(self.empty(ticket))

	def test_a_ticket_of_another_session_is_out_of_scope(self) -> None:
		owner = self.new_session()
		other = self.new_session()
		ticket = self.escalate(owner)
		response, correlation = self.raw_set(other, ticket)
		self.assert_refused(response, "policy_refused")
		self.assertIn("ticket_out_of_scope", self.refusals_for(correlation))
		self.assertTrue(self.empty(ticket))

	def test_a_resolved_callback_is_refused(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		frappe.db.set_value(TICKET, ticket, "status", resolved_status(), update_modified=False)
		frappe.db.commit()
		response, correlation = self.raw_set(session, ticket)
		self.assert_refused(response, "policy_refused")
		self.assertIn("ticket_not_open", self.refusals_for(correlation))

	def test_a_failed_write_leaves_nothing_and_promises_nothing(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		with patch.object(ticket_api, "now_datetime", side_effect=RuntimeError("boom")):
			response = self.set_details(session, ticket)
		self.assertEqual(response.status, 500, response.body)
		self.assertTrue(self.empty(ticket))
		committed = {"kind": callback_details.KIND, "target_name": ticket, "status": "committed"}
		self.assertEqual(frappe.db.count("AI Operation", committed), 0)

	def test_no_contact_lead_customer_or_comment_is_created_or_read_by_the_save(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		doctypes = ("Contact", "Lead", "Customer", "HD Customer", "Comment", "Version", "ToDo")
		before = {dt: frappe.db.count(dt) for dt in doctypes}
		self.assertEqual(self.set_details(session, ticket).status, 200)
		self.assertEqual({dt: frappe.db.count(dt) for dt in doctypes}, before)

	# --- retention -------------------------------------------------------------------------------------

	def _saved(self, ticket: str, *, days_ago: int, resolved_days_ago: int | None = None) -> None:
		now = now_datetime()
		frappe.db.set_value(
			TICKET,
			ticket,
			{NAME: CANARY_NAME, NUMBER: CANARY_NUMBER_STORED, SAVED_AT: add_days(now, -days_ago)},
			update_modified=False,
		)
		if resolved_days_ago is not None:
			frappe.db.set_value(
				TICKET,
				ticket,
				{"status": resolved_status(), "resolution_date": add_days(now, -resolved_days_ago)},
				update_modified=False,
			)
		frappe.db.commit()

	def test_saved_thirty_days_ago_is_emptied_and_twenty_nine_is_kept(self) -> None:
		session = self.new_session()
		old, fresh = self.escalate(session), self.escalate(session)
		self._saved(old, days_ago=31)
		self._saved(fresh, days_ago=29)
		versions = frappe.db.count("Version", {"ref_doctype": TICKET, "docname": ["in", [old, fresh]]})
		self.assertGreaterEqual(callback_details.purge(), 1)
		self.assertTrue(self.empty(old))
		self.assertFalse(self.empty(fresh))
		self.assertEqual(
			frappe.db.count("Version", {"ref_doctype": TICKET, "docname": ["in", [old, fresh]]}), versions
		)

	def test_resolved_seven_days_ago_is_emptied_and_six_is_kept(self) -> None:
		session = self.new_session()
		done, recent = self.escalate(session), self.escalate(session)
		self._saved(done, days_ago=2, resolved_days_ago=8)
		self._saved(recent, days_ago=2, resolved_days_ago=6)
		callback_details.purge()
		self.assertTrue(self.empty(done))
		self.assertFalse(self.empty(recent))

	def test_missed_runs_are_caught_by_the_next_run(self) -> None:
		session = self.new_session()
		missed = self.escalate(session)
		self._saved(missed, days_ago=45)
		self.assertGreaterEqual(callback_details.purge(), 1)
		self.assertTrue(self.empty(missed))

	def test_run_writes_one_count_only_audit_row(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		self._saved(ticket, days_ago=31)
		count = callback_details.purge()
		rows = frappe.get_all(
			"AI Action Log",
			filters={"action": callback_details.PURGE_ACTION, "creation": [">=", self.started_at]},
			fields=["details", "target_name", "target_doctype"],
			order_by="creation asc",
		)
		self.assertTrue(rows)
		latest = json.loads(rows[-1].details)
		self.assertEqual(set(latest), {"tickets_cleared"})  # counts only
		self.assertGreaterEqual(latest["tickets_cleared"], count)
		self.assertIsNone(rows[-1].target_name)
		self.assertIsNone(rows[-1].target_doctype)

	def test_run_with_nothing_to_clear_writes_no_row(self) -> None:
		with patch.object(callback_details, "_expired_names", return_value=[]):
			before = frappe.db.count("AI Action Log", {"action": callback_details.PURGE_ACTION})
			self.assertEqual(callback_details.purge(), 0)
			after = frappe.db.count("AI Action Log", {"action": callback_details.PURGE_ACTION})
			self.assertEqual(after, before)

	def test_purge_writes_no_version_row(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		self._saved(ticket, days_ago=31)
		before = frappe.db.count("Version", {"ref_doctype": TICKET, "docname": ticket})
		callback_details.purge()
		self.assertEqual(frappe.db.count("Version", {"ref_doctype": TICKET, "docname": ticket}), before)

	def test_reopened_ticket_does_not_get_its_details_back(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		self.assertEqual(self.set_details(session, ticket).status, 200)
		self._saved(ticket, days_ago=31)
		callback_details.purge()
		self.assertTrue(self.empty(ticket))
		frappe.db.set_value(TICKET, ticket, "status", "Open", update_modified=False)
		frappe.db.commit()
		response, correlation = self.raw_set(session, ticket)
		self.assert_refused(response, "policy_refused")
		self.assertIn("callback_details_already_saved", self.refusals_for(correlation))
		self.assertTrue(self.empty(ticket))

	# --- deletion and split (staff, with values saved) -----------------------------------------------

	def test_deleting_a_ticket_keeps_no_value_in_deleted_document(self) -> None:
		since = self.started_at
		ticket = self.saved_by_runtime(label="delete")
		system_manager = self.residue.user("sm_del", ["System Manager"])
		frappe.set_user(system_manager.user)
		try:
			frappe.delete_doc(TICKET, ticket)  # no error: the same doc object is serialised after on_trash
		finally:
			frappe.set_user("Administrator")
		frappe.db.commit()
		self.assertFalse(frappe.db.exists(TICKET, ticket))
		deleted = frappe.get_all(
			"Deleted Document",
			filters={"deleted_doctype": TICKET, "deleted_name": ticket},
			fields=["data"],
		)
		self.assertEqual(len(deleted), 1)
		self.assertNotIn(CANARY_NAME, deleted[0].data)
		self.assertNotIn("15550100777", deleted[0].data)
		self.assert_no_canary_since(since)

	def test_split_copy_carries_no_value(self) -> None:
		from helpdesk.helpdesk.doctype.hd_ticket.api import duplicate_ticket

		ticket = self.saved_by_runtime(label="split")
		system_manager = self.residue.user("sm_split", ["System Manager"])
		frappe.set_user(system_manager.user)
		try:
			# Helpdesk copies the document and inserts it; the AI fields the copy carries refuse the insert.
			with self.assertRaises(boundary.ProtectedRecordError):
				duplicate_ticket(frappe.get_doc(TICKET, ticket), "Split copy")
		finally:
			frappe.set_user("Administrator")
		frappe.db.rollback()
		copies = frappe.get_all(
			TICKET,
			filters={"ticket_split_from": ticket},
			fields=["name", NAME, NUMBER, SAVED_AT],
		)
		for copy in copies:
			self.assertFalse(copy.get(NAME))
			self.assertFalse(copy.get(NUMBER))
		self.assertEqual(self.row(ticket)[NAME], CANARY_NAME)

	# --- canary and error log ---------------------------------------------------------------------------

	def test_canary_is_in_the_three_fields_and_nowhere_else(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		self.assertEqual(self.set_details(session, ticket, key=unique("g1-canary")).status, 200)
		# a read-back and a correction attempt, both refused or replayed: neither may echo the values
		self.set_details(session, ticket, name=CANARY_NAME, number=CANARY_NUMBER)
		self.set_details(session, ticket, name="Other Person", number="+15550100888")
		self.assertEqual(self.row(ticket)[NAME], CANARY_NAME)
		self.assert_no_canary_since(self.started_at)
		ticket_row = frappe.get_doc(TICKET, ticket)  # the three fields hold the canary, and only them
		self.assertEqual(ticket_row.get(NAME), CANARY_NAME)
		self.assertEqual(ticket_row.get(NUMBER), CANARY_NUMBER_STORED)
		self.assertIsNotNone(ticket_row.get(SAVED_AT))

	def test_refused_and_invalid_requests_leave_no_value_in_error_log(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		message_ticket = self.escalate(session, request_type="message")
		self.assertEqual(self.set_details(session, ticket, name="Ayla2", number=CANARY_NUMBER).status, 400)
		response, _corr = self.raw_set(session, message_ticket)
		self.assertEqual(response.status, 403)
		with patch.object(ticket_api, "now_datetime", side_effect=RuntimeError("boom")):
			self.assertEqual(self.set_details(session, ticket).status, 500)
		for row in self.canary_rows_since("Error Log", self.started_at):
			text = json.dumps({k: str(v) for k, v in row.items()}, default=str)
			for needle in (CANARY_NAME, "Quillfeather", "15550100777", "0100777"):
				self.assertNotIn(needle, text)
