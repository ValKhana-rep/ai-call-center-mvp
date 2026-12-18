"""``ticket_ref.find_my_ticket`` (S3-9b): the owner-only lookup of a reserve-form reference, through the boundary.

Every test sends a real HTTP GET through Frappe's WSGI application (tests/support.py ``http``), the same
entry the website uses, so the boundary's authentication, role check, validation and audit all run. The
tickets are committed rows (the request runs on its own connection) and are removed in cleanup.

Owner only: a user gets their own ticket for a reference and never another user's, whatever the subject
text says. A Guest is refused with 401 ``unauthenticated``, a user without the portal role (``HD Customer``)
with 403 ``forbidden`` (``role_missing``), and a malformed reference with 400 ``invalid_request``.
"""

from __future__ import annotations

import frappe
from frappe.utils import now_datetime

from ai_call_center.tests.support import http, unique
from ai_call_center.tests.test_boundary import BoundaryTestCase
from ai_call_center.ticket_request_ref import REF_FIELD, guest_scoped_value

FIND = "ai_call_center.api.ticket_ref.find_my_ticket"  # docs/12 literal
FIND_PATH = f"/api/method/{FIND}"
PORTAL = "HD Customer"  # the help-portal customer role (Helpdesk); the connected site's portal accounts hold it
USE_OWN_REF = object()  # find() default: look up the test's own reference (self.ref)
SUCCESS_KEYS = {"status", "correlation_id", "data"}
ERROR_KEYS = {"status", "code", "correlation_id", "retryable"}


class TestFindMyTicket(BoundaryTestCase):
	def setUp(self) -> None:
		super().setUp()
		# a reference no other test or leftover row uses; users are unique per test via Residue
		self.ref = f"AH-{frappe.generate_hash(length=8).upper()}"
		self.alice = self.residue.user("ref-alice", [PORTAL])
		self.bob = self.residue.user("ref-bob", [PORTAL])

	def assert_ok_envelope(self, response, ticket: str | None) -> None:
		"""A 200 success envelope: exactly status, correlation_id and data, with the ticket name or None."""
		self.assertEqual(response.status, 200, response.body)
		message = response.message
		self.assertEqual(set(message), SUCCESS_KEYS, message)
		self.assertEqual(message["status"], "ok", message)
		self.assertEqual(message["data"], {"ticket": ticket}, message)

	def assert_error_envelope(self, response, status: int, code: str) -> None:
		"""A boundary error envelope: exact key set, the expected code and a boolean retryable."""
		self.assertEqual(response.status, status, response.body)
		message = response.message
		self.assertEqual(set(message), ERROR_KEYS, message)
		self.assertEqual(message["code"], code, message)
		self.assertIs(message["retryable"], False, message)

	def _ticket(self, owner: str, ref: str, subject: str | None = None) -> str:
		"""A committed HD Ticket raised by ``owner`` with the scoped reference, removed in cleanup."""
		name = unique("hd-ticket")
		doc = frappe.new_doc("HD Ticket")
		doc.update(
			{
				"subject": subject or unique("subject"),
				"raised_by": owner,
				REF_FIELD: guest_scoped_value(owner, ref),
			}
		)
		doc.name = name
		doc.creation = doc.modified = now_datetime()
		doc.owner = doc.modified_by = "Administrator"
		doc.db_insert()
		frappe.db.commit()

		def remove() -> None:
			frappe.db.rollback()
			frappe.db.delete("HD Ticket", {"name": name})
			frappe.db.commit()

		self.addCleanup(remove)
		return name

	def find(self, who, ref=USE_OWN_REF, label: str = "find"):
		if ref is USE_OWN_REF:
			ref = self.ref
		corr = self.residue.correlation(label)
		query = {"ref": ref} if ref is not None else None
		headers = {**(who.auth if who is not None else {}), **corr}
		return http("GET", FIND_PATH, headers=headers, query=query), corr["X-Correlation-ID"]

	def test_the_owner_gets_their_own_ticket(self) -> None:
		name = self._ticket(self.alice.user, self.ref)
		response, _corr = self.find(self.alice)
		self.assert_ok_envelope(response, name)  # not 404 unknown_method any more

	def test_another_users_ticket_for_the_same_reference_is_not_returned(self) -> None:
		self._ticket(self.alice.user, self.ref)
		response, _corr = self.find(self.bob)
		self.assert_ok_envelope(response, None)

	def test_the_reference_is_normalised_before_the_lookup(self) -> None:
		name = self._ticket(self.alice.user, self.ref)
		response, _corr = self.find(self.alice, ref=f"  {self.ref.lower()} ")
		self.assert_ok_envelope(response, name)

	def test_a_reference_with_no_ticket_returns_null(self) -> None:
		response, _corr = self.find(self.alice, ref="AH-ZZZZZZ")
		self.assert_ok_envelope(response, None)

	def test_the_lookup_works_after_the_subject_is_edited(self) -> None:
		name = self._ticket(self.alice.user, self.ref, subject="before edit")
		frappe.db.set_value("HD Ticket", name, "subject", "after edit", update_modified=False)
		frappe.db.commit()
		response, _corr = self.find(self.alice)
		self.assert_ok_envelope(response, name)

	def test_a_guest_is_refused_by_the_boundary(self) -> None:
		self._ticket(self.alice.user, self.ref)
		response, corr = self.find(None, label="guest")
		self.assertError(response, 401, "unauthenticated")
		self.assert_error_envelope(response, 401, "unauthenticated")
		self.assertOneDenialRow(corr, actor="Guest", action=FIND, reason="no_credentials", outcome="denied")

	def test_a_user_without_the_portal_role_is_refused_by_the_boundary(self) -> None:
		self._ticket(self.alice.user, self.ref)
		for label, roles in (("staff", ["Agent", "System Manager"]), ("bare", [])):
			with self.subTest(user=label):
				who = self.residue.user(f"ref-{label}", roles)
				response, corr = self.find(who, label=label)
				self.assertError(response, 403, "forbidden")
				self.assert_error_envelope(response, 403, "forbidden")
				self.assertOneDenialRow(
					corr, actor=who.user, action=FIND, reason="role_missing", outcome="denied"
				)

	def test_a_malformed_or_missing_reference_is_refused_with_the_validation_code(self) -> None:
		for label, bad in (
			("missing", None),
			("blank", ""),
			("spaces", "   "),
			("short", "x"),
			("inner-space", "AH 7K3M9Q"),
			("injection", "AH-7K3M9Q;DROP"),
		):
			with self.subTest(ref=label):
				response, _corr = self.find(self.alice, ref=bad, label=label)
				self.assertError(response, 400, "invalid_request")
				self.assert_error_envelope(response, 400, "invalid_request")
