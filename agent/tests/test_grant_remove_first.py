"""P-357: a person whose admission is over (refused, diverged, expired, capped) is removed BEFORE
the AI is released: an unanswered removal is not silence. A person who has left or muted delays
nothing."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import httpx2
import pytest

from receptionist.config import ApiCredential
from receptionist.handoff import COMPLETE_METHOD, MAX_COMPLETION_CYCLES
from tests.contract_fake import FakeSite
from tests.grant_support import Call, quick_rounds, server, short_limits, until
from tests.handoff_support import (
    STAFF_USER,
    Harness,
    handoff_call,
    live_mic,
    release_grant,
    request_grant,
)
from tests.livekit_socket import SocketServer
from tests.test_grant_withdraw import _held_call, _mic

__all__ = ["quick_rounds", "server", "short_limits"]
WAYS = ("refused", "diverged", "expired_in_the_hold", "expired_after_a_send", "capped")


@dataclass
class _Removal:
    """The worker's removal: answered when ``answer`` is set; raises when ``fails``."""

    fails: bool = False
    asked: asyncio.Event = field(default_factory=asyncio.Event)
    answer: asyncio.Event = field(default_factory=asyncio.Event)

    async def __call__(self, identity: str) -> None:
        self.asked.set()
        if self.fails:
            raise TimeoutError
        await asyncio.wait_for(self.answer.wait(), 6)


class _Before:
    """The trusted client with something that happens just before ``handoff.complete``."""

    def __init__(self, real: Any, happen: Any) -> None:
        self._real, self._happen = real, happen

    async def call(self, method: str, body: Any, **kwargs: Any) -> Any:
        if method == COMPLETE_METHOD:
            self._happen()
        return await self._real.call(method, body, **kwargs)


@dataclass
class _Case:
    h: Harness
    removal: _Removal
    unshown: list[str]
    caller: list[bool]


@asynccontextmanager
async def _case(
    site: FakeSite,
    credential: ApiCredential,
    trusted: ApiCredential,
    way: str,
    *,
    fails: bool = False,
    meanwhile: Any = None,
    gate: Call | None = None,
    granted: bool = False,
) -> AsyncIterator[_Case]:
    """A live person, the AI held, and the admission about to end ``way``."""
    caller = [True]
    async with handoff_call(site, credential, trusted, caller_present=lambda: caller[0]) as h:
        removal = _Removal(fails)
        unshown: list[str] = []
        h.handoff._remove = removal
        h.handoff._on_unshown = unshown.append
        h.handoff._may_publish = lambda identity: granted
        if gate is not None:  # the real release gate and unshown set of the supervisor
            h.handoff._release_gate = gate.sup.gate_release
            h.handoff._on_unshown = gate.sup.not_shown_silent
        ticket = await h.escalate()
        token = await request_grant(site, ticket)
        assert await h.handoff.present(token) is not None
        admission = h.handoff._admission
        assert admission is not None

        def happen() -> None:
            if way == "diverged":
                caller[0] = False  # the server commits; the caller's room entry is gone
            elif way == "expired_after_a_send":
                site.now += timedelta(minutes=6)
                site.fail_before = [httpx2.ConnectError("down") for _ in range(8)]
            elif way == "capped":
                site.fail_before = [httpx2.ConnectError("down") for _ in range(8)]
                h.handoff._interrupted.set()
            if meanwhile is not None:
                meanwhile(h)

        h.handoff._trusted = _Before(h.handoff._trusted, happen)  # type: ignore[assignment]
        if way == "refused":
            release_grant(site, token)
        if way == "capped":
            h.handoff._cycles[admission.grant_id] = MAX_COMPLETION_CYCLES - 1
        if way == "expired_in_the_hold":
            h.handoff._hold = 30
        h.room.join(STAFF_USER, live_mic())
        await until(lambda: h.holds == [True])
        if way == "expired_in_the_hold":
            site.now += timedelta(minutes=6)
            if meanwhile is not None:
                meanwhile(h)
        yield _Case(h, removal, unshown, caller)


@pytest.mark.parametrize("way", WAYS)
async def test_the_ai_is_released_only_after_the_removal_is_answered(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential, way: str
) -> None:
    async with _case(site, credential, trusted_credential, way) as c:
        await asyncio.wait_for(c.removal.asked.wait(), 5)
        await c.h.settle()
        assert False not in c.h.holds and c.h.notes == []
        c.removal.answer.set()
        await until(lambda: c.h.holds[-1] is False)
        await c.h.settle()
        notes = [entry for entry in c.h.timeline if entry[0] == "note"]
        if notes:  # told only once the AI can speak
            assert c.h.timeline.index(("hold", False)) < c.h.timeline.index(notes[0])


def _leave(h: Harness) -> None:
    h.room.leave(STAFF_USER)


def _mute(h: Harness) -> None:
    _mic(h, STAFF_USER, muted=True)


@pytest.mark.parametrize("gone", [_leave, _mute])
@pytest.mark.parametrize("way", ["refused", "expired_in_the_hold"])
async def test_a_person_who_has_left_or_muted_without_a_grant_delays_nothing(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    way: str,
    gone: Any,
) -> None:
    async with _case(site, credential, trusted_credential, way, meanwhile=gone) as c:
        await until(lambda: c.h.holds[-1] is False, 2)  # no removal is answered
        c.removal.answer.set()


