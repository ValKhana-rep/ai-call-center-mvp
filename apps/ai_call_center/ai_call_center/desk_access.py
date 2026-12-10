"""Desk access for the unified Frappe desktop (Phase 7, deliverable D13).

The Call Center is reached only through native Frappe mechanisms:

* an ``add_to_apps_screen`` tile (``hooks.py``), gated by ``has_call_center_access``;
* a shipped ``Dock`` record (``dock/ai_call_center/ai_call_center.json``) whose three rows point at Workspaces;
* the ``roles`` table on each shipped Workspace, which Frappe checks when it builds the desktop.

This module holds the single role table those checks must agree with. It deliberately imports nothing from
Frappe at module level, so the root test suite can load it and assert the shipped JSON against it. The Frappe
wrappers import ``frappe`` inside the function.

Rules:

* staff (``Agent``) and managers (``Agent Manager``) see ``ACC Call Center``;
* managers see ``ACC Management`` (Insights);
* ``ACC Flow Pilot`` is the pilot gate for ``ACC Flow``;
* AI principals see nothing, with a real deny at two levels. The pure table checks the AI roles first, and the
  apps-screen tile (``has_call_center_access``) follows it. Frappe's Workspace ``roles`` table is allow-any-of and
  cannot deny, so the workspaces and the Dock rows are denied through the one native lever that can: Frappe's
  ``Workspace.is_permitted`` returns False when the Workspace's module is in the user's ``block_modules``. A User
  ``validate`` hook (``block_acc_module_for_ai_principals``) adds the ``AI Call Center`` module to every user that
  holds an AI principal role, whatever staff role is added later, and a patch does the same for existing users.
  The AI roles are the boundary's own (``boundary.AI_ROLES``) plus the two Nod principal roles; the root test and
  the Frappe test assert the pure table matches.

Nothing here loosens the trusted boundary, protected DocTypes, approvals, audit rows, LEAK-01 masking or the Nod
MCP gate. It only decides which existing pages a person's desktop offers.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

APP_NAME = "ai_call_center"

STAFF_ROLE = "Agent"
MANAGER_ROLE = "Agent Manager"
FLOW_PILOT_ROLE = "ACC Flow Pilot"

# Every AI principal role the ACC defines. Checked before any staff role: AI principals see nothing.
AI_PRINCIPAL_ROLES = frozenset(
	{
		"AI Automation",
		"AI Receptionist",
		"AI Trusted Runtime",
		"AI Team Supervisor",
		"AI Operations Manager",
	}
)

ACC_MODULE = "AI Call Center"
NOD_PRINCIPAL_ROLES = frozenset({"AI Team Supervisor", "AI Operations Manager"})

CALL_CENTER_WORKSPACE = "ACC Call Center"
MANAGEMENT_WORKSPACE = "ACC Management"
FLOW_WORKSPACE = "ACC Flow"

# The roles each shipped Workspace lists. The shipped JSON must match this table exactly (root test).
WORKSPACE_ROLES: dict[str, frozenset[str]] = {
	CALL_CENTER_WORKSPACE: frozenset({STAFF_ROLE, MANAGER_ROLE}),
	MANAGEMENT_WORKSPACE: frozenset({MANAGER_ROLE}),
	FLOW_WORKSPACE: frozenset({FLOW_PILOT_ROLE}),
}

# The apps-screen tile's route: the slug Frappe derives from the Call Center workspace name.
APPS_SCREEN_ROUTE = "/app/acc-call-center"


def visible_workspaces(roles: Iterable[str]) -> frozenset[str]:
	"""Return the ACC workspaces a person holding ``roles`` may open. Pure; no Frappe calls."""
	held = frozenset(roles)
	if held & AI_PRINCIPAL_ROLES:
		return frozenset()
	return frozenset(name for name, allowed in WORKSPACE_ROLES.items() if held & allowed)


def apps_screen_visible(roles: Iterable[str]) -> bool:
	"""Return whether the ACC tile belongs on the apps screen for ``roles``."""
	return bool(visible_workspaces(roles))


def has_call_center_access(user: str | None = None) -> bool:
	"""``add_to_apps_screen.has_permission``: the ACC tile and rail are shown to ``user`` (default: session user)."""
	import frappe

	return apps_screen_visible(frappe.get_roles(user))


def ai_principal_roles() -> frozenset[str]:
	"""The roles that make a user an AI principal: the boundary's AI roles plus the Nod principal roles."""
	from ai_call_center.boundary import AI_ROLES

	return frozenset(AI_ROLES) | NOD_PRINCIPAL_ROLES


def block_acc_module_for_ai_principals(doc: Any, method: str | None = None) -> None:
	"""User ``validate`` hook: an AI principal gets the ACC module in ``block_modules``, so Frappe hides the ACC
	Workspaces and Dock rows from it even when a staff role is also held. Adds only; ``Administrator`` is skipped."""
	if doc.name == "Administrator":
		return
	if not {row.role for row in doc.get("roles") or []} & ai_principal_roles():
		return
	if ACC_MODULE not in {row.module for row in doc.get("block_modules") or []}:
		doc.append("block_modules", {"module": ACC_MODULE})
