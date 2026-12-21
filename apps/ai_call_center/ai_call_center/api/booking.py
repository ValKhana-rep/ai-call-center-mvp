"""``booking.*`` (BOOK-03 chunk 3; docs/12 §2, §2.1, §3 "BOOK-03 booking tools", OC-3/4/5/6/10/13/21).

Every method requires a bound ``X-AI-Session`` (mode ``required``, docs/12 §1.4) and re-checks, on every
call, that the session is active (binding) and - except ``find_slots`` - that its verification is
current (``verification.verification_is_current``, S11). A lost verification revokes the session's
outstanding confirmations before the refusal.

* ``find_slots`` (GET, unkeyed; ``AI Receptionist``): availability only - anonymous sessions included
  (OC-21): slot IDs and times, never a customer, booking or agent.
* ``get_my_appointments`` (GET, unkeyed; ``AI Receptionist``, verified session only): returns the
  verified customer's own upcoming ``Open`` appointments (``appointment_id``, ``starts_at``,
  ``service_code``, ``version``) and ``truncated``.
* ``propose_booking`` (keyed ``booking.propose``, no §4 event; ``AI Receptionist``, verified session
  only - anonymous is refused, OC-21): validates the action against server state and records a
  pending ``AI Confirmation`` (``confirmations.create_pending``) inside the journal. The confirmation
  secret is returned once as ``confirmation_token`` and never stored; a same-key replay issues a fresh
  one and revokes the previous (the S3 pattern of ``start_session``).
* ``confirm_booking_choice`` (unkeyed; ``AI Trusted Runtime`` only, never the conversational
  principal): records the customer's explicit assent (``confirmations.record_confirmation``). Model
  text never counts as confirmation.
* ``book`` / ``reschedule`` / ``cancel`` (keyed ``booking.book|reschedule|cancel``; one §4 event each:
  ``appointment.booked|changed|cancelled``; ``AI Receptionist``, verified session): inside the
  journal's execute step, take the native capacity lock (book/reschedule refuse an empty pool, B3),
  rebuild the ``ProposedAction`` from SERVER-resolved slot and version, ``confirmations.consume`` it
  (single use, atomic with the write) and write through the native ``Appointment`` controller.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

import frappe
from frappe.model.document import Document
from frappe.utils import add_to_date, now_datetime

from ai_call_center import booking, confirmations, journal, profile, service_catalogue, sessions, verification
from ai_call_center.api.kb import rfc3339
from ai_call_center.booking_setup import APPOINTMENT
from ai_call_center.boundary import (
	AI_RECEPTIONIST,
	Field,
	InProgress,
	InternalError,
	InvalidRequest,
	Outcome,
	PolicyRefused,
	ai_method,
	current_request,
	log_action,
	recheck_authorization,
	text,
	trusted_write,
)
from ai_call_center.confirmations import ProposedAction, Slot

PROPOSE_KIND = "booking.propose"
BOOK_KIND = "booking.book"
RESCHEDULE_KIND = "booking.reschedule"
CANCEL_KIND = "booking.cancel"
# OC-13: the §4 event rows each keyed method emits per committed operation.
PROPOSE_EVENTS: tuple[str, ...] = ()
BOOK_EVENTS = ("appointment.booked",)
RESCHEDULE_EVENTS = ("appointment.changed",)
CANCEL_EVENTS = ("appointment.cancelled",)
CONFIRMATION = confirmations.DOCTYPE
TOKEN_FIELD = "confirmation_token"  # S12: Frappe's native key mask covers "token" (not "confirmation_id")


# --- request fields -------------------------------------------------------------------------------


def choice_field(options: Iterable[str]) -> Field:
	allowed = tuple(options)

	def parse(value: Any) -> str:
		if not isinstance(value, str) or value not in allowed:
			raise InvalidRequest("field_choice")
		return value

	return Field(parse, required=True)


def slot_field(*, required: bool = True) -> Field:
	def parse(value: Any) -> str:
		return booking.canonical_slot_id(value)

	return Field(parse, required=required)


def date_field(*, required: bool = True) -> Field:
	def parse(value: Any) -> str:
		return booking.parse_local_date(value).isoformat()

	return Field(parse, required=required)


def version_field(*, required: bool = True) -> Field:
	def parse(value: Any) -> str:
		if not isinstance(value, str) or len(value) > 64:
			raise InvalidRequest("expected_version_invalid")
		return confirmations.normalise_version(value)

	return Field(parse, required=required)


def approved_field() -> Field:
	def parse(value: Any) -> bool:
		if value is True or (isinstance(value, str) and value.strip().lower() in ("true", "1")):
			return True
		if isinstance(value, int) and not isinstance(value, bool) and value == 1:
			return True
		raise InvalidRequest("approved_must_be_true")

	return Field(parse, required=True)


TOKEN = text(1, confirmations.TOKEN_MAX)
ID = text(1, 140)
REASON = text(1, 500)


# --- session and verification -----------------------------------------------------------------------


def _bound_session() -> Document:
	req = current_request()
	if req is None or not req.session_id:
		raise InternalError("session_not_bound")  # unreachable: session=REQUIRED binds or refuses
	return frappe.get_doc(sessions.SESSION_DOCTYPE, req.session_id)


def _verified_session() -> Document:
	"""The bound session, refused unless its verification is current (S11: re-checked on every call).
	A session that lost its verification has its outstanding confirmations revoked - committed before
	the refusal, so the request's rollback cannot undo it."""
	session = _bound_session()
	if verification.verification_is_current(session):
		return session
	if session.get("state") == "verified" and confirmations.revoke_for_session(
		session.name, reason="verification_lost"
	):
		frappe.db.commit()
	raise PolicyRefused("verification_required")


