"""Upload route guard (ACC guard, docs/12 §1.11): ``frappe.handler.upload_file`` cannot run a guarded method.

Frappe's upload handler (``frappe.handler.upload_file``, v16.56.0) reads a form ``method``, resolves it with
``frappe.get_attr`` (it does not consult ``override_whitelisted_methods``) and calls the result with no arguments.
So a guarded native writer (the setup wizard, Telephony's ``fetch_applications``) named there would run without its
override wrapper. Every check lives in an override wrapper, because the MCP ``call_method`` tool replaces
``frappe.local.form_dict`` with its own tool arguments AFTER the auth hooks have run and then calls
``api.v2.handle_rpc_call``, which applies ``override_whitelisted_methods``. A check in an ``auth_hooks`` entry therefore
never sees the arguments of an MCP call; a wrapper that reads ``form_dict`` at call time does.

The covered dispatch points:

* The override wrapper :func:`upload_file`. ``hooks.py`` ``override_whitelisted_methods`` maps every dispatch name of the
  upload handler (:data:`OVERRIDE_KEYS`) to it: the short name (legacy ``cmd``, ``/api/method``, ``/api/v1/method``,
  ``POST /`` and MCP ``call_method``), the dotted native name, the second dotted alias ``frappe.api.v2.upload_file``
  (``frappe.api.v2`` imports the same function) and Helpdesk's module-level re-export
  ``helpdesk.extends.data_import.upload_file``. The wrapper refuses a guarded ``method`` (aliases resolved) and otherwise
  runs the native handler.
* The override wrapper :func:`bulk_insert` for Helpdesk's ``helpdesk.extends.data_import.bulk_insert``. It has no role
  check and calls the upload handler IN-PROCESS with the request's form, so the same check runs before it delegates to the
  native ``bulk_insert`` (captured in a closure).
* The static route ``POST /api/v2/method/upload_file`` (trailing slash optional). ``frappe.api.v2`` registers
  ``upload_file`` as a static ``Rule`` ahead of ``/method/<method>`` and calls the native handler directly, so the
  override map is never consulted for it. :func:`refuse_v2_static_upload_route` (an ``auth_hooks`` entry, hooks.py) runs
  the same check before the endpoint. It is an ``auth_hooks`` entry, not ``before_request``, because Frappe runs
  ``before_request`` before it authenticates ``Authorization`` header callers.

:func:`refuse_guarded_upload` is the one alias-resolving check, used by all three. It reads the form ``method``: a
non-string is refused; a name that is guarded (:data:`UPLOAD_FILE_GUARDS`, literally or by the function it resolves to,
so re-export aliases are caught) is refused unless the caller meets that guard. A Guest on a site where guest uploads
are off is handed to the native handler without any name being resolved (it refuses the Guest itself). Everything else
runs unchanged.

Nothing here binds the native handler or the native ``bulk_insert`` to a module attribute: a module attribute that IS a
whitelisted native function is a dotted name that ``frappe.get_attr`` resolves, so the upload handler would call it with
no check. The natives are captured in closures by the factories below; the tests scan ``sys.modules`` and every installed
app for module attributes that are the native handler.

The wrappers copy the native whitelist settings (guest access and HTTP methods), so who may call each route and by which
verb is unchanged.

Residual, narrowed and not closed here (Frappe upstream): the upload handler resolves ``method`` without the override
map, so other whitelisted functions that take no required arguments and are not in :data:`UPLOAD_FILE_GUARDS` remain
reachable through the upload handler's ``method`` value. A re-export alias of a guarded target is refused by alias
resolution on the upload routes. New in-process callers of the upload handler in a future app version are caught by the
static scan in the tests (they must be added to the override map, or the test fails).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import frappe
from frappe import handler as frappe_handler

ADMINISTRATOR = "Administrator"
SYSTEM_MANAGER = "System Manager"
GUEST = "Guest"
REFUSED = "This method is not available through upload_file for this user."

UPLOAD_GUARD_PREFIX = "ai_call_center.upload_guard."
OVERRIDE_TARGET = f"{UPLOAD_GUARD_PREFIX}upload_file"
# The four keys of the upload handler's override map: the short name (``cmd`` / ``/api/.../method/upload_file``), the
# dotted native name, the second dotted alias ``frappe.api.v2.upload_file`` and Helpdesk's ``data_import`` re-export.
# Every module-level re-export is pinned by the static scan.
OVERRIDE_KEYS = (
	"upload_file",
	"frappe.handler.upload_file",
	"frappe.api.v2.upload_file",
	"helpdesk.extends.data_import.upload_file",
)
# Helpdesk's import endpoint: it calls the upload handler in-process, with the request's form and no role check.
BULK_INSERT_KEY = "helpdesk.extends.data_import.bulk_insert"
BULK_INSERT_TARGET = f"{UPLOAD_GUARD_PREFIX}bulk_insert"
# The static v2 route that bypasses the override map (see refuse_v2_static_upload_route), without its trailing slash.
V2_UPLOAD_ROUTE = "/api/v2/method/upload_file"
# The site setting Frappe's native upload handler reads to decide whether a Guest may upload at all.
GUEST_UPLOADS_SETTING = "allow_guests_to_upload_files"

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


def refuse_guarded_upload(method: Any) -> None:
	"""Refuse an upload-route call for a form ``method`` the session user may not reach (the alias-resolving check, shared
	by the override wrappers :func:`upload_file` and :func:`bulk_insert` and by the static v2 route). ``None`` (no
	``method``) is not checked here. Raises ``frappe.PermissionError`` with :data:`REFUSED`; returns normally when the
	native handler may run."""
	if method is None:
		return
	if not isinstance(method, str):
		raise frappe.PermissionError(REFUSED)
	name = method.strip()
	if not name:
		return
	kind = UPLOAD_FILE_GUARDS.get(name)
	if kind is not None:
		if not _meets_guard(kind):
			raise frappe.PermissionError(REFUSED)
		return
	if frappe.session.user == GUEST and not frappe.get_system_settings(GUEST_UPLOADS_SETTING):
		return  # the native handler refuses every Guest here; no name is resolved on the way
	fn = _resolve(name)
	if fn is None:
		return
	# The upload route named as its own method would call itself again (recursion); the handler is read at call time,
	# it is not held by this module.
	if fn is frappe_handler.upload_file or fn is upload_file:
		raise frappe.PermissionError(REFUSED)
	module, qualname = getattr(fn, "__module__", None), getattr(fn, "__qualname__", None)
	kind = UPLOAD_FILE_GUARDS.get(f"{module}.{qualname}") if module and qualname else None
	if kind is not None and not _meets_guard(kind):
		raise frappe.PermissionError(REFUSED)


def refuse_v2_static_upload_route() -> None:
	"""``auth_hooks`` entry (hooks.py), run after Frappe has authenticated the request on every transport.

	``POST /api/v2/method/upload_file`` (trailing slash optional) is a static route of ``frappe.api.v2``: it calls the
	native handler without the override map, so :func:`refuse_guarded_upload` runs here for the same form ``method`` the
	handler would resolve. Every other route reaches the upload handler through an override wrapper, and nothing else
	is checked here (a text ``method`` field of an ordinary method, such as ``make_access_log``, is not refused)."""
	request = frappe.request
	if request is None:
		return
	if request.method == "POST" and request.path.rstrip("/") == V2_UPLOAD_ROUTE:
		refuse_guarded_upload(frappe.form_dict.get("method"))


def _guard_upload_handler(native: Callable[[], Any]) -> Callable[[], Any]:
	"""The override for ``upload_file``: refuse a guarded ``method`` for the caller, else run ``native``. ``native`` is
	held by this closure only (never as a module attribute), and it is called directly, so the wrapper never recurses
	through its own override. The whitelist settings (guest access and HTTP methods) are the native handler's."""

	def upload_file() -> Any:
		refuse_guarded_upload(frappe.form_dict.get("method"))
		return native()

	upload_file.__qualname__ = "upload_file"
	methods = frappe.allowed_http_methods_for_whitelisted_func.get(native)
	return frappe.whitelist(
		allow_guest=native in frappe.guest_methods, methods=list(methods) if methods else ["POST"]
	)(upload_file)


