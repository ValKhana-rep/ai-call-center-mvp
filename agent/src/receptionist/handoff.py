"""Browser human handoff, agent side (HANDOFF-01; docs/12 §1.10). Trusted runtime only, not a tool.

A staff member who takes a call holds a short-lived, single-use *handoff token* issued by the
server (``handoff.request_grant``, under the staff member's own Frappe credential). This module
turns it into a human in the LiveKit room and into a completed handoff:

1. :meth:`HandoffRuntime.present` — the staff page hands the token to the worker's opt-in
   endpoint (:mod:`receptionist.handoff_endpoint`). The runtime validates it with the
   trusted-runtime credential (``handoff.validate``, non-consuming) and, only on success, mints a
   LiveKit room token for exactly the validated ``staff_user`` identity, for this call's room, with
   no publish right at mint (the worker grants the microphone server-side after the floor check).
   Every refusal answers ``None``: the caller learns nothing.
2. The runtime watches the room. Only when the participant whose identity equals the validated
   ``staff_user`` is *successfully connected* does it call ``handoff.complete``, with a stable
   idempotency key. "Successfully connected" is defined by :func:`audio_is_live` and held for
   :data:`HOLD_SECONDS`: the participant is in the room, is a standard participant, and has a
   microphone track that this worker has subscribed to and that is not muted. Joining alone, or
   joining without publishing audio, never completes a handoff.
3. Only a ``committed`` answer (``handoff_status`` ``transferred``, same staff user) counts. Then
   :func:`finish_handover` silences and closes the AI session and runs the normal end-of-call path
   (``end_session``, once; the call log is ended before it). A refused ``complete`` leaves the AI
   handling the call, removes the human from the room and tells the model only a fixed status; an
   answer that stays uncertain after bounded retries (same key) is never claimed either way.

Nothing secret reaches the model: the handoff token and the room token live only in
:class:`~receptionist.secrets.Secret` wrappers inside this module and the endpoint; the model is
told fixed sentences only; no log line carries a token, an identity or a payload.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import json
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import Any, Final, Protocol

from livekit import api, rtc
from livekit.protocol.agent_dispatch import JRP_NEVER, RoomAgentDispatch
from livekit.protocol.room import RoomConfiguration

from receptionist import presence
from receptionist.booking import Clock, _timestamp, utc_now
from receptionist.config import HandoffSettings
from receptionist.contract import UNCERTAIN_STATUSES
from receptionist.frappe_client import FrappeClient
from receptionist.guest_contract import (
    AGENT_NAME,
    DEPARTURE_TIMEOUT_S,
    DISPATCH_META_VERSION,
    EMPTY_TIMEOUT_S,
    MAX_PARTICIPANTS,
    ROLE_ATTR,
)
from receptionist.hold_capability import CapabilityAdmission
from receptionist.secrets import Secret
from receptionist.session_runtime import SessionRuntime

logger = logging.getLogger("receptionist.handoff")

VALIDATE_METHOD: Final = "handoff.validate"
COMPLETE_METHOD: Final = "handoff.complete"
TOKEN_MAX: Final = 256  # server: `handoff.TOKEN_MAX`
ID_MAX: Final = 140
NAME_MAX: Final = 140

ROOM_TOKEN_TTL: Final = timedelta(minutes=5)  # the cap; the token never outlives its grant
MIN_ROOM_TOKEN_TTL: Final = timedelta(seconds=2)  # below this much grant time left: no token
EXPIRY_POLL_SECONDS: Final = 1.0  # how often a pending admission checks its own expiry
HOLD_SECONDS: Final = 3.0  # how long the human's audio must stay live before `complete`
MAX_PRESENTATIONS: Final = 10  # token presentations (valid or not) accepted per call
COMPLETE_ATTEMPTS: Final = 4  # logical attempts with ONE idempotency key
COMPLETE_RETRY_SECONDS: Final = 1.0
REMOVE_ATTEMPTS: Final = 3  # tries to remove one person from the room (first try included)
MAX_COMPLETION_CYCLES: Final = 3  # hold-and-complete cycles per grant (each: up to 4 sends)
FINISH_SAY_TIMEOUT: Final = 10.0

# The only text the model or the caller is given about a handoff. Fixed, non-secret, no identity.
HANDOVER_LINE: Final = "A colleague has joined the call. I will step away now."
STATUS_INSTRUCTIONS: Final[dict[str, str]] = {
    "refused": (
        "Runtime status: the transfer to a colleague could not be completed and nobody has taken "
        "over this call. Tell the caller briefly and keep helping, or offer a callback."
    ),
    "unconfirmed": (
        "Runtime status: whether a colleague has taken over this call could not be confirmed. "
        "Do not tell the caller that anyone has joined. Keep helping."
    ),
    "diverged": (
        "Runtime status: the colleague left the call before the transfer took hold, so nobody "
        "has taken over this call. Tell the caller briefly and keep helping, or offer a callback."
    ),
}

Notify = Callable[[str], None]
Remover = Callable[[str], Awaitable[None]]
# Called with True when the hold begins (the validated staff member's audio is live) and with False
# when it ends without a transfer (see :class:`ConversationHold`).
HoldChanged = Callable[[bool], None]


class PublicationView(Protocol):
    """The part of ``rtc.RemoteTrackPublication`` the watcher reads."""

    @property
    def kind(self) -> int: ...
    @property
    def source(self) -> int: ...
    @property
    def subscribed(self) -> bool: ...
    @property
    def muted(self) -> bool: ...
    @property
    def track(self) -> object | None: ...


class ParticipantView(Protocol):
    """The part of ``rtc.RemoteParticipant`` the watcher reads."""

    @property
    def identity(self) -> str: ...
    @property
    def kind(self) -> int: ...
    @property
    def track_publications(self) -> Mapping[str, PublicationView]: ...


class RoomView(Protocol):
    """The part of ``rtc.Room`` the watcher uses."""

    @property
    def remote_participants(self) -> Mapping[str, ParticipantView]: ...

    def on(self, event: Any, callback: Callable[..., Any]) -> Any: ...

    def off(self, event: Any, callback: Callable[..., Any]) -> Any: ...


ROOM_EVENTS: Final = (
    "connection_state_changed",
    "participant_connected",
    "participant_disconnected",
    "track_published",
    "track_unpublished",
    "track_subscribed",
    "track_unsubscribed",
    "track_muted",
    "track_unmuted",
)


def audio_is_live(participant: ParticipantView, staff_user: str) -> bool:
    """The definition of a successful human connection (conservative; all must hold at once):

    * the participant's identity equals the validated ``staff_user`` exactly;
    * it is a *standard* participant (not an agent, SIP, ingress or egress participant);
    * it publishes a microphone audio track;
    * this worker is subscribed to that track and has the track object (media can flow);
    * the track is not muted.

    :class:`HandoffRuntime` additionally requires the caller to still be in the call: a handoff
    to a room without the caller is never completed.
    """
    standard = rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD
    if participant.identity != staff_user or participant.kind != standard:
        return False
    return any(
        pub.kind == rtc.TrackKind.KIND_AUDIO
        and pub.source == rtc.TrackSource.SOURCE_MICROPHONE
        and pub.subscribed
        and pub.track is not None
        and not pub.muted
        for pub in participant.track_publications.values()
    )


def is_silent(participant: ParticipantView) -> bool:
    """The inverse of the live-audio test for a floor handover: no microphone track of the
    participant is subscribed, unmuted and available. Used to verify that a holder who lost the
    floor can no longer be heard before the floor is granted to someone else."""
    return not any(
        pub.kind == rtc.TrackKind.KIND_AUDIO
        and pub.source == rtc.TrackSource.SOURCE_MICROPHONE
        and pub.subscribed
        and pub.track is not None
        and not pub.muted
        for pub in participant.track_publications.values()
    )


@dataclass(frozen=True)
class Admission:
    """A validated grant: who may be admitted and the secret needed to complete it. The token
    never appears in a repr, log line or exception."""

    grant_id: str
    ticket_id: str
    staff_user: str
    display_name: str
    expires_at: datetime
    token: Secret = field(repr=False)


@dataclass(frozen=True)
class RoomGrant:
    """What the endpoint hands the staff page: a room token for exactly one identity."""

    room_token: Secret = field(repr=False)
    identity: str
    name: str


class RoomTokenMinter(Protocol):
    def mint(self, *, identity: str, name: str, room: str, ttl: timedelta) -> Secret: ...


class LiveKitTokenMinter:
    """Signs a LiveKit access token with the worker's own key and secret
    (``livekit.api.AccessToken``, livekit-api 1.2.3 ``access_token.py``).

    Staff tokens (this method) join ONE room as ONE identity and cannot publish: the worker grants
    the microphone server-side after the floor check. Not hidden, not an admin, no data publish."""

    def __init__(self, api_key: Secret, api_secret: Secret) -> None:
        self._key = api_key
        self._secret = api_secret

    def mint(self, *, identity: str, name: str, room: str, ttl: timedelta) -> Secret:
        grants = api.VideoGrants(
            room_join=True,
            room=room,
            can_publish=False,  # the worker grants the microphone later (tokens.md section 3)
            can_subscribe=True,
            can_publish_data=False,
            can_publish_sources=[],
            can_update_own_metadata=False,  # explicit (S1-3, W0 spike section 3)
        )
        token = (
            api.AccessToken(self._key.reveal(), self._secret.reveal())
            .with_identity(identity)
            .with_name(name)
            .with_kind("standard")
            .with_ttl(ttl)
            .with_grants(grants)
        )
        return Secret(token.to_jwt())

    def mint_guest(
        self,
        *,
        identity: str,
        room: str,
        reservation_ref: str,
        context_ref: str | None,
        ttl: timedelta,
        agent_name: str = AGENT_NAME,
        empty_timeout_s: int = EMPTY_TIMEOUT_S,
        departure_timeout_s: int = DEPARTURE_TIMEOUT_S,
        max_participants: int = MAX_PARTICIPANTS,
    ) -> Secret:
        """The guest's token (S1-3). It joins ONE room, publishes only the microphone, may send
        data, cannot update its own metadata, is not hidden and holds no admin, recorder or create
        grant. The token carries the room configuration (tokens.md section 4): the room name, one
        agent dispatch with JRP_NEVER so a dispatch is never repeated, a participant cap and the
        empty and departure timeouts. The dispatch metadata holds references only, the reservation
        and the context reference (or null), never chat text."""
        grants = api.VideoGrants(
            room_join=True,
            room=room,
            can_publish=True,
            can_subscribe=True,
            can_publish_data=True,
            can_publish_sources=["microphone"],
            can_update_own_metadata=False,
            hidden=False,
        )
        dispatch = RoomAgentDispatch(
            agent_name=agent_name,
            metadata=json.dumps(
                {"v": DISPATCH_META_VERSION, "reservation": reservation_ref, "ctx": context_ref},
                separators=(",", ":"),
            ),
            restart_policy=JRP_NEVER,
        )
        room_config = RoomConfiguration(
            name=room,
            empty_timeout=empty_timeout_s,
            departure_timeout=departure_timeout_s,
            max_participants=max_participants,
            agents=[dispatch],
        )
        token = (
            api.AccessToken(self._key.reveal(), self._secret.reveal())
            .with_identity(identity)
            .with_name("Guest")
            .with_kind("standard")
            .with_ttl(ttl)
            .with_attributes(dict(ROLE_ATTR))
            .with_grants(grants)
            .with_room_config(room_config)
        )
        return Secret(token.to_jwt())

    def __repr__(self) -> str:
        return "LiveKitTokenMinter()"


def livekit_minter(settings: HandoffSettings) -> LiveKitTokenMinter:
    return LiveKitTokenMinter(settings.livekit_api_key, settings.livekit_api_secret)


def _printable(value: str) -> str:
    return "".join(ch for ch in value if ch.isprintable())[:NAME_MAX].strip()


def _text(value: object, limit: int) -> str | None:
    if isinstance(value, str) and 1 <= len(value) <= limit and value == value.strip():
        return value
    return None


def completion_key(grant_id: str) -> str:
    """The stable ``Idempotency-Key`` of one grant's completion: the same grant always retries
    with the same key (the grant ID can exceed the key's 128 characters, so it is hashed)."""
    return "handoff-complete-" + hashlib.sha256(grant_id.encode()).hexdigest()[:32]


_ESCALATIONS = itertools.count(1)  # process-wide order in which this worker saw escalations

# The server's order of an escalation: the creation time and name of its AI Operation, the very
# keys the server sorts by when it picks the session of a ticket's latest escalation.
ServerOrder = tuple[str, str]
Rank = tuple[int, str, str, int]  # (has server order, creation, name, local order)


def server_order(operation_id: str | None, data: Mapping[str, Any]) -> ServerOrder | None:
    """The server's commit order of one escalation, from its trusted response (``operation_id``
    and ``operation_creation``), or ``None`` when the server did not report it."""
    creation = data.get("operation_creation")
    if isinstance(creation, str) and creation and operation_id:
        return creation, operation_id
    return None


class WarmTickets(set[str]):
    """The tickets one call escalated as ``warm_transfer``, with the order of each escalation.
    The server gives a grant to the session of a ticket's LATEST escalation (by AI Operation
    creation, then name), so several live calls can hold the same ticket while only the latest
    one can take a grant for it. The order kept here is the server's (``order`` of :meth:`add`),
    not the time this worker happened to process the response; the order this worker saw
    escalations in is only the fallback when the server reported none. Only :meth:`add` and
    :meth:`discard` are used by the tool layer."""

    def __init__(self) -> None:
        super().__init__()
        self._seen: dict[str, int] = {}
        self._orders: dict[str, ServerOrder] = {}

    def add(self, ticket_id: str, order: ServerOrder | None = None) -> None:
        super().add(ticket_id)
        self._seen[ticket_id] = next(_ESCALATIONS)
        if order is not None:
            current = self._orders.get(ticket_id)
            if current is None or order > current:  # responses can arrive out of commit order
                self._orders[ticket_id] = order

    def add_escalation(
        self, ticket_id: str, operation_id: str | None, data: Mapping[str, Any]
    ) -> None:
        """:meth:`add` with the order the server reported for this escalation's response."""
        self.add(ticket_id, server_order(operation_id, data))

    def discard(self, ticket_id: object) -> None:
        super().discard(ticket_id)
        if isinstance(ticket_id, str):
            self._seen.pop(ticket_id, None)
            self._orders.pop(ticket_id, None)

    def rank(self, ticket_id: str) -> Rank:
        order = self._orders.get(ticket_id)
        seen = self._seen.get(ticket_id, 0)
        return (0, "", "", seen) if order is None else (1, order[0], order[1], seen)


class HandoffRuntime:
    """One call's handoff state (trusted runtime). Never a model tool."""

    def __init__(
        self,
        trusted: FrappeClient,
        runtime: SessionRuntime,
        *,
        room_name: str,
        minter: RoomTokenMinter,
        on_transferred: Callable[[], Awaitable[None]],
        remove_participant: Remover | None = None,
        notify: Notify | None = None,
        on_hold: HoldChanged | None = None,
        release_gate: Callable[[Callable[[], None], Callable[[], bool]], None] | None = None,
        on_unshown: Callable[[str], None] | None = None,
        admission_mark: Callable[[str], int] = lambda _: 0,
        may_publish: Callable[[str], bool] | None = None,
        caller_present: Callable[[], bool] = lambda: True,
        warm_transfer_tickets: Callable[[], Collection[str]] = lambda: (),
        admitting: Callable[[], bool] = lambda: True,
        expiry_poll_seconds: float = EXPIRY_POLL_SECONDS,
        hold_seconds: float = HOLD_SECONDS,
        retry_seconds: float = COMPLETE_RETRY_SECONDS,
        max_presentations: int = MAX_PRESENTATIONS,
        clock: Clock = utc_now,
        admit: Callable[[str], Awaitable[bool]] | None = None,
        may_complete: Callable[[], bool] = lambda: True,
        on_late_commit: Callable[[int], Awaitable[bool]] | None = None,
        escalation: Callable[[], int] = lambda: 0,
    ) -> None:
        self._trusted = trusted
        self._runtime = runtime
        self._admitting = admitting
        # The call supervisor's admission (A01) for a validated staff identity; None keeps the
        # runtime's own checks only (the existing callers and tests).
        self._admit_staff = admit
        # The floor must be the staff member's before the handoff is completed (the supervisor).
        self._may_complete = may_complete
        # A commit this call does not take (diverged): the supervisor's row for it.
        self._on_late_commit = on_late_commit
        self._escalation = escalation
        self._room_name = room_name
        self._minter = minter
        self._on_transferred = on_transferred
        self._remove = remove_participant
        self._notify = notify
        self._on_hold = on_hold
        self._release_gate = release_gate
        # P-357: people whose admission is over and whose removal is not answered. The AI is not
        # released while one of them can be heard; ``_release_owed`` is the release that waits.
        self._dropping: set[str] = set()
        self._release_owed = False
        # Tells the supervisor that a person is not shown to be silent (its release gate).
        self._on_unshown = on_unshown
        self._admission_mark = admission_mark
        # Whether the supervisor may have this person's microphone on (then a mute is no silence).
        self._may_publish = may_publish
        # Whether the AI was last told to be silent, and the status note that waits for it.
        self._ai_held = False
        self._note: str | None = None
        # Withdrawals of an ungranted admission: a release asked for before one is void.
        self._withdrawals = 0
        self._held = False
        self._caller_present = caller_present
        self._warm_tickets = warm_transfer_tickets
        self._expiry_poll = expiry_poll_seconds
        self._expiry_task: asyncio.Task[None] | None = None
        self._joined = False  # the admitted identity has been seen in the room
        self._departed = False  # ... and has left again (the reconnect rule)
        self._withdrawn: set[str] = set()  # identities of withdrawn admissions
        self._removing: set[str] = set()
        self._withdrawn_grants: set[str] = set()  # grants withdrawn during this call
        self._reusable_grants: set[str] = set()  # ... whose person was seen to join and leave
        self._generation = 0  # bumped whenever the admission changes
        self._unconfirmed_grants: set[str] = set()  # grants with a send whose result is unknown
        # The staff user of the last committed `handoff.complete` (None until one committed).
        self.completed_staff_user: str | None = None
        self._closed = False
        self._conn_lost = False  # the room connection dropped since the last hold began
        self._cycles: dict[str, int] = {}
        self._hold = hold_seconds
        self._retry = retry_seconds
        self._max = max_presentations
        self._clock = clock
        self._lock = asyncio.Lock()
        self._room: RoomView | None = None
        self._admission: Admission | None = None
        # The last committed admission: the staff member whose capabilities the call accepts
        # while it is transferred (HC section 4). Kept after the handoff; dropped on reopen.
        self._completed: Admission | None = None
        self._presentations = 0
        self._hold_task: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._completing = False
        # Set when the staff member is seen to have left (confirmed) while a completion is pending:
        # this cycle sends nothing further (reset when each cycle starts).
        self._interrupted = asyncio.Event()
        self.transferred = False
        # The server committed `handoff.complete` for the newest admission, claimed or not.
        self.server_committed = False

    # --- 1. presentation ---------------------------------------------------------------------

    def escalation_rank(self, ticket_id: str) -> Rank | None:
        """``None`` when ``ticket_id`` is not one of this call's warm-transfer tickets, else how
        recent this call's escalation of it is, in the server's own order (higher = later; a
        call that does not record the order ranks lowest). The shared endpoint tries the call with
        the LATEST escalation of a ticket first, as the server does when it picks the session of a
        grant. Safe to read from the listener's thread (single reads of a set and a dict)."""
        tickets = self._warm_tickets()
        if ticket_id not in tickets:
            return None
        return tickets.rank(ticket_id) if isinstance(tickets, WarmTickets) else (0, "", "", 0)

    def accepting(self, ticket_id: str | None = None) -> bool:
        """Whether this call could admit a human now: its session is live, it has escalated a
        ticket as ``warm_transfer`` and nothing has settled yet. With ``ticket_id``, only when that
        ticket is one of this call's own. The shared endpoint
        (:class:`~receptionist.handoff_endpoint.HandoffRouter`) asks only calls that say yes."""
        tickets = self._warm_tickets()
        return (
            not self._closed
            and not self.transferred
            and not self._completing
            and self._admitting()
            and self._runtime.state == "active"
            and self._presentations < self._max
            and bool(tickets)
            and (ticket_id is None or ticket_id in tickets)
        )

    async def present(
        self,
        handoff_token: str,
        *,
        routed: bool = False,
        ticket_id: str | None = None,
        on_admitted: Callable[[], bool] | None = None,
    ) -> RoomGrant | None:
        """Validate a presented token and mint the staff member's room token; ``None`` for every
        refusal (unknown, wrong session, expired, consumed, capped, session ended, ...).

        ``routed``: the shared endpoint offers the token to several calls in turn; the server
        validates it against THIS call's session only, so a token that belongs to another call
        is refused here without using up this call's presentation cap. The cap is spent only by
        tokens this call's session actually owns.

        ``ticket_id``: the ticket the grant was issued for, as the staff page reports it. A call
        that did not escalate that ticket refuses without asking the server. It is a routing hint
        only: the server still validates the grant's session, owner and ticket.

        ``on_admitted`` is called once, synchronously, immediately before this call records the
        admission (and before any removal of a replaced person). It is the one decision shared with
        a caller that may give up: ``True`` means the admission is recorded and the outcome is final
        (the caller stops timing this method); ``False`` means the caller has already given up, so
        nothing is recorded and the token is refused, leaving the grant presentable again."""
        async with self._lock:
            if self._presentations >= self._max:
                return None
            if ticket_id is not None and ticket_id not in self._warm_tickets():
                return None
            if not routed:
                self._presentations += 1
            if (
                self._closed
                or self.transferred
                or self._completing
                or self._runtime.state != "active"
                or _text(handoff_token, TOKEN_MAX) is None
                or not handoff_token.isprintable()
            ):
                return None
            generation = self._generation
            outcome = await self._trusted.call(VALIDATE_METHOD, {"handoff_token": handoff_token})
            if outcome.status != "ok":
                return None
            if routed:
                self._presentations += 1  # a token this session owns: it counts against the cap
            if (
                self._closed
                or self.transferred
                or self._completing
                or self._runtime.state != "active"
                or self._generation != generation
            ):
                return None  # the reply is stale: the situation changed while it was in flight
            data = outcome.data
            grant_id = _text(data.get("grant_id"), ID_MAX)
            ticket_id = _text(data.get("ticket_id"), ID_MAX)
            staff_user = _text(data.get("staff_user"), ID_MAX)
            expires_at = _timestamp(data.get("expires_at"))
            display = data.get("display_name")
            if grant_id is None or ticket_id is None or staff_user is None or expires_at is None:
                return None
            # Authoritative before any room token exists: only a ticket THIS session escalated
            # as `warm_transfer` (from the trusted tool result) may admit a human, whatever the
            # server validated (a simulated transfer, callback or message never reaches the room).
            if ticket_id not in self._warm_tickets():
                return None
            remaining = expires_at - self._clock()
            if remaining < MIN_ROOM_TOKEN_TTL:
                return None  # too little grant time left to join: refuse, mint nothing
            if grant_id in self._withdrawn_grants and grant_id not in self._reusable_grants:
                return None  # withdrawn earlier in this call, and its person never left again
            current = self._admission
            if current is not None and current.grant_id == grant_id and not self._departed:
                # One admission per grant from the first mint: the credential is outstanding (not
                # yet used) or in use. The only reconnect: the admitted person joined and has left
                # again (departure seen) before completion; the grant is then presented once more.
                return None
            self.server_committed = False  # before the supervisor knows of this admission
            if self._admit_staff is not None:
                if not await self._admit_staff(staff_user):
                    return None  # the call supervisor refused the token request (A01 not taken)
                if self._closed or self.transferred or self._generation != generation:
                    return None  # the situation changed while the supervisor answered
            name = _printable(display) if isinstance(display, str) else ""
            name = name or staff_user
            try:
                room_token = self._minter.mint(
                    identity=staff_user,
                    name=name,
                    room=self._room_name,
                    ttl=min(remaining, ROOM_TOKEN_TTL),  # never beyond the grant expiry
                )
            except Exception as exc:  # the type only: the text could carry a credential
                logger.error("room token could not be minted (%s)", type(exc).__name__)
                return None
            previous = self._admission
            admission = Admission(
                grant_id, ticket_id, staff_user, name, expires_at, Secret(handoff_token)
            )
            if on_admitted is not None and not on_admitted():
                return None  # the caller gave up first: no admission is left behind
            self._admit(admission)
            if (
                previous is not None
                and previous.grant_id != grant_id
                and previous.staff_user != staff_user
                # (while the connection is down, absence from the cached list proves nothing)
                and (not self._room_connected() or self._staff_in_room(previous.staff_user))
            ):
                await self._remove_human(previous.staff_user)  # replaced: that person leaves
                if (
                    self._closed
                    or self.transferred
                    or self._runtime.state != "active"
                    or self._admission is not admission
                ):
                    return None  # the call moved on while the removal ran: no usable token
            return RoomGrant(room_token, staff_user, name)

    # --- 2. watching the room ----------------------------------------------------------------

    def attach(self, room: RoomView) -> None:
        """Watch ``room`` for the admitted identity (events re-evaluate; nothing is polled)."""
        self._room = room
        for event in ROOM_EVENTS:
            room.on(event, self._on_room_event)

    def detach(self) -> None:
        if self._room is not None:
            for event in ROOM_EVENTS:
                self._room.off(event, self._on_room_event)
            self._room = None
        self._cancel_hold()

    def _on_room_event(self, *args: object) -> None:
        if self._closed:
            return
        self._track_presence(args)
        self._watch_dropping()
        self._reevaluate()

    def _track_presence(self, args: tuple[object, ...]) -> None:
        if not self._room_connected():
            self._conn_lost = True
        admission = self._admission
        if admission is not None:
            if self._staff_in_room(admission.staff_user):
                self._joined, self._departed = True, False
                self._reusable_grants.discard(admission.grant_id)  # back: the reconnect is used
            elif self._joined:
                self._departed = True
                self._reusable_grants.add(admission.grant_id)
        for item in args:
            identity = getattr(item, "identity", None)
            if not isinstance(identity, str):
                continue
            if identity not in self._staff_ids_in_room():
                self._removing.discard(identity)
            elif identity in self._withdrawn and identity not in self._removing:
                # A person whose admission was withdrawn (replaced, expired, refused) joins with
                # the token they still hold: removed on connect.
                self._removing.add(identity)
                self._spawn(self._remove_human(identity))

    def _watch_dropping(self) -> None:
        """A person not yet removed who is gone is forgotten; one who can be heard again while
        the AI speaks holds it again until the removal is answered."""
        if not self._room_connected():
            return
        for identity in list(self._dropping):
            if identity not in self._staff_ids_in_room():
                self._dropping.discard(identity)
            elif not (self._held or self._release_owed) and self._may_be_heard(identity):
                self._set_held(True)
                self._set_held(False)  # owed: paid when the person cannot be heard
                if identity not in self._removing:
                    self._removing.add(identity)
                    self._spawn(self._remove_human(identity))
        self._release_if_free()

    def _may_be_heard(self, identity: str) -> bool:
        """Unknown is not silent: the worker's connection is not up, or the person is muted while
        their microphone grant may be live. Absent is silent; so is muted without a grant."""
        room = self._room
        if room is None:
            return False
        if not self._room_connected():
            return True
        participant = room.remote_participants.get(identity)
        if participant is None:
            return False
        if not is_silent(participant):
            return True
        return self._may_publish is not None and self._may_publish(identity)

    def _staff_ids_in_room(self) -> Collection[str]:
        room = self._room
        return room.remote_participants.keys() if room is not None else ()

    def _withdraw(self, admission: Admission) -> None:
        if self._admission is admission:
            self._admission = None
            self._generation += 1
        self._withdrawn.add(admission.staff_user)
        self._withdrawn_grants.add(admission.grant_id)

    def _admit(self, admission: Admission) -> None:
        self._cancel_hold(release=False)  # a replaced admission keeps the hold, if any
        previous = self._admission
        if previous is not None and previous.staff_user != admission.staff_user:
            self._withdrawn.add(previous.staff_user)
        if previous is not None and previous.grant_id != admission.grant_id:
            self._withdrawn_grants.add(previous.grant_id)
        self._reusable_grants.discard(admission.grant_id)  # a reconnect is used up by this one
        self._dropping.discard(admission.staff_user)  # admitted again
        self._note = None  # a status about an earlier admission is not told later
        self._generation += 1
        self._withdrawn.discard(admission.staff_user)
        self._joined = self._departed = False  # a fresh credential: not yet used
        self.server_committed = False
        self._admission = admission  # a newer valid presentation replaces the older one
        if self._expiry_task is not None and self._expiry_task is not asyncio.current_task():
            self._expiry_task.cancel()
        self._expiry_task = self._spawn(self._watch_expiry(admission))
        self._reevaluate()

    def capability_admission(self) -> CapabilityAdmission | None:
        """The admission a staff capability must match right now, or None: the current admission,
        else the completed one; the AI session name is the one the runtime adopted. Runs on the
        call's loop, like the rest of this runtime."""
        admission = self._admission or self._completed
        session_id = self._runtime.session_id
        if admission is None or session_id is None:
            return None
        # The participant list is a cache while the worker's own connection is reconnecting or down
        # (see _room_connected): a person listed then is not present for a capability.
        present = self._room is not None and presence.there_for_action(
            self._room, admission.staff_user, self._room_connected()
        )
        return CapabilityAdmission(
            session_id=session_id,
            ticket=admission.ticket_id,
            staff_user=admission.staff_user,
            staff_identity=admission.staff_user if present else None,
            generation=admission.grant_id,
        )

    def _staff_in_room(self, identity: str) -> bool:
        room = self._room
        return room is not None and identity in room.remote_participants

    async def _watch_expiry(self, admission: Admission) -> None:
        """An admission whose grant expires before the handoff completes is withdrawn: its
        person is removed from the room and the AI is given the call back."""
        while self._admission is admission and not self.transferred:
            remaining = (admission.expires_at - self._clock()).total_seconds()
            if remaining <= 0:
                await self._expire(admission)
                return
            await asyncio.sleep(min(remaining, self._expiry_poll))

    async def _expire(self, admission: Admission) -> None:
        if self._admission is not admission or self.transferred:
            return
        if self._completing:
            return  # the attempt in flight decides; it reconciles when it settles
        self._withdraw(admission)
        if admission.grant_id in self._unconfirmed_grants:
            self._runtime.evidence.unconfirmed()  # a send happened and was never confirmed
        self._dropping.add(admission.staff_user)  # removed first, then released (P-357)
        if self._may_be_heard(admission.staff_user):
            self._set_held(True)  # released meanwhile: silent again until they are out
        self._cancel_hold()
        await self._remove_human(admission.staff_user)

    async def _after_unsettled(self, admission: Admission) -> None:
        """An attempt settled without a decision (stale or unconfirmed). If the grant has expired
        meanwhile the admission is withdrawn and its person removed; otherwise the expiry watcher
        (which gave up while the attempt was in flight) is armed again."""
        if self._admission is not admission or self.transferred:
            return
        if self._clock() >= admission.expires_at:
            self._withdraw(admission)
            if admission.grant_id in self._unconfirmed_grants:
                self._runtime.evidence.unconfirmed()  # a send happened, its result is unknown
            await self._remove_human(admission.staff_user)
        elif self._expiry_task is None or self._expiry_task.done():
            self._expiry_task = self._spawn(self._watch_expiry(admission))

    def _connected(self, admission: Admission) -> bool:
        return self._clock() < admission.expires_at and self._present_now(admission)

    def _room_connected(self) -> bool:
        """The worker's own room connection is up. ``rtc.Room.isconnected()`` is not used: it is
        True in every state but disconnected, reconnecting included, while the participant list
        is then only a cache."""
        room = self._room
        state = getattr(room, "connection_state", rtc.ConnectionState.CONN_CONNECTED)
        return bool(state == rtc.ConnectionState.CONN_CONNECTED)

    def _presence(self, admission: Admission) -> str:
        """``live`` (caller in the call, staff member in the room with live audio), ``gone`` (one
        of them is not, or is silent) or ``unknown``: the worker's own connection is not up, so
        the room's list is only a cache and proves neither. Nothing is released, started or sent
        on ``unknown``; the reconnect event decides. The grant expiry is not looked at here."""
        room = self._room
        if room is None:
            return "gone"
        if not self._room_connected():
            return "unknown"
        participant = room.remote_participants.get(admission.staff_user)
        if not self._caller_present() or participant is None:
            return "gone"
        return "live" if audio_is_live(participant, admission.staff_user) else "gone"

    def _present_now(self, admission: Admission) -> bool:
        return self._presence(admission) == "live"

    def _cancel_hold(self, *, release: bool = True) -> None:
        task = self._hold_task
        self._hold_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        if release and not self._completing and not self.transferred:
            self._set_held(False)  # the human left or went silent before completion

    def _set_held(self, held: bool) -> None:
        """The AI is silent and deaf exactly while a validated human's audio is live and the
        completion is undecided (:class:`ConversationHold`); a refusal, a human who leaves or
        mutes, or a caller who leaves gives the conversation back."""
        if held == self._held:
            return
        self._held = held
        self._release_owed = not held
        if held:
            self._tell_hold(True)
        else:
            self._release_if_free()

    def _release_if_free(self) -> None:
        """The owed release, unless somebody still to be removed can be heard: asked again when
        the removal is answered and on every room event."""
        if not self._release_owed or any(map(self._may_be_heard, self._dropping)):
            return
        self._release_owed = False
        if self._release_gate is None:
            self._tell_hold(False)
        else:  # the worker may have to show somebody silent first
            withdrawals = self._withdrawals
            self._release_gate(
                partial(self._release_unless_held, withdrawals),
                partial(self._still_wanted, withdrawals),
            )

    def _still_wanted(self, withdrawals: int) -> bool:
        """Neither held again nor withdrawn since the release was asked for."""
        return not self._held and withdrawals == self._withdrawals

    def _release_unless_held(self, withdrawals: int) -> None:
        # Held again, or the admission withdrawn, meanwhile: the late release is dropped.
        if not self._still_wanted(withdrawals):
            return
        if any(map(self._may_be_heard, self._dropping)):
            self._release_owed = True
        else:
            self._tell_hold(False)

    def _tell_hold(self, held: bool) -> None:
        self._ai_held = held
        if self._on_hold is not None:
            try:
                self._on_hold(held)
            except Exception as exc:  # the handoff sequence never depends on the AI's state
                logger.warning("conversation hold change failed (%s)", type(exc).__name__)
        if not held:
            self._tell_note()

    def _spawn(self, work: Awaitable[None]) -> asyncio.Task[None]:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _reevaluate(self) -> asyncio.Task[None] | None:
        """Returns the removal it started when the grant's cycles are used up, else None."""
        admission = self._admission
        if admission is None or self.transferred:
            return None
        if self._completing:
            # The request stays in flight. The AI is given the caller back only on a CONFIRMED
            # departure (the worker's own connection is up and the person is not listed); a mute,
            # a reconnecting or lost connection never releases the hold. A person who is live
            # again before the reply holds the AI once more.
            if self._room_connected():
                if not self._staff_in_room(admission.staff_user):
                    self._set_held(False)
                    self._interrupted.set()  # the person left: this cycle sends nothing further
                elif self._present_now(admission):
                    self._set_held(True)
            return None
        presence = self._presence(admission)
        if presence == "unknown":
            return None  # the hold stays as it is; the reconnect event decides
        if presence == "gone":
            self._cancel_hold()
        elif self._clock() >= admission.expires_at:
            return None  # live: the expiry watcher removes them first, then releases
        elif self._hold_task is None:
            if self._cycles.get(admission.grant_id, 0) >= MAX_COMPLETION_CYCLES:
                return self._give_up(admission)
            self._conn_lost = False  # a hold starts on a connection that is up
            self._set_held(True)  # from here the AI neither listens nor speaks
            self._hold_task = self._spawn(self._hold_then_complete(admission))
        return None

    def _give_up(self, admission: Admission) -> asyncio.Task[None]:
        """The completion of this grant was tried the fixed number of times without a decision:
        the admission is withdrawn, the person removed and then the AI takes the call again; the
        summary says the handoff was never confirmed."""
        self._withdraw(admission)
        if admission.grant_id in self._unconfirmed_grants:
            self._runtime.evidence.unconfirmed()
        self._dropping.add(admission.staff_user)
        self._set_held(True)  # the person may be live: the AI is silent until they are out
        self._set_held(False)
        return self._spawn(self._remove_human(admission.staff_user))

    async def _hold_then_complete(self, admission: Admission) -> None:
        try:
            await asyncio.sleep(self._hold)
            if self._admission is not admission:
                return  # replaced
            if self._presence(admission) == "gone":
                self._set_held(False)  # left or went silent during the hold
                return
            self._hold_task = None
            await self._complete(admission)
        finally:
            if self._hold_task is asyncio.current_task():
                self._hold_task = None

    # --- 3. completion -----------------------------------------------------------------------

    async def _complete(self, admission: Admission) -> None:
        if self._completing or self.transferred:
            return
        if not self._may_complete():
            logger.info("handoff completion deferred: the floor is not the staff member's")
            return
        escalation = self._escalation()  # the commit, however late, is of this one
        self._completing = True
        self._interrupted.clear()
        # A status from the round before is replaced by this round's (B2).
        pending, self._note = self._note, None
        self._cycles[admission.grant_id] = self._cycles.get(admission.grant_id, 0) + 1
        try:
            verdict = await self._attempt_completion(admission)
            # A commit is judged once the connection is back. The call moving on (the hold
            # limit: no more admissions) ends the wait.
            while (
                verdict == "committed"
                and self._admission is admission
                and self._admitting()
                and self._presence(admission) == "unknown"
            ):
                await asyncio.sleep(self._expiry_poll)
        finally:
            self._completing = False
        if verdict == "committed":
            self.server_committed = True  # read by the supervisor after a failed grant
        withdrawn = (
            self._admission is not admission and admission.grant_id in self._withdrawn_grants
        )
        if verdict == "committed" and (withdrawn or not self._present_now(admission)):
            # Room events during the attempt were not acted on; they are reconciled here, as is
            # an admission withdrawn meanwhile (a failed grant of a new connection, P-356). The
            # server now says `transferred`, but the staff member left or muted, or the caller
            # left, while it was in flight: nobody is left alone silently, so the AI resumes and
            # the worker does not report a transfer (a divergence the contract cannot reopen).
            verdict = "diverged"
            self._runtime.evidence.diverged()
        # P-359: while the person is live, or not known to be gone, the AI stays held, and after
        # a full hold a new cycle sends the same key. When the cycles are used up they are
        # removed, then it is released.
        current = self._admission is admission
        expired = self._clock() >= admission.expires_at
        undecided = verdict in ("stale", "unconfirmed")
        still = undecided and current and not expired and self._presence(admission) != "gone"
        if verdict == "stale":
            self._cycles[admission.grant_id] -= 1  # nothing was sent: not a cycle
            self._note = pending
        rehold = still and self._cycles.get(admission.grant_id, 0) < MAX_COMPLETION_CYCLES
        capped = still and not rehold
        if rehold and verdict == "unconfirmed":
            self._note = STATUS_INSTRUCTIONS[verdict]  # told when the AI is really released
        # P-357: a person about to be removed is removed first; the release below waits for it.
        if verdict in ("diverged", "refused") or (current and undecided and expired):
            self._dropping.add(admission.staff_user)
        late = self._on_late_commit if verdict == "diverged" else None
        if late is not None and await late(escalation):
            # The table has taken the call to the AI: its rows release the hold (T61).
            self._held = self._release_owed = self._ai_held = False
            self._withdraw(admission)
            await self._remove_human(admission.staff_user)
            return
        if verdict != "committed" and not still:
            self._set_held(False)  # before any status is told to the model: it can speak again
        if verdict == "diverged":
            self._withdraw(admission)
            await self._remove_human(admission.staff_user)
        if verdict == "committed":
            self.transferred = True
            self._completed = admission
            self._admission = None
            try:
                await self._on_transferred()
            except Exception as exc:  # the transfer is committed; cleanup errors never undo it
                logger.error("handover cleanup failed (%s)", type(exc).__name__)
            return
        if verdict == "refused":
            self._withdraw(admission)
            await self._remove_human(admission.staff_user)
        if undecided:
            await self._after_unsettled(admission)
            if rehold:
                self._reevaluate()  # a fresh full hold, then a new cycle
                return  # the AI stays held: nothing is told to the model
            if capped:
                await self._give_up(admission)
        # P-365: a refusal of an admission that a newer one has followed meanwhile is not told.
        if verdict != "refused" or self._admission is None:
            self._tell(verdict)

    async def _attempt_completion(self, admission: Admission) -> str:
        key = completion_key(admission.grant_id)
        body = {
            "handoff_token": admission.token.reveal(),
            "participant_identity": admission.staff_user,
        }
        for attempt in range(COMPLETE_ATTEMPTS):
            if attempt:
                if self._interrupted.is_set() or self._conn_lost or not self._connected(admission):
                    return "unconfirmed"  # gone already: no sleep; the earlier outcome is unknown
                with contextlib.suppress(TimeoutError):
                    # The pause ends early when the person is seen to leave.
                    await asyncio.wait_for(self._interrupted.wait(), self._retry)
            if self._conn_lost or not self._connected(admission):
                # Never start an attempt against stale presence. Before the first one nothing was
                # sent; before a retry the earlier outcome is unknown and stays unconfirmed (the
                # same key is not replayed against a room the human has left).
                return "unconfirmed" if attempt else "stale"
            if attempt and self._interrupted.is_set():
                # The person left (and may be back) since an earlier send: a send needs a full
                # hold of continuous presence, so none is made in this cycle.
                return "unconfirmed"
            # One send per call: the client's own transport retry would re-send without the
            # presence and expiry check above; this loop retries, with the same key.
            self._unconfirmed_grants.add(admission.grant_id)  # until a definite answer
            outcome = await self._trusted.call(
                COMPLETE_METHOD, body, idempotency_key=key, max_attempts=1
            )
            if outcome.status == "committed":
                data = outcome.data
                if (
                    data.get("handoff_status") == "transferred"
                    and data.get("staff_user") == admission.staff_user
                ):
                    self._unconfirmed_grants.discard(admission.grant_id)
                    self.completed_staff_user = admission.staff_user  # the call log's receiver
                    return "committed"
                return "unconfirmed"  # a committed answer that is not this handoff: never claimed
            if outcome.status in UNCERTAIN_STATUSES or outcome.retryable:
                continue  # the same key replays or finishes the same operation
            self._unconfirmed_grants.discard(admission.grant_id)  # a definite refusal
            return "refused"
        return "unconfirmed"

    async def _remove_human(self, identity: str) -> None:
        """Remove one person from the room. A failed try is repeated (a few times, with the
        completion retry delay) while the person is still in the room and is not the currently
        admitted staff member; if every try fails the failure is logged by its class only."""
        removed = False
        mark = self._admission_mark(identity)
        try:
            if self._remove is None:
                removed = True
                return
            for attempt in range(REMOVE_ATTEMPTS):
                if attempt:
                    await asyncio.sleep(self._retry)
                    admitted = (
                        self._admission is not None and self._admission.staff_user == identity
                    )
                    gone = self._room_connected() and identity not in self._staff_ids_in_room()
                    if gone or admitted:
                        removed = True  # gone, or admitted again
                        return
                try:
                    await self._remove(identity)
                    removed = True
                    return
                except Exception as exc:  # the type only: the text could carry a credential
                    logger.warning(
                        "participant could not be removed (%s), attempt %d",
                        type(exc).__name__,
                        attempt + 1,
                    )
            logger.error("participant could not be removed after %d attempts", REMOVE_ATTEMPTS)
        finally:
            self._removing.discard(identity)
            if removed:
                self._dropping.discard(identity)
            elif (
                mark == self._admission_mark(identity)  # not admitted since this removal began
                and identity in self._dropping
                and self._on_unshown
                and self._may_be_heard(identity)
            ):
                self._on_unshown(identity)
                if self._release_gate is not None:  # the gate asks again from here
                    self._dropping.discard(identity)
            self._release_if_free()

    def _tell(self, verdict: str) -> None:
        """The status to the model, once the AI can speak: while it is held the note waits (the
        caller-side guard would drop it)."""
        self._note = STATUS_INSTRUCTIONS.get(verdict, self._note)  # "stale" has no text
        if not self._ai_held:
            self._tell_note()
        elif self._note is not None and self._release_gate is not None:
            # After a withdrawal no release is owed that would tell it: asked for here.
            self._release_owed = True
            self._release_if_free()

    def _tell_note(self) -> None:
        note, self._note = self._note, None
        if note is not None and self._notify is not None and not self._closed:
            self._notify(note)

    def grant_confirmed(self) -> None:
        """The worker's microphone grant was confirmed: a completion that was held back for it
        starts its hold again (``may_complete``)."""
        if not self._closed:
            self._reevaluate()

    def withdraw_ungranted(self) -> None:
        """The worker's microphone grant failed during an admission: the admission is over and
        nothing completes for it. The call is back in its hold, so the AI is held: put back on
        if a mute or a reconnect released it during the tries (the person may still be heard),
        and no release asked for before this takes effect. This runtime then gives up its own
        claim without releasing. A new grant admits again."""
        if self.transferred:
            return
        self._withdrawals += 1
        self._release_owed = False
        if not self._held:
            self._tell_hold(True)
        self._held = False
        admission = self._admission
        if admission is not None:
            self._cancel_hold(release=False)
            self._withdraw(admission)

    def reopen(self) -> None:
        """After a committed transfer the call may return to the AI and escalate again: accept the
        next escalation. A no-op when the call was not transferred."""
        if not self.transferred:
            return
        self.transferred = False
        # The new AI session starts unheld: no claim, owed release or status is carried over.
        self._held = self._release_owed = self._ai_held = False
        self._note = None
        self._admission = None
        self._completed = None
        self._generation += 1

    async def withdraw_pending(self) -> None:
        """The supervisor's grant revocation, run before any recovery session can speak: the
        admitted-but-unfinished person is withdrawn and removed from the room."""
        staff_user: str | None = None
        async with self._lock:
            admission = self._admission
            if admission is not None and not self.transferred:
                self._withdraw(admission)
                staff_user = admission.staff_user
        if staff_user is not None:
            await self._remove_human(staff_user)

    def finalize_evidence(self) -> None:
        """Synchronous and non-blocking. The call log writer calls it just before the summary freeze
        (no await in between: a completion that commits during the shutdown is then settled). A
        completion whose outcome is unknown (sent and never confirmed, or still in flight) when the
        call ends flags the summary; a transferred call, or a grant that never sent, does not."""
        if not self.transferred and (self._unconfirmed_grants or self._completing):
            self._runtime.evidence.unconfirmed()

    async def aclose(self) -> None:
        self.finalize_evidence()
        self._closed = True  # nothing is admitted and no room event is acted on from here
        pending = self._admission
        self._admission = None  # so that the removal below does not see the person as admitted
        self._generation += 1
        self._cancel_hold()
        if self._expiry_task is not None:
            self._expiry_task.cancel()
            self._expiry_task = None
        if pending is not None and not self.transferred:
            await self._remove_human(pending.staff_user)  # best effort, with its retries
        self.detach()  # after the removal: presence stays readable while it is retried
        for task in list(self._tasks):
            if task is not asyncio.current_task():
                task.cancel()

    def __repr__(self) -> str:
        return f"HandoffRuntime(transferred={self.transferred})"


class SessionView(Protocol):
    """The part of ``AgentSession`` :func:`finish_handover` uses."""

    @property
    def input(self) -> Any: ...

    def interrupt(self, *, force: bool = False) -> Any: ...

    def say(
        self, text: str, *, allow_interruptions: bool = ..., add_to_chat_ctx: bool = ...
    ) -> Any: ...

    async def aclose(self) -> None: ...


class ConversationHold:
    """Keeps the AI silent and deaf while a validated human is being connected.

    Between the moment a validated staff member's audio is live and ``handoff.complete`` (the
    hold, :data:`HOLD_SECONDS` plus the call) the model must neither take audio nor produce any:
    the caller's open microphone can carry the staff member's voice, and the live acceptance call
    of 2026-12-02 shows the model starting a turn (in Spanish) in exactly that window.

    :meth:`hold` does three things, in this order (livekit-agents 1.8.12, livekit-plugins-google
    1.8.12, see the README "Handoff" section for the file:line evidence):

    1. ``session.input.set_audio_enabled(False)``: the room's audio stream is detached, so frames
       are dropped before they reach ``AgentActivity.push_audio`` and the model;
    2. ``session.output.set_audio_enabled(False)``: a generation that starts from now on has no
       audio sink (``agent_activity.py`` takes ``audio_output`` only while it is enabled), so
       nothing it produces reaches the room;
    3. ``session.interrupt(force=True)``: cancels the current speech and clears the playout
       buffer. The Google plugin's own ``interrupt()`` sends nothing to the server under
       automatic activity detection, so the server-side turn is not cancelled; steps 1 and 2 are
       what keeps its audio from the caller.

    :meth:`release` re-enables input and output; it is called when the completion is refused or
    not confirmed, or the human left, so the AI conversation continues. After a committed
    completion nothing is released: :func:`finish_handover` closes the session."""

    def __init__(self, session: Any, *, stopped: Callable[[], bool] | None = None) -> None:
        self._session = session
        self._tasks: set[asyncio.Task[None]] = set()
        self._on = False
        self._delivered = False  # the newest hold's interrupt was delivered without an error
        # True once the call's stop has begun (S1-4c F1, P8): a release that runs after it does
        # not switch the conversation on again.
        self._stopped = stopped

    @property
    def held(self) -> bool:
        return self._on

    @property
    def settled(self) -> bool:
        """Held, and this hold's interrupt was delivered. A tool of the interrupted speech may still
        run: it makes no sound, and the floor check reads the speech and the playout itself."""
        return self._on and self._delivered

    def __call__(self, held: bool) -> None:
        if held:
            self.hold()
        else:
            self.release()

    def hold(self) -> None:
        self._on = True
        self._delivered = False
        self._session.input.set_audio_enabled(False)
        self._session.output.set_audio_enabled(False)
        task = asyncio.ensure_future(self._interrupt())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def release(self) -> None:
        """Give the conversation back. A release that fails leaves the AI silent and deaf, as far as
        its switches still work, and the hold on; the first error is raised."""
        for task in list(self._tasks):
            task.cancel()
        if self._stopped is not None and self._stopped():
            self._on = False  # the call is ending: nothing is switched on again (P8)
            return
        try:
            self._session.output.set_audio_enabled(True)
            self._session.input.set_audio_enabled(True)
        except Exception:
            self._mute()
            raise
        self._on = False

    def _mute(self) -> None:
        for name in ("output", "input"):
            try:
                getattr(self._session, name).set_audio_enabled(False)
            except Exception as exc:
                logger.warning("hold: %s not switched off (%s)", name, type(exc).__name__)

    def _note_delivery(self, interrupted: asyncio.Future[Any]) -> None:
        if not interrupted.cancelled() and (not interrupted.done() or not interrupted.exception()):
            self._delivered = True

    async def _interrupt(self) -> None:
        try:
            interrupted = asyncio.ensure_future(self._session.interrupt(force=True))
            # Queued behind the first step of a coroutine (``CurrentSession.interrupt``), so the
            # SDK's call, which cuts every speech, has been made and a refusal of it is known.
            asyncio.get_running_loop().call_soon(self._note_delivery, interrupted)
            await asyncio.wait_for(interrupted, FINISH_SAY_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # nothing to interrupt, or the session is closing
            logger.info("conversation hold: interrupt not delivered (%s)", type(exc).__name__)


def guard_notify(hold: ConversationHold, notify: Notify) -> Notify:
    """Caller-side events (a code entered, a proposal answered) tell the model a fixed status with
    ``notify``. While the hold is on, such a note must not schedule an audible model turn (the AI
    is meant to be silent and deaf), so it is DROPPED, not queued: the caller page shows its own
    status and the model can read the current state with its tools after the release. The
    handoff runtime releases the hold before it tells the model a refusal, so its own notes are
    never dropped."""

    def guarded(text: str) -> None:
        if hold.held:
            logger.info("status note dropped: the conversation is held for a handoff")
            return
        notify(text)

    return guarded


async def step_away(session: SessionView, *, fixed_line: bool = True) -> None:
    """The silence-and-close half of a handover: the AI stops listening, says the fixed line
    when the voice model can speak one, and its session is closed. It neither closes the call's
    runtime nor leaves the room, because the call is still running and the supervisor owns the
    room. Each step is best effort."""
    try:
        session.input.set_audio_enabled(False)
        await asyncio.wait_for(session.interrupt(force=True), FINISH_SAY_TIMEOUT)
        if fixed_line:
            speech = session.say(HANDOVER_LINE, allow_interruptions=False, add_to_chat_ctx=False)
            await asyncio.wait_for(speech.wait_for_playout(), FINISH_SAY_TIMEOUT)
        else:
            logger.info("handover line omitted: the voice model cannot speak fixed text")
    except Exception as exc:
        logger.warning("handover line not delivered (%s)", type(exc).__name__)
    try:
        await session.aclose()
    except Exception as exc:
        logger.warning("ai session close failed (%s)", type(exc).__name__)


async def finish_handover(
    session: SessionView,
    runtime: SessionRuntime,
    *,
    leave: Callable[[], None],
    fixed_line: bool = True,
) -> None:
    """After ``handoff.complete`` committed: silence the AI, close its session, run the normal
    end-of-call path once (``end_session``; the outcome is ``escalated`` from
    the committed evidence) and leave the room so caller and human talk to each other.

    The AI stops listening first, so no new turn starts; it then says one fixed line (not
    model-generated, not added to the chat context). Each step is best effort and the session
    cleanup always runs.

    ``fixed_line=False`` (a speech-to-speech model such as Gemini Live): LiveKit's ``say()`` needs
    a TTS and the Google plugin cannot speak scripted text, and a model-spoken line would be the
    model's own words, which this handover must never rely on. The line is then **omitted**: the
    AI goes silent and the human's live audio is what tells the caller."""
    await step_away(session, fixed_line=fixed_line)
    try:
        await runtime.close()
    finally:
        leave()
