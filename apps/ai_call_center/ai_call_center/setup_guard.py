"""Setup wizard guard and upstream method guards (Frappe / CRM / Telephony gaps; ACC guard, docs/12 §1.11).

Frappe v16.56.0's setup wizard (``frappe/desk/page/setup_wizard/setup_wizard.py``) whitelists methods that
write the site while setup is incomplete, with no role check. Any logged-in principal could call them and,
by code, create a new System Manager user with every role or replace another user's password (Administrator
included). ACC's nginx block cannot see ``cmd`` in a POST body nor calls from the internal Docker network,
so the refusal lives here, at app level.

Each guarded method is replaced through the native ``override_whitelisted_methods`` hook (hooks.py) by a thin
wrapper that refuses every session user except ``Administrator`` (HTTP 403, ``frappe.PermissionError``) and
otherwise delegates unchanged (same arguments, same HTTP verbs, same result). Frappe resolves the override
from the dotted ``cmd`` string before dispatch (``handler.execute_cmd``, and ``api.v2.handle_rpc_call``), so
``/api/method`` (and ``/api/v1/method``), ``/api/v2/method``, ``POST /`` with a body ``cmd`` and the MCP
``call_method`` tool on ``/api/v2/mcp`` are all covered. ``boundary.classify`` treats these overrides as native
(``NATIVE_WRAPPER_PREFIXES``), so the AI boundary does not answer them as AI endpoints.

Upstream methods (``GUARDED_UPSTREAM``): ``telephony.twilio.api.fetch_applications`` (Telephony's Twilio
application list, which writes ``TP Twilio Settings``) is guarded the same way, but refuses every session user
except System Manager and Administrator (by role, not Administrator only).

``crm.fcrm.doctype.fcrm_settings.fcrm_settings.FCRMSettings.restore_defaults`` and ``restore_demo_data`` are
controller methods, not module-level functions: Frappe dispatches them through ``run_doc_method`` on the
document, so ``override_whitelisted_methods`` (keyed by a dotted module function path) cannot reach them. They are
guarded instead by ``override_doctype_class`` (hooks.py): :class:`GuardedFCRMSettings` refuses non-System-Manager
callers and otherwise calls the CRM method. Without this, a Sales Manager (write permission on the Single) could
reset CRM settings with ``run_doc_method``.

Residual (Frappe upstream): ``frappe.handler.upload_file`` resolves its ``method`` with ``get_attr`` without the
override map and calls it with no arguments, so only the zero-argument ``load_user_details`` can run that way; its
exposure depends on whether the signup data is still cached (the function has no setup-completion check).

Guarded setup wizard methods: the two writers (``setup_complete``, ``initialize_system_settings_and_user``),
``load_messages`` (writes the global default language and commits) and ``load_user_details`` (returns the cached
signup name and e-mail of a prospective user). ``load_languages`` is a pure read of enabled languages and is left
unchanged.

The original is looked up by name at call time, so a test can substitute a stub. In-process ``frappe.call`` of
the native dotted path bypasses the hook (as for every override); that is server code, not a request.

Verified upstream paths (CRM pinned v16.0.3, ``deploy/pins.json``; Telephony pinned ``develop`` @ ``9447577``): the
two CRM methods are ``FCRMSettings`` methods in ``crm/fcrm/doctype/fcrm_settings/fcrm_settings.py``, and
``fetch_applications`` is a module function of ``telephony/twilio/api.py`` (read from the pinned commits, not from an
installed bench; the Frappe suite imports them in CI).
"""

from __future__ import annotations

from collections.abc import Callable
from types import ModuleType
from typing import Any

import frappe
from crm.fcrm.doctype.fcrm_settings import fcrm_settings as crm_fcrm_settings
from frappe.desk.page.setup_wizard import setup_wizard
from telephony.twilio import api as telephony_twilio_api

