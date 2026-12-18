"""Shared helpers for the KB-TKT ticket-tool tests (not a test module: no ``test_`` prefix).

Everything a test commits (tickets, their ToDos/Comments/Versions/Tag Links, teams, agents, contacts,
HD Customers) is tracked by :class:`TicketResidue` and removed in cleanup, before the FND-02
:class:`~ai_call_center.tests.support.Residue` removes users, operations and audit rows.
"""

from __future__ import annotations

import json
from typing import Any

import frappe

from ai_call_center.tests.support import PREFIX, Principal, Residue, http, unique

TICKET = "HD Ticket"
TOOL_PATH = "/api/method/ai_call_center.api.ticket."


class TicketResidue:
	def __init__(self, residue: Residue) -> None:
		self.residue = residue
		self.tickets: set[str] = set()
		self.teams: list[str] = []
		self.agents: list[str] = []
		self.contacts: list[str] = []
		self.hd_customers: list[str] = []

	# --- fixtures ---------------------------------------------------------------------------------

	def ticket(self, *, contact: str | None = None, raised_by: str = "") -> str:
		"""A native ticket made by Administrator (a Helpdesk agent): no description, no team, so no
		Communication, acknowledgement or assignment-rule path runs."""
		frappe.set_user("Administrator")
		doc = frappe.get_doc(
			{
				"doctype": TICKET,
				"subject": unique("ticket"),
				"raised_by": raised_by or None,
				"contact": contact,
				"via_customer_portal": 1,
				"priority": "Medium",
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.tickets.add(str(doc.name))
		return str(doc.name)

	def contact(self) -> tuple[str, str]:
		email = f"{unique('contact')}@example.test"
		doc = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": unique("contact"),
				"email_ids": [{"email_id": email, "is_primary": 1}],
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.contacts.append(doc.name)
		return doc.name, email

	def hd_customer(self, contact: str) -> str:
		doc = frappe.get_doc(
			{
				"doctype": "HD Customer",
				"customer_name": unique("hdcust"),
				"contacts": [{"contact_name": contact}],
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.hd_customers.append(doc.name)
		return doc.name

	def agent(self, label: str = "agent") -> Principal:
		"""A Helpdesk agent: role ``Agent`` plus an active ``HD Agent`` record (``helpdesk.utils.is_agent``)."""
		principal = self.residue.user(label, ["Agent"])
		frappe.get_doc(
			{"doctype": "HD Agent", "user": principal.user, "agent_name": label, "is_active": 1}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.agents.append(principal.user)
		return principal

	def team(self, members: list[str]) -> str:
		"""An HD Team with members; Helpdesk creates its Assignment Rule (hd_team.py:23-24, 63-80)."""
		name = unique("team")
		frappe.get_doc(
			{"doctype": "HD Team", "team_name": name, "users": [{"user": user} for user in members]}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.teams.append(name)
		return name

	# --- reads ----------------------------------------------------------------------------------

	def tickets_of(self, operation: str) -> list[str]:
		frappe.db.rollback()
		names = [str(n) for n in frappe.get_all(TICKET, filters={"ai_operation": operation}, pluck="name")]
		self.tickets.update(names)
		return names

	def ticket_row(self, name: str) -> Any:
		frappe.db.rollback()
		return frappe.db.get_value(
			TICKET,
			name,
			[
				"name",
				"subject",
				"priority",
				"agent_group",
				"ticket_type",
				"raised_by",
				"contact",
				"customer",
				"via_customer_portal",
				"description",
				"ai_operation",
				"ai_session",
				"ai_last_operation",
				"ai_handoff_status",
				"ai_handoff_type",
				"ai_category",
				"ai_critical",
				"_assign",
				"modified",
			],
			as_dict=True,
		)

	def open_todos(self, ticket: str) -> list[Any]:
		frappe.db.rollback()
		return frappe.get_all(
			"ToDo",
			filters={"reference_type": TICKET, "reference_name": ticket, "status": "Open"},
			fields=["name", "allocated_to", "assigned_by", "assignment_rule"],
		)

	# --- cleanup --------------------------------------------------------------------------------

	def cleanup(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		# Snapshot FIRST: the HD Customer / ERPNext Customer deletes below can cascade-delete a linked
		# fixture Contact and fire its ``on_trash`` hook before any later snapshot would be taken.
		before = self.contact_invalidations()
		existing = {c for c in self.contacts if frappe.db.exists("Contact", c)}
		users = tuple(self.residue.users) or ("",)
		ops = frappe.get_all("AI Operation", filters={"principal_id": ["in", users]}, pluck="name")
		if ops:
			self.tickets.update(
				str(n) for n in frappe.get_all(TICKET, {"ai_operation": ["in", ops]}, pluck="name")
			)
		self.tickets.update(
			str(n) for n in frappe.get_all(TICKET, {"subject": ["like", f"{PREFIX}-%"]}, pluck="name")
		)
		for ticket in self.tickets:
			todos = frappe.get_all("ToDo", {"reference_type": TICKET, "reference_name": ticket}, pluck="name")
			for todo in todos:
				frappe.db.delete("Version", {"ref_doctype": "ToDo", "docname": todo})
				frappe.db.delete("ToDo", {"name": todo})
			for doctype, filters in (
				("Comment", {"reference_doctype": TICKET, "reference_name": ticket}),
				("Communication", {"reference_doctype": TICKET, "reference_name": ticket}),
				("Tag Link", {"document_type": TICKET, "document_name": ticket}),
				("Version", {"ref_doctype": TICKET, "docname": ticket}),
				("Notification Log", {"document_type": TICKET, "document_name": ticket}),
				("DocShare", {"share_doctype": TICKET, "share_name": ticket}),
			):
				frappe.db.delete(doctype, filters)
			frappe.db.delete(TICKET, {"name": ticket})
		frappe.db.commit()
		for team in self.teams:
			if frappe.db.exists("HD Team", team):
				frappe.delete_doc("HD Team", team, ignore_permissions=True, force=True)  # also its rule
		for agent in self.agents:
			if frappe.db.exists("HD Agent", agent):
				frappe.delete_doc("HD Agent", agent, ignore_permissions=True, force=True)
		for customer in self.hd_customers:
			if frappe.db.exists("HD Customer", customer):
				frappe.delete_doc("HD Customer", customer, ignore_permissions=True, force=True)
		# Helpdesk's ERPNext sync (K2) may mirror a test HD Customer into an ERPNext Customer.
		for customer in frappe.get_all(
			"Customer", {"customer_name": ["like", f"{PREFIX}-hdcust-%"]}, pluck="name"
		):
			frappe.delete_doc("Customer", customer, ignore_permissions=True, force=True)
		for contact in self.contacts:
			if frappe.db.exists("Contact", contact):
				frappe.delete_doc("Contact", contact, ignore_permissions=True, force=True)
		# Every fixture Contact present at snapshot time and gone now, however it was deleted.
		deleted = sorted(c for c in existing if not frappe.db.exists("Contact", c))
		self.remove_contact_invalidations(before, deleted)
		frappe.db.commit()

	def contact_invalidations(self, details: str | None = None) -> set[str]:
		"""Names of the ``contact_deleted`` ``verification.invalidate`` rows on the AI Sessions bound to this
		test's Contacts (``verified_contact`` stays set after the invalidation); with ``details`` only the
		rows whose ``details`` equal it exactly."""
		if not self.contacts:
			return set()
		bound = frappe.db.sql_list(
			"SELECT name FROM `tabAI Session` WHERE verified_contact IN %s", (tuple(self.contacts),)
		)
		if not bound:
			return set()
		query = (
			"SELECT name FROM `tabAI Action Log` WHERE action = 'verification.invalidate' "
			"AND reason = 'contact_deleted' AND target_doctype = 'AI Session' AND target_name IN %s"
		)
		params: tuple[Any, ...] = (tuple(bound),)
		if details is not None:
			query += " AND details = %s"
			params += (details,)
		return set(frappe.db.sql_list(query, params))

	def remove_contact_invalidations(self, before: set[str], deleted: list[str]) -> None:
		"""Remove only the ``verification.invalidate`` audit rows that deleting this test's Contacts wrote.

		Deleting a Contact ends every current verification bound to it (SEC-02f ``on_trash``) and writes one
		``contact_deleted`` row per such AI Session, attributed to Administrator, with no correlation ID and
		``details`` = sorted-key JSON ``{"contact": "<name>"}``, so ``Residue.cleanup`` (test users /
		correlation prefix) does not match it. ``before`` is the snapshot of matching row names taken at the
		very start of ``cleanup`` and ``deleted`` every fixture Contact that existed then and is gone after
		it (also by cascade): a row is removed only if it matches the predicate, is not in ``before`` and
		its ``details`` name one of ``deleted``. No Contact deleted means nothing is removed; no actor-wide or
		action-wide delete."""
		created: set[str] = set()
		for contact in deleted:
			created |= self.contact_invalidations(json.dumps({"contact": contact}, sort_keys=True))
		created -= before
		if created:
			frappe.db.sql("DELETE FROM `tabAI Action Log` WHERE name IN %s", (tuple(created),))


def tool(
	principal: Principal,
	method: str,
	body: dict[str, Any],
	*,
	key: str | None = None,
	idempotent: bool = True,
	corr: dict[str, str] | None = None,
	http_method: str = "POST",
	session: dict[str, str] | None = None,
) -> Any:
	"""Call a ticket tool; ``session`` is the ``X-AI-Session`` header (the tools are session=REQUIRED)."""
	headers = {**principal.auth, **(session or {}), **(corr or {})}
	if idempotent:
		headers["Idempotency-Key"] = key or unique("key")
	return http(http_method, f"{TOOL_PATH}{method}", headers=headers, json_body=body)


def email_queue_count() -> int:
	frappe.db.rollback()
	return frappe.db.count("Email Queue")
