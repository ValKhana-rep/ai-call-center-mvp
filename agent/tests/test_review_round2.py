"""PR #23 review round 2 (F1-F5, N1, N5): each test fails on afe93ed.

Hermetic: the contract fake plays the server, a fake room and minter play LiveKit; the real pinned
Google plugin and the real SDK classes are used for the log and audio-binding paths, with no
network. Synthetic markers only."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import pytest
from livekit import rtc
from livekit.agents import AgentSession

from receptionist import tools
from receptionist.agent import (
    log_voice_error,
    pin_caller,
)
from receptionist.booking import BookingTools, ProposalStore
from receptionist.config import ApiCredential
from receptionist.frappe_client import SessionContext
from receptionist.handoff import (
    MIN_ROOM_TOKEN_TTL,
    ROOM_TOKEN_TTL,
    STATUS_INSTRUCTIONS,
    ConversationHold,
    guard_notify,
)
from receptionist.secrets import Secret
from tests import contract_fake
from tests.conftest import LIVEKIT_KEY, LIVEKIT_SECRET
from tests.contract_fake import GRANT_TTL, FakeSite
from tests.handoff_support import (
    COMPLETE,
    HOLD,
    OTHER_STAFF,
    REQUEST_GRANT,
    STAFF_USER,
    Harness,
    handoff_call,
    live_mic,
    release_grant,
    request_grant,
    staff_post,
)
from tests.rpc_support import remote_participant
from tests.test_caller_channel import linked_identity_of, sdk_room_io
from tests.test_handoff import count, done, ready
from tests.test_voice_provider import gemini_stack

CALLER = "caller-synthetic-0001"
MARK = "SYNTHETIC-MARKER-7f3a"
DEMO = Path(__file__).resolve().parents[1] / "demo"


# --- F1: a simulated transfer never leads to live room access --------------------------------


@pytest.mark.parametrize("request_type", ["callback", "message", "transfer_simulated"])
async def test_f1_the_server_refuses_a_grant_for_anything_but_a_warm_transfer(
    request_type: str, site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket = await h.escalate(request_type)
        body = {"ticket_id": ticket, "call_key": "acc-call-x", "n": 1}
        envelope = await staff_post(site, STAFF_USER, REQUEST_GRANT, body)
        assert envelope["status"] != "ok" and envelope["code"] == "policy_refused"
        assert site.grants == {}  # no grant, no token


@pytest.mark.parametrize("request_type", ["callback", "message", "transfer_simulated"])
async def test_f1_the_worker_still_refuses_when_the_server_would_validate_anyway(
    request_type: str,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(contract_fake, "_live_transfer", lambda ticket: True)
    monkeypatch.setattr(contract_fake, "_join_eligible", lambda *args: True)
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket = await h.escalate(request_type)
        token = await request_grant(site, ticket)  # the (forced) server issues it
        assert await h.handoff.present(token) is None  # the worker does not
        assert h.minter.minted == []  # no room credential exists
        h.room.join(STAFF_USER, live_mic())
        await h.settle()
        assert count(site, COMPLETE) == 0 and site.transfers == 0 and h.holds == []


async def test_f1_a_ticket_this_session_did_not_escalate_as_warm_is_refused(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket, token = await ready(h, site)
        h.warm.discard(ticket)  # not recorded from this session's trusted tool result
        assert await h.handoff.present(token) is None and h.minter.minted == []


async def test_f1_a_warm_transfer_still_works(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        await done(h)
        assert site.transfers == 1


async def test_f1_the_tool_result_records_the_warm_tickets_not_model_text(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        warm: set[str] = set()
        ledger = tools.KeyLedger()
        out = await tools.escalate(
            h.call.client, ledger, "warm_transfer", "Caller wants a person", warm_tickets=warm
        )
        assert '"ticket_id"' in out and len(warm) == 1
        other: set[str] = set()
        await tools.escalate(
            h.call.client, tools.KeyLedger(), "callback", "Call me", warm_tickets=other
        )
        assert other == set()


# --- F2: the room credential is bound to the grant ---------------------------------------------


async def test_f2_the_room_token_never_outlives_the_grant(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        site.now += GRANT_TTL - timedelta(seconds=5)  # five seconds of grant left
        assert await h.handoff.present(token) is not None
        assert h.minter.minted[-1]["ttl"] <= timedelta(seconds=5)
        assert h.minter.minted[-1]["ttl"] >= MIN_ROOM_TOKEN_TTL
    async with handoff_call(site, credential, trusted_credential, ref="room-other-0002") as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        assert h.minter.minted[-1]["ttl"] == min(GRANT_TTL, ROOM_TOKEN_TTL)  # the cap, no more


async def test_f2_below_the_floor_no_token_is_minted(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        site.now += GRANT_TTL - (MIN_ROOM_TOKEN_TTL - timedelta(milliseconds=1))
        assert await h.handoff.present(token) is None and h.minter.minted == []


async def test_f2_one_admission_per_grant_while_the_staff_member_is_in_the_room(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER)  # in the room, no audio yet
        assert await h.handoff.present(token) is None  # a second credential is refused
        assert len(h.minter.minted) == 1
        h.room.leave(STAFF_USER)  # the documented reconnect path: gone, grant still valid
        assert await h.handoff.present(token) is not None
        assert len(h.minter.minted) == 2
        assert h.minter.minted[-1]["ttl"] <= GRANT_TTL  # again capped to what is left


async def test_f2_a_replaced_admission_removes_the_older_person_from_the_room(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket = await h.escalate()
        first = await request_grant(site, ticket, STAFF_USER)
        assert await h.handoff.present(first) is not None
        h.room.join(STAFF_USER)
        release_grant(site, first)  # the server refuses a second person while it is pending
        second = await request_grant(site, ticket, OTHER_STAFF)
        assert await h.handoff.present(second) is not None
        assert h.removed == [STAFF_USER]


async def test_f2_a_grant_that_expires_during_the_hold_removes_the_person_and_releases_the_ai(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        assert h.holds == [True]
        site.now += GRANT_TTL + timedelta(seconds=1)  # expires before the hold ends
        await h.settle()
        assert h.holds == [True, False]  # the AI has the call back
        assert h.removed == [STAFF_USER]  # the staff participant is removed through the room API
        assert count(site, COMPLETE) == 0 and site.transfers == 0


# --- F3: completion versus presence ------------------------------------------------------------


class GatedTrusted:
    """Holds ``handoff.complete`` at the wire until released (the reply is what is awaited)."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()

    async def call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        if method.endswith("handoff.complete") or method == "handoff.complete":
            self.entered.set()
            await self.gate.wait()
        return await self._inner.call(method, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


async def paused_completion(h: Harness, site: FakeSite) -> tuple[Any, Any]:
    gated = GatedTrusted(h.call.trusted)
    h.handoff._trusted = cast(Any, gated)  # the runtime reaches the server through this client
    _ticket, token = await ready(h, site)
    assert await h.handoff.present(token) is not None
    publication = live_mic()
    h.room.join(STAFF_USER, publication)
    await asyncio.wait_for(gated.entered.wait(), 3)
    return gated, publication


def summary_of(h: Harness) -> str:
    return h.call.runtime.evidence.summary("escalated", disconnected=False)


async def test_f3_staff_leaving_during_the_completion_does_not_report_a_transfer(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        gated, _pub = await paused_completion(h, site)
        h.room.leave(STAFF_USER)  # the reviewer's scenario: pause, disconnect, resume
        gated.gate.set()
        await h.settle()
        assert not h.handoff.transferred and h.transfers == []
        assert not h.call.runtime.evidence.human_took_over
        assert h.holds == [True, False]  # the caller is not left alone silently
        assert h.notes == [STATUS_INSTRUCTIONS["diverged"]]
        assert h.call.runtime.state == "active"
        text = summary_of(h)
        assert "Handoff divergence" in text and "completed human handoff" not in text
        assert "Handoff: transferred" not in text
        assert site.transfers == 1  # the server did commit: a recorded divergence, see docs/12


async def test_f3_muting_during_the_completion_does_not_report_a_transfer(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        gated, publication = await paused_completion(h, site)
        publication.muted = True
        h.room.touch("track_muted")
        gated.gate.set()
        await h.settle()
        assert not h.handoff.transferred and h.transfers == []
        assert h.holds == [True, False] and h.notes == [STATUS_INSTRUCTIONS["diverged"]]


async def test_f3_a_grant_that_expires_during_the_completion_is_refused_and_released(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        gated, _pub = await paused_completion(h, site)
        site.now += GRANT_TTL + timedelta(seconds=1)
        gated.gate.set()
        await h.settle()
        assert h.holds == [True, False] and h.notes == [STATUS_INSTRUCTIONS["refused"]]
        assert h.removed == [STAFF_USER] and site.transfers == 0 and not h.handoff.transferred


async def test_f3_a_retry_is_not_started_against_stale_presence(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, retry_seconds=0.3) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        # The reply of the first send is lost; the retry belongs to this loop (round 3, H3).
        site.fail_after.append(httpx2.ReadTimeout("synthetic: response lost"))
        h.room.join(STAFF_USER, live_mic())
        await asyncio.sleep(HOLD + 0.1)  # the first logical attempt is over; the retry waits
        h.room.leave(STAFF_USER)
        await asyncio.sleep(0.5)
        assert count(site, COMPLETE) == 1  # no further attempt against a room the human left
        assert h.notes == [STATUS_INSTRUCTIONS["unconfirmed"]] and not h.handoff.transferred


async def test_f3_notes_are_dropped_while_held_and_pass_after_the_release() -> None:
    class Session:
        input = SimpleNamespace(set_audio_enabled=lambda enabled: None)
        output = SimpleNamespace(set_audio_enabled=lambda enabled: None)

        async def interrupt(self, *, force: bool = False) -> None:
            return None

    hold = ConversationHold(Session())
    turns: list[str] = []
    notify = guard_notify(hold, turns.append)
    notify("before")
    hold.hold()
    notify("during: a code was entered")  # a caller-side event while held: no audible turn
    hold.release()
    notify("after")
    assert turns == ["before", "after"]


async def test_f3_a_tool_result_in_flight_when_the_hold_starts_makes_no_audible_model_turn() -> (
    None
):
    from livekit.agents import Agent, function_tool
    from livekit.agents.llm import FunctionToolCall

    from tests.fake_llm import FakeLLM, FakeLLMResponse

    started, release = asyncio.Event(), asyncio.Event()

    class Slow(Agent):
        def __init__(self) -> None:
            super().__init__(instructions="synthetic")

        @function_tool
        async def slow(self) -> str:
            """A slow lookup."""
            started.set()
            await release.wait()
            return "synthetic result"

    calls = FunctionToolCall(name="slow", arguments="{}", call_id="c1")
    script = [
        FakeLLMResponse(input="go", content="", ttft=0, duration=0, tool_calls=[calls]),
        FakeLLMResponse(input="synthetic result", content="reply", ttft=0, duration=0),
    ]
    fake = FakeLLM(fake_responses=script)
    chats = 0
    original = fake.chat

    def counting(*args: Any, **kwargs: Any) -> Any:
        nonlocal chats
        chats += 1
        return original(*args, **kwargs)

    fake.chat = counting
    async with AgentSession[None](llm=fake) as session:
        await session.start(Slow())
        run: asyncio.Future[Any] = asyncio.ensure_future(session.run(user_input="go"))
        await asyncio.wait_for(started.wait(), 3)
        ConversationHold(session).hold()  # the hold interrupts the generation in flight
        await asyncio.sleep(0.05)
        release.set()  # the tool finishes while held
        await asyncio.sleep(0.3)
        assert chats == 1  # the tool result produced no further audible model turn
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)


# --- F4: audio paths ---------------------------------------------------------------------------


async def test_f4_the_production_pin_binds_the_input_so_staff_never_takes_it_over() -> None:
    room = rtc.Room()
    room_io = sdk_room_io(room)
    session = SimpleNamespace(room_io=room_io)
    pinned = pin_caller(session, room, linked_identity_of(room_io))  # as the entrypoint does
    caller, staff = remote_participant(CALLER), remote_participant(STAFF_USER)
    room.emit("participant_connected", caller)
    assert linked_identity_of(room_io)() == CALLER and pinned() == CALLER
    room.emit("participant_disconnected", caller)  # the caller link clears
    room.emit("participant_connected", staff)  # staff admitted, present
    assert linked_identity_of(room_io)() is None  # model input does not move to staff
    assert room_io._participant_identity == CALLER
    room.emit("participant_connected", caller)
    assert linked_identity_of(room_io)() == CALLER


def test_f4_the_entrypoint_uses_that_wiring() -> None:
    import inspect

    from receptionist import agent, session_policy

    source = inspect.getsource(agent.receptionist_session)
    # S1-4b: the room is bound through the call binder (C-2), never by pinning the first caller.
    assert "call_binder.bind(" in source
    assert "pin_caller(" not in source and "pin_first_identity(" not in source
    assert "room_options(guest_identity)" in inspect.getsource(session_policy.start_session)


def test_f4_the_staff_page_plays_the_caller() -> None:
    js = (DEMO / "staff.js").read_text(encoding="utf-8")
    handler = js[js.index("E.TrackSubscribed") : js.index("E.TrackUnsubscribed")]
    assert "Track.Kind.Audio" in handler and "track.attach()" in handler


# --- F5: the worker's own structured line (the redaction itself: tests/test_log_redaction.py) ---


def test_f5_our_structured_line_carries_provider_model_and_class_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stack = gemini_stack()
    event = SimpleNamespace(error=SimpleNamespace(error=RuntimeError(MARK)))
    with caplog.at_level(logging.ERROR, logger="agent"):
        assert log_voice_error(stack, cast(Any, event)) is True
    (record,) = [r for r in caplog.records if r.name == "agent"]
    line = logging.Formatter().format(record) + record.getMessage()
    assert "RuntimeError" in line and stack.info.provider in line and stack.info.model in line
    assert MARK not in line


# --- N1, N5 ------------------------------------------------------------------------------------


async def test_n1_a_fresh_verification_adopted_meanwhile_survives_a_stale_refusal() -> None:
    future = datetime.now(UTC) + timedelta(minutes=10)
    session = SessionContext(Secret("t1"), verified_until=future)

    class Client:
        def __init__(self) -> None:
            self.session = session

        async def call(self, method: str, *args: Any, **kwargs: Any) -> Any:
            from receptionist.contract import CallOutcome

            # While this request is in flight a fresh verification is adopted (a new credential).
            session.set(Secret("t2"), verified_until=future + timedelta(minutes=5))
            return CallOutcome(method=method, status="rejected", code="policy_refused")

    out = await tools.get_my_profile(cast(Any, Client()))
    assert '"policy_refused"' in out  # the stale refusal is an ordinary rejection
    assert session.is_verified()  # but the newer verification is kept


async def test_n1_the_refusal_still_clears_the_verification_it_was_sent_under() -> None:
    future = datetime.now(UTC) + timedelta(minutes=10)
    session = SessionContext(Secret("t1"), verified_until=future)

    class Client:
        def __init__(self) -> None:
            self.session = session

        async def call(self, method: str, *args: Any, **kwargs: Any) -> Any:
            from receptionist.contract import CallOutcome

            return CallOutcome(method=method, status="rejected", code="policy_refused")

    await tools.get_my_profile(cast(Any, Client()))
    assert not session.is_verified() and session.ever_verified


def test_n5_a_long_server_zone_name_is_cut_in_the_log(caplog: pytest.LogCaptureFixture) -> None:
    from receptionist.contract import CallOutcome  # noqa: F401 - import check only

    tools_ = BookingTools(
        cast(Any, SimpleNamespace(session=SessionContext())),
        tools.KeyLedger(),
        ProposalStore(),
        business_timezone="America/Jamaica",
    )
    with caplog.at_level(logging.WARNING, logger="receptionist.booking"):
        tools_._check_timezone("Z" * 5000)
    (record,) = caplog.records
    assert len(record.getMessage()) < 300 and "Z" * 100 not in record.getMessage()


def test_the_n2_docs_say_no_spoken_line_after_takeover() -> None:
    root = Path(__file__).resolve().parents[1]
    html = (DEMO / "staff.html").read_text(encoding="utf-8")
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "fixed line" not in html.lower() or "no spoken line" in html.lower()
    assert re.search(r"no spoken line", readme, re.IGNORECASE)


def test_audio_grants_let_caller_and_staff_hear_each_other() -> None:
    """Nothing restricts subscriptions to the agent: the staff token subscribes
    (``handoff.LiveKitTokenMinter``: ``can_publish=False``, ``can_subscribe=True``; the worker
    grants the microphone later). The caller's demo token is the documented
    ``lk token create --join`` one with no restricting flag, and the SDK grant defaults
    (``livekit/api/access_token.py:47-48``) are publish and subscribe true, so the caller
    subscribes to the staff microphone and the staff token subscribes to the caller microphone."""
    from livekit import api

    from receptionist.handoff import LiveKitTokenMinter

    minter = LiveKitTokenMinter(Secret(LIVEKIT_KEY), Secret(LIVEKIT_SECRET))
    staff = minter.mint(identity=STAFF_USER, name="Sam", room="room-x", ttl=timedelta(minutes=1))
    claims = api.TokenVerifier(LIVEKIT_KEY, LIVEKIT_SECRET).verify(staff.reveal())
    assert claims.video is not None
    assert claims.video.can_subscribe is True and claims.video.can_publish is False
    assert claims.video.can_publish_sources == []
    # The caller side: a join-only grant carries the SDK defaults, and the documented command adds
    # no restriction (no source list, no subscribe flag, no hidden participant).
    default = api.VideoGrants(room_join=True, room="room-x")
    assert default.can_subscribe is True and default.can_publish is True
    readme = (DEMO.parent / "README.md").read_text(encoding="utf-8")
    command = next(line for line in readme.splitlines() if line.startswith("lk token create"))
    assert "--join" in command
    for restricting in ("--can-subscribe", "--allow-sources", "--hidden", "--can-publish"):
        assert restricting not in command