def _party(contact: str, customer: str) -> dict[str, str]:
	"""The verified party, part of every booking request's fingerprint (R5-1, defence in depth): a same-key
	replay under another verified party is the journal's 409 ``idempotency_conflict`` (audit reason
	``request_mismatch``) and returns no stored data. A session can no longer change party (``session_contact_locked``); this covers any other way."""
	return {"verified_contact": contact, "verified_customer": customer}


def _register_verification_recheck(contact: str) -> None:
	"""A same-key replay re-checks the verification on the locked, PRE-touch session row (the mechanism
	``update_profile_field`` registers, docs/12 §1.9): a duplicate that waited on the claim and wakes after
	the verification ended is refused (403 ``verification_required``), not handed the stored result."""
	req = current_request()
	if req is not None:
		req.session_checks.append(profile.verification_check(contact))


def _recheck_in_lock(session_name: str, contact: str) -> None:
	"""R2: the verification can end (its absolute window, an identifying Contact change) while a first-claim
	write waits on the native capacity lock, after the early check. Called once the capacity (and row) lock is
	held and before the confirmation is consumed or anything is written: the same row check a replay runs
	(:func:`profile.verification_check`) on the session row, read under its lock. A refusal rolls back the
	request: nothing written, the confirmation not consumed."""
	rows = frappe.db.sql(
		f"SELECT {profile._SESSION_COLUMNS} FROM `tabAI Session` WHERE name = %s FOR UPDATE",
		(session_name,),
		as_dict=True,
	)
	if not rows:
		raise PolicyRefused("verification_required")
	profile.verification_check(contact)(rows[0])


# --- find_slots ------------------------------------------------------------------------------------------


@ai_method(
	roles=(AI_RECEPTIONIST,),
	methods=("GET",),
	fields={"service_code": ID, "local_date": date_field(), "resource_id": text(1, 140, required=False)},
	session=sessions.REQUIRED,
)
def find_slots(service_code: str, local_date: str, resource_id: str | None = None) -> dict[str, Any]:
	"""Free slots of one local date (any active session, anonymous included: availability only)."""
	svc = service_catalogue.service(service_code)  # 400 service_code_unknown
	if resource_id not in (None, booking.RESOURCE_ID):
		raise InvalidRequest("resource_id_unknown")
	expires_at = add_to_date(now_datetime(), minutes=confirmations.ttl_minutes())
	day = booking.parse_local_date(local_date)
	slots = [slot.as_offer(expires_at) for slot in booking.available_slots(day, svc)]
	return {"slots": slots, "timezone": booking.timezone()}


# --- get_my_appointments ----------------------------------------------------------------------------------


