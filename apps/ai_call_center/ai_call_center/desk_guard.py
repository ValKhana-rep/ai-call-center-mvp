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
from frappe.core.doctype.communication import email as communication_email
from frappe.desk import like
from frappe.desk.doctype.event import event
from frappe.desk.doctype.tag import tag
from frappe.desk.form import assign_to, document_follow, utils
from frappe.utils import print_format as utils_print_format
from frappe.utils import print_format_generator, sbool, weasyprint, weasyprint_legacy
from frappe.www import printview
from helpdesk.api import onboarding

from ai_call_center.booking_guard import (
	is_booking_blind,
	refuse_agent_appointment_email,
	refuse_agent_appointment_follow,
	refuse_agent_appointment_print,
)
from ai_call_center.booking_setup import APPOINTMENT
from ai_call_center.boundary import (
	AUDITED_DOCTYPES,
	PROTECTED_DOCTYPES,
	ProtectedRecordError,
	is_ai_role_holder,
	record_denial,
)
from ai_call_center.event_guard import is_website_user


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
	calendar reads Public ``Event`` rows with raw SQL, bypassing ``permission_query_conditions``; the principals
	:func:`_calendar_refused` names)."""

	def wrapper(**kwargs: Any) -> Any:
		if refused(frappe.session.user):
			raise frappe.PermissionError("This endpoint is not available to this user.")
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
	``boundary.is_ai_role_holder``), every booking-blind principal (Nod-only, F-EVT) and every Website User (L-21:
	a DocShare does not open the calendar; the document read keeps Frappe's share rules)."""
	return is_ai_role_holder(user) or is_booking_blind(user) or is_website_user(user)


get_events = _refuse_ai_principals("get_events", event.get_events, _calendar_refused)


def get_todays_events(as_list: bool = False) -> Any:
	"""The Desk notification counter of ``Event`` (``frappe.core.notifications.get_todays_events``) calls the
	native ``get_events`` in Python, past the whitelisted-method override above; AI role holders (all three roles),
	booking-blind Nod-only principals (F-EVT) and Website Users (L-21) get no count and no rows (G3, O1). Everyone
	else gets the native answer."""
	if _calendar_refused(frappe.session.user):
		return [] if as_list else 0
	return notifications.get_todays_events(as_list=as_list)


def get_notification_config() -> dict[str, Any]:
	"""``notification_config`` hook: replaces the native ``Event`` counter with :func:`get_todays_events`
	(frappe merges every app's config in installed-app order, ours last)."""
	return {"for_doctype": {"Event": "ai_call_center.desk_guard.get_todays_events"}}


def _doc_targets(doc: Any, name: Any = None) -> list[tuple[Any, Any]]:
	"""``(doctype, name)`` of a print entry's ``doc`` argument: a doctype with a name, or a JSON document (a dict or its
	string). An unreadable argument yields no doctype, so it is not refused here and the native call answers it."""
	if isinstance(doc, str) and name is not None:
		return [(doc, name)]
	if isinstance(doc, str):
		try:
			doc = json.loads(doc)
		except ValueError:
			return [(doc, None)]
	if isinstance(doc, dict):
		return [(doc.get("doctype"), doc.get("name"))]
	return [(None, None)]


def _multi_targets(doctype: Any, name: Any) -> list[tuple[Any, Any]]:
	"""``(doctype, name)`` pairs of ``download_multi_pdf``: a ``{doctype: [names]}`` mapping, or one doctype and a list
	of names (a JSON list string or a list), as the native function reads them."""
	if isinstance(doctype, str) and doctype.lstrip().startswith("{"):
		try:
			doctype = json.loads(doctype)
		except ValueError:
			pass
	if isinstance(doctype, dict):
		return [
			(dt, n) for dt, names in doctype.items() for n in (names if isinstance(names, list) else [names])
		]
	names = name
	if isinstance(names, str):
		try:
			names = json.loads(names)
		except ValueError:
			names = [names]
	return [(doctype, n) for n in (names if isinstance(names, list) else [names])]


def _guard_print(
	name: str,
	original: Callable[..., Any],
	targets: Callable[[dict[str, Any]], list[tuple[Any, Any]]],
	refuse: Callable[[str | None], None] = refuse_agent_appointment_print,
):
	"""Whitelist a wrapper ``name`` of a print entry point that can render an Appointment (US-E1). For each target that
	is an Appointment, a user holding ``Agent`` without ``print`` on that booking is refused BEFORE the native runs
	(:func:`booking_guard.refuse_agent_appointment_print`, recorded as ``agent_read_only_appointment_print``); everything
	else is delegated unchanged, with the same HTTP verbs and the same guest access. ``before_print`` does not run on the
	legacy WeasyPrint paths, so these wrappers are their only guard. ``refuse`` is the per-entry check: the e-mail
	wrapper passes :func:`booking_guard.refuse_agent_appointment_email`, the follow wrappers
	:func:`booking_guard.refuse_agent_appointment_follow`."""

	def wrapper(**kwargs: Any) -> Any:
		for doctype, docname in targets(kwargs):
			if doctype == APPOINTMENT:
				refuse(None if docname is None else str(docname))
		return frappe.call(original, **kwargs)

	wrapper.__name__ = wrapper.__qualname__ = name
	wrapper.__doc__ = original.__doc__
	methods = frappe.allowed_http_methods_for_whitelisted_func.get(original)
	return frappe.whitelist(
		allow_guest=original in frappe.guest_methods,
		methods=list(methods) if methods else None,
	)(wrapper)


