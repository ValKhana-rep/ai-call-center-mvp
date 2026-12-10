"""``session.start_session`` / ``session.end_session`` (SEC-02b; docs/12 §1.5, §2, §2.1).

``start_session`` is keyed (kind ``session.start``, no §4 event) and callable only by the trusted-runtime
principal (``AI Trusted Runtime``), never by a conversational principal (S1/S2): a user that also holds
``AI Receptionist`` or is the configured receptionist service user is refused (``runtime_only``,
``boundary.authorize``), also on journal replay. The credential is
returned once as ``session_token`` and never stored (the journal stores ``session_id`` and
``expires_at`` only). A same-key replay by the same authorized principal issues a FRESH credential and
invalidates the previous one in the same transaction (OC-2, S3).

``end_session`` is unkeyed and callable only by the trusted-runtime principal (``AI Trusted Runtime``;
owner decision 2026-12-01), never by a conversational principal (same gate). It requires the bound
session (``X-AI-Session``) of a session this principal started (its ``owner``): any other caller gets the
unknown-credential 401 before any session-state check. Session times are UTC (``sessions.utcnow``). Timeouts and a runtime that
never calls back are covered by the server-side absolute and idle expiry, not by this method.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import frappe

from ai_call_center import journal, operating_metrics, sessions
from ai_call_center.boundary import (
	Field,
	InternalError,
	InvalidRequest,
	Outcome,
	Unauthenticated,
	ai_method,
	current_request,
	log_action,
	text,
)

START_KIND = "session.start"
START_EVENTS: tuple[str, ...] = ()  # OC-13: start_session emits no §4 event type


def choice(options: Iterable[str]) -> Field:
	allowed = tuple(options)

	def parse(value: Any) -> str:
		if not isinstance(value, str) or value not in allowed:
			raise InvalidRequest("field_choice")
		return value

	return Field(parse, required=True)


@ai_method(
	roles=(sessions.AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={"channel": choice(sessions.CHANNELS), "external_session_ref": text(1, 140)},
	keyed=True,
	runtime_only=True,
)
def start_session(channel: str, external_session_ref: str) -> Outcome:
	"""Start an anonymous customer session for the configured receptionist service user and business."""
	issued: dict[str, str] = {}

	def execute(_op: Any) -> journal.DomainResult:
		doc, credential = sessions.start_session(channel=channel, external_session_ref=external_session_ref)
		issued["session_token"] = credential  # response only: never in result_redacted or the audit row
		return journal.DomainResult(
			data={"session_id": doc.name, "expires_at": sessions.iso_utc(doc.expires_at)},
			target_doctype=sessions.SESSION_DOCTYPE,
			target_name=doc.name,
		)

	outcome = journal.run_keyed(
		kind=START_KIND,
		payload={"channel": channel, "external_session_ref": external_session_ref},
		execute=execute,
		events=START_EVENTS,
	)
	if outcome.status != "committed":
		return outcome  # pending/unknown never carries a credential
	credential = issued.get("session_token")
	if credential is None:
		# Same-key replay of the committed operation (authorization and request identity already
		# re-checked by the journal): a fresh credential for the owning principal (OC-2, S3).
		credential = sessions.reissue_credential(outcome.data["session_id"], operation=outcome.operation_id)
	return Outcome("committed", {**outcome.data, "session_token": credential}, outcome.operation_id)


def usage_object() -> Field:
	"""Optional measured AI operating metrics (I4): a closed vocabulary with bounds (operating_metrics.parse)."""

	def parse(value: Any) -> dict[str, Any]:
		try:
			return operating_metrics.parse(value)
		except operating_metrics.UsageRejected as exc:
			raise InvalidRequest(exc.code) from None

	return Field(parse, required=False)


@ai_method(
	roles=(sessions.AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={"outcome": choice(sessions.OUTCOMES), "usage": usage_object()},
	session=sessions.REQUIRED,
	runtime_only=True,
)
def end_session(outcome: str, usage: dict[str, Any] | None = None) -> dict[str, Any]:
	"""End the bound session; its credential is refused afterwards. ``usage`` (optional) stores the measured
	AI operating metrics on the session in the same write, with the rate-table cost estimate."""
	req = current_request()
	if req is None or not req.session_id:
		raise InternalError("session_not_bound")  # unreachable: session=REQUIRED binds or refuses
	session = frappe.get_doc(sessions.SESSION_DOCTYPE, req.session_id)
	if session.owner != req.principal:
		# Unreachable: runtime_only binds the starting runtime alone, before any session-state check
		# (sessions.resolve_session owner_only), so a non-owner always gets the unknown-credential 401.
		# Kept as the last line of defence (OC-1); nothing is changed.
		raise Unauthenticated("ai_session_invalid")
	now = sessions.utcnow()
	measured: dict[str, Any] = usage or {}
	operating_metrics.apply(session, usage, now=now, priced_at=session.started_at)  # saved below
	# I4b: the call result, refined with the measured turns and errors (log_call wrote a provisional one), and
	# the TP Call Log status that mirrors it. A session that ends after a joined human is a completed handoff.
	joined = bool(session.handoff_joined_at)
	result = operating_metrics.classify(
		outcome,
		handoff_joined=joined,
		turns=measured.get("turns"),
		errors=measured.get("error_count"),
	)
	session.call_result = result
	if joined:
		session.handoff_completed_at = now
	operating_metrics.sync_call_status(session.name, result)
	sessions.end_session(session, outcome=outcome)  # saves the session with the fields above
	log_action(
		action=req.method,
		role=req.role,
		result_code="ok",
		outcome="success",
		target_doctype=sessions.SESSION_DOCTYPE,
		target_name=session.name,
		correlation_id=req.correlation_id,
		details={"outcome": outcome},
	)
	return {"session_id": session.name, "ended_at": sessions.iso_utc(session.ended_at)}
