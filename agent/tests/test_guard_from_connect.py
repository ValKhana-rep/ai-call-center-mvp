"""Item 19: the spend guard's duration is armed by ``call.connected``, through the real
entrypoint."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from receptionist import agent
from tests.test_s14c_f1_first_start import Entry, _Handoff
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
    (result,) = await asyncio.gather(task, return_exceptions=True)
    assert not isinstance(result, Exception), result  # the entrypoint itself did not crash


async def test_the_entrypoint_wires_the_handoff_to_the_supervisors_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``may_complete``, the release gate and both grant hooks, as ``agent.py`` wires them."""
    call = Entry(monkeypatch, "started", present=True)
    built: list[tuple[dict[str, Any], _Handoff]] = []

    def handoff_runtime(*_args: Any, **kwargs: Any) -> _Handoff:
        built.append((kwargs, _Handoff()))
        return built[-1][1]

    monkeypatch.setattr(agent, "HandoffRuntime", handoff_runtime)
    task = call.start()
    await _until(lambda: bool(built) and call.sup._grant_confirmed is not None, timeout=5)
    ((kwargs, handoff),) = built
    assert kwargs["may_complete"] == call.sup.may_complete
    assert kwargs["release_gate"] == call.sup.gate_release
    assert call.sup._grant_confirmed == handoff.grant_confirmed
    assert call.sup._grant_withdraw == handoff.withdraw_ungranted
    await call.shut_down()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
