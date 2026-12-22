"""Write-time guard: an AI principal is never given a desk role (security).

An AI principal is a user holding one of the boundary's AI service roles (``boundary.AI_ROLES``: ``AI Receptionist``,
``AI Automation``, ``AI Trusted Runtime``). Frappe offers no native deny for a desk role, so the guard refuses the save
instead: a User ``validate`` hook raises when a save would give an AI principal a staff, manager or test-inbox role, or
would give a holder of one of those an AI role.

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
# The simulated verification inbox (``boundary.AI_TEST_INBOX``): reads one-time codes, so no AI principal may hold it.
TEST_INBOX_ROLE = "AI Test Inbox"

# The boundary's AI service roles (``boundary.AI_ROLES``), spelled out so this module imports no Frappe. A Frappe test
# asserts it equals ``ai_principal_roles()``.
AI_PRINCIPAL_ROLES = frozenset({"AI Receptionist", "AI Automation", "AI Trusted Runtime"})
# The desk roles the guard refuses to give an AI principal.
DESK_ROLES = frozenset({STAFF_ROLE, MANAGER_ROLE, TEST_INBOX_ROLE})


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
	document; it raises and never changes roles or ``block_modules``. ``Administrator`` is skipped.

	The decision is serialised on the user: the ``User`` row is locked first and the stored roles are read after the
	lock (a current read), so a role row committed by another request while this save waited is seen."""
	if doc.name == "Administrator":
		return
	before = doc.get_doc_before_save()
	stored: Iterable[str] = [row.role for row in (before.get("roles") if before else None) or []]
	locked = _lock_user(doc.name)
	if locked:
		stored = [role for _name, role in _locked_role_rows(locked)]
	_refuse_conflict(staff_role_conflict((row.role for row in doc.get("roles") or []), stored))


def refuse_staff_role_on_ai_principal_row(doc: Any, method: str | None = None) -> None:
	"""``Has Role`` ``before_insert`` / ``validate`` hook: the same rule for a role row written directly.

	Frappe's REST API saves a ``Has Role`` child row on its own (``POST /api/resource/Has Role``, ``POST
	/api/v2/document/Has Role``, and ``PUT`` on an existing row) without running ``User.validate``, and a ``PUT``
	writes the row before it re-saves the user, so the user's own guard would then see the new role as already stored.
	This hook computes the user's resulting role set from the stored rows plus this row and refuses the same
	conflicts. A save through the user (form, role profile, ``add_roles``, Helpdesk agent) does not run child hooks, so
	it is guarded once, by the user hook. Rows of other parents and ``Administrator`` are skipped.

	Canonical metadata. Frappe resolves a user's effective roles with ``parenttype = 'User' AND parent = <user>`` under
	the table collation ``utf8mb4_unicode_ci``, which ignores case, accents, width and trailing spaces (a soft hyphen is a distinct character, not ignored).
	No Python comparison reproduces that, so the hook asks the database: ``parenttype`` is resolved through the
	``DocType`` table (``resolve_doctype``) and ``parentfield`` through the ``User`` doctype's ``DocField`` rows
	(``resolve_roles_field``), and a row whose ``parenttype`` resolves to ``User`` is rewritten to the exact ``User`` /
	``roles`` (and to the user's stored name) before it is written. A row that names a ``User`` parent in any other
	``parentfield`` (it would grant roles outside the ``roles`` table) or whose ``User`` parent does not exist (an
	orphan that a later user insert could adopt) is refused.

	Serialised decision: the ``User`` row is locked first and the stored rows are read after the lock (a current read),
	so two concurrent grants to one user decide one after the other. Writes to different users lock different rows."""
	if not is_user_role_row(doc):
		return
	field = doc.get("parentfield")
	if field and resolve_roles_field(field) != ROLES_FIELD:
		_refuse("A role row for a user must be in the roles table.")
	doc.parenttype, doc.parentfield = USER_DOCTYPE, ROLES_FIELD
	parent = doc.get("parent")
	if not parent:
		return
	name = _lock_user(parent)
	if not name:
		_refuse("A role row for a user must name an existing user.")
		return
	doc.parent = name
	if name == "Administrator":
		return
	rows = _locked_role_rows(name)
	stored = {role for _row, role in rows}
	held = {role for row, role in rows if doc.is_new() or row != doc.name} | {doc.get("role")}
	_refuse_conflict(staff_role_conflict(held, stored))


USER_DOCTYPE = "User"
ROLES_FIELD = "roles"


def resolve_doctype(value: Any) -> str | None:
	"""The stored DocType name a ``parenttype`` value denotes, resolved by the database so its collation decides (accents,
	fullwidth forms, case and trailing spaces all compare as the column does). The exact ``User`` is
	answered without a query."""
	import frappe

	if value == USER_DOCTYPE:
		return USER_DOCTYPE
	if not value or not isinstance(value, str):
		return None
	return frappe.db.get_value("DocType", value, "name")


def resolve_roles_field(value: Any) -> str | None:
	"""The stored fieldname a ``parentfield`` value denotes on the ``User`` doctype, resolved by the database (its
	``DocField`` rows). The exact ``roles`` is answered without a query; ``None`` when no such field exists."""
	import frappe

	if value == ROLES_FIELD:
		return ROLES_FIELD
	if not value or not isinstance(value, str):
		return None
	return frappe.db.get_value("DocField", {"parent": USER_DOCTYPE, "fieldname": value}, "fieldname")


def is_user_role_row(doc: Any) -> bool:
	"""True when a ``Has Role`` row's ``parenttype`` is ``User`` for the database (``resolve_doctype``). The one place the
	guard and the role-change side effects classify a row."""
	return resolve_doctype(doc.get("parenttype")) == USER_DOCTYPE


def _lock_user(user: str) -> str | None:
	"""Lock the ``User`` row for the rest of the transaction and return its stored name (``None`` when there is none).
	Every decision on a user's roles takes this lock first, so decisions on one user run one after the other and
	decisions on different users never wait on each other."""
	import frappe

	return frappe.db.get_value("User", user, "name", for_update=True)


def _locked_role_rows(user: str) -> list[tuple[str, str]]:
	"""The user's stored ``(row name, role)`` pairs as a current, locking read. Call it only after ``_lock_user``: a
	plain read can come from an older snapshot, a locking read sees what other transactions have committed."""
	import frappe

	rows = frappe.db.sql(
		"SELECT name, role FROM `tabHas Role` WHERE parenttype = 'User' AND parent = %s FOR UPDATE", (user,)
	)
	return [(row[0], row[1]) for row in rows]


def _refuse(message: str) -> None:
	import frappe

	frappe.throw(message, frappe.PermissionError)


def _refuse_conflict(conflict: frozenset[str]) -> None:
	"""Refuse when the conflict set holds a desk role (``DESK_ROLES``: staff, manager or the ``AI Test Inbox`` role)."""
	import frappe

	if conflict:
		frappe.throw(
			"An AI principal cannot also hold a staff role or the AI Test Inbox role ({}).".format(
				", ".join(sorted(conflict))
			),
			frappe.PermissionError,
		)
