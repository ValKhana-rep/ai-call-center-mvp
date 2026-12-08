"""NOD-02b: HD Ticket access for the Nod read tools (document 12 §2.2 "NOD-02b").

Nod calls the site over plain HTTP with each person's own API key, so a manager's key can also call
every native endpoint (``/api/resource``, ``/api/v2/document``, ``frappe.client.*``, report views and
Helpdesk's own whitelisted methods). Nod's tool allowlist is therefore not a security boundary; this
module is, together with Frappe roles and field permission levels:

1. **Protected fields (permission level 9).** ``HD Ticket.raised_by``, ``contact`` and ``customer``
   (customer identity, Helpdesk level 7) are moved to permission level 9 by Property Setters, and
   every role that reads level 7 gets the identical right (read, and write where it writes level 7)
   at level 9 (Custom DocPerm), so native Helpdesk staff, customers and portal users keep exactly the
   access they had. The Nod roles never get level 9, so Frappe strips these fields on every
   Document-API path for them.
2. **Supervisor role grant.** ``AI Team Supervisor`` gets HD Ticket level 0 read + report and level 7
   read (team, priority, status category, SLA times) - never write/create/delete/export/print/email/
   share and never level 8 or 9.
3. **Native-path lock for Nod-only supervisors** (:func:`ticket_query_conditions`,
   :func:`ticket_has_permission`, wired through ``hooks.py``). A *restricted Nod principal* (holds
   ``AI Team Supervisor`` and no role that reads level 9) can read HD Tickets only inside
   :func:`sanctioned_read` - the ``ticket_detail`` method and the ``AI Team Queue`` report - and there
   only tickets whose ``agent_group`` is one of the principal's own enabled teams. Every other path
   (REST, ``frappe.client``, report views, Helpdesk methods such as ``get_ticket_contact``,
   ``Communication`` reads through the ticket) sees no ticket at all. Helpdesk's own team restriction
   is not relied on: it is off unless ``HD Settings.restrict_tickets_by_agent_group`` is set and is
   bypassed by any team with ``ignore_restrictions`` (helpdesk ``hd_ticket.py`` ``_agent_has_permission``
   / ``_agent_query``). Explicit document shares are Frappe's own grant and bypass controller
   hooks (``frappe/permissions.py`` ``has_permission``); the level-9 fields stay stripped there.
4. **No automatic assignment or sharing** (owner decision 2026-12-01, :class:`TicketAssignmentRule`,
   :func:`refuse_assignment_share`): Helpdesk's team assignment rule never picks a Nod-only principal (supervisor or AI Operations Manager),
   and the share Frappe's ``assign_to`` creates for an assignee without read is refused for them.
   Shares an earlier version created that way are removed on every migrate
   (:func:`remove_assignment_derived_shares`): Frappe honours a share *after* the hooks above, so no
   hook can veto one at read time (``frappe/permissions.py`` ``has_permission``).

Setup (:func:`apply`) runs after the seed on install and on every migrate and is idempotent: Property
Setters are only written when the value differs, Custom DocPerm rows only inserted when missing.
Creating the first Custom DocPerm for HD Ticket makes Frappe ignore the standard DocPerms
(``frappe/permissions.py`` ``get_valid_perms``), so they are first copied faithfully with Frappe's own
``frappe.permissions.setup_custom_perms`` (a no-op when the site already customised HD Ticket).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import frappe
import frappe.permissions
from frappe.utils import cint, time_diff_in_seconds

TICKET = "HD Ticket"
SUPERVISOR_ROLE = "AI Team Supervisor"
MANAGER_ROLE = "AI Operations Manager"  # MIS-02 role (seed 01_role.json)
NOD_RECORD_ROLES = (SUPERVISOR_ROLE, MANAGER_ROLE)

PROTECTED_LEVEL = 9
SOURCE_LEVEL = 7  # Helpdesk's customer-visible level that held these fields
PROTECTED_FIELDS = ("raised_by", "contact", "customer")
# Rights of AI Team Supervisor on HD Ticket per permission level (everything else stays 0).
SUPERVISOR_GRANTS: dict[int, dict[str, int]] = {0: {"read": 1, "report": 1}, 7: {"read": 1}}


# --- setup (after_install / after_migrate) ------------------------------------------------------


def apply() -> None:
	"""Idempotent: role, Property Setters and Custom DocPerm rows (see module docstring)."""
	if not frappe.db.exists("DocType", TICKET):
		return
	ensure_role()
	ensure_property_setters()
	ensure_custom_docperms()
	remove_assignment_derived_shares()  # after the Custom DocPerms: it needs the restricted definition
	frappe.clear_cache(doctype=TICKET)
	frappe.db.commit()


def ensure_role() -> None:
	if frappe.db.exists("Role", SUPERVISOR_ROLE):
		return
	frappe.get_doc(
		{"doctype": "Role", "role_name": SUPERVISOR_ROLE, "desk_access": 1, "is_custom": 1}
	).insert(ignore_permissions=True)


def ensure_property_setters() -> None:
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	for fieldname in PROTECTED_FIELDS:
		current = frappe.db.get_value(
			"Property Setter",
			{"doc_type": TICKET, "field_name": fieldname, "property": "permlevel"},
			"value",
		)
		if current is not None and cint(current) == PROTECTED_LEVEL:
			continue
		make_property_setter(
			TICKET, fieldname, "permlevel", PROTECTED_LEVEL, "Int", validate_fields_for_doctype=False
		)


def _custom_perm_rows() -> list[Any]:
	return frappe.get_all(
		"Custom DocPerm",
		filters={"parent": TICKET},
		fields=["name", "role", "permlevel", "if_owner", "read", "write"],
	)


# Every right checkbox on Custom DocPerm at Frappe v16.56.0. ``read`` and ``export`` default to 1 in
# the DocType, so each is written explicitly: a row grants exactly the rights passed in, nothing more.
PERM_RIGHTS: tuple[str, ...] = (
	"read",
	"write",
	"create",
	"delete",
	"submit",
	"cancel",
	"amend",
	"mask",
	"report",
	"export",
	"import",
	"share",
	"print",
	"email",
	"select",
)


def _exact_rights(rights: dict[str, int]) -> dict[str, int]:
	return {right: cint(rights.get(right, 0)) for right in PERM_RIGHTS}


def _insert_perm(role: str, permlevel: int, if_owner: int, rights: dict[str, int]) -> None:
	frappe.get_doc(
		{
			"doctype": "Custom DocPerm",
			"parent": TICKET,
			"parenttype": "DocType",
			"parentfield": "permissions",
			"role": role,
			"permlevel": permlevel,
			"if_owner": if_owner,
			**_exact_rights(rights),
		}
	).insert(ignore_permissions=True)


def ensure_custom_docperms() -> None:
	# Copies the standard HD Ticket DocPerms into Custom DocPerm unless the site already has some.
	frappe.permissions.setup_custom_perms(TICKET)
	rows = _custom_perm_rows()
	held = {(r.role, cint(r.permlevel), cint(r.if_owner)) for r in rows}
	for row in rows:
		if cint(row.permlevel) != SOURCE_LEVEL or row.role in NOD_RECORD_ROLES or not cint(row.read):
			continue
		key = (row.role, PROTECTED_LEVEL, cint(row.if_owner))
		if key not in held:
			_insert_perm(row.role, PROTECTED_LEVEL, cint(row.if_owner), {"read": 1, "write": cint(row.write)})
			held.add(key)
	existing = {(r.role, cint(r.permlevel), cint(r.if_owner)): r.name for r in rows}
	for level, rights in SUPERVISOR_GRANTS.items():
		name = existing.get((SUPERVISOR_ROLE, level, 0))
		if name:
			# Rows from earlier installs may carry DocType defaults (export=1); reset them to exact grants.
			frappe.db.set_value("Custom DocPerm", name, _exact_rights(rights), update_modified=False)
		elif (SUPERVISOR_ROLE, level, 0) not in held:
			_insert_perm(SUPERVISOR_ROLE, level, 0, rights)


# --- who is a restricted Nod principal ----------------------------------------------------------


def protected_level_roles() -> set[str]:
	"""Roles that read the protected level on HD Ticket (System Manager, Agent, customers, ...)."""
	return {r.role for r in _custom_perm_rows() if cint(r.permlevel) == PROTECTED_LEVEL and cint(r.read)}


def reads_protected_fields(user: str) -> bool:
	if user == "Administrator":
		return True
	return bool(set(frappe.get_roles(user)) & protected_level_roles())


def is_restricted_nod_principal(user: str | None = None) -> bool:
	"""The one definition of a *Nod-only supervisor* (document 12 §2.2 "Principals"): holds
	``AI Team Supervisor`` and no role that reads the protected level - the roles that natively read
	HD Ticket customer data (``Agent``, ``Agent Manager``, ``System Manager``, customer roles)."""
	user = user or frappe.session.user
	if user in ("Administrator", "Guest"):
		return False
	if SUPERVISOR_ROLE not in frappe.get_roles(user):
		return False
	return not reads_protected_fields(user)


def is_nod_only_principal(user: str | None = None) -> bool:
	"""A holder of a Nod record role (``AI Team Supervisor`` or ``AI Operations Manager``) with no role
	that reads the protected level. Wider than :func:`is_restricted_nod_principal`, which also drives
	the HD Ticket read lock and only knows the supervisor; used where either Nod role must not count as
	Helpdesk staff (``ticket_guard.is_ticket_staff``)."""
	user = user or frappe.session.user
	if user in ("Administrator", "Guest"):
		return False
	if not set(NOD_RECORD_ROLES) & set(frappe.get_roles(user)):
		return False
	return not reads_protected_fields(user)


def own_teams(user: str) -> list[str]:
	"""Enabled HD Teams the user is a member of (``HD Team Member``), whatever the team's flags."""
	team = frappe.qb.DocType("HD Team")
	member = frappe.qb.DocType("HD Team Member")
	rows = (
		frappe.qb.from_(member)
		.join(team)
		.on(team.name == member.parent)
		.select(team.name)
		.where(member.parenttype == "HD Team")
		.where(member.user == user)
		.where(team.disabled == 0)
		.distinct()
	).run()
	return sorted(r[0] for r in rows)


