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
from urllib.parse import quote, urlsplit

import frappe
from frappe.model.document import Document
from frappe.utils import add_to_date, get_datetime, get_url, now_datetime

from ai_call_center import boundary, journal, nod_mcp, sessions
from ai_call_center.api.ticket import CLOSED_CATEGORY
from ai_call_center.boundary import Conflict, InProgress, NotFound, PolicyRefused, trusted_write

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
CLAIMED_BY_OTHER = "handoff_already_claimed"  # another staff user holds a live grant for this ticket

# Realtime escalation notice (P2, staff join widget). ACC-namespaced: never Telephony's ``exotel_call``.
CALL_ESCALATION_EVENT = "acc_call_escalation"
CALL_STATE_EVENT = "acc_call_state"  # notifications.md §5: a content-free doc-room ping to an open ticket form
HANDOFF_ENABLED_CONF = "ai_call_center_handoff_enabled"  # site config: the browser handoff is on
HANDOFF_ENDPOINT_CONF = "ai_call_center_handoff_endpoint"  # worker room-token endpoint (http(s), private)
LIVEKIT_URL_CONF = "ai_call_center_livekit_url"  # the LiveKit server URL the join page connects to (wss)
NOTICE_TEXT = "A caller is waiting for a human. Open the ticket to join the call."  # fixed, caller-independent


class HandoffClaimed(Conflict):
	"""The ticket's call is already claimed by another staff user's live grant (HTTP 409, audited)."""

	code = "handoff_claimed"
	outcome = "conflict"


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
	# The claim: one live grant per call. Runs under the session lock (serialized with every other
	# issuer of this call), so exactly one staff user can hold a grant; a second one is refused (409).
	if _live_grant_of_other_user(user, session_id):
		raise HandoffClaimed(CLAIMED_BY_OTHER)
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


# --- one claim per call; release; realtime escalation notice; join page view ----------------------


def _live_grant_of_other_user(user: str, session_id: str) -> bool:
	"""Whether another staff user holds a pending, unexpired grant for THIS CALL (``session_id``), on ANY of its
	tickets: the claim is one live grant per call (docs/12 section 1.10), so a second ticket escalated by the
	same call cannot give a second staff user a second grant into the same room. A grant of an EARLIER call on a
	reused ticket has another session and is unusable (:func:`check` binds a grant to its session), so it does
	not block the new call. Read under the session lock taken by :func:`issue` (every issuer of one call is
	serialized there), so the answer is current."""
	return bool(
		frappe.db.exists(
			DOCTYPE,
			{
				"session": session_id,
				"status": "pending",
				"staff_user": ["!=", user],
				"expires_at": [">", now_datetime()],
			},
		)
	)


def release(ticket: str, grant_id: str) -> int:
	"""Revoke the ONE pending grant ``grant_id`` of the CALLING staff user for ``ticket`` (they left or declined
	before the human was admitted), so another eligible staff user can claim the call. Bound to the grant a
	browser tab holds, never to the user and ticket: a late cleanup from one tab cannot revoke the newer grant
	the same user holds in another tab (that grant has a different id). A grant that is already superseded,
	released, expired-and-revoked, consumed or another user's is a no-op (returns 0). Never touches the AI,
	the ticket or another user's grant. Returns the number revoked (``handoff.release``)."""
	user = frappe.session.user
	frappe.db.rollback()  # nothing has been written in this request yet
	pending = pending_handoff(ticket)
	if pending is None:
		return 0  # no pending handoff: nothing of this user's can be live on it
	session_id = pending[0]
	frappe.db.rollback()  # the session lock is the first statement of a fresh transaction, as in issue()
	if not _lock_row("SELECT name FROM `tabAI Session` WHERE name = %s FOR UPDATE", session_id):
		raise NotFound("session_not_active")
	try:
		rows = frappe.db.sql(
			f"""SELECT name FROM `tab{DOCTYPE}` WHERE name = %s AND ticket = %s AND staff_user = %s
			AND status = 'pending' AND session = %s FOR UPDATE""",
			(grant_id, ticket, user, session_id),
			as_dict=True,
		)
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
		raise InProgress(LOCKED) from None
	revoked = 0
	for row in rows:
		doc = _locked_get(str(row.name))
		if doc.status == "pending":
			_revoke(doc, "released")
			revoked += 1
	return revoked


def escalation_recipients(ticket: str) -> list[str]:
	"""The staff users who may see a pending call on ``ticket``: members of the ticket's team (``HD Team
	Member``, Front Desk for every AI ticket, Council C1) who pass the SAME gates as ``handoff.request_grant``
	(staff role, active Helpdesk agent, native write on the ticket) and who have Desk notifications enabled
	(notifications.md §1: a user with notifications switched off is told nothing, so is not counted).
	Sorted; never the AI principals."""
	from frappe.desk.doctype.notification_settings.notification_settings import is_notifications_enabled

	team = frappe.db.get_value(TICKET, ticket, "agent_group")
	if not team:
		return []
	members = sorted(
		{
			str(user)
			for user in frappe.get_all("HD Team Member", filters={"parent": team}, pluck="user")
			if user
		}
	)
	return [
		user
		for user in members
		if staff_refusal(user, fresh=False) is None
		and ticket_permitted(user, ticket)
		and is_notifications_enabled(user)
	]


