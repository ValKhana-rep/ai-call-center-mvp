"""Typed async client for the ``ai_call_center`` tool API (docs/12 §2, §2.1).

- ``Authorization: token <key>:<secret>`` from the runtime's credential, never from the model.
- ``X-AI-Session`` is injected from the runtime's :class:`SessionContext` (except for the
  headerless methods, ``MethodSpec.session_header``); tool arguments can only ever become
  query/body fields, never headers. Once the context has ended nothing session-bound is sent.
- ``Idempotency-Key`` (keyed methods only) is generated once per logical call and reused on retry.
- 5 s timeout; bounded retry (one retry, same key) only for transport errors on keyed methods.
- Never raises for transport or contract errors and never logs credentials, the session token
  or request payloads: every outcome is a :class:`~receptionist.contract.CallOutcome`.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Final, cast

import httpx2

from receptionist.config import FRAPPE_TIMEOUT_SECONDS, ApiCredential
from receptionist.contract import (
    CORRELATION_HEADER,
    CREDENTIAL_FIELDS,
    ENVELOPE_STATUSES,
    ERROR_CODES,
    ERROR_STATUSES,
    IDEMPOTENCY_HEADER,
    PUBLISHED_METHODS,
    SESSION_HEADER,
    UNCERTAIN_STATUSES,
    CallOutcome,
    EnvelopeStatus,
    settles,
)
from receptionist.secrets import Secret

logger = logging.getLogger("receptionist.frappe")

MAX_ATTEMPTS_KEYED: Final = 2  # first attempt + one retry on a transport error (same key)
START_SESSION_METHOD: Final = "session.start_session"
IDEMPOTENCY_KEY_RE: Final = re.compile(r"[\x21-\x7e]{1,128}")


class SessionEndedError(RuntimeError):
    """A credential was bound to a session context that has already ended."""


class SessionContext:
    """The runtime-held ``AI Session`` credential and verification state. Only the trusted
    runtime (:mod:`receptionist.session_runtime`) binds or rotates it; never the model.

    ``verified_until`` is the runtime's view of the session's current verification (from
    ``complete_verification``'s ``expires_at``). It only gates what the tool layer sends; the
    server re-checks verification on every call and stays authoritative (OC-23).

    Once :meth:`end` is called (the runtime closed the session, or the server reported it ended or
    expired) the context is final: the credential and verification are dropped, no header is sent
    again and no new credential can be bound, so a new session is never started silently.
    """

    __slots__ = ("_ended", "_ever_verified", "_generation", "_token", "_verified_until")

    def __init__(
        self, token: Secret | None = None, *, verified_until: datetime | None = None
    ) -> None:
        self._token = token
        self._verified_until = verified_until
        self._ever_verified = verified_until is not None
        self._ended = False
        self._generation = 0

    def set(self, token: Secret | None, *, verified_until: datetime | None = None) -> None:
        """Bind a (new or rotated) credential; verification state is replaced, not kept. Both
        change in one synchronous step: no request built afterwards carries the old credential."""
        if self._ended:
            raise SessionEndedError("the session has ended")
        self._token = token
        self._verified_until = verified_until
        self._generation += 1
        if verified_until is not None:
            self._ever_verified = True  # a validated verification was adopted in this session

    def clear_verification(self) -> None:
        self._verified_until = None
        self._generation += 1

    @property
    def generation(self) -> int:
        """Identifies the credential and verification currently held: it changes whenever a
        credential is bound or rotated, the verification is cleared or the session ends. A request
        records it when it is sent; a late refusal clears local state only if it is unchanged."""
        return self._generation

    def clear_verification_if(self, generation: int) -> bool:
        """Drop the verified state only if it is still the one ``generation`` was read under
        (``ever_verified`` is never cleared). ``False``: a newer credential was adopted since."""
        if self._generation != generation:
            return False
        self.clear_verification()
        return True

    def end(self) -> None:
        self._token = None
        self._verified_until = None
        self._ended = True
        self._generation += 1

    @property
    def ended(self) -> bool:
        return self._ended

    @property
    def ever_verified(self) -> bool:
        """Whether a verification reply that passed the runtime's validation was adopted in this
        session (kept after the verification expires or the session ends): the only authoritative
        evidence of verification the call-log summary may report as "yes"."""
        return self._ever_verified

    def is_verified(self, now: datetime | None = None) -> bool:
        until = self._verified_until
        if self._token is None or until is None:
            return False
        return (now or datetime.now(UTC)) < until

    @property
    def token(self) -> Secret | None:
        return self._token

    def __repr__(self) -> str:
        return (
            f"SessionContext(bound={self._token is not None}, verified={self.is_verified()}, "
            f"ended={self._ended})"
        )


OutcomeObserver = Callable[[CallOutcome], None]
SendObserver = Callable[[str, str | None], None]


def new_idempotency_key() -> str:
    return uuid.uuid4().hex


class FrappeClient:
    """One principal's client. Use as an async context manager or call :meth:`aclose`."""

    def __init__(
        self,
        base_url: str,
        credential: ApiCredential,
        *,
        session: SessionContext | None = None,
        timeout_seconds: float = FRAPPE_TIMEOUT_SECONDS,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self._credential = credential
        self._session = session if session is not None else SessionContext()
        self._observers: list[OutcomeObserver] = []
        self._send_observers: list[SendObserver] = []
        self.timeout_seconds = timeout_seconds
        self._http = httpx2.AsyncClient(
            base_url=base_url,
            timeout=httpx2.Timeout(timeout_seconds),
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        )

    def __repr__(self) -> str:
        return f"FrappeClient(principal={self._credential.principal!r})"

    @property
    def principal(self) -> str:
        """The configured principal name (not a secret; e.g. ``ai-trusted-runtime``)."""
        return self._credential.principal

    @property
    def session(self) -> SessionContext:
        return self._session

    def add_observer(self, observer: OutcomeObserver) -> None:
        """Register a runtime callback that sees every outcome (e.g. session evidence)."""
        self._observers.append(observer)

    def add_send_observer(self, observer: SendObserver) -> None:
        """Register a callback told ``(method, idempotency_key)`` of every keyed call BEFORE its
        first network send (open before send; the outcome observers close on settle)."""
        self._send_observers.append(observer)

    async def __aenter__(self) -> FrappeClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    def _headers(
        self, idempotency_key: str | None, correlation_id: str, token: Secret | None
    ) -> dict[str, str]:
        headers = {
            "Authorization": self._credential.authorization(),
            "Accept": "application/json",
            CORRELATION_HEADER: correlation_id,
        }
        if token is not None:
            headers[SESSION_HEADER] = token.reveal()
        if idempotency_key is not None:
            headers[IDEMPOTENCY_HEADER] = idempotency_key
        return headers

    async def call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        max_attempts: int | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> CallOutcome:
        """Call a published method once (logically). ``idempotency_key`` is for the runtime only
        (e.g. resuming a logical call); tools never pass one. ``before_send`` runs at the moment
        the first request is handed to the transport: a caller that cannot retry an unkeyed call
        (the session end) learns whether the request may have left, and a cancel before that point
        leaves the call unsent."""
        max_attempts_limit = max_attempts
        spec = PUBLISHED_METHODS.get(method)
        if spec is None:
            raise ValueError("unpublished ai_call_center method")
        if not spec.keyed:
            idempotency_key = None
        elif idempotency_key is None:
            idempotency_key = new_idempotency_key()
        elif not IDEMPOTENCY_KEY_RE.fullmatch(idempotency_key):
            raise ValueError("invalid idempotency key")
        correlation_id = uuid.uuid4().hex
        if self._session.ended and method != START_SESSION_METHOD:
            # Never re-send a dropped credential and never fall back to "no session". This holds
            # for headerless methods too (they act on the session's challenge or outcome);
            # `start_session` alone creates a session, so it is the only method not bound to one.
            return self._observed(
                CallOutcome(
                    method=method,
                    status="rejected",
                    code="session_ended",
                    correlation_id=correlation_id,
                    attempts=0,
                ),
                idempotency_key,
            )
        if spec.keyed:
            for send_observer in self._send_observers:
                try:
                    send_observer(method, idempotency_key)
                except Exception as exc:  # evidence is best-effort: it never fails a call
                    logger.error("send observer failed (%s)", type(exc).__name__)
        fields = dict(params or {})
        # A caller that must re-check its own preconditions before every send (the handoff
        # completion) passes 1: the transport retry is then the caller's, with the same key.
        max_attempts = MAX_ATTEMPTS_KEYED if spec.keyed else 1
        if max_attempts_limit is not None:
            max_attempts = max(1, min(max_attempts, max_attempts_limit))
        attempt = 0
        ambiguous = False  # an earlier attempt of this logical call may have reached the server
        while True:
            attempt += 1
            # Read the credential per attempt: a retry after a rotation sends the new one.
            token = self._session.token if spec.session_header else None
            headers = self._headers(idempotency_key, correlation_id, token)
            if before_send is not None and attempt == 1:
                before_send()
            try:
                if spec.http_method == "GET":
                    response = await self._http.get(spec.path, params=fields, headers=headers)
                else:
                    response = await self._http.post(spec.path, json=fields, headers=headers)
            except httpx2.TransportError as error:
                timed_out = isinstance(error, httpx2.TimeoutException)
                logger.warning(
                    "ai_call_center transport failure",
                    extra={
                        "ai_method": method,
                        "attempt": attempt,
                        "error_type": type(error).__name__,
                        "correlation_id": correlation_id,
                    },
                )
                # A session that ended meanwhile (runtime close) is never contacted again, with or
                # without the session header: the keyed write stays uncertain instead of sending
                # a second attempt. (`start_session` runs before a session exists: its context is
                # not ended, so its replay is unaffected.)
                ambiguous = True
                if attempt < max_attempts and not self._session.ended:
                    continue
                return self._observed(
                    self._transport_outcome(method, spec.keyed, timed_out, correlation_id, attempt),
                    idempotency_key,
                )
            outcome = _parse(method, spec.keyed, response, correlation_id, attempt)
            if outcome.code == "session_expired" and method != START_SESSION_METHOD:
                # The server ended or expired the session (docs/12 §1.4): drop the credential and
                # the verification; later calls are refused client-side (`session_ended`). This
                # holds for the headerless methods too (they act on the session's challenge), and
                # before the ambiguity rewrite below: a business write may then still become
                # `unknown`, but the local session is over either way.
                self._session.end()
            if ambiguous and not settles(outcome) and outcome.status not in UNCERTAIN_STATUSES:
                # The first attempt may have executed and this answer does not say what became
                # of it (a rate limit, `operation_in_progress`, a 5xx, ...): still uncertain.
                outcome = CallOutcome(
                    method=method,
                    status="unknown",
                    correlation_id=outcome.correlation_id,
                    http_status=outcome.http_status,
                    attempts=attempt,
                )
            logger.info(
                "ai_call_center call",
                extra={
                    "ai_method": method,
                    "status": outcome.status,
                    "code": outcome.code,
                    "http_status": outcome.http_status,
                    "attempts": attempt,
                    "correlation_id": outcome.correlation_id,
                },
            )
            return self._observed(outcome, idempotency_key)

    def _observed(self, outcome: CallOutcome, idempotency_key: str | None) -> CallOutcome:
        # The key identifies the logical write for the runtime's evidence; it is not in the repr.
        outcome = replace(outcome, idempotency_key=idempotency_key)
        for observer in self._observers:
            try:
                observer(outcome)
            except Exception as exc:  # evidence is best-effort: it never fails a tool call
                logger.error("outcome observer failed (%s)", type(exc).__name__)
        return outcome

    @staticmethod
    def _transport_outcome(
        method: str, keyed: bool, timed_out: bool, correlation_id: str, attempts: int
    ) -> CallOutcome:
        if keyed:
            # The write may have happened: uncertain, never success and never "nothing written".
            return CallOutcome(
                method=method, status="unknown", correlation_id=correlation_id, attempts=attempts
            )
        return CallOutcome(
            method=method,
            status="failed",
            code="timeout" if timed_out else "transport_error",
            retryable=True,
            correlation_id=correlation_id,
            attempts=attempts,
        )


def _invalid(
    method: str, keyed: bool, response: httpx2.Response, correlation_id: str, attempts: int
) -> CallOutcome:
    if keyed:
        # An unparseable answer to a write (proxy page, truncated body) leaves the outcome open.
        return CallOutcome(
            method=method,
            status="unknown",
            correlation_id=correlation_id,
            http_status=response.status_code,
            attempts=attempts,
        )
    return CallOutcome(
        method=method,
        status="failed",
        code="invalid_response",
        correlation_id=correlation_id,
        http_status=response.status_code,
        attempts=attempts,
    )


def _wrap_credentials(data: dict[str, Any]) -> dict[str, Any]:
    """Credential and one-time-code fields become :class:`Secret` (or are dropped when unusable)
    before the outcome exists, so no repr, log line or tool result can contain them."""
    if not CREDENTIAL_FIELDS & data.keys():
        return data
    wrapped = dict(data)
    for name in CREDENTIAL_FIELDS & data.keys():
        value = wrapped.pop(name)
        if isinstance(value, str) and value:
            wrapped[name] = Secret(value)
    return wrapped


def _parse(
    method: str, keyed: bool, response: httpx2.Response, correlation_id: str, attempts: int
) -> CallOutcome:
    try:
        body = response.json()
    except ValueError:
        return _invalid(method, keyed, response, correlation_id, attempts)
    envelope = body.get("message") if isinstance(body, dict) else None
    status = envelope.get("status") if isinstance(envelope, dict) else None
    if (
        not isinstance(envelope, dict)
        or not isinstance(status, str)
        or status not in ENVELOPE_STATUSES
    ):
        return _invalid(method, keyed, response, correlation_id, attempts)
    typed_status = cast(EnvelopeStatus, status)  # checked against ENVELOPE_STATUSES above
    server_correlation = envelope.get("correlation_id")
    corr = server_correlation if isinstance(server_correlation, str) else correlation_id
    operation_id = envelope.get("operation_id")
    operation_id = operation_id if isinstance(operation_id, str) else None
    if typed_status in ERROR_STATUSES:
        code = envelope.get("code")
        code = code if isinstance(code, str) and code in ERROR_CODES else "unrecognized_error"
        return CallOutcome(
            method=method,
            status=typed_status,
            code=code,
            retryable=envelope.get("retryable") is True,
            correlation_id=corr,
            http_status=response.status_code,
            attempts=attempts,
        )
    if typed_status in UNCERTAIN_STATUSES:
        return CallOutcome(
            method=method,
            status=typed_status,
            operation_id=operation_id,
            correlation_id=corr,
            http_status=response.status_code,
            attempts=attempts,
        )
    data = envelope.get("data")
    if response.status_code != 200 or not isinstance(data, dict):
        return _invalid(method, keyed, response, correlation_id, attempts)
    data = _wrap_credentials(data)
    return CallOutcome(
        method=method,
        status=typed_status,
        data=data,
        operation_id=operation_id,
        correlation_id=corr,
        http_status=response.status_code,
        attempts=attempts,
    )
