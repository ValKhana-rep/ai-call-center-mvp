"""B3: the handoff completes only on a confirmed grant; after a committed one the guest goes
back to the AI and the completion stays. The
real ``HandoffRuntime`` and the real supervisor over the real ``LiveKitAPI`` on a local socket."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest

from receptionist import call_contract as cc
from receptionist.config import ApiCredential
from tests.contract_fake import FakeSite
from tests.grant_support import Call, quick_rounds, server, short_limits, until
from tests.handoff_support import (
    COMPLETE,
    OTHER_STAFF,
    STAFF_USER,
    Harness,
    handoff_call,
    live_mic,
    release_grant,
    request_grant,
)
from tests.livekit_socket import SocketServer

__all__ = ["quick_rounds", "server", "short_limits"]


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
        runtime._on_late_commit = sup.late_commit
        runtime._escalation = lambda: sup.machine.ctx.escalations
        runtime._remove = remove
        runtime._admit_staff = sup.admit_staff
        runtime._admitting = sup.admitting
        runtime._may_complete = sup.may_complete
        runtime._release_gate = sup.gate_release
        runtime._on_unshown = sup.not_shown_silent
        runtime._may_publish = sup.may_publish
        sup.watch_grants(
            confirmed=runtime.grant_confirmed,
            failed=runtime.withdraw_ungranted,
            committed=lambda: runtime.server_committed,
        )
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
async def test_a_failed_grant_after_the_commit_gives_the_guest_back_to_the_ai_at_once(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    """We revoked and removed them ourselves, so no grace: nobody can return to it (T54)."""
    call = Call(server)
    async with _wired(call, site, credential, trusted_credential) as h:
        await _staff_joins_and_speaks(call, h)
        await until(lambda: call.state == cc.STATE_TRANSFERRED, 10)
        server.plan["UpdateParticipant"] = ["stall", "stall", "ok"]
        call.log.clear()
        call.ports.floor.forget(STAFF_USER)  # as route_joined does for a new connection
        await call.sup.staff_joined(STAFF_USER, "s2")  # a reconnect: the grant again (T56)
        assert call.state in cc.RECOVERY_STATES
        assert cc.TIMER_STAFF_GRACE not in call.sup.machine.ctx.timers
        await until(lambda: call.state == cc.STATE_AI_ACTIVE, 5)
        assert call.log.index("ai.session_start") < call.log.index("ai.say")
        # The first line is the one of a colleague who left, not of one nobody could reach.
        assert call.sup.machine.ctx.recovery_reason == "staff_left"
        # The completion stays committed, once, to the same person (the reset of T54, which
        # clears the ticket's handoff status, is not run by this harness).
        assert site.transfers == 1 and h.handoff.completed_staff_user == STAFF_USER
        summary = h.call.runtime.evidence.summary("escalated", disconnected=True)
        assert "Handoff: transferred." in summary
    await call.close()


async def test_an_ordinary_loss_after_the_commit_keeps_the_staff_grace(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    call = Call(server)
    async with _wired(call, site, credential, trusted_credential) as h:
        await _staff_joins_and_speaks(call, h)
        await until(lambda: call.state == cc.STATE_TRANSFERRED, 10)
        await call.sup.staff_left(STAFF_USER, "s1", "SIGNAL_CLOSE")
        assert call.state == cc.STATE_TRANSFERRED
        assert cc.TIMER_STAFF_GRACE in call.sup.machine.ctx.timers
    await call.close()


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.usefixtures("short_limits")
async def test_only_a_failed_admission_withdraws_the_handoff_admission(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    committed: bool,
) -> None:
    call = Call(server)
    async with _wired(call, site, credential, trusted_credential) as h:
        withdrawn: list[bool] = []
        call.sup.watch_grants(
            confirmed=h.handoff.grant_confirmed, failed=lambda: withdrawn.append(True)
        )
        if committed:
            await _staff_joins_and_speaks(call, h)
            await until(lambda: call.state == cc.STATE_TRANSFERRED, 10)
            call.ports.floor.forget(STAFF_USER)
        server.plan["UpdateParticipant"] = (["stall"] if committed else ["ok", "stall"]) + [
            "stall",
            "ok",
        ]
        await call.sup.staff_joined(STAFF_USER, "s2")
        await until(lambda: "floor.grant_failed" in call.audits)
        assert withdrawn == ([] if committed else [True])
    await call.close()


async def test_the_withdrawn_admission_keeps_the_ai_held_and_the_next_one_holds_again(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket = await h.escalate()
        first = await request_grant(site, ticket)
        assert await h.handoff.present(first) is not None
        h.handoff._may_complete = lambda: False
        h.room.join(STAFF_USER, live_mic())
        await h.settle()
        assert h.holds == [True]
        h.handoff.withdraw_ungranted()
        h.room.leave(STAFF_USER)
        await h.settle()
        assert h.holds == [True]  # not released: the call is back in its hold
        release_grant(site, first)
        assert await h.handoff.present(await request_grant(site, ticket)) is not None
        h.room.join(STAFF_USER, live_mic())
        await h.settle()
        assert h.holds == [True, True]  # this runtime holds again for the new admission


@pytest.mark.usefixtures("quick_rounds")
@pytest.mark.usefixtures("short_limits")
async def test_the_handoff_releases_no_hold_while_somebody_is_not_shown_silent(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    """P2: A's grant, revoke and removal go unanswered; B, admitted after A's grant ran out,
    mutes before the completion."""
    call = Call(server)
    async with _wired(call, site, credential, trusted_credential) as h:
        server.plan["UpdateParticipant"] = ["ok", "stall"]
        server.plan["RemoveParticipant"] = ["stall"]
        await _staff_joins_and_speaks(call, h)
        await until(lambda: call.state == "initial_hold")
        h.room.leave(STAFF_USER)  # as this worker's handoff runtime sees it
        await h.settle()
        site.now += timedelta(minutes=6)
        await until(lambda: "lk.remove_failed" in call.audits)  # the late tries are used up
        removals = server.methods().count("RemoveParticipant")
        ticket = await h.escalate()
        token = await request_grant(site, ticket, OTHER_STAFF)
        assert await h.handoff.present(token) is not None
        await until(lambda: server.methods().count("RemoveParticipant") > removals)
        h.holds.clear()
        h.room.join(OTHER_STAFF, live_mic())
        await until(lambda: h.holds == [True])
        h.room.participants[OTHER_STAFF].track_publications["TR_0"].muted = True
        h.room.touch("track_muted")
        await until(lambda: "floor.staff_unshown" in call.audits)
        await h.settle()
        assert h.holds == [True]
        # Answered at last: the release goes through once the table has the AI live (T31).
        server.plan["RemoveParticipant"] = ["ok"]
        h.room.participants[OTHER_STAFF].track_publications["TR_0"].muted = False
        h.room.touch("track_unmuted")
        h.room.participants[OTHER_STAFF].track_publications["TR_0"].muted = True
        h.room.touch("track_muted")
        await until(lambda: not call.sup._unshown)
        await asyncio.sleep(0.2)
        assert False not in h.holds
        await call.past_the_hold_limit()
        await until(lambda: h.holds[-1] is False)
        assert call.state == cc.STATE_AI_ACTIVE
    await call.close()


@pytest.mark.usefixtures("short_limits")
async def test_the_same_person_admitted_again_is_removed_again_if_they_mute_early(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    """Pins the fail-closed rule: still not shown silent, so their own mute removes them."""
    call = Call(server)
    async with _wired(call, site, credential, trusted_credential) as h:
        server.plan["UpdateParticipant"] = ["ok", "stall"]
        server.plan["RemoveParticipant"] = ["stall"]
        await _staff_joins_and_speaks(call, h)
        await until(lambda: "lk.remove_failed" in call.audits)
        h.room.leave(STAFF_USER)
        await h.settle()
        server.plan["RemoveParticipant"] = ["ok"]
        removals = server.methods().count("RemoveParticipant")
        ticket = await h.escalate()
        assert await h.handoff.present(await request_grant(site, ticket)) is not None
        h.room.join(STAFF_USER, live_mic())
        await h.settle()
        assert server.methods().count("RemoveParticipant") == removals  # admission alone: none
        h.room.participants[STAFF_USER].track_publications["TR_0"].muted = True
        h.room.touch("track_muted")
        await until(lambda: server.methods().count("RemoveParticipant") > removals)
        assert STAFF_USER.encode() in server.requests[-1][1]
    await call.close()
