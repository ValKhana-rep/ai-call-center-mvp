"""S1-4c G1 (PR G, owner decision 2026-12-22): caller's name and callback number, unverified caller.

Server side only: ``ticket.set_callback_details`` (runtime role, bound session, keyed), the three HD Ticket
fields at permission level 9, the daily retention job (``callback_details.purge``), and the canary that
proves the raw values stay in those fields. Committing tests for a bench (see ``support.py``).

Assertions: a field parser's refusal reason is asserted on the function (``e.exception.reason``). A method
refusal's reason is asserted on the one AI Action Log row it writes; its HTTP response asserts status and
code only.
"""

import hashlib
import json
from unittest.mock import patch

import frappe
from frappe.client import set_value as client_set_value
from frappe.utils import add_days, now_datetime

from ai_call_center import boundary, callback_details, nod_access, sessions
from ai_call_center.api import ticket as ticket_api  # registers the ticket tools
from ai_call_center.boundary import AI_RECEPTIONIST, InvalidRequest
from ai_call_center.tests.kb_tkt2_support import TicketResidue
from ai_call_center.tests.kb_tkt2_support import tool as raw_tool
from ai_call_center.tests.support import http, unique
from ai_call_center.tests.test_boundary import BoundaryTestCase

TICKET = "HD Ticket"
TRUSTED_ROLE = sessions.AI_TRUSTED_RUNTIME
HEADER = sessions.SESSION_HEADER
PATH = "/api/method/ai_call_center.api.ticket."
SET_DETAILS = "set_callback_details"
NAME = callback_details.NAME_FIELD
NUMBER = callback_details.NUMBER_FIELD
SAVED_AT = callback_details.SAVED_AT_FIELD
# One canary, made-up data only. The normalised number is what the server stores.
CANARY_NAME = "Marisol Quillfeather"
CANARY_NUMBER = "+1 555 010 0777"
CANARY_NUMBER_STORED = "+15550100777"
CANARY_DOCTYPES = (
	"AI Operation",
	"AI Operation Event",
	"AI Action Log",
	"AI Event Delivery",
	"Comment",
	"Version",
	"Notification Log",
	"Error Log",
	"ToDo",
)


def _resolved_status() -> str:
	name = frappe.db.get_value("HD Ticket Status", {"category": "Resolved"}, "name")
	assert name, "a Resolved HD Ticket Status exists on a Helpdesk site"
	return str(name)


