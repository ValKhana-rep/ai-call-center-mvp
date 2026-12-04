"""The ``ai-automation`` (n8n) principal's surface (AUTO-02 chunk d; docs/12 §2, §2.1, §4.1).

* ``automation.delivery_callback`` (POST, unkeyed): n8n reports the outcome of one delivery attempt.
  Two credentials are required: the principal's own API key (Frappe authentication + the FND-02
  boundary, role ``AI Automation`` only) AND an HMAC over the exact raw request body, with the
  outbound scheme but with the callback signing string: ``X-AI-Signature: v1=<hex
  HMAC-SHA256(signing_secret, "v1.callback." + X-AI-Timestamp + "." + raw body bytes)>``, ``X-AI-Timestamp`` Unix seconds within ±300 s, compared in constant time.
  The callback is matched to the event's ACTIVE attempt (``event_id`` + ``attempt_id`` [+ the
  ``execution_id`` once known]) and applies one legal delivery-state transition in the request
  transaction together with its audit row. It is bookkeeping only: no ``AI Operation`` (OC-16(b)),
  no new event, no enqueued job, no write to the source record.
* ``automation.get_event`` (GET, unkeyed read): the event v1 object exactly as it was put on the
  wire, plus its delivery status - only for events that were sent at least once. Unknown and unsent
  ids answer the same 404 (no existence signal). Nothing else is readable (OC-16(d)).
* Confinement, in two layers (``auth_hooks`` order: ``boundary.enforce``, then :func:`confine_principal`).
  Once a request reaches the ``auth_hooks``, a user holding ``AI Automation`` reaches nothing but covered
  ``ai_call_center`` methods. Frappe runs its own password login ahead of the hooks only for ``cmd=login`` and
  the exact ``/api/method/login``: a failed one never reaches these hooks, and a successful one can create a
  session before they run, so a hook 403 does not prove that no session exists. The seeded user has no
  password (API key only); docs/12 §4.1 "Before the hooks: password login".
  First, ``boundary.decline_non_app_request`` (the request gate, ``AI Automation`` is an AI role
  holder) answers every non-app request - native RPC, REST v1/v2, ``frappe.client.*``, Desk methods,
  MCP, pages - with Frappe's own 403 before this module runs: no envelope, and an audit row only when
  the target is an audited DocType (``native_permission_layer``) or the request is a covered MCP
  ``call_method`` (``mcp_transport_refused``). Second, :func:`confine_principal` answers the one class
  of non-covered request that passes the gate, the allowlisted names ``login``, ``logout``, ``ping``
  and ``frappe.auth.get_logged_user``: 403 with the envelope and one ``automation_principal_confined``
  audit row. Frappe core's ``Contact`` grants the automatic ``All`` role if-owner read/create, so role
  permissions alone would not close the native surface.
"""

from __future__ import annotations

import json
import re
from typing import Any

import frappe
from frappe.utils import cint

from ai_call_center import boundary, delivery
from ai_call_center.boundary import AI_AUTOMATION, Field, ai_method, current_request, log_action

DELIVERY_DOCTYPE = "AI Event Delivery"
CALLBACK_METHOD = "ai_call_center.api.automation.delivery_callback"
SKEW_SECONDS = 300  # docs/12 §4: 5-minute skew window, both directions
MAX_BODY_BYTES = 4096
TIMESTAMP_RE = re.compile(r"[0-9]{1,12}")
CONFINED_REASON = "automation_principal_confined"

EVENT_ID_RE = re.compile(r"[0-9a-f]{64}")  # sha256 hex (docs/12 §4.1)
ATTEMPT_ID_RE = re.compile(r"[0-9a-f]{32}")  # uuid4 hex, the X-AI-Attempt-ID of the attempt
PROVIDER_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,139}")
ERROR_CODE_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")


class CallbackConflict(boundary.Conflict):
	"""409: the callback names no active attempt, another execution, or an illegal transition."""

	code = "callback_conflict"


# --- fields ---------------------------------------------------------------------------------------


