"""S1-4c F1, review round 1, blocker B2: a model session whose close does not finish in time is
missing from the call's usage. While it is missing the aggregate is NOT measured, so the
reservation settles at its full value (as when usage is unavailable). When its snapshot arrives
before the settlement it is measured again, and counted once. A close that a shutdown cancels while
it waits at the limit is recorded the same way (the close goes on, nothing is orphaned).
"""

from __future__ import annotations

import asyncio
import contextlib

from receptionist import call_contract as cc
from receptionist.call_state import Event
from receptionist.guest_ledger import MeasuredUsage
from receptionist.model_session import ModelSession
from tests.test_s14c_f1_endings import LogSession, Model, Ports, _supervisor, reach
from tests.test_supervisor import GUEST, settle
from tests.test_usage_aggregate import _ledger, _llm


def _measured(aggregate) -> bool:  # type: ignore[no-untyped-def]
    return MeasuredUsage.from_fields(aggregate.fields, aggregate.model_sessions) is not None


async def test_a_missing_close_keeps_the_aggregate_unmeasured_until_it_arrives() -> None:
    ledger = _ledger()
    closing = object()
    ledger.expect(closing)  # its close went past the limit: its snapshot is not here yet
    ledger.add(_llm(100, 40), object())
    assert not _measured(ledger.aggregate())  # the reservation settles at its full value
    ledger.add(_llm(250, 60), closing)  # the late snapshot, before the settlement
    aggregate = ledger.aggregate()
    assert _measured(aggregate)
    assert aggregate.model_sessions == 2
    assert aggregate.fields["llm_in"] == "350"  # counted once


class _HangingAgentSession:
    """An AgentSession whose close does not finish until released."""

    def __init__(self, release: asyncio.Event) -> None:
        self._release = release
        self.usage = _llm(500, 90)

    async def aclose(self) -> None:
        await self._release.wait()


async def test_a_model_session_that_closes_late_is_counted_once_through_the_wrapper() -> None:
    ledger = _ledger()
    release = asyncio.Event()
    late = ModelSession(_HangingAgentSession(release), ledger.add)  # type: ignore[arg-type]
    ledger.expect(late)  # the supervisor's close-limit hook marks it when the close goes past it
    ledger.add(_llm(100, 40), object())
    assert not _measured(ledger.aggregate())
    close = asyncio.ensure_future(late.aclose())
    await asyncio.sleep(0)
    release.set()
    await close
    aggregate = ledger.aggregate()
    assert _measured(aggregate) and aggregate.model_sessions == 2
    assert aggregate.fields["llm_in"] == "600"  # 100 + 500, the late one once


async def test_a_shutdown_that_cancels_a_close_waiting_at_the_limit_still_records_the_session() -> (
    None
):
    ports = Ports()
    hang = asyncio.Event()
    charged: list[object] = []
    sup = _supervisor(ports, on_close_timeout=charged.append)
    model = Model(LogSession(ports.log, hang=hang))
    await reach(sup, ports, "ai_active", model)
    submit = asyncio.ensure_future(
        sup.submit(
            Event(
                cc.EVENT_GUEST_DISCONNECTED, ports.now, sid="g1", reason=cc.REASON_CLIENT_INITIATED
            )
        )
    )
    await settle()  # the close is waiting in the bounded close, inside the lock
    submit.cancel()  # the shutdown cancels the timer-driven input while it waits
    with contextlib.suppress(asyncio.CancelledError):
        await submit
    assert charged == [model]  # recorded: the charge and the expectation
    assert "ai.close_timeout" in ports.audits
    hang.set()  # the close goes on in its tracked task and finishes
    await settle()
    assert "session.close" in ports.log
    assert GUEST  # the guest identity is the call's