get_html_and_style = _guard_print(
	"get_html_and_style",
	printview.get_html_and_style,
	lambda kw: _doc_targets(kw.get("doc"), kw.get("name")),
)
get_rendered_raw_commands = _guard_print(
	"get_rendered_raw_commands",
	printview.get_rendered_raw_commands,
	lambda kw: _doc_targets(kw.get("doc"), kw.get("name")),
)
print_download_pdf = _guard_print(
	"print_download_pdf",
	utils_print_format.download_pdf,
	lambda kw: [(kw.get("doctype"), kw.get("name"))],
)
print_download_multi_pdf = _guard_print(
	"print_download_multi_pdf",
	utils_print_format.download_multi_pdf,
	lambda kw: _multi_targets(kw.get("doctype"), kw.get("name")),
)
print_download_multi_pdf_async = _guard_print(
	"print_download_multi_pdf_async",
	utils_print_format.download_multi_pdf_async,
	lambda kw: _multi_targets(kw.get("doctype"), kw.get("name")),
)
print_by_server = _guard_print(
	"print_by_server",
	utils_print_format.print_by_server,
	lambda kw: [(kw.get("doctype"), kw.get("name"))],
)
generator_download_pdf = _guard_print(
	"generator_download_pdf",
	print_format_generator.download_pdf,
	lambda kw: [(kw.get("doctype"), kw.get("name"))],
)
render_builder_preview = _guard_print(
	"render_builder_preview",
	print_format_generator.render_builder_preview,
	lambda kw: [(kw.get("doctype"), kw.get("name"))],
)
download_builder_preview_pdf = _guard_print(
	"download_builder_preview_pdf",
	print_format_generator.download_builder_preview_pdf,
	lambda kw: [(kw.get("doctype"), kw.get("name"))],
)
weasyprint_download_pdf = _guard_print(
	"weasyprint_download_pdf",
	weasyprint.download_pdf,
	lambda kw: [(kw.get("doctype"), kw.get("name"))],
)
legacy_download_pdf = _guard_print(
	"legacy_download_pdf",
	weasyprint_legacy.download_pdf,
	lambda kw: [(kw.get("doctype"), kw.get("name"))],
)
# E1 e-mail gate: Frappe's native ``make`` checks ``email`` through the share fallback, so a read share would pass it.
communication_email_make = _guard_print(
	"communication_email_make",
	communication_email.make,
	lambda kw: [(kw.get("doctype"), kw.get("name"))],
	refuse=refuse_agent_appointment_email,
)
# E1 follow gate: a follow e-mails the booking's changes in digests. ``update_follow`` calls ``follow_document`` in
# Python, past the override, so both are wrapped; unfollowing is never refused.
follow_document = _guard_print(
	"follow_document",
	document_follow.follow_document,
	lambda kw: [(kw.get("doctype"), kw.get("doc_name"))],
	refuse=refuse_agent_appointment_follow,
)
update_follow = _guard_print(
	"update_follow",
	document_follow.update_follow,
	lambda kw: [(kw.get("doctype"), kw.get("doc_name"))] if sbool(kw.get("following")) else [],
	refuse=refuse_agent_appointment_follow,
)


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
	# US-E1: print entry points that can render a booking; the legacy WeasyPrint branches bypass before_print.
	"frappe.www.printview.get_html_and_style": "ai_call_center.desk_guard.get_html_and_style",
	"frappe.www.printview.get_rendered_raw_commands": "ai_call_center.desk_guard.get_rendered_raw_commands",
	"frappe.utils.print_format.download_pdf": "ai_call_center.desk_guard.print_download_pdf",
	"frappe.utils.print_format.download_multi_pdf": "ai_call_center.desk_guard.print_download_multi_pdf",
	"frappe.utils.print_format.download_multi_pdf_async": (
		"ai_call_center.desk_guard.print_download_multi_pdf_async"
	),
	"frappe.utils.print_format.print_by_server": "ai_call_center.desk_guard.print_by_server",
	"frappe.utils.print_format_generator.download_pdf": "ai_call_center.desk_guard.generator_download_pdf",
	"frappe.utils.print_format_generator.render_builder_preview": (
		"ai_call_center.desk_guard.render_builder_preview"
	),
	"frappe.utils.print_format_generator.download_builder_preview_pdf": (
		"ai_call_center.desk_guard.download_builder_preview_pdf"
	),
	"frappe.utils.weasyprint.download_pdf": "ai_call_center.desk_guard.weasyprint_download_pdf",
	"frappe.utils.weasyprint_legacy.download_pdf": "ai_call_center.desk_guard.legacy_download_pdf",
	"frappe.core.doctype.communication.email.make": "ai_call_center.desk_guard.communication_email_make",
	"frappe.desk.form.document_follow.follow_document": "ai_call_center.desk_guard.follow_document",
	"frappe.desk.form.document_follow.update_follow": "ai_call_center.desk_guard.update_follow",
}
