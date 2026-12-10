"""Browser human handoff, server side (HANDOFF-01; docs/12 §1.10).

A staff user who decides to take a call asks the server for a HANDOFF GRANT bound to (AI session,
ticket, that staff user); the trusted runtime (the LiveKit agent worker, which alone holds LiveKit
credentials) validates the grant when the staff user presents it and completes it once that human is
actually in the room. ``handoff.complete`` is the ONLY path that sets ``HD Ticket.ai_handoff_status`` to
``transferred``. The server never talks to LiveKit.

Lifecycle of one ``AI Handoff Grant`` row (the pattern of ``confirmations.py``, no new crypto):

1. :func:`issue` - the staff user (``frappe.session.user``) gets a random 256-bit token, returned once;
   only ``sha256(token)`` is stored. Earlier pending grants of the same staff user and ticket are revoked;
   issuance is serialized per session and ticket (locks taken session -> grants -> ticket, the order of
   ``complete`` and ``end_session``) so two concurrent requests can never leave two usable grants.
2. :func:`check` - run by ``handoff.validate`` (non-consuming) and ``handoff.complete``: the grant must
   belong to the bound session, be pending and unexpired; the ticket must still have a pending handoff
   requested in that session; the staff user must be authorized NOW (fresh role reads).
3. :func:`consume` - single use, under a row lock, inside the keyed ``handoff.complete`` operation.

:func:`revoke_for_session` kills every pending grant of a session (session end, handoff completed).
Expiry is always enforced from ``expires_at`` at use time; no status is written for it.
"""

from __future__ import annotations

import hashlib
import secrets
from typing import Any

import frappe
from frappe.model.document import Document
from frappe.utils import add_to_date, get_datetime, now_datetime

from ai_call_center import boundary, journal, sessions
from ai_call_center.api.ticket import CLOSED_CATEGORY
from ai_call_center.boundary import InProgress, NotFound, PolicyRefused, trusted_write

DOCTYPE = "AI Handoff Grant"
TICKET = "HD Ticket"
STAFF_ROLES = ("Agent", "Agent Manager")  # the Helpdesk staff roles that natively handle tickets
LIVE_TRANSFER_TYPES = ("warm_transfer",)  # the only ticket.escalate request type that may be joined (owner, 2026-12-02)
PENDING_HANDOFF = ("requested", "queued")  # ticket.escalate's statuses (docs/12 §3 "KB-TKT tickets")
TRANSFERRED = "transferred"  # set only by handoff.complete
ESCALATE_KIND = "ticket.escalate"
GRANT_TTL_MINUTES = 5  # as confirmation tokens (docs/12 §2)
TOKEN_BYTES = 32  # 256 bits
TOKEN_MAX = 256
LOCKED = "handoff_locked"

# Refusal reasons (AI Action Log ``reason``; the response carries only the envelope code).
GRANT_NOT_FOUND = "grant_not_found"  # unknown/malformed token or a grant of another session: one reason
GRANT_CONSUMED = "grant_consumed"
GRANT_REVOKED = "grant_revoked"
GRANT_EXPIRED = "grant_expired"
NO_PENDING_HANDOFF = "no_pending_handoff"
NOT_LIVE_TRANSFER = "handoff_not_live_transfer"  # callback, message and transfer_simulated never authorize a join
ALREADY_TRANSFERRED = "handoff_already_transferred"
STAFF_NOT_AUTHORIZED = "staff_not_authorized"
PARTICIPANT_MISMATCH = "participant_mismatch"
TOKEN_IN_QUERY = "secret_in_query_string"  # audited reason of boundary ``body_only`` fields (the token)


def token_hash(handoff_token: str) -> str:
	"""The only stored form of a handoff token (256 random bits: no salt or pepper needed)."""
	return hashlib.sha256(handoff_token.encode("utf-8")).hexdigest()


# --- who may take a call --------------------------------------------------------------------------


def staff_refusal(user: str, *, fresh: bool) -> str | None:
	"""Why ``user`` may not take calls at all (a reason code), or ``None``.

	Derived from the existing HD Ticket permission model, never from a request field: an enabled,
	authenticated Helpdesk agent (``helpdesk.utils.is_agent``: active ``HD Agent``, else the ``Agent`` /
	``Agent Manager`` role) that holds one of those roles; never an AI principal (``AI Receptionist``),
	the trusted runtime or ``Administrator``. ``fresh`` reads the user's state with locking reads
	(current, not cached: completion).

	Restricted Nod principals (``nod_access.is_restricted_nod_principal``: ``AI Team Supervisor`` and no
	role that reads permission level 9) need no dedicated check here: such a principal holds no
	``STAFF_ROLES`` role (``Agent`` / ``Agent Manager``), so the role gate below refuses it before
	``is_agent`` is consulted, even when an active ``HD Agent`` record would make ``is_agent`` true. Native
	ticket write is denied to it as a second barrier (``ticket_has_permission``, NOD-02b)."""
	if not user or user in ("Guest", "Administrator"):
		return STAFF_NOT_AUTHORIZED
	enabled, roles = boundary._user_state(user, fresh)
	if not enabled:
		return STAFF_NOT_AUTHORIZED
	if roles & boundary.AI_ROLES:  # all three AI roles (not contact_guard.AI_ROLES, which omits AI Automation)
		return STAFF_NOT_AUTHORIZED
	if not roles & set(STAFF_ROLES):
		return STAFF_NOT_AUTHORIZED
	from helpdesk.utils import is_agent

	if not is_agent(user):
		return STAFF_NOT_AUTHORIZED
	return None


