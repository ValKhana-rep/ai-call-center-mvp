"""Customer verification: the model tool and the non-LLM code entry (docs/12 §1.5; docs/04).

Two separate paths share one per-session :class:`VerificationState`:

- :class:`VerificationTools` — the model-facing logic behind the ``verify_customer`` and
  ``check_verification`` function tools. ``verify_customer`` takes the caller's contact reference
  (a business argument) and starts a challenge with the conversational client; the challenge ID is
  held here and never shown to the model. The model only ever sees fixed, non-revealing results:
  the same text for an existing and an unknown contact, and no attempt counts (the contract
  returns none).
- :class:`VerificationEntry` — **not a tool.** The keypad/form component (the test harness in this
  pilot) that accepts the code the caller enters and calls ``complete_verification`` with the
  separate trusted-runtime client. On success it adopts the rotated session credential in one
  step, so every later request carries the new credential and the old one is never sent again.
  :meth:`VerificationEntry.simulated_delivery` is the pilot's simulated trusted channel (S2): it
  reads the server-generated code once through ``read_verification_token`` for the simulated
  caller device. Nothing is ever sent to the customer by SMS, email or WhatsApp.

The code is compared by the server (constant time, with the failure budget per contact reference
across challenges and sessions); the runtime never compares or counts locally, so no attempt can
bypass the budget. Codes, challenge IDs and credentials are held as :class:`Secret` and never reach
the model, a tool schema, a tool result, a repr or a log line.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal

from receptionist.booking import TRUSTED_RUNTIME_PRINCIPAL, Clock, _timestamp, utc_now
from receptionist.contract import (
    UNCERTAIN_MESSAGE,
    UNCERTAIN_STATUSES,
    CallOutcome,
    dump_tool_result,
    settles,
    tool_result,
)
from receptionist.frappe_client import FrappeClient, new_idempotency_key
from receptionist.secrets import Secret

logger = logging.getLogger("receptionist.verification")

VERIFY_METHOD: Final = "verification.verify_customer"
READ_METHOD: Final = "verification.read_verification_token"
COMPLETE_METHOD: Final = "verification.complete_verification"
CONTACT_REF_MAX: Final = 140  # docs/12 §1.5: contact_ref 1-140 characters
CODE_MAX: Final = 64  # docs/12 §1.5: verification_token 1-64 characters
ID_MAX: Final = 140

# The same text whether or not the reference matches a customer record (no existence hint).
CHALLENGE_STARTED_MESSAGE: Final = (
    "If these details match a customer record, a one-time code is delivered to the caller's "
    "device. Ask the caller to enter the code on their keypad or screen. Never ask them to say, "
    "spell or read out the code in the conversation."
)

VerificationView = Literal[
    "verified", "awaiting_code", "not_accepted", "expired", "not_verified", "pending_check"
]
VIEW_MESSAGES: Final[dict[str, str]] = {
    "verified": "The caller is verified for this call.",
    "awaiting_code": (
        "Waiting for the caller to enter the code on their keypad or screen. Do not ask for the "
        "code in the conversation."
    ),
    "not_accepted": (
        "The code was not accepted. The caller may enter it again on the keypad, or you may start "
        "verification again. Do not guess how many tries remain."
    ),
    "expired": "The code expired. You may start verification again if the caller wants to.",
    "not_verified": "The caller is not verified.",
    "pending_check": UNCERTAIN_MESSAGE,
}

EntryResult = Literal[
    "verified",  # the server verified the caller; the rotated credential is in use
    "rejected",  # not accepted (wrong, expired, used or locked: the server does not say which)
    "expired",  # the runtime's challenge expired before anything was sent
    "no_challenge",  # no verification is awaiting a code
    "invalid",  # empty or over-long input; nothing sent
    "session_ended",
    "failed",  # retryable failure; nothing was verified, the caller may enter the code again
    "unknown",  # outcome not confirmed; entering again replays the same request (same key)
]


@dataclass(eq=False, repr=False)
class _Challenge:
    challenge_id: Secret
    expires_at: datetime
    key: str = field(default_factory=new_idempotency_key)  # one per challenge (journal identity)
    # The code of a completion that was sent or is being sent and whose outcome is not final:
    # reserved BEFORE the first call is made, so no new challenge can replace this one meanwhile;
    # cleared only by a definite outcome.
    in_flight: Secret | None = None
    executing: bool = False  # a completion call is awaiting its response right now
    last: Literal["awaiting_code", "not_accepted", "expired"] = "awaiting_code"

    def __repr__(self) -> str:
        return f"_Challenge(last={self.last!r}, in_flight={self.in_flight is not None})"


class VerificationState:
    """At most one outstanding challenge per session; a new challenge replaces the previous one."""

    def __init__(self) -> None:
        self.challenge: _Challenge | None = None
        self.generation = 0

    def begin(self) -> int:
        """A new challenge request starts: a reply to an older one is stale from now on."""
        self.generation += 1
        return self.generation

    def __repr__(self) -> str:
        return f"VerificationState(challenge={self.challenge!r})"


def _result(view: VerificationView) -> str:
    status = "pending" if view == "pending_check" else "ok"
    return dump_tool_result(
        {"status": status, "verification": view, "message": VIEW_MESSAGES[view]}
    )


def _refusal(code: str) -> str:
    return dump_tool_result(tool_result(CallOutcome(method="", status="rejected", code=code)))


class VerificationTools:
    """Logic behind the verification function tools, one instance per session."""

    def __init__(
        self, client: FrappeClient, state: VerificationState, *, clock: Clock = utc_now
    ) -> None:
        self._client = client
        self._state = state
        self._clock = clock

    async def verify_customer(self, contact_ref: str) -> str:
        """Start a challenge for the caller's email or phone number (business argument only)."""
        ref = contact_ref.strip() if isinstance(contact_ref, str) else ""
        if not 1 <= len(ref) <= CONTACT_REF_MAX:
            return _refusal("invalid_arguments")
        current = self._state.challenge
        if current is not None and current.in_flight is not None:
            # A completion's outcome is still open: keep its challenge so the entry can recover
            # the rotated credential by replaying it.
            return _result("pending_check")
        ticket = self._state.begin()
        outcome = await self._client.call(VERIFY_METHOD, {"contact_ref": ref})
        reserved = self._state.challenge
        if self._state.generation != ticket or (reserved is not None and reserved.in_flight):
            # A newer challenge request started, or a completion was reserved (or has finished),
            # while this reply was on the wire: a stale reply is never published over the newer
            # state; the caller sees the current view instead.
            return self.check_verification()
        if outcome.succeeded:
            challenge_id = outcome.data.get("challenge_id")
            expires_at = _timestamp(outcome.data.get("expires_at"))
            if (
                not isinstance(challenge_id, str)
                or not 1 <= len(challenge_id) <= ID_MAX
                or expires_at is None
            ):
                return _refusal("invalid_response")
            self._state.challenge = _Challenge(Secret(challenge_id), expires_at)
            return dump_tool_result(
                {
                    "status": outcome.status,
                    "verification": "started",
                    "message": CHALLENGE_STARTED_MESSAGE,
                }
            )
        if outcome.code == "policy_refused":
            # SEC-02e: `verification_locked` is the only in-method refusal of verify_customer.
            return _refusal("verification_unavailable")
        return dump_tool_result(tool_result(outcome))

    def check_verification(self) -> str:
        """The runtime's current verification view (no server call, no counts, no codes)."""
        session = self._client.session
        if session.ended:
            return _refusal("session_ended")
        challenge = self._state.challenge
        if challenge is not None and challenge.in_flight is not None:
            return _result("pending_check")  # an open completion outranks an earlier verification
        if session.is_verified(self._clock()):
            return _result("verified")
        if challenge is None:
            return _result("not_verified")
        if challenge.last == "awaiting_code" and self._clock() >= challenge.expires_at:
            return _result("expired")
        return _result(challenge.last)


