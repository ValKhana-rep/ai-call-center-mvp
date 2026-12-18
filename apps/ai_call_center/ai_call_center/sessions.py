"""Customer ``AI Session`` lifecycle and boundary binding (SEC-02b; docs/12 §1 "Customer sessions",
§1.5 "SEC-02b").

* Sessions are started by the separate trusted-runtime principal (role ``AI Trusted Runtime``), never by
  a conversational principal (a user holding ``AI Receptionist`` or the configured receptionist service
  user, even if it also holds the trusted-runtime role: ``boundary.authorize``), for the configured receptionist service user (site config
  ``ai_call_center_receptionist_user``, default the seeded ``ai-receptionist@example.test``) and the
  configured business (``AI Settings``); nothing in the request chooses either.
* The credential is ``<session name>.<secret>`` with a 256-bit ``secrets.token_urlsafe(32)`` secret. It is
  returned once (response field ``session_token``) and never stored: ``AI Session`` keeps only
  ``token_hash`` (HMAC-SHA256 keyed with ``AI Settings.pepper_secret`` over ``token_salt`` + secret) and
  ``token_salt``. It is accepted only in the request header ``X-AI-Session`` (never query or body).
* The boundary binds a presented session to the request (:func:`bind_request`) after role
  authorization: the session must belong to the calling principal (its service user, or the
  trusted-runtime principal that started it), be neither ended nor expired (idle or absolute) and match
  the current credential. The bound session is part of the journal identity and re-checked on every
  replay (:func:`session_recheck`).
* Every session timestamp is naive UTC from :func:`utcnow` (never Frappe's site-local ``now_datetime``)
  and is serialized with an explicit offset by :func:`iso_utc`; docs/12 §1.5 "Session time".
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import frappe
from frappe.model.document import Document
from frappe.utils import cint, get_datetime
from frappe.utils.password import get_decrypted_password

from ai_call_center import boundary
from ai_call_center.boundary import (
	AI_RECEPTIONIST,
	AIRequest,
	Conflict,
	PolicyRefused,
	SessionExpired,
	Unauthenticated,
	Unavailable,
	trusted_write,
)

SESSION_HEADER = boundary.SESSION_HEADER
SESSION_STATES = ("anonymous", "verified", "ended")
AI_TRUSTED_RUNTIME = "AI Trusted Runtime"
START_METHOD = "ai_call_center.api.session.start_session"
SESSION_DOCTYPE = "AI Session"
SETTINGS_DOCTYPE = "AI Settings"
RECEPTIONIST_CONFIG_KEY = "ai_call_center_receptionist_user"
DEFAULT_RECEPTIONIST = "ai-receptionist@example.test"
CHANNELS = ("browser", "simulated")
OUTCOMES = ("resolved_by_ai", "escalated", "unresolved", "abandoned", "unknown")
DEFAULT_IDLE_MINUTES = 15
DEFAULT_ABSOLUTE_MINUTES = 60
SECRET_BYTES = 32  # 256 bits
# <session name>.<secret>: Frappe hash names and token_urlsafe(32) (43 URL-safe base64 characters).
# One definition, shared with the boundary, which refuses to echo or audit a credential-shaped
# ``X-Correlation-ID`` (docs/12 §1.2 "Correlation ID").
CREDENTIAL_RE = boundary.CREDENTIAL_RE

# Binding modes for ``boundary.ai_method(session=...)``.
REQUIRED = "required"  # every caller presents a session bound to it
AI_REQUIRED = "ai_required"  # AI principals present one (anonymous allowed); staff present none (S6)
OPTIONAL = "optional"  # bound when presented (test-only journal probe)
MODES = frozenset({REQUIRED, AI_REQUIRED, OPTIONAL})


# --- time (UTC) -----------------------------------------------------------------------------------


def utcnow() -> datetime:
	"""The ONE clock of every ``AI Session`` timestamp: a naive UTC ``datetime`` (microseconds kept).

	Frappe's ``now_datetime()`` is naive SITE-LOCAL time (``frappe/utils/data.py:372-374``), which steps
	back an hour at a daylight-saving fall-back, so a duration added to it and a difference of two such
	values do not measure elapsed time (a 60-minute limit could read as active after 61+ minutes). Every
	session time write (``started_at``, ``last_activity_at``, ``expires_at``, ``ended_at``) and every
	comparison against them (expiry, idle, replay re-check, verification windows in later slices) uses
	this helper; the stored values are UTC (``AI Session`` field descriptions, docs/12 §1.5). Tests that
	move a session's clock use it too."""
	return datetime.now(UTC).replace(tzinfo=None)


