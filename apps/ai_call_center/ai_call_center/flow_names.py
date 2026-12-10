"""Flow parity T19 (FLOW-PARITY-DESIGN §1.2 T19, §2.3 Option 1R, Revision 3.4 match set): the caller's own name set.

``refuse_flow_session_turn`` asks :func:`name_refusal` whether a typed turn names the verified customer or the verified
contact of one of the caller's **authorized open tickets**. The set is built per request from existing records only
and is used as match keys: it is never cached, returned, logged, audited or put in an exception.

The set, in the order of the design:

1. **Caller predicate.** The caller-level parts of the ``ticket_detail`` predicate: ``require_record_reader``, the
   supervisor role, no ``User Permission`` of any doctype and an unrestricted ``HD Ticket`` read. If one fails the set is
   empty (the caller has no authorized ticket).
2. **Open authorized tickets.** ``HD Ticket`` rows of the caller's own enabled teams (the ``ticket_in_nod_scope`` team
   filter) whose ``status_category`` is neither ``Resolved`` nor ``Closed``; fields ``customer`` and ``contact`` only.
   Closed tickets are never read.
3. **Verified customer.** :func:`ai_call_center.flow_verified.verified_customer` (§2.1 steps 4.1-4.3). A ticket that fails
   contributes nothing, not even its HD Customer name.
4. **Verified contact.** :func:`ai_call_center.flow_verified.verified_contact` (§2.1 step 4.4). A ticket with a verified
   customer and a mismatched contact contributes its customer names only.

``flow_verified``'s two helpers are used unchanged, over an in-memory reader that answers from six batched queries (tickets,
HD Customers, the reverse-uniqueness rows, ERPNext Customers, Contact Dynamic Links, Contacts), so the number of queries does
not depend on the number of tickets (NAME-09) and ``ticket_context`` and T19 share one definition of "verified" (NAME-17).

Fail closed: more than :data:`FLOW_NAME_SET_CAP` distinct customers, more rows than :data:`FLOW_NAME_ROW_CAP`, or any query,
verification or matcher exception refuses the turn with the same code as a match (:data:`flow_turn.NAME_REFUSED`), so a
match, the cap and an error cannot be told apart.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import frappe

from ai_call_center import flow_mask, flow_turn, flow_verified, nod_access

FLOW_NAME_SET_CAP = 2000  # distinct customers on the caller's open tickets, counted before verification
FLOW_NAME_ROW_CAP = 20000  # distinct (customer, contact) pairs read; above it the build fails closed like the cap
CLOSED_STATUS_CATEGORIES = ("Resolved", "Closed")  # the same two categories ticket_context treats as closed


class NameSetTooLarge(Exception):
	"""The caller's open tickets name more customers than the fixed cap allows (the turn is refused)."""


class _Prefetched:
	"""An in-memory reader with the three ``frappe.db`` methods ``flow_verified`` uses, answering from the batched rows.

	Any read the helpers make that the batches do not cover raises, which fails the build closed."""

	def __init__(
		self,
		hd_customers: Mapping[str, str | None],
		owners: Mapping[str, list[str]],
		customers: set[str],
		contacts: set[str],
		links: Mapping[str, list[str]],
	) -> None:
		self._hd = hd_customers
		self._owners = owners
		self._customers = customers
		self._contacts = contacts
		self._links = links

	def get_value(self, doctype: str, name: str, fieldname: str) -> Any:
		if doctype == flow_verified.HD_CUSTOMER and fieldname == "erpnext_customer":
			return self._hd.get(name)
		raise LookupError("unexpected read")

	def exists(self, doctype: str, name: str) -> Any:
		if doctype == flow_verified.CUSTOMER:
			return name if name in self._customers else None
		if doctype == flow_verified.CONTACT:
			return name if name in self._contacts else None
		raise LookupError("unexpected read")

	def get_all(
		self, doctype: str, filters: Mapping[str, Any] | None = None, pluck: str | None = None
	) -> list[Any]:
		filters = filters or {}
		if doctype == flow_verified.HD_CUSTOMER and pluck == "name" and "erpnext_customer" in filters:
			return list(self._owners.get(str(filters["erpnext_customer"]), []))
		if doctype == flow_verified.DYNAMIC_LINK and pluck == "link_name" and "parent" in filters:
			return list(self._links.get(str(filters["parent"]), []))
		raise LookupError("unexpected read")


def _caller_may_have_tickets(user: str) -> bool:
	"""Step 1: the caller-level parts of the ``ticket_detail`` predicate. False means the name set is empty."""
	from ai_call_center.api import management_read
	from ai_call_center.boundary import Forbidden

	try:
		management_read.require_record_reader(user)
	except Forbidden:
		return False
	if nod_access.SUPERVISOR_ROLE not in frappe.get_roles(user):
		return False  # ``ticket_in_nod_scope``: a manager reads no individual ticket
	with nod_access.sanctioned_read():
		return not nod_access.has_any_user_permission(user) and nod_access.has_unrestricted_ticket_read(user)


