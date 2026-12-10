"""``/ai-call-center/join?ticket=<id>``: the staff join page for a pending AI call (P2, HANDOFF-01 widget).

Login is required (a Guest is sent to the login page and back here). The page shows read-only ticket
context through the caller's own permissions (:func:`ai_call_center.handoff.join_view`); every case the
caller may not see, and every ticket without a pending call, is the same empty answer. The page joins the
call only through ``ai_call_center.api.handoff.request_grant`` (the server decides) and the worker's
room-token endpoint.
"""

from __future__ import annotations

import re
from urllib.parse import quote

import frappe
from frappe.exceptions import Redirect
from frappe.sessions import get_csrf_token

from ai_call_center import handoff

TICKET_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,139}$")
JOIN_PATH = "/ai-call-center/join"
no_cache = 1
sitemap = 0


def get_context(context):
	ticket = str(frappe.form_dict.get("ticket") or "")
	if frappe.session.user == "Guest":
		back = f"{JOIN_PATH}?ticket={quote(ticket, safe='')}"
		frappe.local.flags.redirect_location = f"/login?redirect-to={quote(back, safe='')}"
		raise Redirect

	view = handoff.join_view(ticket) if TICKET_ID.match(ticket) else None
	config = handoff.join_config()
	csp = handoff.join_csp(config)
	# Frappe's www renderer sends no per-page response headers (``context.headers`` is not read), so the policy
	# is delivered only as the <meta http-equiv> in join.html; every directive used is valid in a <meta>.
	context.csp = csp
	context.join_state = {
		"view": view,
		"config": config,
		"csrf_token": get_csrf_token(),
		"ticket_id": ticket,
	}
	context.title = "Join AI call"
	return context
