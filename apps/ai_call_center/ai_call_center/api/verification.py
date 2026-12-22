"""``verification.*`` (SEC-02e; docs/12 §1.8, §2, §2.1).

* ``verify_customer`` - conversational AI principal (``AI Receptionist``) or the trusted runtime, with a
  bound ``X-AI-Session``; unkeyed, no ``AI Operation``; generic response ``challenge_id``, ``expires_at``
  whether or not the contact exists. Never returns a code.
* ``read_verification_token`` - ``AI Trusted Runtime`` only, for a challenge of a session it started:
  the simulated delivery (S2), the code once. Never callable by the conversational AI principal (S1).
* ``list_test_messages`` - a human ``AI Test Inbox`` user only, never an AI principal: the pending simulated
  messages, each code once. It and ``read_verification_token`` pop the same entry, so only one of them gets a code.
* ``complete_verification`` - ``AI Trusted Runtime`` only, keyed (kind ``verification.complete``, no §4
  event); binds the verified Contact/Customer and returns the ROTATED session credential once as
  ``session_token`` (the journal stores only ``session_id``, ``verified``, ``expires_at``). A same-key
  replay by the owning principal returns a fresh credential and invalidates the previous one (OC-2, S3).
  The session is the challenge's session (no ``X-AI-Session``: after a lost response the caller no longer
  holds a valid credential); the caller must be the principal that started it.
"""

from __future__ import annotations

from typing import Any

import frappe

from ai_call_center import journal, sessions, verification
from ai_call_center.api.kb import rfc3339
from ai_call_center.boundary import (
	AI_RECEPTIONIST,
	AI_TEST_INBOX,
	Forbidden,
	InternalError,
	Outcome,
	ai_method,
	current_request,
	log_action,
	text,
)

COMPLETE_KIND = "verification.complete"
MARKER_KEY = "verification_marker"  # stored in the operation result, never returned
COMPLETE_EVENTS: tuple[str, ...] = ()  # OC-13: complete_verification emits no §4 event type


@ai_method(
	roles=(AI_RECEPTIONIST, sessions.AI_TRUSTED_RUNTIME),
	methods=("POST",),
	fields={"contact_ref": text(1, 140)},
	session=sessions.REQUIRED,
)
def verify_customer(contact_ref: str) -> dict[str, Any]:
	"""Start a verification challenge for a contact reference (email or phone) in the bound session."""
	req = current_request()
	if req is None or not req.session_id:
		raise InternalError("session_not_bound")  # unreachable: session=REQUIRED binds or refuses
	session = frappe.get_doc(sessions.SESSION_DOCTYPE, req.session_id)
	challenge = verification.issue_challenge(session, contact_ref)
	# The same audit row for an existing and an unknown contact; never the reference or a code.
	log_action(
		action=req.method,
		role=req.role,
		result_code="ok",
		outcome="success",
		reason="challenge_issued",
		target_doctype=verification.CHALLENGE_DOCTYPE,
		target_name=challenge.name,
		correlation_id=req.correlation_id,
		details={"session": session.name},
	)
	return {"challenge_id": challenge.name, "expires_at": rfc3339(challenge.expires_at)}


@ai_method(
	roles=(sessions.AI_TRUSTED_RUNTIME,),
	methods=("POST",),  # reading consumes the simulated message
	fields={"challenge_id": text(1, 140)},
	runtime_only=True,  # a user that also holds a conversational role is refused (boundary.authorize)
)
def read_verification_token(challenge_id: str) -> dict[str, Any]:
	"""The simulated trusted channel (S2): the one-time code of a challenge, once, for its session's owner."""
	req = current_request()
	if req is None:
		raise InternalError("request_not_bound")  # unreachable: ai_method sets it
	code = verification.read_delivered_code(challenge_id)
	log_action(
		action=req.method,
		role=req.role,
		result_code="ok",
		outcome="success",
		reason="code_read",
		target_doctype=verification.CHALLENGE_DOCTYPE,
		target_name=challenge_id,
		correlation_id=req.correlation_id,
	)
	return {"challenge_id": challenge_id, "verification_token": code}


