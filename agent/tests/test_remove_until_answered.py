"""P-364 and the cheap part of P-372: a person who must not be in the room and whose removal
failed is asked to be removed again until that is answered, they have left, they are admitted
again, or the call ends. The real supervisor, synthetic data."""

from __future__ import annotations

import asyncio

import pytest

from receptionist import call_contract as cc
from receptionist import supervisor as supervisor_module
from receptionist.call_state import Event
from receptionist.supervisor import CallSupervisor
from tests.test_supervisor import STAFF, FakePorts, _connected, _supervisor, settle

PAUSE_S = 0.02


class Ports(FakePorts):
    """Removals fail while ``failing``."""

    failing = True

    async def remove_participant(self, identity: str, revoke_token_ts_ms: int) -> None:
        await super().remove_participant(identity, revoke_token_ts_ms)
        if self.failing:
            raise OSError("synthetic")


@pytest.fixture(autouse=True)
def _short_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervisor_module, "REMOVE_AGAIN_S", PAUSE_S, raising=False)


async def _asked(seconds: float = 10 * PAUSE_S) -> None:
    await asyncio.sleep(seconds)


async def _refused() -> tuple[CallSupervisor, Ports]:
    """In the hold, somebody joins who was not admitted, and their removal fails."""
    ports = Ports()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 2000, live=True, recipients=1))
    await sup.submit(Event(cc.EVENT_AI_LINE_DONE, 3000))
    with pytest.raises(OSError):
        await sup.staff_joined(STAFF, "s1")
    return sup, ports


async def _no_more(ports: Ports) -> None:
    await settle()
    before = len(ports.removed)
    await _asked()
    assert len(ports.removed) == before


async def test_the_removal_is_asked_again_until_it_is_answered() -> None:
    sup, ports = await _refused()
    await _asked()
    assert len(ports.removed) >= 3
    ports.failing = False
    await _asked()
    await _no_more(ports)
    await sup.aclose()


async def test_no_further_removal_of_somebody_who_has_left() -> None:
    sup, ports = await _refused()
    await sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")
    await _no_more(ports)
    await sup.aclose()


async def test_the_leave_of_an_older_connection_does_not_stop_the_removal() -> None:
    sup, ports = await _refused()
    with pytest.raises(OSError):
        await sup.staff_joined(STAFF, "s2")
    await sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")
    before = len(ports.removed)
    await _asked()
    assert len(ports.removed) > before
    await sup.aclose()


async def test_nobody_admitted_again_is_removed() -> None:
    sup, ports = await _refused()
    await sup.staff_token_request(STAFF)  # A01: the same person is admitted
    assert sup.machine.ctx.escalations == 1
    await _no_more(ports)
    await sup.staff_joined(STAFF, "s2")  # on a new connection
    await _no_more(ports)
    await sup.aclose()


async def test_no_further_removal_once_the_call_has_ended() -> None:
    sup, ports = await _refused()
    await sup.submit(sup.event(cc.EVENT_ROOM_LOST))
    assert sup.machine.ended
    await _no_more(ports)
    await sup.aclose()


async def test_somebody_never_shown_silent_is_asked_to_be_removed_again() -> None:
    ports = Ports()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    released: list[bool] = []
    sup.not_shown_silent(STAFF)
    await _asked()
    assert len(ports.removed) >= 3
    ports.failing = False
    await _asked()
    await _no_more(ports)
    sup.gate_release(lambda: released.append(True))
    assert released == [True]  # shown silent: nothing is owed
    await sup.aclose()


async def test_no_further_removal_once_an_answered_revoke_has_shown_them_silent() -> None:
    ports = Ports()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    sup.not_shown_silent(STAFF)
    await _asked()
    sup._shown_silent(STAFF)  # what an answered revoke does
    await _no_more(ports)
    await sup.aclose()
