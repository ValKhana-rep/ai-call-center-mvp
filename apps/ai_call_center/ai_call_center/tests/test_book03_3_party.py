"""BOOK-03 chunk 3, review round 5: one session = one verified person (R5-1), and a proposal replay never
shows a different time range than the token it issues authorises (R5-2).

* **R5-1.** Re-verifying a session as a DIFFERENT contact is refused (403 ``policy_refused``,
  ``session_contact_locked``) after the code matches; same-contact renewal still works; two contacts
  completing at once end with exactly one bound; the verified party is part of every booking request's
  fingerprint (a same-key replay under another party is 409 ``idempotency_conflict``, no stored data).
* **R5-2.** ``_reissue`` refuses a replay whose re-prepared action no longer hashes to the stored proposal.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

import frappe
from frappe.utils import cint

from ai_call_center.tests.support import http, unique
from ai_call_center.tests.test_book03_3_tools import BookingToolsTestCase, slot_id
from ai_call_center.tests.test_book03_capacity import SETTINGS
from ai_call_center.tests.test_sec02b_session import header
from ai_call_center.tests.test_sec02e_verification import SEED_CUSTOMER

OTHER_CUSTOMER = "Demo Clinic - Patient B"  # seed/04_customer.json
OPERATION = "/api/method/ai_call_center.api.operations.get_operation"


class TestSessionLockedToFirstContact(BookingToolsTestCase):
	def contact_for(self, customer: str) -> tuple[str, str]:
		"""(Contact name, e-mail) of a synthetic Contact linked to ``customer`` (removed in cleanup)."""
		email = f"{unique('party')}@example.test"
		doc = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": "BOOK03",
				"last_name": unique("party"),
				"email_ids": [{"email_id": email, "is_primary": 1}],
				"links": [{"link_doctype": "Customer", "link_name": customer}],
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.addCleanup(self.remove_contact, doc.name)
		return str(doc.name), email

	def book_with_key(self, session: dict[str, str]) -> tuple[dict[str, Any], dict[str, Any], str]:
		start = next(self.slots)
		token = self.confirmed(session, action="book", slot_id=slot_id(start))
		body = {"slot_id": slot_id(start), "confirmation_token": token}
		key = unique("key")
		first = self.call("book", session, body, key=key)
		self.assertEqual(first.status, 200, first.body)
		return body, first.message, key

	def operation(self, session: dict[str, str], operation_id: str) -> Any:
		headers = {**self.ai.auth, **session, **self.residue.correlation("operation")}
		return http("GET", OPERATION, headers=headers, query={"operation_id": operation_id})

	def test_a_session_verified_as_one_contact_refuses_another_and_keeps_the_first_persons_results(
		self,
	) -> None:
		_id, anonymous = self.session()
		_challenge, _code, done = self.verified(anonymous)
		session = header(done.message["data"]["session_token"])
		name = self.session_name(session)
		body, first, key = self.book_with_key(session)

		beta, beta_email = self.contact_for(OTHER_CUSTOMER)
		challenge = self.challenge(session, beta_email)
		refused = self.complete(challenge, self.code_for(challenge))
		self.assertRefused(refused, 403, "policy_refused", "session_contact_locked")
		text = frappe.as_json(refused.body)
		for secret in ("session_token", SEED_CUSTOMER, OTHER_CUSTOMER, self.contact, beta, self.email):
			self.assertNotIn(secret, text)
		row = self.session_doc(name)
		self.assertEqual((row.state, row.verified_contact), ("verified", self.contact))
		self.assertEqual(row.verified_customer, SEED_CUSTOMER)
		self.assertEqual(self.challenge_row(challenge).outcome, "pending")  # nothing consumed or counted
		self.assertEqual(self.challenge_row(challenge).failed_attempts, 0)

		# A's credential is unchanged and still works; her stored results are still served to her.
		self.assertEqual(self.find(session, next(self.slots).date()).status, 200)
		replay = self.call("book", session, body, key=key)
		self.assertEqual(replay.status, 200, replay.body)
		self.assertEqual(replay.message["data"], first["data"])
		visible = self.operation(session, first["operation_id"])
		self.assertEqual(visible.status, 200, visible.body)

	def test_same_contact_renewal_still_succeeds(self) -> None:
		_id, anonymous = self.session()
		_challenge, _code, done = self.verified(anonymous)
		session = header(done.message["data"]["session_token"])
		second = self.challenge(session, self.email)
		again = self.complete(second, self.code_for(second))
		self.assertEqual(again.status, 200, again.body)
		self.assertEqual(self.session_doc(self.session_name(session)).verified_contact, self.contact)

	def test_two_contacts_completing_at_once_end_with_exactly_one_bound(self) -> None:
		session_id, session = self.session()
		_a, email_a = self.contact_for(SEED_CUSTOMER)
		_b, email_b = self.contact_for(OTHER_CUSTOMER)
		challenges = [self.challenge(session, email_a), self.challenge(session, email_b)]
		codes = [self.code_for(c) for c in challenges]
		with ThreadPoolExecutor(max_workers=2) as pool:
			results = list(pool.map(lambda pair: self.complete(*pair), zip(challenges, codes, strict=True)))
		self.assertEqual(sorted(r.status for r in results), [200, 403], [r.body for r in results])
		loser = next(r for r in results if r.status == 403)
		self.assertRefused(loser, 403, "policy_refused", "session_contact_locked")
		winner = challenges[[r.status for r in results].index(200)]
		self.assertEqual(self.session_doc(session_id).verified_contact, self.challenge_row(winner).contact)

	def test_a_replay_under_a_different_verified_party_conflicts_and_returns_no_stored_data(self) -> None:
		session = self.verified_session()
		body, first, key = self.book_with_key(session)
		beta, _email = self.contact_for(OTHER_CUSTOMER)
		frappe.db.rollback()
		frappe.db.sql(
			"UPDATE `tabAI Session` SET verified_contact = %s, verified_customer = %s WHERE name = %s",
			(beta, OTHER_CUSTOMER, self.session_name(session)),
		)  # a raw fixture: no code path can do this any more
		frappe.db.commit()
		replay = self.call("book", session, body, key=key)
		message = self.assertError(replay, 409, "idempotency_conflict")
		for secret in (first["operation_id"], SEED_CUSTOMER, first["data"]["appointment_id"]):
			self.assertNotIn(secret, frappe.as_json(message))
		# get_operation: the booking operation is not visible to a session verified as someone else.
		hidden = self.operation(session, first["operation_id"])
		self.assertEqual(hidden.status, 404, hidden.body)

	def relink_customer(self, customer: str) -> None:
		"""Move the alpha Contact's Customer link (raw fixture: staff relinking a contact)."""
		frappe.db.rollback()
		frappe.db.sql(
			"UPDATE `tabDynamic Link` SET link_name = %s WHERE parent = %s AND parenttype = 'Contact' "
			"AND link_doctype = 'Customer'",
			(customer, self.contact),
		)
		frappe.db.commit()

	def test_a_relinked_contact_loses_sight_of_its_earlier_operations_in_the_same_session(self) -> None:
		session = self.verified_session()
		body, first, key = self.book_with_key(session)
		same = self.operation(session, first["operation_id"])
		self.assertEqual(same.status, 200, same.body)  # same party: the stored result is served
		self.addCleanup(self.relink_customer, SEED_CUSTOMER)
		self.relink_customer(OTHER_CUSTOMER)
		challenge = self.challenge(session, self.email)
		again = self.complete(challenge, self.code_for(challenge))  # same contact: allowed, now Customer B
		self.assertEqual(again.status, 200, again.body)
		session = header(again.message["data"]["session_token"])
		self.assertEqual(self.session_doc(self.session_name(session)).verified_customer, OTHER_CUSTOMER)
		hidden = self.operation(session, first["operation_id"])
		self.assertEqual(hidden.status, 404, hidden.body)
		text = frappe.as_json(hidden.body)
		for secret in (first["data"]["appointment_id"], SEED_CUSTOMER, first["operation_id"]):
			self.assertNotIn(secret, text)
		replay = self.call("book", session, body, key=key)  # the party is in the fingerprint
		self.assertError(replay, 409, "idempotency_conflict")


