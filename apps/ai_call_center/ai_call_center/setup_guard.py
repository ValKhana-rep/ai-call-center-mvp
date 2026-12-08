"""Setup wizard guard (Frappe upstream gap; ACC guard until setup completes, harmless after).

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

Residual (Frappe upstream): ``frappe.handler.upload_file`` resolves its ``method`` with ``get_attr`` without the
override map and calls it with no arguments, so only the zero-argument ``load_user_details`` can run that way; its
exposure depends on whether the signup data is still cached (the function has no setup-completion check).

Guarded: the two writers (``setup_complete``, ``initialize_system_settings_and_user``), ``load_messages`` (writes
the global default language and commits) and ``load_user_details`` (returns the cached signup name and e-mail of a
prospective user). ``load_languages`` is a pure read of enabled languages and is left unchanged.

The original is looked up by name at call time, so a test can substitute a stub. In-process ``frappe.call`` of
the native dotted path bypasses the hook (as for every override); that is server code, not a request.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import frappe
from frappe.desk.page.setup_wizard import setup_wizard

ADMINISTRATOR = "Administrator"
SETUP_WIZARD = "frappe.desk.page.setup_wizard.setup_wizard"


def _refuse_non_administrator() -> None:
	if frappe.session.user != ADMINISTRATOR:
		raise frappe.PermissionError("The setup wizard is available only to Administrator.")


def _guard(name: str) -> Callable[..., Any]:
	"""Whitelist a wrapper ``name`` of ``setup_wizard.<name>`` (same HTTP verbs) that refuses non-Administrator."""
	original = getattr(setup_wizard, name)

	def wrapper(**kwargs: Any) -> Any:
		_refuse_non_administrator()
		return frappe.call(getattr(setup_wizard, name), **kwargs)

	wrapper.__name__ = wrapper.__qualname__ = name
	wrapper.__doc__ = original.__doc__
	methods = frappe.allowed_http_methods_for_whitelisted_func.get(original)
	return frappe.whitelist(methods=list(methods) if methods else None)(wrapper)


setup_complete = _guard("setup_complete")
initialize_system_settings_and_user = _guard("initialize_system_settings_and_user")
load_messages = _guard("load_messages")
load_user_details = _guard("load_user_details")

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
