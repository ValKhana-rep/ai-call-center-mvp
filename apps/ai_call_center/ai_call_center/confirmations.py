"""Customer booking confirmations (BOOK-03; docs/12 §2, §3 "BOOK-03 confirmation library").

A library, not a published method: the booking methods (``propose_booking``,
``confirm_booking_choice``, ``book``, ``reschedule``, ``cancel``; later BOOK-03 chunks) call it from
inside their covered ``ai_call_center`` method bodies, so every refusal raised here (a
:class:`~ai_call_center.boundary.BoundaryError`) is rolled back with the request and audited once,
durably, by the boundary's ``after_request`` (docs/12 §1.2).

Lifecycle of one ``AI Confirmation`` row:

1. :func:`create_pending` - the proposing principal (``frappe.session.user``) proposes an exact
   action for a session and its verified contact; the row stores the canonical action hash and the
   sha256 of a random 256-bit confirmation token, which is returned once and never stored.
2. :func:`record_confirmation` - ONLY the trusted runtime principal (role ``AI Trusted Runtime``,
   never an AI principal, never ``Administrator``) records the customer's explicit assent. Model text
   never counts as confirmation: the conversational principal cannot reach this state.
3. :func:`consume` - single use, under a row lock, inside the transaction of the ``AI Operation``
   that executes the action; valid only for the same proposing principal, session and contact, a
   confirmed, unexpired row and the identical canonical action hash.

:func:`revoke_for_session` revokes everything outstanding for a session (end, credential rotation,
verification loss); :func:`expire_due` marks overdue rows ``expired`` (housekeeping only - expiry
is always enforced from ``expires_at`` at use time).

Session seam: this module never reads ``AI Session``. Callers pass the session ID and the
verified contact taken from the SEC-02 session contract (``sessions.resolve_session`` /
``validate_session(require_verified=True)``), so the library has no runtime dependency on SEC-02b.
"""

from __future__ import annotations

import datetime
import hashlib
import secrets
from dataclasses import dataclass
from typing import Any

import frappe
from frappe.model.document import Document
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

from ai_call_center import boundary, journal
from ai_call_center.boundary import Forbidden, InProgress, InvalidRequest, PolicyRefused, trusted_write

DOCTYPE = "AI Confirmation"
SETTINGS = "AI Settings"
TTL_FIELD = "confirmation_ttl_minutes"
DEFAULT_TTL_MINUTES = 5  # docs/12 §2: "Confirmation IDs expire after 5 minutes"
TRUSTED_RUNTIME_ROLE = "AI Trusted Runtime"
TARGET_DOCTYPE = "Appointment"
KIND_PREFIX = "booking."
ACTIONS = ("book", "reschedule", "cancel")
OPEN_STATUSES = ("pending", "confirmed")
ID_MAX = 140  # docs/12 §2: IDs are opaque strings of 1-140 characters
REASON_MAX = 140
TOKEN_MAX = 256
UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
VERSION_FORMAT = "%Y-%m-%d %H:%M:%S.%f"  # Frappe's `modified` form, always with microseconds
TOKEN_BYTES = 32  # 256 bits

# Refusal reasons (AI Action Log ``reason``; the response carries only the envelope code).
NOT_FOUND = "confirmation_not_found"  # unknown token, other principal/session/contact: one reason
NOT_TRUSTED = "confirmation_not_trusted_runtime"
SELF_CONFIRMATION = "confirmation_self_confirmation"
NOT_CONFIRMED = "confirmation_not_confirmed"
EXPIRED = "confirmation_expired"
CONSUMED = "confirmation_consumed"
REVOKED = "confirmation_revoked"
MISMATCH = "confirmation_action_mismatch"
OPERATION_NOT_BOUND = "confirmation_operation_not_bound"
LOCKED = "confirmation_locked"


# --- canonical action hash ---------------------------------------------------------------------


@dataclass(frozen=True)
class Slot:
	"""An offered slot (``find_slots``). Instants must carry a UTC offset."""

	slot_id: str
	starts_at: datetime.datetime | str
	ends_at: datetime.datetime | str
	resource_id: str | None = None


@dataclass(frozen=True)
class ProposedAction:
	"""The exact action a customer is asked to confirm.

	``book``: ``service_code`` + ``slot``. ``reschedule``: ``service_code`` + new ``slot`` +
	``target_appointment`` + ``expected_version``. ``cancel``: ``target_appointment`` +
	``expected_version`` (``service_code`` optional, no slot).
	"""

	action: str
	service_code: str | None = None
	slot: Slot | None = None
	target_appointment: str | None = None
	expected_version: datetime.datetime | str | None = None


