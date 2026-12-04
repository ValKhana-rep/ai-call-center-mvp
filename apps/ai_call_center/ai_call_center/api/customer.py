"""``customer.*`` (SEC-02f; docs/12 §1.9, §2, §2.1).

* ``get_my_profile`` - conversational AI principal (``AI Receptionist``) with a bound ``X-AI-Session``
  whose verification is current; unkeyed read, no ``AI Operation``. Returns only the verified
  Contact's own allow-listed fields (``contact_id``, ``customer_id``, ``display_name``,
  ``contact_preference``, ``history`` refs, ``version``). Staff reads use native Frappe permissions.
* ``update_profile_field`` - same caller, keyed (kind ``customer.update_profile``, exactly one
  ``customer.updated`` event row); ``field`` is ``display_name`` or ``contact_preference`` only; writes
  through the SEC-02c trusted profile path; optimistic concurrency on ``expected_version`` (OC-3).

Neither method takes a Contact or Customer reference: the verified session is the only source of the
customer identity, so another customer's data cannot be requested at all (a ``contact_id`` field is 400
``unknown_field`` whatever its value).
"""

from __future__ import annotations

from typing import Any

from ai_call_center import journal, profile, sessions
from ai_call_center.api.session import choice
from ai_call_center.boundary import (
	AI_RECEPTIONIST,
	InternalError,
	Outcome,
	ai_method,
	current_request,
	log_action,
	text,
)

UPDATE_KIND = profile.UPDATE_KIND
UPDATE_EVENTS = profile.UPDATE_EVENTS


@ai_method(roles=(AI_RECEPTIONIST,), methods=("GET",), session=sessions.REQUIRED)
def get_my_profile() -> dict[str, Any]:
	"""The verified customer's own profile (allow-listed fields and history references only)."""
	req = current_request()
	if req is None:
		raise InternalError("request_not_bound")  # unreachable: ai_method sets it
	session, _contact = profile.lock_verified(req, lock_contact=False)
	data = profile.profile_of(session)
	log_action(
		action=req.method,
		role=req.role,
		result_code="ok",
		outcome="success",
		reason="profile_read",
		target_doctype=profile.CONTACT,
		target_name=data["contact_id"],
		correlation_id=req.correlation_id,
		details={"session": session.name},
	)
	return data


@ai_method(
	roles=(AI_RECEPTIONIST,),
	methods=("POST",),
	fields={
		"field": choice(profile.FIELDS),
		"value": text(1, 140),
		"expected_version": text(1, 64),
	},
	keyed=True,
	session=sessions.REQUIRED,
)
def update_profile_field(field: str, value: str, expected_version: str) -> Outcome:
	"""Update one allow-listed field of the verified Contact (display name or contact preference)."""
	key = journal.idempotency_key_from_request()  # 400 before anything is read or locked
	value = profile.clean_value(field, value)
	req = current_request()
	if req is None:
		raise InternalError("request_not_bound")  # unreachable: ai_method sets it
	# Session active + verification current + Contact row locked, in a fresh transaction (S11).
	_session, locked = profile.lock_verified(req, lock_contact=True)
	contact = str(locked.name)
	correlation_id = req.correlation_id
	# A same-key replay re-checks the verification on the locked PRE-touch session row (docs/12 §1.9).
	req.session_checks.append(profile.verification_check(contact))

	def execute(op: Any) -> journal.DomainResult:
		current = profile.version_of(locked.modified)
		if expected_version != current:
			raise profile.VersionConflict("version_mismatch")  # rolls back the claim too: no write
		doc = profile.apply_update(contact, field, value, operation=op.name, correlation_id=correlation_id)
		result = profile.update_result(doc, field)
		return journal.DomainResult(
			data=result,
			target_doctype=profile.CONTACT,
			target_name=contact,
			# Field NAME and versions only: the values are in the Contact's Version row (evidence).
			allowed_diff={"field": field, "version": [current, result["version"]]},
		)

	return journal.run_keyed(
		kind=UPDATE_KIND,
		payload={"field": field, "value": value, "expected_version": expected_version},
		target=(profile.CONTACT, contact),
		execute=execute,
		events=UPDATE_EVENTS,
		recheck=profile.contact_recheck(contact),
		idempotency_key=key,
	)
