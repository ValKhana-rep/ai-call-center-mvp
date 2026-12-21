"""Website User read scope for the core ``Event`` and ``Event Participants`` DocTypes (L-21; POLISH-BACKLOG).

ERPNext books every appointment as a Public ``Event`` whose only participant is the customer (``booking.py``,
docs/12 §3). The ``All`` role reads Public Events, so any portal guest could read every booking Event, its subject
(``Appointment with <customer name>``) and its participant list through the REST resource API. This module closes
that for a Website User (a user without Desk access, ``user_type`` ``Website User``): such a user reads an Event only
when they own it, or when one of its ``Event Participants`` rows names a Customer that is linked to a Contact of
theirs. A Contact is theirs when its ``user`` is the user or its ``email_id`` is the user's e-mail, the identity the
repo uses for a guest (``booking._customer_email``, ``flow_verified.verified_contact``: the Contact's Dynamic Link to
``Customer``).

The hooks only deny (Frappe ANDs every ``has_permission`` and ``permission_query_conditions`` entry). Desk users,
``Administrator`` and System Manager keep their native rules. A Website User may only read: every other ``ptype`` is
refused, and the list condition is ANDed with the native one.
"""

from __future__ import annotations

from typing import Any

import frappe

EVENT = "Event"
EVENT_PARTICIPANTS = "Event Participants"
CUSTOMER = "Customer"
WEBSITE_USER = "Website User"


def is_website_user(user: str | None = None) -> bool:
	"""A user without Desk access (``user_type`` ``Website User``). ``Administrator`` is never one."""
	user = user or frappe.session.user
	if user == "Administrator":
		return False
	return frappe.get_cached_value("User", user, "user_type") == WEBSITE_USER


def guest_customers(user: str) -> list[str]:
	"""The Customers linked to the Contacts of ``user`` (matched by ``Contact.user`` or ``Contact.email_id``)."""
	contacts = set(frappe.get_all("Contact", filters={"user": user}, pluck="name"))
	contacts.update(frappe.get_all("Contact", filters={"email_id": user}, pluck="name"))
	if not contacts:
		return []
	return [
		str(customer)
		for customer in frappe.get_all(
			"Dynamic Link",
			filters={
				"parenttype": "Contact",
				"parent": ["in", sorted(contacts)],
				"link_doctype": CUSTOMER,
			},
			pluck="link_name",
		)
	]


def _event_scope_sql(user: str) -> str:
	"""SQL over ``tabEvent``: the Event is owned by ``user`` or has a participant row naming one of their Customers."""
	clauses = [f"`tabEvent`.`owner` = {frappe.db.escape(user)}"]
	customers = guest_customers(user)
	if customers:
		names = ", ".join(frappe.db.escape(customer) for customer in customers)
		clauses.append(
			"`tabEvent`.`name` IN (SELECT `parent` FROM `tabEvent Participants` "
			"WHERE `parenttype` = 'Event' AND `reference_doctype` = 'Customer' "
			f"AND `reference_docname` IN ({names}))"
		)
	return "(" + " OR ".join(clauses) + ")"


def _event_readable(event: str | None, user: str) -> bool:
	"""The Event ``event`` is one the Website User ``user`` may read (owner, or a participant of a Customer of theirs)."""
	if not event:
		return False
	if frappe.db.get_value(EVENT, event, "owner") == user:
		return True
	customers = guest_customers(user)
	if not customers:
		return False
	return bool(
		frappe.db.exists(
			EVENT_PARTICIPANTS,
			{
				"parenttype": EVENT,
				"parent": event,
				"reference_doctype": CUSTOMER,
				"reference_docname": ["in", customers],
			},
		)
	)


def event_has_permission(
	doc: Any, ptype: str = "read", user: str | None = None, debug: bool = False
) -> bool:
	"""``has_permission`` hook of ``Event``: a Website User reads only an Event they own or participate in."""
	user = user or frappe.session.user
	if doc is None or not is_website_user(user):
		return True
	if ptype != "read":
		return False
	name = doc if isinstance(doc, str) else doc.get("name")
	return _event_readable(str(name) if name else None, user)


def event_participant_has_permission(
	doc: Any, ptype: str = "read", user: str | None = None, debug: bool = False
) -> bool:
	"""``has_permission`` hook of ``Event Participants``: a Website User reads a participant row only on an Event they
	may read (the row's parent decides)."""
	user = user or frappe.session.user
	if doc is None or not is_website_user(user):
		return True
	if ptype != "read":
		return False
	if isinstance(doc, str):
		parent = frappe.db.get_value(EVENT_PARTICIPANTS, doc, "parent")
	else:
		parent = doc.get("parent")
	return _event_readable(str(parent) if parent else None, user)


def event_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""``permission_query_conditions`` of ``Event`` (list, report view, ``get_list``, count). Empty for every user who
	is not a Website User, so the native condition alone applies."""
	user = user or frappe.session.user
	if not is_website_user(user):
		return ""
	return _event_scope_sql(user)


def event_participant_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""``permission_query_conditions`` of ``Event Participants``: a row is listed only where its parent Event is."""
	user = user or frappe.session.user
	if not is_website_user(user):
		return ""
	parents = f"SELECT `name` FROM `tabEvent` WHERE {_event_scope_sql(user)}"
	return f"`tabEvent Participants`.`parent` IN ({parents})"