def _identifier(value: Any, field: str, *, required: bool) -> str | None:
	if value is None or (isinstance(value, str) and not value.strip()):
		if required:
			raise InvalidRequest(f"{field}_required")
		return None
	if not isinstance(value, str):
		raise InvalidRequest(f"{field}_invalid")
	value = value.strip()
	if len(value) > ID_MAX:
		raise InvalidRequest(f"{field}_invalid")
	return value


def _parse(value: Any, field: str) -> datetime.datetime:
	if isinstance(value, datetime.datetime):
		return value
	if isinstance(value, str):
		try:
			return datetime.datetime.fromisoformat(value.strip())
		except ValueError:
			raise InvalidRequest(f"{field}_invalid") from None
	raise InvalidRequest(f"{field}_invalid")


def normalise_instant(value: Any, field: str = "instant") -> str:
	"""An offset-aware instant -> UTC ``YYYY-MM-DDTHH:MM:SSZ``. Naive values and sub-second parts
	are refused (they would make the hash depend on the site timezone or on rounding)."""
	parsed = _parse(value, field)
	if parsed.tzinfo is None or parsed.utcoffset() is None:
		raise InvalidRequest(f"{field}_naive")
	if parsed.microsecond:
		raise InvalidRequest(f"{field}_subsecond")
	return parsed.astimezone(datetime.UTC).strftime(UTC_FORMAT)


def normalise_version(value: Any) -> str:
	"""``expected_version`` is the target's opaque ``modified`` timestamp (site-local, naive):
	re-formatted with microseconds so ``...:00`` and ``...:00.000000`` are the same version; an
	offset-aware value is refused (it is not a version Frappe issued)."""
	parsed = _parse(value, "expected_version")
	if parsed.tzinfo is not None:
		raise InvalidRequest("expected_version_invalid")
	return parsed.strftime(VERSION_FORMAT)


def canonical_action(
	proposed: ProposedAction,
) -> tuple[str, tuple[str, str] | None, dict[str, Any]]:
	"""Validate and normalise a proposed action into journal fingerprint inputs
	``(kind, target, request)``; see docs/12 §3 "BOOK-03 confirmation library" for the definition."""
	action = proposed.action
	if action not in ACTIONS:
		raise InvalidRequest("action_invalid")
	changes_existing = action in ("reschedule", "cancel")
	takes_slot = action in ("book", "reschedule")

	service_code = _identifier(proposed.service_code, "service_code", required=takes_slot)
	target_name = _identifier(proposed.target_appointment, "appointment_id", required=changes_existing)
	if not changes_existing and (target_name or proposed.expected_version is not None):
		raise InvalidRequest("appointment_id_unexpected")
	if changes_existing and proposed.expected_version is None:
		raise InvalidRequest("expected_version_required")
	version = normalise_version(proposed.expected_version) if changes_existing else None

	slot: dict[str, Any] | None = None
	if takes_slot:
		if proposed.slot is None:
			raise InvalidRequest("slot_required")
		starts_at = normalise_instant(proposed.slot.starts_at, "starts_at")
		ends_at = normalise_instant(proposed.slot.ends_at, "ends_at")
		if ends_at <= starts_at:  # same fixed-width UTC format: string order is time order
			raise InvalidRequest("slot_interval_invalid")
		slot = {
			"ends_at": ends_at,
			"resource_id": _identifier(proposed.slot.resource_id, "resource_id", required=False),
			"slot_id": _identifier(proposed.slot.slot_id, "slot_id", required=True),
			"starts_at": starts_at,
		}
	elif proposed.slot is not None:
		raise InvalidRequest("slot_unexpected")

	target = (TARGET_DOCTYPE, target_name) if target_name else None
	request = {"expected_version": version, "service_code": service_code, "slot": slot}
	return f"{KIND_PREFIX}{action}", target, request


def action_hash(proposed: ProposedAction) -> str:
	"""Canonical hash of the exact proposed action: FND-02's request fingerprint definition
	(``journal.request_fingerprint``, docs/12 §3) over :func:`canonical_action`."""
	kind, target, request = canonical_action(proposed)
	return journal.request_fingerprint(kind, target, request)


def token_hash(confirmation_token: str) -> str:
	"""The only stored form of a confirmation token (256 random bits: no salt or pepper needed)."""
	return hashlib.sha256(confirmation_token.encode("utf-8")).hexdigest()


