"""2b-2 round 2: a removal started for an older admission of an identity never starts or continues
the repeated removal after a newer A01 of them, and its late answer clears none of the newer
admission's marks."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from receptionist import call_contract as cc
from receptionist import room_adapter
from receptionist import supervisor as supervisor_module
from tests.contract_fake import FakeSite
from tests.grant_support import STAFF, Call, server, short_limits, until
from tests.handoff_support import STAFF_USER, live_mic
from tests.livekit_socket import SocketServer
from tests.test_grant_completion import _wired
from tests.test_supervisor import FakePorts, _connected, _supervisor

__all__ = ["server", "short_limits"]

PAUSE_S = 0.05
OTHER = "another-staff"


@pytest.fixture(autouse=True)
def _short_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervisor_module, "REMOVE_AGAIN_S", PAUSE_S)


def _asked_again(call: Call, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every send of the repeated removal, through the real adapter."""
    sent: list[str] = []
    real = call.ports.remove_again

    async def remove_again(identity: str, revoke_token_ts_ms: int) -> None:
        sent.append(identity)
        await real(identity, revoke_token_ts_ms)

    monkeypatch.setattr(call.ports, "remove_again", remove_again)
    return sent


@pytest.mark.parametrize(
    "since", ["not_yet_back", "in_admission", "transferred", "nobody_admitted"]
)
async def test_a_refused_join_whose_removal_fails_late(
    server: SocketServer, monkeypatch: pytest.MonkeyPatch, since: str
) -> None:
    # Long enough for a join, a grant and a commit while the old removal is still unanswered.
    monkeypatch.setattr(room_adapter, "REMOVE_LIMIT_S", 1.0)
    call = Call(server)
    sent = _asked_again(call, monkeypatch)
    await call.escalated()
    server.plan["RemoveParticipant"] = ["stall"]
    joining = asyncio.ensure_future(call.sup.staff_joined(STAFF, "s1"))
    await until(lambda: "RemoveParticipant" in server.methods())
    admitted = since != "nobody_admitted"
    if admitted:
        assert await call.sup.admit_staff(STAFF)
    if since in ("in_admission", "transferred"):
        await call.sup.staff_joined(STAFF, "s2")
        assert call.state == cc.STATE_STAFF_ADMITTING
    if since == "transferred":
        await until(lambda: call.sup.machine.ctx.floor == cc.FLOOR_STAFF)
        await call.sup.submit(call.sup.event(cc.EVENT_ADMISSION_COMPLETED))
        assert call.state == cc.STATE_TRANSFERRED
    assert not joining.done()  # all of it before the old removal fails
    with pytest.raises(TimeoutError):
        await joining
    await asyncio.sleep(PAUSE_S * 5)
    assert bool(sent) is not admitted
    if admitted:
        assert server.methods().count("RemoveParticipant") == 1
        assert STAFF not in call.sup._unshown
    await call.close()


@pytest.mark.usefixtures("short_limits")
async def test_the_handoffs_removal_that_fails_after_a_newer_admission(
    server: SocketServer,
    site: FakeSite,
    credential: Any,
    trusted_credential: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call = Call(server)
    sent = _asked_again(call, monkeypatch)
    async with _wired(call, site, credential, trusted_credential) as h:
        h.handoff._admission_mark = call.sup.admission_mark
        h.room.join(STAFF_USER, live_mic())
        admission = h.handoff._admission
        assert admission is not None
        h.handoff._withdraw(admission)
        h.handoff._dropping.add(STAFF_USER)
        server.plan["RemoveParticipant"] = ["stall"]
        removing = asyncio.ensure_future(h.handoff._remove_human(STAFF_USER))
        await until(lambda: "RemoveParticipant" in server.methods())
        assert await call.sup.admit_staff(STAFF_USER)  # as a newer presentation's A01
        await removing
        await asyncio.sleep(PAUSE_S * 5)
        assert sent == [] and STAFF_USER not in call.sup._unshown
    await call.close()


@pytest.mark.usefixtures("short_limits")
async def test_after_a_committed_handoff_whose_grant_failed_the_removal_is_repeated(
    server: SocketServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = Call(server)
    sent = _asked_again(call, monkeypatch)
    await call.transferred()
    await call.sup.capability("cap.hold", call.sup.machine.ctx.epoch)
    await until(lambda: call.sup.machine.ctx.verify == "none")
    call.room.publish_audio(STAFF)
    server.plan["UpdateParticipant"] = ["stall"]
    server.plan["RemoveParticipant"] = ["stall"]
    await call.sup.capability("cap.resume", call.sup.machine.ctx.epoch)
    await until(lambda: STAFF in sent)  # their admission still names them, and they must go
    await call.close()


class Gated(FakePorts):
    """Each removal waits for ``release`` and then fails while ``failing``."""

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()
        self.failing = False

    async def remove_participant(self, identity: str, revoke_token_ts_ms: int) -> None:
        await super().remove_participant(identity, revoke_token_ts_ms)
        await self.release.wait()
        if self.failing:
            raise OSError("synthetic")


async def _in_the_hold(ports: Gated) -> Any:
    sup = _supervisor(ports)
    await _connected(sup, ports)
    await sup.submit(sup.event(cc.EVENT_AI_ESCALATE, live=True, recipients=1))
    return sup


@pytest.mark.parametrize("when", ["sleeping", "inside_a_send_that_fails"])
async def test_an_admission_ends_a_running_repeat(when: str) -> None:
    ports = Gated()
    sup = await _in_the_hold(ports)
    sup.not_shown_silent(STAFF)
    if when == "inside_a_send_that_fails":
        await until(lambda: len(ports.removed) == 1)
    assert await sup.admit_staff(STAFF)
    ports.failing = True
    ports.release.set()
    before = len(ports.removed)
    await asyncio.sleep(PAUSE_S * 5)
    assert len(ports.removed) == before
    await sup.aclose()


async def test_a_person_admitted_during_a_round_of_removals_is_not_sent_one() -> None:
    ports = Gated()
    sup = await _in_the_hold(ports)
    sup._unshown.update({OTHER, STAFF})  # sorted: the other person's removal goes first
    checking = asyncio.ensure_future(sup._staff_shown_silent())
    await until(lambda: len(ports.removed) == 1)
    assert await sup.admit_staff(STAFF)
    ports.release.set()
    assert await checking is False
    assert STAFF not in [identity for identity, _ in ports.removed]
    await sup.aclose()


@pytest.mark.parametrize("how", ["the_silence_check", "a_refused_join"])
async def test_an_old_answer_clears_no_mark_of_the_newer_admission(how: str) -> None:
    ports = Gated()
    sup = await _in_the_hold(ports)
    if how == "the_silence_check":
        sup._unshown.add(STAFF)
        old = asyncio.ensure_future(sup._staff_shown_silent())
    else:
        old = asyncio.ensure_future(sup.unknown_participant(STAFF))
    await until(lambda: len(ports.removed) == 1)
    assert await sup.admit_staff(STAFF)
    sup._unshown.add(STAFF)  # the newer admission's own grant went unanswered
    sup._granted.add(STAFF)
    sup._doubtful.add(STAFF)
    ports.release.set()
    await old
    assert STAFF in sup._doubtful and STAFF in sup._granted and STAFF in sup._unshown
    await sup.aclose()