def _guard_bulk_insert(native: Callable[..., Any]) -> Callable[..., Any]:
	"""The override for Helpdesk's ``bulk_insert``: refuse a guarded ``method`` for the caller, then run the native
	function with the caller's arguments (``frappe.call`` keeps only the arguments it declares). ``native`` is held by
	this closure only."""

	def bulk_insert(*args: Any, **kwargs: Any) -> Any:
		refuse_guarded_upload(frappe.form_dict.get("method"))
		return frappe.call(native, *args, **kwargs)

	bulk_insert.__qualname__ = "bulk_insert"
	methods = frappe.allowed_http_methods_for_whitelisted_func.get(native)
	return frappe.whitelist(
		allow_guest=native in frappe.guest_methods, methods=list(methods) if methods else None
	)(bulk_insert)


def _helpdesk_bulk_insert() -> Callable[..., Any]:
	"""Helpdesk's native ``bulk_insert``, read once at import. Imported here, not at module level, so the module keeps
	no attribute that is the native function."""
	from helpdesk.extends import data_import

	return data_import.bulk_insert


# Whitelisted with the native handler's settings (who may call, by which verb), so Frappe's own checks are unchanged.
upload_file = _guard_upload_handler(frappe_handler.upload_file)
bulk_insert = _guard_bulk_insert(_helpdesk_bulk_insert())
