"""The entrypoint under the pinned SDK's own job runner (``tests.real_job``): the registration
with the real ``JobContext.add_shutdown_callback`` and the real shutdown that calls it. The
runtime, supervisor, call log, transcript and ``CallShutdown`` are the real ones against the
contract fake; only the model session, the room and the server API are fakes."""

from __future__ import annotations

import asyncio
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
from livekit import rtc

from receptionist import agent, call_wiring, room_adapter
from receptionist.config import ApiCredential
from receptionist.frappe_client import FrappeClient
from tests.conftest import BASE_URL
from tests.contract_fake import FakeSite
from tests.real_job import RealJob
from tests.session_support import END, END_LOG, START, START_LOG
from tests.test_entrypoint_wiring import CALL_KEY, _Binder, _binding
from tests.test_usage_aggregate import VOICE

STORE = "/api/method/ai_call_center.api.transcripts.store_transcript"
GUEST = "guest-1"
STEPS = [
    "silence",
    "supervisor",
    "settle",  # R2b 2b-2: before the writes of the records
    "transcript",
    "call_log",
    "flush",
    "settle_marks",  # R2b 2b-2: the writes about an escalation
    "frappe.mark_unanswered_if_pending",
    "frappe.call_live_clear",
    "end_session",
    "room",  # R2b: deleted when no step has done so, after every record is written
    "room_calls",  # R2b: the removals and the deletion still being tried outside the call's lock
    "trusted",
    "frappe",
]


class _ModelSession:
    closed = False
    session: Any = None

    def silence(self) -> None:
        return None

    async def aclose(self) -> None:
        self.closed = True


class _Factory:
    def __init__(self, **_kwargs: Any) -> None:
        self.starts = 0

    async def start(self, _seed: Any) -> _ModelSession:
        self.starts += 1
        return _ModelSession()

    async def start_first(self, seed: Any) -> _ModelSession:  # the entrypoint's first start (P-426)
        return await self.start(seed)


class Call:
    """One call of the real entrypoint, the guest already in the room."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        site: FakeSite,
        credential: ApiCredential,
        trusted_credential: ApiCredential,
    ) -> None:
        self.site = site
        self.binder = _Binder(_binding())
        self.steps: list[str] = []
        settings = SimpleNamespace(
            frappe_base_url=BASE_URL,
            receptionist=credential,
            trusted_runtime=trusted_credential,
            frappe_timeout_seconds=5,
            business_timezone="UTC",
            handoff=None,
            voice=SimpleNamespace(provider="gemini-live"),
        )
        for name, value in {
            "install_log_redaction": lambda: None,
            "take_guest_context": lambda *args: None,
            "load_settings": lambda env=None: settings,
            "load_spend_settings": lambda provider: None,
            "build_voice": lambda settings, spend=None: SimpleNamespace(
                info=VOICE, new_model=None, session_options={}
            ),
            "call_binder": self.binder,
            "FrappeClient": partial(FrappeClient, transport=site.transport()),
            "ModelSessionFactory": _Factory,
        }.items():
            monkeypatch.setattr(agent, name, value)
        real_step = call_wiring.CallShutdown._step

        async def step(shutdown: Any, label: str, work: Any) -> None:
            self.steps.append(label)
            await real_step(shutdown, label, work)

        monkeypatch.setattr(call_wiring.CallShutdown, "_step", step)
        self.job = RealJob(monkeypatch, agent.receptionist_session, CALL_KEY)
        guest = SimpleNamespace(
            identity=GUEST,
            sid="PA_guest",
            track_publications={},
            kind=rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD,
            disconnect_reason=None,
            attributes={},
        )
        self.job.room.remote_participants[GUEST] = guest
        self.guest = guest

    def count(self, path: str) -> int:
        return sum(request.path == path for request in self.site.requests)

    async def up(self) -> None:
        """The call is connected: its call log has been started."""
        self.job.start()
        async with asyncio.timeout(5):
            while not self.count(START_LOG):
                assert not self.job.errors, self.job.errors
                await asyncio.sleep(0.01)

    def hang_up(self) -> None:
        self.job.room.remote_participants.pop(GUEST)
        self.guest.disconnect_reason = rtc.DisconnectReason.CLIENT_INITIATED
        self.job.room.emit("participant_disconnected", self.guest)

    def assert_shut_down_once(
        self, *, entry_error: str | None = None, call_log_started: bool = True
    ) -> None:
        errors = [str(error) for error in self.job.errors]
        assert errors == ([] if entry_error is None else [entry_error])
        assert self.steps == STEPS  # our shutdown ran, once, every step
        assert [rid for rid, _ in self.binder.settled] == ["res-1"]
        assert self.count(START) == 1
        assert self.count(END_LOG) == (1 if call_log_started else 0)
        assert self.count(END) == 1


@pytest.fixture
def call(
    monkeypatch: pytest.MonkeyPatch,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> Call:
    return Call(monkeypatch, site, credential, trusted_credential)


async def test_a_call_that_ends_runs_our_shutdown_once_with_a_shutdown_reason(call: Call) -> None:
    await call.up()
    call.hang_up()  # the entrypoint then calls ctx.shutdown(reason="call ended")
    await call.job.finished()
    assert call.job.proc._shutdown_fut.result().reason == "call ended"
    call.assert_shut_down_once()
    assert call.count(STORE) == 1
    # One request: the shutdown sends none for a room a step has deleted.
    assert call.job.api.room.delete_room.await_count == 1


async def test_a_job_shutdown_with_no_reason_runs_our_shutdown_once(call: Call) -> None:
    await call.up()
    call.job.ctx.shutdown()  # no reason argument
    call.hang_up()
    await call.job.finished()
    assert call.job.proc._shutdown_fut.result().reason == "user requested"
    call.assert_shut_down_once()


async def test_a_lost_room_runs_our_shutdown_once_and_it_makes_the_end_writes(
    call: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The room's "disconnected" reaches the SDK's own listener. The state machine is not told and
    # the entrypoint is cancelled, so every end write here is the shutdown callback's own.
    call.job.cut_entrypoint_wait(monkeypatch, 0.05)
    await call.up()
    assert call.count(END) == 0 and call.count(END_LOG) == 0 and call.binder.settled == []
    call.job.room.lose()
    await call.job.finished()
    assert call.job.proc._shutdown_fut.result().reason == "room disconnected"
    call.assert_shut_down_once()


async def test_an_entrypoint_that_raises_after_the_shutdown_registration_runs_it_once(
    call: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The entrypoint fails after ``add_shutdown_callback`` and before the call runs. The SDK still
    # runs the registered callback, once, and our shutdown does its cleanup.
    def fail_after_registration(room: rtc.Room) -> None:
        raise RuntimeError("synthetic failure after the registration")

    monkeypatch.setattr(agent, "keep_rpc_untraced", fail_after_registration)
    call.job.start()
    await call.job.finished()
    # the call log starts only once the call is up, which the failure comes before
    call.assert_shut_down_once(
        entry_error="synthetic failure after the registration", call_log_started=False
    )


def _supervisor(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The call's supervisor, once the entrypoint has made it."""
    made: list[Any] = []

    class Supervisor(agent.CallSupervisor):  # type: ignore[name-defined, misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(agent, "CallSupervisor", Supervisor)
    return made