def iso_utc(value: Any) -> str | None:
	"""RFC 3339 / ISO 8601 with an explicit ``+00:00`` offset for a stored (naive UTC) session time, in
	the response format docs/12 §2 prescribes (whole seconds, offset). Never read it as site-local."""
	if not value:
		return None
	moment = value if isinstance(value, datetime) else get_datetime(value)
	moment = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
	return moment.isoformat(timespec="seconds")


# --- configuration -------------------------------------------------------------------------------


def _pepper() -> bytes:
	pepper = get_decrypted_password(
		SETTINGS_DOCTYPE, SETTINGS_DOCTYPE, "pepper_secret", raise_exception=False
	)
	if not pepper:
		raise Unavailable("ai_settings_not_seeded")
	return str(pepper).encode("utf-8")


def _settings() -> Any:
	return frappe.db.get_singles_dict(SETTINGS_DOCTYPE)


def _minutes(settings: Any, field: str, default: int) -> int:
	return cint(settings.get(field)) or default


def configured_receptionist() -> str:
	"""The receptionist service user new sessions are bound to: server configuration, never input."""
	return str(frappe.conf.get(RECEPTIONIST_CONFIG_KEY) or DEFAULT_RECEPTIONIST)


# --- credential -----------------------------------------------------------------------------------


def hash_credential(credential: str, salt: str) -> str:
	"""Salted, peppered hash of a session credential's secret (the only form ever persisted)."""
	return hmac.new(_pepper(), f"{salt}:{credential}".encode(), hashlib.sha256).hexdigest()


def _new_secret() -> tuple[str, str, str]:
	"""(secret, salt, hash) for a fresh credential."""
	secret = secrets.token_urlsafe(SECRET_BYTES)
	salt = secrets.token_hex(16)
	return secret, salt, hash_credential(secret, salt)


def _parse(session_token: str | None) -> tuple[str, str] | None:
	if not isinstance(session_token, str) or len(session_token) > 200:
		return None
	match = CREDENTIAL_RE.fullmatch(session_token.strip())
	return (match.group(1), match.group(2)) if match else None


def _matches(row: Any, secret: str) -> bool:
	if not row.get("token_hash") or not row.get("token_salt"):
		return False
	return hmac.compare_digest(hash_credential(secret, row.get("token_salt")), row.get("token_hash"))


def _bound_to(row: Any, user: str, *, owner_only: bool = False) -> bool:
	"""A session belongs to its receptionist service user and to the trusted runtime that started it.
	``owner_only`` (the trusted-runtime-only lifecycle methods): the starting runtime alone."""
	allowed = (row.get("owner"),) if owner_only else (row.get("service_user"), row.get("owner"))
	return bool(user) and user != "Guest" and user in allowed


def _expiry_reason(row: Any, settings: Any, now: datetime) -> str | None:
	if row.get("state") == "ended":
		return "ai_session_ended"
	if row.get("expires_at") and now >= get_datetime(row.get("expires_at")):
		return "ai_session_expired"
	idle = timedelta(minutes=_minutes(settings, "session_idle_minutes", DEFAULT_IDLE_MINUTES))
	if row.get("last_activity_at") and now - get_datetime(row.get("last_activity_at")) >= idle:
		return "ai_session_idle"
	return None


# --- lifecycle --------------------------------------------------------------------------------------


def start_session(
	*, channel: str, external_session_ref: str, service_user: str | None = None
) -> tuple[Document, str]:
	"""Create an anonymous ``AI Session`` for the configured receptionist service user and business;
	return it with the raw credential (>= 256 bits), which is never stored. Requires the
	``AI Trusted Runtime`` role; the receptionist (conversational model) credentials are refused
	(owner decision C-09). The calling principal (the trusted runtime) becomes the session's ``owner``. An external session reference has at most one
	active session per service user (a second start under another key is a conflict)."""
	service_user = service_user or configured_receptionist()
	enabled = frappe.db.get_value("User", service_user, "enabled")
	if not enabled or AI_RECEPTIONIST not in frappe.get_roles(service_user):
		raise PolicyRefused("receptionist_not_configured")
	settings = _settings()
	now = utcnow()
	for row in frappe.get_all(
		SESSION_DOCTYPE,
		filters={
			"service_user": service_user,
			"external_session_ref": external_session_ref,
			"state": ["!=", "ended"],
		},
		fields=["name", "state", "expires_at", "last_activity_at"],
	):
		if _expiry_reason(row, settings, now) is None:
			raise Conflict("external_session_ref_active")
	secret, salt, token_hash = _new_secret()
	req = boundary.current_request()
	absolute = _minutes(settings, "session_absolute_minutes", DEFAULT_ABSOLUTE_MINUTES)
	doc = frappe.get_doc(
		{
			"doctype": SESSION_DOCTYPE,
			"service_user": service_user,
			"channel": channel,
			"external_session_ref": external_session_ref,
			"business": settings.get("business"),
			"state": "anonymous",
			"token_hash": token_hash,
			"token_salt": salt,
			"policy_version": settings.get("policy_version") or boundary.POLICY_VERSION,
			"started_at": now,
			"last_activity_at": now,
			"expires_at": now + timedelta(minutes=absolute),
			"correlation_id": req.correlation_id if req else None,
		}
	)
	with trusted_write():
		doc.insert(ignore_permissions=True)
	return doc, f"{doc.name}.{secret}"