@dataclass(frozen=True)
class EntryView:
    """What the keypad/form shows: that a code is awaited, and until when. No challenge ID."""

    ref: str
    expires_at: datetime


class VerificationEntry:
    """The non-LLM code entry (keypad/form; the test harness in this pilot). Never a model tool.

    Uses the trusted-runtime principal's client, which shares the session with the conversational
    client; ``read_verification_token`` and ``complete_verification`` are sent without
    ``X-AI-Session`` (the server resolves the challenge's session and checks the caller started it).
    """

    def __init__(
        self,
        trusted: FrappeClient,
        state: VerificationState,
        *,
        clock: Clock = utc_now,
        on_code: Callable[[Secret], None] | None = None,
    ) -> None:
        if trusted.principal != TRUSTED_RUNTIME_PRINCIPAL:
            raise ValueError("verification entry needs the trusted-runtime principal")
        self._trusted = trusted
        self._state = state
        self._clock = clock
        self._on_code = on_code
        self._ref = uuid.uuid4().hex

    def pending(self) -> EntryView | None:
        challenge = self._state.challenge
        if challenge is None or self._trusted.session.ended:
            return None
        if challenge.in_flight is None and self._clock() >= challenge.expires_at:
            return None
        return EntryView(self._ref, challenge.expires_at)

    async def simulated_delivery(self) -> Secret | None:
        """The simulated trusted channel (S2): the code for the simulated caller device, once.
        ``None`` when there is nothing to deliver (unknown contact, already read, expired)."""
        challenge = self._state.challenge
        if challenge is None or self._trusted.session.ended:
            return None
        outcome = await self._trusted.call(
            READ_METHOD, {"challenge_id": challenge.challenge_id.reveal()}
        )
        code = outcome.data.get("verification_token") if outcome.succeeded else None
        if isinstance(code, Secret):
            self._note(code)
            return code
        return None

    async def submit(self, code: str) -> EntryResult:
        """Check the code the caller entered. The server compares it and counts failures."""
        session = self._trusted.session
        if session.ended:
            return "session_ended"
        challenge = self._state.challenge
        if challenge is None:
            return "no_challenge"
        entered = challenge.in_flight
        was_uncertain = entered is not None  # an earlier attempt may have landed
        if entered is None:
            text = code.strip() if isinstance(code, str) else ""
            if not 1 <= len(text) <= CODE_MAX:
                return "invalid"
            if self._clock() >= challenge.expires_at:
                challenge.last = "expired"
                return "expired"
            entered = Secret(text)
            self._note(entered)
        # else: an earlier completion's outcome is open; replay it (same key, same request) so the
        # server returns the rotated credential instead of verifying twice.
        if challenge.executing:
            return "unknown"  # the first call's response is pending: never a second one beside it
        challenge.in_flight = entered
        challenge.executing = True
        self._state.begin()  # a challenge reply still on the wire is stale from this moment
        try:
            outcome = await self._trusted.call(
                COMPLETE_METHOD,
                {
                    "challenge_id": challenge.challenge_id.reveal(),
                    "verification_token": entered.reveal(),
                },
                idempotency_key=challenge.key,
            )
        finally:
            challenge.executing = False
        if session.ended or outcome.code in ("session_expired", "session_ended"):
            # The session is over (the client ended it on `session_expired`, even when an earlier
            # lost attempt made the outcome `unknown`, or it ended while the reply was on the
            # wire): nothing is adopted, the completion is dropped and the entry reports it.
            challenge.in_flight = None
            session.end()
            return "session_ended"
        if outcome.succeeded and self._adopt(outcome.data):
            if self._state.challenge is challenge:  # not replaced while the reply was on the wire
                self._state.challenge = None
            return "verified"
        if outcome.succeeded or outcome.status in UNCERTAIN_STATUSES:
            challenge.in_flight = entered
            return "unknown"
        if was_uncertain and not settles(outcome):
            # An earlier attempt may have verified: this refusal does not say, so the saved code,
            # request and key stay reserved (the view stays `pending_check`).
            challenge.in_flight = entered
            return "unknown"
        challenge.in_flight = None
        if outcome.retryable:
            return "failed"
        challenge.last = "not_accepted"
        return "rejected"

    def _note(self, code: Secret) -> None:
        """Hand a code to the call hook (the transcript redaction). Never affects the result."""
        if self._on_code is None:
            return
        try:
            self._on_code(code)
        except Exception as exc:
            logger.warning("code hook failed (%s)", type(exc).__name__)

    def _adopt(self, data: dict[str, Any]) -> bool:
        """Bind the rotated credential and the verification expiry in one step."""
        token = data.get("session_token")
        session_id = data.get("session_id")
        expires_at = _timestamp(data.get("expires_at"))
        if (
            not isinstance(token, Secret)
            or not isinstance(session_id, str)
            or data.get("verified") is not True
            or expires_at is None
        ):
            return False
        name, dot, secret = token.reveal().partition(".")
        current = self._trusted.session.token
        if name != session_id or not dot or not secret:
            return False
        if current is not None and current.reveal().partition(".")[0] != session_id:
            return False  # a credential for another session is never adopted
        self._trusted.session.set(token, verified_until=expires_at)
        return True

    def __repr__(self) -> str:
        return f"VerificationEntry(principal={self._trusted.principal!r})"


class VerificationRuntime:
    """Per-session wiring: the model-facing tools and (with a trusted-runtime client) the entry."""

    def __init__(
        self,
        client: FrappeClient,
        trusted: FrappeClient | None = None,
        *,
        clock: Clock = utc_now,
        on_code: Callable[[Secret], None] | None = None,
    ) -> None:
        if trusted is not None and trusted.session is not client.session:
            raise ValueError("the trusted-runtime client must share the conversation's session")
        self.state = VerificationState()
        self.tools = VerificationTools(client, self.state, clock=clock)
        self.entry = (
            VerificationEntry(trusted, self.state, clock=clock, on_code=on_code)
            if trusted is not None
            else None
        )