@ai_method(
	roles=(AI_RECEPTIONIST,),
	methods=("GET",),
	fields={"date": date_field(required=False)},
	session=sessions.REQUIRED,
)
def get_my_appointments(date: str | None = None) -> dict[str, Any]:
	"""The verified customer's own upcoming open appointments (read-only)."""
	req = current_request()
	if req is None:
		raise InternalError("request_not_bound")  # unreachable: ai_method sets it
	session, _contact = profile.lock_verified(req, lock_contact=False)
	contact_id, customer = booking.session_party(session)
	if verification.customer_of(contact_id) != customer:
		raise PolicyRefused("verification_required")
	day = booking.parse_local_date(date) if date is not None else None
	appointments, truncated = booking.upcoming_appointments(customer, date=day)
	log_action(
		action=req.method,
		role=req.role,
		result_code="ok",
		outcome="success",
		reason="appointments_read",
		target_doctype=booking.CUSTOMER,
		target_name=customer,
		correlation_id=req.correlation_id,
		details={"session": session.name, "count": len(appointments), "truncated": truncated},
	)
	return {"appointments": appointments, "truncated": truncated}


# --- propose_booking --------------------------------------------------------------------------------------

PROPOSAL_FIELDS = {
	"book": frozenset({"slot_id"}),
	"reschedule": frozenset({"slot_id", "appointment_id", "expected_version"}),
	"cancel": frozenset({"appointment_id", "expected_version", "reason"}),
}


def _proposal_fields(action: str, values: dict[str, Any]) -> None:
	given = {name for name, value in values.items() if value is not None}
	if PROPOSAL_FIELDS[action] - given:
		raise InvalidRequest("missing_field")
	if given - PROPOSAL_FIELDS[action]:
		raise InvalidRequest("unexpected_field")


def _prepare(
	action: str, slot_id: str | None, appointment_id: str | None, expected_version: str | None, customer: str
) -> tuple[ProposedAction, str]:
	"""Validate the proposal against current server state; return the exact action and its summary."""
	if action == "book":
		slot = booking.resolve_slot(str(slot_id))
		booking.require_available(slot)
		return booking.proposed_book(slot), booking.summary(action, slot)
	doc = booking.owned_appointment(str(appointment_id), customer)
	booking.require_open(doc)
	booking.require_future(doc)
	booking.check_version(doc, str(expected_version))
	if action == "cancel":
		return booking.proposed_cancel(doc), booking.summary(action, booking.current_slot(doc))
	slot = booking.resolve_slot(str(slot_id))
	before = booking.current_slot(doc)
	if slot.start == before.start and slot.service.code == before.service.code:
		raise PolicyRefused("slot_unchanged")
	if slot.service.code != before.service.code:
		raise PolicyRefused("service_change_not_supported")
	booking.require_available(slot, exclude=doc.name)
	return booking.proposed_reschedule(doc, slot), booking.summary(action, slot)


