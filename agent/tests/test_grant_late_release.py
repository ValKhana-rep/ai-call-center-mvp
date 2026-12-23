"""A release of the handoff's hold that waited for somebody to be shown silent is checked again
before it lets the AI go."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from receptionist.config import ApiCredential
from tests.contract_fake import FakeSite
from tests.grant_support import STAFF, Call, server, short_limits, until
from tests.handoff_support import (
    OTHER_STAFF,
    STAFF_USER,
    handoff_call,
    live_mic,
    request_grant,
)
from tests.livekit_socket import SocketServer
from tests.test_grant_completion import _staff_joins_and_speaks, _wired

__all__ = ["server", "short_limits"]
SECOND_STAFF = "staff-2"


@pytest.mark.usefixtures("short_limits")
async def test_no_late_release_while_the_next_persons_grant_is_on_its_way(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    """A is unshown; B mutes while B's own grant is failing. A's removal is answered to the
    release while the grant still waits."""
    call = Call(server)
    async with _wired(call, site, credential, trusted_credential) as h:
        server.plan["UpdateParticipant"] = ["ok", "stall"]
        server.plan["RemoveParticipant"] = ["stall"]
        await _staff_joins_and_speaks(call, h)
        await until(lambda: "lk.remove_failed" in call.audits)
        h.room.leave(STAFF_USER)
        await h.settle()
        site.now += timedelta(minutes=6)
        ticket = await h.escalate()
        token = await request_grant(site, ticket, OTHER_STAFF)
        assert await h.handoff.present(token) is not None
        await until(lambda: "floor.staff_unshown" in call.audits)  # A stays unshown
        await until(lambda: call.audits.count("lk.remove_failed") == 2)  # its late tries too
        h.holds.clear()
        server.requests.clear()
        server.plan["UpdateParticipant"] = ["ok"]
        # B's grant first asks for A's removal, which is not answered; the next one is.
        server.plan["RemoveParticipant"] = ["stall", "ok"]
        h.room.join(OTHER_STAFF, live_mic())
        joining = asyncio.ensure_future(call.sup.staff_joined(OTHER_STAFF, "s2"))
        await until(lambda: h.holds == [True] and "RemoveParticipant" in server.methods())
        h.room.participants[OTHER_STAFF].track_publications["TR_0"].muted = True
        h.room.touch("track_muted")
        await joining
        await until(lambda: call.audits.count("floor.grant_failed") == 2)
        await h.settle()
        # Never released. The withdrawal tells the hold again, as the mute had asked for one.
        assert False not in h.holds and h.holds[-1] is True
    await call.close()


async def test_the_person_being_admitted_is_left_alone(server: SocketServer) -> None:
    call = Call(server)
    call.sup._unshown = {STAFF, SECOND_STAFF}
    assert await call.sup._staff_shown_silent(but=STAFF)
    assert server.methods() == ["RemoveParticipant"]
    assert SECOND_STAFF.encode() in server.requests[0][1]
    assert call.sup._unshown == {STAFF}
    await call.close()


async def test_a_late_release_is_dropped_after_a_new_hold(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        waiting: list[object] = []
        h.handoff._release_gate = lambda release, wanted: waiting.append(release)
        h.handoff._set_held(True)
        h.handoff._set_held(False)
        h.handoff._set_held(True)
        (release,) = waiting
        assert callable(release)
        release()
        assert h.holds == [True, True]


@pytest.mark.usefixtures("short_limits")
async def test_one_unanswered_removal_keeps_only_that_person_unshown(
    server: SocketServer,
) -> None:
    server.plan["RemoveParticipant"] = ["stall", "ok"]
    call = Call(server)
    call.sup._unshown = {STAFF, SECOND_STAFF}  # asked for in this order
    assert not await call.sup._staff_shown_silent()
    assert call.sup._unshown == {STAFF}
    await call.close()


async def test_the_gate_releases_nothing_after_the_shutdown(server: SocketServer) -> None:
    call = Call(server)
    call.sup._unshown = {STAFF}
    await call.close()
    released: list[bool] = []
    call.sup.gate_release(lambda: released.append(True))
    assert released == [] and server.requests == []
    assert not call.sup._tasks
