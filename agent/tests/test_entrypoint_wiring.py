"""The entrypoint wiring (S1-4b, spec section 8.1): fakes only, no LiveKit server. An unbound call
touches nothing (I6, W1). A bound call starts the runtime, then connects, listens and only then
starts the model session, and the session uses the binding's identity and the call key."""

from __future__ import annotations

import asyncio
import inspect
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from livekit import rtc

from receptionist import agent, call_wiring
from receptionist import call_contract as cc
from receptionist.call_binding import CallBinding
from receptionist.call_log import COMPLETED_REASONS, CallLogWriter
from receptionist.call_wiring import close_wiring
from receptionist.config import ConfigError
from receptionist.handoff import ConversationHold
from receptionist.presence import RoomPresence
from receptionist.recovery import RecoveryStarter
from receptionist.spend import CallSpendGuard
from receptionist.transcript import TranscriptWriter
from receptionist.usage import CallUsageLedger, UsageAggregate
from tests.test_spend_guard import spend_settings

CALL_KEY = "acc-call-" + "0" * 26


def _binding(call_key: str = CALL_KEY) -> CallBinding:
    return CallBinding(
        reservation_id="res-1",
        call_key=call_key,
        guest_identity="guest-1",
        limit_s=600.0,
        minted_at=datetime(2026, 12, 18, 10, 0, tzinfo=UTC),
        admission_kind="none",
    )


class _Binder:
    def __init__(self, binding: CallBinding | None) -> None:
        self._binding = binding
        self.settled: list[tuple[str, UsageAggregate]] = []

    async def bind(self, room_name: str, metadata: Any) -> CallBinding | None:
        return self._binding

    async def settle(self, reservation_id: str, aggregate: UsageAggregate) -> None:
        self.settled.append((reservation_id, aggregate))

    async def connected(self, reservation_id: str) -> None:
        return None


class _LocalParticipant:
    """Records the RPC methods the entrypoint registers on the agent's local participant."""

    def __init__(self) -> None:
        self.registered: list[str] = []
        # The agent's own audio publications: none in these fakes, so unpublishing does nothing.
        self.track_publications: dict[str, Any] = {}

    def register_rpc_method(self, method_name: str, handler: Any) -> Any:
        self.registered.append(method_name)
        return handler

    def unregister_rpc_method(self, method: str) -> None:
        self.registered.remove(method)


class _Room:
    def __init__(self, name: str, events: list[str]) -> None:
        self.name = name
        self.local_participant = _LocalParticipant()
        self.remote_participants: dict[str, Any] = {}
        self._events = events

    def on(self, event: str, handler: Any) -> None:
        self._events.append(f"listen:{event}")


