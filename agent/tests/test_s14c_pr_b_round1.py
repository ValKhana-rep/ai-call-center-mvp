"""S1-4c PR B, fix round 1: the defects found on the PR B review, each with a test that fails before
its fix, and the handler tests the spec lists against the real handlers (``build_effects``).

Scripted clients answer each method; the server's reasons come from the same contract (reset
``changed``/``handoff_status``, mark and renotify keys). Nothing here calls Frappe.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import receptionist
from receptionist.agent import Receptionist
from receptionist.call_state import CallStateSettings
from receptionist.call_wiring import (
    CALLBACK_CONFIRM_WAIT_MS,
    EscalationMap,
    SupervisorEscalationGate,
    make_callback_promise,
    settle_escalations,
)
from receptionist.contract import CallOutcome
from receptionist.supervisor import CallSupervisor
from tests.test_call_live import StubSupervisor, Wired, build, until
from tests.test_say_lines import Harness
from tests.test_supervisor import CALL_KEY, GUEST, FakePorts, _connected, _supervisor, settle

TICKET = "ticket-live-0001"
RESET = "handoff.reset_after_recovery"
MARK = "call_notify.mark_unanswered"
RENOTIFY = "call_notify.renotify"
ESCALATE = "ticket.escalate"
RESET_HEAD = "frappe.reset_after_recovery"
MARK_HEAD = "frappe.mark_unanswered"
IF_PENDING_HEAD = "frappe.mark_unanswered_if_pending"
RENOTIFY_HEAD = "frappe.renotify"
CLEAR_HEAD = "frappe.call_live_clear"
ON = f"live-{CALL_KEY}-1-on"
OFF = f"live-{CALL_KEY}-1-off"


def committed(method: str, **data: Any) -> CallOutcome:
    return CallOutcome(method=method, status="committed", data=data, operation_id="op-1")


def unknown(method: str) -> CallOutcome:
    return CallOutcome(method=method, status="unknown")


class Router:
    """A trusted client with a script per method (the last answer repeats). A method with no
    script commits ``changed`` true. ``hold`` (when set) holds the calls that ``hold_for`` names
    until it is set. Every call is logged in ``calls`` and ``order``."""

    def __init__(
        self,
        routes: dict[str, list[CallOutcome]] | None = None,
        *,
        order: list[str] | None = None,
        hold: asyncio.Event | None = None,
        hold_for: Callable[[str, dict[str, Any]], bool] = lambda method, params: True,
    ) -> None:
        self._routes = {method: list(answers) for method, answers in (routes or {}).items()}
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []
        self.order = order if order is not None else []
        self.hold = hold
        self._hold_for = hold_for

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        max_attempts: int | None = None,
    ) -> CallOutcome:
        body = dict(params or {})
        self.calls.append((method, body, idempotency_key))
        self.order.append(method)
        if self.hold is not None and self._hold_for(method, body):
            await self.hold.wait()
        answers = self._routes.get(method)
        if not answers:
            return committed(method, changed=True)
        return answers.pop(0) if len(answers) > 1 else answers[0]

    def sent(self, method: str) -> list[tuple[dict[str, Any], str | None]]:
        return [(params, key) for name, params, key in self.calls if name == method]


def handlers(
    *,
    trusted: Any,
    supervisor: Any,
    escalations: EscalationMap,
    audits: list[str],
    **timing: Any,
) -> dict[str, Any]:
    timing.setdefault("retry_ms", (1, 2))
    return build(
        trusted=trusted,
        supervisor=supervisor,
        escalations=escalations,
        audit=audits.append,
        **timing,
    )


# --- defect 1 (P-155): one warm transfer per call in flight -----------------------------------


def _gate_and_supervisor() -> tuple[
    FakePorts, CallSupervisor, SupervisorEscalationGate, EscalationMap
]:
    ports = FakePorts()
    sup = _supervisor(ports)
    escalations = EscalationMap()
    gate = SupervisorEscalationGate(sup, ports, escalations)
    return ports, sup, gate, escalations


async def test_two_warm_transfers_in_one_turn_make_one_frappe_request() -> None:
    ports, sup, gate, escalations = _gate_and_supervisor()
    await _connected(sup, ports)
    release = asyncio.Event()
    client = Router(
        {ESCALATE: [committed(ESCALATE, ticket_id=TICKET, handoff_status="queued", n=1)]},
        hold=release,
        hold_for=lambda method, params: params.get("request_type") == "warm_transfer",
    )
    # Two Receptionist instances share the call's gate, as a recovery's new session does.
    first = Receptionist(client, gate=gate)  # type: ignore[arg-type]
    second = Receptionist(client, gate=gate)  # type: ignore[arg-type]
    one = asyncio.ensure_future(first.escalate("warm_transfer", "one"))
    two = asyncio.ensure_future(second.escalate("warm_transfer", "two"))
    await settle()
    release.set()
    _, second_result = await asyncio.gather(one, two)
    assert [m for m, _, _ in client.calls] == [ESCALATE]
    assert json.loads(second_result)["code"] == "escalation_unavailable"
    assert [e.n for e in escalations.entries()] == [1]
    assert sup.machine.ctx.escalations == 1


async def test_a_refused_first_transfer_lets_a_later_one_through() -> None:
    ports, sup, gate, escalations = _gate_and_supervisor()
    await _connected(sup, ports)
    client = Router(
        {
            ESCALATE: [
                CallOutcome(method=ESCALATE, status="rejected", code="policy_refused"),
                committed(ESCALATE, ticket_id=TICKET, handoff_status="queued", n=1),
            ]
        }
    )
    agent = Receptionist(client, gate=gate)  # type: ignore[arg-type]
    await agent.escalate("warm_transfer", "one")
    await agent.escalate("warm_transfer", "two")
    assert [m for m, _, _ in client.calls] == [ESCALATE, ESCALATE]
    assert escalations.current() is not None


async def test_a_cancelled_first_transfer_releases_the_call_for_a_later_one() -> None:
    ports, sup, gate, _escalations = _gate_and_supervisor()
    await _connected(sup, ports)
    never = asyncio.Event()
    client = Router(
        {ESCALATE: [committed(ESCALATE, ticket_id=TICKET, handoff_status="queued", n=1)]},
        hold=never,
        hold_for=lambda method, params: params.get("request_type") == "warm_transfer",
    )
    agent = Receptionist(client, gate=gate)  # type: ignore[arg-type]
    first = asyncio.ensure_future(agent.escalate("warm_transfer", "one"))
    await settle()
    first.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await first
    client.hold = None
    await agent.escalate("warm_transfer", "two")
    assert [m for m, _, _ in client.calls] == [ESCALATE, ESCALATE]


async def test_a_pending_warm_transfer_does_not_block_a_callback() -> None:
    ports, sup, gate, _escalations = _gate_and_supervisor()
    await _connected(sup, ports)
    never = asyncio.Event()
    client = Router(
        {ESCALATE: [committed(ESCALATE, ticket_id=TICKET, handoff_status="queued", n=1)]},
        hold=never,
        hold_for=lambda method, params: params.get("request_type") == "warm_transfer",
    )
    agent = Receptionist(client, gate=gate)  # type: ignore[arg-type]
    warm = asyncio.ensure_future(agent.escalate("warm_transfer", "one"))
    await settle()
    await asyncio.wait_for(agent.escalate("callback", "call me back"), 1)
    request_types = [params["request_type"] for _, params, _ in client.calls]
    assert request_types == ["warm_transfer", "callback"]
    warm.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await warm


# --- defect 2 (mark_unanswered_if_pending after a reset) ----------------------------------------


@pytest.mark.parametrize(
    ("reason", "reset_data"),
    [
        ("no_recipients", {"changed": True, "handoff_status": "requested"}),
        ("staff_left", {"changed": True, "handoff_status": ""}),
        ("hold_limit", {"changed": True, "handoff_status": ""}),
        ("returned_to_ai", {"changed": True, "handoff_status": ""}),
    ],
)
async def test_if_pending_sends_no_mark_once_the_entry_was_reset(
    reason: str, reset_data: dict[str, Any]
) -> None:
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    audits: list[str] = []
    trusted = Router({RESET: [committed(RESET, **reset_data)]})
    effects = handlers(
        trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audits=audits
    )
    await effects[RESET_HEAD](f"{RESET_HEAD}:{reason}")
    entry = escalations.current()
    assert entry is not None and entry.reset_task is not None
    await asyncio.wait_for(entry.reset_task, 1)
    await effects[IF_PENDING_HEAD](IF_PENDING_HEAD)
    assert trusted.sent(MARK) == []  # the guest_left mark would overwrite the reset's subject


async def test_if_pending_still_finishes_an_unconfirmed_t31_mark_with_the_same_key_and_reason() -> (
    None
):
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    await settle_escalations(escalations, 0)  # the finalize window has closed: one attempt each
    audits: list[str] = []
    # The mark is first answered `pending` (not confirmed), then committed on the finalizer's try.
    trusted = Router(
        {
            RESET: [committed(RESET, changed=True, handoff_status="requested")],
            MARK: [unknown(MARK), committed(MARK, updated=1)],
        }
    )
    effects = handlers(
        trusted=trusted,
        supervisor=StubSupervisor(),
        escalations=escalations,
        audits=audits,
        window_ms=0,
    )
    await effects[RESET_HEAD](f"{RESET_HEAD}:unanswered")
    await effects[MARK_HEAD](MARK_HEAD)
    await settle()
    assert audits.count("unanswered.unconfirmed") == 1
    await effects[IF_PENDING_HEAD](IF_PENDING_HEAD)
    marks = trusted.sent(MARK)
    assert len(marks) == 2
    expected = {"ticket_id": TICKET, "reason": "unanswered", "n": 1}
    assert all(params == expected for params, _ in marks)
    assert all(key == f"unanswered-{CALL_KEY}-1" for _, key in marks)


async def test_if_pending_does_not_wait_for_an_inflight_t31_mark() -> None:
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    hold = asyncio.Event()
    trusted = Router(
        {RESET: [committed(RESET, changed=True, handoff_status="requested")]},
        hold=hold,
        hold_for=lambda method, params: method == MARK,
    )
    effects = handlers(
        trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audits=[]
    )
    await effects[RESET_HEAD](f"{RESET_HEAD}:unanswered")
    await effects[MARK_HEAD](MARK_HEAD)
    await settle()
    # The later final writes must not wait behind the mark: if_pending returns at once.
    await asyncio.wait_for(effects[IF_PENDING_HEAD](IF_PENDING_HEAD), 0.5)
    assert len(trusted.sent(MARK)) == 1  # no second payload while the first is in flight
    hold.set()
    await settle()
    assert [params["reason"] for params, _ in trusted.sent(MARK)] == ["unanswered"]


async def test_if_pending_skips_when_a_person_joined_or_the_mark_is_done() -> None:
    escalations = EscalationMap()
    entry = escalations.record(TICKET, 1)
    trusted = Router()
    effects = handlers(
        trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audits=[]
    )
    entry.joined = True
    await effects[IF_PENDING_HEAD](IF_PENDING_HEAD)
    entry.joined = False
    entry.marked = True
    await effects[IF_PENDING_HEAD](IF_PENDING_HEAD)
    assert trusted.calls == []


# --- defect 3: the callback wait --------------------------------------------------------------


async def test_make_callback_promise_outcomes() -> None:
    async def decide(
        *, verified: bool, reset: CallOutcome | None, reason: str = "no_recipients"
    ) -> bool:
        escalations = EscalationMap()
        escalations.record(TICKET, 1)
        trusted = Router({RESET: [reset]} if reset is not None else {})
        effects = handlers(
            trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audits=[]
        )
        if reset is not None:
            await effects[RESET_HEAD](f"{RESET_HEAD}:{reason}")
        promise = make_callback_promise(escalations, lambda: verified, wait_ms=500)
        return await promise()

    saved = committed(RESET, changed=True, handoff_status="requested")
    assert await decide(verified=False, reset=saved) is False  # unverified: never a promise
    assert await decide(verified=True, reset=None) is False  # no reset was ever made
    rejected = CallOutcome(method=RESET, status="rejected", code="policy_refused")
    assert await decide(verified=True, reset=rejected) is False  # reset refused
    superseded = committed(RESET, changed=False, reason="superseded", handoff_status="")
    assert await decide(verified=True, reset=superseded) is False
    assert await decide(verified=True, reset=saved) is True  # saved within the wait


async def test_make_callback_promise_times_out_without_a_promise() -> None:
    escalations = EscalationMap()
    entry = escalations.record(TICKET, 1)
    entry.reset_task = asyncio.ensure_future(asyncio.sleep(10))
    promise = make_callback_promise(escalations, lambda: True, wait_ms=10)
    assert await promise() is False
    entry.reset_task.cancel()
    assert CALLBACK_CONFIRM_WAIT_MS == 3_000


# --- defect 4: a line waiting on the callback record speaks nothing after a change ------------


async def test_a_floor_change_during_the_callback_wait_speaks_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = Harness(monkeypatch)
    release = asyncio.Event()

    async def promise() -> bool:
        await release.wait()
        return True

    speaker = harness.speaker(promise=promise)
    await speaker("ai.say:no_recipients")
    harness.floor_ai = False  # the staff member took the floor (or the call ended: floor none)
    release.set()
    await settle()
    assert harness.session.says == [] and harness.session.replies == []
    assert "say.skipped_floor" in harness.audits


async def test_a_cut_during_the_callback_wait_speaks_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = Harness(monkeypatch)
    release = asyncio.Event()

    async def promise() -> bool:
        await release.wait()
        return True

    speaker = harness.speaker(promise=promise)
    await speaker("ai.say:no_recipients")
    await speaker("ai.say_cut")
    release.set()
    await settle()
    assert harness.session.says == [] and harness.session.replies == []


async def test_a_callback_line_still_speaks_when_the_floor_held_and_nothing_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = Harness(monkeypatch)
    release = asyncio.Event()

    async def promise() -> bool:
        await release.wait()
        return True

    speaker = harness.speaker(promise=promise)
    await speaker("ai.say:no_recipients")
    release.set()
    await settle()
    assert len(harness.session.replies) == 1
    assert "say.played:no_recipients" in harness.audits


# --- defect 5: the finalizer's settle budget leaves time for the later writes -----------------


async def test_the_finalizer_settles_escalations_with_the_whole_window_before_end_session() -> None:
    ports = FakePorts()
    budgets: list[int] = []

    async def before(timeout_ms: int) -> None:
        budgets.append(timeout_ms)
        ports.effects.append("settle")

    sup = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({"finalize_window_ms": 1000}),
        before_finalize=before,
    )
    await _connected(sup, ports)
    await sup.guest_left("g1", "CLIENT_INITIATED")
    await settle()
    # The whole remaining window (fake clock: connected at 1 s, window 1 s from the end).
    assert budgets == [1000]
    # After the other final writes, immediately before the end session.
    assert ports.effects.index("frappe.store_transcript") < ports.effects.index("settle")
    assert ports.effects.index("settle") < ports.effects.index("frappe.end_session")


async def test_settle_escalations_returns_at_its_budget_with_a_hung_reset() -> None:
    escalations = EscalationMap()
    entry = escalations.record(TICKET, 1)
    entry.reset_task = asyncio.ensure_future(asyncio.sleep(10))
    loop = asyncio.get_running_loop()
    started = loop.time()
    await settle_escalations(escalations, 50)
    assert loop.time() - started < 1
    entry.reset_task.cancel()


async def test_a_frappe_recovery_inside_the_window_settles_then_mark_clear_transcript_end() -> None:
    escalations = EscalationMap()
    entry = escalations.record(TICKET, 1)
    entry.sent = True  # an -on was sent, so the clear must send its -off
    order: list[str] = []
    router = Router(
        {
            RESET: [
                unknown(RESET),
                unknown(RESET),
                committed(RESET, changed=True, handoff_status="requested"),
            ],
            MARK: [unknown(MARK), committed(MARK, updated=1)],
            "calls.set_call_live": [
                unknown("calls.set_call_live"),
                committed("calls.set_call_live", changed=True, live=False),
            ],
        },
        order=order,
    )

    class Recording(Wired):
        async def effect(self, name: str) -> None:
            order.append(name.partition(":")[0])
            await super().effect(name)

    rec = Recording()
    sup = CallSupervisor(
        rec,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({"finalize_window_ms": 2000}),
        before_finalize=lambda timeout_ms: settle_escalations(escalations, timeout_ms),
    )
    effects = handlers(trusted=router, supervisor=sup, escalations=escalations, audits=[])
    rec.handlers.update(
        {
            CLEAR_HEAD: effects[CLEAR_HEAD],
            IF_PENDING_HEAD: effects[IF_PENDING_HEAD],
        }
    )
    await _connected(sup, rec)
    await effects[RESET_HEAD](f"{RESET_HEAD}:unanswered")
    await effects[MARK_HEAD](MARK_HEAD)
    await sup.guest_left("g1", "CLIENT_INITIATED")
    for _ in range(400):
        if "frappe.end_session" in rec.effects:
            break
        await asyncio.sleep(0.002)
    assert rec.effects[-1] == "frappe.end_session"
    assert "finalization.write_lost" not in rec.audits
    assert router.sent(RESET)[-1][1] == f"reset-{CALL_KEY}-1"
    assert router.sent(MARK)[-1][1] == f"unanswered-{CALL_KEY}-1"
    # First sends in this order; the fix2 finalize tests assert the settle before end_session.
    assert order.index(RESET) < order.index(MARK) < order.index("calls.set_call_live")
    assert order.index("calls.set_call_live") < order.index("frappe.store_transcript")
    assert order.index("frappe.store_transcript") < order.index("frappe.end_session")


# --- no-entry audits and no handler raising out of the serial effects -------------------------


async def test_reset_renotify_and_mark_without_an_entry_audit_and_send_nothing() -> None:
    escalations = EscalationMap()
    audits: list[str] = []
    trusted = Router()
    effects = handlers(
        trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audits=audits
    )
    await effects[RESET_HEAD](f"{RESET_HEAD}:unanswered")
    await effects[RENOTIFY_HEAD](RENOTIFY_HEAD)
    await effects[MARK_HEAD](MARK_HEAD)
    await effects[IF_PENDING_HEAD](IF_PENDING_HEAD)
    await settle()
    assert trusted.calls == []
    assert audits == [
        "reset.no_escalation",
        "renotify.no_escalation",
        "unanswered.no_escalation",
    ]


async def test_no_reset_handler_raises_when_the_reason_is_unknown() -> None:
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    audits: list[str] = []
    trusted = Router()
    effects = handlers(
        trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audits=audits
    )
    await effects[RESET_HEAD](f"{RESET_HEAD}:made_up")
    assert audits == ["reset.unknown_reason"]
    assert trusted.calls == []


# --- the reset: the retry rules, the row reasons, and the serial queue --------------------------


async def test_reset_retries_the_same_key_on_uncertain_5xx_429_and_in_progress() -> None:
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    audits: list[str] = []
    retryable = [
        unknown(RESET),
        CallOutcome(method=RESET, status="failed", code="internal_error", retryable=True),
        CallOutcome(method=RESET, status="failed", code="rate_limited", retryable=True),
        CallOutcome(method=RESET, status="rejected", code="operation_in_progress", retryable=True),
    ]
    saved = committed(RESET, changed=True, handoff_status="requested")
    trusted = Router({RESET: [*retryable, saved]})
    effects = handlers(
        trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audits=audits
    )
    await effects[RESET_HEAD](f"{RESET_HEAD}:unanswered")
    entry = escalations.current()
    assert entry is not None and entry.reset_task is not None
    await asyncio.wait_for(entry.reset_task, 2)
    sent = trusted.sent(RESET)
    assert len(sent) == 5
    assert {key for _, key in sent} == {f"reset-{CALL_KEY}-1"}
    assert entry.callback_saved is True
    assert audits == []


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("rejected", "policy_refused"),
        ("rejected", "idempotency_conflict"),
        ("rejected", "unauthenticated"),
    ],
)
async def test_reset_stops_at_once_on_403_409_and_401(status: Any, code: str) -> None:
    escalations = EscalationMap()
    entry = escalations.record(TICKET, 1)
    audits: list[str] = []
    trusted = Router({RESET: [CallOutcome(method=RESET, status=status, code=code)]})
    effects = handlers(
        trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audits=audits
    )
    await effects[RESET_HEAD](f"{RESET_HEAD}:unanswered")
    assert entry.reset_task is not None
    await asyncio.wait_for(entry.reset_task, 2)
    assert len(trusted.sent(RESET)) == 1
    assert audits == ["reset.refused"]
    assert entry.callback_saved is False


async def test_reset_does_not_block_the_serial_queue_while_frappe_hangs() -> None:
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    never = asyncio.Event()
    trusted = Router({}, hold=never, hold_for=lambda method, params: method == RESET)
    effects = handlers(
        trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audits=[]
    )
    # The serial step returns at once; the next effect of the same row runs after it.
    await asyncio.wait_for(effects[RESET_HEAD](f"{RESET_HEAD}:unanswered"), 0.5)
    ran: list[str] = []
    await asyncio.wait_for(effects[MARK_HEAD](MARK_HEAD), 0.5)
    ran.append("mark")
    assert ran == ["mark"]
    entry = escalations.current()
    assert entry is not None and entry.reset_task is not None and not entry.reset_task.done()
    entry.reset_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await entry.reset_task


ROW_RESET_REASON = {
    "T11": "no_recipients",
    "T31": "unanswered",
    "T47": "unanswered",
    "T52": "returned_to_ai",
    "T54": "staff_left",
    "T74": "hold_limit",
}


def _rows() -> dict[str, dict[str, Any]]:
    path = Path(receptionist.__file__).parent / "call_state.json"
    table = json.loads(path.read_text(encoding="utf-8"))
    return {row["id"]: row for row in table["transitions"]}


@pytest.mark.parametrize(("row", "reason"), sorted(ROW_RESET_REASON.items()))
async def test_each_row_sends_its_reset_reason_once_per_n(row: str, reason: str) -> None:
    effects_of_row = [e for e in _rows()[row]["effects"] if e.startswith(RESET_HEAD)]
    assert effects_of_row == [f"{RESET_HEAD}:{reason}"]  # the table names the reason
    escalations = EscalationMap()
    audits: list[str] = []
    trusted = Router({RESET: [committed(RESET, changed=True, handoff_status="")]})
    effects = handlers(
        trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audits=audits
    )
    escalations.record(TICKET, 1)
    await effects[RESET_HEAD](effects_of_row[0])
    await effects[RESET_HEAD](effects_of_row[0])  # the same n again: no second send
    first = escalations.current()
    assert first is not None and first.reset_task is not None
    await asyncio.wait_for(first.reset_task, 2)
    escalations.record(TICKET, 2)  # the next escalation of the call: its own send
    await effects[RESET_HEAD](effects_of_row[0])
    second = escalations.current()
    assert second is not None and second.reset_task is not None
    await asyncio.wait_for(second.reset_task, 2)
    sent = trusted.sent(RESET)
    assert [(params["n"], params["reason"]) for params, _ in sent] == [(1, reason), (2, reason)]
    assert [key for _, key in sent] == [f"reset-{CALL_KEY}-1", f"reset-{CALL_KEY}-2"]
    assert audits == ["reset.duplicate"]


# --- the re-notify: its epoch first, its skip, and its timeout -----------------------------------


class GatedMetadata(StubSupervisor):
    """The metadata of the epoch is written only once ``gate`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    async def metadata_written(self, epoch: int, timeout_ms: int) -> bool:
        self.waited.append((epoch, timeout_ms))
        await self.gate.wait()
        return True


async def test_renotify_waits_for_its_epochs_metadata_then_sends_row_epoch() -> None:
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    supervisor = GatedMetadata()
    trusted = Router({RENOTIFY: [committed(RENOTIFY, changed=True, notified=1)]})
    effects = handlers(trusted=trusted, supervisor=supervisor, escalations=escalations, audits=[])
    await effects[RENOTIFY_HEAD](RENOTIFY_HEAD)
    await settle()
    assert trusted.sent(RENOTIFY) == []  # the epoch's metadata is not written yet
    supervisor.gate.set()
    await until(lambda: len(trusted.sent(RENOTIFY)) == 1)
    (params, key) = trusted.sent(RENOTIFY)[0]
    assert params == {"ticket_id": TICKET, "n": 1, "epoch": 5}
    assert key == f"renotify-{CALL_KEY}-1"


async def test_renotify_is_still_sent_when_the_metadata_wait_times_out() -> None:
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    supervisor = StubSupervisor(written=False)  # the wait returns False: timed out
    trusted = Router({RENOTIFY: [committed(RENOTIFY, changed=True, notified=1)]})
    effects = handlers(trusted=trusted, supervisor=supervisor, escalations=escalations, audits=[])
    await effects[RENOTIFY_HEAD](RENOTIFY_HEAD)
    await until(lambda: len(trusted.sent(RENOTIFY)) == 1)
    assert trusted.sent(RENOTIFY)[0][0]["epoch"] == 5


async def test_renotify_not_live_is_audited_skipped_and_never_retried() -> None:
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    audits: list[str] = []
    trusted = Router({RENOTIFY: [committed(RENOTIFY, changed=False, reason="not_live")]})
    effects = handlers(
        trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audits=audits
    )
    await effects[RENOTIFY_HEAD](RENOTIFY_HEAD)
    await settle()
    await asyncio.sleep(0.02)
    assert len(trusted.sent(RENOTIFY)) == 1
    assert audits == ["renotify.skipped"]


async def test_renotify_stops_once_the_recovery_began() -> None:
    """A late ``waiting`` ping would call staff to an escalation that is already over."""
    escalations = EscalationMap()
    entry = escalations.record(TICKET, 1)
    down = CallOutcome(method=RENOTIFY, status="unknown", retryable=True)
    trusted = Router({RENOTIFY: [down], RESET: [committed(RESET, changed=True)]})
    effects = handlers(
        trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audits=[]
    )
    await effects[RENOTIFY_HEAD](RENOTIFY_HEAD)
    await until(lambda: len(trusted.sent(RENOTIFY)) >= 2)  # it is retrying
    await effects[RESET_HEAD](f"{RESET_HEAD}:unanswered")
    assert entry.closing is True
    sent = len(trusted.sent(RENOTIFY))
    await asyncio.sleep(0.03)
    assert len(trusted.sent(RENOTIFY)) <= sent + 1  # at most the request already in flight


# --- the mark: T31 and T47 carry the reason and n; the finalizer waits; nothing raises ----------


async def test_t31_and_t47_mark_is_unanswered_with_n_and_its_key() -> None:
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    trusted = Router({MARK: [committed(MARK, updated=1)]})
    effects = handlers(
        trusted=trusted, supervisor=StubSupervisor(), escalations=escalations, audits=[]
    )
    await effects[MARK_HEAD](MARK_HEAD)  # T31 and T47 both name this effect
    await settle()
    assert trusted.sent(MARK) == [
        ({"ticket_id": TICKET, "reason": "unanswered", "n": 1}, f"unanswered-{CALL_KEY}-1")
    ]


async def test_the_finalizer_waits_for_an_inflight_reset_before_end_session() -> None:
    ports = FakePorts()
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    release = asyncio.Event()
    trusted = Router(
        {RESET: [committed(RESET, changed=True, handoff_status="")]},
        hold=release,
        hold_for=lambda method, params: method == RESET,
    )
    sup = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({"finalize_window_ms": 2000}),
        before_finalize=lambda timeout_ms: settle_escalations(escalations, timeout_ms),
    )
    effects = handlers(trusted=trusted, supervisor=sup, escalations=escalations, audits=[])
    await _connected(sup, ports)
    await effects[RESET_HEAD](f"{RESET_HEAD}:staff_left")
    await sup.guest_left("g1", "CLIENT_INITIATED")
    await settle()
    assert "frappe.end_session" not in ports.effects  # the reset is still in flight
    release.set()
    for _ in range(400):
        if "frappe.end_session" in ports.effects:
            break
        await asyncio.sleep(0.002)
    assert ports.effects[-1] == "frappe.end_session"


async def test_no_serial_handler_raises_when_frappe_raises_or_refuses() -> None:
    class Broken:
        async def call(self, method: str, params: Any = None, **_: Any) -> CallOutcome:
            raise RuntimeError("synthetic: Frappe unreachable")

    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    audits: list[str] = []
    # The finalize window has closed (reset and mark: one attempt); window_ms=0 for renotify.
    effects = handlers(
        trusted=Broken(),
        supervisor=StubSupervisor(),
        escalations=escalations,
        audits=audits,
        window_ms=0,
    )
    await settle_escalations(escalations, 0)
    # As in a call: T30 re-notifies first; T31 then resets and marks.
    await effects[RENOTIFY_HEAD](RENOTIFY_HEAD)
    await until(lambda: len(audits) == 1)
    await effects[RESET_HEAD](f"{RESET_HEAD}:unanswered")
    await effects[MARK_HEAD](MARK_HEAD)
    await until(lambda: len(audits) == 3)
    assert sorted(audits) == sorted(
        ["reset.unconfirmed", "renotify.unconfirmed", "unanswered.unconfirmed"]
    )


async def test_the_finalizer_waits_for_an_inflight_t31_mark_before_end_session() -> None:
    ports = FakePorts()
    escalations = EscalationMap()
    escalations.record(TICKET, 1)
    release = asyncio.Event()
    trusted = Router(
        {
            RESET: [committed(RESET, changed=True, handoff_status="requested")],
            MARK: [committed(MARK, updated=1)],
        },
        hold=release,
        hold_for=lambda method, params: method == MARK,
    )
    sup = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({"finalize_window_ms": 2000}),
        before_finalize=lambda timeout_ms: settle_escalations(escalations, timeout_ms),
    )
    effects = handlers(trusted=trusted, supervisor=sup, escalations=escalations, audits=[])
    await _connected(sup, ports)
    await effects[RESET_HEAD](f"{RESET_HEAD}:unanswered")
    await effects[MARK_HEAD](MARK_HEAD)
    await settle()
    await sup.guest_left("g1", "CLIENT_INITIATED")
    await settle()
    assert "frappe.end_session" not in ports.effects  # the mark is still in flight
    release.set()
    for _ in range(400):
        if "frappe.end_session" in ports.effects:
            break
        await asyncio.sleep(0.002)
    assert ports.effects[-1] == "frappe.end_session"
    assert [params["reason"] for params, _ in trusted.sent(MARK)] == ["unanswered"]
