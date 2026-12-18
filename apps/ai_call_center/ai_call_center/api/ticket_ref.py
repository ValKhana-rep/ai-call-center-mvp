"""``ticket_ref.find_my_ticket`` (S3-9b): the signed-in user's own HD Ticket for a reserve-form reference.

The website asks this before it offers to create a request, so a guest who already has the ticket is
shown it instead of a second create. The server computes the scoped digest for the session user (the
same digest :func:`ai_call_center.ticket_request_ref.scope_request_ref` stores at insert) and returns the
ticket only when it was raised by that same user. Another user's ticket for the same reference is never
returned, and the lookup does not depend on the ticket's subject text.

* Guest -> ``frappe.PermissionError`` (HTTP 403).
* Malformed reference (blank, missing or not in the expected form) -> ``frappe.ValidationError`` (HTTP 417).
* Found -> ``{"ticket": "<HD Ticket name>"}``; not found -> ``{"ticket": None}``.
"""

from __future__ import annotations

import frappe
from frappe import _

from ai_call_center.ticket_request_ref import GUEST, REF_FIELD, REF_RE, guest_scoped_value, normalise_ref


@frappe.whitelist(methods=["GET"])
def find_my_ticket(ref: str) -> dict[str, str | None]:
	user = frappe.session.user
	if not user or user == GUEST:
		frappe.throw(_("Sign in to look up a request."), frappe.PermissionError)
	text = normalise_ref(ref)
	if text is None or not REF_RE.match(text):
		frappe.throw(_("The request reference is not in the expected form."), frappe.ValidationError)
	name = frappe.db.get_value(
		"HD Ticket",
		{REF_FIELD: guest_scoped_value(user, text), "raised_by": user},
		"name",
	)
	return {"ticket": name or None}
