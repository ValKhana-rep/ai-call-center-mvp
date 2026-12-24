"""A Website User reads no core ``Event`` and no ``Event Participants`` row (L-21, L-69).

ERPNext books every appointment as a Public ``Event`` whose only participant is the customer (``booking.py``,
docs/12 §3). The ``All`` role reads Public Events, so any portal guest could read every booking Event, its subject
(``Appointment with <customer name>``) and its participant list through the REST resource API. This module closes
that for a Website User (a user without Desk access, ``user_type`` ``Website User``), ``Guest`` included: no document
read, also not of an Event they own or are a participant of, and an empty list. No portal page reads the native Event
for a customer. A ``DocShare`` on an Event still reaches that one Event: the document read (Frappe applies shares past
every ``has_permission`` hook) and lists built by the query engine, for example ``/api/v2/document/Event``
(``frappe/database/query.py`` ORs the shared names past the query conditions). ``frappe.get_list``
(``frappe/model/db_query.py``) adds shared rows only where user permissions or an if-owner rule apply.

The hooks only deny (Frappe ANDs every ``has_permission`` and ``permission_query_conditions`` entry). Desk users,
``Administrator`` and System Manager keep their native rules.
"""

from __future__ import annotations

from typing import Any

import frappe

WEBSITE_USER = "Website User"


def is_website_user(user: str | None = None) -> bool:
	"""A user without Desk access (``user_type`` ``Website User``). ``Administrator`` is never one."""
	user = user or frappe.session.user
	if user == "Administrator":
		return False
	return frappe.get_cached_value("User", user, "user_type") == WEBSITE_USER


def event_has_permission(
	doc: Any, ptype: str = "read", user: str | None = None, debug: bool = False
) -> bool:
	"""``has_permission`` hook of ``Event``: a Website User is refused every document. A check without a document
	passes here; the query condition below is what empties a list."""
	if doc is None:
		return True
	return not is_website_user(user)


def event_participant_has_permission(
	doc: Any, ptype: str = "read", user: str | None = None, debug: bool = False
) -> bool:
	"""``has_permission`` hook of ``Event Participants``: the same rule as for ``Event``."""
	if doc is None:
		return True
	return not is_website_user(user)


def event_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""``permission_query_conditions`` of ``Event`` (list, report view, ``get_list``, count): no row for a Website
	User. Empty for every other user, so the native condition alone applies."""
	return "1=0" if is_website_user(user) else ""


def event_participant_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""``permission_query_conditions`` of ``Event Participants``: the same rule as for ``Event``."""
	return "1=0" if is_website_user(user) else ""
