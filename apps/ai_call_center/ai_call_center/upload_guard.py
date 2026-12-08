"""Upload route guard (ACC guard, docs/12 §1.11): ``frappe.handler.upload_file`` cannot run a guarded method.

Frappe's upload handler (``frappe.handler.upload_file``, v16.56.0) reads a form ``method``, resolves it with
``frappe.get_attr`` (it does not consult ``override_whitelisted_methods``) and calls the result with no arguments.
So a guarded native writer (the setup wizard, Telephony's ``fetch_applications``) named there would run without its
override wrapper. Three layers close that, and the first does not depend on the route:

* :func:`refuse_guarded_method` (``auth_hooks`` entry, hooks.py) runs after Frappe has authenticated EVERY request, on
  every transport, with the form already parsed. When the form ``method`` is a string whose stripped value is exactly a
  name in :data:`UPLOAD_FILE_GUARDS`, the request is refused unless the caller meets that target's guard, whatever the
  path or ``cmd``. It resolves nothing (no ``get_attr``, no alias lookup): a doc-method name such as ``restore_defaults``
  (``run_doc_method``) is never refused or resolved here. It covers the in-process handler too: Helpdesk's
  ``helpdesk.extends.data_import.bulk_insert`` (no role check) calls ``upload_file()`` with the same form.
* The override wrapper :func:`upload_file`: ``hooks.py`` ``override_whitelisted_methods`` maps every dispatch name of the
  handler (:data:`OVERRIDE_KEYS`) to it. Frappe applies the map in ``handler.execute_cmd`` (legacy ``cmd``,
  ``/api/method``, ``/api/v1/method``, ``POST /``), ``api.v2.handle_rpc_call`` (``/api/v2/method/<method>`` and the MCP
  ``call_method`` tool). The wrapper refuses a guarded ``method`` (aliases resolved) and otherwise runs the native handler.
* ``/api/v2/method/upload_file`` is a *static* route in ``frappe.api.v2`` (``Rule("/method/upload_file",
  endpoint=upload_file)``) that is matched before ``/method/<method>`` and calls the native handler directly, so the
  override map is never consulted for it. :func:`refuse_guarded_method` applies :func:`refuse_guarded_upload` (the
  same check as the wrapper, with alias resolution) to that route before the endpoint runs.

:func:`refuse_guarded_upload` is the one alias-resolving check, used by the wrapper and the static route. It reads the
form ``method``: a non-string is refused; a name that is guarded (:data:`UPLOAD_FILE_GUARDS`, literally or by the function
it resolves to, so re-export aliases are caught) is refused unless the caller meets that guard. A Guest on a site where
guest uploads are off is handed to the native handler without any name being resolved (it refuses the Guest itself).
Everything else runs unchanged.

The wrapper copies the native upload handler's whitelist settings (guest access and HTTP methods), so who may call the
route and by which verb is unchanged. The native handler is captured once at import and called directly, so the
wrapper never recurses through its own override.

Residual, narrowed and not closed here (Frappe upstream): a re-export alias of a guarded TARGET is refused by the
global exact-name check only when it is called by its exact name, and is refused by alias resolution only on the upload
routes; other whitelisted functions that take no required arguments and are not in :data:`UPLOAD_FILE_GUARDS` remain
reachable through the upload handler's ``method`` form value.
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
# The four keys of the override map: the short name (``cmd`` / ``/api/.../method/upload_file``), the dotted native
# name, the second dotted alias ``frappe.api.v2.upload_file`` (``frappe.api.v2`` imports the same function), and
# Helpdesk's ``helpdesk.extends.data_import.upload_file`` (a module-level re-export, ``from frappe.handler import
# upload_file``, that its ``bulk_insert`` calls in-process). Every module-level re-export is pinned by the static scan.
OVERRIDE_KEYS = (
	"upload_file",
	"frappe.handler.upload_file",
	"frappe.api.v2.upload_file",
	"helpdesk.extends.data_import.upload_file",
)
# The static v2 route that bypasses the override map (see refuse_guarded_method), without its trailing slash.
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
	"""Refuse the upload route for a form ``method`` the session user may not reach (the alias-resolving check, shared by
	the override wrapper :func:`upload_file` and the static v2 route in :func:`refuse_guarded_method`). ``None`` (no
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
	if fn is _NATIVE_UPLOAD_FILE or fn is upload_file:
		raise frappe.PermissionError(REFUSED)  # the upload route named as its own method would recurse
	module, qualname = getattr(fn, "__module__", None), getattr(fn, "__qualname__", None)
	kind = UPLOAD_FILE_GUARDS.get(f"{module}.{qualname}") if module and qualname else None
	if kind is not None and not _meets_guard(kind):
		raise frappe.PermissionError(REFUSED)


def refuse_guarded_method() -> None:
	"""``auth_hooks`` entry (hooks.py), run after Frappe has authenticated the request on every transport (``validate_auth``
	runs after the form is parsed, for cookie, token and bearer callers alike).

	1. Route-independent: a form ``method`` that is a string whose stripped value is exactly a name in
	   :data:`UPLOAD_FILE_GUARDS` is refused unless the caller meets that target's guard. Nothing is resolved here, and a
	   value that is not such a name (``restore_defaults`` for ``run_doc_method``, any other doc method) is untouched.
	2. Static route: ``POST /api/v2/method/upload_file`` (trailing slash optional) calls the native handler without the
	   override map, so :func:`refuse_guarded_upload` runs here for the same ``method`` the handler would resolve.

	It is an ``auth_hooks`` entry rather than a ``before_request`` one because Frappe runs ``before_request`` before it
	authenticates ``Authorization`` header callers (``validate_auth``), so the session user is not yet the caller's."""
	request = frappe.request
	if request is None:
		return
	method = frappe.form_dict.get("method")
	if isinstance(method, str):
		kind = UPLOAD_FILE_GUARDS.get(method.strip())
		if kind is not None and not _meets_guard(kind):
			raise frappe.PermissionError(REFUSED)
	if request.method == "POST" and request.path.rstrip("/") == V2_UPLOAD_ROUTE:
		refuse_guarded_upload(method)


# Whitelisted with the native handler's settings (who may call, by which verb), so Frappe's own checks are unchanged.
@frappe.whitelist(allow_guest=_ALLOW_GUEST, methods=_METHODS)
def upload_file() -> Any:
	"""The override for ``upload_file``: refuse a guarded ``method`` for the caller, else run the native handler."""
	refuse_guarded_upload(frappe.form_dict.get("method"))
	return _NATIVE_UPLOAD_FILE()