def ticket_permitted(user: str, ticket: str) -> bool:
	"""Whether ``user`` natively has WRITE permission on this ticket (``frappe.has_permission`` runs
	Helpdesk's own ticket hook, e.g. team restriction, and our guard hook; shares and User Permissions
	apply). A missing ticket is simply not permitted."""
	return bool(frappe.db.exists(TICKET, ticket)) and bool(
		frappe.has_permission(TICKET, "write", doc=ticket, user=user)
	)


# --- the pending handoff of a ticket --------------------------------------------------------------


def pending_handoff(ticket: str, *, lock: bool = False) -> tuple[str, str, str] | None:
	"""``(session_id, escalation operation, request type)`` when ``ticket`` has a pending handoff, else ``None``.

	Pending = ``ai_handoff_status`` is ``requested``/``queued`` on a ticket that is not Resolved/Closed and
	the latest committed ``ticket.escalate`` operation that targets it was made in a real AI session (that
	session is the call to join). ``lock`` takes the ticket row ``FOR UPDATE`` (completion)."""
	rows = frappe.db.sql(
		f"""SELECT ai_handoff_status, ai_handoff_type, status_category FROM `tabHD Ticket` WHERE name = %s
		{"FOR UPDATE" if lock else ""}""",
		(ticket,),
		as_dict=True,
	)
	if not rows or rows[0].ai_handoff_status not in PENDING_HANDOFF:
		return None
	if rows[0].status_category == CLOSED_CATEGORY:
		return None
	ops = frappe.get_all(
		"AI Operation",
		filters={
			"kind": ESCALATE_KIND,
			"status": "committed",
			"target_doctype": TICKET,
			"target_name": ticket,
		},
		fields=["name", "session_id"],
		order_by="creation desc, name desc",
		limit_page_length=1,
	)
	if not ops or not ops[0].session_id or ops[0].session_id == journal.NO_SESSION:
		return None
	return str(ops[0].session_id), str(ops[0].name), str(rows[0].ai_handoff_type or "")


# --- grants ---------------------------------------------------------------------------------------


def _save(doc: Document) -> Document:
	with trusted_write():
		doc.save(ignore_permissions=True)
	return doc


def _locked_get(name: str) -> Document:
	"""A grant row locked for the rest of the transaction; a lock-wait timeout, deadlock or MariaDB
	snapshot-isolation conflict (error 1020, raised as ``QueryDeadlockError``) is a retryable 409."""
	try:
		return frappe.get_doc(DOCTYPE, name, for_update=True)
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
		raise InProgress(LOCKED) from None


def _revoke(doc: Document, reason: str) -> None:
	doc.status = "revoked"
	doc.revoked_at = now_datetime()
	doc.revoke_reason = reason
	_save(doc)


def _lock_row(sql: str, name: str) -> list[Any]:
	"""A locking read; a lock-wait timeout, deadlock or snapshot conflict is a retryable 409."""
	try:
		return frappe.db.sql(sql, (name,), as_dict=True)
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
		raise InProgress(LOCKED) from None