class _Ctx:
    def __init__(self, room_name: str, events: list[str]) -> None:
        self.room = _Room(room_name, events)
        self.job = SimpleNamespace(metadata="{}")
        self.api = object()
        self.log_context_fields: dict[str, str] = {}
        self.callbacks: list[Any] = []
        self.shutdown_reasons: list[str] = []
        self._events = events

    async def connect(self) -> None:
        self._events.append("connect")

    def add_shutdown_callback(self, callback: Any) -> None:
        self.callbacks.append(callback)

    def shutdown(self, reason: str = "") -> None:
        self.shutdown_reasons.append(reason)


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Replaces every outside dependency of the entrypoint with a recording fake."""
    events: list[str] = []
    built = SimpleNamespace(
        events=events, clients=[], runtimes=[], factories=[], supervisors=[], start_errors=[]
    )

    class FakeFrappe:
        def __init__(
            self,
            base_url: str,
            principal: Any,
            *,
            session: Any = None,
            timeout_seconds: Any = None,
        ) -> None:
            self.session = session if session is not None else object()
            built.clients.append(self)

    class FakeRuntime:
        def __init__(
            self, conversational: Any, trusted: Any, *, external_session_ref: str, voice: Any
        ) -> None:
            self.external_session_ref = external_session_ref
            self.state = "active"
            built.runtimes.append(self)

        async def start(self) -> bool:
            events.append("runtime.start")
            return True

    class FakeFactory:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.starts = 0
            built.factories.append(self)

        async def start(self, seed: Any) -> Any:
            if built.start_errors:
                raise built.start_errors.pop(0)
            self.starts += 1
            events.append("factory.start")
            return SimpleNamespace(closed=False)

        async def start_first(self, seed: Any) -> Any:  # the entrypoint's first start (P-426)
            return await self.start(seed)

    class FakeSupervisor:
        def __init__(self, ports: Any, **kwargs: Any) -> None:
            self.ports = ports
            self.kwargs = kwargs
            built.supervisors.append(self)
            self.done = asyncio.Event()
            # The machine as the call ended: a normal hang-up (the call log logs it Completed).
            self.machine = SimpleNamespace(ctx=SimpleNamespace(end_reason="guest_hangup"))
            self.end_reason = "guest_hangup"  # R2b: what the call log reads
            self.done.set()  # the call is over as soon as the wiring has run
            self.armed = 0

        def arm_timers(self) -> None:
            self.armed += 1
            events.append("arm_timers")

        def start_keepalive(self) -> None:
            events.append("keepalive")

        def event(self, name: str, **fields: Any) -> str:
            return name

        async def submit(self, event: Any, **kwargs: Any) -> None:
            events.append(f"submit:{event}")

        def attach_ai_session(self, session: Any) -> None:
            events.append("attach")

        def start_allowed(self) -> bool:
            return bool(self.kwargs["probe_answers"].pop("start_allowed"))

        def staff_has_call(self) -> bool:
            return bool(self.kwargs["probe_answers"].pop("staff_has_call"))

        def may_stop_for_charge(self) -> bool:
            return bool(self.kwargs["probe_answers"].pop("may_stop_for_charge"))

    monkeypatch.setattr(agent, "install_log_redaction", lambda: None)
    monkeypatch.setattr(agent, "keep_rpc_untraced", lambda room: None)
    monkeypatch.setattr(agent, "take_guest_context", lambda *args: None)
    monkeypatch.setattr(
        agent,
        "load_settings",
        lambda env=None: SimpleNamespace(
            frappe_base_url="https://frappe.example",
            receptionist=object(),
            trusted_runtime=object(),
            frappe_timeout_seconds=5,
            business_timezone="UTC",
            handoff=None,
            voice=SimpleNamespace(provider="gemini-live"),
        ),
    )
    monkeypatch.setattr(agent, "load_spend_settings", lambda provider: None)
    monkeypatch.setattr(
        agent,
        "build_voice",
        lambda settings, spend=None: SimpleNamespace(
            info=object(), new_model=None, session_options=None
        ),
    )
    monkeypatch.setattr(agent, "FrappeClient", FakeFrappe)
    monkeypatch.setattr(agent, "SessionRuntime", FakeRuntime)
    monkeypatch.setattr(agent, "ModelSessionFactory", FakeFactory)
    monkeypatch.setattr(agent, "CallSupervisor", FakeSupervisor)
    return built


@pytest.mark.parametrize(
    ("binding", "room_name"),
    [
        (None, CALL_KEY),  # unbound: no guest reservation
        (_binding("not-a-call-key"), "not-a-call-key"),  # a key that is not a call key
        (_binding(CALL_KEY), "acc-call-" + "1" * 26),  # a key that is not this room
    ],
)
async def test_a_refused_call_touches_nothing(
    probe: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    binding: CallBinding | None,
    room_name: str,
) -> None:
    monkeypatch.setattr(agent, "call_binder", _Binder(binding))
    ctx = _Ctx(room_name, probe.events)
    await agent.receptionist_session(ctx)  # type: ignore[arg-type]
    assert probe.events == []  # no connect, no runtime start, no session, no timer armed
    assert probe.clients == []  # no Frappe client
    assert probe.runtimes == []
    assert probe.factories == []  # no model session factory
    assert probe.supervisors == []  # no call supervisor, so no timer is ever armed
    assert ctx.callbacks == []
    assert ctx.shutdown_reasons == ["job refused"]  # the refused job ends, it does not linger


async def test_a_bound_call_starts_the_runtime_then_connects_listens_then_the_model(
    probe: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent, "call_binder", _Binder(_binding()))
    ctx = _Ctx(CALL_KEY, probe.events)
    await agent.receptionist_session(ctx)  # type: ignore[arg-type]
    assert probe.events == [
        "arm_timers",  # the connect timeout is armed once, before the runtime starts and connects
        "runtime.start",
        "keepalive",
        "connect",
        "listen:participant_connected",
        "listen:participant_disconnected",
        "listen:connection_state_changed",
        "listen:disconnected",
        "factory.start",
        "attach",
    ]
    (runtime,) = probe.runtimes
    assert runtime.external_session_ref == CALL_KEY
    (factory,) = probe.factories
    assert factory.kwargs["guest_identity"] == "guest-1"
    assert factory.starts == 1
    (supervisor,) = probe.supervisors
    assert supervisor.armed == 1  # armed exactly once, and the event order above fixes when
    assert ctx.shutdown_reasons == ["call ended"]
    assert len(ctx.callbacks) == 1


async def test_the_transcript_is_fed_by_the_history_and_wired_into_effects_and_shutdown(
    probe: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent, "call_binder", _Binder(_binding()))
    seen: dict[str, Any] = {}
    made: list[Any] = []

    class FakeTranscript:
        def __init__(self, *, machine: Any) -> None:
            self.history: list[Any] = []
            made.append(self)

        def capture(self, history: Any) -> None:
            self.history.append(history)

        def observe(self, event: Any, result: Any) -> None:
            del event, result

    real_effects = call_wiring.build_effects

    def record_effects(**kwargs: Any) -> Any:
        seen["effects"] = kwargs["transcript"]
        return real_effects(**kwargs)

    class RecordingShutdown(call_wiring.CallShutdown):
        def __init__(self, **kwargs: Any) -> None:
            seen["shutdown"] = kwargs["transcript"]
            super().__init__(**kwargs)

    monkeypatch.setattr(agent, "CallTranscript", FakeTranscript)
    monkeypatch.setattr(agent, "build_effects", record_effects)
    monkeypatch.setattr(agent, "CallShutdown", RecordingShutdown)
    ctx = _Ctx(CALL_KEY, probe.events)
    await agent.receptionist_session(ctx)  # type: ignore[arg-type]
    (transcript,) = made
    (factory,) = probe.factories
    sink = factory.kwargs["history_sink"]
    assert sink is not None and sink.__name__ == "capture_history"
    history = SimpleNamespace(items=[])
    sink(history)
    assert transcript.history == [history]
    assert isinstance(seen["effects"], TranscriptWriter)
    assert seen["effects"] is seen["shutdown"]
    source = inspect.getsource(agent.receptionist_session)
    assert "on_code=codes.add" in source
    assert "transcript.observe(event, result)" in source


async def test_the_call_log_is_one_writer_wired_into_effects_and_shutdown(
    probe: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # S1-4c PR C review P1: the call log is required by the effect table and by the shutdown; the
    # writer takes its end time from the transcript and flags an unconfirmed handoff first.
    monkeypatch.setattr(agent, "call_binder", _Binder(_binding()))
    seen: dict[str, Any] = {}
    made: list[Any] = []
    ended = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)

    class FakeTranscript:
        def __init__(self, *, machine: Any) -> None:
            self.ended_at = ended
            made.append(self)

        def capture(self, history: Any) -> None:
            del history

        def observe(self, event: Any, result: Any) -> None:
            del event, result

    class RecordingWriter(CallLogWriter):
        def __init__(self, trusted: Any, runtime: Any, **kwargs: Any) -> None:
            seen["writer_kwargs"] = kwargs
            super().__init__(trusted, runtime, **kwargs)

    real_effects = call_wiring.build_effects

    def record_effects(**kwargs: Any) -> Any:
        seen["effects"] = kwargs["call_log"]
        return real_effects(**kwargs)

    class RecordingShutdown(call_wiring.CallShutdown):
        def __init__(self, **kwargs: Any) -> None:
            seen["shutdown"] = kwargs["call_log"]
            super().__init__(**kwargs)

    monkeypatch.setattr(agent, "CallTranscript", FakeTranscript)
    monkeypatch.setattr(agent, "CallLogWriter", RecordingWriter)
    monkeypatch.setattr(agent, "build_effects", record_effects)
    monkeypatch.setattr(agent, "CallShutdown", RecordingShutdown)
    ctx = _Ctx(CALL_KEY, probe.events)
    await agent.receptionist_session(ctx)  # type: ignore[arg-type]
    assert isinstance(seen["effects"], CallLogWriter)
    assert seen["effects"] is seen["shutdown"]
    kwargs = seen["writer_kwargs"]
    (transcript,) = made
    assert kwargs["ended_at"]() is transcript.ended_at is ended  # the transition, not an attempt
    assert kwargs["flag_evidence"]() is None  # no handoff on this call: the flag is a no-op
    # The receiver, the end reason and the flag are the worker's own wiring: each one is pinned, so
    # a None in place of any of them fails here (S1-4c PR C review P1).
    assert kwargs["end_reason"]() == "guest_hangup"
    assert kwargs["end_reason"]() in COMPLETED_REASONS
    source = inspect.getsource(agent.receptionist_session)
    assert "staff_user=lambda: handoff.completed_staff_user" in source
    assert "flag_evidence=lambda: handoff.finalize_evidence()" in source


async def test_a_bound_call_with_no_valid_spend_guard_settles_and_touches_nothing(
    probe: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # S2-7 x S1-4b: a required guard with invalid settings refuses the job before any client,
    # runtime or session, and the binder still settles the reservation once.
    def refuse(provider: str) -> None:
        raise ConfigError("CALL_SPEND_CEILING_USD")

    binder = _Binder(_binding())
    monkeypatch.setattr(agent, "call_binder", binder)
    monkeypatch.setattr(agent, "load_spend_settings", refuse)
    ctx = _Ctx(CALL_KEY, probe.events)
    await agent.receptionist_session(ctx)  # type: ignore[arg-type]
    assert probe.events == []
    assert probe.clients == [] and probe.runtimes == [] and probe.factories == []
    assert [rid for rid, _ in binder.settled] == ["res-1"]
    assert ctx.shutdown_reasons == ["spend guard not configured"]
    assert ctx.callbacks == []


async def test_the_factory_attaches_the_spend_guard_to_every_session(
    probe: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One guard per call: every AgentSession the factory starts is attached to it.
    attached: list[Any] = []

    def attach(self: Any, session: Any) -> None:
        attached.append(session)

    monkeypatch.setattr(agent, "load_spend_settings", lambda provider: object())
    monkeypatch.setattr(CallSpendGuard, "attach", attach)
    monkeypatch.setattr(agent, "call_binder", _Binder(_binding()))
    ctx = _Ctx(CALL_KEY, probe.events)
    await agent.receptionist_session(ctx)  # type: ignore[arg-type]
    (factory,) = probe.factories
    subscribed: list[str] = []
    first = SimpleNamespace(on=lambda name, *a: subscribed.append(name))
    second = SimpleNamespace(on=lambda *a: None)
    factory.kwargs["attach_usage"](first)
    factory.kwargs["attach_usage"](second)
    assert attached == [first, second]
    # A closed session's open generations are charged (guard.session_closed).
    assert "close" in subscribed


async def test_with_handoff_off_the_call_makes_no_calls_set_call_live(
    probe: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Handoff is off by default (the probe's settings have handoff=None): no gate, no warm
    transfer, so the T10 activation and the clear never reach Frappe."""
    monkeypatch.setattr(agent, "call_binder", _Binder(_binding()))
    seen: dict[str, Any] = {}
    real_effects = call_wiring.build_effects
    requests: list[str] = []

    def record_effects(**kwargs: Any) -> Any:
        trusted = kwargs["trusted"]

        async def call(method: str, params: Any = None, **options: Any) -> None:
            requests.append(method)

        trusted.call = call  # the worker's trusted client: every request is recorded
        seen["escalations"] = kwargs["escalations"]
        seen["effects"] = real_effects(**kwargs)
        return seen["effects"]

    monkeypatch.setattr(agent, "build_effects", record_effects)
    ctx = _Ctx(CALL_KEY, probe.events)
    await agent.receptionist_session(ctx)  # type: ignore[arg-type]
    assert seen["escalations"].entries() == []
    await seen["effects"]["frappe.call_live_set"]("frappe.call_live_set")
    await seen["effects"]["frappe.call_live_clear"]("frappe.call_live_clear")
    assert "calls.set_call_live" not in requests
    assert requests == []