def _open_ticket_pairs(teams: Sequence[str]) -> list[Any]:
	"""Step 2: distinct ``(customer, contact)`` of the open tickets of ``teams``. One query; closed tickets are excluded in
	the filter, so they are never read."""
	rows = frappe.get_all(
		nod_access.TICKET,
		filters=[
			[nod_access.TICKET, "agent_group", "in", list(teams)],
			[nod_access.TICKET, "status_category", "not in", list(CLOSED_STATUS_CATEGORIES)],
		],
		fields=["customer", "contact"],
		distinct=True,
		limit_page_length=FLOW_NAME_ROW_CAP + 1,
	)
	if len(rows) > FLOW_NAME_ROW_CAP:
		raise NameSetTooLarge
	return list(rows)


def _distinct(values: Iterable[Any]) -> list[str]:
	return sorted({str(value) for value in values if value})


def caller_name_matcher(user: str) -> flow_mask.NameMatcher:
	"""The matcher over the names of ``user``'s authorized open tickets' verified customers and contacts (steps 1-4).

	Empty when the caller has no authorized ticket. Raises :class:`NameSetTooLarge` above the cap; any other exception
	means the set could not be built, and the caller refuses the turn."""
	if not _caller_may_have_tickets(user):
		return flow_mask.NameMatcher()
	with nod_access.sanctioned_read():
		teams = nod_access.own_teams(user)
	if not teams:
		return flow_mask.NameMatcher()
	with nod_access.sanctioned_read():
		pairs = _open_ticket_pairs(teams)
	hds = _distinct(row.customer for row in pairs)
	if len(hds) > FLOW_NAME_SET_CAP:
		raise NameSetTooLarge
	if not hds:
		return flow_mask.NameMatcher()
	# One query per record kind, whatever the number of tickets (NAME-09).
	hd_rows = frappe.get_all(
		flow_verified.HD_CUSTOMER, filters={"name": ["in", hds]}, fields=["name", "erpnext_customer"]
	)
	hd_map = {str(row.name): (str(row.erpnext_customer) if row.erpnext_customer else None) for row in hd_rows}
	erps = _distinct(hd_map.values())
	owners: dict[str, list[str]] = {}
	customer_names: dict[str, str] = {}
	if erps:
		for row in frappe.get_all(
			flow_verified.HD_CUSTOMER,
			filters={"erpnext_customer": ["in", erps]},
			fields=["name", "erpnext_customer"],
		):
			owners.setdefault(str(row.erpnext_customer), []).append(str(row.name))
		for row in frappe.get_all(
			flow_verified.CUSTOMER, filters={"name": ["in", erps]}, fields=["name", "customer_name"]
		):
			customer_names[str(row.name)] = str(row.customer_name or "")
	contact_ids = _distinct(row.contact for row in pairs)
	contact_names: dict[str, list[str]] = {}
	links: dict[str, list[str]] = {}
	if contact_ids:
		for link in frappe.get_all(
			flow_verified.DYNAMIC_LINK,
			filters={"parenttype": flow_verified.CONTACT, "parent": ["in", contact_ids], "link_doctype": flow_verified.CUSTOMER},
			fields=["parent", "link_name"],
		):
			links.setdefault(str(link.parent), []).append(str(link.link_name))
		for contact in frappe.get_all(
			flow_verified.CONTACT,
			filters={"name": ["in", contact_ids]},
			fields=["name", "first_name", "last_name", "full_name"],
		):
			contact_names[str(contact.name)] = [
				str(part) for part in (contact.first_name, contact.last_name, contact.full_name) if part
			]
	reader = _Prefetched(hd_map, owners, set(customer_names), set(contact_names), links)
	names: list[str] = []
	for row in pairs:
		hd = str(row.customer) if row.customer else None
		erp = flow_verified.verified_customer(hd, reader)
		if erp is None or hd is None:
			continue  # an unverified or ambiguous mapping contributes nothing
		names += [hd, erp]
		if customer_names.get(erp):
			names.append(customer_names[erp])
		contact = str(row.contact) if row.contact else None
		if flow_verified.verified_contact(contact, erp, reader) and contact is not None:
			names += contact_names.get(contact, [])
	return flow_mask.NameMatcher(names)


def name_refusal(texts: Sequence[str], user: str) -> str | None:
	"""T19: :data:`flow_turn.NAME_REFUSED` when any typed-text leaf names the verified customer or contact of one of
	``user``'s authorized open tickets, or when the set or the match cannot be computed; None otherwise. Each leaf is
	matched alone."""
	if not any(text.strip() for text in texts):
		return None  # nothing to match, so nothing to read
	try:
		matcher = caller_name_matcher(user)
		if matcher and any(matcher.matches(text) for text in texts):
			return flow_turn.NAME_REFUSED
	except Exception:
		return flow_turn.NAME_REFUSED
	return None