def ttl_minutes() -> int:
	"""Seed-only ``AI Settings.confirmation_ttl_minutes``; unset or non-positive -> docs default 5."""
	value = cint(frappe.db.get_single_value(SETTINGS, TTL_FIELD, cache=False))
	return value if value > 0 else DEFAULT_TTL_MINUTES


# --- internals -----------------------------------------------------------------------------------


def _session_binding(session_id: Any, contact: Any) -> tuple[str, str]:
	session = _identifier(session_id, "session_id", required=True)
	bound_contact = _identifier(contact, "contact", required=True)
	if session is None or bound_contact is None or session == journal.NO_SESSION:
		raise InvalidRequest("session_id_required")  # customer confirmations are always session-bound
	return session, bound_contact


def _token(value: Any) -> str:
	if not isinstance(value, str) or not value or len(value) > TOKEN_MAX:
		raise PolicyRefused(NOT_FOUND)  # a malformed token is indistinguishable from an unknown one
	return value


def _locked(confirmation_token: str) -> Document | None:
	"""The confirmation row for this token, locked for the rest of the transaction (``FOR UPDATE``).

	A concurrent holder makes this wait; a lock-wait timeout, deadlock or MariaDB snapshot-isolation
	conflict (error 1020, raised by Frappe as ``QueryDeadlockError``) is reported as retryable
	``operation_in_progress`` - the retry then sees the committed state (e.g. ``consumed``).
	"""
	name = frappe.db.get_value(DOCTYPE, {"token_hash": token_hash(confirmation_token)}, "name")
	if not name:
		return None
	try:
		return frappe.get_doc(DOCTYPE, name, for_update=True)
	except frappe.QueryDeadlockError, frappe.QueryTimeoutError:
		raise InProgress(LOCKED) from None


def _bound(doc: Document | None, *, principal: str | None, session: str, contact: str) -> Document:
	"""Refuse identically - no existence leak - when the row is missing or bound elsewhere."""
	if (
		doc is None
		or doc.session != session
		or doc.contact != contact
		or (principal is not None and doc.principal_id != principal)
	):
		raise PolicyRefused(NOT_FOUND)
	return doc


def _refuse_closed(doc: Document, now: datetime.datetime) -> None:
	if doc.status == "consumed":
		raise PolicyRefused(CONSUMED)
	if doc.status == "revoked":
		raise PolicyRefused(REVOKED)
	if doc.status == "expired" or not doc.expires_at or get_datetime(doc.expires_at) <= now:
		raise PolicyRefused(EXPIRED)


def _require_trusted_runtime() -> str:
	"""The caller must be the trusted runtime: enabled, holding ``AI Trusted Runtime``, holding no
	AI principal role (the conversational receptionist), never ``Administrator`` (who would
	otherwise hold every role). Roles are read with locking reads (current, not cached)."""
	user = frappe.session.user
	if not user or user in ("Guest", "Administrator"):
		raise Forbidden(NOT_TRUSTED)
	enabled, roles = boundary._user_state(user, fresh=True)
	if not enabled or TRUSTED_RUNTIME_ROLE not in roles or roles & boundary.AI_PRINCIPAL_ROLES:
		raise Forbidden(NOT_TRUSTED)
	return user


def _save(doc: Document) -> Document:
	with trusted_write():
		doc.save(ignore_permissions=True)
	return doc


# --- public API ----------------------------------------------------------------------------------


def create_pending(
	*,
	session_id: str,
	contact: str,
	proposed: ProposedAction,
	customer: str | None = None,
	proposal_operation: str | None = None,
) -> tuple[Document, str]:
	"""Record a pending confirmation of ``proposed`` for this session and verified contact, owned by
	the current principal. Returns the row and the raw confirmation token (returned once, never
	stored; the API exposes it as ``confirmation_id``)."""
	if frappe.session.user in (None, "", "Guest"):
		raise Forbidden("unauthenticated_principal")
	session, bound_contact = _session_binding(session_id, contact)
	kind, target, request = canonical_action(proposed)
	slot = request["slot"] or {}
	confirmation_token = secrets.token_urlsafe(TOKEN_BYTES)
	doc = frappe.get_doc(
		{
			"doctype": DOCTYPE,
			"session": session,
			"contact": bound_contact,
			"customer": _identifier(customer, "customer", required=False),
			"action": proposed.action,
			"service_code": request["service_code"],
			"slot_id": slot.get("slot_id"),
			"resource_id": slot.get("resource_id"),
			"slot_starts_at": slot.get("starts_at"),
			"slot_ends_at": slot.get("ends_at"),
			"target_doctype": target[0] if target else None,
			"target_name": target[1] if target else None,
			"version": request["expected_version"],
			"canonical_hash": journal.request_fingerprint(kind, target, request),
			"token_hash": token_hash(confirmation_token),
			"proposal_operation": _identifier(proposal_operation, "proposal_operation", required=False),
			"expires_at": add_to_date(now_datetime(), minutes=ttl_minutes()),
		}
	)
	with trusted_write():
		doc.insert(ignore_permissions=True)
	return doc, confirmation_token