def resolve_session(session_token: str | None, *, owner_only: bool = False) -> Document | None:
	"""The ``AI Session`` bound to this credential and to the current principal, or ``None``.

	Takes a row lock (``SELECT ... FOR UPDATE``): call it as the first statement of a transaction (as
	:func:`bind_request` does) so it also works under MariaDB ``innodb_snapshot_isolation=ON``.
	``owner_only``: bound to the starting trusted runtime only (the lifecycle methods). A principal that
	is not bound gets ``None`` BEFORE any session-state check, so an ended or expired session gets
	the same envelope and audit shape as an unknown one (response timing and lock contention can differ,
	docs/12 §1.5)."""
	parsed = _parse(session_token)
	if parsed is None:
		return None
	name, secret = parsed
	rows = frappe.db.sql(
		"""SELECT name, owner, service_user, state, token_hash, token_salt, started_at,
		last_activity_at, expires_at FROM `tabAI Session` WHERE name = %s FOR UPDATE""",
		(name,),
		as_dict=True,
	)
	if (
		not rows
		or not _bound_to(rows[0], frappe.session.user, owner_only=owner_only)
		or not _matches(rows[0], secret)
	):
		return None
	return frappe.get_doc(SESSION_DOCTYPE, name)


def end_idle_verification(row: Any, now: datetime) -> bool:
	"""Called under the session row lock, right before ``last_activity_at`` is advanced to ``now``: a
	``verified`` session whose verification is still within its absolute window but whose pre-touch idle
	gap has reached ``verification_idle_minutes`` loses its verification here, in the same write.

	Without this, any request that binds without a verification check (``verify_customer``,
	``kb.search_kb``, ...) refreshes the activity and revives an idle verification. Representation: the
	same as ``profile.invalidate_verifications`` (``verification_expires_at`` = now, state stays
	``verified``, the session stays usable anonymously) plus one ``verification.invalidate`` audit row
	(reason ``verification_idle``)."""
	if row.get("state") != "verified":
		return False
	expires, last = row.get("verification_expires_at"), row.get("last_activity_at") or row.get("verified_at")
	if not expires or not last or now >= get_datetime(expires):
		return False  # already not current
	from ai_call_center import profile, verification  # lazy: both import this module

	if now - get_datetime(last) < verification.budget().idle:
		return False
	frappe.db.set_value(SESSION_DOCTYPE, row.get("name"), "verification_expires_at", now, update_modified=False)
	boundary.log_action(
		action=profile.INVALIDATE_ACTION,
		result_code="ok",
		outcome="success",
		reason="verification_idle",
		target_doctype=SESSION_DOCTYPE,
		target_name=row.get("name"),
		details={"contact": row.get("verified_contact")},
	)
	return True


def session_is_active(session_name: str) -> bool:
	"""Whether the session exists and is neither ended nor expired (absolute or idle). A plain read: no
	lock, no activity touch (HANDOFF-01: the staff user holds no session credential). Judged on the same
	naive-UTC clock as every other session check (:func:`utcnow`, not site-local time)."""
	row = frappe.db.get_value(
		SESSION_DOCTYPE, session_name, ["state", "expires_at", "last_activity_at"], as_dict=True
	)
	return bool(row) and _expiry_reason(row, _settings(), utcnow()) is None


