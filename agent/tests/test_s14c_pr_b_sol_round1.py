"""S1-4c PR B, security review round 1: the activation is never re-sent behind the worker's own
check, a hold release that fails leaves the AI silent, and no keyed write is sent after its limit.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx2
import pytest

from receptionist import call_contract as cc
from receptionist.call_wiring import EscalationMap, settle_escalations
from receptionist.config import ApiCredential
from receptionist.frappe_client import FrappeClient
from receptionist.handoff import ConversationHold
from tests.conftest import BASE_URL
from tests.test_call_live import StubSupervisor, until
from tests.test_s14c_pr_b_fix2_recovery import RELEASE, Rig, _reach_t31
from tests.test_s14c_pr_b_round1 import Router, handlers, unknown
from tests.test_supervisor import CALL_KEY, settle

TICKET = "ticket-live-0001"
RESET = "handoff.reset_after_recovery"
RESET_HEAD = "frappe.reset_after_recovery"
SET_HEAD = "frappe.call_live_set"


# --- 1. the activation through the real client --------------------------------------------------


class Admissions(StubSupervisor):
    """The stub supervisor with admissions that a recovery (T31) closes."""

    open = True

    def admitting(self) -> bool:
        return self.open


async def test_no_second_activation_is_sent_by_the_client_after_the_recovery(
    trusted_credential: ApiCredential,
) -> None:
    """The real ``FrappeClient`` retries a keyed call once by itself. For the activation that would
    skip ``admitting()``: the first -on is in flight, T31 closes admissions, the transport fails."""
    in_flight = asyncio.Event()
    recovered = asyncio.Event()
    keys: list[str] = []

    async def server(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path.endswith("calls.set_call_live")
        assert json.loads(request.content)["live"] is True
        keys.append(request.headers["idempotency-key"])
        in_flight.set()
        await recovered.wait()
        raise httpx2.ReadError("synthetic: connection lost")

    supervisor = Admissions()
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    tasks: set[asyncio.Task[Any]] = set()
    async with FrappeClient(
        BASE_URL, trusted_credential, transport=httpx2.MockTransport(server)
    ) as client:
        effects = handlers(
            trusted=client, supervisor=supervisor, escalations=escalations, audits=[], tasks=tasks
        )
        await effects[SET_HEAD](SET_HEAD)
        await asyncio.wait_for(in_flight.wait(), 1)
        supervisor.open = False
        recovered.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 1)
    assert keys == [f"live-{CALL_KEY}-1-on"]


# --- 2. a release that fails leaves the AI silent -----------------------------------------------


class Audio:
    """A session's two audio switches. ``fails`` names the switch that cannot be turned on."""

    def __init__(self, fails: str | None = None) -> None:
        self.on = {"input": True, "output": True}
        self.input = self._switch("input", fails)
        self.output = self._switch("output", fails)

    def _switch(self, name: str, fails: str | None) -> Any:
        state = self.on

        class Switch:
            def set_audio_enabled(self, enabled: bool) -> None:
                if enabled and fails == name:
                    raise RuntimeError(f"synthetic: {name} failed")
                state[name] = enabled

        return Switch()

    async def interrupt(self, *, force: bool = False) -> None:
        del force


@pytest.mark.parametrize("fails", ["input", "output"])
async def test_a_failed_release_leaves_the_ai_silent_and_held(fails: str) -> None:
    audio = Audio(fails=fails)
    hold = ConversationHold(audio)
    hold.hold()
    await settle()
    with pytest.raises(RuntimeError, match=f"{fails} failed"):  # the first error, not a later one
        hold.release()
    assert audio.on == {"input": False, "output": False}
    assert hold.held is True


async def test_a_switch_that_cannot_be_turned_off_does_not_hide_the_first_error() -> None:
    audio = Audio(fails="input")
    hold = ConversationHold(audio)
    hold.hold()
    await settle()

    class Broken:
        def set_audio_enabled(self, enabled: bool) -> None:
            raise RuntimeError(f"synthetic: input {'on' if enabled else 'off'}")

    audio.input = Broken()
    with pytest.raises(RuntimeError, match="input on"):
        hold.release()
    assert audio.on["output"] is False
    assert hold.held is True


async def test_a_normal_release_is_unchanged() -> None:
    audio = Audio()
    hold = ConversationHold(audio)
    hold.hold()
    await settle()
    hold.release()
    assert audio.on == {"input": True, "output": True}
    assert hold.held is False


async def test_the_old_ai_is_silent_when_everything_about_its_end_fails() -> None:
    """Release, close and unpublish all fail: the recovery still starts a new session, and the old
    one, which could not be closed, must not be able to speak beside it."""
    rig = Rig()
    audio = Audio(fails="input")
    hold = ConversationHold(audio)
    hold.hold()
    await settle()
    heard_at_start: list[bool] = []
    start = rig.ports.start_ai_session

    class Held:
        def silence(self) -> None:
            return None

        async def aclose(self) -> None:
            raise RuntimeError("synthetic: close failed")

    async def release(name: str) -> None:
        hold.release()

    async def unpublish() -> None:
        raise RuntimeError("synthetic: unpublish failed")

    async def starting() -> Any:
        heard_at_start.append(audio.on["output"])
        return await start()

    rig.ports.handlers[RELEASE] = release
    rig.ports.unpublish_ai_audio = unpublish  # type: ignore[method-assign]
    rig.ports.start_ai_session = starting  # type: ignore[method-assign]
    rig.sup.attach_ai_session(Held())
    await _reach_t31(rig)
    await rig.until_settled(lambda: rig.sup.machine.state == cc.STATE_AI_ACTIVE)
    assert heard_at_start == [False]
    assert audio.on["output"] is False


# --- 3. no request after the limit ---------------------------------------------------------------


async def test_no_request_is_sent_when_the_limit_passed_during_the_pause() -> None:
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    audits: list[str] = []
    trusted = Router({RESET: [unknown(RESET)]})
    effects = handlers(
        trusted=trusted,
        supervisor=StubSupervisor(),
        escalations=escalations,
        audits=audits,
        retry_ms=(60, 60),
    )
    await effects[RESET_HEAD](f"{RESET_HEAD}:unanswered")
    await until(lambda: len(trusted.sent(RESET)) == 1)
    await settle_escalations(escalations, 5)  # the window closes while the write is pausing
    await until(lambda: audits == ["reset.unconfirmed"])
    assert len(trusted.sent(RESET)) == 1