class TestProposalReplayAfterDurationChange(BookingToolsTestCase):
	def set_duration(self, minutes: int) -> None:
		frappe.db.rollback()
		frappe.db.set_single_value(SETTINGS, "appointment_duration", minutes)
		frappe.db.commit()
		frappe.clear_document_cache(SETTINGS, SETTINGS)

	def test_a_replay_after_the_duration_changed_is_refused_and_issues_nothing(self) -> None:
		original = cint(frappe.db.get_single_value(SETTINGS, "appointment_duration"))
		self.addCleanup(self.set_duration, original)
		session = self.verified_session()
		start = next(s for s in self.slots if s.minute == 0)
		body = {"action": "book", "slot_id": slot_id(start)}
		key = unique("key")
		self.assertEqual(self.call("propose_booking", session, body, key=key).status, 200)
		before = self.confirmation_rows(session)
		self.set_duration(original * 2)
		replay = self.call("propose_booking", session, body, key=key)
		self.assertRefused(replay, 403, "policy_refused", "proposal_not_recoverable")
		after = self.confirmation_rows(session)
		self.assertEqual([r.name for r in after], [r.name for r in before])
		self.assertEqual([r.status for r in after], [r.status for r in before])

	def test_a_cancel_replay_is_served_unchanged_and_refused_after_the_duration_changed(self) -> None:
		original = cint(frappe.db.get_single_value(SETTINGS, "appointment_duration"))
		self.addCleanup(self.set_duration, original)
		session = self.verified_session()
		made = self.book_ok(session, next(self.slots))
		body = {
			"action": "cancel",
			"appointment_id": made["appointment_id"],
			"expected_version": made["version"],
			"reason": "test",
		}
		key = unique("key")
		first = self.call("propose_booking", session, body, key=key)
		self.assertEqual(first.status, 200, first.body)
		again = self.call("propose_booking", session, body, key=key)  # unchanged: still recoverable
		self.assertEqual(again.status, 200, again.body)
		self.assertEqual(again.message["data"]["display_summary"], first.message["data"]["display_summary"])
		self.assertNotEqual(
			again.message["data"]["confirmation_token"], first.message["data"]["confirmation_token"]
		)
		before = self.confirmation_rows(session)
		self.set_duration(original * 2)
		replay = self.call("propose_booking", session, body, key=key)
		self.assertRefused(replay, 403, "policy_refused", "proposal_not_recoverable")
		after = self.confirmation_rows(session)
		self.assertEqual([r.name for r in after], [r.name for r in before])
		self.assertEqual([r.status for r in after], [r.status for r in before])  # none revoked by the refusal