def _one_of_each(call: Call) -> None:
    call.assert_shut_down_once()
    assert call.count(STORE) == 1


async def test_a_planned_shutdown_of_a_live_call_is_no_lost_room(
    call: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SDK disconnects before our shutdown callbacks run."""
    made = _supervisor(monkeypatch)
    call.job.cut_entrypoint_wait(monkeypatch, 0.05)
    await call.up()
    call.job.ctx.shutdown(reason="parent process shutdown")
    await call.job.finished()
    assert made[0].machine.ctx.end_reason is None and made[0].end_reason is None
    _one_of_each(call)


@pytest.mark.parametrize("held", [False, True], ids=["lock_free", "a_step_holds_the_lock"])
async def test_a_lost_room_ends_the_call_with_one_reason(
    call: Call, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    made = _supervisor(monkeypatch)
    call.job.cut_entrypoint_wait(monkeypatch, 0.05)
    await call.up()
    sup = made[0]
    if held:
        await sup._lock.acquire()
    call.job.room.lose()
    if held:
        assert sup.end_reason == "provider_error"  # noted at once
        asyncio.get_running_loop().call_later(0.3, sup._lock.release)
    await call.job.finished()
    assert sup.machine.ctx.end_reason == "provider_error" == sup.end_reason
    _one_of_each(call)


@pytest.mark.parametrize(
    ("deletion", "requests"), [("never_answers", 3), ("answers", 1), ("fails_once", 2)]
)
@pytest.mark.parametrize("how", ["planned_restart", "our_code_crashes"])
async def test_the_records_are_written_before_the_room_is_deleted(
    call: Call, monkeypatch: pytest.MonkeyPatch, how: str, deletion: str, requests: int
) -> None:
    """A deletion that never answers holds up none of them and loses none of them. Only a
    deletion that failed is tried again."""
    monkeypatch.setattr(room_adapter, "DELETE_LIMIT_S", 1.0)
    made = _supervisor(monkeypatch)
    call.job.cut_entrypoint_wait(monkeypatch, 0.05)
    loop = asyncio.get_running_loop()
    written: list[tuple[int, int, int]] = []  # end_log, end_session, transcript at the deletion
    began: list[float] = []

    async def delete(*_args: Any, **_kwargs: Any) -> None:
        began.append(loop.time())
        written.append((call.count(END_LOG), call.count(END), call.count(STORE)))
        if deletion == "never_answers":
            await asyncio.sleep(3600)
        if deletion == "fails_once" and len(began) == 1:
            raise TimeoutError("synthetic")

    call.job.api.room.delete_room.side_effect = delete
    crash = asyncio.Event()
    if how == "our_code_crashes":

        async def fail() -> None:
            await crash.wait()
            raise RuntimeError("synthetic crash in the middle of the call")

        real = agent.CallSupervisor  # type: ignore[attr-defined]
        monkeypatch.setattr(
            real, "done", property(lambda _self: SimpleNamespace(wait=fail, set=lambda: None))
        )
    await call.up()
    assert made[0].machine.state == "ai_active"
    since = loop.time()
    if how == "planned_restart":
        call.job.ctx.shutdown(reason="parent process shutdown")
    else:
        crash.set()
    await call.job.finished()
    assert written[0] == (1, 1, 1) and began[0] - since < 0.8
    assert len(began) == requests
    error = None if how == "planned_restart" else "synthetic crash in the middle of the call"
    call.assert_shut_down_once(entry_error=error)
    assert call.count(STORE) == 1
