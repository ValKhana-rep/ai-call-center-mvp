"""Write-time guard: an AI principal is never given a desk role (security).

An AI principal is a user holding one of the boundary's AI service roles (``boundary.AI_ROLES``: ``AI Receptionist``,
``AI Automation``, ``AI Trusted Runtime``). Frappe offers no native deny for a desk role, so the guard refuses the save
instead: a User ``validate`` hook raises when a save would give an AI principal a staff or manager role, or would give a
staff or manager holder an AI role.

Rules:

* the guard refuses; it never edits ``roles`` or ``block_modules``, and a user already configured is left alone until a
  save adds the conflicting role;
* only a role the save newly adds can conflict, so an unrelated edit of an existing user is never refused;
* ``Administrator`` is skipped;
* the Nod roles ``AI Team Supervisor`` and ``AI Operations Manager`` are held by human supervisors and managers and are
  NOT AI principals.

Nothing here loosens the trusted boundary, protected DocTypes, approvals, audit rows, LEAK-01 masking or the Nod MCP
gate. It only tightens who may be given a desk role.

This module deliberately imports nothing from Frappe at module level, so the root test suite can load it without a bench.
The Frappe wrappers import ``frappe`` inside the function.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

STAFF_ROLE = "Agent"
MANAGER_ROLE = "Agent Manager"

# The boundary's AI service roles (``boundary.AI_ROLES``), spelled out so this module imports no Frappe. A Frappe test
# asserts it equals ``ai_principal_roles()``.
AI_PRINCIPAL_ROLES = frozenset({"AI Receptionist", "AI Automation", "AI Trusted Runtime"})
# The desk roles the guard refuses to give an AI principal. ``ACC Flow Pilot`` is deliberately not guarded.
DESK_ROLES = frozenset({STAFF_ROLE, MANAGER_ROLE})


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
	"""User ``validate`` hook: refuse a save that would give an AI principal a staff or manager role. Read-only on the
	document; it raises and never changes roles or ``block_modules``. ``Administrator`` is skipped."""
	import frappe

	if doc.name == "Administrator":
		return
	before = doc.get_doc_before_save()
	_refuse_conflict(
		staff_role_conflict(
			(row.role for row in doc.get("roles") or []),
			(row.role for row in (before.get("roles") if before else None) or []),
		)
	)


def refuse_staff_role_on_ai_principal_row(doc: Any, method: str | None = None) -> None:
	"""``Has Role`` ``before_insert`` / ``validate`` hook: the same rule for a role row written directly.

	Frappe's REST API saves a ``Has Role`` child row on its own (``POST /api/resource/Has Role``, ``POST
	/api/v2/document/Has Role``, and ``PUT`` on an existing row) without running ``User.validate``, and a ``PUT``
	writes the row before it re-saves the user, so the user's own guard would then see the new role as already stored.
	This hook computes the user's resulting role set from the stored rows plus this row and refuses the same
	conflicts. A save through the user (form, role profile, ``add_roles``, Helpdesk agent) does not run child hooks, so
	it is guarded once, by the user hook. Rows of other parents and ``Administrator`` are skipped; read-only on the row."""
	import frappe

	parent = doc.get("parent")
	if doc.get("parenttype") != "User" or not parent or parent == "Administrator":
		return
	rows = frappe.get_all("Has Role", filters={"parenttype": "User", "parent": parent}, fields=["name", "role"])
	stored = {row.role for row in rows}
	held = {row.role for row in rows if doc.is_new() or row.name != doc.name} | {doc.get("role")}
	_refuse_conflict(staff_role_conflict(held, stored))


def _refuse_conflict(conflict: frozenset[str]) -> None:
	import frappe

	if conflict:
		frappe.throw(
			"An AI principal cannot also hold a staff role ({}).".format(", ".join(sorted(conflict))),
			frappe.PermissionError,
		)
