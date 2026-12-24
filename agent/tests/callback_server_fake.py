"""In-process fake of the G1 server rows the worker uses in S1-4c G2 (desk-methods.md section 4a).

``ticket.set_callback_details`` (trusted runtime only, keyed, one save per ticket) and
``ticket.escalate`` for the one message (receptionist principal). An ``httpx2.MockTransport``
handler. Each request is recorded as an :class:`Attempt` (principal, method, key, body), so a test
can prove the exact key and body of every attempt.

The next answers of the set-details method come from ``plan``, one entry per request, consumed in
order; once the plan is empty the answer is ``commit``. The entries:

- ``commit``: stored once per ticket; the same key with the same body replays; the same key with
  other values is 409 ``idempotency_conflict``; a second save of the ticket under another key is
  403 ``policy_refused``.
- ``commit_then_timeout``: the save is stored, then the transport times out (a lost answer).
- ``timeout_before``: the transport times out; nothing is stored.
- ``hold_timeout``: waits for :attr:`CallbackSite.release`, then the transport times out (a
  request that is on its way when a stop lands). Stage 2d.
- ``hold``: waits until :attr:`CallbackSite.release` is set, then commits (stop and cancel tests).
- ``in_progress``: 409 ``operation_in_progress`` (retryable); nothing stored.
- ``refuse``: 403 ``policy_refused``. ``invalid``: 400 ``invalid_request``. ``conflict``: 409
  ``idempotency_conflict``. ``error``: 500 ``internal_error``. ``expired``: 401
  ``session_expired``. ``store_then_500``: the save is stored, then 500 ``internal_error`` (the
  commit call itself raised). Stage 2f.
- ``gate`` (both methods): waits for :attr:`CallbackSite.release`, then does what
  :attr:`CallbackSite.answer` (or ``escalate_answer``) says, so a test chooses the answer while the
  request is on its way. Stage 2e.

Made-up values only. The fake is a test double, not a substitute for the pinned-site Frappe tests.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

import httpx2

from receptionist.config import ApiCredential
from receptionist.secrets import Secret

BASE_URL = "https://fake.invalid"
TRUSTED_PRINCIPAL = "ai-trusted-runtime"
RECEPTIONIST_PRINCIPAL = "ai-receptionist"
SET_METHOD = "ai_call_center.api.ticket.set_callback_details"
ESCALATE_METHOD = "ai_call_center.api.ticket.escalate"
ERROR_ANSWERS: dict[str, tuple[int, str, str, bool]] = {
    # behaviour: (HTTP status, envelope status, code, retryable)
    "refuse": (403, "rejected", "policy_refused", False),
    "invalid": (400, "rejected", "invalid_request", False),
    "conflict": (409, "rejected", "idempotency_conflict", False),
    "in_progress": (409, "rejected", "operation_in_progress", True),
    "error": (500, "failed", "internal_error", True),
    "expired": (401, "rejected", "session_expired", False),
}
TIMEOUT_BEHAVIOURS = frozenset({"commit_then_timeout", "timeout_before"})


def trusted_credential() -> ApiCredential:
    return ApiCredential(
        TRUSTED_PRINCIPAL, Secret("MARKER-trusted-key"), Secret("MARKER-trusted-secret")
    )


def receptionist_credential() -> ApiCredential:
    return ApiCredential(
        RECEPTIONIST_PRINCIPAL,
        Secret("MARKER-receptionist-key"),
        Secret("MARKER-receptionist-secret"),
    )


@dataclass(frozen=True)
class Attempt:
    principal: str
    method: str
    key: str | None
    body: dict[str, Any] = field(compare=True)


@dataclass
class CallbackSite:
    plan: list[str] = field(default_factory=list)
    escalate_plan: list[str] = field(default_factory=list)
    attempts: list[Attempt] = field(default_factory=list)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    saved: dict[str, dict[str, Any]] = field(default_factory=dict)  # ticket -> body (the one save)
    replays: dict[str, tuple[dict[str, Any], dict[str, Any]]] = field(default_factory=dict)
    escalations: list[dict[str, Any]] = field(default_factory=list)
    answer: str = "commit"  # what a ``gate`` save answers once released
    escalate_answer: str = "commit"  # the same for a ``gate`` message

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self._handle)

    def methods(self, principal: str, method: str) -> list[Attempt]:
        return [a for a in self.attempts if a.principal == principal and a.method == method]

    async def _handle(self, request: httpx2.Request) -> httpx2.Response:
        method = request.url.path.split("/api/method/", 1)[-1]
        principal = _principal_of(request.headers.get("Authorization", ""))
        key = request.headers.get("Idempotency-Key")
        body = json.loads(request.content or b"{}")
        self.attempts.append(Attempt(principal, method, key, dict(body)))
        if method == SET_METHOD:
            return await self._set(principal, key, body)
        if method == ESCALATE_METHOD:
            return await self._escalate(principal, body)
        return _envelope(404, "rejected", "not_found")

    async def _set(self, principal: str, key: str | None, body: dict[str, Any]) -> httpx2.Response:
        behaviour = self.plan.pop(0) if self.plan else "commit"
        if principal != TRUSTED_PRINCIPAL:
            return _envelope(403, "rejected", "policy_refused")  # the receptionist is refused
        if behaviour == "gate":
            await self.release.wait()
            behaviour = self.answer
        if behaviour == "timeout_before":
            raise httpx2.ReadTimeout("fake timeout before the server acted")
        if behaviour == "hold_timeout":
            await self.release.wait()
            raise httpx2.ReadTimeout("fake timeout after a held attempt")
        if behaviour == "hold":
            await self.release.wait()
            behaviour = "commit"
        if behaviour == "commit_hold":
            # the server stores the save, then its answer waits for `release` (a late answer)
            response = self._store(key, body)
            await self.release.wait()
            return response
        if behaviour == "store_then_500":
            self._store(key, body)
            return _envelope(500, "failed", "internal_error", retryable=True)
        if behaviour in ERROR_ANSWERS:
            status, envelope, code, retryable = ERROR_ANSWERS[behaviour]
            return _envelope(status, envelope, code, retryable=retryable)
        if behaviour not in ("commit", "commit_then_timeout"):
            raise ValueError("unknown fake behaviour")
        response = self._store(key, body)
        if behaviour == "commit_then_timeout":
            raise httpx2.ReadTimeout("fake timeout after the server committed")
        return response

    def _store(self, key: str | None, body: dict[str, Any]) -> httpx2.Response:
        ticket = str(body.get("ticket_id"))
        if key is not None and key in self.replays:
            stored_body, stored = self.replays[key]
            if stored_body != body:
                return _envelope(409, "rejected", "idempotency_conflict")
            return _committed(stored)  # the same key with the same body replays
        if ticket in self.saved:
            return _envelope(403, "rejected", "policy_refused")  # one save per ticket, ever
        data = {"ticket_id": ticket, "saved": True}
        self.saved[ticket] = dict(body)
        if key is not None:
            self.replays[key] = (dict(body), data)
        return _committed(data)

    async def _escalate(self, principal: str, body: dict[str, Any]) -> httpx2.Response:
        behaviour = self.escalate_plan.pop(0) if self.escalate_plan else "commit"
        if principal != RECEPTIONIST_PRINCIPAL:
            return _envelope(403, "rejected", "policy_refused")
        if behaviour == "gate":
            await self.release.wait()
            behaviour = self.escalate_answer
        if behaviour == "timeout_before":
            raise httpx2.ReadTimeout("fake timeout before the server acted")
        if behaviour == "hold_timeout":
            await self.release.wait()
            raise httpx2.ReadTimeout("fake timeout after a held attempt")
        if behaviour == "hold":
            await self.release.wait()
            behaviour = "commit"
        if behaviour in ERROR_ANSWERS:
            status, envelope, code, retryable = ERROR_ANSWERS[behaviour]
            return _envelope(status, envelope, code, retryable=retryable)
        self.escalations.append(dict(body))
        data = {"ticket_id": "HD-TKT-MSG-0001", "handoff_status": "queued"}
        return _committed(data)


def _principal_of(authorization: str) -> str:
    if authorization.startswith("token MARKER-trusted-key:"):
        return TRUSTED_PRINCIPAL
    if authorization.startswith("token MARKER-receptionist-key:"):
        return RECEPTIONIST_PRINCIPAL
    return "unknown"


def _committed(data: dict[str, Any]) -> httpx2.Response:
    envelope = {"status": "committed", "correlation_id": "fake", "operation_id": "fake-op"}
    return httpx2.Response(200, json={"message": {**envelope, "data": data}})


def _envelope(status: int, envelope: str, code: str, *, retryable: bool = False) -> httpx2.Response:
    body = {"status": envelope, "code": code, "retryable": retryable, "correlation_id": "fake"}
    return httpx2.Response(status, json={"message": body})
