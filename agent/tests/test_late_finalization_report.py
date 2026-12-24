"""P-379: the finalizer reports just after its window, ahead of the overdue ``finalize_window``
timer. The abandonment that timer brings must not cancel the step that runs it."""

from __future__ import annotations

import asyncio

from receptionist import call_contract as cc
from receptionist.call_state import Event
from tests.test_call_live import until
from tests.test_supervisor import SECOND, FakePorts, _connected, _supervisor


class Held(FakePorts):
    def __init__(self) -> None:
        super().__init__()
        self.entered, self.release = asyncio.Event(), asyncio.Event()

    async def effect(self, name: str) -> None:
        if name == "frappe.end_session":
            self.entered.set()
            await self.release.wait()
        await super().effect(name)

    async def delete_room(self) -> None:
        await asyncio.sleep(0)  # a real request yields: a cancel of this task would land here
        await super().delete_room()


async def test_a_report_just_after_the_window_still_shuts_the_job_down() -> None:
    ports = Held()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    ports.now = 2 * SECOND
    await sup.submit(
        Event(cc.EVENT_GUEST_DISCONNECTED, 2 * SECOND, sid="g1", reason=cc.REASON_CLIENT_INITIATED)
    )
    await asyncio.wait_for(ports.entered.wait(), 2)
    await sup._lock.acquire()  # another step is running when the window closes
    ports.now = 700 * SECOND
    ports.release.set()
    await asyncio.sleep(0.05)  # the report is queued behind it, ahead of the overdue timer
    sup._lock.release()
    await asyncio.wait_for(sup.done.wait(), 2)
    await until(lambda: ports.rooms_deleted == 1)
    assert "finalization.abandoned" in ports.audits
    await sup.aclose()
