"""Desk metadata guard for the protected AI DocTypes (FND-02, docs/12 §1.2 "Protected records").

Frappe v16.56.0's Desk metadata methods write the ``_liked_by``, ``_user_tags``, ``_assign`` and
``_comments`` columns with raw ``frappe.db`` calls after a READ permission check, bypassing the
document controller (and so :func:`ai_call_center.boundary.guard_protected_write`). Each method is
replaced through the native ``override_whitelisted_methods`` hook (hooks.py) by a thin wrapper that
refuses - HTTP 403, one durable ``AI Action Log`` denial row - when the target DocType is protected,
and otherwise delegates unchanged to the original (same arguments, same HTTP verbs, same result).

Only these entry points are guarded; other raw ``frappe.db`` writes by server code are the accepted
residual risk recorded in docs/12 §1.3.

``assign_to.add`` validates its assignees (User Permissions on ``User``) only when the request names its canonical path,
so its wrapper names that path for the duration of the call (:func:`_as_endpoint`): upstream re-exports and MCP
``call_method`` are checked like the canonical route. ``assign_to.add_multiple`` always validates.

The same wrapper also guards the RPC secret read ``frappe.client.get_password`` (SEC-02a): refused on
every protected DocType (``AI Settings.pepper_secret``) for every caller, Administrator included.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from typing import Any

import frappe
from frappe import client
from frappe.core import notifications
from frappe.desk import like
from frappe.desk.doctype.event import event
from frappe.desk.doctype.tag import tag
from frappe.desk.form import assign_to, utils
from helpdesk.api import onboarding

from ai_call_center.boundary import (
	AUDITED_DOCTYPES,
	PROTECTED_DOCTYPES,
	ProtectedRecordError,
	is_ai_role_holder,
	record_denial,
)
from ai_call_center.booking_guard import is_booking_blind


def _assign_args(kwargs: dict[str, Any]) -> dict[str, Any]:
	args = kwargs.get("args") or frappe.local.form_dict
	if isinstance(args, str):
		try:
			args = json.loads(args)
		except ValueError:
			return {}
	return args if isinstance(args, dict) else {}


def _first_name(raw: Any) -> str | None:
	"""First document name of an ``add_multiple`` / ``remove_multiple`` list argument (a JSON list string or a
	list), for the denial row's ``target_name``; ``None`` when absent or not a list of names."""
	if isinstance(raw, str):
		try:
			raw = json.loads(raw)
		except ValueError:
			return None
	if isinstance(raw, list) and raw and isinstance(raw[0], str):
		return raw[0]
	return None


@contextmanager
def _as_endpoint(method: str) -> Iterator[None]:
	"""Make Frappe's ``assign_to.is_endpoint_call(method)`` true inside the block (a request's ``form_dict.cmd``,
	as ``/api/method/<method>`` sets it), then restore ``cmd``. Without a request the predicate stays false, so an
	in-process call is unchanged. An override wrapper is reached only by an RPC name (HTTP or MCP)."""
	form = frappe.local.form_dict
	present, previous = "cmd" in form, form.get("cmd")
	form["cmd"] = method
	try:
		yield
	finally:
		if present:
			form["cmd"] = previous
		else:
			form.pop("cmd", None)


def _guard(
	name: str,
	original: Callable[..., Any],
	target: Callable[[dict[str, Any]], tuple[Any, Any]],
	reason: str = "protected_record_desk_metadata",
	*,
	refuse_ai: bool = False,
	endpoint: str | None = None,
):
	"""Whitelist a wrapper ``name`` of ``original`` (same HTTP verbs) that refuses protected targets."""

	def wrapper(**kwargs: Any) -> Any:
		doctype, docname = target(kwargs)
		if doctype in PROTECTED_DOCTYPES:
			record_denial(doctype, docname, result_code="protected_record", reason=reason)
			raise ProtectedRecordError(
				f"{doctype} is written only by the ai_call_center server-side journal and audit path."
			)
		if refuse_ai and is_ai_role_holder(frappe.session.user):
			if doctype in AUDITED_DOCTYPES:
				record_denial(
					doctype, docname, result_code="permission_denied", reason="native_permission_layer"
				)
			raise ProtectedRecordError("Assignment is not available to AI principals.")
		with _as_endpoint(endpoint) if endpoint else nullcontext():
			return frappe.call(original, **kwargs)

	wrapper.__name__ = wrapper.__qualname__ = name
	wrapper.__doc__ = original.__doc__
	methods = frappe.allowed_http_methods_for_whitelisted_func.get(original)
	return frappe.whitelist(methods=list(methods) if methods else None)(wrapper)


def _refuse_ai_principals(
	name: str, original: Callable[..., Any], refused: Callable[[str], bool] = is_ai_role_holder
):
	"""As :func:`_guard`, but refuses (403) every principal ``refused`` names whatever the target. Used for
	``get_first_ticket`` (helpdesk onboarding leaks ticket existence; AI role holders) and ``get_events`` (the
	calendar reads Public ``Event`` rows with raw SQL, bypassing ``permission_query_conditions``; booking-blind
	principals, F-EVT)."""

	def wrapper(**kwargs: Any) -> Any:
		if refused(frappe.session.user):
			raise frappe.PermissionError("This endpoint is not available to AI principals.")
		return frappe.call(original, **kwargs)

	wrapper.__name__ = wrapper.__qualname__ = name
	wrapper.__doc__ = original.__doc__
	methods = frappe.allowed_http_methods_for_whitelisted_func.get(original)
	return frappe.whitelist(methods=list(methods) if methods else None)(wrapper)


