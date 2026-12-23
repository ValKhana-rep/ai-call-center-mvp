"""S1-4c F2 (P-335): a recovery start that fails just after its deadline. The timeout runs inside
the submit that carries ``recovery.failed``; it spends the retry and numbers a new start, and the
old failure must then not be applied to that retry.

The real ``CallSupervisor``; only its ports are fake. Both senders: a start that raises, and a
start skipped because an unsilenced session forbids it.
"""

from __future__ import annotations

import asyncio

import pytest

from receptionist import call_contract as cc
from receptionist.call_state import CallStateSettings
from receptionist.supervisor import CallSupervisor
from tests.test_supervisor import (
    CALL_KEY,
    GUEST,
    SECOND,
    STAFF,
    FakePorts,
    FakeSession,
    _transferred,
    settle,
)


class FailingPorts(FakePorts):
    """The first recovery attempt is held, then fails: its start raises, or (``skip``) its gate
    refuses it. The retry's start is held too."""

    def __init__(self, *, skip: bool) -> None:
        super().__init__()
        self.skip = skip
        self.first = asyncio.Event()
        self.retry = asyncio.Event()
        self.second_gate = asyncio.Event()  # skip: the retry reads its gate only after this
        self.attempts = 0
        self.starts = 0

    async def revoke_pending_grants(self) -> None:
        self.attempts += 1
        if self.skip:
            await (self.first if self.attempts == 1 else self.second_gate).wait()

    async def start_ai_session(self) -> FakeSession:
        self.starts += 1
        if not self.skip and self.starts == 1:
            await self.first.wait()
            raise RuntimeError("MARKER-start")
        await self.retry.wait()
        return FakeSession(self.log)


@pytest.mark.parametrize("late", [True, False])
@pytest.mark.parametrize("skip", [False, True])
async def test_a_failed_start_spends_one_attempt_whether_it_fails_before_or_after_its_deadline(
    skip: bool, late: bool
) -> None:
    ports = FailingPorts(skip=skip)
    sup = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({}),
    )
    await _transferred(sup, ports)
    ports.now = 30 * SECOND
    await sup.staff_left(STAFF, "s1", "CLIENT_INITIATED")
    await settle()
    blocker = FakeSession(ports.log)
    if skip:
        sup.block_session(blocker)  # a second AI session is forbidden when the gate is read
    record = ports.audit

    def audit(name: str) -> None:
        record(name)
        if name == "recovery.refused_unsilenced":  # lifted before the retry's task can read it
            sup.unblock_session(blocker)

    ports.audit = audit  # type: ignore[method-assign]
    ports.now += 10 * SECOND + 1 if late else SECOND
    ports.first.set()
    await settle()
    assert not sup.machine.ended
    assert sup.machine.state == "ai_recovery"
    assert sup.machine.ctx.recovery_attempt == 2  # one retry, spent once
    assert ports.attempts == 2
    ports.second_gate.set()
    ports.retry.set()
    await settle()
    assert sup.machine.state == cc.STATE_AI_ACTIVE
    assert ports.starts == (1 if skip else 2)
    assert sup.ai_session is not None