def ticket_in_nod_scope(user: str, ticket_id: str) -> bool:
	"""The Nod record scope of ``ticket_detail``, independent of Frappe's permission system (an explicit
	DocShare satisfies ``frappe.has_permission`` and bypasses the controller hooks): a supervisor reads a
	ticket whose ``agent_group`` is one of their own enabled teams (the queue's scope); an
	``AI Operations Manager`` reads no individual ticket."""
	if SUPERVISOR_ROLE not in frappe.get_roles(user):
		return False
	team = frappe.db.get_value(TICKET, ticket_id, "agent_group")
	return bool(team) and team in own_teams(user)


def has_any_user_permission(user: str) -> bool:
	"""Whether ``user`` has ANY ``User Permission`` row (X-07, fail closed).

	The Nod read paths (``ticket_detail``, the AI Team Queue) read with ``frappe.get_all`` or a doctype-level
	permission check, and neither applies User Permissions. Pinned Frappe applies them not only to HD Ticket and
	HD Team but also to the doctypes HD Ticket links to (HD Ticket Priority, HD Customer, Contact, HD Ticket
	Type, ...), so a restriction on any of them would be silently ignored. Restricting only the doctypes this
	check names is therefore not enough: the check is strict. A Nod-only principal with any User Permission is
	refused: ``ticket_detail`` answers the same not_found as a missing ticket and the AI Team Queue a refused
	report (403)."""
	return bool(frappe.get_all("User Permission", filters={"user": user}, pluck="name", limit=1))


