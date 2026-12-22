"""Role rename/merge guard (security): protected ACC roles are never renamed or merged.

``frappe.client.rename_doc("Role", old, new, merge=True)`` (or a plain rename) rewrites every ``Has Role.role`` row
with a raw ``db.set_value``, so it bypasses the User / Has Role ``validate`` guards. A System
Manager could merge an AI principal role into ``Agent`` and give every AI principal a desk role. A ``Role``
``before_rename`` hook refuses any rename or merge where the old name or the new name is a protected ACC role. An
unrelated role can still be renamed or merged.

Names are compared by canonical identity, not request spelling: the stored source name (``doc.name`` as Frappe loaded
it) and the stored name of an existing destination, both case-insensitive and whitespace-normalised like the MariaDB
collation. The hook runs only for validated renames (``validate=True``, the default of every whitelisted entry point);
``rename_doc(validate=False)`` (Server Scripts, which must stay disabled, patches, the console) and raw SQL skip it.

The protected set is spelled out, so this module imports no Frappe at module level and a root test can load it without
a bench. ``test_role_guard.py`` asserts it covers the AI service roles, the Nod roles and the desk roles. ``Agent`` and
``Agent Manager`` are included because they are the desk roles an AI principal must never hold (merging INTO one is the
bypass). ``AI Test Inbox`` is included for the same reason (it reads verification codes).
"""

from __future__ import annotations

import unicodedata
from typing import Any

# The boundary's AI service roles (``boundary.AI_ROLES``).
AI_SERVICE_ROLES = frozenset({"AI Receptionist", "AI Automation", "AI Trusted Runtime"})
# The Nod roles (``nod_access.SUPERVISOR_ROLE``, ``nod_access.MANAGER_ROLE``).
NOD_ROLES = frozenset({"AI Team Supervisor", "AI Operations Manager"})
# The desk roles an AI principal must never hold.
DESK_ROLES = frozenset({"Agent", "Agent Manager", "AI Test Inbox"})
PROTECTED_ROLES = AI_SERVICE_ROLES | NOD_ROLES | DESK_ROLES


def normalize(name: str) -> str:
	"""Case-, accent- and whitespace-insensitive identity, matching the case/accent-insensitive MariaDB name match."""
	decomposed = unicodedata.normalize("NFKD", " ".join(name.split()))
	return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


_PROTECTED_BY_IDENTITY = {normalize(name): name for name in PROTECTED_ROLES}


def protected_names(*names: Any) -> frozenset[str]:
	"""The protected role names any of ``names`` resolves to (empty when none). Pure."""
	return frozenset(
		_PROTECTED_BY_IDENTITY[key]
		for key in (normalize(name) for name in names if isinstance(name, str))
		if key in _PROTECTED_BY_IDENTITY
	)


def _stored_destination(new: Any) -> str | None:
	"""The stored name of an existing Role matching ``new`` by the database's own comparison, else None."""
	if not isinstance(new, str) or not new.strip():
		return None
	import frappe

	stored = frappe.db.exists("Role", new.strip())
	return stored if isinstance(stored, str) else None


def before_role_rename(doc: Any, method: str | None = None, *args: Any, **kwargs: Any) -> None:
	"""``Role`` ``before_rename`` (Frappe passes ``old, new, merge``): refuse a rename or merge from or into a
	protected role. The source is the loaded document's stored name; the destination is its validated spelling and, when
	a Role with that name exists, that Role's stored name. Read-only; it raises or returns None (a return value would
	replace the new name)."""
	old = args[0] if len(args) > 0 else kwargs.get("old")
	new = args[1] if len(args) > 1 else kwargs.get("new")
	touched = protected_names(getattr(doc, "name", None), old, new)
	if not touched:
		touched = protected_names(_stored_destination(new))
	if not touched:
		return
	import frappe

	frappe.throw(
		"A protected role cannot be renamed or merged ({}).".format(", ".join(sorted(touched))),
		frappe.PermissionError,
	)
