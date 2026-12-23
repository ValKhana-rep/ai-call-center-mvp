"""S1-4c F2, round 1 (item 1): the caller's channel, the recovery seed and the silence keep-alive
through the REAL entrypoint (``receptionist_session``) with its real factory, recovery starter,
supervisor, caller route and call state machine. Fakes only at the edges: the Frappe contract fake
(the server's rules), the SDK session and its start and close, and the room's participant. The
test drives the supervisor's own methods; the state machine and effects are the production ones.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from livekit.agents import llm

from receptionist import agent, model_session
from receptionist import call_contract as cc
from receptionist.agent import Receptionist
from receptionist.call_binding import CallBinding
from receptionist.caller_channel import RPC_CHOICE, RPC_CODE, RPC_STATE
from receptionist.config import ApiCredential
from receptionist.frappe_client import FrappeClient
from receptionist.keepalive import SilenceKeepalive
from receptionist.model_session import ModelSessionFactory
from receptionist.room_adapter import LiveKitSupervisorPorts
from receptionist.supervisor import CallSupervisor
from tests.booking_support import seed_booking
from tests.conftest import BASE_URL
from tests.contract_fake import FakeSite
from tests.session_support import CALLER_EMAIL, seed_contacts
from tests.test_caller_channel import CALLER, SLOT_1400, SLOT_1500, FakeParticipant

CALL_KEY = "acc-call-" + "0" * 26
MADE_LINE = "A booking, change or cancellation was made earlier in this call"
UNSETTLED_LINE = "A booking, change or cancellation may already have been made"
NOT_CONFIRMED = "(not confirmed; propose it again"


class _Switch:
    def __init__(self) -> None:
        self.enabled = True

    def set_audio_enabled(self, enabled: bool) -> None:
        self.enabled = enabled


class _Realtime:
    def __init__(self) -> None:
        self.pushes = 0

    def push_audio(self, frame: Any) -> None:
        self.pushes += 1


class SdkSession:
    """The SDK's AgentSession, as far as the worker uses it: a close that a test may hold."""

    def __init__(self) -> None:
        self.input = _Switch()
        self.output = _Switch()
        self.history = llm.ChatContext.empty()
        self.usage = "usage"
        self.closed = False
        self.close_gate = asyncio.Event()
        self.close_gate.set()
        self.realtime = _Realtime()
        self.told: list[str] = []
        self.current_agent = SimpleNamespace(realtime_llm_session=self.realtime)

    def on(self, event: str, handler: Any) -> None:
        return None

    def interrupt(self, *, force: bool = False) -> None:
        return None

    def generate_reply(self, *, instructions: str) -> None:
        self.told.append(instructions)  # the status note the model would act on

    async def aclose(self) -> None:
        await self.close_gate.wait()
        self.closed = True


class _LocalParticipant(FakeParticipant):
    track_publications: dict[str, Any] = {}  # noqa: RUF012 - no audio is published here


class _Room:
    def __init__(self, name: str) -> None:
        self.name = name
        self.local_participant = _LocalParticipant()
        self.remote_participants: dict[str, Any] = {}

    def on(self, event: str, handler: Any) -> None:
        return None


class _RoomService:
    """The room server's calls the staff part makes: each succeeds, nothing is sent."""

    def __getattr__(self, name: str) -> Any:
        async def done(*_args: Any, **_kwargs: Any) -> None:
            return None

        return done


class _Ctx:
    def __init__(self, name: str) -> None:
        self.room = _Room(name)
        self.job = SimpleNamespace(metadata="{}")
        self.api = SimpleNamespace(room=_RoomService())
        self.log_context_fields: dict[str, str] = {}
        self.callbacks: list[Any] = []
        self.shutdown_reasons: list[str] = []

    async def connect(self) -> None:
        return None

    def add_shutdown_callback(self, callback: Any) -> None:
        self.callbacks.append(callback)

    def shutdown(self, reason: str = "") -> None:
        self.shutdown_reasons.append(reason)


class _Binder:
    def __init__(self, binding: CallBinding) -> None:
        self._binding = binding

    async def bind(self, room_name: str, metadata: Any) -> CallBinding:
        return self._binding

    async def settle(self, reservation_id: str, aggregate: Any) -> None:
        return None

    async def connected(self, reservation_id: str) -> None:
        return None