@pytest.mark.parametrize("way", WAYS)
async def test_a_removal_that_never_succeeds_frees_the_ai_only_when_the_person_is_gone(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    way: str,
) -> None:
    call = Call(server)
    server.plan["RemoveParticipant"] = ["fail"]
    await call.connecting()  # where a release counts
    async with _case(site, credential, trusted_credential, way, fails=True, gate=call) as c:
        await until(lambda: call.sup._unshown == {STAFF_USER})
        await asyncio.sleep(1.5)  # asked again and again, never answered
        assert False not in c.h.holds and c.h.notes == []
        assert server.methods().count("RemoveParticipant") >= 2
        _leave(c.h)
        await call.sup.staff_left(STAFF_USER, "s1", "CLIENT_INITIATED")
        await until(lambda: c.h.holds[-1] is False)
    await call.close()


@pytest.mark.parametrize("way", ["refused", "expired_in_the_hold"])
async def test_a_muted_person_whose_grant_may_be_live_is_removed_first(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential, way: str
) -> None:
    """Unknown is not silent: a mute can be undone at any moment."""
    async with _case(site, credential, trusted_credential, way, meanwhile=_mute, granted=True) as c:
        await asyncio.wait_for(c.removal.asked.wait(), 5)
        await c.h.settle()
        assert c.h.holds[-1] is True  # a mute before the expiry releases and it is held again
        c.removal.answer.set()
        await until(lambda: c.h.holds[-1] is False)


async def test_a_muted_person_not_removed_who_unmutes_holds_the_ai_again(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with _case(
        site, credential, trusted_credential, "refused", fails=True, meanwhile=_mute
    ) as c:
        await until(lambda: c.h.holds == [True, False])
        await c.h.settle()
        _mic(c.h, STAFF_USER, muted=False)
        await until(lambda: c.unshown == [STAFF_USER])
        await c.h.settle()
        assert c.h.holds == [True, False, True]


def _refuse(site: FakeSite) -> None:
    for grant in site.grants.values():
        grant.status = "revoked"


@pytest.mark.usefixtures("short_limits")
async def test_an_unanswered_removal_keeps_the_ai_held_until_the_call_ends(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    """Neither the removal nor the hold limit's revoke is ever answered and the person stays
    live: no AI audio, and the call ends (not later than the hold limit and the silence check)."""
    async with _held_call(
        server, site, credential, trusted_credential, initial_hold_max_ms=4_000
    ) as (call, h, hold, ses):
        server.plan["UpdateParticipant"] = ["ok", "ok", "stall"]
        server.plan["RemoveParticipant"] = ["stall"]
        _refuse(site)
        h.room.join(STAFF_USER, live_mic())
        call.room.publish_audio(STAFF_USER)
        await call.sup.staff_joined(STAFF_USER, "s1")
        began = asyncio.get_running_loop().time()
        while not call.sup.machine.ended:
            assert ses.on["output"] is False or not hold.held
            assert ses.on == {"input": False, "output": False}
            await asyncio.sleep(0.05)
            assert asyncio.get_running_loop().time() - began < 12
        assert call.sup.machine.ctx.end_reason == "floor_unverifiable"


@pytest.mark.usefixtures("quick_rounds")
@pytest.mark.usefixtures("short_limits")
async def test_the_ai_is_released_after_a_removal_that_heals(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    async with _held_call(server, site, credential, trusted_credential) as (call, h, hold, _):
        server.plan["RemoveParticipant"] = ["stall", "stall", "ok"]
        _refuse(site)
        h.room.join(STAFF_USER, live_mic())
        await call.sup.staff_joined(STAFF_USER, "s1")
        await until(lambda: "RemoveParticipant" in server.methods())
        await until(lambda: server.methods().count("RemoveParticipant") >= 3, 8)
        await asyncio.sleep(0.2)  # healed, and some rounds
        assert hold.held
        await call.past_the_hold_limit()
        await until(lambda: not hold.held, 8)


async def test_room_events_while_a_release_is_owed_do_not_hold_again(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with _case(site, credential, trusted_credential, "refused") as c:
        await asyncio.wait_for(c.removal.asked.wait(), 5)
        held = list(c.h.holds)
        for _ in range(3):
            c.h.room.touch()
        assert c.h.holds == held
        c.removal.answer.set()


async def test_an_earlier_commit_is_not_read_for_a_new_admission(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    """P-356: the supervisor takes the person before the runtime records the admission."""
    async with handoff_call(site, credential, trusted_credential) as h:
        seen: list[bool] = []

        async def admit(staff_user: str) -> bool:
            seen.append(h.handoff.server_committed)
            return False  # and nothing is minted, so no later reset either

        h.handoff._admit_staff = admit
        h.handoff.server_committed = True  # left by an earlier admission
        ticket = await h.escalate()
        assert await h.handoff.present(await request_grant(site, ticket)) is None
        assert seen == [False]
