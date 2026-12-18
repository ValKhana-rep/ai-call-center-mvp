"""The caller's runtime-only input channel: room RPC methods that bypass the LLM (REC-02 R10).

On a live LiveKit call the caller's browser (the simulated caller device) talks to the trusted
runtime through four RPC methods registered on the agent's local participant
(``rtc.LocalParticipant.register_rpc_method``). The request and the response travel only between
the caller's browser and this process: nothing here is added to the chat context, passed as a
tool argument or result, written to a log line or put into the call-log summary.

- :data:`RPC_STATE` — what is awaiting the caller: a verification code entry (``expires_at``
  only; no challenge ID) and/or a booking proposal to confirm (the runtime-local ``ref``, action,
  display summary, ``expires_at``; never the server's confirmation token).
- :data:`RPC_DELIVER` — the pilot's simulated trusted delivery (S2): the runtime reads the
  server-generated code once (``read_verification_token``, trusted-runtime credential) and hands it
  to the caller's device. Nothing is sent by SMS, email or WhatsApp.
- :data:`RPC_CODE` — the code the caller enters, passed straight to :class:`VerificationEntry`.
- :data:`RPC_CHOICE` — the caller's answer to the pending proposal named by its ``ref``, passed
  straight to :class:`RuntimeConfirmation`, which sends the confirmation token it holds; a
  ``ref`` for another, superseded or expired proposal is refused, so the confirmation is bound to
  the exact action and target.

Every request must come from the participant the session is linked to (the caller); anything
else, an oversize or malformed payload, or an unknown field is refused without calling the
server. The model only ever learns fixed, non-secret status through ``notify``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Final, Protocol

from livekit import rtc

from receptionist.booking import RuntimeConfirmation
from receptionist.verification import CODE_MAX, ID_MAX, VerificationEntry

logger = logging.getLogger("agent.caller_channel")

RPC_STATE: Final = "receptionist.state"
RPC_DELIVER: Final = "receptionist.verification.deliver"
RPC_CODE: Final = "receptionist.verification.submit"
RPC_CHOICE: Final = "receptionist.confirmation.answer"
RPC_METHODS: Final = (RPC_STATE, RPC_DELIVER, RPC_CODE, RPC_CHOICE)
PAYLOAD_MAX: Final = 512  # bytes; a code is at most 64 characters, a ref 140

# Fixed, non-secret status the model may hear (never a code, ref, token or count).
STATUS_INSTRUCTIONS: Final[dict[str, str]] = {
    "verified": (
        "Runtime status: the caller's verification completed. Call check_verification, then "
        "continue helping the caller."
    ),
    "not_accepted": (
        "Runtime status: the code the caller entered was not accepted. The caller may enter it "
        "again on their screen. Never ask for the code in the conversation."
    ),
    "expired": (
        "Runtime status: the caller's verification code expired. Offer to start verification again."
    ),
    "confirmed": (
        "Runtime status: the caller confirmed the proposed choice on their screen. Call the "
        "matching action once with exactly the proposed details."
    ),
    "declined": (
        "Runtime status: the caller declined the proposed choice on their screen. Nothing was "
        "booked or changed. Ask what they would like instead."
    ),
    "confirmation_expired": (
        "Runtime status: the proposal expired before the caller confirmed it. Nothing was booked "
        "or changed. Check availability again before proposing anew."
    ),
}
_CODE_STATUS: Final[dict[str, str]] = {
    "verified": "verified",
    "rejected": "not_accepted",
    "expired": "expired",
}
_CHOICE_STATUS: Final[dict[str, str]] = {
    "confirmed": "confirmed",
    "declined": "declined",
    "expired": "confirmation_expired",
}

Notify = Callable[[str], None]
RpcHandler = Callable[[rtc.RpcInvocationData], Awaitable[str]]


class RpcRegistry(Protocol):
    """The part of ``rtc.LocalParticipant`` the channel uses."""

    def register_rpc_method(self, method_name: str, handler: RpcHandler) -> Any: ...

    def unregister_rpc_method(self, method: str) -> None: ...


def _reply(result: str, **fields: Any) -> str:
    return json.dumps({"result": result, **fields}, separators=(",", ":"))


def _payload(raw: object, fields: dict[str, type]) -> dict[str, Any] | None:
    """A JSON object with exactly ``fields`` (types checked), else ``None``. An empty payload is
    accepted when no fields are expected."""
    if not isinstance(raw, str) or len(raw.encode("utf-8", "replace")) > PAYLOAD_MAX:
        return None
    if not fields and raw.strip() in ("", "{}"):
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or set(data) != set(fields):
        return None
    for name, kind in fields.items():
        # Exact type: bool is an int subclass, and a number is never a code.
        if type(data[name]) is not kind:
            return None
    return data


def pin_first_identity(
    source: Callable[[], str | None], *, on_pinned: Callable[[str], None] | None = None
) -> Callable[[], str | None]:
    """The first identity ``source`` reports, for good: a different participant linked later is
    never served (the code and the proposal belong to the first caller).

    ``on_pinned`` runs once, with that identity, at the moment it is pinned: the worker uses it
    (the worker's room options) to bind the SDK's audio input to the same participant
    (``bind_input_to_caller``). Without a callback this only remembers the identity and binds
    nothing. With the binding, a cleared link leaves the model with no audio source, never the
    next participant, until the caller reconnects with the same identity."""
    pinned: str | None = None

    def identity() -> str | None:
        nonlocal pinned
        if pinned is None:
            pinned = source()
            if pinned is not None and on_pinned is not None:
                on_pinned(pinned)
        return pinned

    return identity


def pin_when_linked(room: Any, pinned: Callable[[], str | None]) -> None:
    """Pin the caller when the SDK links the participant, not when the first RPC arrives.

    ``pinned`` is read now (a caller who joined first) and on every ``participant_connected`` and
    ``connection_state_changed`` event, immediately and once more on the next loop iteration.
    Register this right AFTER the SDK's own room listeners (``RoomIO.start`` registers them), so
    that for a participant who joins by event the read follows the SDK's link inside the same
    synchronous emit; a participant already in the room when the worker connects is linked by the
    SDK's init task one loop turn after the connect event, which the deferred read follows.
    Residual window: if the SDK links A, clears A and links B within one loop turn before either
    read, B is pinned (the SDK exposes no record of its first link)."""

    def observe(*_: object) -> None:
        pinned()
        with contextlib.suppress(RuntimeError):  # no running loop: the immediate read is all
            asyncio.get_running_loop().call_soon(pinned)

    room.on("participant_connected", observe)
    room.on("connection_state_changed", observe)
    pinned()


class CallerChannel:
    """Routes the caller's RPC requests to the trusted runtime components. Never a model tool."""

    def __init__(
        self,
        entry: VerificationEntry,
        confirmation: RuntimeConfirmation,
        caller_identity: Callable[[], str | None],
        *,
        notify: Notify | None = None,
    ) -> None:
        self._entry = entry
        self._confirmation = confirmation
        self._caller_identity = caller_identity
        self._notify = notify
        self._answering = asyncio.Lock()

    def register(self, participant: RpcRegistry) -> None:
        for method in RPC_METHODS:
            participant.register_rpc_method(method, self._rpc_handler(method))

    def unregister(self, participant: RpcRegistry) -> None:
        for method in RPC_METHODS:
            participant.unregister_rpc_method(method)

    def _rpc_handler(self, method: str) -> RpcHandler:
        async def handler(data: rtc.RpcInvocationData) -> str:
            return await self.handle(method, data.caller_identity, data.payload)

        return handler

    async def handle(self, method: str, caller_identity: str, payload: str) -> str:
        """One RPC request. Always answers with a small JSON object; never raises (the SDK would
        log the exception) and never logs the payload or an exception text (either could carry
        the code)."""
        try:
            caller = self._caller_identity()
            if caller is None or caller_identity != caller:
                logger.warning("caller channel: request from a non-caller participant ignored")
                return _reply("forbidden")
            if method == RPC_STATE:
                return self._state(payload)
            if method == RPC_DELIVER:
                return await self._deliver(payload)
            if method == RPC_CODE:
                return await self._submit(payload)
            if method == RPC_CHOICE:
                return await self._answer(payload)
            return _reply("unsupported")
        except Exception as exc:  # the type only: the text could carry a secret
            logger.error("caller channel: %s failed (%s)", method, type(exc).__name__)
            return _reply("failed")

    def _state(self, payload: str) -> str:
        if _payload(payload, {}) is None:
            return _reply("invalid")
        entry = self._entry.pending()
        choice = self._confirmation.pending()
        return _reply(
            "ok",
            verification=None if entry is None else {"expires_at": entry.expires_at.isoformat()},
            confirmation=None
            if choice is None
            else {
                "ref": choice.ref,
                "action": choice.action,
                "summary": choice.display_summary,
                "expires_at": choice.expires_at.isoformat(),
            },
        )

    async def _deliver(self, payload: str) -> str:
        if _payload(payload, {}) is None:
            return _reply("invalid")
        code = await self._entry.simulated_delivery()
        if code is None:
            return _reply("none")
        # The only place the code leaves the runtime: to the caller's own device (S2).
        return _reply("delivered", code=code.reveal())

    async def _submit(self, payload: str) -> str:
        data = _payload(payload, {"code": str})
        if data is None or not 1 <= len(data["code"].strip()) <= CODE_MAX:
            return _reply("invalid")
        result = await self._entry.submit(data["code"])
        self._tell(_CODE_STATUS.get(result))
        return _reply(result)

    async def _answer(self, payload: str) -> str:
        data = _payload(payload, {"ref": str, "approved": bool})
        if data is None or not 1 <= len(data["ref"]) <= ID_MAX:
            return _reply("invalid")
        async with self._answering:
            # One answer at a time: `before` must be read after any earlier answer has settled,
            # or two concurrent deliveries of one choice would both be announced.
            before = self._confirmation.pending()
            result = await self._confirmation.record(data["ref"], approved=data["approved"])
            # Announce only a change this answer made: a duplicate delivery of a recorded choice
            # is answered again but not announced twice ("expired" always drops the proposal).
            if result == "expired" or (before is not None and before.ref == data["ref"]):
                self._tell(_CHOICE_STATUS.get(result))
        return _reply(result)

    def _tell(self, status: str | None) -> None:
        if status is not None and self._notify is not None:
            self._notify(STATUS_INSTRUCTIONS[status])

    def __repr__(self) -> str:
        return "CallerChannel()"
