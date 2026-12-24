"""N1: after a failed admission grant the AI is held, whatever released it during the tries. The
real limits, supervisor, ``HandoffRuntime`` and ``ConversationHold``."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
from livekit import rtc

from receptionist.config import ApiCredential
from receptionist.handoff import ConversationHold
from tests.contract_fake import FakeSite
from tests.grant_support import Call, grants, quick_rounds, server, until
from tests.handoff_support import (
    OTHER_STAFF,
    STAFF_USER,
    Harness,
    live_mic,
    request_grant,
)
from tests.livekit_socket import SocketServer
from tests.test_grant_completion import _wired

__all__ = ["quick_rounds", "server"]


class _Session:
    """The two audio switches and the interrupt of an ``AgentSession``."""

    def __init__(self) -> None:
        self.on = {"input": True, "output": True}
        for name in self.on:
            switch = SimpleNamespace(set_audio_enabled=lambda on, n=name: self.on.update({n: on}))
            setattr(self, name, switch)

    async def interrupt(self, *, force: bool = False) -> None:
        return None


@asynccontextmanager
async def _held_call(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted: ApiCredential,
    **settings: int,
) -> AsyncIterator[tuple[Call, Harness, ConversationHold, _Session]]:
    """One ``ConversationHold`` for the table's rows and the handoff runtime, as ``agent.py``."""
    call = Call(server, **settings)
    session = _Session()
    hold = ConversationHold(session)

    async def ai_hold(_name: str) -> None:
        hold.hold()

    async def ai_release_hold(_name: str) -> None:
        hold.release()

    call.ports._effects.update({"ai.hold": ai_hold, "ai.release_hold": ai_release_hold})
    async with _wired(call, site, credential, trusted) as h:
        h.handoff._on_hold = hold
        yield call, h, hold, session
    await call.close()


def _mic(h: Harness, identity: str, *, muted: bool) -> None:
    h.room.participants[identity].track_publications["TR_0"].muted = muted
    h.room.touch("track_muted" if muted else "track_unmuted")


def _connection(h: Harness, state: int) -> None:
    h.room.connection_state = state  # type: ignore[attr-defined]
    h.room.touch("connection_state_changed")


@pytest.mark.parametrize("revoke", ["ok", "stall"])
@pytest.mark.parametrize("fault", ["mute", "reconnect"])
@pytest.mark.parametrize("when", ["before_the_grant", "during_the_grant"])
async def test_the_hold_is_back_on_after_a_failed_admission_grant(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    when: str,
    fault: str,
    revoke: str,
) -> None:
    """The person is live and the AI held; a mute or a reconnect asks for a release, before the
    grant or during its tries (in the table's hold it waits); then the grant and the removal
    (and here the revoke) go unanswered."""
    async with _held_call(server, site, credential, trusted_credential) as (call, h, hold, ses):
        server.plan["UpdateParticipant"] = ["ok", "stall", "stall", revoke]
        server.plan["RemoveParticipant"] = ["stall"]

        def lose() -> None:
            if fault == "mute":
                _mic(h, STAFF_USER, muted=True)
            else:
                _connection(h, rtc.ConnectionState.CONN_RECONNECTING)

        h.room.join(STAFF_USER, live_mic())
        if when == "before_the_grant":
            await until(lambda: hold.held)
            lose()
            assert hold.held  # neither ends the table's hold
        await call.sup.staff_joined(STAFF_USER, "s1")
        if when == "during_the_grant":
            await until(lambda: True in grants(server) and hold.held)
            lose()
            await h.settle()
            assert hold.held
        await until(lambda: call.state == "initial_hold", 15)  # the grant follows the floor check
        assert hold.held and ses.on == {"input": False, "output": False}
        if fault == "mute":
            _mic(h, STAFF_USER, muted=False)
        else:
            _connection(h, rtc.ConnectionState.CONN_CONNECTED)
        await h.settle()
        assert hold.held and ses.on == {"input": False, "output": False}


