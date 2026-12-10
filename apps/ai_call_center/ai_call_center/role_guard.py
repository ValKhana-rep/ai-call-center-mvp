"""Role rename/merge guard (security): protected ACC roles are never renamed or merged.

``frappe.client.rename_doc("Role", old, new, merge=True)`` (or a plain rename) rewrites every ``Has Role.role`` row
with a raw ``db.set_value``, so it bypasses the User / Has Role ``validate`` guards (``ai_principal_guard``). A System
Manager could merge an AI principal role into ``Agent`` and give every AI principal a desk role. A ``Role``
``before_rename`` hook refuses any rename or merge where the old name or the new name is a protected ACC role. An
unrelated role can still be renamed or merged.

The protected set is spelled out, so this module imports no Frappe at module level and a root test can load it without
a bench. ``test_role_guard.py`` asserts it covers the AI service roles, the Nod roles and the desk roles. ``Agent`` and
``Agent Manager`` are included because they are the desk roles an AI principal must never hold (merging INTO one is the
bypass). ``ACC Flow Pilot`` is deliberately not guarded, as in the AI principal guard.
"""

from __future__ import annotations

from typing import Any

# The boundary's AI service roles (``boundary.AI_ROLES``).
AI_SERVICE_ROLES = frozenset({"AI Receptionist", "AI Automation", "AI Trusted Runtime"})
# The Nod roles (``nod_access.SUPERVISOR_ROLE``, ``nod_access.MANAGER_ROLE``).
NOD_ROLES = frozenset({"AI Team Supervisor", "AI Operations Manager"})
# The desk roles an AI principal must never hold.
DESK_ROLES = frozenset({"Agent", "Agent Manager"})
PROTECTED_ROLES = AI_SERVICE_ROLES | NOD_ROLES | DESK_ROLES


def protected_names(old: Any, new: Any) -> frozenset[str]:
	"""The protected role names a rename ``old`` -> ``new`` touches (empty when it is allowed). Pure."""
	return frozenset(name for name in (old, new) if isinstance(name, str) and name in PROTECTED_ROLES)


def before_role_rename(doc: Any, method: str | None = None, *args: Any, **kwargs: Any) -> None:
	"""``Role`` ``before_rename`` (Frappe passes ``old, new, merge``): refuse a rename or merge from or into a
	protected role. Read-only; it raises or returns None (a return value would replace the new name)."""
	old = args[0] if len(args) > 0 else kwargs.get("old")
	new = args[1] if len(args) > 1 else kwargs.get("new")
	touched = protected_names(old if old is not None else getattr(doc, "name", None), new)
	if not touched:
		return
	import frappe

	frappe.throw(
		"A protected role cannot be renamed or merged ({}).".format(", ".join(sorted(touched))),
		frappe.PermissionError,
	)