toggle_like = _guard("toggle_like", like.toggle_like, lambda kw: (kw.get("doctype"), kw.get("name")))
add_tag = _guard("add_tag", tag.add_tag, lambda kw: (kw.get("dt"), kw.get("dn")))
add_tags = _guard("add_tags", tag.add_tags, lambda kw: (kw.get("dt"), None))
remove_tag = _guard("remove_tag", tag.remove_tag, lambda kw: (kw.get("dt"), kw.get("dn")))
assign_add = _guard(
	"assign_add",
	assign_to.add,
	lambda kw: (_assign_args(kw).get("doctype"), _assign_args(kw).get("name")),
	refuse_ai=True,
	endpoint="frappe.desk.form.assign_to.add",
)
# All four assign wrappers refuse AI role holders before delegating. Without this, ``remove_multiple``
# (which skips unassigned documents without a permission check) answered an AI principal 200 for an
# unassigned ticket and 403 for an assigned one: an oracle for the existence of an assignment.
assign_add_multiple = _guard(
	"assign_add_multiple",
	assign_to.add_multiple,
	lambda kw: (_assign_args(kw).get("doctype"), _first_name(_assign_args(kw).get("name"))),
	refuse_ai=True,
)
assign_remove = _guard(
	"assign_remove",
	assign_to.remove,
	lambda kw: (kw.get("doctype"), kw.get("name")),
	refuse_ai=True,
)
assign_remove_multiple = _guard(
	"assign_remove_multiple",
	assign_to.remove_multiple,
	lambda kw: (kw.get("doctype"), _first_name(kw.get("names"))),
	refuse_ai=True,
)
add_comment = _guard(
	"add_comment", utils.add_comment, lambda kw: (kw.get("reference_doctype"), kw.get("reference_name"))
)
# frappe.client.get_password returns a decrypted Password field to System Manager / Administrator
# (frappe/client.py:346-355 at v16.56.0); on protected DocTypes (AI Settings.pepper_secret) it is
# refused for every caller. Server-side Document.get_password / get_decrypted_password is unaffected.
get_password = _guard(
	"get_password",
	client.get_password,
	lambda kw: (kw.get("doctype"), kw.get("name")),
	reason="protected_record_password_read",
)
get_first_ticket = _refuse_ai_principals("get_first_ticket", onboarding.get_first_ticket)


def _calendar_refused(user: str) -> bool:
	"""Principals refused the calendar: every AI role holder (all three roles, ``AI Automation`` included: O1,
	``boundary.is_ai_role_holder``) and every booking-blind principal (Nod-only, F-EVT)."""
	return is_ai_role_holder(user) or is_booking_blind(user)


get_events = _refuse_ai_principals("get_events", event.get_events, _calendar_refused)


def get_todays_events(as_list: bool = False) -> Any:
	"""The Desk notification counter of ``Event`` (``frappe.core.notifications.get_todays_events``) calls the
	native ``get_events`` in Python, past the whitelisted-method override above; AI role holders (all three roles)
	and booking-blind Nod-only principals (F-EVT) get no count and no rows (G3, O1). Everyone else gets the native
	answer."""
	if _calendar_refused(frappe.session.user):
		return [] if as_list else 0
	return notifications.get_todays_events(as_list=as_list)


def get_notification_config() -> dict[str, Any]:
	"""``notification_config`` hook: replaces the native ``Event`` counter with :func:`get_todays_events`
	(frappe merges every app's config in installed-app order, ours last)."""
	return {"for_doctype": {"Event": "ai_call_center.desk_guard.get_todays_events"}}


# Native dotted path -> guard (hooks.py `override_whitelisted_methods` lists exactly these).
GUARDED = {
	"frappe.desk.like.toggle_like": "ai_call_center.desk_guard.toggle_like",
	"frappe.desk.doctype.tag.tag.add_tag": "ai_call_center.desk_guard.add_tag",
	"frappe.desk.doctype.tag.tag.add_tags": "ai_call_center.desk_guard.add_tags",
	"frappe.desk.doctype.tag.tag.remove_tag": "ai_call_center.desk_guard.remove_tag",
	"frappe.desk.form.assign_to.add": "ai_call_center.desk_guard.assign_add",
	"frappe.desk.form.assign_to.add_multiple": "ai_call_center.desk_guard.assign_add_multiple",
	"frappe.desk.form.assign_to.remove": "ai_call_center.desk_guard.assign_remove",
	"frappe.desk.form.assign_to.remove_multiple": "ai_call_center.desk_guard.assign_remove_multiple",
	"frappe.desk.form.utils.add_comment": "ai_call_center.desk_guard.add_comment",
	"frappe.client.get_password": "ai_call_center.desk_guard.get_password",
	"frappe.desk.doctype.event.event.get_events": "ai_call_center.desk_guard.get_events",
	"helpdesk.api.onboarding.get_first_ticket": "ai_call_center.desk_guard.get_first_ticket",
}
