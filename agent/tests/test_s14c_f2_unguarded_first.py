"""S1-4c F2: a first session that started but whose spend guard could not be bound must not run.
The real entrypoint, the real SDK ``AgentSession`` and RoomIO (the harness of F1's first-start
tests); only binding the guard raises."""

from __future__ import annotations

from typing import Any

import pytest

from receptionist import model_session, session_policy
from receptionist.spend import CallSpendGuard
from tests.test_s14c_f1_first_start import Entry, _ended_once


@pytest.mark.parametrize(
    ("present", "row", "reason"),
    [(False, "T03", "ai_unavailable"), (True, "C15", "provider_error")],
)
async def test_a_first_session_whose_guard_cannot_be_bound_is_closed_and_ends_the_call(
    monkeypatch: pytest.MonkeyPatch, present: bool, row: str, reason: str
) -> None:
    call = Entry(monkeypatch, "none", present=present)
    started: list[Any] = []
    real_start = session_policy.start_session

    async def recording(session: Any, *args: Any, **kwargs: Any) -> None:
        started.append(session)
        await real_start(session, *args, **kwargs)

    def unbound(_guard: Any) -> bool:
        raise RuntimeError("MARKER-bind")

    monkeypatch.setattr(model_session, "start_session", recording)
    monkeypatch.setattr(CallSpendGuard, "bind_current", unbound)
    task = call.start()
    await call.finished(task)
    (session,) = started
    assert not session.input.audio_enabled and not session.output.audio_enabled
    assert not session._started  # closed
    await call.shut_down()
    _ended_once(call, row, reason)  # also: no caller channel, no handoff, usage missing
    assert call.guard._cum == pytest.approx(call.guard.reserve_usd)  # charged once
