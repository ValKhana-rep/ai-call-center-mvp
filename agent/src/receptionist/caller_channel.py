"""The caller's runtime-only input channel: room RPC methods that bypass the LLM (REC-02 R10).

On a live LiveKit call the caller's browser (the simulated caller device) talks to the trusted
runtime through three RPC methods registered on the agent's local participant
(``rtc.LocalParticipant.register_rpc_method``). The request and the response travel only between
the caller's browser and this process: nothing here is added to the chat context, passed as a
tool argument or result, written to a log line or put into the call-log summary.

- :data:`RPC_STATE` — what is awaiting the caller: a verification code entry (``expires_at``
  only; no challenge ID and never a code) and/or a booking proposal to confirm (the runtime-local
  ``ref``, action, display summary, ``expires_at``; never the server's confirmation token).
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
RPC_CODE: Final = "receptionist.verification.submit"
RPC_CHOICE: Final = "receptionist.confirmation.answer"
RPC_METHODS: Final = (RPC_STATE, RPC_CODE, RPC_CHOICE)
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
# The one status that concerns the call and not one AI session: the server's verification is the
# call's, so a session that is no longer the adopted one may still say it (S1-4c F2).
CALL_WIDE_STATUSES: Final[frozenset[str]] = frozenset({"verified"})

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
    """Routes the caller's RPC requests to the trusted runtime components. Never a model tool.

    With no entry and no confirmation (no AI session is adopted, S1-4c F2) it answers as an empty
    store does: nothing pending, ``no_challenge`` and ``superseded``, with no server call.
    ``current`` tells whether this channel's AI session is still the adopted one: a status about a
    code or a choice is not told to a session that is no longer the one that asked.
    """

    def __init__(
        self,
        entry: VerificationEntry | None,
        confirmation: RuntimeConfirmation | None,
        caller_identity: Callable[[], str | None],
        *,
        notify: Notify | None = None,
        current: Callable[[], bool] | None = None,
    ) -> None:
        self._entry = entry
        self._confirmation = confirmation
        self._caller_identity = caller_identity
        self._notify = notify
        self._current = current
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
        entry = None if self._entry is None else self._entry.pending()
        choice = None if self._confirmation is None else self._confirmation.pending()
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

    async def _submit(self, payload: str) -> str:
        data = _payload(payload, {"code": str})
        if data is None or not 1 <= len(data["code"].strip()) <= CODE_MAX:
            return _reply("invalid")
        result = "no_challenge" if self._entry is None else await self._entry.submit(data["code"])
        self._tell(_CODE_STATUS.get(result))
        return _reply(result)

    async def _answer(self, payload: str) -> str:
        data = _payload(payload, {"ref": str, "approved": bool})
        if data is None or not 1 <= len(data["ref"]) <= ID_MAX:
            return _reply("invalid")
        if self._confirmation is None:
            return _reply("superseded")  # the empty store's answer, no server call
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
        if status is None or self._notify is None:
            return
        if status not in CALL_WIDE_STATUSES and not self._still_current():
            return  # the session that asked is no longer the call's AI: it is not told
        self._notify(STATUS_INSTRUCTIONS[status])

    def _still_current(self) -> bool:
        if self._current is None:
            return True
        try:
            return self._current()
        except Exception as exc:  # unknown: the status is not told
            logger.warning("caller channel: current session unknown (%s)", type(exc).__name__)
            return False

    def __repr__(self) -> str:
        return "CallerChannel()"


class AdoptedAgent:
    """The one lookup of the call's AI (S1-4c F2; PR G2 uses the same helper): the agent of the AI
    session the supervisor has ADOPTED, or None while none is adopted (a session still starting, a
    closed one, staff on the call, a hold, a recovery starting, the end).

    ``session_of`` reads the supervisor's adopted session (its ``agent`` is the Receptionist).
    """

    def __init__(self, session_of: Callable[[], object | None]) -> None:
        self._session_of = session_of

    def agent(self) -> Any | None:
        return getattr(self._session_of(), "agent", None)

    def is_adopted(self, agent: object) -> bool:
        """Whether ``agent`` is the adopted session's agent right now (read at the call). No agent
        is never the adopted one, also while none is adopted."""
        return agent is not None and self.agent() is agent


class CallerRoute:
    """The one registration of the caller's RPC methods for the whole call (S1-4c F2).

    Each request looks up, once, the adopted agent (:class:`AdoptedAgent`). The request is answered
    by that agent's channel, used to its end; a session that is not adopted never answers. Its
    channel is created once per agent and keeps one answer lock, so answers to one proposal are
    serialized across requests, whichever request they come from.
    """

    def __init__(
        self,
        adopted: AdoptedAgent,
        caller_identity: Callable[[], str | None],
        *,
        notify: Notify | None = None,
    ) -> None:
        self._adopted = adopted
        self._caller_identity = caller_identity
        self._notify = notify
        self._empty = CallerChannel(None, None, caller_identity)
        self._last: tuple[Any, CallerChannel] | None = None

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

    def _channel(self) -> CallerChannel:
        agent = self._adopted.agent()  # the one lookup of this request
        if agent is None:
            return self._empty
        last = self._last
        if last is None or last[0] is not agent:
            channel = CallerChannel(
                agent.verification_entry,
                agent.customer_confirmation,
                self._caller_identity,
                notify=self._notify,
                current=lambda: self._is_adopted(agent),
            )
            last = (agent, channel)
            self._last = last
        return last[1]

    def _is_adopted(self, agent: Any) -> bool:
        try:
            return self._adopted.is_adopted(agent)
        except Exception:
            return False

    async def handle(self, method: str, caller_identity: str, payload: str) -> str:
        """One RPC request, answered by the adopted session's channel. Never raises."""
        try:
            channel = self._channel()
        except Exception as exc:  # the type only, as in CallerChannel.handle
            logger.error("caller channel: %s failed (%s)", method, type(exc).__name__)
            return _reply("failed")
        return await channel.handle(method, caller_identity, payload)

    def __repr__(self) -> str:
        return "CallerRoute()"
