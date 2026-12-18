"""R10: the caller's runtime-only RPC channel (code entry, simulated delivery, confirmation).

Hermetic: the channel is driven through the same handler the LiveKit SDK calls
(``rtc.RpcInvocationData``), with the contract fake behind both principals; nothing connects to
LiveKit. The FakeLLM answers only when the exact expected text reaches it, so the scenario asserts
what the model received (fixed status only) and never model prose.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import pytest
from livekit import rtc
from livekit.agents import AgentSession, llm
from livekit.agents.llm import FunctionToolCall
from livekit.agents.telemetry import rpc as rpc_tracing
from livekit.agents.telemetry import tracer
from livekit.agents.voice.room_io import RoomIO, RoomOptions
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from receptionist.agent import Receptionist
from receptionist.caller_channel import (
    PAYLOAD_MAX,
    RPC_CHOICE,
    RPC_CODE,
    RPC_DELIVER,
    RPC_METHODS,
    RPC_STATE,
    STATUS_INSTRUCTIONS,
    CallerChannel,
    RpcHandler,
    pin_first_identity,
    pin_when_linked,
)
from receptionist.config import ApiCredential
from receptionist.session_policy import keep_rpc_untraced
from tests.booking_support import BOOK, CONFIRM, seed_booking
from tests.conftest import MARKERS
from tests.contract_fake import FakeSite
from tests.fake_llm import FakeLLM, FakeLLMResponse
from tests.rpc_support import (
    HandlerTable,
    StubRoom,
    invoke,
    local_participant,
    remote_participant,
)
from tests.session_support import (
    CALLER_EMAIL,
    COMPLETE,
    LOG,
    READ,
    Call,
    open_call,
    seed_contacts,
)

CALLER = "caller-synthetic-0001"
OTHER = "staff-synthetic-0002"
TRUSTED_AUTH = "token MARKER-trusted-runtime-key:"


SLOT_1400 = "slot-20261202-1400-sunrise-sound-bath"
SLOT_1500 = "slot-20261202-1500-sunrise-sound-bath"


class FakeParticipant:
    """Records registrations the way ``rtc.LocalParticipant.register_rpc_method`` does and
    invokes a handler with the SDK's ``rtc.RpcInvocationData``."""

    def __init__(self) -> None:
        self.handlers: dict[str, RpcHandler] = {}

    def register_rpc_method(self, method_name: str, handler: RpcHandler) -> RpcHandler:
        self.handlers[method_name] = handler
        return handler

    def unregister_rpc_method(self, method: str) -> None:
        self.handlers.pop(method, None)

    async def invoke(self, method: str, payload: Any = "", *, identity: str = CALLER) -> Any:
        text = payload if isinstance(payload, str) else json.dumps(payload)
        data = rtc.RpcInvocationData("req-1", identity, text, 10.0, method=method)
        return json.loads(await self.handlers[method](data))


