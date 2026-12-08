"""Setup wizard guard (Frappe upstream gap; ACC guard, docs/12 §1.11).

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

Guarded setup wizard methods: the two writers (``setup_complete``, ``initialize_system_settings_and_user``),
``load_messages`` (writes the global default language and commits) and ``load_user_details`` (returns the cached
signup name and e-mail of a prospective user). ``load_languages`` is a pure read of enabled languages and is left
unchanged.

The upstream methods of other apps (Telephony's ``fetch_applications``, CRM's ``FCRM Settings`` controller methods)
are guarded in :mod:`ai_call_center.upstream_guard`, which imports this module, not the other way round, so the
setup wizard guards depend on nothing but Frappe's setup wizard module.

Upload route: ``frappe.handler.upload_file`` resolves a form ``method`` with ``get_attr`` without the override map, so
it is overridden on its dispatch names by :mod:`ai_call_center.upload_guard`, which refuses a guarded ``method``
(``upload_guard.UPLOAD_FILE_GUARDS``, these targets included) unless the caller meets that target's guard. The static
``/api/v2/method/upload_file`` route bypasses the override map and is checked by its auth hook. Other whitelisted
zero-argument functions that are not in that table remain reachable through the upload route (narrowed, not closed).

The original is looked up by name at call time, so a test can substitute a stub. In-process ``frappe.call`` of
the native dotted path bypasses the hook (as for every override); that is server code, not a request.
"""

from __future__ import annotations

from collections.abc import Callable
from types import ModuleType
from typing import Any

import frappe
from frappe.desk.page.setup_wizard import setup_wizard

ADMINISTRATOR = "Administrator"
SETUP_WIZARD = "frappe.desk.page.setup_wizard.setup_wizard"


def _refuse_non_administrator() -> None:
	if frappe.session.user != ADMINISTRATOR:
		raise frappe.PermissionError("The setup wizard is available only to Administrator.")


def guard_method(
	name: str,
	module: ModuleType = setup_wizard,
	refuse: Callable[[], None] = _refuse_non_administrator,
	owner_module: str = __name__,
) -> Callable[..., Any]:
	"""Whitelist a wrapper ``name`` of ``module.<name>`` (same HTTP verbs) that calls ``refuse`` first.

	Shared with :mod:`ai_call_center.upstream_guard`, which passes the upstream module, its own refusal and its own
	``__name__`` as ``owner_module``. The wrapper's ``__module__`` is set to ``owner_module`` before it is whitelisted,
	so Frappe registers it as ``<owner_module>.<name>``: the dotted name that ``hooks.py`` and ``upload_guard`` use."""
	original = getattr(module, name)

	def wrapper(**kwargs: Any) -> Any:
		refuse()
		# Resolved at call time: a test substitutes the target on its module, the wrapper forwards to it.
		return frappe.call(getattr(module, name), **kwargs)

	wrapper.__name__ = wrapper.__qualname__ = name
	wrapper.__module__ = owner_module
	wrapper.__doc__ = original.__doc__
	methods = frappe.allowed_http_methods_for_whitelisted_func.get(original)
	return frappe.whitelist(methods=list(methods) if methods else None)(wrapper)


setup_complete = guard_method("setup_complete")
initialize_system_settings_and_user = guard_method("initialize_system_settings_and_user")
load_messages = guard_method("load_messages")
load_user_details = guard_method("load_user_details")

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