def issue(*, session_id: str, ticket: str, escalation_operation: str) -> tuple[Document, str]:
	"""A pending grant for the CURRENT user (the staff user), session and ticket, plus the raw token
	(returned once, never stored). Earlier pending grants of this user for this ticket are revoked
	("a new request replaces the old one", docs/12 §1.10).

	Issuance is serialized so that two concurrent requests for the same ticket cannot both insert a grant.
	Lock order: AI Session -> AI Handoff Grant -> HD Ticket, the order ``complete`` (session bound by the
	boundary, then the grant, then the ticket in :func:`check`) and ``end_session`` (session, then its
	grants) already use; ``complete`` also locks the session's remaining grants after the ticket, which cannot
	meet an issuer because both take the session row first, so the session lock serializes them (docs/12
	section 1.10). The ticket is locked LAST, never
	first: an issuer holding the ticket while waiting for a grant that ``complete`` holds (while
	``complete`` waits for that ticket) would be a lock inversion. The session lock alone serializes every
	issuer of one call; the ticket lock then re-reads the pending handoff authoritatively (it may have
	been completed, closed or replaced since the caller's unlocked read) before the grant is written.
	A fresh transaction first, so that the session lock is the first statement and every later read sees
	what a concurrent issuer committed (MariaDB ``innodb_snapshot_isolation``; see ``journal.py``)."""
	user = frappe.session.user
	frappe.db.rollback()  # nothing has been written in this request yet
	if not _lock_row("SELECT name FROM `tabAI Session` WHERE name = %s FOR UPDATE", session_id):
		raise NotFound("session_not_active")
	if not sessions.session_is_active(session_id):
		raise NotFound("session_not_active")
	for name in frappe.get_all(
		DOCTYPE, filters={"staff_user": user, "ticket": ticket, "status": "pending"}, pluck="name"
	):
		doc = _locked_get(name)
		if doc.status == "pending":
			_revoke(doc, "superseded")
	try:
		pending = pending_handoff(ticket, lock=True)  # the ticket row lock, last
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
		raise InProgress(LOCKED) from None
	if pending is None or pending[:2] != (session_id, escalation_operation):
		raise NotFound(NO_PENDING_HANDOFF)  # completed, closed or replaced since the unlocked read
	if pending[2] not in LIVE_TRANSFER_TYPES:
		raise PolicyRefused(NOT_LIVE_TRANSFER)
	handoff_token = secrets.token_urlsafe(TOKEN_BYTES)
	doc = frappe.get_doc(
		{
			"doctype": DOCTYPE,
			"session": session_id,
			"ticket": ticket,
			"escalation_operation": escalation_operation,
			"token_hash": token_hash(handoff_token),
			"expires_at": add_to_date(now_datetime(), minutes=GRANT_TTL_MINUTES),
		}
	)
	with trusted_write():
		doc.insert(ignore_permissions=True)
	sessions.stamp_once(session_id, "handoff_attempted_at", sessions.utcnow())  # I4b: a join was attempted
	return doc, handoff_token


def find(handoff_token: Any, *, lock: bool = False) -> Document | None:
	"""The grant for this token, or ``None`` (malformed and unknown tokens are indistinguishable)."""
	if not isinstance(handoff_token, str) or not handoff_token or len(handoff_token) > TOKEN_MAX:
		return None
	name = frappe.db.get_value(DOCTYPE, {"token_hash": token_hash(handoff_token)}, "name")
	if not name:
		return None
	return _locked_get(str(name)) if lock else frappe.get_doc(DOCTYPE, name)


def check(grant: Document | None, session_id: str, *, lock_ticket: bool = False) -> None:
	"""Refuse unless ``grant`` is usable NOW by the runtime bound to ``session_id`` (validate and
	complete): same session, pending, unexpired, the ticket's handoff still pending in that session and
	of a live-transfer type, and the staff user still authorized (fresh reads). Nothing is written."""
	if grant is None or grant.session != session_id:
		raise PolicyRefused(GRANT_NOT_FOUND)  # another session's grant looks like an unknown one
	if grant.status == "consumed":
		raise PolicyRefused(GRANT_CONSUMED)
	if grant.status == "revoked":
		raise PolicyRefused(GRANT_REVOKED)
	if not grant.expires_at or get_datetime(grant.expires_at) <= now_datetime():
		raise PolicyRefused(GRANT_EXPIRED)
	pending = pending_handoff(grant.ticket, lock=lock_ticket)
	if pending is None:
		status = frappe.db.get_value(TICKET, grant.ticket, "ai_handoff_status")
		raise PolicyRefused(ALREADY_TRANSFERRED if status == TRANSFERRED else NO_PENDING_HANDOFF)
	if pending[0] != session_id:
		raise PolicyRefused(NO_PENDING_HANDOFF)  # the ticket's handoff now belongs to another call
	if pending[2] not in LIVE_TRANSFER_TYPES:
		raise PolicyRefused(NOT_LIVE_TRANSFER)  # e.g. a later callback request replaced the transfer request
	if staff_refusal(grant.staff_user, fresh=True) or not ticket_permitted(grant.staff_user, grant.ticket):
		raise PolicyRefused(STAFF_NOT_AUTHORIZED)


def consume(grant: Document, *, operation: str, participant: str) -> Document:
	"""Mark the (locked, checked) grant consumed by ``operation``."""
	grant.status = "consumed"
	grant.consumed_at = now_datetime()
	grant.consumed_by_operation = operation
	grant.participant = participant
	return _save(grant)


def revoke_for_session(session_id: str, *, reason: str) -> int:
	"""Revoke every pending grant of a session (session end, handoff completed). Returns the count."""
	revoked = 0
	for name in frappe.get_all(DOCTYPE, filters={"session": session_id, "status": "pending"}, pluck="name"):
		doc = _locked_get(name)
		if doc.status != "pending":
			continue  # consumed or revoked concurrently: terminal, left as is
		_revoke(doc, reason[:140])
		revoked += 1
	return revoked


def pending_grants(session_id: str) -> list[Document]:
	"""Pending, unexpired grants of a session, oldest first (``handoff.list_pending``)."""
	now = now_datetime()
	return [
		frappe.get_doc(DOCTYPE, row.name)
		for row in frappe.get_all(
			DOCTYPE,
			filters={"session": session_id, "status": "pending", "expires_at": [">", now]},
			fields=["name"],
			order_by="creation asc, name asc",
		)
	]


def display_name(user: str) -> str:
	return str(frappe.db.get_value("User", user, "full_name") or user)
