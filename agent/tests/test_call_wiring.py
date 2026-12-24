"""The call wiring glue (S1-4b): routes, the escalation gate, the seed, the effect handlers and the
shutdown order. Real supervisor where the state machine matters; fakes elsewhere (no LiveKit)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from livekit.agents import llm
from livekit.protocol import models as proto_models

from receptionist import call_contract as cc
from receptionist.call_state import Event, Refused
from receptionist.call_wiring import (
    FIRST_SEED_PREAMBLE,
    RECORDED_EVENTS,
    CallShutdown,
    ConnectedOnce,
    CurrentSession,
    EscalationMap,
    SupervisorEscalationGate,
    build_effects,
    build_first_seed,
    route_joined,
    route_left,
)
from receptionist.keepalive import SilenceKeepalive
from receptionist.transcript import TranscriptNotConfirmed
from tests.call_log_stub import NoCallLog
from tests.test_supervisor import (
    GUEST,
    STAFF,
    FakePorts,
    _connected,
    _supervisor,
    settle,
)


def _participant(identity: str, sid: str, reason: str | None = None) -> SimpleNamespace:
    value = None if reason is None else proto_models.DisconnectReason.Value(reason)
    return SimpleNamespace(identity=identity, sid=sid, disconnect_reason=value)


class _Recorder:
    """Records each supervisor call by name, in order."""

    def __init__(self) -> None:
        self.log: list[str] = []

    def current_connection(self, identity: str, sid: str) -> bool:
        return True

    async def guest_joined(self, identity: str, sid: str) -> None:
        self.log.append(f"guest_joined:{identity}")

    async def staff_joined(self, identity: str, sid: str) -> None:
        self.log.append(f"staff_joined:{identity}")

    async def guest_left(self, sid: str, reason: str) -> None:
        self.log.append(f"guest_left:{reason}")

    async def staff_left(self, identity: str, sid: str, reason: str) -> None:
        self.log.append(f"staff_left:{identity}:{reason}")


class _Ports:
    def __init__(self, log: list[str]) -> None:
        self.floor = SimpleNamespace(forget=lambda identity: log.append(f"forget:{identity}"))


async def test_a_joined_guest_goes_to_the_guest_path_and_anyone_else_to_the_staff_path() -> None:
    rec = _Recorder()
    ports = _Ports([])
    await route_joined(rec, ports, GUEST, _participant(GUEST, "s1"))
    await route_joined(rec, ports, GUEST, _participant("someone", "s2"))
    assert rec.log == [f"guest_joined:{GUEST}", "staff_joined:someone"]


async def test_a_left_participant_is_forgotten_before_the_supervisor_hears_it() -> None:
    log: list[str] = []

    class Spy(_Recorder):
        async def staff_left(self, identity: str, sid: str, reason: str) -> None:
            log.append("supervisor")
            await super().staff_left(identity, sid, reason)

    spy = Spy()
    await route_left(spy, _Ports(log), GUEST, _participant(STAFF, "s9", "CLIENT_INITIATED"))
    assert log[:2] == [f"forget:{STAFF}", "supervisor"]
    assert spy.log == [f"staff_left:{STAFF}:CLIENT_INITIATED"]


async def test_a_reason_with_no_known_name_becomes_unknown_reason() -> None:
    spy = _Recorder()
    await route_left(spy, _Ports([]), GUEST, _participant(GUEST, "g", reason=None))
    assert spy.log == ["guest_left:UNKNOWN_REASON"]


async def test_the_gate_capped_submits_the_escalation_that_reaches_the_cap_row() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    await _connected(sup, ports)
    gate = SupervisorEscalationGate(sup, ports, EscalationMap())
    assert gate.at_cap() is False
    # The call has used every live escalation: the next one is the cap row (T12, guard at_cap).
    sup.machine.ctx.escalations = sup.machine.settings.max_escalations
    assert gate.at_cap() is True
    await gate.capped()
    await settle()
    # T12: the refusal is an effect the adapter turns into the tool-refusal flag.
    assert "ai.tool_refuse:escalation_cap" in ports.effects
    assert "escalation.capped" in ports.audits


async def test_the_gate_records_each_recipient_count_on_the_right_row() -> None:
    for recipients, expect_unanswered in ((0, True), (2, False), (None, False)):
        ports = FakePorts()
        sup = _supervisor(ports)
        await _connected(sup, ports)
        ports.now = 5_000
        await SupervisorEscalationGate(sup, ports, EscalationMap()).escalated(
            "ticket-1", 1, recipients
        )
        await settle()
        assert "escalation.requested" in ports.audits, recipients
        assert ("escalation.unanswered" in ports.audits) is expect_unanswered, recipients


async def test_a_refused_gate_escalation_audits_by_name_and_does_not_raise() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)  # not connected: the catch-all row ignores ai.escalate (Z01)
    await SupervisorEscalationGate(sup, ports, EscalationMap()).escalated("ticket-1", 1, 2)
    assert "event.ignored" in ports.audits
    assert "escalation.requested" not in ports.audits

    # A refusal from the machine itself (no row, time backwards) is audited by name.
    class Refusing:
        async def escalate(self, *, live: bool, recipients: int | None) -> Refused:
            return Refused("no_row")

    refused_ports = FakePorts()
    await SupervisorEscalationGate(Refusing(), refused_ports, EscalationMap()).escalated(
        "ticket-1", 1, 2
    )
    assert "escalation.not_live" in refused_ports.audits


async def test_the_gate_at_cap_follows_the_machine_and_the_refusal_flag() -> None:
    class Machine:
        ctx = SimpleNamespace(escalations=0)
        settings = SimpleNamespace(max_escalations=2)

    sup = SimpleNamespace(machine=Machine())
    ports = SimpleNamespace(tool_refused=lambda tool: False, audit=lambda name: None)
    gate = SupervisorEscalationGate(sup, ports, EscalationMap())
    assert gate.at_cap() is False
    Machine.ctx = SimpleNamespace(escalations=2)
    assert gate.at_cap() is True
    Machine.ctx = SimpleNamespace(escalations=0)
    ports.tool_refused = lambda tool: tool == "escalation_cap"
    assert gate.at_cap() is True


def test_the_first_seed_is_one_user_item_with_the_preamble_then_the_block() -> None:
    assert build_first_seed("") is None
    seed = build_first_seed("[chat block]")
    assert isinstance(seed, llm.ChatContext)
    items = list(seed.items)
    assert len(items) == 1
    item = items[0]
    assert isinstance(item, llm.ChatMessage)
    assert item.role == "user"
    assert item.text_content == f"{FIRST_SEED_PREAMBLE}\n[chat block]"


async def test_the_current_session_proxy_is_a_no_op_without_a_session() -> None:
    proxy = CurrentSession(lambda: None)
    await proxy.interrupt(force=True)
    proxy.generate_reply(instructions="x")
    proxy.input.set_audio_enabled(False)
    proxy.output.set_audio_enabled(False)


async def test_the_current_session_proxy_reaches_a_live_session() -> None:
    calls: list[Any] = []

    class Live:
        input = SimpleNamespace(set_audio_enabled=lambda enabled: calls.append(("in", enabled)))
        output = SimpleNamespace(set_audio_enabled=lambda enabled: calls.append(("out", enabled)))

        async def interrupt(self, *, force: bool = False) -> None:
            calls.append(("interrupt", force))

        def generate_reply(self, *, instructions: str) -> None:
            calls.append(("reply", instructions))

    proxy = CurrentSession(lambda: Live())
    await proxy.interrupt(force=True)
    proxy.generate_reply(instructions="hello")
    assert calls == [("interrupt", True), ("reply", "hello")]


async def _no_op(name: str) -> None:
    return None


def _effects(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "hold": SimpleNamespace(hold=lambda: None, release=lambda: None),
        "speaker": _no_op,
        "current": CurrentSession(lambda: None),
        "supervisor": None,
        "usage_ledger": None,
        "binder": None,
        "binding": SimpleNamespace(reservation_id="res"),
        "lifecycle": None,
        "runtime": None,
        "end_flush_ms": 500,
        "audit": lambda name: None,
        "silence": SilenceKeepalive(),
        "transcript": None,
        "call_log": NoCallLog(),
        "trusted": None,
        "escalations": EscalationMap(),
    }
    base.update(overrides)
    return build_effects(**base)


async def test_a_hold_starts_silence_on_the_realtime_session_and_a_release_stops_it() -> None:
    pushed: list[object] = []

    class Realtime:
        def push_audio(self, frame: object) -> None:
            pushed.append(frame)

    class Agent:
        realtime_llm_session = Realtime()

    class Session:
        current_agent = Agent()

    silence = SilenceKeepalive()
    effects = _effects(current=CurrentSession(lambda: Session()), silence=silence)
    await effects["ai.hold"]("ai.hold")
    assert silence.running
    await effects["ai.release_hold"]("ai.release_hold")
    assert not silence.running
    assert pushed == []


async def test_a_hold_on_a_session_with_no_realtime_model_starts_no_silence() -> None:
    class Agent:
        @property
        def realtime_llm_session(self) -> object:
            raise RuntimeError("no realtime session")

    class Session:
        current_agent = Agent()

    silence = SilenceKeepalive()
    effects = _effects(current=CurrentSession(lambda: Session()), silence=silence)
    await effects["ai.hold"]("ai.hold")
    assert not silence.running


async def test_ledger_settle_flushes_then_settles_and_end_session_follows_the_flush() -> None:
    order: list[str] = []

    class Supervisor:
        machine = SimpleNamespace(ctx=SimpleNamespace(end_reason=None))

        async def flush_metadata(self, timeout_ms: int) -> bool:
            order.append(f"flush:{timeout_ms}")
            return True

    class Ledger:
        def emit(self) -> None:
            order.append("emit")

        async def settle(self, binder: Any, reservation_id: str) -> bool:
            order.append("settle")
            return True

    class Lifecycle:
        async def flush(self) -> list[str]:
            order.append("lifecycle")
            return []

    class Runtime:
        state = "active"

        async def close(self, *, disconnected: bool = False) -> None:
            order.append("end_session")

    effects = _effects(
        supervisor=Supervisor(),
        usage_ledger=Ledger(),
        lifecycle=Lifecycle(),
        runtime=Runtime(),
    )
    await effects["ledger.settle"]("ledger.settle")
    await effects["frappe.end_session"]("frappe.end_session")
    assert order == ["flush:500", "emit", "settle", "lifecycle", "end_session"]


async def test_end_session_if_started_on_a_never_started_runtime_sends_nothing() -> None:
    order: list[str] = []

    class Lifecycle:
        def discard(self) -> None:
            order.append("discard")

        async def flush(self) -> list[str]:
            order.append("flush")
            return []

    class Runtime:
        state = "new"

        async def close(self, *, disconnected: bool = False) -> None:
            order.append("close")

    effects = _effects(lifecycle=Lifecycle(), runtime=Runtime())
    await effects["frappe.end_session_if_started"]("frappe.end_session_if_started")
    assert order == ["discard"]


def test_the_effect_table_registers_the_handled_heads_only() -> None:
    assert set(_effects()) == {
        "worker.reply",  # S1-4c PR D: the staff call-action reply, read from the transition
        "ai.hold",
        "ai.release_hold",
        "ai.say",
        "ai.interrupt_if_live",
        "ledger.settle",
        "frappe.session_keepalive",
        "frappe.end_session",
        "frappe.end_session_if_started",
        "frappe.store_transcript",
        "frappe.call_log_start",
        "frappe.call_log_end",
        "frappe.call_live_set",
        "frappe.call_live_clear",
        "frappe.reset_after_recovery",
        "frappe.mark_unanswered",
        "frappe.mark_unanswered_if_pending",
        "frappe.renotify",
        "frappe.handoff_validate",
        "lk.mint_staff_token",
        "lk.mint_staff_rejoin_token",
    }


async def test_the_store_transcript_effect_raises_to_ask_for_a_retry() -> None:
    class Writer:
        async def store(self) -> None:
            raise TranscriptNotConfirmed()

    effects = _effects(transcript=Writer())
    with pytest.raises(TranscriptNotConfirmed):
        await effects["frappe.store_transcript"]("frappe.store_transcript")


def test_the_recorded_events_are_the_fifteen_of_the_contract() -> None:
    assert len(RECORDED_EVENTS) == 15
    assert "call.ended" in RECORDED_EVENTS and "call.requested" in RECORDED_EVENTS


async def test_the_shutdown_callback_runs_each_step_once_in_order() -> None:
    steps: list[str] = []

    class Named:
        def __init__(self, label: str) -> None:
            self._label = label

        async def aclose(self) -> None:
            steps.append(self._label)

    class Supervisor:
        machine = SimpleNamespace(ctx=SimpleNamespace(end_reason=None))

        async def aclose(self) -> None:
            steps.append("supervisor")

    class Usage:
        def emit(self) -> None:
            steps.append("emit")

        async def settle(self, binder: Any, reservation_id: str) -> bool:
            steps.append("settle")
            return True

    class Lifecycle:
        async def flush(self, *, once: bool = False) -> list[str]:
            steps.append("flush")
            return []

    class Runtime:
        async def close(self, *, disconnected: bool = False) -> None:
            steps.append("end_session")

    class Transcript:
        async def store_at_shutdown(self, **_: Any) -> None:
            steps.append("transcript")

    class CallLog:
        async def end_at_shutdown(self, *, disconnected: bool, **_: Any) -> None:
            steps.append("call_log")

    shutdown = CallShutdown(
        supervisor=Supervisor(),
        usage_ledger=Usage(),
        binder=None,
        binding=SimpleNamespace(reservation_id="res"),  # type: ignore[arg-type]
        lifecycle=Lifecycle(),  # type: ignore[arg-type]
        runtime=Runtime(),
        trusted=Named("trusted"),
        frappe=Named("frappe"),
        handoff=lambda: None,
        endpoint=lambda: None,
        silence=SilenceKeepalive(),
        transcript=Transcript(),
        call_log=CallLog(),
    )
    await shutdown()
    await shutdown()
    assert steps == [
        "supervisor",
        "emit",
        "settle",
        "transcript",
        "call_log",
        "flush",
        "end_session",
        "trusted",
        "frappe",
    ]
    assert shutdown.closing is True


async def test_the_wiring_tells_the_binder_once_that_the_call_connected() -> None:
    connected: list[str] = []

    class Binder:
        async def connected(self, reservation_id: str) -> None:
            connected.append(reservation_id)

    tasks: set[asyncio.Task[Any]] = set()
    once = ConnectedOnce(binder=Binder(), reservation_id="res", tasks=tasks)
    other = SimpleNamespace(audit=("ai.hold",))
    first = SimpleNamespace(audit=("call.connected",))
    once.observe(other)  # type: ignore[arg-type]
    assert not tasks
    once.observe(first)  # type: ignore[arg-type]
    once.observe(first)  # type: ignore[arg-type]
    await asyncio.gather(*list(tasks))
    assert connected == ["res"]


async def test_a_failing_binder_never_raises_into_the_call() -> None:
    class Binder:
        async def connected(self, reservation_id: str) -> None:
            raise RuntimeError("boom")

    tasks: set[asyncio.Task[Any]] = set()
    once = ConnectedOnce(binder=Binder(), reservation_id="res", tasks=tasks)
    once.observe(SimpleNamespace(audit=("call.connected",)))  # type: ignore[arg-type]
    await asyncio.gather(*list(tasks))


def test_the_supervisor_event_helper_is_a_real_event() -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    assert isinstance(sup.event(cc.EVENT_AI_LINE_DONE), Event)


async def test_worker_reply_is_a_wired_no_op_and_never_audited_as_unhandled() -> None:
    """The capability route reads its reply from the transition's effects; the adapter must not
    count the reply as an unhandled effect (S1-4c PR D)."""
    handlers = _effects()
    assert "worker.reply" in handlers
    await handlers["worker.reply"]("worker.reply:200")