def _token(pattern: re.Pattern[str], *, required: bool = True) -> Field:
	def parse(value: Any) -> str:
		if not isinstance(value, str) or not pattern.fullmatch(value):
			raise boundary.InvalidRequest("field_format")
		return value

	return Field(parse, required=required)


def _choice(options: tuple[str, ...]) -> Field:
	def parse(value: Any) -> str:
		if not isinstance(value, str) or value not in options:
			raise boundary.InvalidRequest("field_value")
		return value

	return Field(parse, required=True)


CALLBACK_FIELDS: dict[str, Field] = {
	"event_id": _token(EVENT_ID_RE),
	"execution_id": _token(delivery.EXECUTION_ID_RE),
	"attempt_id": _token(ATTEMPT_ID_RE),
	"outcome": _choice(delivery.CALLBACK_OUTCOMES),
	"provider_ref": _token(PROVIDER_REF_RE, required=False),
	"error_code": _token(ERROR_CODE_RE, required=False),
}


# --- raw body + signature -------------------------------------------------------------------------


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
	keys = [key for key, _value in pairs]
	if len(keys) != len(set(keys)):
		raise boundary.InvalidRequest("duplicate_key")
	return dict(pairs)


def _raw_body() -> bytes:
	"""The exact request body bytes. Frappe v16.56.0 ``make_form_dict`` read them with werkzeug's
	``get_data`` (default ``cache=True``) before any hook ran, so this returns the cached bytes; the
	form parser never ran for a JSON body (docs/12 §4.1 cites the pinned source)."""
	request = frappe.request
	if not request.is_json:
		raise boundary.InvalidRequest("content_type")
	if (request.content_length or 0) > MAX_BODY_BYTES:
		raise boundary.InvalidRequest("body_too_large")
	body = request.get_data(cache=True)
	if not body:
		raise boundary.InvalidRequest("body_missing")
	if len(body) > MAX_BODY_BYTES:
		raise boundary.InvalidRequest("body_too_large")
	return body


def _verify_signature(body: bytes) -> None:
	"""401 unless ``X-AI-Signature`` is the v1 HMAC over this exact body + ``X-AI-Timestamp`` and the
	timestamp is within ±300 s. Reasons are fixed codes; nothing presented is echoed or logged."""
	signature = frappe.get_request_header(delivery.SIGNATURE_HEADER) or ""
	timestamp = frappe.get_request_header(delivery.TIMESTAMP_HEADER) or ""
	if not signature or not timestamp:
		raise boundary.Unauthenticated("signature_missing")
	if not TIMESTAMP_RE.fullmatch(timestamp):
		raise boundary.Unauthenticated("timestamp_invalid")
	if abs(delivery._unix_time() - int(timestamp)) > SKEW_SECONDS:
		raise boundary.Unauthenticated("timestamp_stale")
	secret = delivery.signing_secret()
	if not secret:
		raise boundary.Unauthenticated("signature_unverifiable")  # fail closed: nothing to verify with
	if not delivery.signature_matches(delivery.DIRECTION_CALLBACK, secret, timestamp, body, signature):
		raise boundary.Unauthenticated("signature_invalid")