class Wired:
    """What the test reads from the entrypoint it runs: its supervisor, factory and sessions."""

    def __init__(self) -> None:
        self.sup: Any = None
        self.factory: Any = None
        self.sdk_sessions: list[SdkSession] = []
        self.ctx: _Ctx | None = None
        self.task: asyncio.Future[None] | None = None

    @property
    def room(self) -> FakeParticipant:
        assert self.ctx is not None
        return cast(FakeParticipant, self.ctx.room.local_participant)


async def _until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("the condition was never reached")
        await asyncio.sleep(0.001)


@pytest.fixture
async def wired(
    monkeypatch: pytest.MonkeyPatch,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> Any:
    seed_contacts(site)
    seed_booking(site)
    holder = Wired()
    binding = CallBinding(
        reservation_id="res-1",
        call_key=CALL_KEY,
        guest_identity=CALLER,
        limit_s=600.0,
        minted_at=datetime(2026, 12, 23, tzinfo=UTC),
        admission_kind="none",
    )

    def make_session(**options: Any) -> SdkSession:
        session = SdkSession()
        holder.sdk_sessions.append(session)
        return session

    async def start_session(session: Any, *args: Any, **kwargs: Any) -> None:
        return None

    def make_client(
        base_url: str, principal: Any, *, session: Any = None, timeout_seconds: float = 5.0
    ) -> FrappeClient:
        return FrappeClient(
            base_url,
            principal,
            session=session,
            transport=site.transport(),
            timeout_seconds=timeout_seconds,
        )

    class RecordingSupervisor(CallSupervisor):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            holder.sup = self

    class ClockedReceptionist(Receptionist):
        """The contract fake's clock: the codes and proposals expire on the site's time."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs.setdefault("clock", lambda: site.now)
            super().__init__(*args, **kwargs)

    class RecordingFactory(ModelSessionFactory):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            holder.factory = self

    monkeypatch.setattr(model_session, "AgentSession", make_session)
    monkeypatch.setattr(model_session, "start_session", start_session)
    monkeypatch.setattr(agent, "FrappeClient", make_client)
    monkeypatch.setattr(agent, "CallSupervisor", RecordingSupervisor)
    monkeypatch.setattr(agent, "ModelSessionFactory", RecordingFactory)
    monkeypatch.setattr(agent, "Receptionist", ClockedReceptionist)
    monkeypatch.setattr(agent, "call_binder", _Binder(binding))
    monkeypatch.setattr(agent, "install_log_redaction", lambda: None)
    monkeypatch.setattr(agent, "keep_rpc_untraced", lambda room: None)
    monkeypatch.setattr(agent, "take_guest_context", lambda *args: None)
    monkeypatch.setattr(agent, "load_spend_settings", lambda provider: None)
    monkeypatch.setattr(
        agent,
        "load_settings",
        lambda env=None: SimpleNamespace(
            frappe_base_url=BASE_URL,
            receptionist=credential,
            trusted_runtime=trusted_credential,
            frappe_timeout_seconds=5,
            business_timezone="UTC",
            handoff=None,
            voice=SimpleNamespace(provider="gemini-live"),
        ),
    )
    monkeypatch.setattr(
        agent,
        "build_voice",
        lambda settings, spend=None: SimpleNamespace(
            info=object(), new_model=lambda: None, session_options={}
        ),
    )
    monkeypatch.setattr(agent, "SilenceKeepalive", lambda: SilenceKeepalive(interval_s=0.001))
    started_at = time.monotonic()

    class ZeroedPorts(LiveKitSupervisorPorts):
        """The call clock starts at zero, as the state machine's connect deadline does. The
        adapter's own clock is monotonic uptime, which would fire the connect timer (130 s) at the
        first event on a worker that has been up longer (a finding of round 1, not fixed here)."""

        def now_ms(self) -> int:
            return int((time.monotonic() - started_at) * 1000)

    monkeypatch.setattr(agent, "LiveKitSupervisorPorts", ZeroedPorts)

    holder.ctx = _Ctx(CALL_KEY)
    holder.task = asyncio.ensure_future(agent.receptionist_session(holder.ctx))  # type: ignore[arg-type]
    await _until(lambda: holder.sup is not None and holder.factory is not None)
    await _until(lambda: holder.sup.ai_session is not None)
    await holder.sup.guest_joined(CALLER, "g1")  # the caller is connected: the call is ai_active
    assert holder.sup.machine.state == cc.STATE_AI_ACTIVE
    yield holder
    holder.task.cancel()
    for session in holder.sdk_sessions:
        session.close_gate.set()


async def _propose_and_confirm(holder: Wired, agent_: Any) -> None:
    await agent_._booking.tools.propose_booking("book", slot_id=SLOT_1400)
    choice = (await holder.room.invoke(RPC_STATE))["confirmation"]
    assert choice is not None
    result = await holder.room.invoke(RPC_CHOICE, {"ref": choice["ref"], "approved": True})
    assert result["result"] == "confirmed"


async def test_a_session_started_but_not_adopted_never_answers(
    wired: Wired, site: FakeSite
) -> None:
    """Round 1, item 1 (adopted_agent returns the last started agent): a session that has started
    but that the supervisor has not adopted receives no answer from the caller's channel."""
    extra = await wired.factory.start()  # started by the real factory, never adopted
    await extra.agent._verification.tools.verify_customer(CALLER_EMAIL)
    code = site.take_inbox_code()
    assert wired.sup.ai_session is not extra
    result = await wired.room.invoke(RPC_CODE, {"code": code})
    assert result == {"result": "no_challenge"}
    await extra.aclose()


def _open_recovery_gate(wired: Wired, monkeypatch: pytest.MonkeyPatch) -> None:
    """A recovery start is gated by the supervisor's own state (tested in test_supervisor). The
    call here is ai_active, so the gate is passed by hand; the starter, the factory, the seed and
    the caller route are the production ones."""
    monkeypatch.setattr(wired.sup, "start_allowed", lambda: True)


async def test_a_recovered_session_is_told_of_the_booking_made_earlier_and_answers_the_caller(
    wired: Wired, site: FakeSite, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 1, items 1 (factory passes the agent; started is filled; the booking is read) and
    B2: a booking committed in the first session is in the recovered session's seed, and the
    recovered session is the one the caller's code reaches."""
    first = wired.sup.ai_session
    assert first is not None and first.agent is not None
    await first.agent._verification.tools.verify_customer(CALLER_EMAIL)
    assert (await wired.room.invoke(RPC_CODE, {"code": site.take_inbox_code()}))["result"] == (
        "verified"
    )
    await _propose_and_confirm(wired, first.agent)
    await first.agent._booking.tools.book(SLOT_1400)  # committed in the first session
    await wired.sup._close_ai_session()  # the first session closes
    _open_recovery_gate(wired, monkeypatch)
    recovered = await wired.sup._ports.start_ai_session()  # the real recovery starter and factory
    seed = str(recovered.agent.chat_ctx.items[0].text_content)
    assert MADE_LINE in seed
    assert NOT_CONFIRMED not in seed
    wired.sup.attach_ai_session(recovered)
    await recovered.agent._verification.tools.verify_customer(CALLER_EMAIL)
    code = site.take_inbox_code()
    assert (await wired.room.invoke(RPC_CODE, {"code": code}))["result"] == "verified"
    await recovered.aclose()


async def test_a_booking_unsettled_at_the_close_is_read_by_the_recovered_seed(
    wired: Wired, site: FakeSite, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 1, item 1 (``booking=`` removed from the starter): the seed reads the store of the
    closed session, and an action whose answer never came gets the look-up line."""
    first = wired.sup.ai_session
    await first.agent._verification.tools.verify_customer(CALLER_EMAIL)
    assert (await wired.room.invoke(RPC_CODE, {"code": site.take_inbox_code()}))["result"] == (
        "verified"
    )
    await _propose_and_confirm(wired, first.agent)
    sent, never = asyncio.Event(), asyncio.Event()  # the server answers nothing for this booking
    client = first.agent._booking.tools._client
    real_call = client.call

    async def hung(method: str, params: Any = None, **kwargs: Any) -> Any:
        if method == "booking.book":
            sent.set()
            await never.wait()
        return await real_call(method, params, **kwargs)

    client.call = hung
    task = asyncio.ensure_future(first.agent._booking.tools.book(SLOT_1400))
    await sent.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    client.call = real_call
    await wired.sup._close_ai_session()
    _open_recovery_gate(wired, monkeypatch)
    recovered = await wired.sup._ports.start_ai_session()
    seed = str(recovered.agent.chat_ctx.items[0].text_content)
    assert UNSETTLED_LINE in seed and NOT_CONFIRMED not in seed
    await recovered.aclose()


async def test_a_held_session_whose_close_begins_is_silent_at_once(wired: Wired) -> None:
    """Round 1, item 1 (``silence_while_held`` not used by the hold effect): the silence keep-alive
    of the held session stops when its close begins, even though that close hangs."""
    sup = wired.sup
    first_session = wired.sdk_sessions[0]
    await sup.submit(sup.event(cc.EVENT_AI_ESCALATE, live=True, recipients=2))
    await sup.submit(sup.event(cc.EVENT_AI_LINE_DONE))
    await _until(lambda: first_session.realtime.pushes >= 2)
    first_session.close_gate.clear()  # the close hangs
    close = asyncio.ensure_future(sup._close_ai_session())
    await asyncio.sleep(0)
    frozen = first_session.realtime.pushes
    await asyncio.sleep(0.05)
    assert first_session.realtime.pushes == frozen  # no silent frame goes to the closing session
    first_session.close_gate.set()
    await close


async def _staff_segment(holder: Wired, n: int) -> Any:
    """Events only: the AI escalates, a staff member is admitted and joins, the admission
    completes, the staff member leaves. Returns the session the supervisor then adopts."""
    sup = holder.sup
    previous = sup.ai_session
    await sup.escalate(live=True, recipients=2)
    await sup.submit(sup.event(cc.EVENT_AI_LINE_DONE))
    assert await sup.admit_staff("staff-1")
    await sup.staff_joined("staff-1", f"s{n}")
    await _until(lambda: sup.machine.ctx.floor == cc.FLOOR_STAFF)
    await sup.submit(sup.event(cc.EVENT_ADMISSION_COMPLETED))
    assert sup.machine.state == cc.STATE_TRANSFERRED and sup.ai_session is None
    await sup.staff_left("staff-1", f"s{n}", "CLIENT_INITIATED")
    await _until(
        lambda: (
            sup.machine.state == cc.STATE_AI_ACTIVE and sup.ai_session not in (None, previous)
        )
    )
    return sup.ai_session


def _seed(session: Any) -> str:
    return str(session.agent.chat_ctx.items[0].text_content)


@pytest.mark.parametrize("second", ["idle", "unsettled"])
async def test_two_recoveries_by_events_carry_the_bookings_to_the_third_session(
    wired: Wired, site: FakeSite, second: str
) -> None:
    """A booking committed in the first session is "made" for the second and for the third; an
    action of the second whose answer never came outranks it for the third. The gate, the adoption,
    the seed and the caller's route are the production ones."""
    first = wired.sup.ai_session
    await first.agent._verification.tools.verify_customer(CALLER_EMAIL)
    assert (await wired.room.invoke(RPC_CODE, {"code": site.take_inbox_code()}))["result"] == (
        "verified"
    )
    await _propose_and_confirm(wired, first.agent)
    await first.agent._booking.tools.book(SLOT_1400)

    recovered = await _staff_segment(wired, 1)
    assert recovered is not first and MADE_LINE in _seed(recovered)
    if second == "unsettled":
        await recovered.agent._booking.tools.propose_booking("book", slot_id=SLOT_1500)
        choice = (await wired.room.invoke(RPC_STATE))["confirmation"]
        answered = await wired.room.invoke(RPC_CHOICE, {"ref": choice["ref"], "approved": True})
        assert answered["result"] == "confirmed"
        sent, never = asyncio.Event(), asyncio.Event()
        client = recovered.agent._booking.tools._client
        real_call = client.call

        async def hung(method: str, params: Any = None, **kwargs: Any) -> Any:
            if method == "booking.book":
                sent.set()
                await never.wait()
            return await real_call(method, params, **kwargs)

        client.call = hung
        task = asyncio.ensure_future(recovered.agent._booking.tools.book(SLOT_1500))
        await sent.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        client.call = real_call

    third = await _staff_segment(wired, 2)
    assert third is not recovered
    assert (MADE_LINE if second == "idle" else UNSETTLED_LINE) in _seed(third)
    assert NOT_CONFIRMED not in _seed(third)
    # The caller's channel is the third session's: its proposal is the one shown.
    await third.agent._booking.tools.propose_booking("book", slot_id=SLOT_1500)
    assert (await wired.room.invoke(RPC_STATE))["confirmation"] is not None
    assert len(wired.factory.started) == 3
