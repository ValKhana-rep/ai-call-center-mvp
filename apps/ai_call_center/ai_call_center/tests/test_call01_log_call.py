"""CALL-01 proofs on the pinned site: ``calls.log_call`` (docs/12 §2.1 OC-13, §2.3).

Committing tests over Frappe's real WSGI application (each request on its own connection, see
tests/support.py) plus in-process checks of the native ``TP Call Log`` write guard. Everything a test
commits is removed in cleanup (call logs, Info comments, sessions, operations, audit rows, the synthetic
Contact and users); the CI residue check asserts nothing is left. Expected values are literals from
docs/12, never production constants (E-14). Contacts are synthetic (``@example.test``); nothing is sent.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import frappe
from frappe.tests.utils import FrappeTestCase

from ai_call_center import call_redaction
from ai_call_center.api.calls import summary_content
from ai_call_center.boundary import AI_RECEPTIONIST, trusted_write
from ai_call_center.tests.support import Response, http, unique
from ai_call_center.tests.test_sec02b_session import TRUSTED_ROLE, header
from ai_call_center.tests.test_sec02e_verification import VerificationTestCase

LOG = "ai_call_center.api.calls.log_call"  # docs/12 §2 row (CALL-01)
LOG_PATH = f"/api/method/{LOG}"
CALL_LOG = "TP Call Log"  # native Telephony DocType
CALL_ID_PREFIX = "AI-CALL-"
TICKET = "HD Ticket"
SUMMARY_TEXT = "AI call summary for TP Call Log"


def stamp(seconds: int) -> str:
	"""RFC3339 timestamp with an offset, ``seconds`` from now (negative: in the past)."""
	return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat()


class CallTestCase(VerificationTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.window = (stamp(-120), stamp(-60))  # fixed per test: a same-key replay must fingerprint equal
		# The native-guard tests call the controllers in process, so ``boundary.before_request`` never resets
		# the first-writer-wins denial; clear it around every test so it cannot leak into a later test module.
		frappe.local.ai_protected_denial = None
		self.addCleanup(self.clear_denial)
		self.addCleanup(self.remove_call_logs)

	@staticmethod
	def clear_denial() -> None:
		frappe.local.ai_protected_denial = None

	@staticmethod
	def remove_call_logs() -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		names = frappe.get_all(CALL_LOG, filters={"id": ["like", f"{CALL_ID_PREFIX}%"]}, pluck="name")
		frappe.db.sql(
			"DELETE FROM `tabComment` WHERE comment_type = 'Info' AND content LIKE %s",
			(f"{SUMMARY_TEXT}%",),
		)
		for name in names:
			frappe.delete_doc(CALL_LOG, name, ignore_permissions=True, force=True, delete_permanently=True)
		frappe.db.commit()

	def session_ticket(self, session_id: str) -> str:
		"""A synthetic HD Ticket plus a committed ``AI Operation`` of ``session_id`` that targets it: the
		journal evidence ``log_call`` accepts as "a ticket of this session" (docs/12 §2.3). The ticket is made
		like a native Helpdesk ticket (no description, no team: no Communication or assignment runs); the
		operation is claimed by the receptionist through the journal's trusted write path, as KB-TKT will."""
		frappe.set_user("Administrator")
		ticket = frappe.get_doc(
			{
				"doctype": TICKET,
				"subject": unique("ticket"),
				"via_customer_portal": 1,
				"priority": "Medium",
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.addCleanup(self.remove_ticket, ticket.name)
		frappe.set_user(self.ai.user)  # AI Operation.before_insert takes principal_id from the session user
		try:
			op = frappe.get_doc(
				{
					"doctype": "AI Operation",
					"session_id": session_id,
					"kind": "test.call01",
					"idempotency_key": unique("key"),
					"request_fingerprint": "v1:call01",
					"status": "committed",
					"target_doctype": TICKET,
					"target_name": ticket.name,
				}
			)
			op.flags.ignore_links = True
			with trusted_write():
				op.insert(ignore_permissions=True)
		finally:
			frappe.set_user("Administrator")
		frappe.db.commit()
		return str(ticket.name)

	@staticmethod
	def remove_ticket(name: str) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		for doctype, filters in (
			("Comment", {"reference_doctype": TICKET, "reference_name": name}),
			("Communication", {"reference_doctype": TICKET, "reference_name": name}),
			("Tag Link", {"document_type": TICKET, "document_name": name}),
			("Version", {"ref_doctype": TICKET, "docname": name}),
			("Notification Log", {"document_type": TICKET, "document_name": name}),
			("DocShare", {"share_doctype": TICKET, "share_name": name}),
		):
			frappe.db.delete(doctype, filters)
		for todo in frappe.get_all("ToDo", {"reference_type": TICKET, "reference_name": name}, pluck="name"):
			frappe.db.delete("Version", {"ref_doctype": "ToDo", "docname": todo})
			frappe.db.delete("ToDo", {"name": todo})
		frappe.db.delete(TICKET, {"name": name})
		frappe.db.commit()

	# --- requests ---------------------------------------------------------------------------------

	def log(
		self,
		session: dict[str, str],
		*,
		key: str | None = None,
		who: Any = None,
		label: str = "log",
		**changes: Any,
	) -> Response:
		body = {
			"direction": "inbound",
			"started_at": self.window[0],
			"ended_at": self.window[1],
			"summary": "Caller asked about opening hours.",
			"outcome": "resolved_by_ai",
			**changes,
		}
		principal = who or self.runtime
		headers = {
			**principal.auth,
			**session,
			**self.residue.correlation(label),
			"Idempotency-Key": key or unique("key"),
		}
		return http("POST", LOG_PATH, headers=headers, json_body=body)

	def logged(self, session: dict[str, str], **changes: Any) -> dict[str, Any]:
		response = self.log(session, **changes)
		self.assertEqual(response.status, 200, response.body)
		return response.message["data"]

	def verified_session(self) -> tuple[str, dict[str, str]]:
		"""(session_id, X-AI-Session header with the rotated credential) of a verified session."""
		session_id, session = self.session()
		challenge = self.challenge(session, self.email)
		response = self.complete(challenge, self.code_for(challenge))
		self.assertEqual(response.status, 200, response.body)
		return session_id, header(response.message["data"]["session_token"])

	# --- reads ------------------------------------------------------------------------------------

	@staticmethod
	def count_logs(session_id: str) -> int:
		frappe.db.rollback()
		return frappe.db.count(CALL_LOG, {"id": f"{CALL_ID_PREFIX}{session_id}"})

	@staticmethod
	def call_row(call_id: str) -> Any:
		frappe.db.rollback()
		return frappe.db.get_value(CALL_LOG, call_id, "*", as_dict=True)

	@staticmethod
	def link_rows(call_id: str) -> list[dict[str, str]]:
		frappe.db.rollback()
		return frappe.get_all(
			"Dynamic Link",
			filters={"parent": call_id, "parenttype": CALL_LOG},
			fields=["link_doctype", "link_name"],
		)

	@staticmethod
	def info_comments(doctype: str, name: str) -> list[str]:
		frappe.db.rollback()
		return frappe.get_all(
			"Comment",
			filters={"comment_type": "Info", "reference_doctype": doctype, "reference_name": name},
			pluck="content",
		)


class TestCallBoundary(CallTestCase):
	def test_only_the_runtime_that_started_the_session_logs_a_call(self) -> None:
		session_id, session = self.session()
		self.assertError(self.log({}), 401, "unauthenticated")  # no X-AI-Session
		self.assertError(self.log(session, who=self.ai), 403, "forbidden")  # receptionist: role_missing
		dual = self.residue.user("dual", [AI_RECEPTIONIST, TRUSTED_ROLE])
		self.assertError(self.log(session, who=dual), 403, "forbidden")  # conversational_principal_refused
		other = self.residue.user("rt2", [TRUSTED_ROLE])
		self.assertError(self.log(session, who=other), 401, "unauthenticated")  # not the owner
		self.assertEqual(self.count_logs(session_id), 0)
		data = self.logged(session)  # the starting runtime alone
		self.assertEqual(data, {"call_log_id": f"{CALL_ID_PREFIX}{session_id}"})


class TestCallLog(CallTestCase):
	def test_an_anonymous_session_writes_one_native_call_log_without_a_contact(self) -> None:
		session_id, session = self.session()
		call_id = f"{CALL_ID_PREFIX}{session_id}"
		data = self.logged(session, direction="inbound")
		self.assertEqual(data, {"call_log_id": call_id})
		row = self.call_row(call_id)
		self.assertEqual(
			(row["type"], row["telephony_medium"], row["status"], row["duration"]),
			("Incoming", "Manual", "Completed", 60),
		)
		self.assertEqual((row["from"], row["to"]), ("Caller", "AI Receptionist"))
		self.assertEqual(self.link_rows(call_id), [])  # anonymous: no Contact, no ticket
		self.assertEqual(len(self.info_comments(CALL_LOG, call_id)), 1)

	def test_a_verified_session_links_its_contact_and_the_summary_is_redacted_on_the_timeline(self) -> None:
		session_id, session = self.verified_session()
		call_id = f"{CALL_ID_PREFIX}{session_id}"
		summary = (
			f"Caller gave {self.phone} and {self.email}; password is hunter2x; "
			"reference A1B2C3D4E5F6 for the visit."
		)
		self.logged(session, summary=summary)
		self.assertEqual(self.link_rows(call_id), [{"link_doctype": "Contact", "link_name": self.contact}])
		contact_notes = self.info_comments("Contact", self.contact)
		self.assertEqual(len(contact_notes), 1)
		note = contact_notes[0]
		self.assertIn(call_id, note)
		self.assertIn("[redacted:email]", note)
		self.assertIn("[redacted:number]", note)
		self.assertIn("[redacted:secret]", note)
		self.assertNotIn(self.email, note)
		self.assertNotIn(self.phone, note)
		self.assertNotIn("hunter2x", note)
		self.assertNotIn("A1B2C3D4E5F6", note)

	def test_one_call_log_per_session_and_a_same_key_replay_returns_the_stored_result(self) -> None:
		session_id, session = self.session()
		key = unique("key")
		first = self.logged(session, key=key)
		self.assertEqual(self.logged(session, key=key), first)  # replay: stored result, no second row
		self.assertError(self.log(session), 403, "policy_refused")  # another key: call_already_logged
		self.assertEqual(self.count_logs(session_id), 1)

	def test_a_ticket_is_refused_unless_this_session_committed_it(self) -> None:
		session_id, session = self.session()
		self.assertError(self.log(session, ticket_id=unique("HD-TKT")), 403, "policy_refused")
		self.assertEqual(self.count_logs(session_id), 0)

	def test_a_ticket_of_this_session_is_linked_and_the_summary_is_on_the_ticket_and_contact_timelines(
		self,
	) -> None:
		"""The the backlog CALL-01 precondition: TP Call Log links and visibility on HD Ticket and Contact."""
		session_id, session = self.verified_session()
		call_id = f"{CALL_ID_PREFIX}{session_id}"
		ticket = self.session_ticket(session_id)
		summary = f"Caller reached us on {self.phone}; password is hunter2x; asked for a callback tomorrow."
		self.assertEqual(self.logged(session, ticket_id=ticket, summary=summary), {"call_log_id": call_id})
		links = sorted(self.link_rows(call_id), key=lambda row: row["link_doctype"])
		self.assertEqual(
			links,
			[
				{"link_doctype": "Contact", "link_name": self.contact},
				{"link_doctype": TICKET, "link_name": ticket},
			],
		)
		notes = {
			CALL_LOG: self.info_comments(CALL_LOG, call_id),
			TICKET: self.info_comments(TICKET, ticket),
			"Contact": self.info_comments("Contact", self.contact),
		}
		for doctype, found in notes.items():
			with self.subTest(doctype):
				self.assertEqual(len(found), 1, found)
				note = found[0]
				self.assertIn(call_id, note)
				self.assertIn("asked for a callback tomorrow", note)
				self.assertIn("[redacted:number]", note)
				self.assertIn("[redacted:secret]", note)
				self.assertNotIn(self.phone, note)
				self.assertNotIn("hunter2x", note)
		self.assertEqual(notes[TICKET], notes["Contact"])
		# The same ticket is another session's out-of-scope ticket: refused like a missing one.
		other_id, other = self.session()
		self.assertError(self.log(other, ticket_id=ticket), 403, "policy_refused")
		self.assertEqual(self.count_logs(other_id), 0)

	def test_the_journal_fingerprints_the_redacted_summary(self) -> None:
		"""A same-key replay whose summary differs only in a redacted value is the same logical request (no
		conflict), so the fingerprint carries no digest of the raw text."""
		session_id, session = self.session()
		key = unique("key")
		first = self.logged(session, key=key, summary="Caller said the pin is 1234 and wants a callback.")
		replay = self.logged(session, key=key, summary="Caller said the pin is 9876 and wants a callback.")
		self.assertEqual(replay, first)
		self.assertEqual(self.count_logs(session_id), 1)
		other = self.log(session, key=key, summary="Caller wants something else entirely.")
		self.assertError(other, 409, "idempotency_conflict")

	def test_the_summary_text_is_stored_in_no_journal_or_audit_row(self) -> None:
		session_id, session = self.session()
		marker = "quokkaplan"  # letters only: the redaction leaves it alone
		self.logged(session, summary=f"Caller asked about the {marker} renewal.")
		call_id = f"{CALL_ID_PREFIX}{session_id}"
		notes = self.info_comments(CALL_LOG, call_id)
		self.assertEqual(len(notes), 1)
		self.assertIn(marker, notes[0])  # the Info comments are the one place the text is written
		frappe.db.rollback()
		operations = frappe.get_all("AI Operation", filters={"session_id": session_id}, fields=["*"])
		self.assertEqual([op.kind for op in operations], ["calls.log_call"])
		names = [op.name for op in operations]
		events = frappe.get_all(
			"AI Operation Event",
			filters={"parent": ["in", names], "parenttype": "AI Operation"},
			fields=["*"],
		)
		audit = frappe.get_all("AI Action Log", filters={"operation": ["in", names]}, fields=["*"])
		self.assertTrue(audit, "the operation's audit row exists, so the checks below are not vacuous")
		for label, rows in (
			("AI Operation", operations),
			("AI Operation Event", events),
			("AI Action Log", audit),
		):
			with self.subTest(label):
				self.assertNotIn(marker, frappe.as_json(rows))
		self.assertNowhere(marker)

	def test_log_call_after_end_session_is_refused_with_401(self) -> None:
		session_id, session = self.session()
		ended = self.end(self.runtime, session)
		self.assertEqual(ended.status, 200, ended.body)
		self.assertRefused(self.log(session), 401, "session_expired", "ai_session_ended")
		self.assertEqual(self.count_logs(session_id), 0)

	def test_invalid_requests_are_refused_before_anything_is_written(self) -> None:
		session_id, session = self.session()
		naive = datetime.now(UTC).replace(tzinfo=None).isoformat()
		cases: dict[str, dict[str, Any]] = {
			"timestamp without offset": {"started_at": naive},
			"ended before started": {"started_at": self.window[1], "ended_at": self.window[0]},
			"ended in the future": {"ended_at": stamp(3600)},
			"timestamp out of range once in UTC": {"started_at": "0001-01-01T00:00:00+14:00"},
			"summary too long": {"summary": "x" * 2001},
			"unknown outcome": {"outcome": "transferred"},
			"unknown direction": {"direction": "sideways"},
			"client-supplied contact": {"contact_id": self.contact},
		}
		for label, changes in cases.items():
			with self.subTest(label):
				self.assertError(self.log(session, **changes), 400, "invalid_request")
		no_key = http(
			"POST",
			LOG_PATH,
			headers={**self.runtime.auth, **session, **self.residue.correlation("nokey")},
			json_body={
				"direction": "inbound",
				"started_at": self.window[0],
				"ended_at": self.window[1],
				"summary": "No key.",
				"outcome": "unknown",
			},
		)
		self.assertError(no_key, 400, "invalid_request")
		self.assertEqual(self.count_logs(session_id), 0)

	def test_ai_principals_cannot_write_a_tp_call_log_natively(self) -> None:
		for principal in (self.ai, self.runtime):
			with self.subTest(principal.user):
				name = unique("native")
				frappe.db.rollback()
				frappe.set_user(principal.user)
				try:
					with self.assertRaises(frappe.PermissionError):
						frappe.get_doc(
							{
								"doctype": CALL_LOG,
								"id": name,
								"telephony_medium": "Manual",
								"type": "Incoming",
								"status": "Completed",
								"from": "Caller",
								"to": "AI Receptionist",
							}
						).insert(ignore_permissions=True)
				finally:
					frappe.set_user("Administrator")
				frappe.db.rollback()
				self.assertFalse(frappe.db.exists(CALL_LOG, name))


class TestNativeGuard(CallTestCase):
	def test_ai_principals_cannot_update_or_delete_a_tp_call_log(self) -> None:
		session_id, session = self.session()
		call_id = f"{CALL_ID_PREFIX}{session_id}"
		self.logged(session)
		before = self.call_row(call_id)
		self.assertEqual(before["duration"], 60)
		for principal in (self.ai, self.runtime):
			with self.subTest(principal.user):
				frappe.db.rollback()
				frappe.set_user(principal.user)
				try:
					doc = frappe.get_doc(CALL_LOG, call_id)
					doc.duration = 1
					with self.assertRaises(frappe.PermissionError):
						doc.save(ignore_permissions=True)
					with self.assertRaises(frappe.PermissionError):
						frappe.delete_doc(CALL_LOG, call_id, ignore_permissions=True, force=True)
				finally:
					frappe.set_user("Administrator")
				frappe.db.rollback()
				self.assertEqual(self.call_row(call_id), before)
		self.assertEqual(self.count_logs(session_id), 1)

	def test_staff_keep_their_native_tp_call_log_rights(self) -> None:
		staff = self.residue.user("staff", ["System Manager"])
		name = f"{CALL_ID_PREFIX}{unique('staff')}"  # the call-log cleanup removes this prefix
		frappe.db.rollback()
		frappe.set_user(staff.user)
		try:
			doc = frappe.get_doc(
				{
					"doctype": CALL_LOG,
					"id": name,
					"telephony_medium": "Manual",
					"type": "Incoming",
					"status": "Completed",
					"from": "Staff note",
					"to": "Desk",
					"duration": 5,
				}
			).insert()  # permission checks on: the native System Manager right
			doc.duration = 7
			doc.save()
		finally:
			frappe.set_user("Administrator")
		frappe.db.commit()
		self.assertEqual(self.call_row(name)["duration"], 7)


class TestRedactionAndSummary(FrappeTestCase):
	def test_redaction_removes_contact_details_codes_and_tokens(self) -> None:
		redacted, count = call_redaction.redact(
			"Mail jo@example.test, call +1 876 555 0199, password is hunter2x, token abc123def456ghi"
		)
		self.assertIn("[redacted:email]", redacted)
		self.assertIn("[redacted:number]", redacted)
		self.assertIn("[redacted:secret]", redacted)
		for secret in ("jo@example.test", "555", "hunter2x", "abc123def456ghi"):
			self.assertNotIn(secret, redacted)
		self.assertGreaterEqual(count, 4)

	def test_a_credential_value_is_redacted_whole_not_one_word(self) -> None:
		cases = {
			"my pin is 1 2 3 4": ("my pin is [redacted:secret]", ("1 2", "3 4")),
			"PIN: 12 34": ("PIN: [redacted:secret]", ("12", "34")),
			"cvv 123": ("cvv [redacted:secret]", ("123",)),
			"cvc: 456": ("cvc: [redacted:secret]", ("456",)),
			"ssn 123-45-6789": ("ssn [redacted:secret]", ("123", "45", "6789")),
			"account 98765 and 4321": ("account [redacted:secret] and [redacted:number]", ("98765", "4321")),
			"the code is 12 34 56 then I left": (
				"the code is [redacted:secret] then I left",
				("12", "34", "56"),
			),
		}
		for text, (expected, hidden) in cases.items():
			with self.subTest(text):
				redacted, count = call_redaction.redact(text)
				self.assertEqual(redacted, expected)
				self.assertGreaterEqual(count, 1)
				for part in hidden:
					self.assertNotIn(part, redacted)

	def test_clock_times_survive_redaction_and_the_summary_is_escaped(self) -> None:
		redacted, _count = call_redaction.redact("Booked for 10:30 on the 2nd.")
		self.assertIn("10:30", redacted)
		content = summary_content(f"{CALL_ID_PREFIX}x", "escalated", "<b>hi</b> & bye")
		self.assertNotIn("<b>", content)
		self.assertIn("&lt;b&gt;", content)
