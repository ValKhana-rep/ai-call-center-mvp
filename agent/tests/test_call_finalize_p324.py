"""PR D round 4, P-324: after aclose() has returned, no finalizer may start or still run.

flush_metadata waits for the room-metadata write inside the ledger.settle effect. When aclose
cancels the finalizer and the metadata task together, the flush used to swallow the finalizer's
own cancel and the finalizer went on, writing its final effects after aclose had returned.
"""

from __future__ import annotations

import asyncio

from tests.test_call_action_route import _transferred_call
from tests.test_supervisor import settle


async def test_p324_a_an_owned_step_parked_in_the_metadata_flush_is_cancelled_by_aclose() -> None:
    """The step is an owned task (as a timer pass or a capability step is). Its ledger.settle
    effect waits in flush_metadata for the metadata write, and aclose cancels the step and the write
    together. A swallowed cancel lets the step go on: it then starts the finalizer after aclose."""
    call = await _transferred_call()
    sup, ports = call.sup, call.ports
    release = asyncio.Event()

    async def held_write(payload: bytes) -> None:  # the room-metadata write is still in flight
        await release.wait()

    ports.write_metadata = held_write  # type: ignore[method-assign]
    flushed: list[bool] = []

    async def effect(name: str) -> None:
        ports.effects.append(name)
        if name == "ledger.settle":  # the real effect flushes the metadata before it settles
            flushed.append(await sup.flush_metadata(2000))

    ports.effect = effect  # type: ignore[method-assign]
    step = sup._spawn(sup.guest_left("g1", "CLIENT_INITIATED"))  # ends the call, owned
    await settle()
    assert not step.done()
    assert flushed == []  # the step is parked in the metadata flush wait
    meta = sup._meta_task
    assert meta is not None and not meta.done()
    # The order aclose can produce: the metadata task's cancel is processed before the step's own.
    before = len(ports.effects)
    meta.cancel()
    step.cancel()
    await asyncio.wait_for(sup.aclose(), 5)
    assert len(ports.effects) == before  # the cancelled step wrote nothing after the cancel
    assert step.done()  # the step was cancelled; nothing of it runs after aclose returned
    finalizer = sup._finalizer
    assert finalizer is None or finalizer.done()
    seen = len(ports.effects)
    await asyncio.sleep(0.2)
    assert len(ports.effects) == seen  # no effect after aclose
    assert flushed == []  # the flush did not answer the cancelled step


async def test_p324_b_no_finalizer_starts_after_aclose() -> None:
    call = await _transferred_call()
    sup = call.sup
    await sup.aclose()
    sup._start_finalization(("frappe.call_log_end",))
    assert sup._finalizer is None or sup._finalizer.done()
    await asyncio.sleep(0.05)
    assert "frappe.call_log_end" not in call.ports.effects
    assert "finalization.not_started" in call.ports.audits
