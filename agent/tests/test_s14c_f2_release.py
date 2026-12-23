"""S1-4c F2: why the held-session release path needs no second read of its claim (P-327).

P-327 needs the recovery timeout (T66) to fall due inside the submit that carries
``recovery.ready``. A release (T31, T61) never arms that timeout: only a recovery session start
does (T60, T64, T66), and the one live way out of a recovery state (T62) cancels it. These tests
fail if the table ever changes that; the release signal then needs the recheck.

The real ``CallSupervisor``; only its ports are fake.
"""

from __future__ import annotations

import asyncio

import pytest

from receptionist import call_contract as cc
from receptionist.call_state import CallStateSettings, load_table
from receptionist.supervisor import CallSupervisor
from tests.test_s14c_f1_endings import LogSession, Model, reach
from tests.test_supervisor import CALL_KEY, GUEST, SECOND, FakePorts, settle


class SlowReleasePorts(FakePorts):
    """The hold release waits on a gate."""

    def __init__(self) -> None:
        super().__init__()
        self.releasing = asyncio.Event()
        self.released = asyncio.Event()

    async def effect(self, name: str) -> None:
        if name == cc.EFFECT_AI_RELEASE_HOLD:
            self.releasing.set()
            await self.released.wait()
        await super().effect(name)


@pytest.mark.parametrize("timer_pass_first", [False, True])
@pytest.mark.parametrize("before", ["initial_hold", "staff_admitting"])
async def test_a_release_slower_than_the_recovery_timeout_keeps_the_held_session(
    before: str, timer_pass_first: bool
) -> None:
    """``initial_hold`` releases by T31, ``staff_admitting`` by T47 then T61."""
    ports = SlowReleasePorts()
    sup = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({}),
    )
    held = Model(LogSession(ports.log))
    await reach(sup, ports, before, held)  # type: ignore[arg-type]
    await settle()  # an open floor check of the admission is answered first
    ports.now = 130 * SECOND  # the initial hold maximum
    step = asyncio.ensure_future(sup.submit(None))
    await asyncio.wait_for(ports.releasing.wait(), 5)
    assert sup.machine.state == "ai_recovery"
    assert cc.TIMER_RECOVERY_START not in sup.machine.ctx.timers
    ports.now += 10 * SECOND + 1  # longer than the recovery timeout
    timer = asyncio.ensure_future(sup.submit(None)) if timer_pass_first else None
    await settle()
    ports.released.set()
    await step
    if timer is not None:
        await timer
    await settle()
    assert sup.machine.state == cc.STATE_AI_ACTIVE
    assert sup.ai_session is held and not held.closed


def test_only_a_session_start_arms_the_recovery_timeout_and_a_release_never_does() -> None:
    rows = load_table()["transitions"]
    arming = [
        r for r in rows if cc.TIMER_RECOVERY_START in (r.get("timers") or {}).get("start", [])
    ]
    releasing = [r for r in rows if cc.EFFECT_AI_RELEASE_HOLD in (r.get("effects") or [])]
    assert arming and releasing
    for row in arming:
        assert any(e.startswith("ai.session_start") for e in row["effects"]), row["id"]
        assert cc.EFFECT_AI_RELEASE_HOLD not in row["effects"], row["id"]
    # The one live way out of a recovery state cancels it, so none is left for a later release.
    for row in rows:
        source = row["from"] if isinstance(row["from"], list) else [row["from"]]
        if set(source) & cc.RECOVERY_STATES and row["to"] not in {
            "=",
            "ended",
            *cc.RECOVERY_STATES,
        }:
            assert cc.TIMER_RECOVERY_START in row["timers"]["cancel"], row["id"]
