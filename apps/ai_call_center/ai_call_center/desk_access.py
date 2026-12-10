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
* AI principals see nothing. An AI principal is a holder of one of the boundary's AI service roles
  (``boundary.AI_ROLES``: ``AI Receptionist``, ``AI Automation``, ``AI Trusted Runtime``). The Nod roles
  ``AI Team Supervisor`` and ``AI Operations Manager`` are held by human supervisors and managers and are NOT AI
  principals here, so they see the workspaces their other roles grant.

How the deny is enforced (Frappe has no native deny for a Workspace: its ``roles`` table is allow-any-of, and
``get_workspaces`` offers no per-request hook, so nothing here rewrites a user's configuration):

* read time: ``boundary.decline_non_app_request`` answers 403 to every non-app HTTP request of an AI role holder, which
  includes the desk boot, the workspace, sidebar and Dock reads, and the apps-screen call; the tile is also hidden by
  ``has_call_center_access``, which checks the AI roles first;
* write time: ``refuse_staff_role_on_ai_principal`` (a User ``validate`` hook) refuses a save that gives an AI principal
  a staff, manager or pilot role, or gives a staff holder an AI role. It refuses; it never edits ``block_modules`` or
  roles, and a user already configured is left alone until someone tries to add the conflicting role.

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

# The boundary's AI service roles (``boundary.AI_ROLES``), spelled out so this module imports no Frappe. A Frappe test
# asserts it equals ``ai_principal_roles()``. Checked before any staff role: AI principals see nothing.
AI_PRINCIPAL_ROLES = frozenset({"AI Receptionist", "AI Automation", "AI Trusted Runtime"})
DESK_ROLES = frozenset({STAFF_ROLE, MANAGER_ROLE, FLOW_PILOT_ROLE})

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
	"""The roles that make a user an AI principal: exactly the boundary's own ``AI_ROLES``."""
	from ai_call_center.boundary import AI_ROLES

	return frozenset(AI_ROLES)


def staff_role_conflict(roles: Iterable[str], before: Iterable[str] = ()) -> frozenset[str]:
	"""Return the desk roles a save would newly combine with an AI principal role (empty when it is fine). Pure.

	``before`` is the user's roles as stored; only a role this save adds can conflict, so a user that is already
	configured is never refused for an unrelated edit."""
	held, stored = frozenset(roles), frozenset(before)
	added = held - stored
	if held & AI_PRINCIPAL_ROLES and added & DESK_ROLES:
		return frozenset(added & DESK_ROLES)
	if added & AI_PRINCIPAL_ROLES and held & DESK_ROLES:
		return frozenset(held & DESK_ROLES)
	return frozenset()


def refuse_staff_role_on_ai_principal(doc: Any, method: str | None = None) -> None:
	"""User ``validate`` hook: refuse a save that would give an AI principal a staff, manager or pilot role. Read-only
	on the document; it raises and never changes roles or ``block_modules``. ``Administrator`` is skipped."""
	import frappe

	if doc.name == "Administrator":
		return
	before = doc.get_doc_before_save()
	conflict = staff_role_conflict(
		(row.role for row in doc.get("roles") or []),
		(row.role for row in (before.get("roles") if before else None) or []),
	)
	if conflict:
		frappe.throw(
			"An AI principal cannot also hold a staff role ({}).".format(", ".join(sorted(conflict))),
			frappe.PermissionError,
		)