def has_unrestricted_ticket_read(user: str) -> bool:
	"""Whether ``user`` has an UNRESTRICTED doctype-level read on HD Ticket (X-07 review round 2, Sol Medium).

	``frappe.has_permission(TICKET, "read")`` without a document is also true when the only read grant is
	``If Owner``: ``frappe/permissions.py`` ``get_role_permissions`` then sets ``perms["read"] = 1`` and moves the
	owner-only right under ``perms["if_owner"]``. A right that some row grants without the ``If Owner`` flag is
	never recorded under ``perms["if_owner"]``, so an unrestricted read is ``read`` set with no ``"read"`` key
	there. Shares are not consulted (``ignore_share_permissions`` semantics: a share never satisfies this)."""
	perms = frappe.permissions.get_role_permissions(frappe.get_meta(TICKET), user=user, is_owner=False)
	return bool(perms.get("read")) and "read" not in (perms.get("if_owner") or {})


# --- sanctioned reads ---------------------------------------------------------------------------


@contextmanager
def sanctioned_read() -> Iterator[None]:
	"""Marks the Nod read tools' own reads. ``frappe.flags`` is per request and never request input."""
	depth = cint(frappe.flags.get("ai_nod_sanctioned_read"))
	frappe.flags.ai_nod_sanctioned_read = depth + 1
	try:
		yield
	finally:
		frappe.flags.ai_nod_sanctioned_read = depth