def _signed_fields(body: bytes, received: dict[str, Any]) -> None:
	"""The fields acted on must be exactly the signed ones: parse the raw body independently and
	require it to equal what the method received (Frappe builds ``form_dict`` from this same body for
	JSON requests and ignores the query string; this keeps that a checked invariant)."""
	try:
		signed = json.loads(body.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
	except UnicodeDecodeError, ValueError:
		raise boundary.InvalidRequest("body_invalid") from None
	if not isinstance(signed, dict) or set(signed) - set(CALLBACK_FIELDS):
		raise boundary.InvalidRequest("body_mismatch")
	for name, spec in CALLBACK_FIELDS.items():
		value = signed.get(name)
		parsed = spec.default if value is None or value == "" else spec.parse(value)
		if parsed != received[name]:
			raise boundary.InvalidRequest("body_mismatch")


# --- methods --------------------------------------------------------------------------------------


@ai_method(roles=(AI_AUTOMATION,), methods=("POST",), fields=CALLBACK_FIELDS)
def delivery_callback(
	event_id: str,
	execution_id: str,
	attempt_id: str,
	outcome: str,
	provider_ref: str | None,
	error_code: str | None,
) -> dict[str, Any]:
	"""Signed delivery callback (docs/12 §2, §4.1). Unkeyed: deduplicated by the delivery row itself."""
	if not boundary._has_request():
		raise boundary.RouteNotSupported("http_only")  # the raw signed body exists only over HTTP
	body = _raw_body()
	_verify_signature(body)
	_signed_fields(
		body,
		{
			"event_id": event_id,
			"execution_id": execution_id,
			"attempt_id": attempt_id,
			"outcome": outcome,
			"provider_ref": provider_ref,
			"error_code": error_code,
		},
	)
	try:
		result = delivery.apply_callback(
			event_id=event_id, attempt_id=attempt_id, execution_id=execution_id, outcome=outcome
		)
	except delivery.CallbackRejected as rejected:
		raise CallbackConflict(rejected.reason) from None
	req = current_request()
	details: dict[str, Any] = {
		"attempt_id": attempt_id,
		"execution_id": execution_id,
		"callback_outcome": outcome,
		"previous_status": result.previous_status,
		"delivery_status": result.delivery_status,
	}
	if provider_ref:
		details["provider_ref"] = provider_ref
	if error_code:
		details["error_code"] = error_code
	log_action(
		action=CALLBACK_METHOD,
		result_code="applied" if result.applied else "duplicate",
		outcome="success",
		role=req.role if req else "",
		reason="callback_applied" if result.applied else "callback_duplicate",
		target_doctype=DELIVERY_DOCTYPE,
		target_name=event_id,
		correlation_id=req.correlation_id if req else None,
		details=details,
	)
	# POST: Frappe commits the transition and this row together when the method returns.
	return {"accepted": True, "delivery_status": result.delivery_status}


@ai_method(roles=(AI_AUTOMATION,), methods=("GET",), fields={"event_id": _token(EVENT_ID_RE)})
def get_event(event_id: str) -> dict[str, Any]:
	"""The event as sent on the wire + its delivery status; only for events sent at least once."""
	row = frappe.db.get_value(
		DELIVERY_DOCTYPE, event_id, ["payload", "delivery_status", "attempts"], as_dict=True
	)
	if not row or cint(row.attempts) < 1 or not row.payload:
		raise boundary.NotFound("event_not_available")  # unknown and unsent ids are indistinguishable
	return {"event": json.loads(row.payload), "delivery_status": row.delivery_status}


# --- principal confinement (auth_hooks) -----------------------------------------------------------


def confine_principal() -> None:
	"""``auth_hooks`` entry after ``boundary.enforce``: refuse every request of an ``AI Automation``
	principal that is not a covered ``ai_call_center`` request (those are classified and governed by
	the boundary: role checks, route aliases, MCP). 403 ``forbidden`` with the envelope and one durable
	audit row (``after_request``); the action is never a request-chosen name.

	``boundary.decline_non_app_request`` runs first and raises for every non-app request, so in a
	running site only the allowlisted names (``login``, ``logout``, ``ping``,
	``frappe.auth.get_logged_user``) reach this function; it is also the guard if the gate is bypassed.
	``/api/v1/method/login`` and ``/api/v2/method/login`` run no password login and are refused here;
	``cmd=login`` and ``/api/method/login`` get here only after Frappe's own password login succeeded, and a
	403 here does not prove that no session exists."""
	if current_request() is not None:
		return
	user = frappe.session.user
	if not user or user in ("Guest", "Administrator"):
		return
	if AI_AUTOMATION not in frappe.get_roles(user):
		return
	req = boundary.AIRequest(
		method=boundary.UNRESOLVED_METHOD,
		route="confined",
		canonical=False,
		correlation_id=boundary._correlation_id(),
		principal=user,
	)
	frappe.local.ai_request = req
	frappe.request.environ["HTTP_ACCEPT"] = "application/json"
	req.error = boundary.Forbidden(CONFINED_REASON)
	raise req.error
