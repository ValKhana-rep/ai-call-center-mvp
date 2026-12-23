"""Item 19: the spend guard's duration is armed by ``call.connected``, through the real
entrypoint."""

from __future__ import annotations

import asyncio

import pytest

from tests.test_s14c_f1_first_start import Entry
from tests.test_s14c_f1_round4 import _until


@pytest.mark.parametrize("present", [True, False])
async def test_the_guard_counts_its_duration_from_the_connected_call(
    monkeypatch: pytest.MonkeyPatch, present: bool
) -> None:
    call = Entry(monkeypatch, "started", present=present)
    task = call.start()
    await _until(lambda: hasattr(call, "sup") and call.sup.ai_session is not None, timeout=5)
    assert call.guard._duration_armed is present
    await call.shut_down()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
