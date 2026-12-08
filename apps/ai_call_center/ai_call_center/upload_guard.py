"""Upload route guard (ACC guard, docs/12 §1.11): ``frappe.handler.upload_file`` cannot run a guarded method.

Frappe's upload handler (``frappe.handler.upload_file``, v16.56.0) reads a form ``method``, resolves it with
``frappe.get_attr`` (it does not consult ``override_whitelisted_methods``) and calls the result with no arguments.
So a guarded native writer (the setup wizard, Telephony's ``fetch_applications``) named there would run without its
override wrapper. The guard therefore sits on every route that reaches the upload handler:

* ``hooks.py`` ``override_whitelisted_methods`` maps the three dotted or short names of the handler (``upload_file``,
  ``frappe.handler.upload_file`` and ``frappe.api.v2.upload_file``; :data:`OVERRIDE_KEYS`) to :func:`upload_file` here.
  Frappe applies the map in ``handler.execute_cmd`` (legacy ``cmd``, ``/api/method``, ``/api/v1/method``, ``POST /``),
  ``api.v2.handle_rpc_call`` (``/api/v2/method/<method>`` and the MCP ``call_method`` tool) and so reaches the wrapper.
* ``/api/v2/method/upload_file`` is a *static* route in ``frappe.api.v2`` (``Rule("/method/upload_file",
  endpoint=upload_file)``) that is matched before ``/method/<method>`` and calls the native handler directly, so the
  override map is never consulted for it. :func:`refuse_v2_static_upload_route` (an ``auth_hooks`` entry, which runs
  after Frappe has authenticated the request, for cookie, token and bearer callers alike) applies the same check to
  that route before the endpoint runs.
* :func:`refuse_guarded_upload` is the one check, used by both. It reads the form ``method``: a non-string is refused;
  a name that is guarded (:data:`UPLOAD_FILE_GUARDS`, literally or by the function it resolves to, so re-export aliases
  are caught) is refused unless the caller meets that guard. A Guest on a site where guest uploads are off is handed to
  the native handler without any name being resolved (it refuses the Guest itself). Everything else runs unchanged.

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
# The three keys of the override map: the short name (``cmd`` / ``/api/.../method/upload_file``), the dotted native
# name, and the second dotted alias ``frappe.api.v2.upload_file`` (``frappe.api.v2`` imports the same function).
OVERRIDE_KEYS = ("upload_file", "frappe.handler.upload_file", "frappe.api.v2.upload_file")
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


def refuse_guarded_upload(method: Any) -> None:
	"""Refuse the upload route for a form ``method`` the session user may not reach (the one check, shared by the
	override wrapper :func:`upload_file` and the static v2 route hook). ``None`` (no ``method``) is not checked here.
	Raises ``frappe.PermissionError`` with :data:`REFUSED`; returns normally when the native handler may run."""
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
	if fn is _NATIVE_UPLOAD_FILE or fn is upload_file:
		raise frappe.PermissionError(REFUSED)  # the upload route named as its own method would recurse
	module, qualname = getattr(fn, "__module__", None), getattr(fn, "__qualname__", None)
	kind = UPLOAD_FILE_GUARDS.get(f"{module}.{qualname}") if module and qualname else None
	if kind is not None and not _meets_guard(kind):
		raise frappe.PermissionError(REFUSED)


def refuse_v2_static_upload_route() -> None:
	"""``auth_hooks`` entry: ``POST /api/v2/method/upload_file`` (trailing slash optional) is a static route that calls the
	native handler without the override map, so the guard runs here, for the same ``method`` the handler would resolve.

	It is an ``auth_hooks`` entry rather than a ``before_request`` one because Frappe runs ``before_request`` before it
	authenticates ``Authorization`` header callers (``validate_auth``), so the session user is not yet the caller's; the
	auth hooks run after authentication on every route. Other requests return at once."""
	request = frappe.request
	if request is None or request.method != "POST" or request.path.rstrip("/") != V2_UPLOAD_ROUTE:
		return
	refuse_guarded_upload(frappe.form_dict.get("method"))


# Whitelisted with the native handler's settings (who may call, by which verb), so Frappe's own checks are unchanged.
@frappe.whitelist(allow_guest=_ALLOW_GUEST, methods=_METHODS)
def upload_file() -> Any:
	"""The override for ``upload_file``: refuse a guarded ``method`` for the caller, else run the native handler."""
	refuse_guarded_upload(frappe.form_dict.get("method"))
	return _NATIVE_UPLOAD_FILE()