def join_url(ticket: str) -> str:
	"""The Desk form of ``ticket``, as a relative path with no host (desk-methods.md §2): where a Notification Log
	row links and where the staff member joins the call."""
	return f"/app/hd-ticket/{quote(ticket, safe='')}"


# --- escalation notifications (notifications.md §2-§4) --------------------------------------------

NOTIFICATION_LOG = "Notification Log"
ALERT_TYPE = "Alert"  # built-in type; Frappe's notification_skip_email_types lists it, so it is never e-mailed
NOTIFY_SUBJECT = "Caller waiting on ticket {ticket}: join the call"  # fixed text: no caller data
UNANSWERED_SUBJECT = {
	"unanswered": "Missed call on ticket {ticket}: the caller was returned to the AI receptionist",
	"guest_left": "Missed call on ticket {ticket}: the caller hung up",
}
STATUS_WAITING, STATUS_UNANSWERED, STATUS_ANSWERED = "waiting", "unanswered", "answered"


def escalation_key(session_id: str, operation: str) -> str:
	"""The dedupe key of one escalation (one row per call, escalation and recipient): stored in
	``email_header``, because Frappe ignores a preset name for Notification Log."""
	return f"acc-call:{session_id}:{operation}"


def latest_escalation(ticket: str) -> tuple[str, str] | None:
	"""``(session_id, operation)`` of the latest committed ``ticket.escalate`` that targets ``ticket``: the
	escalation a call notice, a re-notice or an unanswered state is bound to (notifications.md §4)."""
	rows = frappe.get_all(
		"AI Operation",
		filters={"kind": "ticket.escalate", "target_doctype": TICKET, "target_name": ticket, "status": "committed"},
		fields=["name", "session_id"],
		order_by="creation desc, name desc",
		limit=1,
	)
	if not rows:
		return None
	return str(rows[0].session_id), str(rows[0].name)


def escalation_number(session_id: str, ticket: str) -> int:
	"""How many COMMITTED ``ticket.escalate`` operations this call has made against ``ticket`` (the realtime ``epoch``).
	A pending or failed operation is not an escalation yet."""
	return int(
		frappe.db.count(
			"AI Operation",
			{
				"kind": "ticket.escalate",
				"session_id": session_id,
				"target_name": ticket,
				"status": "committed",
			},
		)
	)


def lock_session(session_id: str) -> None:
	"""The AI Session row lock (notifications.md §2): every writer of one call's Notification Log rows takes it
	before it reads or inserts them, so two escalation paths cannot both insert the row of one recipient."""
	_lock_row("SELECT name FROM `tabAI Session` WHERE name = %s FOR UPDATE", session_id)


def escalation_logs(ticket: str, key: str) -> list[dict[str, Any]]:
	return frappe.get_all(
		NOTIFICATION_LOG,
		filters={"type": ALERT_TYPE, "source_name": ticket, "email_header": key},
		fields=["name", "for_user", "subject"],
	)


def publish_call_state(ticket: str, epoch: int) -> None:
	"""notifications.md §5: one content-free ping to the ticket's Desk form room, after commit, so an open form
	re-reads ``call_panel.join_view``. Only the ticket id and the epoch: no caller text."""
	frappe.realtime.publish_to_doc(TICKET, ticket, CALL_STATE_EVENT, {"epoch": epoch}, after_commit=True)


def publish_status(ticket: str, status: str, users: list[str], epoch: int) -> None:
	"""One ``acc_call_escalation`` realtime event per user, after commit, and the Desk form ping (waiting, answered,
	unanswered). Content-free apart from the ticket id, the status word and the epoch (no caller text, no link:
	the Notification Log row carries the link)."""
	payload = {"ticket_id": ticket, "status": status, "epoch": epoch}
	for user in users:
		frappe.publish_realtime(CALL_ESCALATION_EVENT, payload, user=user, after_commit=True)
	publish_call_state(ticket, epoch)


def insert_notice(user: str, ticket: str, key: str) -> None:
	# Inserted in the caller's transaction (so a rolled-back escalation notifies nobody). ``document_type`` and
	# ``document_name`` stay empty, so Helpdesk's notification_log before_insert hook never rewrites ``link``;
	# ``link`` is the relative Desk form path (:func:`join_url`).
	frappe.get_doc(
		{
			"doctype": NOTIFICATION_LOG,
			"type": ALERT_TYPE,
			"for_user": user,
			"from_user": frappe.session.user,
			"subject": NOTIFY_SUBJECT.format(ticket=ticket),
			"link": join_url(ticket),
			"document_type": "",
			"document_name": "",
			"source_doctype": TICKET,
			"source_name": ticket,
			"email_header": key,
			"read": 0,
		}
	).insert(ignore_permissions=True)