def touch_active_session(session_name: str) -> bool:
	"""Advance ``last_activity_at`` of a live session under its row lock, for a staff capability issued on its
	live call (W8c). A staff segment makes no AI request, so the idle window would otherwise expire the session
	mid-call; the staff action itself is the activity. Returns ``False``, touching nothing, when the session is
	missing, ended, or past its absolute limit. An idle session is accepted here (that is the case the touch
	exists for). ``expires_at`` is never changed, and ``modified`` is not bumped."""
	rows = frappe.db.sql(
		"""SELECT name, state, expires_at, last_activity_at FROM `tabAI Session` WHERE name = %s FOR UPDATE""",
		(session_name,),
		as_dict=True,
	)
	if not rows:
		return False
	now = utcnow()
	if _expiry_reason(rows[0], _settings(), now) not in (None, "ai_session_idle"):
		return False
	frappe.db.set_value(SESSION_DOCTYPE, session_name, "last_activity_at", now, update_modified=False)
	return True


def validate_session(session: Document, *, require_verified: bool = False) -> None:
	"""Refuse an ended, expired (idle/absolute) or (if required) unverified session; touch activity."""
	now = utcnow()
	reason = _expiry_reason(session, _settings(), now)
	if reason:
		raise SessionExpired(reason)
	if require_verified and session.get("state") != "verified":
		raise PolicyRefused("verification_required")
	end_idle_verification(session, now)
	# Trusted server code on the row resolve_session locked: no controller run, no `modified` bump.
	frappe.db.set_value(SESSION_DOCTYPE, session.name, "last_activity_at", now, update_modified=False)
	session.last_activity_at = now


def rotate_credential(session: Document) -> str:
	"""Replace the session credential (e.g. after verification); return the new raw credential once.

	The previous credential stops working when this transaction commits: the old hash and salt are
	overwritten by the same write that stores the new ones."""
	secret, salt, token_hash = _new_secret()
	session.token_hash, session.token_salt = token_hash, salt
	with trusted_write():
		session.save(ignore_permissions=True)
	_revoke_confirmations(session.name, "credential_rotated")
	return f"{session.name}.{secret}"


def end_session(session: Document, *, outcome: str) -> None:
	"""End the session; its credential is refused from then on (``session_expired``, ``ai_session_ended``).

	Requires the ``AI Trusted Runtime`` role, and only the runtime that started the session may end it
	(owner decision 2026-12-01); the receptionist (conversational model) credentials are refused.
	Contract (docs/12 §1 "Customer sessions"): the trusted runtime calls it at normal call end, caller
	disconnection and after a completed human handoff; server-side session expiry (idle/absolute)
	covers timeouts."""
	session.state = "ended"
	session.ended_at = utcnow()
	session.outcome = outcome
	with trusted_write():
		session.save(ignore_permissions=True)
	_revoke_confirmations(session.name, "session_ended")
	_revoke_handoff_grants(session.name, "session_ended")


def _revoke_handoff_grants(session_name: str, reason: str) -> None:
	"""HANDOFF-01: a session's pending handoff grants die with the session, in the same transaction."""
	from ai_call_center import handoff

	handoff.revoke_for_session(session_name, reason=reason)


def _revoke_confirmations(session_name: str, reason: str) -> None:
	"""BOOK-03: a session's outstanding booking confirmations die with its credential or the session
	itself, in the same transaction (docs/12 §3 "BOOK-03 confirmation library", integration wiring)."""
	from ai_call_center import confirmations

	confirmations.revoke_for_session(session_name, reason=reason)


# --- boundary binding -------------------------------------------------------------------------------


def bind_request(req: AIRequest, mode: str, *, owner_only: bool = False) -> None:
	"""Bind the ``X-AI-Session`` credential to an authorized covered request (``boundary.enforce``).

	``required``: every caller presents a session bound to it. ``ai_required``: AI principals present one
	(anonymous allowed); other callers (staff) present none and any header is ignored (S6). ``optional``:
	bound only when presented. Missing, malformed, unknown, foreign or rotated credential -> 401
	``unauthenticated``; ended or expired session -> 401 ``session_expired``."""
	if mode not in MODES:
		raise boundary.InternalError("invalid_session_mode")
	if mode == AI_REQUIRED and not boundary.is_ai_principal(req.principal):
		return
	has_request = getattr(frappe.local, "request", None) is not None
	token = frappe.get_request_header(SESSION_HEADER) if has_request else None
	if not token:
		if mode == OPTIONAL:
			return
		raise Unauthenticated("ai_session_required")
	# Nothing has been written in this request yet: start a fresh transaction so that the session
	# row lock below is its first statement (MariaDB innodb_snapshot_isolation=ON, see journal.py).
	frappe.db.rollback()
	session = resolve_session(token, owner_only=owner_only)
	if session is None:
		raise Unauthenticated("ai_session_invalid")
	validate_session(session)
	frappe.local.flags.commit = True  # persist the activity touch for GET methods too
	req.session_id = session.name
	req.session_recheck = session_recheck(
		session.name,
		str(session.token_hash),
		req.principal,
		owner_only=owner_only,
		checks=req.session_checks,
	)


