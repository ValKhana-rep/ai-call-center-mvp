"""Shared helpers for the S1-4c G1 callback-details tests (not a test module: no ``test_`` prefix).

The fixtures are a mixin: a test class sets ``self.residue``, ``self.ai``, ``self.runtime`` and ``self.tickets``
in its ``setUp`` (see ``test_s1_4c_g1_callback_details.py``), then inherits these methods.
"""

import json
from typing import Any

import frappe
from frappe.core.doctype.user.user import generate_keys

from ai_call_center import callback_details, sessions
from ai_call_center.tests.kb_tkt2_support import tool as raw_tool
from ai_call_center.tests.support import Principal, http, unique

TICKET = "HD Ticket"
HEADER = sessions.SESSION_HEADER
PATH = "/api/method/ai_call_center.api.ticket."
SET_DETAILS = "set_callback_details"
NAME = callback_details.NAME_FIELD
NUMBER = callback_details.NUMBER_FIELD
SAVED_AT = callback_details.SAVED_AT_FIELD
FIELDS = callback_details.FIELDS
# One canary, made-up data only. The normalised number is what the server stores.
CANARY_NAME = "Marisol Quillfeather"
CANARY_NUMBER = "+1 555 010 0777"
CANARY_NUMBER_STORED = "+15550100777"
# Every table a canary could be written to, read or emitted into. Searched with the test's start time as the lower
# bound, so only rows this test created are looked at.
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
	"Deleted Document",
	"Activity Log",
	"Communication",
	"Email Queue",
)


def resolved_status() -> str:
	name = frappe.db.get_value("HD Ticket Status", {"category": "Resolved"}, "name")
	assert name, "a Resolved HD Ticket Status exists on a Helpdesk site"
	return str(name)


def canary_free(text: str, label: str) -> None:
	for needle in (CANARY_NAME, "Quillfeather", "15550100777", "0100777"):
		if needle in text:
			raise AssertionError(f"{needle!r} found in {label}")


def holds(user: str, role: str) -> bool:
	"""Whether ``user`` holds ``role`` in the database (not a cached role list)."""
	frappe.db.rollback()
	return bool(frappe.db.exists("Has Role", {"parent": user, "parenttype": "User", "role": role}))


def body_text(response: Any) -> str:
	"""The whole response as text: a JSON body re-serialised, or the raw text (CSV exports)."""
	if isinstance(response.body, str):
		return response.body
	return json.dumps(response.body, default=str, ensure_ascii=False)


