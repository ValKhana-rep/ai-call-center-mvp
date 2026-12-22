"""Portal HD Ticket creation is rate limited per Website User (acceptance: N tickets per one-hour window).

The budget is site config ``ai_call_center_ticket_rate_limit`` (default 10). These tests run with a budget of 3.
A portal insert over HTTP (simulated by a request on ``frappe.local``) counts once; the (N+1)th raises Frappe's
``RateLimitExceededError`` (429) with a fixed, human-readable message and writes no row. A second portal user has its
own budget. These bypass the limit: a staff session (System User), an AI principal (an AI service role holder, whose
``user_type`` is ``Website User`` because its roles have no desk access), and any insert with no request, such as a
background job or inbound mail processed by the worker. A reference that the scope check refuses takes no slot,
because the scope check runs first in the ``before_insert`` list.

Isolation: the counter is Frappe's native cache counter keyed by the session user and window (one hour). Cache
counters are not rolled back with the database, so every test takes its own portal user from a pool created once per
class with a random suffix; no count outlives a run or meets another test's count. Tickets the tests create are
tracked and deleted in ``tearDown``. ``tearDownClass`` deletes the audit rows the users' role changes write, as
``test_ticket_request_ref`` does, so CI's end-of-shard residue check passes. ``tearDownClass`` also deletes
the committed test users it created, with their ``Has Role`` rows and any Contact Frappe made for them, so no
test user outlives the class.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import now_datetime

from ai_call_center import hooks, ticket_guard, ticket_rate
from ai_call_center.boundary import AI_RECEPTIONIST
from ai_call_center.ticket_request_ref import REF_FIELD

BUDGET = 3
BUDGET_KEY = "ai_call_center_ticket_rate_limit"
POOL_SIZE = 8
REFUSED_MESSAGE = "You have sent too many requests. Please try again later."


@contextmanager
def http_request() -> Iterator[None]:
	"""The insert runs in an HTTP request (``frappe.local.request`` set), as Helpdesk's ``new`` and REST inserts do."""
	request = SimpleNamespace(path="/api/resource/HD Ticket", method="POST", headers={})
	with patch.object(frappe.local, "request", request, create=True):
		yield


@contextmanager
def background_job() -> Iterator[None]:
	"""No request on ``frappe.local``: a worker job, or inbound mail that the scheduler pulls and processes."""
	with patch.object(frappe.local, "request", None, create=True):
		yield


def _user(stem: str, user_type: str, roles: list[str]) -> str:
	"""A committed test user with the given type and roles, created as Administrator (the caller's session is restored)."""
	email = f"{stem}@example.test"
	frappe.set_user("Administrator")
	try:
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": stem,
					"user_type": user_type,
					"send_welcome_email": 0,
					"roles": [{"role": role} for role in roles],
				}
			).insert(ignore_permissions=True)
	finally:
		frappe.set_user("Administrator")
	return email


def _delete_user(email: str) -> None:
	"""Delete a test user with its ``Has Role`` rows and the Contacts Frappe made for its email, if any."""
	frappe.set_user("Administrator")
	for contact in frappe.get_all("Contact Email", filters={"email_id": email}, pluck="parent"):
		if frappe.db.exists("Contact", contact):
			frappe.delete_doc("Contact", contact, force=True, ignore_permissions=True)
	if frappe.db.exists("User", email):
		frappe.delete_doc("User", email, force=True, ignore_permissions=True)


