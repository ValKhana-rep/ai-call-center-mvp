"""P-378: the staff token check gives up (timeout or cancel) while its input runs a due timer. The
timer's row finishes, and nobody is admitted for a caller who is gone."""

from __future__ import annotations

import asyncio

import pytest

from receptionist import call_contract as cc
from receptionist.call_state import Event
from receptionist.supervisor import CallSupervisor
from tests.test_call_live import until
from tests.test_supervisor import SECOND, STAFF, FakePorts, _connected, _supervisor

OTHER = "staff-2"


class Held(FakePorts):
    """Unpublishing the AI's track (part of closing its session) waits while ``held``."""

    def __init__(self) -> None:
        super().__init__()
        self.held = False
        self.entered, self.release = asyncio.Event(), asyncio.Event()

    async def unpublish_ai_audio(self) -> None:
        if self.held:
            self.entered.set()
            await self.release.wait()
        await super().unpublish_ai_audio()


async def _give_up(sup: CallSupervisor, ports: Held, how: str) -> None:
    """``admit_staff`` as the endpoint's probe runs it, given up while the lock is in use."""
    admitting = asyncio.ensure_future(sup.admit_staff(STAFF))
    await asyncio.wait_for(ports.entered.wait(), 2)
    if how == "cancel":
        admitting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await admitting
    else:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(admitting, 0.02)
    ports.release.set()


@pytest.mark.parametrize("how", ["cancel", "timeout"])
@pytest.mark.parametrize("timer", ["max_call", "guest_grace"])
async def test_a_given_up_token_check_does_not_cut_off_the_end(timer: str, how: str) -> None:
    ports = Held()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    if timer == "guest_grace":
        ports.now = 2 * SECOND
        await sup.submit(
            Event(cc.EVENT_GUEST_DISCONNECTED, 2 * SECOND, sid="g1", reason=cc.REASON_TRANSIENT)
        )
    ports.now = 1000 * SECOND if timer == "max_call" else 30 * SECOND
    ports.held = True
    await _give_up(sup, ports, how)
    await until(lambda: "finalization.completed" in ports.audits)  # the end ran to its end
    assert sup.machine.ended and "frappe.end_session" in ports.effects
    assert sup._admitted_identity() is None and not sup._grant_open
    await sup.aclose()


@pytest.mark.parametrize("how", ["cancel", "timeout"])
@pytest.mark.parametrize("then", [STAFF, OTHER])
async def test_a_token_check_given_up_behind_the_lock_admits_nobody(then: str, how: str) -> None:
    """The neighbour: no half-done admission, and the next request works."""
    ports = Held()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 2 * SECOND, live=True, recipients=2))
    await sup.submit(Event(cc.EVENT_AI_LINE_DONE, 3 * SECOND))
    await sup._lock.acquire()  # another step is running
    ports.entered.set()
    await _give_up(sup, ports, how)
    sup._lock.release()
    await asyncio.sleep(0.05)
    assert sup._admitted_identity() is None and not sup._grant_open
    assert "admission.token_issued" not in ports.audits
    assert await sup.admit_staff(then) and sup._admitted_identity() == then
    await sup.aclose()
