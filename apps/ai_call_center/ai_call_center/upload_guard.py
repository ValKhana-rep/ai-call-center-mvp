"""Upload route guard (ACC guard, docs/12 §1.11): ``frappe.handler.upload_file`` cannot run a guarded method.

Frappe's upload handler (``frappe.handler.upload_file``, v16.56.0) reads a form ``method``, resolves it with
``frappe.get_attr`` (it does not consult ``override_whitelisted_methods``) and calls the result with no arguments.
So a guarded native writer (the setup wizard, Telephony's ``fetch_applications``) named there would run without its
override wrapper. Every route that reaches the upload handler dispatches through the override map first, by the
exact name the caller sent, so the guard lives on the dispatch itself:

* ``hooks.py`` ``override_whitelisted_methods`` maps both ``upload_file`` (the legacy ``cmd`` / ``/api/method/upload_file``
  / ``/api/v1/method/upload_file`` / ``/api/v2/method/upload_file`` / MCP ``call_method`` spelling) and
  ``frappe.handler.upload_file`` to :func:`upload_file` here. Frappe applies the map in ``handler.execute_cmd`` (legacy
  ``cmd`` and v1 routes, ``POST /``), ``api.v2.handle_rpc_call`` (v2 route) and the MCP ``call_method`` tool (through
  ``v2.handle_rpc_call``), so no entry point is missed.
* :func:`upload_file` reads the form ``method``. A non-string is refused. A name that is guarded (:data:`UPLOAD_FILE_GUARDS`,
  literally or by the function it resolves to, so re-export aliases are caught) is refused unless the caller meets that
  guard. Everything else runs the native upload handler unchanged.

The wrapper copies the native upload handler's whitelist settings (guest access and HTTP methods), so who may call the
route and by which verb is unchanged. The native handler is captured once at import and called directly, so the
wrapper never recurses through its own override.

Residual, narrowed and not closed here (Frappe upstream): other whitelisted functions that take no required arguments
and are not in :data:`UPLOAD_FILE_GUARDS` remain reachable through the upload route's ``method`` form value.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe import handler as frappe_handler

ADMINISTRATOR = "Administrator"
SYSTEM_MANAGER = "System Manager"
GUEST = "Guest"
REFUSED = "This method is not available through upload_file for this user."

UPLOAD_GUARD_PREFIX = "ai_call_center.upload_guard."
OVERRIDE_TARGET = f"{UPLOAD_GUARD_PREFIX}upload_file"
# The two keys of the override map: the short name (``cmd`` / ``/api/.../method/upload_file``) and the dotted native name.
OVERRIDE_KEYS = ("upload_file", "frappe.handler.upload_file")

# Setup wizard writers and signup reader (setup_guard), and Telephony's list (upstream_guard), both native and wrapper
# paths, with the role each guard enforces: "administrator" (setup wizard) or "system_manager" (Telephony's list, which
# Administrator also passes). Kept as literals so this module imports neither the CRM nor the Telephony package; the
# test suite asserts this table equals setup_guard.GUARDED, upstream_guard.GUARDED_UPSTREAM and the wrapper names.
_SETUP_WIZARD_WRITERS = (
	"setup_complete",
	"initialize_system_settings_and_user",
	"load_messages",
	"load_user_details",
)
UPLOAD_FILE_GUARDS: dict[str, str] = {
	**{f"frappe.desk.page.setup_wizard.setup_wizard.{n}": "administrator" for n in _SETUP_WIZARD_WRITERS},
	**{f"ai_call_center.setup_guard.{n}": "administrator" for n in _SETUP_WIZARD_WRITERS},
	"telephony.twilio.api.fetch_applications": "system_manager",
	"ai_call_center.upstream_guard.fetch_applications": "system_manager",
}

# The native handler, captured before the override can be reached; the wrapper calls this object directly.
_NATIVE_UPLOAD_FILE = frappe_handler.upload_file
_ALLOW_GUEST = _NATIVE_UPLOAD_FILE in frappe.guest_methods
_METHODS = list(frappe.allowed_http_methods_for_whitelisted_func.get(_NATIVE_UPLOAD_FILE, ["POST"]))


def _meets_guard(kind: str) -> bool:
	user = frappe.session.user
	if user == ADMINISTRATOR:
		return True  # holds every role; the setup wizard is Administrator only, so it passes both kinds
	return kind == "system_manager" and SYSTEM_MANAGER in frappe.get_roles(user)


def _resolve(name: str) -> Any | None:
	"""The callable ``name`` resolves to, the one the upload handler would call. ``None`` for a Guest whose name does not
	resolve (the native handler then fails on the same lookup, so nothing runs). A logged-in caller whose name does not
	resolve is refused outright (fail closed)."""
	try:
		return frappe.get_attr(name)
	except Exception:
		if frappe.session.user == GUEST:
			return None
		raise frappe.PermissionError(REFUSED) from None


def _refuse_guarded(method: Any) -> None:
	if not isinstance(method, str):
		raise frappe.PermissionError(REFUSED)
	name = method.strip()
	if not name:
		return
	kind = UPLOAD_FILE_GUARDS.get(name)
	if kind is None:
		fn = _resolve(name)
		if fn is None:
			return
		if fn is _NATIVE_UPLOAD_FILE or fn is upload_file:
			raise frappe.PermissionError(REFUSED)  # the upload route named as its own method would recurse
		module, qualname = getattr(fn, "__module__", None), getattr(fn, "__qualname__", None)
		kind = UPLOAD_FILE_GUARDS.get(f"{module}.{qualname}") if module and qualname else None
	if kind is not None and not _meets_guard(kind):
		raise frappe.PermissionError(REFUSED)


# Whitelisted with the native handler's settings (who may call, by which verb), so Frappe's own checks are unchanged.
@frappe.whitelist(allow_guest=_ALLOW_GUEST, methods=_METHODS)
def upload_file() -> Any:
	"""The override for ``upload_file``: refuse a guarded ``method`` for the caller, else run the native handler."""
	method = frappe.form_dict.get("method")
	if method is not None:
		_refuse_guarded(method)
	return _NATIVE_UPLOAD_FILE()
