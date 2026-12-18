"""``ticket_ref.find_my_ticket`` (S3-9b): the signed-in user's own HD Ticket for a reserve-form reference.

The website asks this before it offers to create a request, so a guest who already has the ticket is
shown it instead of a second create. The server computes the scoped digest for the session user (the
same digest :func:`ai_call_center.ticket_request_ref.scope_request_ref` stores at insert) and returns the
ticket only when it was raised by that same user. Another user's ticket for the same reference is never
returned, and the lookup does not depend on the ticket's subject text.

Covered by the AI boundary (``boundary.ai_method``, docs/12 §2.1): a read (``GET``) for the help-portal
customer role ``HD Customer`` only, the role the connected site's portal accounts hold. Staff and other
roles are refused by the boundary (``role_missing``).

* Guest (no credentials) -> 401 ``unauthenticated`` (reason ``no_credentials``), boundary refusal.
* Signed in without ``HD Customer`` (staff, or no role) -> 403 ``forbidden`` (reason ``role_missing``).
* Malformed reference (blank, missing or not in the expected form) -> 400 ``invalid_request``.
* Found -> 200 ``ok``, ``data.ticket`` = the HD Ticket name; not found -> 200 ``ok``, ``data.ticket`` = null.
"""

from __future__ import annotations

from typing import Any

import frappe

from ai_call_center.boundary import InvalidRequest, Unauthenticated, ai_method, text
from ai_call_center.ticket_request_ref import GUEST, REF_FIELD, REF_RE, guest_scoped_value, normalise_ref

# The help-portal customer role (Helpdesk's ``HD Customer``): the role of the connected site's portal accounts
# (tests/test_ticket_ref_lookup.py and tests/test_ticket_request_ref.py create them the same way).
PORTAL_ROLE = "HD Customer"


@ai_method(roles=(PORTAL_ROLE,), methods=("GET",), fields={"ref": text(1, 128)})
def find_my_ticket(ref: str) -> dict[str, Any]:
	user = frappe.session.user
	if not user or user == GUEST:
		raise Unauthenticated("no_credentials")  # unreachable: the boundary refuses Guest first
	text_ref = normalise_ref(ref)
	if text_ref is None or not REF_RE.match(text_ref):
		raise InvalidRequest("malformed_reference")
	name = frappe.db.get_value(
		"HD Ticket",
		{REF_FIELD: guest_scoped_value(user, text_ref), "raised_by": user},
		"name",
	)
	return {"ticket": name or None}