class CallbackDetailsTestCase(BoundaryTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.tickets = TicketResidue(self.residue)
		self.addCleanup(self.tickets.cleanup)  # runs before the Residue cleanup (LIFO)
		self.ai = self.residue.user("ai", [AI_RECEPTIONIST])
		self.runtime = self.residue.user("rt", [TRUSTED_ROLE])
		self.started_at = now_datetime()

	# --- fixtures -----------------------------------------------------------------------------------

	def new_session(self) -> dict[str, str]:
		"""An anonymous session the trusted runtime starts for the test receptionist (as in handoff tests)."""
		frappe.set_user(self.runtime.user)
		try:
			_doc, credential = sessions.start_session(
				channel="simulated", external_session_ref=unique("ref"), service_user=self.ai.user
			)
			frappe.db.commit()
		finally:
			frappe.set_user("Administrator")
		return {HEADER: credential}

	def escalate(self, session: dict[str, str], request_type: str = "callback") -> str:
		"""The receptionist requests a callback in ``session``: unlinked ticket, status ``requested``."""
		response = raw_tool(
			self.ai,
			"escalate",
			{"request_type": request_type, "summary": unique("callback")},
			session=session,
		)
		self.assertEqual(response.status, 200, response.body)
		name = str(response.message["data"]["ticket_id"])
		self.tickets.tickets.add(name)
		return name

	def set_details(
		self,
		session: dict[str, str],
		ticket: str,
		name: str = CANARY_NAME,
		number: str = CANARY_NUMBER,
		*,
		key: str | None = None,
	):
		return self.runtime_call(
			SET_DETAILS,
			{"ticket_id": ticket, "name": name, "number": number},
			session=session,
			keyed=True,
			key=key,
		)

	def runtime_call(self, method, body, *, session, keyed=False, key=None, principal=None):
		headers = {**(principal or self.runtime).auth, **session, **self.residue.correlation("g1")}
		if keyed:
			headers["Idempotency-Key"] = key or unique("key")
		return boundary_http_post(f"{PATH}{method}", headers, body)

	def row(self, ticket: str):
		frappe.db.rollback()  # fresh snapshot: the request committed in another connection
		return frappe.db.get_value(
			TICKET,
			ticket,
			[NAME, NUMBER, SAVED_AT, "ai_callback", "ai_handoff_type", "ai_handoff_status", "status"],
			as_dict=True,
		)

	def refusals_for(self, correlation: str) -> list[str]:
		"""Reasons of the AI Action Log rows one request wrote (a refusal writes one denial row)."""
		return [row.reason for row in self.residue.audit_by_correlation(correlation)]

	def assert_refused(self, response, code: str, status: int = 403) -> None:
		self.assertEqual(response.status, status, response.body)
		self.assertEqual(response.message.get("code") if response.message else None, code, response.body)

	# --- the method and its role --------------------------------------------------------------------

	def test_registered_as_runtime_only_keyed_bound_method(self) -> None:
		name = "ai_call_center.api.ticket.set_callback_details"
		specs = [s for s in boundary.REGISTRY.values() if s.name == name]
		self.assertEqual(len(specs), 1)
		spec = specs[0]
		self.assertEqual(spec.roles, (TRUSTED_ROLE,))
		self.assertTrue(spec.runtime_only)
		self.assertTrue(spec.keyed)
		self.assertEqual(spec.session, sessions.REQUIRED)
		self.assertEqual(spec.http_methods, ("POST",))

	def test_receptionist_and_automation_cannot_call_it(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		response = self.runtime_call(
			SET_DETAILS,
			{"ticket_id": ticket, "name": CANARY_NAME, "number": CANARY_NUMBER},
			session=session,
			keyed=True,
			principal=self.ai,
		)
		self.assert_refused(response, "forbidden")
		self.assertFalse(self.row(ticket)[NAME])

	def test_runtime_that_is_also_a_receptionist_is_refused(self) -> None:
		both = self.residue.user("both", [TRUSTED_ROLE, AI_RECEPTIONIST])
		session = self.new_session()
		ticket = self.escalate(session)
		response = self.runtime_call(
			SET_DETAILS,
			{"ticket_id": ticket, "name": CANARY_NAME, "number": CANARY_NUMBER},
			session=session,
			keyed=True,
			principal=both,
		)
		self.assert_refused(response, "forbidden")
		self.assertFalse(self.row(ticket)[NAME])

	# --- values (refused by the field parser, reason asserted on the function) -----------------------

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
		for bad in ("", "555010", "5550100777712345", "+1555ab10077", "+", "++15550100777", "1-800-CALL-NOW"):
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
		self.assertFalse(self.row(ticket)[NAME])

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

	def test_second_save_with_other_values_and_another_key_is_refused(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		self.assertEqual(self.set_details(session, ticket).status, 200)
		correlation = self.residue.correlation("second")
		headers = {**self.runtime.auth, **session, **correlation, "Idempotency-Key": unique("g1-second")}
		response = boundary_http_post(
			f"{PATH}{SET_DETAILS}",
			headers,
			{"ticket_id": ticket, "name": "Other Person", "number": "+15550100888"},
		)
		self.assert_refused(response, "policy_refused")
		self.assertIn("callback_details_already_saved", self.refusals_for(correlation["X-Correlation-ID"]))
		self.assertEqual(self.row(ticket)[NAME], CANARY_NAME)

	def test_refusals_leave_no_details_and_name_their_reason(self) -> None:
		session = self.new_session()
		message_ticket = self.escalate(session, request_type="message")
		correlation = self.residue.correlation("notcallback")
		headers = {**self.runtime.auth, **session, **correlation, "Idempotency-Key": unique("g1-nc")}
		response = boundary_http_post(
			f"{PATH}{SET_DETAILS}",
			headers,
			{"ticket_id": message_ticket, "name": CANARY_NAME, "number": CANARY_NUMBER},
		)
		self.assert_refused(response, "policy_refused")
		self.assertIn("not_requested_callback", self.refusals_for(correlation["X-Correlation-ID"]))
		self.assertFalse(self.row(message_ticket)[NAME])

	def test_a_session_verified_at_any_time_is_refused(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		session_name = session[HEADER].split(".", 1)[0]
		frappe.db.set_value("AI Session", session_name, "verified_at", now_datetime(), update_modified=False)
		frappe.db.commit()
		self.assertTrue(ticket_api._ever_verified(session_name))
		correlation = self.residue.correlation("verified")
		headers = {**self.runtime.auth, **session, **correlation, "Idempotency-Key": unique("g1-v")}
		response = boundary_http_post(
			f"{PATH}{SET_DETAILS}",
			headers,
			{"ticket_id": ticket, "name": CANARY_NAME, "number": CANARY_NUMBER},
		)
		self.assert_refused(response, "policy_refused")
		self.assertIn("session_verified", self.refusals_for(correlation["X-Correlation-ID"]))
		self.assertFalse(self.row(ticket)[NAME])

	def test_a_ticket_of_another_session_is_out_of_scope(self) -> None:
		owner = self.new_session()
		other = self.new_session()
		ticket = self.escalate(owner)
		correlation = self.residue.correlation("foreign")
		headers = {**self.runtime.auth, **other, **correlation, "Idempotency-Key": unique("g1-f")}
		response = boundary_http_post(
			f"{PATH}{SET_DETAILS}",
			headers,
			{"ticket_id": ticket, "name": CANARY_NAME, "number": CANARY_NUMBER},
		)
		self.assert_refused(response, "policy_refused")
		self.assertIn("ticket_out_of_scope", self.refusals_for(correlation["X-Correlation-ID"]))
		self.assertFalse(self.row(ticket)[NAME])

	def test_a_resolved_callback_is_refused(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		frappe.db.set_value(TICKET, ticket, "status", _resolved_status(), update_modified=False)
		frappe.db.commit()
		correlation = self.residue.correlation("resolved")
		headers = {**self.runtime.auth, **session, **correlation, "Idempotency-Key": unique("g1-r")}
		response = boundary_http_post(
			f"{PATH}{SET_DETAILS}",
			headers,
			{"ticket_id": ticket, "name": CANARY_NAME, "number": CANARY_NUMBER},
		)
		self.assert_refused(response, "policy_refused")
		self.assertIn("ticket_not_open", self.refusals_for(correlation["X-Correlation-ID"]))

	def test_a_failed_write_leaves_nothing_and_promises_nothing(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		with patch.object(ticket_api, "now_datetime", side_effect=RuntimeError("boom")):
			response = self.set_details(session, ticket)
		self.assertEqual(response.status, 500, response.body)
		row = self.row(ticket)
		self.assertFalse(row[NAME])
		self.assertFalse(row[NUMBER])
		self.assertFalse(row[SAVED_AT])
		committed = {"kind": callback_details.KIND, "target_name": ticket, "status": "committed"}
		self.assertEqual(frappe.db.count("AI Operation", committed), 0)

	def test_no_contact_lead_customer_or_comment_is_created_or_read_by_the_save(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		doctypes = ("Contact", "Lead", "Customer", "HD Customer", "Comment", "Version", "ToDo")
		before = {dt: frappe.db.count(dt) for dt in doctypes}
		self.assertEqual(self.set_details(session, ticket).status, 200)
		self.assertEqual({dt: frappe.db.count(dt) for dt in doctypes}, before)

	# --- staff and read permissions (level 9) -----------------------------------------------------

	def test_fields_sit_at_level_nine_with_the_contact_level(self) -> None:
		meta = frappe.get_meta(TICKET)
		for fieldname in (NAME, NUMBER, SAVED_AT):
			field = meta.get_field(fieldname)
			self.assertIsNotNone(field, fieldname)
			self.assertEqual(field.permlevel, 9, fieldname)
			self.assertEqual((field.read_only, field.no_copy), (1, 1), fieldname)
			self.assertFalse(field.in_list_view, fieldname)
			self.assertFalse(field.in_global_search, fieldname)
			self.assertTrue(field.print_hide, fieldname)
		self.assertEqual(frappe.get_meta(TICKET).get_field("contact").permlevel, 9)

	def test_only_level_nine_roles_read_the_fields(self) -> None:
		readers = nod_access.protected_level_roles()
		self.assertNotIn(nod_access.SUPERVISOR_ROLE, readers)
		self.assertNotIn(nod_access.MANAGER_ROLE, readers)

	def test_role_without_level_nine_gets_no_value_through_list_and_get(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		self.assertEqual(self.set_details(session, ticket).status, 200)
		supervisor = self.residue.user("sup", [nod_access.SUPERVISOR_ROLE])
		frappe.set_user(supervisor.user)
		try:
			rows = frappe.get_list(
				TICKET,
				filters={"name": ticket},
				fields=["name", NAME, NUMBER, SAVED_AT],
				ignore_permissions=False,
			)
			for row in rows:  # restricted by the Nod read lock: typically no row at all
				self.assertFalse(row.get(NAME))
				self.assertFalse(row.get(NUMBER))
			try:
				doc = frappe.get_doc(TICKET, ticket)
			except frappe.PermissionError:
				doc = None
			if doc is not None:
				self.assertFalse(doc.get(NAME))
				self.assertFalse(doc.get(NUMBER))
		finally:
			frappe.set_user("Administrator")

	def test_staff_cannot_edit_the_fields_by_save_or_set_value(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		self.assertEqual(self.set_details(session, ticket).status, 200)
		doc = frappe.get_doc(TICKET, ticket)
		doc.set(NAME, "Someone Else")
		with self.assertRaises(boundary.ProtectedRecordError):
			doc.save(ignore_permissions=True)
		frappe.db.rollback()
		with self.assertRaises(boundary.ProtectedRecordError):
			client_set_value(TICKET, ticket, NUMBER, "+15550100999")
		frappe.db.rollback()
		self.assertEqual(self.row(ticket)[NAME], CANARY_NAME)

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
				{"status": _resolved_status(), "resolution_date": add_days(now, -resolved_days_ago)},
				update_modified=False,
			)
		frappe.db.commit()

	def _empty(self, ticket: str) -> bool:
		row = self.row(ticket)
		return not (row[NAME] or row[NUMBER] or row[SAVED_AT])

	def test_saved_thirty_days_ago_is_emptied_and_twenty_nine_is_kept(self) -> None:
		session = self.new_session()
		old, fresh = self.escalate(session), self.escalate(session)
		self._saved(old, days_ago=31)
		self._saved(fresh, days_ago=29)
		versions = frappe.db.count("Version", {"ref_doctype": TICKET, "docname": ["in", [old, fresh]]})
		self.assertGreaterEqual(callback_details.purge(), 1)
		self.assertTrue(self._empty(old))
		self.assertFalse(self._empty(fresh))
		self.assertEqual(
			frappe.db.count("Version", {"ref_doctype": TICKET, "docname": ["in", [old, fresh]]}), versions
		)

	def test_resolved_seven_days_ago_is_emptied_and_six_is_kept(self) -> None:
		session = self.new_session()
		done, recent = self.escalate(session), self.escalate(session)
		self._saved(done, days_ago=2, resolved_days_ago=8)
		self._saved(recent, days_ago=2, resolved_days_ago=6)
		callback_details.purge()
		self.assertTrue(self._empty(done))
		self.assertFalse(self._empty(recent))

	def test_missed_runs_are_caught_by_the_next_run(self) -> None:
		session = self.new_session()
		missed = self.escalate(session)
		self._saved(missed, days_ago=45)
		self.assertGreaterEqual(callback_details.purge(), 1)
		self.assertTrue(self._empty(missed))

	def test_run_writes_one_count_only_audit_row(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		self._saved(ticket, days_ago=31)
		count = callback_details.purge()
		rows = frappe.get_all(
			"AI Action Log",
			filters={"action": callback_details.PURGE_ACTION, "creation": [">=", self.started_at]},
			fields=["details", "target_name", "target_doctype", "allowed_diff"],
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
		self.assertTrue(self._empty(ticket))
		frappe.db.set_value(TICKET, ticket, "status", "Open", update_modified=False)
		frappe.db.commit()
		correlation = self.residue.correlation("reopen")
		headers = {**self.runtime.auth, **session, **correlation, "Idempotency-Key": unique("g1-re")}
		response = boundary_http_post(
			f"{PATH}{SET_DETAILS}",
			headers,
			{"ticket_id": ticket, "name": CANARY_NAME, "number": CANARY_NUMBER},
		)
		self.assert_refused(response, "policy_refused")
		self.assertIn("callback_details_already_saved", self.refusals_for(correlation["X-Correlation-ID"]))
		self.assertTrue(self._empty(ticket))

	# --- canary: one name and number, searched for in every stored and emitted place ----------------

	def test_canary_is_in_the_three_fields_and_nowhere_else(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		self.assertEqual(self.set_details(session, ticket, key=unique("g1-canary")).status, 200)
		# a read-back and a correction attempt, both refused or replayed: neither may echo the values
		self.set_details(session, ticket, name=CANARY_NAME, number=CANARY_NUMBER)
		self.set_details(session, ticket, name="Other Person", number="+15550100888")
		self.assertEqual(self.row(ticket)[NAME], CANARY_NAME)

		needles = (CANARY_NAME, "Quillfeather", "15550100777", "0100777")
		for doctype in CANARY_DOCTYPES:
			rows = frappe.get_all(
				doctype,
				filters={"creation": [">=", self.started_at]},
				fields=["*"],
			)
			text = json.dumps([{k: str(v) for k, v in row.items()} for row in rows], default=str)
			for needle in needles:
				self.assertNotIn(needle, text, f"{needle!r} found in {doctype}")
		# the three fields hold the canary, and only them
		ticket_row = frappe.get_doc(TICKET, ticket)
		self.assertEqual(ticket_row.get(NAME), CANARY_NAME)
		self.assertEqual(ticket_row.get(NUMBER), CANARY_NUMBER_STORED)
		self.assertIsNotNone(ticket_row.get(SAVED_AT))

	# --- customer (condition 4): a customer linked to the ticket later must not see the fields ------

	def test_linked_customer_does_not_see_the_fields_through_the_document_api(self) -> None:
		"""Condition 4 (see the report): a Website User with the Customer role, linked to the ticket by staff,
		reads it through the portal's document route. The fields must not come back."""
		session = self.new_session()
		ticket = self.escalate(session)
		self.assertEqual(self.set_details(session, ticket).status, 200)
		customer = self.residue.user("cust", ["Customer"])
		frappe.db.set_value(TICKET, ticket, {"raised_by": customer.user}, update_modified=False)
		frappe.db.commit()
		headers = {**customer.auth, **self.residue.correlation("cust")}
		response = boundary_http_get(f"/api/resource/{TICKET}/{ticket}", headers)
		self.assertEqual(response.status, 200, response.body)  # the customer really reads the ticket
		body = response.body if isinstance(response.body, dict) else {}
		data = body.get("data") or {}
		self.assertEqual(data.get("name"), ticket)
		self.assertFalse(data.get(NAME), "a customer read the caller's name")
		self.assertFalse(data.get(NUMBER), "a customer read the callback number")


# --- thin HTTP wrappers (the committing test client of support.http) ---------------------------------


def boundary_http_post(path, headers, body):
	return http("POST", path, headers=headers, json_body=body)


def boundary_http_get(path, headers):
	return http("GET", path, headers=headers)
