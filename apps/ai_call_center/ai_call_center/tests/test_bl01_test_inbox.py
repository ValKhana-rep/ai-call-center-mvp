"""BL-01: the simulated verification inbox. A code is read once, by a person holding ``AI Test Inbox`` only.

Committing tests over Frappe's real WSGI application (see tests/support.py). Listing consumes every pending
message on the site, so assertions look only at the challenges each test created.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe.utils import add_to_date, now_datetime

from ai_call_center import verification
from ai_call_center.boundary import AI_RECEPTIONIST
from ai_call_center.tests.support import Principal, Response, http
from ai_call_center.tests.test_sec02b_session import TRUSTED_ROLE, captured_logs
from ai_call_center.tests.test_sec02e_verification import CHALLENGE, READ, VerificationTestCase

INBOX = "ai_call_center.api.verification.list_test_messages"
INBOX_ROLE = "AI Test Inbox"
MESSAGE_KEYS = {"challenge_id", "contact_hint", "code", "expires_at"}


class TestVerificationTestInbox(VerificationTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.tester = self.residue.user("inbox", [INBOX_ROLE])

	def inbox(self, who: Principal | dict[str, str]) -> Response:
		auth = who if isinstance(who, dict) else who.auth
		headers = {**auth, **self.residue.correlation("inbox")}
		return http("POST", f"/api/method/{INBOX}", headers=headers, json_body={})

	def messages_for(self, *challenges: str) -> list[dict[str, Any]]:
		response = self.inbox(self.tester)
		self.assertEqual(response.status, 200, response.body)
		return [m for m in response.message["data"]["messages"] if m["challenge_id"] in challenges]

	def test_a_tester_reads_each_code_once_with_a_masked_hint(self) -> None:
		_sid, session = self.session()
		by_email = self.challenge(session, self.email)
		by_phone = self.challenge(session, self.phone)
		unknown = self.challenge(session, "nobody-bl01@example.test")
		with captured_logs() as logs:
			messages = {m["challenge_id"]: m for m in self.messages_for(by_email, by_phone, unknown)}
		self.assertEqual(set(messages), {by_email, by_phone})  # nothing to deliver for an unknown contact
		hints = {by_email: f"{self.email[0]}***@example.test", by_phone: f"***{self.phone[-2:]}"}
		for challenge, message in messages.items():
			self.assertEqual(set(message), MESSAGE_KEYS)
			self.assertEqual(message["contact_hint"], hints[challenge])
			row = self.challenge_row(challenge)
			self.assertEqual(verification.code_hash(message["code"], row.code_salt), row.code_hash)
			self.assertNowhere(message["code"], logs)
			audit = frappe.get_all(
				"AI Action Log",
				filters={"action": INBOX, "target_doctype": CHALLENGE, "target_name": challenge},
				pluck="reason",
			)
			self.assertEqual(audit, ["inbox_code_read"])
		# Once: neither the inbox again nor the trusted runtime gets the same code.
		self.assertEqual(self.messages_for(by_email, by_phone), [])
		self.assertRefused(self.read(by_email), 404, "not_found", "no_message", action=READ)

	def test_a_code_the_trusted_runtime_read_is_not_in_the_inbox(self) -> None:
		_sid, session = self.session()
		challenge = self.challenge(session, self.email)
		self.code_for(challenge)
		self.assertEqual(self.messages_for(challenge), [])

	def test_ai_principals_guest_and_staff_are_refused_and_nothing_is_consumed(self) -> None:
		_sid, session = self.session()
		challenge = self.challenge(session, self.email)
		staff = self.residue.user("staff", ["System Manager", "Agent", "Agent Manager"])
		for who, code, reason in (
			(self.ai, "forbidden", "role_missing"),
			(self.runtime, "forbidden", "role_missing"),
			(staff, "forbidden", "role_missing"),
			(self.admin_auth(), "forbidden", "administrator_not_ai_principal"),
		):
			self.assertRefused(self.inbox(who), 403, code, reason, action=INBOX)
		self.assertRefused(self.inbox({}), 401, "unauthenticated", "no_credentials", action=INBOX)
		# Defence in depth: a legacy account that holds both roles (the write guard refuses new ones).
		for role in (AI_RECEPTIONIST, TRUSTED_ROLE):
			dual = self.residue.user("dual", [role, INBOX_ROLE], ai_with_desk_role=True)
			self.assertRefused(self.inbox(dual), 403, "forbidden", "ai_principal_refused", action=INBOX)
		self.assertEqual(len(self.messages_for(challenge)), 1)

	def test_an_expired_challenge_returns_no_code(self) -> None:
		_sid, session = self.session()
		challenge = self.challenge(session, self.email)
		frappe.db.set_value(CHALLENGE, challenge, "expires_at", add_to_date(now_datetime(), seconds=-1))
		frappe.db.commit()
		self.assertEqual(self.messages_for(challenge), [])
		# The code was delivered and is still unread: only the expiry kept it out of the inbox.
		self.assertTrue(verification._outbox_pop(challenge))

	def test_an_ai_principal_cannot_be_given_the_role(self) -> None:
		for who in (self.ai, self.runtime):
			doc = frappe.get_doc("User", who.user)
			doc.append("roles", {"role": INBOX_ROLE})
			with self.assertRaises(frappe.PermissionError):
				doc.save(ignore_permissions=True)
			frappe.db.rollback()
			self.assertNotIn(INBOX_ROLE, frappe.get_roles(who.user))
		doc = frappe.get_doc("User", self.tester.user)
		doc.append("roles", {"role": AI_RECEPTIONIST})
		with self.assertRaises(frappe.PermissionError):
			doc.save(ignore_permissions=True)
		frappe.db.rollback()
