"""``operations.get_operation``: poll an ``AI Operation`` journal entry (SEC-02g, docs/12 §2.2).

Read-only and unkeyed (creates no ``AI Operation``). Who may read an operation (OC-1, S8):

- the **original principal** (``principal_id``) in the **same session** the operation was claimed in
  (``session_id``: the caller's current ``AI Session``, resolved from the ``X-AI-Session`` header, or
  the ``"none"`` sentinel when no session credential is presented), or
- the **supervisor** path, which for the pilot is ``System Manager`` (S8).

Every other case - unknown ID, another principal's operation, another session's operation, a
credential that no longer resolves (ended/revoked session) - answers the same 404 ``not_found``
envelope, so the response never reveals whether the operation exists; the durable audit row (written
by the boundary's ``after_request``) carries the specific reason.

The response is the operation's outcome and its *safe* result only: never the request fingerprint,
identity key, idempotency key, principal, session, credentials, codes or tokens (E-07).

Session resolution (SEC-02b): ``sessions.resolve_session`` in a fresh transaction (its row lock is the
transaction's first statement, as in ``sessions.bind_request``), then the session's own expiry rule
(``sessions._expiry_reason``: ended, absolute or idle). An ended or expired session is a credential that
is no longer current: 404 ``not_found`` (reason ``session_not_current``), never SEC-02b's 401
``session_expired``, which would reveal that the session exists. This read does not touch the session's
``last_activity_at`` (docs/12 §2.2 does not make a poll session activity; ``validate_session`` is not
used for that reason).
"""

from __future__ import annotations

import re
from typing import Any

import frappe

from ai_call_center import journal, sessions
from ai_call_center.api.kb import rfc3339
from ai_call_center.boundary import AI_RECEPTIONIST, NotFound, Outcome, ai_method, current_request, text

# S8: the supervisor path of get_operation for the pilot. Listed after AI_RECEPTIONIST so a user who
# holds both is authorized as the receptionist (owner path, least privilege).
SUPERVISOR_ROLE = "System Manager"
GET_OPERATION_ROLES = (AI_RECEPTIONIST, SUPERVISOR_ROLE)

# Envelope status per operation status. `failed` is reported as a successful read ("ok") whose
# data.outcome is "failed": the success envelope has no failed status, and a successful poll must not
# look like (or be audited as) a refused request.
ENVELOPE_STATUS = {"committed": "committed", "pending": "pending", "unknown": "unknown", "failed": "ok"}

# Result keys never returned, at any depth (defence in depth on top of the journal storing only
# redacted results): Frappe's native mask names plus credentials and verification codes.
SECRET_KEY_RE = re.compile(
	r"password|passwd|pwd|secret|token|credential|api_key|otp|verification|^code$", re.IGNORECASE
)
ERROR_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
OPERATION_FIELDS = (
	"name",
	"principal_id",
	"session_id",
	"kind",
	"status",
	"target_doctype",
	"target_name",
	"result_redacted",
	"last_error",
	"creation",
	"modified",
)


def caller_session_id() -> str:
	"""The caller's current session for the ownership check: the ``AI Session`` bound to the presented
	``X-AI-Session`` credential (SEC-02b), or ``"none"`` when no credential is presented."""
	has_request = getattr(frappe.local, "request", None) is not None
	token = frappe.get_request_header(sessions.SESSION_HEADER) if has_request else None
	if not token:
		return journal.NO_SESSION
	# Nothing has been written in this request yet: start a fresh transaction so that the session row
	# lock taken by resolve_session is its first statement (MariaDB innodb_snapshot_isolation=ON).
	frappe.db.rollback()
	session = sessions.resolve_session(token)
	# Unknown, foreign, rotated, ended or expired (absolute/idle) credential: indistinguishable from an
	# unknown operation (docs/12 §2.2, no existence leak). Read-only: last_activity_at is not touched.
	if session is None or sessions._expiry_reason(session, sessions._settings(), sessions.utcnow()):
		raise NotFound("session_not_current")
	return str(session.name)


def safe_value(value: Any) -> Any:
	if isinstance(value, dict):
		return {
			key: safe_value(item)
			for key, item in value.items()
			if not (isinstance(key, str) and SECRET_KEY_RE.search(key))
		}
	if isinstance(value, list):
		return [safe_value(item) for item in value]
	return value


def safe_result(raw: Any) -> dict[str, Any] | None:
	if not raw:
		return None
	try:
		value = frappe.parse_json(raw) if isinstance(raw, str) else raw
	except ValueError:
		return None
	return safe_value(value) if isinstance(value, dict) else None


def operation_data(op: Any) -> dict[str, Any]:
	data: dict[str, Any] = {
		"operation_id": op.name,
		"kind": op.kind,
		"outcome": op.status,
		"target_doctype": op.target_doctype or None,
		"target_name": op.target_name or None,
		"result": safe_result(op.result_redacted) if op.status == "committed" else None,
		"created_at": rfc3339(op.creation),
		"updated_at": rfc3339(op.modified),
	}
	if op.status == "failed":
		code = op.last_error if isinstance(op.last_error, str) else ""
		data["error_code"] = code if ERROR_CODE_RE.fullmatch(code) else "operation_failed"
	return data


def _require_same_party(op: Any, session_id: str) -> None:
	"""A booking operation is visible only while the session is verified as the person it was made for
	(R5-1, R6-1): the confirmation's Contact AND Customer must equal the session's. A contact whose Customer
	link changed and who re-verified in the same session no longer sees the earlier operations. No
	confirmation row (pending/failed operations carry no data) keeps the ordinary ownership answer."""
	field = "proposal_operation" if op.kind == "booking.propose" else "consumed_by_operation"
	row = frappe.db.get_value("AI Confirmation", {field: op.name}, ["contact", "customer"], as_dict=True)
	if not row:
		return
	session = frappe.db.get_value(
		"AI Session", session_id, ["verified_contact", "verified_customer"], as_dict=True
	)
	contact = session.verified_contact if session else None
	customer = session.verified_customer if session else None
	if (row.contact and row.contact != contact) or (row.customer and row.customer != customer):
		raise NotFound("operation_not_visible")


@ai_method(roles=GET_OPERATION_ROLES, methods=("GET",), fields={"operation_id": text(1, 140)})
def get_operation(operation_id: str) -> Outcome:
	"""Outcome and safe result of an operation the caller owns in its current session, or (S8) of any
	operation for a supervisor. Everything else answers 404 ``not_found`` (no existence leak)."""
	req = current_request()
	supervisor = req is not None and req.role == SUPERVISOR_ROLE
	# The caller's session is resolved BEFORE the lookup, so a session refusal never depends on
	# whether the requested operation exists.
	session_id = None if supervisor else caller_session_id()
	op = frappe.db.get_value("AI Operation", operation_id, OPERATION_FIELDS, as_dict=True)
	if op is None:
		raise NotFound("operation_not_found")
	if not supervisor and (op.principal_id != frappe.session.user or op.session_id != session_id):
		raise NotFound("operation_not_visible")
	if not supervisor and op.kind.startswith("booking."):
		_require_same_party(op, session_id)
	return Outcome(ENVELOPE_STATUS.get(op.status, "unknown"), operation_data(op), op.name)