def session_recheck(
	name: str,
	token_hash: str,
	principal: str,
	*,
	owner_only: bool = False,
	checks: Sequence[Callable[[Any], None]] | None = None,
) -> Callable[[], None]:
	"""Replay re-check (journal): the session still exists, belongs to ``principal``, still has the
	credential the request presented and is neither ended nor expired; then it persists the activity
	touch. ``checks`` (read when the re-check RUNS, so a method may register them after binding) are
	called with the locked row after those checks and BEFORE the touch, so a rule about the row's
	``last_activity_at`` (the verification idle window) is judged on the value before this request, never
	on the touch written here. A locking read (``FOR UPDATE``, the lock :func:`resolve_session` takes): it sees changes
	committed while a duplicate waited and is safe under ``innodb_snapshot_isolation=ON``.

	Why the touch is written here: the journal rolls the request's transaction back on a duplicate key
	(the claim is the method's first write), which discards the touch :func:`validate_session` wrote at
	binding; a successful replay is a normal bound request and must count as session activity. It runs
	only after the credential, state and expiry checks above passed, with the same value
	(:func:`utcnow`, always before the absolute deadline it was just checked against) and only
	``last_activity_at`` changes (plus, for a verified session whose idle gap reached ``verification_idle_minutes``, :func:`end_idle_verification` ends the verification and writes its audit row in the same step); ``expires_at`` is never extended. A replay that is refused afterwards
	(e.g. a changed request, 409) rolls back like any refused request and touches nothing."""

	def recheck() -> None:
		rows = frappe.db.sql(
			"""SELECT name, owner, service_user, state, token_hash, started_at, last_activity_at,
			expires_at, verified_contact, verified_customer, verified_at, verification_expires_at
			FROM `tabAI Session` WHERE name = %s FOR UPDATE""",
			(name,),
			as_dict=True,
		)
		if not rows or not _bound_to(rows[0], principal, owner_only=owner_only):
			raise Unauthenticated("ai_session_invalid")
		if not hmac.compare_digest(rows[0].get("token_hash") or "", token_hash or ""):
			raise Unauthenticated("ai_session_invalid")  # credential rotated since this request bound it
		now = utcnow()
		reason = _expiry_reason(rows[0], _settings(), now)
		if reason:
			raise SessionExpired(reason)
		for check in checks or ():
			check(rows[0])  # pre-touch values; a refusal rolls back, nothing is touched
		end_idle_verification(rows[0], now)
		frappe.db.set_value(SESSION_DOCTYPE, name, "last_activity_at", now, update_modified=False)
		frappe.local.flags.commit = True  # persist the touch for GET methods too

	return recheck


# --- start_session lost-response recovery (OC-2, S3) -----------------------------------------------


def reissue_credential(session_id: str, *, operation: str | None = None) -> str:
	"""Same-key replay of a committed ``start_session``: issue a FRESH credential (S3).

	Called after the journal re-checked the caller's current authorization and matched the logical
	request. Honoured only for the principal that started the session (its ``owner``; the journal
	identity already includes the principal) while the session is still anonymous and active; the
	previous credential is overwritten in the same transaction. Authorization is re-checked again in
	the fresh transaction that holds the session row lock."""
	frappe.db.rollback()  # fresh transaction: the row lock below is its first statement
	rows = frappe.db.sql(
		"""SELECT name, owner, service_user, state, started_at, last_activity_at, expires_at
		FROM `tabAI Session` WHERE name = %s FOR UPDATE""",
		(session_id,),
		as_dict=True,
	)
	boundary.recheck_authorization()
	if not rows or rows[0].get("owner") != frappe.session.user:
		raise PolicyRefused("session_not_recoverable")
	if rows[0].get("state") != "anonymous" or _expiry_reason(rows[0], _settings(), utcnow()):
		raise PolicyRefused("session_not_recoverable")
	session = frappe.get_doc(SESSION_DOCTYPE, session_id)
	credential = rotate_credential(session)
	req = boundary.current_request()
	boundary.log_action(
		action=req.method if req else START_METHOD,
		role=req.role if req else "",
		result_code="committed",
		outcome="success",
		reason="credential_reissued",
		target_doctype=SESSION_DOCTYPE,
		target_name=session_id,
		operation=operation,
		correlation_id=req.correlation_id if req else None,
	)
	return credential
