"""P-355: the end backstop at the real step lengths. A step can hold the supervisor's lock for 12 s
and another of 7 s can be queued behind it; a spend stop behind both is still applied by the state
machine. Virtual time."""

from __future__ import annotations

import asyncio

import pytest

from receptionist import call_contract as cc
from receptionist.call_state import Event
from receptionist.call_wiring import END_BACKSTOP_MS, CallEndTrigger
from tests.test_s14c_f1_endings import LogSession, Model, Ports, _supervisor, reach
from tests.virtual_time import event_loop_policy  # noqa: F401


class Slow(Ports):
    """Each effect named in ``lasts`` takes that long, once."""

    lasts: dict[str, float]

    async def effect(self, name: str) -> None:
        await asyncio.sleep(self.lasts.pop(name.partition(":")[0], 0))
        await super().effect(name)


def test_the_backstop_is_twenty_seconds() -> None:
    assert END_BACKSTOP_MS == 20_000


@pytest.mark.virtual_time
async def test_a_stop_behind_the_longest_steps_is_not_taken_over_by_the_backstop() -> None:
    ports = Slow()
    ports.lasts = {}
    sup = _supervisor(ports)
    await reach(sup, ports, "ai_active", Model(LogSession(ports.log)))
    shutdowns: list[str] = []
    audits: list[str] = []
    trigger = CallEndTrigger(
        supervisor=lambda: sup, shutdown=shutdowns.append, tasks=set(), audit=audits.append
    )
    loop = asyncio.get_running_loop()
    began = loop.time()
    ports.lasts = {"frappe.call_live_set": 12.0, "ai.hold": 7.0}
    holding = asyncio.ensure_future(sup.escalate(live=True, recipients=2))
    queued = asyncio.ensure_future(sup.submit(Event(cc.EVENT_AI_LINE_DONE, ports.now)))
    await asyncio.sleep(0)
    trigger.request(cc.EVENT_SPEND_STOP)
    await asyncio.sleep(25)
    await asyncio.gather(holding, queued)
    assert not ports.lasts and loop.time() - began >= 19  # both steps really took their time
    assert sup.machine.ended and sup.machine.ctx.end_reason == "max_duration"
    assert shutdowns == [] and "end.backstop" not in audits
