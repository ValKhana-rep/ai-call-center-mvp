"""Synthetic HANDOFF-01 fixtures: a call with a started session, a staff principal, a fake LiveKit
room and a fake room-token minter. Nothing here connects to LiveKit or any network service."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import httpx2
from livekit import rtc

from receptionist.call_log import CallLogWriter
from receptionist.config import ApiCredential
from receptionist.handoff import HandoffRuntime, WarmTickets, server_order
from receptionist.secrets import Secret
from tests.conftest import BASE_URL, ROOM_TOKEN_MARKER
from tests.contract_fake import FakeSite
from tests.session_support import Call, connect_log, finish, open_call

STAFF_USER = "sam.synthetic@example.test"
OTHER_STAFF = "robin.synthetic@example.test"
STAFF_KEYS = {
    STAFF_USER: ("MARKER-staff-key-sam", "MARKER-staff-secret-sam"),
    OTHER_STAFF: ("MARKER-staff-key-robin", "MARKER-staff-secret-robin"),
}
ROOM_NAME = "room-synthetic-0001"
HOLD = 0.05  # seconds: the test hold before `complete`
# A handoff token of the server's shape (32 to 256 characters of letters, digits, "_" and "-") that
# the server never issued: it passes the endpoint's shape check and reaches the router or server.
UNISSUED_TOKEN = "unissued-handoff-token-" + "0" * 20

REQUEST_GRANT = "/api/method/ai_call_center.api.handoff.request_grant"
LIST_PENDING = "/api/method/ai_call_center.api.handoff.list_pending"
VALIDATE = "/api/method/ai_call_center.api.handoff.validate"
COMPLETE = "/api/method/ai_call_center.api.handoff.complete"
ESCALATE = "/api/method/ai_call_center.api.ticket.escalate"
END = "/api/method/ai_call_center.api.session.end_session"
START_LOG = "/api/method/ai_call_center.api.calls.start_call_log"
END_LOG = "/api/method/ai_call_center.api.calls.end_call_log"

MICROPHONE = rtc.TrackSource.SOURCE_MICROPHONE
AUDIO = rtc.TrackKind.KIND_AUDIO
STANDARD = rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD


@dataclass
class FakePublication:
    kind: int = AUDIO
    source: int = MICROPHONE
    subscribed: bool = True
    muted: bool = False
    track: object | None = field(default_factory=object)


@dataclass
class FakeRemote:
    identity: str
    kind: int = STANDARD
    track_publications: dict[str, FakePublication] = field(default_factory=dict)


class FakeRoom:
    """The part of ``rtc.Room`` the watcher uses: participants plus synchronous event emit."""

    def __init__(self) -> None:
        self.participants: dict[str, FakeRemote] = {}
        self.handlers: dict[str, list[Callable[..., Any]]] = {}

    @property
    def remote_participants(self) -> Mapping[str, FakeRemote]:
        return self.participants

    def on(self, event: Any, callback: Callable[..., Any]) -> Any:
        self.handlers.setdefault(event, []).append(callback)
        return callback

    def off(self, event: Any, callback: Callable[..., Any]) -> Any:
        self.handlers[event].remove(callback)

    def emit(self, event: str, *args: Any) -> None:
        for handler in list(self.handlers.get(event, [])):
            handler(*args)

    def join(self, identity: str, *tracks: FakePublication, kind: int = STANDARD) -> FakeRemote:
        participant = FakeRemote(identity, kind, {f"TR_{i}": t for i, t in enumerate(tracks)})
        self.participants[identity] = participant
        self.emit("participant_connected", participant)
        return participant

    def leave(self, identity: str) -> None:
        self.emit("participant_disconnected", self.participants.pop(identity))

    def touch(self, event: str = "track_subscribed") -> None:
        self.emit(event)


class FakeMinter:
    """Returns a marker room token and records what it was asked to sign."""

    def __init__(self) -> None:
        self.minted: list[dict[str, Any]] = []

    def mint(self, *, identity: str, name: str, room: str, ttl: timedelta) -> Secret:
        self.minted.append({"identity": identity, "name": name, "room": room, "ttl": ttl})
        return Secret(f"{ROOM_TOKEN_MARKER}{len(self.minted):04d}")


@dataclass
class Harness:
    call: Call
    handoff: HandoffRuntime
    room: FakeRoom
    minter: FakeMinter
    notes: list[str]
    removed: list[str]
    transfers: list[str]  # one entry per `on_transferred`
    done: asyncio.Event
    # `on_hold` calls (True = the AI went silent and deaf, False = given back) and, in order, every
    # hold change, status note and transfer (`("hold", bool)`, `("note", text)`, `("transfer",)`).
    holds: list[bool]
    timeline: list[tuple[Any, ...]]
    # This session's tickets escalated as warm_transfer (what the tool layer records).
    warm: set[str]

    async def escalate(self, request_type: str = "warm_transfer") -> str:
        """The model's ``ticket.escalate`` (receptionist credential): a new pending-handoff ticket
        in this session. Returns the ticket ID."""
        outcome = await self.call.client.call(
            "ticket.escalate", {"request_type": request_type, "summary": "Caller wants a person"}
        )
        assert outcome.succeeded and outcome.data["handoff_status"] in ("requested", "queued")
        ticket = str(outcome.data["ticket_id"])
        if request_type == "warm_transfer":
            assert isinstance(self.warm, WarmTickets)
            self.warm.add(ticket, server_order(outcome.operation_id, outcome.data))
        return ticket

    async def settle(self, seconds: float = HOLD * 6) -> None:
        await asyncio.sleep(seconds)


def staff_headers(user: str) -> dict[str, str]:
    key, secret = STAFF_KEYS[user]
    return {"Authorization": f"token {key}:{secret}", "Accept": "application/json"}


async def staff_post(site: FakeSite, user: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
    """A staff user's own request (their own API key, no AI session). Returns the envelope."""
    async with httpx2.AsyncClient(transport=site.transport(), base_url=BASE_URL) as http:
        response = await http.post(path, json=body, headers=staff_headers(user))
    envelope: dict[str, Any] = response.json()["message"]
    return envelope