ADMINISTRATOR = "Administrator"
SYSTEM_MANAGER = "System Manager"
SETUP_WIZARD = "frappe.desk.page.setup_wizard.setup_wizard"
TELEPHONY_TWILIO_API = "telephony.twilio.api"


def _refuse_non_administrator() -> None:
	if frappe.session.user != ADMINISTRATOR:
		raise frappe.PermissionError("The setup wizard is available only to Administrator.")


def _refuse_unless_system_manager() -> None:
	# Administrator holds every role, so the role check admits it too; a Guest or AI service role does not.
	if frappe.session.user != ADMINISTRATOR and SYSTEM_MANAGER not in frappe.get_roles():
		raise frappe.PermissionError("This method is available only to System Manager.")


def _guard(
	name: str,
	module: ModuleType = setup_wizard,
	refuse: Callable[[], None] = _refuse_non_administrator,
) -> Callable[..., Any]:
	"""Whitelist a wrapper ``name`` of ``module.<name>`` (same HTTP verbs) that calls ``refuse`` first."""
	original = getattr(module, name)

	def wrapper(**kwargs: Any) -> Any:
		refuse()
		# Resolved at call time: a test substitutes the target on its module, the wrapper forwards to it.
		return frappe.call(getattr(module, name), **kwargs)

	wrapper.__name__ = wrapper.__qualname__ = name
	wrapper.__doc__ = original.__doc__
	methods = frappe.allowed_http_methods_for_whitelisted_func.get(original)
	return frappe.whitelist(methods=list(methods) if methods else None)(wrapper)


setup_complete = _guard("setup_complete")
initialize_system_settings_and_user = _guard("initialize_system_settings_and_user")
load_messages = _guard("load_messages")
load_user_details = _guard("load_user_details")
fetch_applications = _guard("fetch_applications", telephony_twilio_api, _refuse_unless_system_manager)


class GuardedFCRMSettings(crm_fcrm_settings.FCRMSettings):
	"""CRM's ``FCRM Settings`` controller (``override_doctype_class``): the two destructive methods are refused for
	every session user except System Manager and Administrator, and otherwise run the CRM method unchanged.

	``run_doc_method`` resolves these through ``getattr(doc, method)``, so the subclass methods are what Frappe calls.
	Both keep ``@frappe.whitelist()`` (Frappe refuses a method that is not whitelisted) and are therefore listed in
	:data:`DOCTYPE_METHOD_GUARDS`, which the boundary test accepts as guards.
	"""

	@frappe.whitelist()
	def restore_defaults(self, force: bool = False) -> None:
		_refuse_unless_system_manager()
		super().restore_defaults(force=force)

	@frappe.whitelist()
	def restore_demo_data(self) -> None:
		_refuse_unless_system_manager()
		super().restore_demo_data()


# Native dotted path -> guard (hooks.py `override_whitelisted_methods` lists exactly these).
GUARDED = {
	f"{SETUP_WIZARD}.{name}": f"ai_call_center.setup_guard.{name}"
	for name in (
		"setup_complete",
		"initialize_system_settings_and_user",
		"load_messages",
		"load_user_details",
	)
}

# Upstream module functions guarded by name (hooks.py `override_whitelisted_methods` lists exactly these too).
GUARDED_UPSTREAM = {f"{TELEPHONY_TWILIO_API}.fetch_applications": "ai_call_center.setup_guard.fetch_applications"}

# Upstream DocType -> controller class (hooks.py `override_doctype_class` lists exactly these).
DOCTYPE_CONTROLLERS = {"FCRM Settings": "ai_call_center.setup_guard.GuardedFCRMSettings"}

# Controller methods guarded by the subclass above, as `module.name` (boundary test: they are whitelisted here).
DOCTYPE_METHOD_GUARDS = frozenset(
	{
		"ai_call_center.setup_guard.restore_defaults",
		"ai_call_center.setup_guard.restore_demo_data",
	}
)
