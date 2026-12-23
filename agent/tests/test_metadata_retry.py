"""B4: a failed room-metadata write is sent again; the live activation waits for it."""

from __future__ import annotations

import asyncio
import json

import pytest

from receptionist import call_contract as cc
from receptionist import call_wiring, room_adapter
from receptionist import supervisor as supervisor_module
from receptionist.call_state import Event
from receptionist.call_wiring import EscalationMap
from receptionist.supervisor import CallSupervisor
from tests.test_s14c_pr_b_round1 import TICKET, Router, handlers
from tests.test_supervisor import SECOND, FakePorts, _connected, _supervisor


class _Failing(FakePorts):
    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures = failures
        self.attempts: list[int] = []

    async def write_metadata(self, payload: bytes) -> None:
        self.attempts.append(json.loads(payload)["epoch"])
        if self.failures:
            self.failures -= 1
            raise TimeoutError
        await super().write_metadata(payload)


@pytest.fixture(autouse=True)
def short_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervisor_module, "METADATA_RETRY_PAUSE_S", 0.02)


async def _started(failures: int) -> tuple[_Failing, CallSupervisor]:
    ports = _Failing(failures)
    sup = _supervisor(ports)
    await _connected(sup, ports)
    return ports, sup


async def test_one_failed_write_is_sent_again_and_the_epoch_is_confirmed() -> None:
    ports, sup = await _started(1)
    epoch = sup.machine.ctx.epoch
    assert await sup.metadata_written(epoch, 1_000)  # what the live activation waits for
    assert ports.attempts == [epoch, epoch]
    await sup.aclose()


async def test_a_newer_epoch_during_the_pause_wins() -> None:
    ports, sup = await _started(1)
    old = sup.machine.ctx.epoch
    while not ports.attempts:
        await asyncio.sleep(0)
    ports.now = 10 * SECOND
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 10 * SECOND, live=True, recipients=2))
    new = sup.machine.ctx.epoch
    assert new > old and await sup.metadata_written(new, 1_000)
    assert ports.attempts == [old, new]
    await sup.aclose()


async def test_a_write_that_fails_for_good_is_given_up_after_three_tries() -> None:
    ports, sup = await _started(99)
    assert not await sup.metadata_written(sup.machine.ctx.epoch, 300)
    assert len(ports.attempts) == 3 and ports.audits.count("metadata.write_failed") == 3
    await sup.aclose()


async def test_nothing_is_sent_again_after_the_shutdown() -> None:
    ports, sup = await _started(99)
    while not ports.attempts:
        await asyncio.sleep(0)
    await sup.aclose()
    await asyncio.sleep(0.1)
    assert len(ports.attempts) == 1


async def test_the_transfer_goes_live_after_one_failed_write() -> None:
    ports = _Failing(0)
    sup = _supervisor(ports)
    await _connected(sup, ports)
    assert await sup.metadata_written(sup.machine.ctx.epoch, 1_000)
    ports.failures = 1
    ports.now = 10 * SECOND
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 10 * SECOND, live=True, recipients=2))
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    trusted = Router()
    effects = handlers(trusted=trusted, supervisor=sup, escalations=escalations, audits=[])
    await effects["frappe.call_live_set"]("frappe.call_live_set")
    async with asyncio.timeout(2):
        while not trusted.calls:
            await asyncio.sleep(0.01)
    assert trusted.calls[0][1]["live"] is True
    await sup.aclose()


def test_the_activation_waits_as_long_as_the_tries_can_take() -> None:
    tries = supervisor_module.METADATA_TRIES
    # One older try in flight and its pause, then every try of the newest epoch.
    longest = (tries + 1) * room_adapter.METADATA_LIMIT_S + tries * 0.5
    assert longest * 1000 <= call_wiring.METADATA_CONFIRM_MS


async def test_each_epoch_has_its_own_tries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two failures of the old epoch, one of the new: the new one is still tried again."""
    monkeypatch.setattr(supervisor_module, "METADATA_RETRY_PAUSE_S", 0.2)
    ports, sup = await _started(3)
    old = sup.machine.ctx.epoch
    while len(ports.attempts) < 2:
        await asyncio.sleep(0.01)
    ports.now = 10 * SECOND
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 10 * SECOND, live=True, recipients=2))
    new = sup.machine.ctx.epoch
    assert await sup.metadata_written(new, 2_000)
    assert ports.attempts == [old, old, new, new]
    await sup.aclose()