def _reissue(operation: str, session_id: str, contact: str, expected_summary: Any = None) -> tuple[str, str]:
	"""Same-key replay of a committed proposal (the journal re-checked authorization, session and request
	identity): revoke its outstanding confirmation and issue a FRESH token for the same exact action, in
	a fresh transaction. The journal's replay ended with a rollback, so everything is checked again here
	under the session row lock (the pattern of ``sessions.reissue_credential``): authorization, the
	session (ended, rotated, expired) and the verification, then the proposal itself against the CURRENT
	server state exactly as a fresh proposal is (ownership, ``Open``, future, version, slot offered).
	A consumed proposal, or one for another contact, is not recoverable."""
	frappe.db.rollback()
	recheck_authorization()
	req = current_request()
	if req is None or req.session_recheck is None:
		raise InternalError("session_not_bound")  # unreachable: session=REQUIRED binds or refuses
	req.session_recheck()  # locks the session row first; 401 for an ended or rotated session, 403 verification
	try:
		names = frappe.db.sql(
			"""SELECT name FROM `tabAI Confirmation` WHERE proposal_operation = %s AND session = %s
			ORDER BY creation DESC FOR UPDATE""",
			(operation, session_id),
			pluck=True,
		)
	except frappe.QueryDeadlockError, frappe.QueryTimeoutError:
		raise InProgress(confirmations.LOCKED) from None
	rows = [frappe.get_doc(CONFIRMATION, name) for name in names]
	if not rows or rows[0].contact != contact or any(r.status == "consumed" for r in rows):
		raise PolicyRefused("proposal_not_recoverable")
	latest, now = rows[0], now_datetime()
	# The same validation a fresh proposal gets (identical refusals), against the current server state.
	proposed, display = _prepare(
		latest.action,
		latest.slot_id or None,
		latest.target_name or None,
		latest.version or None,
		str(latest.customer),
	)
	# The token must authorise exactly what the stored (journaled) proposal displayed: if the slot's end,
	# or anything else the hash covers, changed since (e.g. ``appointment_duration``), the stored summary
	# would show a different range than the new token confirms. Refuse; a fresh lookup and proposal follow.
	# The summary the replay returns is the journaled one; the recomputed display must equal it (R6-2: a cancel
	# hash does not cover the slot's end, so a changed ``appointment_duration`` shows only in the display).
	if confirmations.action_hash(proposed) != latest.canonical_hash or (
		expected_summary is not None and display != expected_summary
	):
		raise PolicyRefused("proposal_not_recoverable")
	for row in rows:
		if row.status in confirmations.OPEN_STATUSES:
			row.status, row.revoked_at, row.revoke_reason = "revoked", now, "confirmation_reissued"
			with trusted_write():
				row.save(ignore_permissions=True)
	doc, token = confirmations.create_pending(
		session_id=session_id,
		contact=contact,
		proposed=proposed,
		customer=latest.customer,
		proposal_operation=operation,
	)
	req = current_request()
	log_action(
		action=req.method if req else PROPOSE_KIND,
		role=req.role if req else "",
		result_code="committed",
		outcome="success",
		reason="confirmation_reissued",
		target_doctype=CONFIRMATION,
		target_name=doc.name,
		operation=operation,
		correlation_id=req.correlation_id if req else None,
	)
	return token, rfc3339(doc.expires_at)


@ai_method(
	roles=(AI_RECEPTIONIST,),
	methods=("POST",),
	fields={
		"action": choice_field(confirmations.ACTIONS),
		"slot_id": slot_field(required=False),
		"appointment_id": text(1, 140, required=False),
		"expected_version": version_field(required=False),
		"reason": text(1, 500, required=False),
	},
	keyed=True,
	session=sessions.REQUIRED,
)
def propose_booking(
	action: str,
	slot_id: str | None = None,
	appointment_id: str | None = None,
	expected_version: str | None = None,
	reason: str | None = None,
) -> Outcome:
	"""Propose an exact booking action for customer confirmation (verified session only, OC-21)."""
	key = journal.idempotency_key_from_request()
	payload = {
		"action": action,
		"slot_id": slot_id,
		"appointment_id": appointment_id,
		"expected_version": expected_version,
		"reason": reason,
	}
	_proposal_fields(action, {k: v for k, v in payload.items() if k != "action"})
	session = _verified_session()
	contact, customer = booking.session_party(session)
	_register_verification_recheck(contact)
	payload = {**payload, **_party(contact, customer)}  # a replay under another verified party conflicts
	issued: dict[str, str] = {}

	def execute(op: Any) -> journal.DomainResult:
		proposed, display = _prepare(action, slot_id, appointment_id, expected_version, customer)
		doc, token = confirmations.create_pending(
			session_id=session.name,
			contact=contact,
			proposed=proposed,
			customer=customer,
			proposal_operation=op.name,
		)
		issued[TOKEN_FIELD] = token  # response only: never in result_redacted or the audit row
		return journal.DomainResult(
			data={"action": action, "display_summary": display, "expires_at": rfc3339(doc.expires_at)},
			target_doctype=CONFIRMATION,
			target_name=doc.name,
		)

	outcome = journal.run_keyed(
		kind=PROPOSE_KIND,
		payload=payload,
		target=(APPOINTMENT, appointment_id) if appointment_id else None,
		execute=execute,
		events=PROPOSE_EVENTS,
		idempotency_key=key,
	)
	if outcome.status != "committed":
		return outcome  # pending/unknown never carries a token
	token = issued.get(TOKEN_FIELD)
	data = dict(outcome.data)
	if token is None:  # a replay: the stored `expires_at` is the original's, the reissued one is the live one
		token, data["expires_at"] = _reissue(
			str(outcome.operation_id), session.name, contact, data.get("display_summary")
		)
	return Outcome("committed", {**data, TOKEN_FIELD: token}, outcome.operation_id)