def in_sanctioned_read() -> bool:
	return cint(frappe.flags.get("ai_nod_sanctioned_read")) > 0


# --- permission hooks (hooks.py) ----------------------------------------------------------------


def ticket_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""List-query condition, ANDed by Frappe with Helpdesk's own (``frappe/model/db_query.py``)."""
	user = user or frappe.session.user
	if not is_restricted_nod_principal(user):
		return ""
	teams = own_teams(user) if in_sanctioned_read() else []
	if not teams:
		return "1=0"
	values = ", ".join(frappe.db.escape(t) for t in teams)
	return f"`tabHD Ticket`.`agent_group` in ({values})"


def ticket_has_permission(doc: Any, ptype: str | None = None, user: str | None = None) -> bool:
	"""Controller permission (deny-only, ``frappe/permissions.py`` ``has_controller_permissions``)."""
	user = user or frappe.session.user
	if not is_restricted_nod_principal(user):
		return True
	if not in_sanctioned_read() or ptype not in ("read", "select"):
		return False
	team = doc.get("agent_group")
	return bool(team) and team in own_teams(user)


# --- automatic assignment and sharing (owner decision 2026-12-01) -------------------------------
#
# Helpdesk's team Assignment Rule (round robin over the HD Team members, helpdesk ``hd_team.py``
# ``sync_users``) would pick a Nod-only supervisor; Frappe's ``assign_to._add`` then shares the ticket
# with any assignee that cannot read it (``frappe/desk/form/assign_to.py``), and a DocShare grants read
# before the controller hook. Both automatic steps are closed here; explicit shares stay Frappe's own
# grant (document 12 §2.2, R10).

ASSIGNMENT_POOLS = {
	"Round Robin": "users",
	"Load Balancing": "users",
	"Weighted Distribution": "weighted_users",
}


def _eligible(rows: list[Any]) -> list[Any]:
	return [row for row in rows if not (row.get("user") and is_nod_only_principal(row.user))]


class TicketAssignmentRule:
	"""``extend_doctype_class`` mixin for ``Assignment Rule`` (hooks.py).

	Frappe v16.56.0 puts extension classes before the controller in the MRO (``frappe/model/document.py``
	``_get_extended_class``), so this composes with Helpdesk's ``override_doctype_class``
	``HelpdeskAssignmentRule`` (availability tiers). For HD Ticket rules every Nod-only principal (either
	Nod record role, no protected-level reader) is removed from the candidate pool before a user is
	picked: round robin, load balancing and weighted distribution continue among the eligible members,
	and when removing them leaves no member the rule picks no one, so ``do_assignment`` leaves the ticket
	unassigned (it returns False for no user) instead of failing. Rules without a Nod-only principal in
	their pool behave exactly as before.
	"""

	def get_user(self, doc: Any) -> str | None:
		if self.get("document_type") != TICKET:
			return super().get_user(doc)
		original = {field: self.get(field) or [] for field in ("users", "weighted_users")}
		eligible = {field: _eligible(rows) for field, rows in original.items()}
		pool = ASSIGNMENT_POOLS.get(self.rule)
		removed = any(len(eligible[field]) != len(rows) for field, rows in original.items())
		if removed and pool and not any(row.get("user") for row in eligible[pool]):
			return None
		for field, rows in eligible.items():
			setattr(self, field, rows)
		try:
			user = super().get_user(doc)
		finally:
			for field, rows in original.items():
				setattr(self, field, rows)
		if user and is_nod_only_principal(user):  # e.g. "Based on Field"
			return None
		return user


