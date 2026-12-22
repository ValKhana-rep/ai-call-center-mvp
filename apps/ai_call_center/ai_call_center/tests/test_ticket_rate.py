"""Portal HD Ticket creation is rate limited per Website User (acceptance: at most N per hour).

The budget is site config ``ai_call_center_ticket_rate_limit`` (default 10). These tests run with a budget of 3.
A portal insert over HTTP (simulated by a request on ``frappe.local``) counts once; the (N+1)th raises Frappe's
``RateLimitExceededError`` (429) and writes no row. A second portal user has its own budget, an agent (System
User) is exempt, and an insert with no request (a background job, inbound mail) is not counted. A reference that
the scope check refuses takes no slot, because the scope check runs first in the ``before_insert`` list.

Isolation: the counter is Frappe's native cache counter keyed by the session user and window (one hour). Every
test user is created once per class with a random suffix, so no count outlives a run or meets another test's
count. Tickets the tests create are tracked and deleted in ``tearDown``. ``tearDownClass`` deletes the audit rows
the users' role changes write, as ``test_ticket_request_ref`` does, so CI's end-of-shard residue check passes.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import now_datetime

from ai_call_center import hooks, ticket_rate
from ai_call_center.ticket_request_ref import REF_FIELD

BUDGET = 3
BUDGET_KEY = "ai_call_center_ticket_rate_limit"


@contextmanager
def http_request() -> Iterator[None]:
	"""The insert runs in an HTTP request (``frappe.local.request`` set), as Helpdesk's ``new`` and REST inserts do."""
	request = SimpleNamespace(path="/api/resource/HD Ticket", method="POST", headers={})
	with patch.object(frappe.local, "request", request, create=True):
		yield


def _portal_user(stem: str) -> str:
	"""A Website User with Helpdesk's customer role, created as Administrator (the caller's session is restored)."""
	email = f"{stem}@example.test"
	frappe.set_user("Administrator")
	try:
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": stem,
					"user_type": "Website User",
					"send_welcome_email": 0,
				}
			).insert(ignore_permissions=True)
		user = frappe.get_doc("User", email)
		if "HD Customer" not in [row.role for row in user.roles]:
			user.add_roles("HD Customer")
	finally:
		frappe.set_user("Administrator")
	return email


class TestPortalTicketRate(FrappeTestCase):
	alice: str
	bob: str
	carol: str
	_log_mark: Any

	@classmethod
	def setUpClass(cls) -> None:
		super().setUpClass()
		frappe.set_user("Administrator")
		cls._log_mark = now_datetime()
		suffix = frappe.generate_hash(length=6)
		cls.alice = _portal_user(f"rate-alice-{suffix}")
		cls.bob = _portal_user(f"rate-bob-{suffix}")
		cls.carol = _portal_user(f"rate-carol-{suffix}")
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls) -> None:
		frappe.set_user("Administrator")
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

	def _insert(self, user: str, subject: str, ref: str | None = None) -> Any:
		frappe.set_user(user)
		values = {"doctype": "HD Ticket", "subject": subject, "description": "<p>test</p>"}
		if ref is not None:
			values[REF_FIELD] = ref
		inserted = frappe.get_doc(values).insert(ignore_permissions=True)
		self.tickets.append(inserted.name)
		return inserted

	def _count(self, subject: str) -> int:
		return frappe.db.count("HD Ticket", {"subject": subject})

	def test_the_insert_after_the_budget_is_refused_with_a_429_and_writes_no_row(self) -> None:
		subject = f"rate-limit-{frappe.generate_hash(length=8)}"
		with http_request():
			for _ in range(BUDGET):
				self._insert(self.alice, subject)
			with self.assertRaises(frappe.RateLimitExceededError) as caught:
				self._insert(self.alice, subject)
		self.assertEqual(caught.exception.http_status_code, 429)
		self.assertEqual(self._count(subject), BUDGET)

	def test_a_second_portal_user_has_its_own_budget(self) -> None:
		subject = f"rate-other-{frappe.generate_hash(length=8)}"
		with http_request():
			for _ in range(BUDGET):
				self._insert(self.alice, subject)
			with self.assertRaises(frappe.RateLimitExceededError):
				self._insert(self.alice, subject)
			for _ in range(BUDGET):
				self._insert(self.bob, subject)
		self.assertEqual(self._count(subject), 2 * BUDGET)

	def test_an_agent_session_is_exempt(self) -> None:
		subject = f"rate-agent-{frappe.generate_hash(length=8)}"
		with http_request():
			for _ in range(BUDGET + 2):
				self._insert("Administrator", subject)
		self.assertEqual(self._count(subject), BUDGET + 2)

	def test_an_insert_without_a_request_is_not_counted(self) -> None:
		subject = f"rate-job-{frappe.generate_hash(length=8)}"
		for _ in range(BUDGET + 2):
			self._insert(self.carol, subject)
		self.assertEqual(self._count(subject), BUDGET + 2)
		# The uncounted inserts took no slot: the same user still has its full budget over HTTP.
		with http_request():
			for _ in range(BUDGET):
				self._insert(self.carol, subject)
			with self.assertRaises(frappe.RateLimitExceededError):
				self._insert(self.carol, subject)

	def test_a_refused_reference_takes_no_slot(self) -> None:
		subject = f"rate-ref-{frappe.generate_hash(length=8)}"
		with http_request():
			for _ in range(BUDGET + 2):
				with self.assertRaises(frappe.ValidationError):
					self._insert(self.alice, subject, ref="x")
			for _ in range(BUDGET):
				self._insert(self.alice, subject)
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
