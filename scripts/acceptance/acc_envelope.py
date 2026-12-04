"""Pure parsing of AI method and Frappe responses. No I/O.

AI methods answer with the boundary envelope (``apps/ai_call_center/ai_call_center/boundary.py``):
``{"message": {"status": ..., "correlation_id": ..., "operation_id"?: ..., "data"?: {...}}}`` on
success and ``{"message": {"status": ..., "code": ..., "correlation_id": ..., "retryable": ...}}``
on
refusal. Native Frappe methods answer ``{"message": <value>}``. Everything here is a pure function
so
the parsing rules can be unit-tested without a network.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

# Envelope statuses that mean the method committed or answered successfully.
SUCCESS_STATUSES = frozenset({"ok", "committed"})
# Statuses the client produces itself (never returned by the server).
LOCAL_STATUSES = frozenset({"dry-run", "transport-error", "unparsed", "http-error"})

_MASKED_APPOINTMENT = re.compile(r"^APMT-.+-(\d{4})$")


class EnvelopeError(ValueError):
    """A response body does not have the shape the acceptance scripts expect."""


@dataclass(frozen=True)
class Envelope:
    """One parsed response. ``data`` is empty unless the method returned data."""

    http_status: int
    status: str
    code: str | None = None
    correlation_id: str | None = None
    operation_id: str | None = None
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def succeeded(self) -> bool:
        """True only for an HTTP 200 whose envelope status is a success status."""
        return self.http_status == 200 and self.status in SUCCESS_STATUSES

    def summary(self) -> str:
        """Short status line that never includes ``data`` (data can hold synthetic PII)."""
        parts = [f"http={self.http_status}", f"status={self.status}"]
        if self.code:
            parts.append(f"code={self.code}")
        if self.correlation_id:
            parts.append(f"correlation_id={self.correlation_id}")
        return " ".join(parts)


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def parse_envelope(http_status: int, body: str) -> Envelope:
    """Parse an AI-method response body. Never raises; malformed bodies become ``unparsed``."""
    try:
        payload: object = json.loads(body) if body.strip() else {}
    except json.JSONDecodeError:
        return Envelope(http_status=http_status, status="unparsed")
    if not isinstance(payload, dict):
        return Envelope(http_status=http_status, status="unparsed")
    message: object = payload.get("message", payload)
    if not isinstance(message, dict):
        return Envelope(http_status=http_status, status="unparsed")
    raw_status = message.get("status")
    if isinstance(raw_status, str) and raw_status:
        status = raw_status
    else:
        status = "http-error" if http_status >= 400 else "unparsed"
    raw_data = message.get("data")
    data: dict[str, Any] = dict(raw_data) if isinstance(raw_data, dict) else {}
    return Envelope(
        http_status=http_status,
        status=status,
        code=_optional_str(message.get("code")),
        correlation_id=_optional_str(message.get("correlation_id")),
        operation_id=_optional_str(message.get("operation_id")),
        data=data,
    )


def parse_count(http_status: int, body: str) -> int:
    """Parse a native ``frappe.client.get_count`` answer: ``{"message": <int>}``."""
    if http_status != 200:
        raise EnvelopeError(f"count request failed with http={http_status}")
    try:
        payload: object = json.loads(body)
    except json.JSONDecodeError as exc:
        raise EnvelopeError("count response is not JSON") from exc
    value: object = payload.get("message") if isinstance(payload, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise EnvelopeError("count response has no non-negative integer message")
    return value


def mask_appointment_name(name: str) -> str:
    """Mask an Appointment name (``APMT-<customer>-NNNN``) to ``APMT-<redacted>-NNNN``.

    docs/08 requires masked names in evidence. A name that does not match the naming series is
    replaced entirely, so an unexpected format cannot leak a customer name.
    """
    match = _MASKED_APPOINTMENT.match(name)
    if match is None:
        return "<redacted-appointment>"
    return f"APMT-<redacted>-{match.group(1)}"


# Boundary codes that mean "authorization refused this principal for this method"
# (``apps/ai_call_center/ai_call_center/boundary.py``: ``Forbidden`` and ``PolicyRefused``, both
# HTTP 403). ``unauthenticated`` / ``session_expired`` (401) mean the credential or session was not
# accepted, which proves nothing about policy, so they are NOT refusals for an envelope method.
AUTHORIZATION_REFUSAL_CODES = frozenset({"forbidden", "policy_refused"})
NATIVE_REFUSAL_HTTP = (401, 403)


def classify_refusal(envelope: Envelope) -> tuple[bool, str]:
    """Decide whether an AI-method answer is an explicit authorization refusal.

    Returns ``(refused, classification)``. Only HTTP 403 with a boundary refusal code counts.
    A success, a 400 validation error, any 5xx, a timeout or transport error, a 404 or an
    unparsed body is NOT a refusal: the probe did not reach (or did not prove) the policy decision.
    """
    if envelope.succeeded:
        return False, "unexpected-success"
    if envelope.status in LOCAL_STATUSES - {"http-error"} and envelope.http_status == 0:
        return False, "transport-error"
    if envelope.http_status >= 500:
        return False, "server-error"
    if envelope.http_status == 403 and envelope.code in AUTHORIZATION_REFUSAL_CODES:
        return True, "refused"
    if envelope.http_status == 400:
        return False, "bad-request"
    return False, "other"


def classify_native_refusal(http_status: int) -> tuple[bool, str]:
    """A native (non-envelope) path is refused only by HTTP 401 or 403 from Frappe itself."""
    if http_status in NATIVE_REFUSAL_HTTP:
        return True, "refused"
    if http_status == 0:
        return False, "transport-error"
    if http_status >= 500:
        return False, "server-error"
    if http_status == 400:
        return False, "bad-request"
    if 200 <= http_status < 300:
        return False, "unexpected-success"
    return False, "other"