def record_confirmation(confirmation_token: str, *, session_id: str, contact: str) -> Document:
	"""Record the customer's explicit assent. Trusted runtime principal only (checked here from the
	site's roles, never from the caller's word); the conversational AI principal is refused."""
	user = _require_trusted_runtime()  # before any lookup: no existence oracle for other callers
	session, bound_contact = _session_binding(session_id, contact)
	doc = _bound(_locked(_token(confirmation_token)), principal=None, session=session, contact=bound_contact)
	if doc.principal_id == user:
		raise Forbidden(SELF_CONFIRMATION)
	now = now_datetime()
	_refuse_closed(doc, now)
	if doc.status == "confirmed":
		return doc  # already confirmed: idempotent, nothing written
	doc.status = "confirmed"
	doc.confirmed_by = user
	doc.confirmed_at = now
	return _save(doc)


def consume(
	confirmation_token: str,
	action_hash: str,
	operation: str,
	*,
	session_id: str,
	contact: str,
) -> Document:
	"""Consume a confirmed confirmation exactly once, atomically with ``operation``.

	Call inside the keyed method's ``journal.run_keyed`` ``execute`` callback, after the claim: the
	row lock taken here is held until the request transaction commits or rolls back, so of two
	concurrent consumers exactly one succeeds, and a refusal or later failure leaves the
	confirmation unconsumed. A same-key replay never reaches ``execute``, so it never consumes a
	second confirmation (docs/12 §2).
	"""
	user = frappe.session.user
	session, bound_contact = _session_binding(session_id, contact)
	if not isinstance(action_hash, str) or not action_hash:
		raise InvalidRequest("action_hash_required")
	doc = _bound(_locked(_token(confirmation_token)), principal=user, session=session, contact=bound_contact)
	now = now_datetime()
	_refuse_closed(doc, now)
	if doc.status != "confirmed":
		raise PolicyRefused(NOT_CONFIRMED)
	if doc.canonical_hash != action_hash:
		raise PolicyRefused(MISMATCH)  # any change of action, slot, service, target or version

	op = None
	if isinstance(operation, str) and operation:
		op = frappe.db.get_value(
			"AI Operation", operation, ["status", "principal_id", "session_id"], as_dict=True
		)
	if not op or op.status != "pending" or op.principal_id != user or op.session_id != session:
		raise PolicyRefused(OPERATION_NOT_BOUND)

	doc.status = "consumed"
	doc.consumed_at = now
	doc.consumed_by_operation = operation
	return _save(doc)


def revoke_for_session(session_id: str, *, reason: str) -> int:
	"""Revoke every pending or confirmed confirmation of a session (session end, credential
	rotation, verification expiry or contact change). Returns the number revoked."""
	session = _identifier(session_id, "session_id", required=True)
	reason = (_identifier(reason, "reason", required=True) or "")[:REASON_MAX]
	names = frappe.get_all(
		DOCTYPE, filters={"session": session, "status": ["in", OPEN_STATUSES]}, pluck="name"
	)
	revoked = 0
	now = now_datetime()
	for name in names:
		doc = frappe.get_doc(DOCTYPE, name, for_update=True)
		if doc.status not in OPEN_STATUSES:
			continue  # consumed (or revoked) concurrently: terminal, left as is
		doc.status = "revoked"
		doc.revoked_at = now
		doc.revoke_reason = reason
		_save(doc)
		revoked += 1
	return revoked


def expire_due(now: datetime.datetime | None = None) -> int:
	"""Mark overdue pending/confirmed rows ``expired`` (housekeeping; use-time checks never depend
	on it). Returns the number expired."""
	now = now or now_datetime()
	names = frappe.get_all(
		DOCTYPE,
		filters={"status": ["in", OPEN_STATUSES], "expires_at": ["<=", now]},
		pluck="name",
	)
	expired = 0
	for name in names:
		doc = frappe.get_doc(DOCTYPE, name, for_update=True)
		if doc.status not in OPEN_STATUSES or get_datetime(doc.expires_at) > now:
			continue
		doc.status = "expired"
		_save(doc)
		expired += 1
	return expired