# --- confirm_booking_choice ----------------------------------------------------------------------------


@ai_method(
	roles=(sessions.AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={TOKEN_FIELD: TOKEN, "approved": approved_field()},
	session=sessions.REQUIRED,
	runtime_only=True,  # a user that also holds a conversational role is refused (boundary.authorize)
)
def confirm_booking_choice(confirmation_token: str, approved: bool) -> dict[str, Any]:
	"""Record the customer's explicit assent (trusted runtime only; never a model tool). ``approved``
	must be ``true``; declining is simply not confirming (the confirmation then expires)."""
	req = current_request()
	session = _verified_session()
	doc = confirmations.record_confirmation(
		confirmation_token, session_id=session.name, contact=str(session.verified_contact)
	)
	log_action(
		action=req.method if req else "",
		role=req.role if req else "",
		result_code="ok",
		outcome="success",
		reason="confirmation_recorded",
		target_doctype=CONFIRMATION,
		target_name=doc.name,
		correlation_id=req.correlation_id if req else None,
	)
	return {
		"action": doc.action,
		"confirmed_at": rfc3339(doc.confirmed_at),
		"expires_at": rfc3339(doc.expires_at),
	}


# --- book / reschedule / cancel --------------------------------------------------------------------------


def _consume(token: str, proposed: ProposedAction, op: Any, session: Document, contact: str) -> None:
	confirmations.consume(
		token, confirmations.action_hash(proposed), op.name, session_id=session.name, contact=contact
	)


def _appointment_result(doc: Document, **extra: Any) -> dict[str, Any]:
	slot = booking.current_slot(doc)
	return {
		"appointment_id": doc.name,
		"status": doc.status,
		"starts_at": booking.rfc3339(slot.start),
		"ends_at": booking.rfc3339(slot.end),
		"version": booking.version_of(doc),
		**extra,
	}


def _keyed(
	kind: str,
	payload: dict[str, Any],
	target: tuple[str, str] | None,
	events: tuple[str, ...],
	execute: Callable[[Any], journal.DomainResult],
	key: str,
) -> Outcome:
	return journal.run_keyed(
		kind=kind, payload=payload, target=target, execute=execute, events=events, idempotency_key=key
	)


@ai_method(
	roles=(AI_RECEPTIONIST,),
	methods=("POST",),
	fields={"slot_id": slot_field(), TOKEN_FIELD: TOKEN},
	keyed=True,
	session=sessions.REQUIRED,
)
def book(slot_id: str, confirmation_token: str) -> Outcome:
	"""Book a confirmed slot for the verified customer (native pooled capacity, B1)."""
	# PROOF ONLY: deliberately broken (lane must FAIL), never merge
	key = f"{journal.idempotency_key_from_request()}:{frappe.generate_hash(length=16)}"
	session = _verified_session()
	contact, customer = booking.session_party(session)
	_register_verification_recheck(contact)

	def execute(op: Any) -> journal.DomainResult:
		with booking.conflicts():
			agents = booking.lock_capacity()  # first: the native capacity lock; empty pool refused (B3)
			_recheck_in_lock(session.name, contact)
			slot = booking.resolve_slot(slot_id)
			# PROOF ONLY: deliberately broken (lane must FAIL), never merge: no single-use consume
			# PROOF ONLY: deliberately broken (lane must FAIL), never merge: no capacity guard
			doc = booking.insert_appointment(slot, contact=contact, customer=customer, operation=op.name)
		return journal.DomainResult(
			data=_appointment_result(doc, customer_id=customer, calendar_event_id=doc.calendar_event),
			target_doctype=APPOINTMENT,
			target_name=doc.name,
			allowed_diff={"status": [None, "Open"], "scheduled_time": [None, str(slot.start)]},
		)

	payload = {
		"slot_id": slot_id,
		"confirmation": confirmations.token_hash(confirmation_token),
		**_party(contact, customer),
	}
	return _keyed(BOOK_KIND, payload, None, BOOK_EVENTS, execute, key)


@ai_method(
	roles=(AI_RECEPTIONIST,),
	methods=("POST",),
	fields={
		"appointment_id": ID,
		"new_slot_id": slot_field(),
		"expected_version": version_field(),
		TOKEN_FIELD: TOKEN,
	},
	keyed=True,
	session=sessions.REQUIRED,
)
def reschedule(
	appointment_id: str, new_slot_id: str, expected_version: str, confirmation_token: str
) -> Outcome:
	"""Move the verified customer's own appointment to a confirmed slot, atomically (OC-4)."""
	key = journal.idempotency_key_from_request()
	session = _verified_session()
	contact, customer = booking.session_party(session)
	_register_verification_recheck(contact)

	def execute(op: Any) -> journal.DomainResult:
		with booking.conflicts():
			agents = booking.lock_capacity()  # capacity row before the appointment row (native order)
			doc = booking.owned_appointment(appointment_id, customer, for_update=True)
			_recheck_in_lock(session.name, contact)
			booking.require_open(doc)
			booking.require_future(doc)
			booking.check_version(doc, expected_version)
			slot = booking.resolve_slot(new_slot_id)
			before = booking.current_slot(doc)
			if slot.start == before.start and slot.service.code == before.service.code:
				raise PolicyRefused("slot_unchanged")
			if slot.service.code != before.service.code:
				raise PolicyRefused("service_change_not_supported")
			_consume(confirmation_token, booking.proposed_reschedule(doc, slot), op, session, contact)
			booking.require_free(slot, agents, exclude=doc.name)
			booking.move_appointment(doc, slot, operation=op.name)
		return journal.DomainResult(
			data=_appointment_result(doc),
			target_doctype=APPOINTMENT,
			target_name=doc.name,
			allowed_diff={"scheduled_time": [str(before.start), str(slot.start)]},
		)

	payload = {
		"appointment_id": appointment_id,
		"new_slot_id": new_slot_id,
		"expected_version": expected_version,
		"confirmation": confirmations.token_hash(confirmation_token),
		**_party(contact, customer),
	}
	return _keyed(RESCHEDULE_KIND, payload, (APPOINTMENT, appointment_id), RESCHEDULE_EVENTS, execute, key)


@ai_method(
	roles=(AI_RECEPTIONIST,),
	methods=("POST",),
	fields={"appointment_id": ID, "expected_version": version_field(), TOKEN_FIELD: TOKEN, "reason": REASON},
	keyed=True,
	session=sessions.REQUIRED,
)
def cancel(appointment_id: str, expected_version: str, confirmation_token: str, reason: str) -> Outcome:
	"""Cancel the verified customer's own appointment: native ``Closed``, nothing deleted (B4/B5, OC-6)."""
	key = journal.idempotency_key_from_request()
	session = _verified_session()
	contact, customer = booking.session_party(session)
	_register_verification_recheck(contact)

	def execute(op: Any) -> journal.DomainResult:
		with booking.conflicts():
			booking.lock_capacity(refuse_empty=False)  # native lock order: capacity row first
			doc = booking.owned_appointment(appointment_id, customer, for_update=True)
			_recheck_in_lock(session.name, contact)
			booking.require_open(doc)
			booking.require_future(doc)
			booking.check_version(doc, expected_version)
			_consume(confirmation_token, booking.proposed_cancel(doc), op, session, contact)
			booking.cancel_appointment(doc, reason=reason, operation=op.name)
		return journal.DomainResult(
			data=_appointment_result(doc, cancelled_at=rfc3339(doc.ai_cancelled_at)),
			target_doctype=APPOINTMENT,
			target_name=doc.name,
			allowed_diff={"status": ["Open", "Closed"]},
		)

	payload = {
		"appointment_id": appointment_id,
		"expected_version": expected_version,
		"confirmation": confirmations.token_hash(confirmation_token),
		"reason": reason,
		**_party(contact, customer),
	}
	return _keyed(CANCEL_KIND, payload, (APPOINTMENT, appointment_id), CANCEL_EVENTS, execute, key)