@ai_method(
	roles=(AI_TEST_INBOX,),
	methods=("POST",),  # reading consumes the simulated messages
	human_only=True,
)
def list_test_messages() -> dict[str, Any]:
	"""The simulated inbox (BL-01): pending messages with a masked contact hint; each code is shown once."""
	req = current_request()
	if req is None:
		raise InternalError("request_not_bound")  # unreachable: ai_method sets it
	# The check of ``management.require_interactive_session``: a login-as session (Administrator impersonating a
	# user) is refused before anything is read, so no code is consumed in that session.
	if (frappe.session.get("data") or {}).get("impersonated_by"):
		raise Forbidden("impersonated_session")
	messages = verification.take_inbox_messages()
	for message in messages:
		log_action(
			action=req.method,
			role=req.role,
			result_code="ok",
			outcome="success",
			reason="inbox_code_read",
			target_doctype=verification.CHALLENGE_DOCTYPE,
			target_name=message["challenge_id"],
			correlation_id=req.correlation_id,
		)
	return {"messages": [{**m, "expires_at": rfc3339(m["expires_at"])} for m in messages]}


@ai_method(
	roles=(sessions.AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={"challenge_id": text(1, 140), "verification_token": text(1, 64)},
	keyed=True,
	runtime_only=True,  # a user that also holds a conversational role is refused (boundary.authorize)
)
def complete_verification(challenge_id: str, verification_token: str) -> Outcome:
	"""Check the one-time code; bind the verified Contact/Customer; rotate the session credential."""
	key = journal.idempotency_key_from_request()  # 400 before anything is read or locked
	principal = frappe.session.user
	target = verification.lock_for_completion(challenge_id)
	session_id = str(target.session.name)
	replay = frappe.db.exists(
		"AI Operation",
		{"identity_key": journal.identity_key(principal, session_id, verification.COMPLETE_KIND, key)},
	)
	contact, customer = "", None
	if not replay:
		# Evaluated only for a new operation: a replay never re-checks (or counts) a code.
		contact, customer = verification.check_attempt(target, verification_token)
	issued: dict[str, str] = {}

	def execute(_op: Any) -> journal.DomainResult:
		session, credential = verification.complete_challenge(target, contact, customer)
		issued["session_token"] = credential  # response only: never in result_redacted or the audit row
		return journal.DomainResult(
			data={
				"session_id": session.name,
				"verified": True,
				"expires_at": sessions.iso_utc(session.verification_expires_at),
				# Stored with the result (never shown, see ``verification.completion_marker``).
				MARKER_KEY: verification.completion_marker(session.verified_at),
			},
			target_doctype=sessions.SESSION_DOCTYPE,
			target_name=session.name,
			allowed_diff={
				"state": [target.session.state, "verified"],
				# The references the session held BEFORE this completion (locked row), not a constant.
				"verified_contact": [target.session.verified_contact, contact],
				"verified_customer": [target.session.verified_customer, customer],
			},
		)

	outcome = journal.run_keyed(
		kind=COMPLETE_KIND,
		# The code is deliberately not part of the fingerprint: an unsalted hash of a short code next
		# to its challenge ID would be brute-forceable from the stored operation.
		payload={"challenge_id": challenge_id},
		execute=execute,
		events=COMPLETE_EVENTS,
		session_id=session_id,
		recheck=verification.completion_recheck(session_id, principal),
		idempotency_key=key,
	)
	if outcome.status != "committed":
		return outcome  # pending/unknown never carries a credential
	data = dict(outcome.data)
	marker = data.pop(MARKER_KEY, None)  # the caller never sees the marker
	credential = issued.get("session_token")
	if credential is None:
		# Same-key replay of the committed operation (authorization, session and request identity
		# re-checked by the journal): a fresh credential for the owning principal (OC-2, S3).
		credential = verification.reissue_verified_credential(
			session_id, operation=outcome.operation_id, marker=marker
		)
	return Outcome("committed", {**data, "session_token": credential}, outcome.operation_id)
