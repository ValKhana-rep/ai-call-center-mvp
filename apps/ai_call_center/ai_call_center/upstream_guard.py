"""Upstream method guards (X-11; ACC guard, docs/12 §1.11): CRM and Telephony methods that Frappe apps whitelist
without a role check, refused for every session user except System Manager and Administrator.

* ``telephony.twilio.api.fetch_applications`` (Telephony's Twilio application list, which writes
  ``TP Twilio Settings``) is replaced through ``override_whitelisted_methods`` (hooks.py) by a wrapper that
  calls :func:`refuse_unless_system_manager` first and otherwise delegates unchanged (same verbs, no arguments).
* ``crm.fcrm.doctype.fcrm_settings.fcrm_settings.FCRMSettings.restore_defaults`` and ``restore_demo_data`` are
  controller methods, not module-level functions: Frappe dispatches them through ``run_doc_method`` on the
  document, so ``override_whitelisted_methods`` (keyed by a dotted module function path) cannot reach them. They are
  guarded instead by ``override_doctype_class`` (hooks.py): :class:`GuardedFCRMSettings` refuses non-System-Manager
  callers and otherwise calls the CRM method. Without this, a Sales Manager (write permission on the Single) could
  reset CRM settings with ``run_doc_method``.

The setup wizard guards (:mod:`ai_call_center.setup_guard`) do not import this module, and this module imports only
the guard factory from there, so the wizard guards never depend on the CRM or Telephony packages.

Verified upstream paths (CRM pinned v16.0.3, ``deploy/pins.json``; Telephony pinned ``develop`` @ ``9447577``): the
two CRM methods are ``FCRMSettings`` methods in ``crm/fcrm/doctype/fcrm_settings/fcrm_settings.py``, and
``fetch_applications`` is a module function of ``telephony/twilio/api.py`` (read from the pinned commits, not from an
installed bench; the Frappe suite imports them in CI).
"""

from __future__ import annotations

import frappe
from crm.fcrm.doctype.fcrm_settings import fcrm_settings as crm_fcrm_settings
from telephony.twilio import api as telephony_twilio_api

from ai_call_center.setup_guard import ADMINISTRATOR, guard_method

SYSTEM_MANAGER = "System Manager"
TELEPHONY_TWILIO_API = "telephony.twilio.api"


def refuse_unless_system_manager() -> None:
	# Administrator holds every role, so the role check admits it too; a Guest or AI service role does not.
	if frappe.session.user != ADMINISTRATOR and SYSTEM_MANAGER not in frappe.get_roles():
		raise frappe.PermissionError("This method is available only to System Manager.")


fetch_applications = guard_method(
	"fetch_applications", telephony_twilio_api, refuse_unless_system_manager, owner_module=__name__
)


class GuardedFCRMSettings(crm_fcrm_settings.FCRMSettings):
	"""CRM's ``FCRM Settings`` controller (``override_doctype_class``): the two destructive methods are refused for
	every session user except System Manager and Administrator, and otherwise run the CRM method unchanged.

	``run_doc_method`` resolves these through ``getattr(doc, method)``, so the subclass methods are what Frappe calls.
	Both keep ``@frappe.whitelist()`` (Frappe refuses a method that is not whitelisted) and are therefore listed in
	:data:`DOCTYPE_METHOD_GUARDS`, which the boundary test accepts as guards.
	"""

	@frappe.whitelist()
	def restore_defaults(self, force: bool = False) -> None:
		refuse_unless_system_manager()
		super().restore_defaults(force=force)

	@frappe.whitelist()
	def restore_demo_data(self) -> None:
		refuse_unless_system_manager()
		super().restore_demo_data()


# Upstream module functions guarded by name (hooks.py `override_whitelisted_methods` lists exactly these).
GUARDED_UPSTREAM = {
	f"{TELEPHONY_TWILIO_API}.fetch_applications": "ai_call_center.upstream_guard.fetch_applications",
}

# Upstream DocType -> controller class (hooks.py `override_doctype_class` lists exactly these).
DOCTYPE_CONTROLLERS = {"FCRM Settings": "ai_call_center.upstream_guard.GuardedFCRMSettings"}

# Controller methods guarded by the subclass above, as `module.name` (boundary test: they are whitelisted here).
DOCTYPE_METHOD_GUARDS = frozenset(
	{
		"ai_call_center.upstream_guard.restore_defaults",
		"ai_call_center.upstream_guard.restore_demo_data",
	}
)
