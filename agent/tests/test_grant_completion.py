"""B3: the handoff completes only on a confirmed grant; a committed one stays a transfer. The
real ``HandoffRuntime`` and the real supervisor over the real ``LiveKitAPI`` on a local socket."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

from receptionist import call_contract as cc
from receptionist.config import ApiCredential
from tests.contract_fake import FakeSite
from tests.grant_support import Call, server, short_limits, until
from tests.handoff_support import (
    COMPLETE,
    STAFF_USER,
    Harness,
    handoff_call,
    live_mic,
    request_grant,
)
from tests.livekit_socket import SocketServer

__all__ = ["server", "short_limits"]


def _completions(site: FakeSite) -> int:
    return [r.path for r in site.requests].count(COMPLETE)


@asynccontextmanager
async def _wired(
    call: Call, site: FakeSite, credential: ApiCredential, trusted: ApiCredential
) -> AsyncIterator[Harness]:
    """The handoff runtime wired to the supervisor as ``agent.py`` wires it."""
    async with handoff_call(site, credential, trusted, close_on_transfer=False) as h:
        sup, runtime = call.sup, h.handoff

        async def committed() -> None:
            await sup.submit(sup.event(cc.EVENT_ADMISSION_COMPLETED))

        async def remove(identity: str) -> None:
            await call.ports.remove_participant(identity, 0)

        runtime._on_transferred = committed
        runtime._remove = remove
        runtime._admit_staff = sup.admit_staff
        runtime._admitting = sup.admitting
        runtime._may_complete = sup.may_complete
        sup.watch_grants(confirmed=runtime.grant_confirmed, failed=runtime.withdraw_ungranted)
        await call.escalated()
        ticket = await h.escalate()
        assert await runtime.present(await request_grant(site, ticket)) is not None
        yield h


async def _staff_joins_and_speaks(call: Call, h: Harness) -> None:
    h.room.join(STAFF_USER, live_mic())
    await call.sup.staff_joined(STAFF_USER, "s1")


@pytest.mark.usefixtures("short_limits")
async def test_nothing_is_committed_on_a_grant_that_is_never_answered_in_time(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    """The grant may have worked (the staff audio is live), and both answers come too late."""
    call = Call(server)
    async with _wired(call, site, credential, trusted_credential) as h:
        server.plan["UpdateParticipant"] = ["ok", 0.45, 0.45, "ok"]
        await _staff_joins_and_speaks(call, h)
        await until(lambda: call.state == "initial_hold")
        h.room.leave(STAFF_USER)  # what the answered removal does
        await h.settle()
        assert _completions(site) == 0 and not h.handoff.transferred
        assert server.methods().count("RemoveParticipant") == 1
        # A new grant admits the person again.
        ticket = await h.escalate()
        assert await h.handoff.present(await request_grant(site, ticket)) is not None
    await call.close()


async def test_a_slow_confirmed_grant_still_completes_after_it(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    """The hold is over long before the answer: the completion waits, then runs."""
    call = Call(server)
    async with _wired(call, site, credential, trusted_credential) as h:
        server.plan["UpdateParticipant"] = ["ok", 0.5, "ok"]
        joining = _staff_joins_and_speaks(call, h)
        await joining
        await until(lambda: call.state == cc.STATE_TRANSFERRED, 10)
        assert _completions(site) == 1 and h.handoff.transferred
    await call.close()


@pytest.mark.usefixtures("short_limits")
async def test_a_failed_grant_after_the_commit_stays_a_transfer_with_the_staff_grace(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    call = Call(server)
    async with _wired(call, site, credential, trusted_credential) as h:
        await _staff_joins_and_speaks(call, h)
        await until(lambda: call.state == cc.STATE_TRANSFERRED, 10)
        server.plan["UpdateParticipant"] = ["stall", "stall", "ok"]
        call.ports.floor.forget(STAFF_USER)  # as route_joined does for a new connection
        await call.sup.staff_joined(STAFF_USER, "s2")  # a reconnect: the grant again (T56)
        assert call.state == cc.STATE_TRANSFERRED and h.handoff.transferred
        assert cc.TIMER_STAFF_GRACE in call.sup.machine.ctx.timers
        assert call.log.count("ai.session_start") == 0
        # Back within the grace: granted, the grace is over.
        call.ports.floor.forget(STAFF_USER)
        await call.sup.staff_joined(STAFF_USER, "s3")
        assert cc.TIMER_STAFF_GRACE not in call.sup.machine.ctx.timers
    await call.close()
