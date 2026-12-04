"""The AI is silent and deaf from the moment a validated staff member's audio is live until the
handoff completes (live acceptance call 2026-12-02: the model started a turn, in Spanish, during
the ~4 s between ``handoff.validate`` and ``handoff.complete``). If the completion is refused or
not confirmed, or the human leaves, the conversation continues exactly as before.

Hermetic: the runtime runs on the fake room and fake site; the session side is a recording fake
and, for the SDK's own flags, a real (never started) ``AgentSession``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx2
import pytest
from livekit.agents import AgentSession

from receptionist.config import ApiCredential
from receptionist.handoff import STATUS_INSTRUCTIONS, ConversationHold
from tests.contract_fake import FakeSite
from tests.handoff_support import COMPLETE, HOLD, STAFF_USER, handoff_call, live_mic
from tests.test_handoff import count, done, ready

REFUSED_TIMELINE = [("hold", True), ("hold", False), ("note", STATUS_INSTRUCTIONS["refused"])]

# --- when the hold starts and ends (HandoffRuntime) ---------------------------------------------


async def test_the_hold_begins_when_the_validated_staffs_audio_is_live_not_before(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        await asyncio.sleep(HOLD / 3)
        assert h.holds == []  # validated and admitted, nobody has joined: the AI keeps helping
        h.room.join(STAFF_USER, live_mic())
        assert h.holds == [True]  # at once, before the hold's wait and before `complete`
        assert count(site, COMPLETE) == 0
        await done(h)


async def test_on_success_the_ai_stays_held_and_exactly_one_completion_ends_the_call(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        await done(h)
        assert h.holds == [True]  # never given back: the session closes and the AI leaves
        assert h.timeline == [("hold", True), ("transfer",)]
        assert count(site, COMPLETE) == 1 and site.transfers == 1 and h.notes == []
        assert h.transfers == ["transferred"] and ticket


async def test_a_refused_completion_gives_the_conversation_back_before_telling_the_model(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        site.staff_authorized.discard(STAFF_USER)  # authorization lost after the validation
        h.room.join(STAFF_USER, live_mic())
        await h.settle()
        assert h.holds == [True, False]
        # Released first: the status instruction is spoken by a model that can speak again.
        assert h.timeline == REFUSED_TIMELINE
        assert site.transfers == 0 and h.transfers == [] and not h.handoff.transferred
        assert h.call.runtime.state == "active" and ticket
        assert count(site, COMPLETE) == 1


async def test_an_unconfirmed_completion_gives_the_conversation_back_and_a_retry_holds_again(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        site.fail_after.extend(httpx2.ReadTimeout("synthetic: response lost") for _ in range(4))
        h.room.join(STAFF_USER, live_mic())
        await h.settle(0.5)
        assert h.timeline[:3] == [
            ("hold", True),
            ("hold", False),
            ("note", STATUS_INSTRUCTIONS["unconfirmed"]),
        ]
        h.room.touch("track_subscribed")  # a later event retries with the same key
        await done(h)
        assert h.holds == [True, False, True]  # held again, then closed for good
        assert site.transfers == 1


async def test_the_human_leaving_or_muting_during_the_hold_gives_the_conversation_back(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        mic = live_mic()
        h.room.join(STAFF_USER, mic)
        await asyncio.sleep(HOLD / 3)
        assert h.holds == [True]
        mic.muted = True
        h.room.touch("track_muted")
        assert h.holds == [True, False]
        mic.muted = False
        h.room.touch("track_unmuted")
        assert h.holds == [True, False, True]
        await asyncio.sleep(HOLD / 3)
        h.room.leave(STAFF_USER)
        assert h.holds == [True, False, True, False]
        await h.settle()
        assert count(site, COMPLETE) == 0 and site.transfers == 0 and h.notes == []


async def test_the_caller_leaving_during_the_hold_gives_the_conversation_back(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    present = [True]
    async with handoff_call(
        site, credential, trusted_credential, caller_present=lambda: present[0]
    ) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        assert h.holds == [True]
        await asyncio.sleep(HOLD / 3)
        present[0] = False
        await h.settle()  # the hold ends without a completion: it is released, not stuck
        assert h.holds == [True, False]
        assert count(site, COMPLETE) == 0 and site.transfers == 0


async def test_a_failing_hold_callback_never_breaks_the_handoff(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)

        def broken(_held: bool) -> None:
            raise RuntimeError("synthetic: session closed")

        h.handoff._on_hold = broken
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        await done(h)
        assert site.transfers == 1 and count(site, COMPLETE) == 1


# --- what the hold does to the session (ConversationHold) ---------------------------------------


class RecordingSession:
    """Records input/output switches and interrupts, in order."""

    def __init__(self, *, interrupt_fails: bool = False) -> None:
        self.order: list[str] = []
        self.interrupt_fails = interrupt_fails
        self.generated: list[str] = []
        outer = self

        class Switch:
            def __init__(self, name: str) -> None:
                self.name = name

            def set_audio_enabled(self, enabled: bool) -> None:
                outer.order.append(f"{self.name}:{enabled}")

        self.input = Switch("input")
        self.output = Switch("output")

    def interrupt(self, *, force: bool = False) -> asyncio.Future[None]:
        self.order.append(f"interrupt:{force}")
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        if self.interrupt_fails:
            future.set_exception(RuntimeError("synthetic: not running"))
        else:
            future.set_result(None)
        return future

    def generate_reply(self, **_: Any) -> None:  # the hold must never start a generation
        self.generated.append("generate_reply")

    def say(self, *_: Any, **__: Any) -> None:  # nor speak a scripted line
        self.generated.append("say")


async def test_hold_stops_input_and_output_then_cancels_the_current_turn() -> None:
    session = RecordingSession()
    hold = ConversationHold(session)
    hold(True)
    await asyncio.sleep(0)
    # Input first (no new audio reaches the model), output second (a generation that starts now
    # has no audio sink), then the turn in progress is cancelled with its playout buffer.
    assert session.order == ["input:False", "output:False", "interrupt:True"]
    assert session.generated == []  # no reply, no scripted line, no announcement


async def test_release_gives_input_and_output_back_and_hold_again_works() -> None:
    session = RecordingSession()
    hold = ConversationHold(session)
    hold(True)
    await asyncio.sleep(0)
    hold(False)
    assert session.order[-2:] == ["output:True", "input:True"]
    hold(True)
    await asyncio.sleep(0)
    assert session.order[-3:] == ["input:False", "output:False", "interrupt:True"]


async def test_a_failing_interrupt_still_leaves_the_ai_deaf_and_mute() -> None:
    session = RecordingSession(interrupt_fails=True)
    ConversationHold(session)(True)
    await asyncio.sleep(0.01)  # the failure is logged, never raised
    assert session.order[:2] == ["input:False", "output:False"]


@pytest.mark.parametrize("release", [False, True])
async def test_the_sdks_own_switches_are_what_the_hold_flips(release: bool) -> None:
    """On the real (never started) ``AgentSession`` the hold flips ``session.input`` and
    ``session.output``: livekit-agents 1.8.12 ``voice/io.py:597`` (input) and ``:720`` (output)."""
    session: AgentSession[None] = AgentSession()
    hold = ConversationHold(session)
    hold(True)
    await asyncio.sleep(0)  # the interrupt of a session that is not running is only logged
    assert session.input.audio_enabled is False and session.output.audio_enabled is False
    if release:
        hold(False)
        assert session.input.audio_enabled is True and session.output.audio_enabled is True