def refuse_assignment_share(doc: Any, method: str | None = None) -> None:
	"""``DocShare`` ``validate`` (hooks.py ``doc_events``): refuses the share Frappe's ``assign_to._add``
	creates automatically for an assignee without read, when that assignee is a Nod-only principal.

	The automatic share is recognised by the open ``ToDo`` that ``_add`` inserts for the same ticket and
	user just before sharing. An explicit share without such an assignment is left to Frappe (R10).
	A refused share aborts the assignment (manual assign of an HD Ticket to a Nod-only principal fails
	with 403); automatic rule assignment never reaches here because :class:`TicketAssignmentRule` does
	not pick them.
	"""
	if doc.get("share_doctype") != TICKET or cint(doc.get("everyone")) or not doc.get("user"):
		return
	if not is_nod_only_principal(doc.user):
		return
	assigned = frappe.db.exists(
		"ToDo",
		{
			"reference_type": TICKET,
			"reference_name": doc.share_name,
			"allocated_to": doc.user,
			"status": "Open",
		},
	)
	if assigned:
		frappe.throw(
			f"HD Ticket {doc.share_name} cannot be assigned or shared to {doc.user}: Nod-only principals "
			"read tickets only through the Nod read tools.",
			frappe.PermissionError,
		)


# --- shares an earlier version created from assignments (migrate) -------------------------------
#
# A DocShare is honoured *after* the controller hook (``frappe/permissions.py`` ``has_permission``:
# ``if not perm and not ignore_share_permissions: perm = false_if_not_shared()``) and is OR-ed past the
# ``permission_query_conditions`` of a list query (``frappe/model/db_query.py`` ``build_match_conditions``),
# so no hook can deny a share-granted read. Shares that assignment created before the automatic step was
# closed are therefore removed instead, together with the open assignment that caused them.

# ``assign_to._add`` inserts the ToDo and then the DocShare in the same call; an explicit share an
# administrator creates later is not within this window of any ToDo and survives (document 12 §2.2).
ASSIGNMENT_SHARE_WINDOW_SECONDS = 60


def remove_assignment_derived_shares() -> dict[str, int]:
	"""Idempotent ``after_migrate`` cleanup, for Nod-only principals only (supervisors and AI Operations Managers).

	A ``DocShare`` of an HD Ticket to a Nod-only principal is assignment-derived when a ``ToDo``
	(any status) for the same user and ticket was created up to ``ASSIGNMENT_SHARE_WINDOW_SECONDS``
	before the share. Such a share is deleted and the user's open ``ToDo`` rows for the ticket are
	cancelled, so the ticket is not left assigned to someone who cannot read it. Not touched: shares of
	users with a native role (not Nod-only), explicit shares without a matching ``ToDo`` in the window,
	the tickets, their audit rows and journals. ``ToDo`` is cancelled with the same ``status`` change
	``assign_to.set_status`` makes but without its notification (it would put the ticket title into the
	user's Notification Log). Returns and logs counts only.
	"""
	restricted: dict[str, bool] = {}
	removed = cancelled = 0
	shares = frappe.get_all(
		"DocShare",
		filters={"share_doctype": TICKET, "everyone": 0, "user": ["is", "set"]},
		fields=["name", "user", "share_name", "creation"],
		order_by="creation asc",
	)
	for share in shares:
		if share.user not in restricted:
			restricted[share.user] = is_nod_only_principal(share.user)
		if not restricted[share.user]:
			continue
		todos = frappe.get_all(
			"ToDo",
			filters={
				"reference_type": TICKET,
				"reference_name": share.share_name,
				"allocated_to": share.user,
			},
			fields=["name", "status", "creation"],
		)
		if not any(
			0 <= time_diff_in_seconds(share.creation, todo.creation) <= ASSIGNMENT_SHARE_WINDOW_SECONDS
			for todo in todos
		):
			continue
		for todo in todos:
			if todo.status == "Open":
				doc = frappe.get_doc("ToDo", todo.name)
				doc.status = "Cancelled"
				doc.save(ignore_permissions=True)
				cancelled += 1
		frappe.delete_doc(
			"DocShare", share.name, ignore_permissions=True, flags={"ignore_share_permission": True}
		)
		removed += 1
	logger = frappe.logger("ai_call_center.nod_access", allow_site=True)
	if not logger.isEnabledFor(logging.INFO):
		logger.setLevel(logging.INFO)
	logger.info(
		{"event": "nod_assignment_shares_removed", "shares_removed": removed, "todos_cancelled": cancelled}
	)
	return {"shares_removed": removed, "todos_cancelled": cancelled}