def notify_escalation(*, ticket: str, session_id: str | None = None, operation: str | None = None) -> list[str]:
	"""Notify the eligible Front Desk staff of a waiting call on ``ticket``: one Alert Notification Log row per
	recipient (deduplicated per escalation, notifications.md §2), then one realtime ``waiting`` event per
	recipient after commit. Only when the browser handoff is enabled in site config (as before S1-9). The
	rows are written in the escalation's transaction; the events only after it commits. NO caller free text
	(summary, name, number or e-mail) is sent or stored: masking cannot recognise a personal name.
	``session_id``/``operation`` default to the latest committed escalation of the ticket. Returns the recipients."""
	if not nod_mcp.flag_enabled(HANDOFF_ENABLED_CONF):
		return []
	if session_id is None or operation is None:
		latest = latest_escalation(ticket)
		if latest is None:
			return []
		session_id, operation = latest
	lock_session(session_id)  # notifications.md §2: the dedupe read and the inserts run under the call's row lock
	recipients = escalation_recipients(ticket)
	key = escalation_key(session_id, operation)
	notified = {row["for_user"] for row in escalation_logs(ticket, key)}  # dedupe: one row per recipient
	for user in recipients:
		if user not in notified:
			insert_notice(user, ticket, key)
	# Called from ``ticket.escalate`` before that operation commits: it is the next escalation, so it counts too.
	pending = frappe.db.get_value("AI Operation", operation, "status") == "pending"
	epoch = escalation_number(session_id, ticket) + (1 if pending else 0)
	publish_status(ticket, STATUS_WAITING, recipients, epoch)
	return recipients


def join_config() -> dict[str, str] | None:
	"""Non-secret join-page settings from site config, or ``None`` when either is missing or malformed.
	The endpoint must be an http(s) address (private or loopback in practice; the worker has no TLS) and
	the LiveKit URL must be ``wss://``."""
	endpoint = str(frappe.conf.get(HANDOFF_ENDPOINT_CONF) or "").strip()
	livekit = str(frappe.conf.get(LIVEKIT_URL_CONF) or "").strip()
	if not endpoint.startswith(("http://", "https://")) or not livekit.startswith("wss://"):
		return None
	return {"endpoint": endpoint, "livekit_url": livekit}


LIVEKIT_CLIENT_SRC = "https://cdn.jsdelivr.net/npm/livekit-client@2.24.1/dist/livekit-client.umd.js"


def _origin(url: str) -> str:
	parts = urlsplit(url)
	return f"{parts.scheme}://{parts.netloc}"


def join_csp(config: dict[str, str] | None) -> str:
	"""Content-Security-Policy for the join page: this site, the one pinned LiveKit client script, and
	connections only to this site, the worker endpoint and the LiveKit server (``wss://`` and its ``https://``
	validate/signal twin). No plugins, no foreign base, no form posts. The inline JSON state block is data
	(``type="application/json"``), not script, so ``script-src`` need not allow it."""
	connect = ["'self'"]
	if config:
		livekit = _origin(config["livekit_url"])
		connect += [_origin(config["endpoint"]), livekit, "https://" + livekit[len("wss://") :]]
	return "; ".join(
		[
			"default-src 'none'",
			f"script-src 'self' {LIVEKIT_CLIENT_SRC}",
			"style-src 'self' 'unsafe-inline'",
			"img-src 'self' data:",
			"media-src 'self' blob:",
			"worker-src 'self' blob:",
			"connect-src " + " ".join(connect),
			"object-src 'none'",
			"base-uri 'self'",
			"form-action 'none'",
		]
	)


def join_view(ticket: str) -> dict[str, Any] | None:
	"""What the join page shows for ``ticket``: read-only ticket context through the caller's OWN
	permissions (native ``read`` on the ticket and, for the customer, on ``HD Customer``). ``None`` for every
	case the caller may not see (not staff, not permitted, no pending call): one identical answer."""
	user = frappe.session.user
	if not user or user == "Guest" or staff_refusal(user, fresh=False) or not ticket_permitted(user, ticket):
		return None
	pending = pending_handoff(ticket)
	if pending is None or pending[2] not in LIVE_TRANSFER_TYPES:
		return None
	doc = frappe.get_doc(TICKET, ticket)
	doc.check_permission("read")
	customer = None
	if doc.get("customer") and frappe.has_permission("HD Customer", "read", doc=doc.customer, user=user):
		customer = frappe.db.get_value("HD Customer", doc.customer, "customer_name") or doc.customer
	return {
		"ticket_id": ticket,
		"subject": str(doc.subject or ""),
		"status": str(doc.status or ""),
		"priority": str(doc.priority or ""),
		"team": str(doc.agent_group or ""),
		"customer": str(customer or ""),
		"helpdesk_url": get_url(f"/helpdesk/tickets/{quote(ticket, safe='')}"),
		"display_name": display_name(user),
	}