@asynccontextmanager
async def live_call(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> AsyncIterator[tuple[Call, Receptionist, FakeParticipant, list[str]]]:
    seed_contacts(site)
    seed_booking(site)
    notes: list[str] = []
    async with open_call(site, credential, trusted_credential) as call:
        agent = Receptionist(call.client, trusted=call.trusted, clock=lambda: site.now)
        channel = agent.caller_channel(lambda: CALLER, notify=notes.append)
        assert channel is not None
        room = FakeParticipant()
        channel.register(room)
        yield call, agent, room, notes


async def start_challenge(agent: Receptionist) -> None:
    await agent._verification.tools.verify_customer(CALLER_EMAIL)


async def propose(agent: Receptionist, slot: str = SLOT_1400) -> None:
    await agent._booking.tools.propose_booking("book", slot_id=slot)


async def verify_over_rpc(agent: Receptionist, room: FakeParticipant) -> None:
    await start_challenge(agent)
    delivered = await room.invoke(RPC_DELIVER)
    assert delivered["result"] == "delivered"
    assert (await room.invoke(RPC_CODE, {"code": delivered["code"]}))["result"] == "verified"


def wrong(code: str) -> str:
    return f"{(int(code) + 1) % 1_000_000:06d}"


def count(site: FakeSite, path: str) -> int:
    return [r.path for r in site.requests].count(path)


# --- registration and the caller binding --------------------------------------------------------


async def test_channel_registers_exactly_the_four_methods_and_unregisters(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with live_call(site, credential, trusted_credential) as (call, agent, room, _):
        assert sorted(room.handlers) == sorted(RPC_METHODS)
        channel = agent.caller_channel(lambda: CALLER)
        assert channel is not None
        channel.unregister(room)
        assert room.handlers == {}
        # No trusted-runtime client: no channel at all.
        assert Receptionist(call.client).caller_channel(lambda: CALLER) is None


async def test_requests_from_a_non_caller_or_before_linking_are_ignored(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    async with live_call(site, credential, trusted_credential) as (call, agent, room, notes):
        await start_challenge(agent)
        sent = len(site.requests)
        for method, payload in (
            (RPC_STATE, ""),
            (RPC_DELIVER, ""),
            (RPC_CODE, {"code": "123456"}),
            (RPC_CHOICE, {"ref": "x", "approved": True}),
        ):
            for identity in (OTHER, "", CALLER.upper()):
                answer = await room.invoke(method, payload, identity=identity)
                assert answer == {"result": "forbidden"}
        assert len(site.requests) == sent  # nothing reached the server
        # Before the session links a caller, nobody is the caller.
        unlinked = agent.caller_channel(lambda: None)
        assert unlinked is not None
        assert json.loads(await unlinked.handle(RPC_DELIVER, CALLER, "")) == {"result": "forbidden"}
        assert len(site.requests) == sent
        assert notes == []
        assert agent.verification_entry is not None
        assert agent.verification_entry.pending() is not None  # the challenge is untouched
        await call.runtime.close()
    assert not any("123456" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("method", "payload"),
    [
        (RPC_STATE, "not json"),
        (RPC_STATE, '{"extra": 1}'),
        (RPC_DELIVER, "[]"),
        (RPC_CODE, ""),
        (RPC_CODE, "{}"),
        (RPC_CODE, "null"),
        (RPC_CODE, '{"code": 123456}'),
        (RPC_CODE, '{"code": "   "}'),
        (RPC_CODE, json.dumps({"code": "9" * 65})),
        (RPC_CODE, json.dumps({"code": "1", "extra": "x"})),
        (RPC_CODE, json.dumps({"code": "1" * (PAYLOAD_MAX + 1)})),
        (RPC_CODE, '["code"]'),
        (RPC_CHOICE, json.dumps({"ref": "r"})),
        (RPC_CHOICE, json.dumps({"ref": "r", "approved": 1})),
        (RPC_CHOICE, json.dumps({"ref": "r", "approved": "yes"})),
        (RPC_CHOICE, json.dumps({"ref": "", "approved": True})),
        (RPC_CHOICE, json.dumps({"ref": "r" * 141, "approved": True})),
        (RPC_CHOICE, json.dumps({"ref": "r", "approved": True, "slot_id": "s"})),
    ],
)
async def test_oversize_or_malformed_payloads_are_refused_without_a_server_call(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    method: str,
    payload: str,
) -> None:
    async with live_call(site, credential, trusted_credential) as (_call, agent, room, notes):
        await start_challenge(agent)
        sent = len(site.requests)
        assert await room.invoke(method, payload) == {"result": "invalid"}
        assert len(site.requests) == sent
        assert notes == []
        assert agent.verification_entry is not None
        assert agent.verification_entry.pending() is not None  # the challenge is untouched


async def test_an_exception_is_answered_as_failed_without_its_text(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    def broken() -> str:
        raise RuntimeError("SECRET-123456")

    async with live_call(site, credential, trusted_credential) as (_call, agent, _room, _):
        assert agent.verification_entry is not None and agent.customer_confirmation is not None
        channel = CallerChannel(agent.verification_entry, agent.customer_confirmation, broken)
        assert json.loads(await channel.handle(RPC_CODE, CALLER, '{"code":"1"}')) == {
            "result": "failed"
        }
        good = agent.caller_channel(lambda: CALLER)
        assert good is not None
        assert json.loads(await good.handle("receptionist.other", CALLER, "")) == {
            "result": "unsupported"
        }
    assert caplog.records
    assert all("SECRET-123456" not in r.getMessage() for r in caplog.records)
    assert all(r.exc_info is None for r in caplog.records)


# --- verification: delivery and code entry ------------------------------------------------------


async def test_caller_receives_and_enters_the_code_over_rpc(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with live_call(site, credential, trusted_credential) as (call, agent, room, notes):
        assert await room.invoke(RPC_STATE) == {
            "result": "ok",
            "verification": None,
            "confirmation": None,
        }
        assert await room.invoke(RPC_DELIVER) == {"result": "none"}  # no challenge yet
        await start_challenge(agent)
        state = await room.invoke(RPC_STATE, "{}")
        assert set(state["verification"]) == {"expires_at"}  # no challenge ID
        delivered = await room.invoke(RPC_DELIVER)
        assert delivered["result"] == "delivered"
        assert delivered["code"] == next(iter(site.challenges.values())).code
        assert await room.invoke(RPC_DELIVER) == {"result": "none"}  # once only
        assert await room.invoke(RPC_CODE, {"code": delivered["code"]}) == {"result": "verified"}
        assert call.client.session.is_verified(site.now)
        assert notes == [STATUS_INSTRUCTIONS["verified"]]
        assert (await room.invoke(RPC_STATE))["verification"] is None
        # Delivered again after success: nothing pending, nothing announced.
        assert await room.invoke(RPC_CODE, {"code": delivered["code"]}) == {
            "result": "no_challenge"
        }
        assert notes == [STATUS_INSTRUCTIONS["verified"]]
    assert site.verifications == 1
    trusted_paths = [r for r in site.requests if r.path in (READ, COMPLETE)]
    assert len(trusted_paths) == 3  # read, read again (refused: once only), complete
    assert all(r.headers["authorization"].startswith(TRUSTED_AUTH) for r in trusted_paths)


async def test_wrong_code_expired_challenge_and_no_challenge(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with live_call(site, credential, trusted_credential) as (call, agent, room, notes):
        assert await room.invoke(RPC_CODE, {"code": "123456"}) == {"result": "no_challenge"}
        assert notes == []
        await start_challenge(agent)
        code = (await room.invoke(RPC_DELIVER))["code"]
        assert await room.invoke(RPC_CODE, {"code": wrong(code)}) == {"result": "rejected"}
        assert notes == [STATUS_INSTRUCTIONS["not_accepted"]]
        assert not call.client.session.is_verified(site.now)
        site.now += timedelta(minutes=5)
        completes = count(site, COMPLETE)
        assert await room.invoke(RPC_CODE, {"code": code}) == {"result": "expired"}
        assert count(site, COMPLETE) == completes  # nothing sent
        assert notes[-1] == STATUS_INSTRUCTIONS["expired"]
        assert (await room.invoke(RPC_STATE))["verification"] is None
        assert not call.client.session.is_verified(site.now)
    assert site.verifications == 0


# --- booking confirmation -----------------------------------------------------------------------


async def test_confirmation_binds_the_pending_proposal_and_the_runtime_token(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with live_call(site, credential, trusted_credential) as (_call, agent, room, notes):
        # No pending proposal.
        assert await room.invoke(RPC_CHOICE, {"ref": "r-none", "approved": True}) == {
            "result": "superseded"
        }
        await verify_over_rpc(agent, room)
        notes.clear()
        await propose(agent)
        state = await room.invoke(RPC_STATE)
        choice = state["confirmation"]
        assert set(choice) == {"ref", "action", "summary", "expires_at"}
        assert choice["action"] == "book"
        tokens = [c.confirmation_token for c in site.confirmations.values()]
        assert all(token not in json.dumps(state) for token in tokens)
        # A different proposal's ref (or a guessed one) is refused; nothing is sent.
        assert await room.invoke(RPC_CHOICE, {"ref": "other", "approved": True}) == {
            "result": "superseded"
        }
        assert count(site, CONFIRM) == 0
        assert notes == []
        assert await room.invoke(RPC_CHOICE, {"ref": choice["ref"], "approved": True}) == {
            "result": "confirmed"
        }
        assert notes == [STATUS_INSTRUCTIONS["confirmed"]]
        (confirm,) = [r for r in site.requests if r.path == CONFIRM]
        held = agent._booking.store.current()
        assert held is not None and held.confirmed
        # The token sent is the one the runtime holds, never anything from the caller or model.
        assert confirm.params == {
            "confirmation_token": held.confirmation_token.reveal(),
            "approved": True,
        }
        assert confirm.headers["authorization"].startswith(TRUSTED_AUTH)
        # Duplicate delivery: answered, not sent again, not announced again.
        assert await room.invoke(RPC_CHOICE, {"ref": choice["ref"], "approved": True}) == {
            "result": "confirmed"
        }
        assert count(site, CONFIRM) == 1
        assert notes == [STATUS_INSTRUCTIONS["confirmed"]]
        # A new proposal supersedes the confirmed one: the old ref no longer confirms anything.
        await propose(agent, SLOT_1500)
        assert await room.invoke(RPC_CHOICE, {"ref": choice["ref"], "approved": True}) == {
            "result": "superseded"
        }
        assert count(site, CONFIRM) == 1


async def test_decline_and_expiry_drop_the_proposal_without_a_confirmation(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with live_call(site, credential, trusted_credential) as (_call, agent, room, notes):
        await verify_over_rpc(agent, room)
        notes.clear()
        await propose(agent)
        ref = (await room.invoke(RPC_STATE))["confirmation"]["ref"]
        assert await room.invoke(RPC_CHOICE, {"ref": ref, "approved": False}) == {
            "result": "declined"
        }
        assert notes == [STATUS_INSTRUCTIONS["declined"]]
        assert (await room.invoke(RPC_STATE))["confirmation"] is None
        assert await room.invoke(RPC_CHOICE, {"ref": ref, "approved": True}) == {
            "result": "superseded"
        }
        await propose(agent, SLOT_1500)
        ref = (await room.invoke(RPC_STATE))["confirmation"]["ref"]
        site.now += timedelta(minutes=6)
        assert (await room.invoke(RPC_STATE))["confirmation"] is None
        assert await room.invoke(RPC_CHOICE, {"ref": ref, "approved": True}) == {
            "result": "expired"
        }
        assert notes[-1] == STATUS_INSTRUCTIONS["confirmation_expired"]
        # Delivered again after expiry: the proposal is gone; nothing is retried.
        assert await room.invoke(RPC_CHOICE, {"ref": ref, "approved": True}) == {
            "result": "superseded"
        }
    assert count(site, CONFIRM) == 0
    assert count(site, BOOK) == 0


# --- live scenario + marker test: the code never reaches the model, logs or call log ------------


def tool_step(trigger: str, name: str, arguments: dict[str, Any], call_id: str) -> FakeLLMResponse:
    return FakeLLMResponse(
        input=trigger,
        content="",
        ttft=0,
        duration=0,
        tool_calls=[FunctionToolCall(name=name, arguments=json.dumps(arguments), call_id=call_id)],
    )


async def test_live_scenario_never_exposes_the_code_to_the_model_logs_or_call_log(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    seed_contacts(site)
    seed_booking(site)
    handles: list[Any] = []
    script = [
        tool_step("Please verify me.", "verify_customer", {"contact_ref": CALLER_EMAIL}, "c1"),
        tool_step(STATUS_INSTRUCTIONS["not_accepted"], "check_verification", {}, "c2"),
        tool_step(STATUS_INSTRUCTIONS["verified"], "check_verification", {}, "c3"),
        tool_step(
            "Book two pm please.",
            "propose_booking",
            {"action": "book", "slot_id": SLOT_1400},
            "c4",
        ),
        tool_step(STATUS_INSTRUCTIONS["confirmed"], "book", {"slot_id": SLOT_1400}, "c5"),
    ]
    async with open_call(site, credential, trusted_credential) as call:
        agent = Receptionist(call.client, trusted=call.trusted, clock=lambda: site.now)
        async with AgentSession[None](llm=FakeLLM(fake_responses=script)) as session:

            def notify(instructions: str) -> None:
                handles.append(session.generate_reply(instructions=instructions))

            channel = agent.caller_channel(lambda: CALLER, notify=notify)
            assert channel is not None
            room = FakeParticipant()
            channel.register(room)
            await session.start(agent)
            await session.run(user_input="Please verify me.")
            code = (await room.invoke(RPC_DELIVER))["code"]
            assert (await room.invoke(RPC_CODE, {"code": wrong(code)}))["result"] == "rejected"
            for handle in handles:
                await handle
            assert (await room.invoke(RPC_CODE, {"code": code}))["result"] == "verified"
            for handle in handles:
                await handle
            await session.run(user_input="Book two pm please.")
            ref = (await room.invoke(RPC_STATE))["confirmation"]["ref"]
            answer = await room.invoke(RPC_CHOICE, {"ref": ref, "approved": True})
            assert answer["result"] == "confirmed"
            for handle in handles:
                await handle
            history = session.history
            dumped = json.dumps(history.to_dict(), default=str)
        await call.runtime.close()
    # The model saw fixed status and the real tool results; the booking was committed once.
    calls = [item for item in history.items if isinstance(item, llm.FunctionCall)]
    outputs = [item.output for item in history.items if isinstance(item, llm.FunctionCallOutput)]
    assert [c.name for c in calls] == [
        "verify_customer",
        "check_verification",
        "check_verification",
        "propose_booking",
        "book",
    ]
    assert json.loads(outputs[2])["verification"] == "verified"
    assert json.loads(outputs[-1])["status"] == "committed"
    assert count(site, BOOK) == 1
    # Nothing secret anywhere the model (chat context, tool args and results), the logs or the
    # call log can see: not the code (right or wrong), the challenge, the confirmation token,
    # the caller's proposal ref or any credential.
    (log,) = site.call_logs.values()
    logged = [json.dumps(r.params) for r in site.requests if r.path == LOG]
    texts = [
        dumped,
        *(c.arguments for c in calls),
        *outputs,
        *logged,
        log.summary,
        *(r.getMessage() + " " + json.dumps(r.__dict__, default=str) for r in caplog.records),
        repr(agent),
        repr(channel),
    ]
    secrets = [code, wrong(code), ref, *site.challenges, *MARKERS, *site.issued_tokens]
    secrets.extend(c.confirmation_token for c in site.confirmations.values())
    for text in texts:
        for secret in secrets:
            assert secret not in text, secret
    # Sanity: the secrets really travelled (to the fake only) and the call was logged.
    assert site.verifications == 1 and site.confirmations
    assert any(r.params.get("verification_token") == code for r in site.requests)


# --- observability: the code never reaches a trace span ----------------------------------------


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    """Route the SDK's tracer into an in-memory exporter, as a configured deployment would."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    previous = tracer._tracer_provider
    tracer.set_provider(provider)
    yield exporter
    tracer.set_provider(previous)


def exported_text(exporter: InMemorySpanExporter) -> str:
    return " ".join(
        f"{span.name} {dict(span.attributes or {})} "
        f"{[dict(event.attributes or {}) for event in span.events]}"
        for span in exporter.get_finished_spans()
    )


@pytest.mark.parametrize("strip", [False, True], ids=["sdk-default-leaks", "worker-setup-clean"])
@pytest.mark.parametrize("reconnect", [False, True], ids=["connect", "reconnect"])
async def test_rpc_payloads_reach_no_exported_span_with_this_workers_setup(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    spans: InMemorySpanExporter,
    strip: bool,
    reconnect: bool,
) -> None:
    # Drives the SDK's real incoming-RPC path (TracingRpcInterceptor, then the registered
    # caller-channel handler) on a real LocalParticipant; no network.
    participant = local_participant()
    room = StubRoom(participant)
    rpc_tracing.install(participant)  # what JobContext.connect() does on every connect
    if strip:
        keep_rpc_untraced(room)  # type: ignore[arg-type]
    async with live_call(site, credential, trusted_credential) as (_call, agent, _, _notes):
        channel = agent.caller_channel(lambda: CALLER)
        assert channel is not None
        channel.register(HandlerTable(participant))
        await start_challenge(agent)
        if reconnect:
            rpc_tracing.install(participant)  # the SDK's listener on a reconnect...
            room.emit("connection_state_changed", rtc.ConnectionState.CONN_CONNECTED)
        delivered = json.loads(await invoke(participant, RPC_DELIVER, "", identity=CALLER))
        code = delivered["code"]
        verdict = await invoke(participant, RPC_CODE, json.dumps({"code": code}), identity=CALLER)
        assert json.loads(verdict) == {"result": "verified"}
    text = exported_text(spans)
    assert "rpc_handler" in text or strip  # the SDK default does trace the handler
    if strip:
        assert code not in text
        assert not spans.get_finished_spans()
    else:
        assert code in text  # control: without the setup the code lands in span attributes


async def test_first_linked_caller_is_pinned() -> None:
    linked: list[str | None] = [None]
    identity = pin_first_identity(lambda: linked[0])
    assert identity() is None  # nobody linked yet
    linked[0] = CALLER
    assert identity() == CALLER
    linked[0] = OTHER  # another participant links later (or replaces the caller)
    assert identity() == CALLER
    linked[0] = None
    assert identity() == CALLER


async def test_caller_is_pinned_when_the_link_happens_not_at_the_first_rpc() -> None:
    linked: list[str | None] = [None]
    pinned = pin_first_identity(lambda: linked[0])
    room: rtc.EventEmitter[str] = rtc.EventEmitter()
    pin_when_linked(room, pinned)
    linked[0] = CALLER  # RoomIO links the participant ...
    room.emit("participant_connected", object())  # ... and the room event reaches us
    linked[0] = OTHER  # the link changes before any RPC arrives
    assert pinned() == CALLER  # the original identity, never the replacement
    room.emit("participant_connected", object())
    assert pinned() == CALLER


async def test_pinning_does_not_depend_on_the_order_of_the_room_listeners() -> None:
    linked: list[str | None] = [None]
    pinned = pin_first_identity(lambda: linked[0])
    room: rtc.EventEmitter[str] = rtc.EventEmitter()
    pin_when_linked(room, pinned)  # registered BEFORE the listener that links (RoomIO's)
    room.on("participant_connected", lambda *_: linked.__setitem__(0, CALLER))
    room.emit("participant_connected", object())
    await asyncio.sleep(0)  # the deferred pin runs right after the emit
    linked[0] = OTHER
    assert pinned() == CALLER


def sdk_room_io(room: rtc.Room, options: RoomOptions | None = None) -> RoomIO:
    """The pinned SDK's real RoomIO link logic on a real Room (no connection): its own
    participant_connected / participant_disconnected callbacks, registered as ``start()`` does."""
    room._local_participant = local_participant()
    room_io = RoomIO(
        room=room, agent_session=AgentSession(), options=options or RoomOptions(text_input=False)
    )
    room.on("participant_connected", room_io._on_participant_connected)
    room.on("participant_disconnected", room_io._on_participant_disconnected)
    return room_io


def linked_identity_of(room_io: RoomIO) -> Callable[[], str | None]:
    def identity() -> str | None:
        linked = room_io.linked_participant
        return linked.identity if linked is not None else None

    return identity


async def test_the_first_sdk_link_is_pinned_across_a_clear_and_a_relink_before_the_first_rpc() -> (
    None
):
    room = rtc.Room()
    room_io = sdk_room_io(room)  # the SDK's listeners are registered first, as in start_session
    pinned = pin_first_identity(linked_identity_of(room_io))
    pin_when_linked(room, pinned)  # the worker's observer, registered right after
    a, b = remote_participant("caller-A"), remote_participant("caller-B")
    room.emit("participant_connected", a)  # the SDK links A
    room.emit("participant_disconnected", a)  # ... clears A
    room.emit("participant_connected", b)  # ... and links B, all before any RPC
    assert linked_identity_of(room_io)() == "caller-B"  # the SDK's own link is now B
    assert pinned() == "caller-A"  # the pin is A; B is never served
    entry_channel = CallerChannel.__new__(CallerChannel)  # only the identity check is exercised
    entry_channel._caller_identity = pinned
    assert entry_channel._caller_identity() != "caller-B"


async def test_a_participant_already_in_the_room_is_pinned_once_the_sdk_has_linked_it() -> None:
    room = rtc.Room()
    room_io = sdk_room_io(room)
    pinned = pin_first_identity(linked_identity_of(room_io))
    pin_when_linked(room, pinned)
    # The SDK links an existing participant from a task started after the connect event.
    room.emit("connection_state_changed", rtc.ConnectionState.CONN_CONNECTED)
    a = remote_participant("caller-A")
    room_io._on_participant_connected(a)  # what its init task does, a loop turn later
    await asyncio.sleep(0)
    room_io._on_participant_disconnected(a)
    room_io._on_participant_connected(remote_participant("caller-B"))
    assert pinned() == "caller-A"


async def test_two_concurrent_deliveries_of_one_answer_are_announced_once(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with live_call(site, credential, trusted_credential) as (call, agent, room, notes):
        await verify_over_rpc(agent, room)
        await propose(agent)
        state = await room.invoke(RPC_STATE)
        ref = state["confirmation"]["ref"]
        entered, release = asyncio.Event(), asyncio.Event()
        real_call = call.trusted.call

        async def held(method: str, params: Any = None, **kwargs: Any) -> Any:
            entered.set()
            await release.wait()  # the confirmation reply is late
            return await real_call(method, params, **kwargs)

        call.trusted.call = held  # type: ignore[method-assign]
        first = asyncio.create_task(room.invoke(RPC_CHOICE, {"ref": ref, "approved": True}))
        await entered.wait()
        second = asyncio.create_task(room.invoke(RPC_CHOICE, {"ref": ref, "approved": True}))
        await asyncio.sleep(0)
        release.set()
        assert (await first)["result"] == "confirmed"
        assert (await second)["result"] == "confirmed"
        assert notes.count(STATUS_INSTRUCTIONS["confirmed"]) == 1