def test_the_effect_table_requires_the_call_log_and_has_no_silent_default() -> None:
    # S1-4c PR C review P1: a rig or a worker that builds the effects without the call log fails
    # loudly; it never gets a silent no-op call log.
    parameter = inspect.signature(call_wiring.build_effects).parameters["call_log"]
    assert parameter.default is inspect.Parameter.empty


async def test_the_close_hooks_and_the_hold_are_the_ones_built_for_this_call(
    probe: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review round 3, item 2: the real entrypoint hands this call's wiring to the factory, the
    # supervisor and the hold. Each mutation of agent.py's wiring fails one of these checks.
    monkeypatch.setattr(agent, "load_spend_settings", lambda provider: spend_settings())
    monkeypatch.setattr(agent, "call_binder", _Binder(_binding()))
    built: list[Any] = []
    seen: list[dict[str, Any]] = []
    real_close_wiring = close_wiring

    def recording_close_wiring(**kwargs: Any) -> Any:
        seen.append(kwargs)
        wiring = real_close_wiring(**kwargs)
        built.append(wiring)
        return wiring

    monkeypatch.setattr(agent, "close_wiring", recording_close_wiring)
    holds: list[dict[str, Any]] = []
    real_hold = ConversationHold

    class RecordingHold(real_hold):  # type: ignore[valid-type,misc]
        def __init__(self, session: Any, **kwargs: Any) -> None:
            holds.append(kwargs)
            super().__init__(session, **kwargs)

    monkeypatch.setattr(agent, "ConversationHold", RecordingHold)
    starters: list[dict[str, Any]] = []

    class RecordingStarter(RecoveryStarter):
        def __init__(self, **kwargs: Any) -> None:
            starters.append(kwargs)
            super().__init__(**kwargs)

    monkeypatch.setattr(agent, "RecoveryStarter", RecordingStarter)
    triggers: list[Any] = []

    class RecordingTrigger(agent.CallEndTrigger):  # type: ignore[name-defined,misc]
        def __init__(self, **kwargs: Any) -> None:
            triggers.append(self)
            super().__init__(**kwargs)

    monkeypatch.setattr(agent, "CallEndTrigger", RecordingTrigger)
    ctx = _Ctx(CALL_KEY, probe.events)
    await agent.receptionist_session(ctx)  # type: ignore[arg-type]
    (wiring,) = built
    (factory,) = probe.factories
    (supervisor,) = probe.supervisors
    assert factory.kwargs["on_close"] is wiring.on_close
    assert supervisor.kwargs["on_close_timeout"] is wiring.on_close_timeout
    assert supervisor.kwargs["on_close_open"] is wiring.on_close_open
    (kwargs,) = seen
    guard = kwargs["guard"]
    assert guard is not None  # the call's own guard, the one the wiring charges
    assert isinstance(kwargs["ledger"], CallUsageLedger)
    (hold,) = holds
    assert callable(hold["stopped"]) and hold["stopped"]() is False  # no stop has begun
    before = guard._cum
    wiring.on_close_timeout(SimpleNamespace(session=object()))  # a session past the limit
    assert guard._cum > before  # charged on this call's guard
    # Review round 4: the gate of a recovery start, its ledger and guard, and the raised close.
    assert supervisor.kwargs["on_close_failed"] is wiring.on_close_failed
    assert supervisor.kwargs["spend_blocked"] == guard.refuses_new_session
    (trigger,) = triggers
    assert supervisor.kwargs["stopping"]() is False
    trigger._spend_requested = True
    assert supervisor.kwargs["stopping"]() is True
    (starter,) = starters
    assert starter["ledger"] is kwargs["ledger"]
    answers = {"start_allowed": False, "may_stop_for_charge": False}
    answers["staff_has_call"] = False
    supervisor.kwargs["probe_answers"] = answers
    assert starter["may_start"]() is False
    assert factory.kwargs["on_start_failed"] is wiring.on_start_failed
    assert factory.kwargs["on_start_gone"] is wiring.on_start_gone
    assert guard._charge_stops is not None and guard._charge_stops() is False
    assert guard._staff_call is not None and guard._staff_call() is False
    # The guard's own stop asks its stop_applies under the lock (round 5).
    requested: list[Any] = []
    trigger.request = lambda name, when=None: requested.append((name, when))
    guard._staff_call = None
    guard._end_call("spend-ceiling")
    assert requested == [(cc.EVENT_SPEND_STOP, guard.stop_applies)]
    assert not answers  # each question went to this call's supervisor


@pytest.mark.parametrize("first_fails", [False, True])
async def test_the_caller_channel_is_registered_once_after_a_first_start_that_succeeded(
    probe: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, first_fails: bool
) -> None:
    """S1-4c F2 with F1's rule: one registration of the caller's RPC methods per call, and none
    when the first start failed (that call is ending)."""
    from receptionist.caller_channel import RPC_METHODS

    monkeypatch.setattr(agent, "call_binder", _Binder(_binding()))
    if first_fails:
        probe.start_errors.append(RuntimeError("MARKER-start"))
    ctx = _Ctx(CALL_KEY, probe.events)
    await agent.receptionist_session(ctx)  # type: ignore[arg-type]
    for _ in range(3):
        await asyncio.sleep(0)  # the failure is submitted from its own task
    assert ctx.room.local_participant.registered == ([] if first_fails else list(RPC_METHODS))
    assert (f"submit:{cc.EVENT_SESSION_FAILED}" in probe.events) is first_fails


async def test_the_handoff_is_wired_to_the_supervisor_that_guards_the_releases(
    probe: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P-356 and P-357 in production: the unshown set, who may publish and the late commit."""
    monkeypatch.setattr(agent, "call_binder", _Binder(_binding()))
    settings: Any = agent.load_settings()  # type: ignore[attr-defined]
    settings.handoff = SimpleNamespace()
    monkeypatch.setattr(agent, "load_settings", lambda env=None: settings)
    monkeypatch.setattr(agent, "livekit_minter", lambda settings: object())
    built: list[Any] = []
    watched: dict[str, Any] = {}

    class FakeHandoff:
        server_committed = True

        def __init__(self, trusted: Any, runtime: Any, **kwargs: Any) -> None:
            self.kwargs = kwargs
            built.append(self)

        def attach(self, room: Any) -> None:
            self.attached = room

        def grant_confirmed(self) -> None:
            return None

        def withdraw_ungranted(self) -> None:
            return None

    async def endpoint(*args: Any, **kwargs: Any) -> Any:
        return None

    monkeypatch.setattr(agent, "HandoffRuntime", FakeHandoff)
    monkeypatch.setattr(agent, "acquire_handoff_endpoint", endpoint)
    fake = agent.CallSupervisor  # type: ignore[attr-defined]
    for name in ("admitting", "admit_staff", "may_complete", "gate_release"):
        monkeypatch.setattr(fake, name, lambda self, *args: None, raising=False)
    for name in ("not_shown_silent", "admission_mark", "may_publish", "late_commit"):
        monkeypatch.setattr(fake, name, lambda self, *args: None, raising=False)
    monkeypatch.setattr(
        fake, "watch_grants", lambda self, **kwargs: watched.update(kwargs), raising=False
    )
    monkeypatch.setattr(
        fake, "takes_part", lambda self, identity: identity == "guest-1", raising=False
    )
    ctx = _Ctx(CALL_KEY, probe.events)
    heard: dict[str, Any] = {}

    def listen(event: str, handler: Any) -> None:  # keeps the listeners, so a test can call them
        heard.setdefault(event, handler)

    ctx.room.on = listen  # type: ignore[method-assign]
    await agent.receptionist_session(ctx)  # type: ignore[arg-type]
    (handoff,) = built
    (supervisor,) = probe.supervisors
    assert handoff.kwargs["release_gate"] == supervisor.gate_release
    assert handoff.kwargs["on_unshown"] == supervisor.not_shown_silent
    assert handoff.kwargs["admission_mark"] == supervisor.admission_mark
    assert handoff.kwargs["may_publish"] == supervisor.may_publish
    assert handoff.kwargs["on_late_commit"] == supervisor.late_commit
    supervisor.machine.ctx.escalations = 2
    assert handoff.kwargs["escalation"]() == 2  # without it no late commit is ever taken
    assert watched["committed"]() is True
    # P-363: the adapter, the handoff and ``caller_present`` read the presence, never the room.
    presence = handoff.attached
    assert isinstance(presence, RoomPresence)
    assert supervisor.ports._room is presence and supervisor.ports.floor._room is presence
    assert not handoff.kwargs["caller_present"]()
    stranger = SimpleNamespace(identity="stranger", sid="x1", disconnect_reason=None)
    ctx.room.remote_participants["stranger"] = stranger
    heard["participant_connected"](stranger)
    del ctx.room.remote_participants["stranger"]
    heard["participant_disconnected"](stranger)  # nobody the call counts: nothing is unproven
    assert presence.connection_state == rtc.ConnectionState.CONN_CONNECTED
    guest = SimpleNamespace(identity="guest-1", sid="s1", disconnect_reason=None)
    ctx.room.remote_participants["guest-1"] = guest
    heard["participant_connected"](guest)
    del ctx.room.remote_participants["guest-1"]
    heard["participant_disconnected"](guest)  # no reason: it waits, the guest still listed
    assert handoff.kwargs["caller_present"]()
    assert presence.connection_state != rtc.ConnectionState.CONN_CONNECTED