async def request_grant(site: FakeSite, ticket_id: str, user: str = STAFF_USER) -> str:
    """The staff member's ``handoff.request_grant``; returns the handoff token. The escalation
    it joins is the ticket's latest one, and the ticket is first marked live for it, as the
    worker's ``calls.set_call_live`` leaves it once committed (S1-4c). Tests of the refusal
    before activation post to the method directly."""
    ticket = next(t for t in site.tickets if t.ticket_id == ticket_id)
    state = site.session_by_name(ticket.escalation_session or "")
    assert state is not None, ticket_id
    # A ticket with no committed warm transfer still gets a well-formed body (the fields are
    # required); the server then refuses it on its own rules, so `n` is at least 1 here.
    call_key = state.external_session_ref or "acc-call-unbound"
    n = max(state.warm_escalations, 1)
    ticket.acc_call_live, ticket.acc_call_live_key = True, f"{call_key}:{n}"
    body = {"ticket_id": ticket_id, "call_key": call_key, "n": n}
    envelope = await staff_post(site, user, REQUEST_GRANT, body)
    assert envelope["status"] == "ok", envelope
    return str(envelope["data"]["handoff_token"])


def release_grant(site: FakeSite, token: str) -> None:
    """The staff page gives its pending grant up (``handoff.release``): only then does the server
    give another staff user a grant for the same escalation."""
    next(g for g in site.grants.values() if g.token == token).status = "revoked"


async def request_grant_despite_the_claim(site: FakeSite, ticket_id: str, user: str) -> str:
    """A grant the real server would not issue: a second person while another's is still pending.
    Only for tests of the worker's own guard behind the server's rule."""
    # The real server refuses this: `handoff._live_grant_of_other_user`.
    pending = [g for g in site.grants.values() if g.status == "pending"]
    for grant in pending:
        grant.status = "revoked"
    token = await request_grant(site, ticket_id, user)
    for grant in pending:
        grant.status = "pending"
    return token


def add_staff(site: FakeSite, *users: str) -> None:
    for user in users:
        key, secret = STAFF_KEYS[user]
        site.add_principal(key, secret, user, "Agent")
        site.staff_authorized.add(user)


def live_mic() -> FakePublication:
    return FakePublication()


@asynccontextmanager
async def handoff_call(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    *,
    ref: str = ROOM_NAME,
    close_on_transfer: bool = True,
    max_presentations: int = 10,
    retry_seconds: float = 0.0,
    caller_present: Callable[[], bool] = lambda: True,
) -> AsyncIterator[Harness]:
    """One started call with a :class:`HandoffRuntime` watching a fake room. ``on_transferred``
    stands for :func:`receptionist.handoff.finish_handover`'s cleanup: it closes the session
    runtime once through :func:`finish` (the call log end, then ``end_session``). The call log is
    started at connect, as the worker does on ``call.connected``."""
    add_staff(site, STAFF_USER, OTHER_STAFF)
    async with open_call(site, credential, trusted_credential, ref=ref) as call:
        # The call log takes its receiver from the handoff, as the worker wires it (agent.py).
        call.writer = CallLogWriter(
            call.trusted,
            call.runtime,
            call_key=ref,
            clock=lambda: site.now,
            staff_user=lambda: handoff.completed_staff_user,
            flag_evidence=lambda: handoff.finalize_evidence(),
        )
        await connect_log(call)
        room, minter = FakeRoom(), FakeMinter()
        notes: list[str] = []
        removed: list[str] = []
        transfers: list[str] = []
        holds: list[bool] = []
        timeline: list[tuple[Any, ...]] = []
        done = asyncio.Event()
        warm: set[str] = WarmTickets()

        async def on_transferred() -> None:
            transfers.append("transferred")
            timeline.append(("transfer",))
            if close_on_transfer:
                await finish(call)
            done.set()

        async def remove(identity: str) -> None:
            removed.append(identity)

        def notify(text: str) -> None:
            notes.append(text)
            timeline.append(("note", text))

        def on_hold(held: bool) -> None:
            holds.append(held)
            timeline.append(("hold", held))

        handoff = HandoffRuntime(
            call.trusted,
            call.runtime,
            room_name=ref,
            minter=minter,
            on_transferred=on_transferred,
            remove_participant=remove,
            notify=notify,
            on_hold=on_hold,
            caller_present=caller_present,
            warm_transfer_tickets=lambda: warm,
            expiry_poll_seconds=0.02,
            hold_seconds=HOLD,
            retry_seconds=retry_seconds,
            max_presentations=max_presentations,
            clock=lambda: site.now,
        )
        handoff.attach(room)
        try:
            yield Harness(
                call, handoff, room, minter, notes, removed, transfers, done, holds, timeline, warm
            )
        finally:
            await handoff.aclose()
