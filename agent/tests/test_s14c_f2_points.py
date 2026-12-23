"""S1-4c F2, last review points: what a session's bookings are recorded as, the adopted-agent
lookup, a start that raised, and the cleanup of a start whose RoomIO close is slow (P-332)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest
from livekit.agents import Agent

from receptionist import model_session
from receptionist.booking import BookingRecord
from receptionist.caller_channel import AdoptedAgent
from receptionist.config import ApiCredential
from receptionist.model_session import ModelSessionFactory, worst_booking_record
from tests.booking_support import OWN_APPOINTMENT, OWN_VERSION
from tests.contract_fake import FakeSite
from tests.test_caller_channel import CALLER, RPC_STATE, SLOT_1400, SLOT_1500
from tests.test_s14c_f2_caller_after_recovery import (
    FakeAgentSession,
    Rig,
    answer,
    book_cut_short,
    propose,
    rig,
    verify,
)


async def _confirmed_change(r: Rig, agent: Any, kind: str) -> None:
    """A confirmed cancel or reschedule that commits."""
    if kind == "cancel":
        args: dict[str, str] = {"reason": "plans changed"}
    else:
        args = {"slot_id": SLOT_1500}
    await agent._booking.tools.propose_booking(
        kind, appointment_id=OWN_APPOINTMENT, expected_version=OWN_VERSION, **args
    )
    ref = (await r.room.invoke(RPC_STATE))["confirmation"]["ref"]
    assert (await answer(r, ref))["result"] == "confirmed"
    if kind == "cancel":
        await agent._booking.tools.cancel(OWN_APPOINTMENT, OWN_VERSION, "plans changed")
    else:
        await agent._booking.tools.reschedule(OWN_APPOINTMENT, SLOT_1500, OWN_VERSION)


@pytest.mark.parametrize("kind", ["cancel", "reschedule"])
async def test_a_committed_change_or_cancellation_is_recorded_as_made(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential, kind: str
) -> None:
    async with rig(site, credential, trusted_credential) as r:
        agent = r.recover()
        await verify(r, agent)
        await _confirmed_change(r, agent, kind)
        assert agent._booking.store.current() is None  # its proposal is gone
        assert agent.booking_record() == "made"


async def test_an_unsettled_action_outranks_a_made_one_in_the_same_session(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with rig(site, credential, trusted_credential) as r:
        agent = r.recover()
        await verify(r, agent)
        await _confirmed_change(r, agent, "cancel")
        assert agent.booking_record() == "made"
        ref = await propose(r, agent)
        assert (await answer(r, ref))["result"] == "confirmed"
        await book_cut_short(r, agent)
        assert agent.booking_record() == "unsettled"


@pytest.mark.parametrize(
    ("records", "worst"),
    [
        ([], "none"),
        (["none", "made", "none"], "made"),
        (["made", "unsettled"], "unsettled"),
        (["unsettled", "made", "none"], "unsettled"),
    ],
)
def test_the_worst_record_of_the_sessions_is_the_calls_record(
    records: list[BookingRecord], worst: str
) -> None:
    assert worst_booking_record(records) == worst


def test_no_agent_is_never_the_adopted_one() -> None:
    """With no adopted session, "is None the adopted agent?" is still no."""
    session: list[Any] = [None]
    adopted = AdoptedAgent(lambda: session[0])
    assert adopted.agent() is None
    assert adopted.is_adopted(None) is False
    agent = object()
    session[0] = SimpleNamespace(agent=agent)
    assert adopted.is_adopted(agent) is True
    assert adopted.is_adopted(None) is False


@pytest.mark.parametrize("error", [RuntimeError("MARKER-start"), asyncio.CancelledError()])
async def test_a_start_that_raised_is_kept_once_as_unsettled_and_still_cleaned_up(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    """The F2 record and F1's cleanup meet in one handler: both run, once each."""
    recorded: list[Any] = []
    gone: list[Any] = []

    async def failing_start(*_args: Any, **_kwargs: Any) -> None:
        raise error

    async def cleaned(session: Any) -> bool:
        return True

    monkeypatch.setattr(model_session, "AgentSession", lambda **_o: FakeAgentSession())
    monkeypatch.setattr(model_session, "start_session", failing_start)
    monkeypatch.setattr(model_session, "close_failed_start", cleaned)
    factory = ModelSessionFactory(
        room=cast(Any, object()),
        guest_identity=CALLER,
        new_model=object,
        make_agent=lambda model, seed: Agent(instructions="test"),
        session_options={},
        attach_usage=lambda session: None,
        on_close=lambda event, session: None,
        usage_sink=lambda usage, token=None: None,
        on_start_failed=lambda session, silent: recorded.append(session),
        on_start_gone=gone.append,
    )
    with pytest.raises(type(error)):
        await factory.start()
    (kept,) = factory.started
    assert recorded == [kept.session] and gone == [kept.session]
    assert kept.booking_record() == "unsettled"  # for the rest of the call, cleaned up or not


async def test_a_slow_room_io_close_is_not_cancelled_and_the_track_still_comes_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P-332: the cleanup of a start that raised waits half its limit for RoomIO's close, then
    unpublishes without it; the close runs on."""
    monkeypatch.setattr(model_session, "START_CLEANUP_LIMIT_S", 0.4)
    release = asyncio.Event()
    state = {"cancelled": False, "closed": False}
    unpublished: list[str] = []

    async def unpublish_track(sid: str) -> None:
        unpublished.append(sid)

    async def aclose() -> None:
        try:
            await release.wait()
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
        state["closed"] = True

    room = SimpleNamespace(local_participant=SimpleNamespace(unpublish_track=unpublish_track))
    room_io = SimpleNamespace(
        aclose=aclose,
        room=room,
        _audio_output=SimpleNamespace(_publication=SimpleNamespace(sid="TR_1")),
    )
    session = SimpleNamespace(
        _room_io=room_io, _activity=None, _next_activity=None, _forward_audio_atask=None
    )
    cleanup = asyncio.ensure_future(model_session.close_failed_start(cast(Any, session)))
    await asyncio.sleep(0.3)  # past half the limit
    assert unpublished == ["TR_1"]
    assert not state["cancelled"] and not cleanup.done()
    release.set()
    assert await cleanup is True
    assert state == {"cancelled": False, "closed": True}
    assert unpublished == ["TR_1"]  # once
