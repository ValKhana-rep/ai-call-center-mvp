"""P-356: ``handoff.complete`` is in flight, the staff connection is replaced, the new grant gets
no answer twice, and the server commits meanwhile: before the failed grant settles, while its
tries run, or after the call is back in the hold. The real supervisor and ``HandoffRuntime`` over
the real ``LiveKitAPI`` on a local socket."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from livekit import rtc

from receptionist import call_contract as cc
from receptionist.call_wiring import route_joined, route_left
from receptionist.config import ApiCredential
from receptionist.handoff import COMPLETE_METHOD
from tests.contract_fake import FakeSite
from tests.grant_support import GUEST, Call, grants, server, short_limits, until
from tests.handoff_support import STAFF_USER, Harness, handoff_call, live_mic
from tests.livekit_socket import SocketServer
from tests.test_grant_completion import _wired

__all__ = ["server", "short_limits"]


class _SlowReply:
    """The trusted client, but the reply to ``handoff.complete`` waits: the server has committed."""

    def __init__(self, real: Any) -> None:
        self._real = real
        self.sent = asyncio.Event()
        self.answer = asyncio.Event()

    async def call(self, method: str, body: Any, **kwargs: Any) -> Any:
        outcome = await self._real.call(method, body, **kwargs)
        if method == COMPLETE_METHOD:
            self.sent.set()
            await self.answer.wait()
        return outcome


def _staff(sid: str, reason: int | None = None) -> Any:
    return SimpleNamespace(identity=STAFF_USER, sid=sid, disconnect_reason=reason)


@asynccontextmanager
async def _reconnected_during_the_completion(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted: ApiCredential,
    **settings: int,
) -> AsyncIterator[tuple[Call, Harness, _SlowReply]]:
    """The first grant is confirmed and ``complete`` is in flight; the connection drops (T45)
    and is back (T32, T40), and the new grant is not answered."""
    call = Call(server, **settings)
    async with _wired(call, site, credential, trusted) as h:
        slow = _SlowReply(h.handoff._trusted)
        h.handoff._trusted = slow  # type: ignore[assignment]
        server.plan["UpdateParticipant"] = ["ok", "ok", "ok", "stall", "stall", "stall", "ok"]
        h.room.join(STAFF_USER, live_mic())
        await route_joined(call.sup, call.ports, GUEST, _staff("s1"))
        await asyncio.wait_for(slow.sent.wait(), 5)
        h.room.leave(STAFF_USER)
        lost = rtc.DisconnectReason.SIGNAL_CLOSE
        await route_left(call.sup, call.ports, GUEST, _staff("s1", lost))
        assert call.state == "initial_hold"
        h.room.join(STAFF_USER, live_mic())
        await route_joined(call.sup, call.ports, GUEST, _staff("s2"))
        await until(lambda: grants(server).count(True) == 2)
        yield call, h, slow
    await call.close()


@pytest.mark.parametrize("when", ["before_the_grant_fails", "during_the_tries"])
@pytest.mark.usefixtures("short_limits")
async def test_a_commit_before_the_hold_is_back_ends_with_the_ai(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    when: str,
) -> None:
    async with _reconnected_during_the_completion(server, site, credential, trusted_credential) as (
        call,
        _,
        slow,
    ):
        server.plan["RemoveParticipant"] = ["stall", "stall", "ok"]
        if when == "during_the_tries":
            await until(lambda: "floor.grant_failed" in call.audits)
        slow.answer.set()
        await until(lambda: call.state == cc.STATE_AI_ACTIVE, 10)
        assert call.sup.machine.ctx.recovery_reason == "staff_left"
        assert server.methods().count("RemoveParticipant") >= 1
        assert site.transfers == 1


@pytest.mark.usefixtures("short_limits")
async def test_a_commit_after_the_withdrawal_returns_the_guest_to_the_ai_at_once(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    async with _reconnected_during_the_completion(
        server, site, credential, trusted_credential, initial_hold_max_ms=6_000
    ) as (call, h, slow):
        await until(lambda: call.state == "initial_hold", 10)
        slow.answer.set()
        await until(lambda: h.call.runtime.evidence.handoff_diverged, 5)
        assert not h.handoff.transferred and h.transfers == []
        # Row T34: not at the hold limit (6 s from the escalation), at once.
        await until(lambda: call.state == cc.STATE_AI_ACTIVE, 3)
        assert call.sup.machine.ctx.recovery_reason == "staff_left"


async def test_a_withdrawal_when_the_admission_is_already_gone_still_holds_the_ai(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        assert h.handoff._admission is None
        h.handoff.withdraw_ungranted()
        assert h.holds == [True]


async def test_a_withdrawal_after_the_transfer_changes_nothing(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        h.handoff.transferred = True
        h.handoff.withdraw_ungranted()
        assert h.holds == [] and h.handoff._withdrawals == 0
