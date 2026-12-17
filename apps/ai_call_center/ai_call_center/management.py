"""Nod management proposal -> Desk approval -> single execution (NOD-02c; docs/12 §3 "NOD-02c").

A team supervisor's Nod (the narrow, Nod-only ``AI Team Supervisor``: own teams, no native write access to
the ticket; their own API key) *proposes* an allowlisted action (``request_action``); a separate
``Agent Manager`` with native write on the ticket *decides* it in an interactive Desk login session
(``approve_action``: session cookie + CSRF token; API keys and OAuth tokens are refused); only then the
requester *executes* it, once (``execute_action``). Every step is a keyed journal operation
(``journal.run_keyed``), so a
refusal rolls back everything and leaves exactly one durable denial row (``boundary.after_request``).

* **Records.** ``AI Management Proposal`` is a protected DocType (``boundary.PROTECTED_DOCTYPES``):
  written only here, inside ``boundary.trusted_write()``; native writes are refused for every user,
  Administrator included, and audited.
* **Binding.** The proposal stores a canonical ``action_hash`` (requester, action, target, arguments,
  reason, expected version and, for ``reassign_ticket``, the fingerprint of the ticket's open assignments:
  Frappe changes ``_assign``/``ToDo`` without bumping ``HD Ticket.modified``, so the version alone does not
  see a native reassignment). The approval binds approver, decision time, a 5-minute expiry, a keyed
  hash of the approval ID (itself bound to ``action_hash``; the ID is returned once and never stored)
  and a keyed hash of the approver's Desk session ID (never the raw ``sid``).
* **OC-9.** Execution requires the approver's bound Desk session to still exist and be within the idle
  window (``tabSessions``), so manual logout, idle expiry and SEC-02d's ``clear_sessions`` on an
  authorization change all revoke an outstanding approval; the approver must also still hold the
  authority role and still hold native write on the target ticket.
* **Native execution.** ``reassign_ticket`` cancels the ticket's open ``ToDo`` assignments and inserts
  the new one exactly as ``frappe.desk.form.assign_to`` does, without its ``notify_assignment`` (no
  Notification Log job, no e-mail); an ``Email Queue`` backstop rolls the whole operation back if any
  outbound message was queued. ``request_callback`` changes no record: its effect is the operation's
  ``callback.requested`` event row (§4; delivered by AUTO-02).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from typing import Any
from urllib.parse import unquote

import frappe
from frappe.sessions import get_expired_threshold
from frappe.utils import add_to_date, get_datetime, now_datetime, nowdate
from frappe.utils.password import get_decrypted_password

from ai_call_center import (
	boundary,
	call_redaction,
	flow_guard,
	flow_transport,
	journal,
	nod_access,
	nod_mcp,
	staff_sessions,
	ticket_guard,
)
from ai_call_center.approval_drain import (
	APPROVED_STATUS,
	DRAIN_REASON,
	EXPIRED_STATUS,
	binding_matches,
	drainable_approvals,
)
from ai_call_center.boundary import (
	Conflict,
	Forbidden,
	InProgress,
	InvalidRequest,
	NotFound,
	Outcome,
	PolicyRefused,
	trusted_write,
)
from ai_call_center.session_ids import stored_sid

PROPOSAL = "AI Management Proposal"
TICKET = "HD Ticket"
SETTINGS = "AI Settings"

# Helpdesk 16.1.0's own supervisor/manager role (labelled "Manager" in the agent UI,
# helpdesk/api/session.py:16-23); natively allowed to write HD Ticket (hd_ticket.json permissions).
MANAGER_ROLE = "Agent Manager"
# C-prime (owner decision 2026-12-03): the requester is the narrow Nod-only supervisor, limited to its own teams
# (require_requester_now); the approver is an Agent Manager in a Desk session (APPROVER_ROLES).
REQUESTER_ROLES = (nod_access.SUPERVISOR_ROLE,)
APPROVER_ROLES: dict[str, tuple[str, ...]] = {
	"reassign_ticket": (MANAGER_ROLE,),
	"request_callback": (MANAGER_ROLE,),
}
# Machine principals that never request, approve or execute a management action, whatever other
# role they hold (OC-17: `ai-automation`; also the receptionist and trusted-runtime service users).
REFUSED_ROLES = frozenset({"AI Automation", "AI Receptionist", "AI Trusted Runtime"})

ACTIONS = ("reassign_ticket", "request_callback")
ACTION_ARGS: dict[str, frozenset[str]] = {
	"reassign_ticket": frozenset({"assignee"}),
	"request_callback": frozenset(),
}
# docs/12 §2.1: execute_action emits exactly one §4 event per committed operation, by action.
ACTION_EVENTS: dict[str, tuple[str, ...]] = {
	"reassign_ticket": ("ticket.assigned",),
	"request_callback": ("callback.requested",),
}

KIND_REQUEST = "management.request_action"
KIND_APPROVE = "management.approve_action"
KIND_EXECUTE = "management.execute_action"
# I2b (D2): the site-wide execute policy. Default OFF; strict parse (nod_mcp.flag_enabled); checked for every caller.
EXECUTE_POLICY_FLAG = "ai_call_center_allow_execute"
EXECUTE_POLICY_DISABLED = "execute_disabled"
EXECUTE_ACTION_METHOD = "ai_call_center.api.management.execute_action"

PROPOSAL_TTL_MINUTES = 10  # docs/12 §2: management proposals expire after 10 minutes
APPROVAL_TTL_MINUTES = 5  # docs/12 §2: approvals expire after 5 minutes, single use
HASH_VERSION = "v1"
# The API field limit on the RAW reason (api/management.py ``text(1, 500)``); the masked text is not cut again.
REASON_MAX_CHARS = 500
SESSION_PURPOSE = "nod02c.approver_sid"
APPROVAL_PURPOSE = "nod02c.approval_id"
APPROVAL_PREFIX = "apv_"
CSRF_HEADER = "X-Frappe-CSRF-Token"
# MariaDB: deadlock, lock-wait timeout, "record has changed since last read" (innodb_snapshot_isolation=ON).
BUSY_ERRORS = (1213, 1205, 1020)


class VersionConflict(Conflict):
	"""409: the target's current ``modified`` differs from the proposal's ``expected_version``."""

	code = "version_conflict"


class ProposalCapReached(Conflict):
	"""409: the requester already holds :data:`OPEN_PROPOSAL_CAP` open proposals (council 2026-12-07)."""

	code = "proposal_cap_reached"


# Open = not yet decided or approved-but-unexecuted (the statuses ``sweep_proposals`` also treats as open).
OPEN_PROPOSAL_CAP = 5
OPEN_STATUSES = ("proposed", "approved")


def _now() -> Any:
	"""Policy clock (proposal/approval expiry); patched by the tests only."""
	return now_datetime()


def _checkpoint(name: str) -> None:
	"""Concurrency seam: a no-op in production, patched by tests only."""


# --- hashing --------------------------------------------------------------------------------------


def _pepper() -> bytes:
	value = get_decrypted_password(SETTINGS, SETTINGS, "pepper_secret", raise_exception=False)
	if not value:
		raise boundary.InternalError("pepper_unavailable")
	return value.encode("utf-8")


def keyed_hash(purpose: str, value: str) -> str:
	"""HMAC-SHA256 with the per-site pepper (``AI Settings.pepper_secret``); only this is ever stored."""
	digest = hmac.new(_pepper(), f"{purpose}\x00{value}".encode(), hashlib.sha256).hexdigest()
	return f"{HASH_VERSION}:{digest}"


def session_hash(sid: str) -> str:
	return keyed_hash(SESSION_PURPOSE, sid)


def approval_hash(proposal: str, action_hash: str, approval_id: str) -> str:
	return keyed_hash(APPROVAL_PURPOSE, f"{proposal}\x00{action_hash}\x00{approval_id}")


def action_hash(
	*,
	principal_id: str,
	action: str,
	target_doctype: str,
	target_name: str,
	args: dict[str, Any],
	reason: str,
	expected_version: str,
	assignment_fingerprint: str,
) -> str:
	"""Canonical action hash (same canonical-JSON rules as the journal's request fingerprint)."""
	canonical = json.dumps(
		{
			"principal_id": principal_id,
			"action": action,
			"target": [target_doctype, target_name],
			"args": args,
			"reason": reason,
			"expected_version": expected_version,
			"assignment_fingerprint": assignment_fingerprint,
		},
		sort_keys=True,
		separators=(",", ":"),
		ensure_ascii=False,
	)
	return f"{HASH_VERSION}:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def mask_reason(reason: str) -> str:
	"""The reason as stored, hashed and fingerprinted: phone numbers and e-mail addresses masked (LEAK-01, owner
	decision 2026-12-09; ``call_redaction.redact_contact``). The API accepts at most :data:`REASON_MAX_CHARS` characters
	of raw text and the FULL masked text is kept (no second cut: a cut would silently drop ordinary text and make
	distinct requests collapse into one). Worst-case expansion is bounded: the shortest e-mail address (5 characters)
	becomes 16, so 500 raw characters give at most about 1,600 stored characters, far inside the ``Small Text``
	column. Idempotent: masking a stored reason is a no-op, which the legacy-row patch relies on."""
	masked, _count = call_redaction.redact_contact(reason)
	return masked


def _row_action_hash(row: Any) -> str:
	return action_hash(
		principal_id=row.principal_id,
		action=row.action,
		target_doctype=row.target_doctype,
		target_name=row.target_name,
		args=json.loads(row.args_json or "{}"),
		reason=row.reason or "",
		expected_version=row.expected_version or "",
		assignment_fingerprint=row.assignment_fingerprint or "",
	)


def _same(a: str | None, b: str | None) -> bool:
	return bool(a) and bool(b) and hmac.compare_digest(str(a), str(b))


# --- principals -----------------------------------------------------------------------------------


def _user_roles(user: str, *, locking: bool = False) -> tuple[bool, set[str]]:
	"""(enabled, roles) read from the database, never from a cache or the request.

	``locking=True`` reads the role rows with ``LOCK IN SHARE MODE``: a locking read returns the latest
	committed rows, not the transaction's snapshot, so a role removed while the request waited for a lock
	is seen (MariaDB ``innodb_snapshot_isolation=ON`` raises error 1020 instead: callers map it to 409)."""
	enabled = frappe.db.get_value("User", user, "enabled")
	suffix = " LOCK IN SHARE MODE" if locking else ""
	roles = frappe.db.sql(
		f"SELECT role FROM `tabHas Role` WHERE parent = %s AND parenttype = 'User'{suffix}", (user,)
	)
	return bool(enabled), {r[0] for r in roles}


def refuse_machine_principal(user: str) -> None:
	"""OC-17: ``ai-automation`` (role ``AI Automation``) and the other service principals are refused even
	when they also hold the manager role."""
	_enabled, roles = _user_roles(user)
	if REFUSED_ROLES & roles:
		raise Forbidden("machine_principal_refused")


def _locked_roles(user: str) -> tuple[bool, set[str]]:
	try:
		return _user_roles(user, locking=True)
	except Exception as exc:
		if _busy(exc):
			raise InProgress("roles_busy") from None
		raise


def require_roles_now(user: str, required: tuple[str, ...]) -> None:
	"""Inside the mutation transaction, after the locks are held: re-read ``user``'s roles from
	``tabHas Role`` and require an enabled user, one of ``required`` and no machine-principal role. A role
	removed while the request waited for a lock must not be bypassed by the user's remaining native access."""
	enabled, roles = _locked_roles(user)
	if not enabled:
		raise Forbidden("user_disabled")
	if REFUSED_ROLES & roles:
		raise Forbidden("machine_principal_refused")
	if not set(required) & roles:
		raise Forbidden("role_missing")


def require_requester_now(user: str) -> None:
	"""C-prime requester, re-read under the locks (``LOCK IN SHARE MODE``): an enabled, restricted Nod-only
	``AI Team Supervisor`` (``nod_access.is_restricted_nod_principal``): no approver role, no role that reads
	the protected ticket fields, no machine-principal role. A supervisor who also holds ``Agent Manager`` is
	refused as requester."""
	enabled, roles = _locked_roles(user)
	if not enabled:
		raise Forbidden("user_disabled")
	if REFUSED_ROLES & roles:
		raise Forbidden("machine_principal_refused")
	if MANAGER_ROLE in roles:
		raise Forbidden("requester_holds_approver_role")
	if not set(REQUESTER_ROLES) & roles:
		raise Forbidden("role_missing")
	if roles & nod_access.protected_level_roles():
		raise Forbidden("requester_not_restricted")


def _approver_authorized(approver: str | None, action: str) -> bool:
	if not approver or approver in ("Guest", "Administrator"):
		return False
	enabled, roles = _user_roles(approver)
	return enabled and not (REFUSED_ROLES & roles) and bool(set(APPROVER_ROLES[action]) & roles)


def require_interactive_session() -> str:
	"""The current request must be an interactive Desk login session; return its ``sid``.

	Frappe v16.56.0: a cookie session is resumed in ``HTTPRequest`` (``frappe/sessions.py:227-229``, sid
	from the ``sid`` cookie); API-key and OAuth authentication call ``frappe.set_user``, which sets
	``frappe.session.sid`` to the user name and empties the session data (``frappe/__init__.py:381-391``;
	``frappe/auth.py:694, 748-749``). So: no ``Authorization`` header at all, the session's ``sid`` is a
	real session ID equal to the cookie, the session row is still live, the session is not an
	impersonation (``sessions.py:454-455``), and the request carries the session's own CSRF token
	(checked here explicitly, independent of ``ignore_csrf``/``allowed_referrers``, ``auth.py:86-100``).
	"""
	request = getattr(frappe.local, "request", None)
	if request is None:
		raise Forbidden("interactive_session_required")  # in-process calls never approve
	user = frappe.session.user
	sid = str(frappe.session.get("sid") or "")
	if frappe.get_request_header("Authorization"):
		raise Forbidden("interactive_session_required")
	if not sid or sid in ("Guest", user):
		raise Forbidden("interactive_session_required")
	cookie = unquote(request.cookies.get("sid") or "")
	if not _same(cookie, sid):
		raise Forbidden("interactive_session_required")
	data = frappe.session.get("data") or {}
	if data.get("impersonated_by"):
		raise Forbidden("impersonated_session")
	if not _same(data.get("csrf_token"), frappe.get_request_header(CSRF_HEADER)):
		raise Forbidden("interactive_session_required")
	if not _session_live(user, sid):
		raise Forbidden("interactive_session_required")
	return sid


def _session_live(user: str, sid: str) -> bool:
	"""The session row exists and is inside the idle window (``sessions.py:384-399, 514-520``). The row is matched on
	its stored form of ``sid`` (I6: sha256 on Frappe v16.65.0, raw on v16.56.0)."""
	return bool(
		frappe.db.sql(
			"SELECT 1 FROM `tabSessions` WHERE sid = %s AND user = %s AND lastupdate > %s LIMIT 1",
			(stored_sid(sid), user, get_expired_threshold()),
		)
	)


def approver_session_alive(approver: str | None, bound_hash: str | None) -> bool:
	"""OC-9: the approver's bound Desk session still exists and is not idle-expired. Covers manual logout
	and idle expiry (``delete_session``, ``sessions.py:82-98``; ``on_logout`` fires only on manual logout,
	``auth.py:368-374``), an expired row not yet swept, and SEC-02d's ``clear_sessions``.

	The binding is ``session_hash`` of the STORED form of the sid (:func:`bind_session_hash`), and each row's stored
	``sid`` is compared in that same form, so the comparison holds on both Frappe versions (I6)."""
	if not approver or not bound_hash:
		return False
	# An incomplete SEC-02d revocation (fail closed): the pre-change session is not an approval.
	if staff_sessions.has_pending_revocation(approver):
		return False
	rows = frappe.db.sql(
		"SELECT sid FROM `tabSessions` WHERE user = %s AND lastupdate > %s",
		(approver, get_expired_threshold()),
	)
	return binding_matches(bound_hash, [stored for (stored,) in rows], session_hash)


def bind_session_hash(sid: str) -> str:
	"""The approver binding for the raw session ``sid``: ``session_hash`` of its stored form (I6)."""
	return session_hash(stored_sid(sid))


# --- targets ----------------------------------------------------------------------------------------


def _version(value: Any) -> str:
	return str(get_datetime(value))


def _same_version(expected: str | None, current: Any) -> bool:
	try:
		return bool(expected) and get_datetime(expected) == get_datetime(current)
	except Exception:
		return False


def ticket_assignment_fingerprint(action: str, ticket: Any) -> str:
	"""Fingerprint of the ticket's open assignment state, bound into a ``reassign_ticket`` proposal (``""`` for
	other actions). Frappe's native assign/unassign rewrites ``ToDo`` and ``HD Ticket._assign`` with
	``update_modified=False`` (``todo.py`` ``update_in_reference``), so ``HD Ticket.modified`` does not move and the
	version check alone would let a stale approval cancel a newer native assignment. Covers both sources: the
	sorted ``allocated_to`` of the open ``ToDo`` rows and the sorted ``_assign`` list. Request and approval read the ticket unlocked (``_ticket(lock=False)``); execution re-reads it
	under its lock (``_ticket(lock=True)`` in ``execute_action``) before the check, so ``_assign`` is the latest committed value there."""
	if action != "reassign_ticket":
		return ""
	try:
		assigned = json.loads(ticket.get("_assign") or "[]")
	except ValueError:
		assigned = []
	canonical = json.dumps(
		{
			"assign": sorted(str(user) for user in assigned) if isinstance(assigned, list) else [],
			"todos": sorted(str(row.allocated_to) for row in _open_assignees(ticket.name)),
		},
		sort_keys=True,
		separators=(",", ":"),
		ensure_ascii=False,
	)
	return f"{HASH_VERSION}:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def _require_current_target(row: Any, ticket: Any) -> None:
	"""The target is exactly as the proposal saw it: same ``modified`` and, for a reassignment, the same open
	assignments. A mismatch is the stale-target refusal (409 ``version_mismatch``)."""
	if not _same_version(row.expected_version, ticket.modified):
		raise VersionConflict("version_mismatch")
	current = ticket_assignment_fingerprint(row.action, ticket)
	if not hmac.compare_digest(str(row.assignment_fingerprint or ""), current):
		raise VersionConflict("version_mismatch")


def _can_write(user: str, doctype: str, name: str) -> bool:
	"""Native document permission incl. Helpdesk's ``has_permission`` hook (``hd_ticket.py:1352-1362``)."""
	return bool(frappe.has_permission(doctype, "write", doc=name, user=user))


def _approver_can_write_target(approver: str | None, target: str | None) -> bool:
	"""The approver's native write on the target ticket (checked at approval, again at execution and in the
	sweep): it exists and ``approver`` can still write it (e.g. a team removal revokes it)."""
	return bool(
		approver and target and frappe.db.exists(TICKET, target) and _can_write(approver, TICKET, target)
	)


def _require_target_writable(user: str, target: str | None) -> None:
	"""Approver scope (also on replay): the target ticket still exists and ``user`` can still write it; out of
	scope is indistinguishable from missing, as on the first path."""
	if not target or _ticket(target, lock=False) is None or not _can_write(user, TICKET, target):
		raise NotFound("target_not_found")


def _in_requester_scope(user: str, ticket: Any) -> bool:
	"""C-prime requester scope: the ticket's ``agent_group`` is one of the requester's own enabled teams. No native
	write is needed (a Nod-only supervisor has none); Helpdesk's team restriction is not relied on."""
	return bool(
		ticket is not None and ticket.agent_group and ticket.agent_group in nod_access.own_teams(user)
	)


def _require_requester_scope(user: str, target: str | None) -> None:
	"""Requester scope (also on replay): an out-of-team ticket is not_found, as if it did not exist."""
	ticket = _ticket(target, lock=False) if target else None
	if not _in_requester_scope(user, ticket):
		raise NotFound("target_not_found")


def _recheck_proposal_replay(user: str, proposal_id: str) -> None:
	"""Replay re-check of ``approve``: machine principals stay refused and the proposal's target ticket is still
	writable by the approver (docs/12 §3 "NOD-02c": scope on every replay)."""
	refuse_machine_principal(user)
	value = frappe.db.get_value(PROPOSAL, proposal_id, "target_name")
	_require_target_writable(user, str(value) if value else None)


def _recheck_execute_replay(user: str, proposal_id: str) -> None:
	"""Replay re-check of ``execute``: the restricted requester still qualifies and the target ticket is still in
	its own teams."""
	refuse_machine_principal(user)
	require_requester_now(user)
	value = frappe.db.get_value(PROPOSAL, proposal_id, "target_name")
	_require_requester_scope(user, str(value) if value else None)


# --- proposal reads follow the target ticket's scope ---------------------------------------------------------

WRITE_PTYPES = frozenset({"create", "write", "delete", "submit", "cancel", "amend"})  # refused natively


def _reads_every_proposal(user: str) -> bool:
	"""Administrator and System Manager keep reading every proposal (unchanged by ticket scoping)."""
	return user == "Administrator" or "System Manager" in frappe.get_roles(user)


def proposal_has_permission(
	doc: Any, ptype: str = "read", user: str | None = None, debug: bool = False
) -> bool:
	"""``has_permission`` hook of ``AI Management Proposal``: a proposal is readable only if the user can
	read its target ``HD Ticket`` natively (``frappe.has_permission`` runs Helpdesk's team restrictions,
	``hd_ticket.has_permission``, Helpdesk e326986 ``hd_ticket.py:1352-1395``, and the KB-TKT ticket guard).
	Writes are refused by the protected-DocType guard for every user."""
	user = user or frappe.session.user
	if ptype in WRITE_PTYPES or _reads_every_proposal(user):
		return True
	if isinstance(doc, str):
		values = frappe.db.get_value(PROPOSAL, doc, ["target_doctype", "target_name"], as_dict=True)
	else:
		values = doc
	target = values.get("target_name") if values else None
	if not values or values.get("target_doctype") != TICKET or not target:
		return False
	if not frappe.db.exists(TICKET, target):
		return False
	return bool(frappe.has_permission(TICKET, "read", doc=target, user=user))


NO_PROPOSALS = "1=0"


def _readable_tickets_sql(user: str) -> str | None:
	"""The SELECT that ``frappe.get_list("HD Ticket", user=user)`` would run, or ``None`` when ``user`` has no
	list access to ``HD Ticket`` at all.

	Built by Frappe's own list engine with ``run=False`` (``frappe/model/qb_query.py:215-216`` returns the
	query before it runs; ``frappe/database/query.py:289-290, 350, 1630-1686`` apply the select check, role
	permissions, ``if_owner``, User Permissions, every ``permission_query_conditions`` hook and shares), so
	the subquery cannot drift from native list scoping. No ``ORDER BY`` and no ``LIMIT``: neither belongs in
	an ``IN`` subquery. Values are inlined and escaped by the query builder, as for any query Frappe runs.
	"""
	if frappe.only_has_select_perm(TICKET, user=user):
		return None  # a single read needs "read" (``proposal_has_permission``), "select" alone is not enough
	try:
		query = frappe.get_list(TICKET, fields=["name"], order_by="", user=user, run=False)
	except frappe.PermissionError:
		return None
	sql = str(query).strip()
	return sql if sql.lower().startswith("select") else None


def proposal_permission_query_conditions(user: str | None = None, doctype: str | None = None) -> str | None:
	"""List queries (``get_list``, REST list, reports): only proposals whose target ``HD Ticket`` is in
	``user``'s native list scope (``_readable_tickets_sql``), the same ticket set ``frappe.get_list("HD
	Ticket")`` returns for that user: role permissions, User Permissions, ``if_owner``, shares and every
	``HD Ticket`` ``permission_query_conditions`` hook (Helpdesk's team restrictions, the KB-TKT guard).
	Fails closed: a user who can list no ticket sees no proposal."""
	user = user or frappe.session.user
	if _reads_every_proposal(user):
		return None
	tickets = _readable_tickets_sql(user)
	if not tickets:
		return NO_PROPOSALS
	return (
		f"(`tab{PROPOSAL}`.target_doctype = {frappe.db.escape(TICKET)} "
		f"AND `tab{PROPOSAL}`.target_name IN ({tickets}))"
	)


def _ticket(name: str, *, lock: bool) -> Any:
	suffix = " FOR UPDATE" if lock else ""
	rows = frappe.db.sql(
		f"SELECT name, modified, agent_group, `_assign` FROM `tabHD Ticket` WHERE name = %s{suffix}",
		(name,),
		as_dict=True,
	)
	return rows[0] if rows else None


def _open_assignees(ticket: str) -> list[Any]:
	return frappe.get_all(
		"ToDo",
		filters={"reference_type": TICKET, "reference_name": ticket, "status": "Open"},
		fields=["name", "allocated_to"],
		order_by="creation asc",
	)


def _assignee_eligible(assignee: Any, team: str | None, requester: str | None = None) -> bool:
	"""An enabled, active ``HD Agent`` (``helpdesk/utils.py:42-58``), no machine principal, neither the
	requester nor a Nod-only principal (R29: an ``AI Team Supervisor`` or ``AI Operations Manager`` without a
	protected-level role is not Helpdesk staff, even with a leftover active ``HD Agent`` record), and a member
	of the ticket's team when it has one (``HD Team.users`` -> ``HD Team Member.user``)."""
	if not isinstance(assignee, str) or not assignee or assignee in ("Guest", "Administrator"):
		return False
	if assignee == requester or nod_access.is_nod_only_principal(assignee):
		return False
	enabled, roles = _user_roles(assignee)
	if not enabled or REFUSED_ROLES & roles:
		return False
	if not frappe.db.get_value("HD Agent", assignee, "is_active"):
		return False
	if team:
		return bool(
			frappe.db.exists("HD Team Member", {"parent": team, "parenttype": "HD Team", "user": assignee})
		)
	return True


def _check_action(action: str, args: dict[str, Any], ticket: Any, requester: str) -> None:
	if action == "reassign_ticket":
		assignee = args.get("assignee")
		if not _assignee_eligible(assignee, ticket.agent_group, requester):
			raise PolicyRefused("assignee_not_eligible")
		if assignee in {row.allocated_to for row in _open_assignees(ticket.name)}:
			raise PolicyRefused("already_assigned")


# --- Flow agent aliases (option B, Council 2026-12-17) ----------------------------------------------------
ALIAS_PURPOSE = "flow.agent_alias"
ALIAS_REQUIRED = "assignee_alias_required"


def agent_alias(requester: str, user: str) -> str:
	"""The opaque, stable alias of staff ``user`` as seen by ``requester``: HMAC(pepper) mapped to consonants."""
	digest = hmac.new(_pepper(), f"{ALIAS_PURPOSE}\x00{requester}\x00{user}".encode(), hashlib.sha256).digest()
	number = int.from_bytes(digest[:16], "big")
	letters = []
	alphabet = flow_transport.AGENT_ALIAS_ALPHABET
	for _ in range(flow_transport.AGENT_ALIAS_LENGTH):
		number, index = divmod(number, len(alphabet))
		letters.append(alphabet[index])
	return flow_transport.AGENT_ALIAS_PREFIX + "".join(letters)


def _team_members(team: str | None) -> list[str]:
	if not team:
		return []
	users = frappe.get_all("HD Team Member", filters={"parent": team, "parenttype": "HD Team"}, pluck="user")
	return sorted({str(u) for u in users if u})


def assignable_aliases(ticket: Any, requester: str) -> list[str]:
	"""Aliases of the ticket team's members that ``_assignee_eligible`` accepts and that are not open assignees."""
	current = {row.allocated_to for row in _open_assignees(ticket.name)}
	return sorted(
		agent_alias(requester, user)
		for user in _team_members(ticket.agent_group)
		if user not in current and _assignee_eligible(user, ticket.agent_group, requester)
	)


def resolve_agent_alias(alias: Any, ticket: Any, requester: str) -> str:
	"""The one team member whose alias for ``requester`` is ``alias``. Eligibility is left to ``_check_action``."""
	if not flow_transport.is_agent_alias(alias):
		raise PolicyRefused(ALIAS_REQUIRED)
	matches = [u for u in _team_members(ticket.agent_group) if hmac.compare_digest(agent_alias(requester, u), alias)]
	if len(matches) != 1:
		raise PolicyRefused("assignee_not_eligible")
	return matches[0]


def _flow_route() -> bool:
	req = boundary.current_request()
	return req is not None and req.route == "flow"


def validate_args(action: str, args: Any) -> dict[str, Any]:
	if action not in ACTIONS:
		raise InvalidRequest("unknown_action")
	if not isinstance(args, dict) or set(args) != set(ACTION_ARGS[action]):
		raise InvalidRequest("invalid_args")
	for value in args.values():
		if not isinstance(value, str) or not 1 <= len(value) <= 140:
			raise InvalidRequest("invalid_args")
	return dict(args)


def _summary(action: str, target: str, args: dict[str, Any]) -> str:
	if action == "reassign_ticket":
		return f"Reassign HD Ticket {target} to {args['assignee']}"
	return f"Request a customer callback on HD Ticket {target}"


def _rfc3339(value: Any) -> str | None:
	from ai_call_center.api.kb import rfc3339

	return rfc3339(value)


# --- proposal row ---------------------------------------------------------------------------------------

_PROPOSAL_FIELDS = (
	"name, principal_id, action, status, target_doctype, target_name, args_json, reason, expected_version, "
	"assignment_fingerprint, action_hash, expires_at, approved_by, approved_at, approval_expires_at, "
	"approval_token_hash, approver_session_hash"
)


def _busy(exc: BaseException) -> bool:
	if isinstance(exc, frappe.QueryDeadlockError | frappe.QueryTimeoutError):
		return True
	args = getattr(exc, "args", ())
	return bool(args) and args[0] in BUSY_ERRORS


def _lock_proposal(name: str) -> Any:
	"""Row lock on the proposal (serializes approve/execute/sweep on it); lock contention -> 409."""
	try:
		rows = frappe.db.sql(
			f"SELECT {_PROPOSAL_FIELDS} FROM `tabAI Management Proposal` WHERE name = %s FOR UPDATE",
			(name,),
			as_dict=True,
		)
	except Exception as exc:
		if _busy(exc):
			raise InProgress("proposal_busy") from None
		raise
	return rows[0] if rows else None


def _lock_requester(user: str) -> None:
	"""Row lock on the requester's User row (council S2): a second request by the same requester waits here until the
	first commits, so the open-proposal count below cannot be read stale by two concurrent inserts. Lock contention or
	a deadlock -> 409 in progress (the repo's BUSY_ERRORS mapping, as for the proposal lock)."""
	try:
		frappe.db.sql("SELECT name FROM `tabUser` WHERE name = %s FOR UPDATE", (user,))
	except Exception as exc:
		if _busy(exc):
			raise InProgress("proposal_busy") from None
		raise


def _open_proposal_count(user: str) -> int:
	"""Open proposals of ``user`` read with a locking read (``LOCK IN SHARE MODE``: the latest committed rows, not a
	snapshot from before the requester lock was taken)."""
	statuses = list(OPEN_STATUSES)
	placeholders = ", ".join(["%s"] * len(statuses))
	try:
		rows = frappe.db.sql(
			f"SELECT COUNT(*) FROM `tab{PROPOSAL}` WHERE principal_id = %s AND status IN ({placeholders}) LOCK IN SHARE MODE",
			(user, *statuses),
		)
	except Exception as exc:
		# The locking read can wait on a gap or row lock as the lock above does: the same busy mapping -> 409.
		if _busy(exc):
			raise InProgress("proposal_busy") from None
		raise
	return int(rows[0][0]) if rows else 0


def _update_proposal(name: str, values: dict[str, Any]) -> None:
	doc = frappe.get_doc(PROPOSAL, name)
	doc.update(values)
	with trusted_write():
		doc.save(ignore_permissions=True)


def _correlation_id() -> str | None:
	req = boundary.current_request()
	return req.correlation_id if req else None


# --- request_action ---------------------------------------------------------------------------------------


def request_action(
	*, action: str, target_id: str, args: dict[str, Any], reason: str, expected_version: str
) -> Outcome:
	user = frappe.session.user
	refuse_machine_principal(user)
	args = validate_args(action, args)
	alias_route = _flow_route()
	# LEAK-01: mask contact details in the reason BEFORE the payload (journal request fingerprint), the stored row
	# and the action hash are built, so all three agree and approve/execute still bind the stored text. ``args`` is
	# not masked: ``assignee`` is a user id (Nod/REST) or an agent alias (Flow route) by design, and ``validate_args``
	# allows no other free-text value.
	reason = mask_reason(reason)
	payload = {
		"action": action,
		"target_id": target_id,
		"args": args,
		"reason": reason,
		"expected_version": expected_version,
	}

	def recheck() -> None:
		refuse_machine_principal(user)
		require_requester_now(user)
		_require_requester_scope(user, target_id)  # scope on every replay (docs/12 §3)

	def execute(op: Any) -> journal.DomainResult:
		require_requester_now(user)  # C-prime: restricted supervisor, own teams only
		ticket = _ticket(target_id, lock=False)
		if not _in_requester_scope(user, ticket):
			raise NotFound("target_not_found")  # out of scope is indistinguishable from missing
		if not _same_version(expected_version, ticket.modified):
			raise VersionConflict("version_mismatch")
		stored_args = args
		if alias_route and action == "reassign_ticket":
			stored_args = {"assignee": resolve_agent_alias(args["assignee"], ticket, user)}
		_check_action(action, stored_args, ticket, user)
		# council S2: concurrent requests by one requester serialize on the cap count below
		_lock_requester(user)
		if _open_proposal_count(user) >= OPEN_PROPOSAL_CAP:
			raise ProposalCapReached("proposal_cap_reached")
		fingerprint = ticket_assignment_fingerprint(action, ticket)
		now = _now()
		expires_at = add_to_date(now, minutes=PROPOSAL_TTL_MINUTES)
		doc = frappe.get_doc(
			{
				"doctype": PROPOSAL,
				"principal_id": user,
				"action": action,
				"status": "proposed",
				"target_doctype": TICKET,
				"target_name": target_id,
				"args_json": json.dumps(stored_args, sort_keys=True),
				"reason": reason,
				"expected_version": expected_version,
				"assignment_fingerprint": fingerprint,
				"action_hash": action_hash(
					principal_id=user,
					action=action,
					target_doctype=TICKET,
					target_name=target_id,
					args=stored_args,
					reason=reason,
					expected_version=expected_version,
					assignment_fingerprint=fingerprint,
				),
				"expires_at": expires_at,
				"request_operation": op.name,
				"policy_version": boundary.POLICY_VERSION,
				"correlation_id": _correlation_id(),
			}
		)
		with trusted_write():
			doc.insert(ignore_permissions=True)
		return journal.DomainResult(
			data={
				"proposal_id": doc.name,
				"status": "proposed",
				"summary": _summary(action, target_id, args),
				"expires_at": _rfc3339(expires_at),
			},
			target_doctype=PROPOSAL,
			target_name=doc.name,
			allowed_diff={"status": [None, "proposed"], "action": [None, action]},
		)

	return journal.run_keyed(
		kind=KIND_REQUEST,
		payload=payload,
		target=(TICKET, target_id),
		execute=execute,
		recheck=recheck,
	)


# --- approve_action ---------------------------------------------------------------------------------------


def approve_action(*, proposal_id: str, approve: bool) -> Outcome:
	flow_guard.refuse_flow_origin()  # I2 / R4 C3: approval is a native Desk decision, never an agent's (before any read)
	sid = require_interactive_session()
	user = frappe.session.user
	refuse_machine_principal(user)
	issued: dict[str, str] = {}

	def recheck() -> None:
		require_interactive_session()
		_recheck_proposal_replay(user, proposal_id)

	def execute(op: Any) -> journal.DomainResult:
		row = _lock_proposal(proposal_id)
		_checkpoint("approve_locked")
		if row is None:
			raise NotFound("proposal_not_found")
		# Locks are held: re-read the approver's roles (a removal during the lock wait must not slip through
		# on the approver's remaining native access).
		require_roles_now(user, APPROVER_ROLES[row.action])
		if row.principal_id == user:
			raise PolicyRefused("self_approval_forbidden")
		if not _approver_authorized(user, row.action):
			raise Forbidden("approver_not_authorized")
		if row.status != "proposed":
			raise PolicyRefused("proposal_not_pending")
		now = _now()
		if not row.expires_at or now >= get_datetime(row.expires_at):
			raise PolicyRefused("proposal_expired")
		if not _same(_row_action_hash(row), row.action_hash):
			raise PolicyRefused("action_hash_mismatch")
		ticket = _ticket(row.target_name, lock=False)
		if ticket is None:
			raise NotFound("target_not_found")
		if not _can_write(user, TICKET, row.target_name):
			raise Forbidden("approver_not_authorized")
		_require_current_target(row, ticket)
		values: dict[str, Any] = {"approved_by": user, "approved_at": now, "approve_operation": op.name}
		data: dict[str, Any] = {"proposal_id": row.name}
		if approve:
			approval_id = APPROVAL_PREFIX + secrets.token_urlsafe(32)
			expires_at = add_to_date(now, minutes=APPROVAL_TTL_MINUTES)
			values.update(
				status="approved",
				approval_expires_at=expires_at,
				approval_token_hash=approval_hash(row.name, row.action_hash, approval_id),
				approver_session_hash=bind_session_hash(sid),
			)
			issued["approval_id"] = approval_id
			data.update(status="approved", expires_at=_rfc3339(expires_at))
		else:
			values["status"] = "rejected"
			data["status"] = "rejected"
		_update_proposal(row.name, values)
		return journal.DomainResult(
			data=data,  # stored for replay: never the approval ID (credential-issuing replay rule, §3)
			target_doctype=PROPOSAL,
			target_name=row.name,
			allowed_diff={"status": ["proposed", values["status"]], "approved_by": [None, user]},
		)

	outcome = journal.run_keyed(
		kind=KIND_APPROVE,
		payload={"proposal_id": proposal_id, "approve": approve},
		target=(PROPOSAL, proposal_id),
		execute=execute,
		recheck=recheck,
	)
	if issued:  # first (non-replayed) approval only: the approval ID is returned once
		outcome.data = {**outcome.data, "approval_id": issued["approval_id"]}
	return outcome


# --- execute_action ---------------------------------------------------------------------------------------


class ExecuteDisabled(Forbidden):
	"""Execution is off by the site-wide execute policy (I2b, D2; docs/12 §2.7). Refused for every caller, native
	Desk/REST and MCP alike. Over MCP the MCP-only flag must also be on (``mcp_execute_disabled``, checked first)."""

	code = EXECUTE_POLICY_DISABLED


def execute_policy_allowed() -> bool:
	"""The site-wide execute policy (I2b): ``EXECUTE_POLICY_FLAG``, strict and default OFF. Checked for every caller."""
	return nod_mcp.flag_enabled(EXECUTE_POLICY_FLAG)


def _audit_in_process_execute_refusal() -> None:
	"""I2b (Opus N6): an execute refusal with no HTTP request (bench console, a job) writes its own audit row, because only
	``boundary.after_request`` audits a refusal and it never runs here. Names only: no proposal, approval or argument.
	An HTTP refusal is audited by ``after_request``, so no second row is written for it."""
	if boundary._has_request():
		return
	user = frappe.session.user or "Guest"
	boundary._commit_audit(
		lambda: boundary.log_action(
			action=boundary.method_label(EXECUTE_ACTION_METHOD),
			actor=user,
			result_code=EXECUTE_POLICY_DISABLED,
			outcome="denied",
			reason=EXECUTE_POLICY_DISABLED,
			details={"route": "internal", "http_status": ExecuteDisabled.http_status_code},
		)
	)


def execute_action(*, proposal_id: str, approval_id: str) -> Outcome:
	flow_guard.refuse_flow_origin()  # I2 / R4 C3: an agent never executes (before any read or lock)
	# I2b / D2: the site-wide policy, for every caller. Over MCP the MCP-only flag is checked earlier (nod_mcp).
	if not execute_policy_allowed():
		_audit_in_process_execute_refusal()
		raise ExecuteDisabled(EXECUTE_POLICY_DISABLED)
	user = frappe.session.user
	request = getattr(frappe.local, "request", None)
	if request is not None and "approval_id" in (getattr(request, "args", None) or {}):
		raise InvalidRequest("secret_in_query_string")  # E-07: never accepted as a query parameter
	refuse_machine_principal(user)
	# Fresh transaction (nothing was written yet): the first statements are locking reads, so they see the
	# latest committed rows also under MariaDB innodb_snapshot_isolation=ON (same rule as journal._replay).
	frappe.db.rollback()
	row = _lock_proposal(proposal_id)
	ticket = None
	if row is not None and row.target_doctype == TICKET:
		try:
			ticket = _ticket(row.target_name, lock=True)
		except Exception as exc:
			if _busy(exc):
				raise InProgress("target_busy") from None
			raise
	_checkpoint("execute_locked")
	owned = row is not None and row.principal_id == user
	events = ACTION_EVENTS.get(row.action, ()) if owned else ()

	def execute(op: Any) -> journal.DomainResult:
		# Locks are held and nothing is consumed yet: re-read the requester's roles (C-prime: the requester is
		# the restricted own-team supervisor; a role change during the lock wait must be seen).
		require_requester_now(user)
		if not owned or not _same(
			approval_hash(row.name, row.action_hash or "", approval_id), row.approval_token_hash
		):
			raise NotFound("proposal_not_found")  # missing, other requester, wrong approval: identical
		if row.status == "executed":
			raise PolicyRefused("approval_consumed")
		if row.status != "approved":
			raise PolicyRefused("proposal_not_approved")
		if not row.approval_expires_at or _now() >= get_datetime(row.approval_expires_at):
			raise PolicyRefused("approval_expired")
		if not _same(_row_action_hash(row), row.action_hash):
			raise PolicyRefused("action_hash_mismatch")
		if row.approved_by == user or not _approver_authorized(row.approved_by, row.action):
			raise PolicyRefused("approver_not_authorized")
		if not approver_session_alive(row.approved_by, row.approver_session_hash):
			raise PolicyRefused("approval_revoked")  # OC-9
		if not _in_requester_scope(user, ticket):
			raise NotFound("target_not_found")
		# The approver's native write on the target, as at approval: a team/permission change since then revokes it.
		if not _approver_can_write_target(row.approved_by, row.target_name):
			raise PolicyRefused("approver_not_authorized")
		_require_current_target(row, ticket)
		args = json.loads(row.args_json or "{}")
		_check_action(row.action, args, ticket, user)
		_update_proposal(
			row.name, {"status": "executed", "consumed_at": now_datetime(), "execute_operation": op.name}
		)
		data, diff = _perform(row, args, user)
		data["action_log_id"] = _log_consumption(row, op, user)
		return journal.DomainResult(
			data=data, target_doctype=TICKET, target_name=row.target_name, allowed_diff=diff
		)

	return journal.run_keyed(
		kind=KIND_EXECUTE,
		payload={"proposal_id": proposal_id, "approval_id": approval_id},
		target=(PROPOSAL, proposal_id),
		execute=execute,
		events=events,
		recheck=lambda: _recheck_execute_replay(user, proposal_id),
	)


def _perform(row: Any, args: dict[str, Any], requester: str) -> tuple[dict[str, Any], dict[str, Any]]:
	"""The native change, inside the request transaction, with the outbound backstop."""
	queued = frappe.db.count("Email Queue")
	data: dict[str, Any] = {"proposal_id": row.name, "action": row.action, "ticket_id": row.target_name}
	if row.action == "reassign_ticket":
		previous = _reassign(row.target_name, args["assignee"], requester, row.name)
		data["assignee"] = args["assignee"]
		diff: dict[str, Any] = {"assignees": [previous, [args["assignee"]]]}
	else:
		diff = {"callback": [None, "requested"]}
	if frappe.db.count("Email Queue") != queued:
		raise PolicyRefused("outbound_message_blocked")  # rolls back everything (no outbound, K3)
	data["version"] = _version(frappe.db.get_value(TICKET, row.target_name, "modified"))
	data["status"] = "executed"
	return data, diff


def _reassign(ticket: str, assignee: str, requester: str, proposal: str) -> list[str]:
	"""Frappe's assignment, without notification: the ``ToDo`` writes of ``assign_to.set_status`` (cancel,
	``frappe/desk/form/assign_to.py:228-247``) and ``assign_to._add`` (insert, ``:101-114``) minus
	``notify_assignment`` (``:141-148``, ``:249``; it enqueues a Notification Log job that can e-mail,
	``notification_log.py:131-160, 60-63``) and sharing/following (``:116-138``). ``ToDo.on_update``
	rewrites ``HD Ticket._assign`` and adds the Assigned / Assignment Completed comments
	(``frappe/desk/doctype/todo/todo.py:40-72, 88-120``; ``update_modified=False``), so the ticket's
	``modified`` is bumped here to give the reassignment a new version."""
	previous = []
	# ticket_guard._guard_todo refuses a restricted Nod principal's ToDo writes; this approved, server-side
	# path sets the sanctioned flag for its own writes only (no request input can set it).
	with ticket_guard.ai_assignment_write():
		for todo in _open_assignees(ticket):
			previous.append(todo.allocated_to)
			doc = frappe.get_doc("ToDo", todo.name)
			doc.status = "Cancelled"
			doc.save(ignore_permissions=True)
		frappe.get_doc(
			{
				"doctype": "ToDo",
				"allocated_to": assignee,
				"reference_type": TICKET,
				"reference_name": ticket,
				"description": f"Assigned by approved management proposal {proposal}",
				"priority": "Medium",
				"status": "Open",
				"date": nowdate(),
				"assigned_by": requester,
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value(
			TICKET, ticket, {"modified": now_datetime(), "modified_by": requester}, update_modified=False
		)
	return previous


def _log_consumption(row: Any, op: Any, requester: str) -> str:
	"""The approval-consumption audit row (names requester and approver; returned as ``action_log_id``)."""
	req = boundary.current_request()
	doc = frappe.get_doc(
		{
			"doctype": "AI Action Log",
			"actor": requester,
			"actor_type": boundary.actor_type_for(requester),
			"role": req.role if req else "",
			"action": "management.approval_consumed",
			"target_doctype": row.target_doctype,
			"target_name": row.target_name,
			"operation": op.name,
			"approval": row.name,
			"policy_version": boundary.POLICY_VERSION,
			"reason": row.action,
			"result_code": "approval_consumed",
			"outcome": "success",
			"correlation_id": req.correlation_id if req else None,
			"timestamp": now_datetime(),
			"details": json.dumps(
				{
					"proposal": row.name,
					"action": row.action,
					"requested_by": row.principal_id,
					"approved_by": row.approved_by,
					"approved_at": str(row.approved_at),
				},
				sort_keys=True,
			),
		}
	)
	with trusted_write():
		doc.insert(ignore_permissions=True)
	return str(doc.name)


# --- lapse sweep (scheduler) --------------------------------------------------------------------------------


def lapse_reason(row: Any, now: Any) -> tuple[str, str] | None:
	"""(new status, reason) for a proposal that can no longer be decided or executed, else ``None``."""
	if row.status == "proposed" and (not row.expires_at or now >= get_datetime(row.expires_at)):
		return "expired", "proposal_expired"
	if row.status == "approved":
		if not row.approval_expires_at or now >= get_datetime(row.approval_expires_at):
			return "expired", "approval_expired"
		if not _approver_authorized(row.approved_by, row.action) or not _approver_can_write_target(
			row.approved_by, row.target_name
		):
			return "revoked", "approver_not_authorized"
		if not approver_session_alive(row.approved_by, row.approver_session_hash):
			return "revoked", "approval_revoked"
	return None


def sweep_proposals() -> list[str]:
	"""Mark lapsed proposals ``expired``/``revoked`` and audit each transition (hourly scheduler job).

	Display/bookkeeping only: execution re-checks every condition itself, so an approval is unusable from
	the moment it lapses, sweep or not. One transaction per proposal, under its row lock."""
	changed: list[str] = []
	names = frappe.get_all(PROPOSAL, filters={"status": ["in", ["proposed", "approved"]]}, pluck="name")
	for name in names:
		frappe.db.rollback()
		try:
			row = _lock_proposal(name)
			lapse = lapse_reason(row, _now()) if row else None
			if lapse is None:
				frappe.db.rollback()
				continue
			status, reason = lapse
			_update_proposal(name, {"status": status})
			boundary.log_action(
				action="management.proposal_lapsed",
				result_code=status,
				outcome="success",
				reason=reason,
				target_doctype=PROPOSAL,
				target_name=name,
				details={"requested_by": row.principal_id, "approved_by": row.approved_by},
			)
			frappe.db.commit()
			changed.append(name)
		except Exception as exc:
			frappe.db.rollback()
			frappe.logger("ai_call_center.management", allow_site=True).error(
				f"proposal sweep failed\n{boundary.sanitized_traceback(exc)}"
			)
	return changed


# --- operator action: expire approved-but-unexecuted proposals before a migration ------------------------


EXPIRED_BEFORE_MIGRATE = "expired_before_migrate"


def expire_approved_before_migrate(confirm: bool = False) -> dict[str, Any]:
	"""Expire every ``approved``, not yet executed proposal, ahead of a ``bench migrate`` (owner decision 13).

	Operator action, run only from the CLI as Administrator (not whitelisted, so no HTTP route reaches it)::

	    bench --site <site> execute ai_call_center.management.expire_approved_before_migrate
	    bench --site <site> execute ai_call_center.management.expire_approved_before_migrate --kwargs "{'confirm': True}"

	Default is a dry run: it lists the proposals that would expire and changes nothing. With ``confirm`` exactly
	``True`` each one moves to ``expired`` (the same status ``sweep_proposals`` sets for a lapsed approval), one
	transaction per proposal under its row lock, and writes one ``management.proposal_lapsed`` ``AI Action Log``
	row with reason ``expired_before_migrate``. Nothing is deleted or executed; ``executed``, ``rejected``,
	``revoked``, ``expired`` and ``proposed`` rows are never touched. Returns proposal names only."""
	if frappe.session.user != "Administrator":
		raise frappe.PermissionError(
			"expire_approved_before_migrate runs only as Administrator (bench execute)"
		)
	names = frappe.get_all(
		PROPOSAL,
		filters={"status": "approved", "consumed_at": ["is", "not set"]},
		pluck="name",
		order_by="name",
	)
	result: dict[str, Any] = {"dry_run": confirm is not True, "approved": names, "expired": [], "failed": []}
	if confirm is not True:
		return result
	for name in names:
		frappe.db.rollback()
		try:
			row = _lock_proposal(name)
			if row is None or row.status != "approved":
				frappe.db.rollback()  # changed since the listing (e.g. executed): leave it alone
				continue
			_update_proposal(name, {"status": "expired"})
			boundary.log_action(
				action="management.proposal_lapsed",
				result_code="expired",
				outcome="success",
				reason=EXPIRED_BEFORE_MIGRATE,
				target_doctype=PROPOSAL,
				target_name=name,
				details={"requested_by": row.principal_id, "approved_by": row.approved_by},
			)
			frappe.db.commit()
			result["expired"].append(name)
		except Exception as exc:
			frappe.db.rollback()
			frappe.logger("ai_call_center.management", allow_site=True).error(
				f"expire before migrate failed\n{boundary.sanitized_traceback(exc)}"
			)
			result["failed"].append(name)
	return result

# --- I6b: approvals across the Frappe v16.65 session-ID hash migration (council D1, Sol) ---------------------


def drain_outstanding_approvals() -> list[str]:
	"""I6b: expire every outstanding ``approved`` proposal so no approval bound to a pre-migration session binding
	survives the SID hash change. Bench-callable (``bench --site <site> execute
	ai_call_center.management.drain_outstanding_approvals``) and run by the ``before_migrate`` hook. One locked
	transaction per proposal, one ``management.approval_drained`` audit row each. Idempotent: a second run finds no
	``approved`` rows. ``proposed`` rows (no approval yet) are not touched. Returns the drained names, sorted.

	Runs against the pre-migrate schema: ``AI Action Log`` is written with the new code's meta, which is safe only
	while that doctype is unchanged since the old release; a future column addition would make every drain row fail
	into the fail-closed path (logged, row stays ``approved``)."""
	# Commit once, never roll back the whole transaction, and do it BEFORE the candidate read. Frappe runs
	# before_migrate inside ``@atomic pre_schema_updates``, after ``sync_module_defs`` has inserted Module Def rows (and
	# others) it has not committed yet; a full ROLLBACK here would discard them and abort the migrate. ``@atomic``
	# commits that work anyway, so committing it first changes nothing. The commit also ends the REPEATABLE READ
	# snapshot the pre-schema work opened: without it the candidate read sees only approvals committed before that
	# snapshot and misses one a live web worker committed since (it would survive the drain until a second run). After
	# this the per-row rollbacks can only undo that row's own uncommitted writes (one failing proposal never undoes
	# another's expiry).
	frappe.db.commit()
	if not frappe.db.exists("DocType", PROPOSAL):
		return []
	candidates = drainable_approvals(
		frappe.get_all(PROPOSAL, filters={"status": APPROVED_STATUS}, fields=["name", "status"])
	)
	drained: list[str] = []
	for name in candidates:
		try:
			row = _lock_proposal(name)
			if row is None or row.status != APPROVED_STATUS:
				frappe.db.rollback()  # changed or consumed since the read: nothing to expire
				continue
			# A targeted column write, not a full save: this runs before migrate, so the document's new meta may
			# name columns the current schema does not have yet.
			frappe.db.set_value(PROPOSAL, name, {"status": EXPIRED_STATUS}, update_modified=False)
			boundary.log_action(
				action="management.approval_drained",
				result_code=EXPIRED_STATUS,
				outcome="success",
				reason=DRAIN_REASON,
				target_doctype=PROPOSAL,
				target_name=name,
				details={"approved_by": row.approved_by},
			)
			frappe.db.commit()
			drained.append(name)
		except Exception as exc:
			frappe.db.rollback()
			frappe.logger("ai_call_center.management", allow_site=True).error(
				f"approval drain failed\n{boundary.sanitized_traceback(exc)}"
			)
	return sorted(drained)


def before_migrate_drain_approvals() -> None:
	"""``before_migrate`` hook: the drain runs before any schema or patch change, so an approval issued on the old
	binding is gone before the new session hash exists. A proposal whose per-row expiry fails (logged) stays
	``approved``: across a session-hash change its binding no longer matches and ``approver_session_alive`` refuses it;
	otherwise its 5-minute TTL governs. A failure to read the proposal table at all stops the migrate."""
	drain_outstanding_approvals()
