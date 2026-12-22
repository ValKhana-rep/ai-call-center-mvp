"""Per-user rate limit on portal (Website User) HD Ticket creation.

A Website User may create N HD Tickets per one-hour window (N = site config ``ai_call_center_ticket_rate_limit``,
default 10). The count is a native ``frappe.rate_limiter`` counter keyed by the session user, so the limit holds
for every HTTP path that inserts a ticket (Helpdesk ``new``, REST ``/api/resource/HD Ticket``,
``frappe.client.insert``), because it hangs off the ``HD Ticket`` ``before_insert`` doc event and not off one
method.

Only an HTTP request whose session user is a Website User is counted. Staff (System User), AI principals,
background jobs and inbound mail have no request or are not Website Users, so they are not limited. A refused
insert raises Frappe's ``RateLimitExceededError`` (HTTP 429) before any row is written.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import cint

DEFAULT_TICKET_RATE_LIMIT = 10
TICKET_RATE_WINDOW_SECONDS = 3600
TICKET_RATE_ENDPOINT = "ai_call_center.ticket_rate.portal_ticket"
WEBSITE_USER = "Website User"


def ticket_rate_limit() -> int:
	"""The portal ticket budget per window: site config ``ai_call_center_ticket_rate_limit``, else the default."""
	return cint(frappe.conf.get("ai_call_center_ticket_rate_limit")) or DEFAULT_TICKET_RATE_LIMIT


@rate_limit(
	limit=lambda: ticket_rate_limit(),
	seconds=TICKET_RATE_WINDOW_SECONDS,
	user_based=True,
	ip_based=False,
	endpoint=TICKET_RATE_ENDPOINT,
)
def _count_portal_ticket() -> None:
	"""Native frappe.rate_limiter counter: one budget per Website User for portal HD Ticket creation."""


def _has_request() -> bool:
	return getattr(frappe.local, "request", None) is not None


def count_portal_ticket(doc, method: str | None = None) -> None:
	"""HD Ticket ``before_insert``: count one insert against the session user when it is a portal user over HTTP.

	An AI principal (an AI service role holder) is exempt even though its ``user_type`` is ``Website User``: the AI
	roles have no desk access, so Frappe stores that type for them. A refused insert gets a fixed, human-readable
	message in place of Frappe's own wording.
	"""
	if not _has_request():
		return
	user = frappe.session.user
	if not user:
		return
	from ai_call_center.boundary import is_ai_role_holder

	if is_ai_role_holder(user) or frappe.get_cached_value("User", user, "user_type") != WEBSITE_USER:
		return
	try:
		_count_portal_ticket()
	except frappe.RateLimitExceededError:
		frappe.throw(
			_("You have sent too many requests. Please try again later."),
			frappe.RateLimitExceededError,
		)