class CallbackDetailsFixtures:
	"""Fixtures and HTTP helpers. Needs ``self.residue``, ``self.ai``, ``self.runtime`` and ``self.tickets``."""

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

	def runtime_call(self, method, body, *, session, keyed=False, key=None, principal=None, on_worker=None):
		headers = {**(principal or self.runtime).auth, **session, **self.residue.correlation("g1")}
		if keyed:
			headers["Idempotency-Key"] = key or unique("key")
		return http("POST", f"{PATH}{method}", headers=headers, json_body=body or {}, on_worker=on_worker)

	def set_details(
		self,
		session: dict[str, str],
		ticket: str,
		name: str = CANARY_NAME,
		number: str = CANARY_NUMBER,
		*,
		key: str | None = None,
		on_worker=None,
	):
		return self.runtime_call(
			SET_DETAILS,
			{"ticket_id": ticket, "name": name, "number": number},
			session=session,
			keyed=True,
			key=key,
			on_worker=on_worker,
		)

	def issue_keys(self, principal: Principal) -> Principal:
		"""Issues the API key and secret LAST, after every role and link of the user is in place. A User save that
		changes its role set or its user type revokes the keys (staff_sessions.on_user_change, a fail-closed
		revocation that must not be bypassed): a key issued before the HD Agent or HD Customer write is revoked."""
		principal.api_secret = generate_keys(principal.user)["api_secret"]
		principal.api_key = frappe.db.get_value("User", principal.user, "api_key")
		frappe.db.commit()
		return principal

	def staff_with_agent(self, role: str) -> Principal:
		"""A staff user with ``role`` AND an active HD Agent record, keys issued last. Helpdesk v16.3.0 ``is_agent``
		(utils.py) is true only for Administrator, for an HD Agent record, or for the Agent and Agent Manager roles, so a
		System Manager without the record is no agent. The HD Agent insert adds the ``Agent`` role to the user
		(hd_agent.py ``set_user_roles``), so it runs before the keys are issued.
		A "System Manager" made here also holds ``Agent``: the permission-row test proves its own level 8."""
		principal = self.residue.user(unique(role.lower().replace(" ", "")), [role], keys=False)
		frappe.get_doc(
			{"doctype": "HD Agent", "user": principal.user, "agent_name": role, "is_active": 1}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.tickets.agents.append(principal.user)
		self.assertTrue(holds(principal.user, role), f"{role} not held before the keys are issued")
		return self.issue_keys(principal)

	def customer_with_contact(self, contact: str, manager: bool) -> str:
		"""An HD Customer whose contact is a manager (``is_manager`` set in the FIRST save, which is what makes
		hd_customer.py ``handle_roles`` grant ``HD Customer Manager``) or a member."""
		doc = frappe.get_doc(
			{
				"doctype": "HD Customer",
				"customer_name": unique("hdcust"),
				"contacts": [{"contact_name": contact, "is_manager": 1 if manager else 0}],
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.tickets.hd_customers.append(doc.name)
		return str(doc.name)

	def assert_logged_in(self, principal: Principal) -> None:
		"""Positive control of a negative role test: the key works, so what the user is refused is not a 401.
		For the users these tests pass in; ``AI Automation`` is refused ``get_logged_user``
		(``api.automation.confine_principal``), so do not use this for it."""
		response = http("GET", "/api/method/frappe.auth.get_logged_user", headers=principal.auth)
		self.assertEqual((response.status, response.message), (200, principal.user), response.body)

	def row(self, ticket: str):
		frappe.db.rollback()  # fresh snapshot: the request committed in another connection
		return frappe.db.get_value(
			TICKET,
			ticket,
			[NAME, NUMBER, SAVED_AT, "ai_callback", "ai_handoff_type", "ai_handoff_status", "status"],
			as_dict=True,
		)

	def empty(self, ticket: str) -> bool:
		row = self.row(ticket)
		return not (row[NAME] or row[NUMBER] or row[SAVED_AT])

	def saved_by_runtime(self, *, label: str = "saved") -> str:
		"""A callback ticket with the canary details saved through the method (the normal route)."""
		session = self.new_session()
		ticket = self.escalate(session)
		response = self.set_details(session, ticket, key=unique(label))
		self.assertEqual(response.status, 200, response.body)
		return ticket

	def canary_rows_since(self, doctype: str, since: Any) -> list[Any]:
		frappe.db.rollback()
		return frappe.get_all(doctype, filters={"creation": [">=", since]}, fields=["*"])

	def assert_no_canary_since(self, since: Any) -> None:
		for doctype in CANARY_DOCTYPES:
			rows = self.canary_rows_since(doctype, since)
			canary_free(
				json.dumps([{k: str(v) for k, v in row.items()} for row in rows], default=str), doctype
			)

	def drop_event_deliveries(self) -> None:
		"""Removes the AI Event Delivery rows (and their audit rows) that staff actions on these tickets emit, as
		test_s3_11_staff_loop.py does. Part of :meth:`clean_side_effects`: it does not commit by itself."""
		tickets = tuple(str(name) for name in self.tickets.tickets) or ("",)
		events = tuple(
			frappe.get_all(
				"AI Event Delivery",
				filters={"entity_type": TICKET, "entity_id": ["in", tickets]},
				pluck="name",
			)
		) or ("",)
		frappe.db.sql(
			"DELETE FROM `tabAI Action Log` WHERE target_doctype = %s AND target_name IN %s",
			("AI Event Delivery", events),
		)
		frappe.db.sql("DELETE FROM `tabAI Event Delivery` WHERE name IN %s", (events,))

	def clean_side_effects(self) -> None:
		"""Every row the S1-4c G1 tests write that the existing residue cleanups do not remove, so the merge-queue
		residue check (scripts/ci_frappe_site_checks.py ``check_residue``) and the tests' own tables are clean.

		Registered AFTER ``TicketResidue.cleanup``, so it runs BEFORE it (LIFO) while the ticket names are still known.
		Every delete is limited to what this test created: this run's start time, or these tickets, or the test's own
		users. The tests run one at a time, so a start time is a safe lower bound.

		The whole cleanup is ONE transaction that starts with a rollback. A test that has read from the
		database and then saved over HTTP (another connection) still holds the older snapshot, and a delete on
		it fails with MariaDB 1020 ("Record has changed since last read", Frappe ``QueryDeadlockError``). The
		leading rollback is the fix; the retry is only a safety net. See :func:`retry_cleanup`."""
		retry_cleanup(self._clean_side_effects_once)

	def _clean_side_effects_once(self) -> None:
		frappe.set_user("Administrator")
		self.drop_event_deliveries()
		since = self.started_at
		tickets = tuple(str(name) for name in self.tickets.tickets) or ("",)
		todos = tuple(
			frappe.get_all(
				"ToDo", filters={"reference_type": TICKET, "reference_name": ["in", tickets]}, pluck="name"
			)
		) or ("",)
		frappe.db.sql("DELETE FROM `tabVersion` WHERE ref_doctype = 'ToDo' AND docname IN %s", (todos,))
		frappe.db.sql("DELETE FROM `tabToDo` WHERE name IN %s", (todos,))
		# purge's audit rows carry no correlation id and no target, and run as Administrator: nothing else removes them
		frappe.db.sql(
			"DELETE FROM `tabAI Action Log` WHERE action = %s AND creation >= %s",
			(callback_details.PURGE_ACTION, since),
		)
		# delete_ticket (Frappe delete_doc) writes the Deleted Document copy of each ticket it removed
		frappe.db.sql(
			"DELETE FROM `tabDeleted Document` WHERE deleted_doctype = %s AND deleted_name IN %s",
			(TICKET, tickets),
		)
		frappe.db.sql(
			"DELETE FROM `tabActivity Log` WHERE reference_doctype = %s AND reference_name IN %s",
			(TICKET, tickets),
		)
		# the search index rows of the tickets (update_global_search + sync_global_search in the search test)
		frappe.db.sql("DELETE FROM `__global_search` WHERE doctype = %s AND name IN %s", (TICKET, tickets))
		# the merge reply writes no outbound row: the tests assert zero new Email Queue rows, nothing removes them
		# assignment notices (Notification Log) for the tickets and their ToDos created by this test
		frappe.db.sql(
			"DELETE FROM `tabNotification Log` WHERE creation >= %s AND document_type IN (%s, 'ToDo')",
			(since, TICKET),
		)
		# version rows of the tickets (staff saves, merges, deletes)
		frappe.db.sql(
			"DELETE FROM `tabVersion` WHERE ref_doctype = %s AND docname IN %s",
			(TICKET, tickets),
		)


CLEANUP_ATTEMPTS = 3


def retry_cleanup(step) -> None:
	"""Runs one cleanup transaction ``step``: rollback first, commit at the end. The rollback matters: a test
	that has read and then saved over HTTP holds an older snapshot, and deleting rows changed since then fails
	with ``QueryDeadlockError`` (MariaDB 1020). As a safety net only, that error (or 1213) rolls back and runs
	the whole step again, at most :data:`CLEANUP_ATTEMPTS` times, then propagates. Other errors are not
	caught. No sleep."""
	for attempt in range(1, CLEANUP_ATTEMPTS + 1):
		frappe.db.rollback()
		try:
			step()
			frappe.db.commit()
			return
		except frappe.QueryDeadlockError:
			frappe.db.rollback()
			if attempt == CLEANUP_ATTEMPTS:
				raise