@pytest.mark.parametrize("revoke", ["ok", "stall"])
async def test_a_release_waiting_from_before_the_withdrawal_is_void(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    revoke: str,
) -> None:
    """A is unshown. B mutes while the removal of A that B's grant waits for goes unanswered; the
    release's own removal of A is answered after B's admission has already failed."""
    async with _held_call(server, site, credential, trusted_credential) as (call, h, hold, _):
        server.plan["UpdateParticipant"] = ["ok", "stall"]
        server.plan["RemoveParticipant"] = ["stall"]
        h.room.join(STAFF_USER, live_mic())
        await call.sup.staff_joined(STAFF_USER, "s1")
        await until(lambda: "lk.remove_failed" in call.audits, 20)
        h.room.leave(STAFF_USER)
        site.now += timedelta(minutes=6)
        ticket = await h.escalate()
        token = await request_grant(site, ticket, OTHER_STAFF)
        assert await h.handoff.present(token) is not None
        await until(lambda: call.audits.count("lk.remove_failed") == 2, 20)
        server.requests.clear()
        server.plan["UpdateParticipant"] = ["ok", revoke]
        # B's grant: the removal of A (no answer), the release's (late), then B's own.
        server.plan["RemoveParticipant"] = ["stall", 1.8, "ok"]
        h.room.join(OTHER_STAFF, live_mic())
        joining = asyncio.ensure_future(call.sup.staff_joined(OTHER_STAFF, "s2"))
        await until(lambda: hold.held and "RemoveParticipant" in server.methods())
        await asyncio.sleep(0.6)
        _mic(h, OTHER_STAFF, muted=True)
        await joining
        await until(lambda: call.state == "initial_hold", 15)
        await asyncio.sleep(1.0)  # past the late answer
        assert hold.held


@pytest.mark.usefixtures("quick_rounds")
@pytest.mark.parametrize("then", ["hold_limit", "new_admission"])
async def test_the_hold_that_was_put_back_is_released_by_the_normal_rows(
    server: SocketServer,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    then: str,
) -> None:
    async with _held_call(server, site, credential, trusted_credential) as (call, h, hold, ses):
        server.plan["UpdateParticipant"] = ["ok", "stall", "stall", "ok"]
        h.room.join(STAFF_USER, live_mic())
        await call.sup.staff_joined(STAFF_USER, "s1")
        await until(lambda: call.state == "initial_hold", 15)
        assert hold.held
        h.room.leave(STAFF_USER)
        if then == "hold_limit":
            await call.past_the_hold_limit()  # T31
        else:
            ticket = await h.escalate()
            assert await h.handoff.present(await request_grant(site, ticket)) is not None
            h.handoff._may_complete = lambda: False
            h.room.join(STAFF_USER, live_mic())
            await h.settle()
            assert hold.held
            _mic(h, STAFF_USER, muted=True)  # this admission ends without a completion
            await asyncio.sleep(0.2)
            assert hold.held
            await call.past_the_hold_limit()  # T31
        await until(lambda: not hold.held, 15)
        assert ses.on == {"input": True, "output": True}


# --- the recheck before a late release, and the unsent flag ------------------------------------


@pytest.mark.parametrize("meanwhile", ["another_unshown", "staff_have_the_call"])
async def test_a_late_release_reads_everything_again(server: SocketServer, meanwhile: str) -> None:
    call = Call(server)
    if meanwhile == "staff_have_the_call":
        await call.transferred()
    else:
        await call.escalated()
    remove = call.ports.remove_participant

    async def removed_then_another(identity: str, at_ms: int) -> None:
        if identity == "staff-3":
            raise TimeoutError  # never answered: it stays unshown, and the release owed
        await remove(identity, at_ms)
        if meanwhile == "another_unshown":
            call.sup._unshown.add("staff-3")

    call.ports.remove_participant = removed_then_another  # type: ignore[assignment]
    call.sup._unshown = {"staff-2"}
    released: list[bool] = []
    call.sup.gate_release(lambda: released.append(True))
    if meanwhile == "another_unshown":  # asked again, never made
        await asyncio.sleep(1.5)
    else:
        await asyncio.gather(*list(call.sup._tasks))
    assert released == []
    await call.close()


async def test_a_grant_after_an_unsent_one_marks_its_person_unshown(
    server: SocketServer,
) -> None:
    server.plan["RemoveParticipant"] = ["stall"]
    call = Call(server)
    await call.escalated()
    call.sup._unshown = {"staff-9"}
    await call.sup.staff_token_request("staff-2")
    await call.sup.staff_joined("staff-2", "s1")  # not sent: staff-9 is not shown silent
    await until(lambda: call.state == "initial_hold", 10)
    server.plan["RemoveParticipant"] = ["ok"]
    await call.sup.staff_token_request("staff-3")
    await until(lambda: not call.sup._unshown, 10)
    server.plan["UpdateParticipant"] = ["ok", "stall"]
    server.plan["RemoveParticipant"] = ["stall"]
    await call.sup.staff_joined("staff-3", "s2")  # sent, and nothing about it is answered
    await until(lambda: call.state == "initial_hold", 15)
    assert call.sup._unshown == {"staff-3"}
    await call.close()
