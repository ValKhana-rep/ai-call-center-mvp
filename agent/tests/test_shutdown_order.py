"""The shutdown's order and limits (R2b PR 2b-2, item A): the settlement comes right after the
supervisor step, each write is tried once, and a hung write holds up nothing. Virtual time."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from receptionist.call_events import CallEventRecorder
from receptionist.call_wiring import CallShutdown
from receptionist.keepalive import SilenceKeepalive
from tests.test_call_events import FakeClock, Script, ok, uncertain
from tests.test_delete_pauses import RoomApi, ports_over
from tests.virtual_time import event_loop_policy  # noqa: F401

pytestmark = pytest.mark.virtual_time


class Parts:
    """The shutdown's collaborators: each step is recorded, and the ones in ``hung`` never end."""

    def __init__(self, hung: tuple[str, ...] = ()) -> None:
        self.steps: list[str] = []
        self._hung = hung
        self.machine = SimpleNamespace(ctx=SimpleNamespace(end_reason=None))

    async def run(self, step: str) -> None:
        self.steps.append(step)
        if step in self._hung:
            await asyncio.Event().wait()

    def shutdown(self, **replaced: Any) -> CallShutdown:
        parts = self

        def named(step: str) -> Any:
            async def run(*_args: Any, **_kwargs: Any) -> None:
                await parts.run(step)

            return run

        collaborators: dict[str, Any] = {
            "supervisor": SimpleNamespace(machine=self.machine, aclose=named("supervisor")),
            "usage_ledger": SimpleNamespace(emit=lambda: None, settle=named("settle")),
            "binder": None,
            "binding": SimpleNamespace(reservation_id="res"),
            "lifecycle": SimpleNamespace(flush=named("flush")),
            "runtime": SimpleNamespace(close=named("end_session")),
            "trusted": SimpleNamespace(aclose=named("trusted")),
            "frappe": SimpleNamespace(aclose=named("frappe")),
            "handoff": lambda: None,
            "endpoint": lambda: None,
            "silence": SilenceKeepalive(),
            "transcript": SimpleNamespace(store_at_shutdown=named("transcript")),
            "call_log": SimpleNamespace(end_at_shutdown=named("call_log")),
        }
        return CallShutdown(**{**collaborators, **replaced})


async def test_the_settlement_comes_right_after_the_supervisor_step() -> None:
    parts = Parts()
    await parts.shutdown()()
    assert parts.steps == [
        "supervisor",
        "settle",
        "transcript",
        "call_log",
        "flush",
        "end_session",
        "trusted",
        "frappe",
    ]


@pytest.mark.parametrize("hung", ["flush", "end_session"])
async def test_a_hung_write_holds_up_nothing_behind_it(hung: str) -> None:
    parts = Parts((hung,))
    async with asyncio.timeout(30):
        await parts.shutdown()()
    assert parts.steps[-3:] == ["end_session", "trusted", "frappe"]


async def test_the_shutdown_sends_each_lifecycle_event_once_and_keeps_what_is_left() -> None:
    clock = FakeClock()
    script = Script(ok(), uncertain())
    events = CallEventRecorder(script, clock=clock, sleep=clock.sleep)
    for name in ("call.connected", "hold.started", "call.ended"):
        events.record(name, {})
    assert await events.flush(once=True) == []
    # The first is recorded; the second is not confirmed and nothing behind it is sent.
    assert [r["seq"] for r in script.requests] == [1, 2]
    assert events.pending == 2 and events.lost == []


async def test_every_record_is_written_before_the_first_pause_of_the_room_deletion() -> None:
    """P-426: the room is deleted after the records; the pause before the room's second try starts
    only after the first try failed, so no record waits for a pause."""
    parts = Parts()
    api = RoomApi(["fail", "ok"], log=parts.steps)
    await parts.shutdown(ports=ports_over(api))()
    first_delete = parts.steps.index("delete")
    assert parts.steps[:first_delete] == [
        "supervisor",
        "settle",
        "transcript",
        "call_log",
        "flush",
        "end_session",
    ]
    assert len(api.times) == 2
    assert api.times[1] - api.times[0] == pytest.approx(1.0)