class TestPortalTicketRate(FrappeTestCase):
	portal_pool: list[str]
	staff: str
	ai: str
	_created_users: list[str]
	_log_mark: Any

	@classmethod
	def setUpClass(cls) -> None:
		super().setUpClass()
		frappe.set_user("Administrator")
		cls._log_mark = now_datetime()
		suffix = frappe.generate_hash(length=6)
		cls._created_users = []
		cls.portal_pool = [
			_user(f"rate-portal-{index}-{suffix}", "Website User", ["HD Customer"]) for index in range(POOL_SIZE)
		]
		cls._created_users.extend(cls.portal_pool)
		cls.staff = _user(f"rate-staff-{suffix}", "System User", ["Agent"])
		cls._created_users.append(cls.staff)
		cls.ai = _user(f"rate-ai-{suffix}", "Website User", [AI_RECEPTIONIST])
		cls._created_users.append(cls.ai)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls) -> None:
		frappe.set_user("Administrator")
		frappe.db.commit()
		for email in cls._created_users:
			_delete_user(email)
		frappe.db.commit()
		frappe.db.sql(
			"DELETE FROM `tabAI Action Log` WHERE action = %s AND creation >= %s",
			("staff_session_revocation", cls._log_mark),
		)
		frappe.db.commit()
		super().tearDownClass()

	def setUp(self) -> None:
		super().setUp()
		frappe.set_user("Administrator")
		self.tickets: list[str] = []
		budget = patch.dict(frappe.conf, {BUDGET_KEY: BUDGET})
		budget.start()
		self.addCleanup(budget.stop)

	def tearDown(self) -> None:
		frappe.set_user("Administrator")
		for name in self.tickets:
			frappe.db.delete("HD Ticket", {"name": name})
		frappe.db.commit()
		super().tearDown()

	def portal(self) -> str:
		"""A portal user no other test uses, so its counter starts at zero."""
		return self.__class__.portal_pool.pop()

	def _insert(self, user: str, subject: str, ref: str | None = None) -> Any:
		frappe.set_user(user)
		values = {"doctype": "HD Ticket", "subject": subject, "description": "<p>test</p>"}
		if ref is not None:
			values[REF_FIELD] = ref
		scope = nullcontext()
		if user == self.ai:
			# The AI principal inserts the way the ticket tools do (``ai_call_center.api.ticket``): inside their scope,
			# unlinked and with no description, so ``after_insert`` runs no step that needs native ``HD Ticket`` write.
			del values["description"]
			scope = ticket_guard.ai_ticket_write()
		doc = frappe.get_doc(values)
		if user == self.ai:
			doc.flags.ai_ticket_intent = {"raised_by": "", "contact": None, "customer": None}
		with scope:
			inserted = doc.insert(ignore_permissions=True)
		self.tickets.append(inserted.name)
		return inserted

	def _count(self, subject: str) -> int:
		return frappe.db.count("HD Ticket", {"subject": subject})

	def test_the_insert_after_the_budget_is_refused_with_a_429_and_writes_no_row(self) -> None:
		user = self.portal()
		subject = f"rate-limit-{frappe.generate_hash(length=8)}"
		with http_request():
			for _ in range(BUDGET):
				self._insert(user, subject)
			with self.assertRaises(frappe.RateLimitExceededError) as caught:
				self._insert(user, subject)
		self.assertEqual(caught.exception.http_status_code, 429)
		self.assertEqual(self._count(subject), BUDGET)

	def test_the_refused_guest_gets_a_plain_message_not_a_traceback(self) -> None:
		user = self.portal()
		subject = f"rate-message-{frappe.generate_hash(length=8)}"
		with http_request():
			for _ in range(BUDGET):
				self._insert(user, subject)
			with self.assertRaises(frappe.RateLimitExceededError) as caught:
				self._insert(user, subject)
		self.assertEqual(str(caught.exception), REFUSED_MESSAGE)
		self.assertNotIn("Traceback", str(caught.exception))

	def test_a_second_portal_user_has_its_own_budget(self) -> None:
		first, second = self.portal(), self.portal()
		subject = f"rate-other-{frappe.generate_hash(length=8)}"
		with http_request():
			for _ in range(BUDGET):
				self._insert(first, subject)
			with self.assertRaises(frappe.RateLimitExceededError):
				self._insert(first, subject)
			for _ in range(BUDGET):
				self._insert(second, subject)
		self.assertEqual(self._count(subject), 2 * BUDGET)

	def test_a_staff_system_user_is_exempt(self) -> None:
		subject = f"rate-staff-{frappe.generate_hash(length=8)}"
		with http_request():
			for _ in range(BUDGET + 2):
				self._insert(self.staff, subject)
		self.assertEqual(self._count(subject), BUDGET + 2)

	def test_an_administrator_session_is_exempt(self) -> None:
		subject = f"rate-agent-{frappe.generate_hash(length=8)}"
		with http_request():
			for _ in range(BUDGET + 2):
				self._insert("Administrator", subject)
		self.assertEqual(self._count(subject), BUDGET + 2)

	def test_an_ai_principal_is_exempt(self) -> None:
		subject = f"rate-ai-{frappe.generate_hash(length=8)}"
		with http_request():
			for _ in range(BUDGET + 2):
				self._insert(self.ai, subject)
		self.assertEqual(self._count(subject), BUDGET + 2)

	def test_a_background_job_is_not_counted(self) -> None:
		user = self.portal()
		subject = f"rate-job-{frappe.generate_hash(length=8)}"
		with background_job():
			for _ in range(BUDGET + 2):
				self._insert(user, subject)
		self.assertEqual(self._count(subject), BUDGET + 2)
		# The uncounted inserts took no slot: the same user still has its full budget over HTTP.
		with http_request():
			for _ in range(BUDGET):
				self._insert(user, subject)
			with self.assertRaises(frappe.RateLimitExceededError):
				self._insert(user, subject)

	def test_inbound_email_processing_is_not_counted(self) -> None:
		user = self.portal()
		subject = f"rate-mail-{frappe.generate_hash(length=8)}"
		with background_job():
			for _ in range(BUDGET + 2):
				self._insert(user, subject)
		self.assertEqual(self._count(subject), BUDGET + 2)

	def test_a_refused_reference_takes_no_slot(self) -> None:
		user = self.portal()
		subject = f"rate-ref-{frappe.generate_hash(length=8)}"
		with http_request():
			for _ in range(BUDGET + 2):
				with self.assertRaises(frappe.ValidationError):
					self._insert(user, subject, ref="x")
			for _ in range(BUDGET):
				self._insert(user, subject)
		self.assertEqual(self._count(subject), BUDGET)

	def test_the_reference_check_runs_before_the_count(self) -> None:
		before_insert = hooks.doc_events["HD Ticket"]["before_insert"]
		self.assertEqual(
			before_insert,
			[
				"ai_call_center.ticket_request_ref.scope_request_ref",
				"ai_call_center.ticket_rate.count_portal_ticket",
			],
		)

	def test_the_budget_defaults_to_ten_and_site_config_overrides_it(self) -> None:
		with patch.dict(frappe.conf) as conf:
			conf.pop(BUDGET_KEY, None)
			self.assertEqual(ticket_rate.ticket_rate_limit(), 10)
		with patch.dict(frappe.conf, {BUDGET_KEY: 4}):
			self.assertEqual(ticket_rate.ticket_rate_limit(), 4)
