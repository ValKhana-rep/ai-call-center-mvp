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
* AI principals see nothing. The AI roles are checked first, so a staff role that is added to an AI principal by
  mistake does not show the apps-screen tile. Frappe's Workspace ``roles`` table is allow-any-of and cannot deny, so
  the workspaces themselves rely on the seed keeping AI principals off staff roles (root-tested).

Nothing here loosens the trusted boundary, protected DocTypes, approvals, audit rows, LEAK-01 masking or the Nod
MCP gate. It only decides which existing pages a person's desktop offers.
"""

from __future__ import annotations

from collections.abc import Iterable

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
