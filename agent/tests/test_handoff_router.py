"""Multi-call handoff (option A): one endpoint per worker process serves every active call and
routes a single-use grant to the call that owns it. Hermetic: fake site, fake rooms and minters; no
socket is opened (the listener's start and stop are replaced by recorders)."""

from __future__ import annotations

import _socket
import asyncio
import contextlib
import json
import socket
import sys
import threading
import time
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest import mock

import pytest
from livekit.agents import JobExecutorType, cli, room_io

from receptionist import agent as agent_module
from receptionist import handoff_endpoint
from receptionist.config import ApiCredential, ConfigError, HandoffSettings
from receptionist.handoff import RoomGrant, WarmTickets
from receptionist.handoff_endpoint import (
    MAX_PROBES,
    ROUTE_MAX_REQUESTS,
    HandoffEndpoint,
    HandoffRouter,
    acquire_handoff_endpoint,
    hold_handoff_port,
)
from receptionist.secrets import Secret
from receptionist.session_policy import room_options
from tests.contract_fake import FakeSite
from tests.handoff_support import (
    COMPLETE,
    OTHER_STAFF,
    ROOM_NAME,
    STAFF_USER,
    UNISSUED_TOKEN,
    Harness,
    handoff_call,
    live_mic,
    release_grant,
    request_grant,
)
from tests.test_handoff import count, done

ROOM_B = "room-synthetic-0002"
ORIGIN = "http://127.0.0.1:5173"
JSON = "application/json"
VALIDATE = "handoff.validate"


def settings(port: int = 8787, staff_origins: tuple[str, ...] = (ORIGIN,)) -> HandoffSettings:
    return HandoffSettings(
        host="127.0.0.1",
        port=port,
        staff_origins=staff_origins,
        livekit_api_key=Secret("MARKER-livekit-key"),
        livekit_api_secret=Secret("MARKER-livekit-secret-synthetic-0123456789"),
    )


def post(token: str, ticket: str | None = None) -> bytes:
    body = (
        {"handoff_token": token}
        if ticket is None
        else {"handoff_token": token, "ticket_id": ticket}
    )
    return json.dumps(body).encode()


@pytest.fixture(autouse=True)
def held_ports(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[Any, socket.socket]]:
    """Ports a test holds with ``hold_handoff_port`` are released when it ends."""
    held: dict[Any, socket.socket] = {}
    monkeypatch.setattr(handoff_endpoint, "_held", held)
    yield held
    for sock in held.values():
        sock.close()


def free_port() -> int:
    """A port inside the configurable range (>= 1024) that nothing holds right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])
    assert 1024 <= port <= 65535
    return port


def can_bind(port: int) -> bool:
    """Whether a second worker could take the port now (bound as the worker itself binds it)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform != "win32":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def router_for(*harnesses: Harness) -> HandoffRouter:
    router = HandoffRouter()
    for harness in harnesses:
        router.register(harness.handoff)
    return router


async def two_calls(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> Any:
    """Two concurrent calls, each with an escalated ticket and its own staff grant."""
    async with (
        handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as a,
        handoff_call(site, credential, trusted_credential, ref=ROOM_B) as b,
    ):
        yield a, b


# --- routing and isolation ---------------------------------------------------------------------


async def test_each_grant_reaches_only_its_own_call_and_room(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with (
        handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as a,
        handoff_call(site, credential, trusted_credential, ref=ROOM_B) as b,
    ):
        token_a = await request_grant(site, await a.escalate())
        token_b = await request_grant(site, await b.escalate())
        endpoint = HandoffEndpoint(router_for(a, b), settings())
        for token in (token_b, token_a):  # the join page posts to ONE url, in any order
            reply = await endpoint.process(origin=ORIGIN, content_type=JSON, body=post(token))
            assert reply.status == 200
        assert [m["room"] for m in a.minter.minted] == [ROOM_NAME]
        assert [m["room"] for m in b.minter.minted] == [ROOM_B]


async def test_a_grant_for_one_room_never_mints_for_another(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with (
        handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as a,
        handoff_call(site, credential, trusted_credential, ref=ROOM_B) as b,
    ):
        token_a = await request_grant(site, await a.escalate())
        await b.escalate()  # B is waiting too, but holds no grant of its own
        router = router_for(b)  # only B is registered: A's grant has no owner here
        assert await router.present(token_a) is None
        assert b.minter.minted == [] and a.minter.minted == []
        # The refusal did not spend B's own presentation cap.
        token_b = await request_grant(site, await b.escalate())
        assert await router.present(token_b) is not None
        assert [m["room"] for m in b.minter.minted] == [ROOM_B]


async def test_a_join_in_one_call_leaves_the_other_call_untouched(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with (
        handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as a,
        handoff_call(site, credential, trusted_credential, ref=ROOM_B) as b,
    ):
        token_a = await request_grant(site, await a.escalate())
        await b.escalate()
        router = router_for(a, b)
        assert await router.present(token_a) is not None
        a.room.join(STAFF_USER, live_mic())
        await done(a)
        assert a.transfers == ["transferred"] and a.handoff.transferred
        # B: still a live AI call, never held, never transferred, nobody removed.
        assert b.transfers == [] and not b.handoff.transferred
        assert b.holds == [] and b.removed == [] and b.notes == []
        assert b.call.runtime.state == "active"
        assert count(site, COMPLETE) == 1


async def test_a_failed_join_keeps_the_caller_and_never_touches_the_other_call(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with (
        handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as a,
        handoff_call(site, credential, trusted_credential, ref=ROOM_B) as b,
    ):
        token_a = await request_grant(site, await a.escalate())
        await b.escalate()
        router = router_for(a, b)
        assert await router.present(token_a) is not None
        a.room.join(STAFF_USER)  # joins but never publishes audio
        await a.settle()
        assert not a.handoff.transferred and a.transfers == [] and a.holds == []
        assert a.call.runtime.state == "active"  # the AI still holds the call; the caller stays
        a.room.leave(STAFF_USER)
        await a.settle()
        assert not a.handoff.transferred and a.transfers == []
        assert b.holds == [] and b.removed == [] and b.call.runtime.state == "active"
        # Garbage or unknown tokens: constant refusal, nothing minted, nobody removed.
        assert await router.present("unknown-token") is None
        assert len(a.minter.minted) == 1 and b.minter.minted == []


async def test_concurrent_joins_in_both_calls_each_complete_their_own_handoff(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with (
        handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as a,
        handoff_call(site, credential, trusted_credential, ref=ROOM_B) as b,
    ):
        token_a = await request_grant(site, await a.escalate())
        token_b = await request_grant(site, await b.escalate())
        router = router_for(a, b)
        grants = await asyncio.gather(router.present(token_a), router.present(token_b))
        assert all(g is not None for g in grants)
        a.room.join(STAFF_USER, live_mic())
        await done(a)
        assert not b.handoff.transferred  # B's human has not joined yet
        b.room.join(STAFF_USER, live_mic())
        await done(b)
        assert a.transfers == ["transferred"] and b.transfers == ["transferred"]
        assert site.transfers == 2


async def test_only_calls_that_escalated_a_live_transfer_are_asked(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with (
        handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as a,
        handoff_call(site, credential, trusted_credential, ref=ROOM_B) as b,
    ):
        token_a = await request_grant(site, await a.escalate())
        router = router_for(b, a)  # B (nothing escalated) is first in line
        assert not b.handoff.accepting() and a.handoff.accepting()
        assert await router.present(token_a) is not None
        asked = [r for r in site.requests if r.path.endswith(VALIDATE)]
        assert len(asked) == 1  # B was skipped without a server round trip


async def test_the_router_caps_requests_per_window() -> None:
    now = [0.0]
    router = HandoffRouter(clock=lambda: now[0])
    for _ in range(ROUTE_MAX_REQUESTS):
        assert await router.present("t") is None
    assert router._admit() is None  # the window is full: refused before any call is asked
    now[0] += 61.0
    assert router._admit() == []  # a new window


async def test_a_runtime_on_another_event_loop_is_driven_on_its_own_loop(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        token = await request_grant(site, await h.escalate())
        router = router_for(h)  # registered from THIS loop

        def from_listener_thread() -> Any:  # the listener's own loop, as in the worker
            return asyncio.run(router.present(token))

        grant = await asyncio.to_thread(from_listener_thread)
        assert grant is not None and grant.identity == STAFF_USER
        assert [m["room"] for m in h.minter.minted] == [ROOM_NAME]


# --- the process's one listener ----------------------------------------------------------------


@pytest.fixture
def listener(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replace the socket work: record starts and stops; ``bind`` toggles a taken port."""
    state: dict[str, Any] = {"starts": 0, "stops": 0, "bind": True}

    async def start(self: HandoffEndpoint) -> bool:
        state["starts"] += 1
        return bool(state["bind"])

    async def aclose(self: HandoffEndpoint) -> None:
        state["stops"] += 1

    monkeypatch.setattr(HandoffEndpoint, "start", start)
    monkeypatch.setattr(HandoffEndpoint, "aclose", aclose)
    monkeypatch.setattr(handoff_endpoint, "_hosts", {})
    return state


async def test_calls_share_one_listener_that_stops_with_the_last_call(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    listener: dict[str, Any],
) -> None:
    async with (
        handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as a,
        handoff_call(site, credential, trusted_credential, ref=ROOM_B) as b,
    ):
        first, second = await asyncio.gather(
            acquire_handoff_endpoint(a.handoff, settings()),
            acquire_handoff_endpoint(b.handoff, settings()),
        )
        assert first is not None and second is not None
        assert listener["starts"] == 1  # one listener, one port, two calls
        await first.aclose()
        await first.aclose()  # idempotent
        assert listener["stops"] == 0  # the other call is still using it
        await second.aclose()
        assert listener["stops"] == 1
        third = await acquire_handoff_endpoint(a.handoff, settings())  # a later call starts anew
        assert third is not None and listener["starts"] == 2
        await third.aclose()


async def test_a_taken_port_means_no_handoff_for_the_call_but_not_a_crash(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    listener: dict[str, Any],
) -> None:
    listener["bind"] = False
    async with handoff_call(site, credential, trusted_credential) as h:
        assert await acquire_handoff_endpoint(h.handoff, settings()) is None
        assert handoff_endpoint._hosts == {}  # nothing half-registered
        listener["bind"] = True  # the port frees up: the next call can use it
        registration = await acquire_handoff_endpoint(h.handoff, settings())
        assert registration is not None
        await registration.aclose()


# --- worker wiring and the AI leaving the room -------------------------------------------------


def test_the_thread_job_executor_is_selected_only_when_the_endpoint_is_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chosen: list[Any] = []
    monkeypatch.setattr(
        agent_module.server, "update_options", lambda **kw: chosen.append(kw["job_executor_type"])
    )
    agent_module.select_job_executor({})
    agent_module.select_job_executor({"HANDOFF_ENDPOINT_ENABLED": "false"})
    assert chosen == []
    agent_module.select_job_executor({"HANDOFF_ENDPOINT_ENABLED": " TRUE "})
    assert chosen == [JobExecutorType.THREAD]


def test_closing_the_ai_session_never_deletes_the_room_the_caller_stays_in() -> None:
    """The AI leaves after a committed handoff by closing its session; if the SDK also deleted the
    room on close (``delete_room_on_close``), the caller and the staff member would be dropped."""
    assert room_options("guest-test").delete_room_on_close is False
    assert room_io.RoomOptions().delete_room_on_close is False


# --- Hydrogen follow-ups: tokens through the router and endpoint ------------------------------


async def test_replay_and_expiry_are_refused_through_the_router_and_endpoint(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(
        site, credential, trusted_credential, ref=ROOM_NAME, close_on_transfer=False
    ) as a:
        token = await request_grant(site, await a.escalate())
        endpoint = HandoffEndpoint(router_for(a), settings())
        site.now += timedelta(minutes=6)  # expired before first use
        late = await endpoint.process(origin=ORIGIN, content_type=JSON, body=post(token))
        assert late.status == 403 and late.body == b'{"result":"refused"}'
        site.now -= timedelta(minutes=6)
        assert a.minter.minted == []
        first = await endpoint.process(origin=ORIGIN, content_type=JSON, body=post(token))
        assert first.status == 200
        a.room.join(STAFF_USER, live_mic())
        await done(a)
        replay = await endpoint.process(origin=ORIGIN, content_type=JSON, body=post(token))
        assert replay.status == 403 and replay.body == b'{"result":"refused"}'
        assert len(a.minter.minted) == 1  # the replay minted nothing


class _Faulty:
    """A registered call whose runtime misbehaves, to prove the others are unaffected."""

    def __init__(self, mode: str) -> None:
        self.mode = mode

    def accepting(self, ticket_id: str | None = None) -> bool:
        return True

    async def present(self, token: str, **_: Any) -> RoomGrant | None:
        if self.mode == "raise":
            raise RuntimeError("MARKER-boom")
        await asyncio.sleep(3600)  # "stall"
        return None


def _register_fake(router: HandoffRouter, fake: Any, loop: asyncio.AbstractEventLoop) -> None:
    router._entries.append(handoff_endpoint._Entry(fake, loop))


async def test_one_calls_failure_never_blocks_the_call_that_owns_the_token(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handoff_endpoint, "PROBE_TIMEOUT", 0.3)
    async with handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as a:
        token = await request_grant(site, await a.escalate())
        router = HandoffRouter()
        loop = asyncio.get_running_loop()
        closed = asyncio.new_event_loop()
        closed.close()
        _register_fake(router, _Faulty("raise"), loop)  # its present() raises
        _register_fake(router, _Faulty("raise"), closed)  # its event loop is closed
        _register_fake(router, _Faulty("stall"), loop)  # validation stalls past the timeout
        router.register(a.handoff)  # the owner is last in line
        started = loop.time()
        grant = await router.present(token)
        assert grant is not None and [m["room"] for m in a.minter.minted] == [ROOM_NAME]
        assert loop.time() - started < 5  # the stalled call did not delay the owner's grant


async def test_a_stalled_call_times_out_without_a_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handoff_endpoint, "PROBE_TIMEOUT", 0.2)
    router = HandoffRouter()
    _register_fake(router, _Faulty("stall"), asyncio.get_running_loop())
    assert await router.present("t") is None


async def test_the_request_cap_scales_with_registered_calls_but_stays_bounded() -> None:
    now = [0.0]
    router = HandoffRouter(clock=lambda: now[0])
    loop = asyncio.get_running_loop()
    for _ in range(3):
        _register_fake(router, _Faulty("raise"), loop)
    for _ in range(3 * ROUTE_MAX_REQUESTS):
        assert router._admit() is not None
    assert router._admit() is None  # three calls: three times the base, then refused
    many = HandoffRouter(clock=lambda: now[0])
    for _ in range(50):
        _register_fake(many, _Faulty("raise"), loop)
    for _ in range(handoff_endpoint.ROUTE_MAX_CALLS * ROUTE_MAX_REQUESTS):
        assert many._admit() is not None
    assert many._admit() is None  # the anti-abuse ceiling holds however many calls register


async def test_the_endpoint_on_the_host_thread_reaches_the_runtime_on_the_call_loop(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    listener: dict[str, Any],
) -> None:
    async with handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as a:
        token = await request_grant(site, await a.escalate())
        registration = await acquire_handoff_endpoint(a.handoff, settings())
        assert registration is not None
        host = handoff_endpoint._hosts[handoff_endpoint._key(settings())]
        assert host._loop is not None
        seen: list[tuple[str, bool]] = []
        call_loop = asyncio.get_running_loop()
        real = a.handoff.present

        async def spy(t: str, **kwargs: Any) -> RoomGrant | None:
            seen.append((threading.current_thread().name, asyncio.get_running_loop() is call_loop))
            return await real(t, **kwargs)

        a.handoff.present = spy  # type: ignore[assignment]
        reply = await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(
                host._endpoint.process(origin=ORIGIN, content_type=JSON, body=post(token)),
                host._loop,
            )
        )
        assert reply.status == 200 and json.loads(reply.body)["identity"] == STAFF_USER
        assert seen == [(threading.current_thread().name, True)]  # ran on the call's own loop
        assert [m["room"] for m in a.minter.minted] == [ROOM_NAME]
        await registration.aclose()


# --- release/acquire handover race --------------------------------------------------------------


async def test_a_new_call_waits_for_the_previous_listener_to_close_before_binding(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state: dict[str, Any] = {"open": False, "starts": 0, "clash": 0}
    closing = asyncio.Event()

    async def start(self: HandoffEndpoint) -> bool:
        state["starts"] += 1
        if state["open"]:  # the old socket is still bound: EADDRINUSE
            state["clash"] += 1
            return False
        state["open"] = True
        return True

    async def aclose(self: HandoffEndpoint) -> None:
        closing.set()
        await asyncio.sleep(0.2)  # the listener takes a while to release the socket
        state["open"] = False

    monkeypatch.setattr(HandoffEndpoint, "start", start)
    monkeypatch.setattr(HandoffEndpoint, "aclose", aclose)
    monkeypatch.setattr(handoff_endpoint, "_hosts", {})
    async with (
        handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as a,
        handoff_call(site, credential, trusted_credential, ref=ROOM_B) as b,
    ):
        first = await acquire_handoff_endpoint(a.handoff, settings())
        assert first is not None
        releasing = asyncio.create_task(first.aclose())
        await closing.wait()  # the last call left; the socket is still being closed
        second = await acquire_handoff_endpoint(b.handoff, settings())
        await releasing
        assert state["clash"] == 0 and state["starts"] == 2
        assert second is not None  # the new call got its listener, never EADDRINUSE
        await second.aclose()
        assert handoff_endpoint._hosts == {}


# --- multi-process: fail loudly ----------------------------------------------------------------


def _env(port: int) -> dict[str, str]:
    return {
        "HANDOFF_ENDPOINT_ENABLED": "true",
        "HANDOFF_ENDPOINT_PORT": str(port),
        "HANDOFF_STAFF_ORIGIN": ORIGIN,
        "LIVEKIT_API_KEY": "synthetic",
        "LIVEKIT_API_SECRET": "synthetic",
    }


def test_a_worker_refuses_to_start_when_another_process_holds_the_handoff_port() -> None:
    port = free_port()  # always inside the configurable range: this test never skips
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
        holder.bind(("127.0.0.1", port))
        holder.listen()
        with pytest.raises(handoff_endpoint.HandoffPortInUse, match="another worker process"):
            agent_module.check_handoff_port(_env(port))
    agent_module.check_handoff_port(_env(port))  # the port is free again: this worker holds it
    stop_worker_listeners()
    agent_module.check_handoff_port({})  # endpoint disabled: nothing is checked
    # Enabled with invalid config: refused loudly, never a silent skip (main() exits on it).
    with pytest.raises(ConfigError, match="HANDOFF_ENDPOINT_PORT"):
        agent_module.check_handoff_port({"HANDOFF_ENDPOINT_ENABLED": "true"})


_HANDOFF_NAMES = (
    "HANDOFF_ENDPOINT_ENABLED",
    "HANDOFF_ENDPOINT_PORT",
    "HANDOFF_ENDPOINT_HOST",
    "HANDOFF_STAFF_ORIGIN",
    "HANDOFF_STAFF_ORIGINS",
    "LIVEKIT_API_KEY",
    "LIVEKIT_API_SECRET",
)


@pytest.mark.parametrize(
    ("changes", "named"),
    [
        ({"HANDOFF_STAFF_ORIGIN": None}, "HANDOFF_STAFF_ORIGIN"),
        (
            {"HANDOFF_STAFF_ORIGIN": None, "HANDOFF_STAFF_ORIGINS": "http://staff.example/desk"},
            "HANDOFF_STAFF_ORIGINS",
        ),
        ({"HANDOFF_ENDPOINT_PORT": "80"}, "HANDOFF_ENDPOINT_PORT"),
        ({"HANDOFF_ENDPOINT_HOST": "0.0.0.0"}, "HANDOFF_ENDPOINT_HOST"),  # noqa: S104 - refused
        ({"LIVEKIT_API_SECRET": None}, "LIVEKIT_API_SECRET"),
    ],
)
def test_an_enabled_endpoint_with_invalid_config_stops_the_worker_before_it_registers(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, str | None], named: str
) -> None:
    """HANDOFF_ENDPOINT_ENABLED=true with invalid handoff settings: the worker exits non-zero in
    `main()` before LiveKit registration (`cli.run_app` never runs), the message names the
    variable only, and no port is held and no listener exists."""
    registered: list[str] = []
    monkeypatch.setattr(cli, "run_app", lambda *a, **k: registered.append("run_app"))
    monkeypatch.setattr(agent_module, "install_log_redaction", lambda: None)
    monkeypatch.setattr(agent_module, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(agent_module.server, "update_options", lambda **kw: None)
    env: dict[str, str | None] = {**_env(free_port()), **changes}
    for name in _HANDOFF_NAMES:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        if value is not None:
            monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit) as exit_info:
        agent_module.main()
    assert exit_info.value.code  # a non-zero exit with a message
    assert named in str(exit_info.value.code)
    assert "synthetic" not in str(exit_info.value.code)  # no value is echoed
    assert registered == []
    assert not handoff_endpoint._held and not handoff_endpoint._hosts


# --- PR #53 fix round 1 -------------------------------------------------------------------------


@pytest.fixture
def gated_listener(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A fake listener whose start waits for ``gate`` AFTER it has bound (the window in which the
    caller can be cancelled), and whose stop is slow. ``bound`` is True while it is up."""
    state: dict[str, Any] = {
        "starts": 0,
        "stops": 0,
        "bound": False,
        "gate": threading.Event(),
        "stop_delay": 0.0,
    }

    async def start(self: HandoffEndpoint) -> bool:
        state["starts"] += 1
        state["bound"] = True
        while not state["gate"].is_set():
            await asyncio.sleep(0.005)
        return True

    async def aclose(self: HandoffEndpoint) -> None:
        state["stops"] += 1
        await asyncio.sleep(state["stop_delay"])
        state["bound"] = False

    monkeypatch.setattr(HandoffEndpoint, "start", start)
    monkeypatch.setattr(HandoffEndpoint, "aclose", aclose)
    monkeypatch.setattr(handoff_endpoint, "_hosts", {})
    return state


async def test_cancelling_one_waiting_call_never_cancels_the_listener_start_for_the_others(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    gated_listener: dict[str, Any],
) -> None:
    async with (
        contextlib.AsyncExitStack() as stack,
    ):
        a, b, c = [
            await stack.enter_async_context(
                handoff_call(site, credential, trusted_credential, ref=f"room-synthetic-{n}")
            )
            for n in range(3)
        ]
        owner = asyncio.ensure_future(acquire_handoff_endpoint(a.handoff, settings()))
        await asyncio.sleep(0.1)  # the owner is starting the listener
        cancelled = asyncio.ensure_future(acquire_handoff_endpoint(b.handoff, settings()))
        waiting = asyncio.ensure_future(acquire_handoff_endpoint(c.handoff, settings()))
        await asyncio.sleep(0.05)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        gated_listener["gate"].set()
        first, third = await asyncio.wait_for(asyncio.gather(owner, waiting), 5)
        assert first is not None and third is not None  # the cancelled waiter hurt nobody
        host = handoff_endpoint._hosts[handoff_endpoint._key(settings())]
        assert host.started.result() is True  # the shared result was published, not cancelled
        again = await acquire_handoff_endpoint(b.handoff, settings())  # still accepts calls
        assert again is not None and len(host.router) == 3
        for registration in (first, third, again):
            await registration.aclose()
        assert gated_listener["stops"] == 1 and not gated_listener["bound"]


async def test_cancelling_one_call_waiting_for_a_closing_listener_never_stops_the_others(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    gated_listener: dict[str, Any],
) -> None:
    gated_listener["gate"].set()
    gated_listener["stop_delay"] = 0.3  # the old listener takes a while to close
    async with contextlib.AsyncExitStack() as stack:
        a, b, c = [
            await stack.enter_async_context(
                handoff_call(site, credential, trusted_credential, ref=f"room-synthetic-{n}")
            )
            for n in range(3)
        ]
        first = await acquire_handoff_endpoint(a.handoff, settings())
        assert first is not None
        releasing = asyncio.ensure_future(first.aclose())
        await asyncio.sleep(0.1)  # the last call left: the socket is still closing
        cancelled = asyncio.ensure_future(acquire_handoff_endpoint(b.handoff, settings()))
        waiting = asyncio.ensure_future(acquire_handoff_endpoint(c.handoff, settings()))
        await asyncio.sleep(0.05)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        await asyncio.wait_for(releasing, 5)  # the close publishes its result without failing
        third = await asyncio.wait_for(waiting, 5)
        assert third is not None and gated_listener["starts"] == 2
        await third.aclose()


async def test_a_cancelled_first_call_never_leaves_a_bound_listener_behind(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    gated_listener: dict[str, Any],
) -> None:
    async with handoff_call(site, credential, trusted_credential) as a:
        owner = asyncio.ensure_future(acquire_handoff_endpoint(a.handoff, settings()))
        await asyncio.sleep(0.1)
        assert gated_listener["bound"]  # bound, and the result has not reached the call yet
        owner.cancel()
        await asyncio.sleep(0.05)
        gated_listener["gate"].set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(owner, 5)
        assert handoff_endpoint._hosts == {}  # the registry is settled ...
        assert gated_listener["stops"] == 1 and not gated_listener["bound"]  # ... and port freed
        gated_listener["gate"].set()
        later = await acquire_handoff_endpoint(a.handoff, settings())  # the next call binds anew
        assert later is not None
        await later.aclose()


async def test_a_cancelled_first_call_leaves_the_listener_to_the_calls_that_joined(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    gated_listener: dict[str, Any],
) -> None:
    async with (
        handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as a,
        handoff_call(site, credential, trusted_credential, ref=ROOM_B) as b,
    ):
        owner = asyncio.ensure_future(acquire_handoff_endpoint(a.handoff, settings()))
        await asyncio.sleep(0.1)
        joiner = asyncio.ensure_future(acquire_handoff_endpoint(b.handoff, settings()))
        await asyncio.sleep(0.05)
        owner.cancel()
        gated_listener["gate"].set()
        with pytest.raises(asyncio.CancelledError):
            await owner
        registration = await asyncio.wait_for(joiner, 5)
        assert registration is not None  # the waiting call got a working listener regardless
        host_count = len(handoff_endpoint._hosts[handoff_endpoint._key(settings())].router)
        assert host_count == 1
        await registration.aclose()
        assert not gated_listener["bound"]


async def test_a_call_that_ends_while_it_registers_never_leaves_an_entry_behind(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    gated_listener: dict[str, Any],
) -> None:
    async with handoff_call(site, credential, trusted_credential) as a:
        shutting_down = [False]
        pending = asyncio.ensure_future(
            acquire_handoff_endpoint(a.handoff, settings(), closed=lambda: shutting_down[0])
        )
        await asyncio.sleep(0.1)  # the first listener is still starting
        shutting_down[0] = True  # the call's shutdown ran while it was registering
        gated_listener["gate"].set()
        assert await asyncio.wait_for(pending, 5) is None
        assert handoff_endpoint._hosts == {}  # no registration, and nobody keeps the listener up
        assert gated_listener["stops"] == 1 and not gated_listener["bound"]


async def test_a_call_that_ends_while_it_waits_for_a_closing_listener_never_registers(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    gated_listener: dict[str, Any],
) -> None:
    gated_listener["gate"].set()
    gated_listener["stop_delay"] = 0.3
    async with (
        handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as a,
        handoff_call(site, credential, trusted_credential, ref=ROOM_B) as b,
    ):
        first = await acquire_handoff_endpoint(a.handoff, settings())
        assert first is not None
        releasing = asyncio.ensure_future(first.aclose())
        await asyncio.sleep(0.1)
        shutting_down = [False]
        pending = asyncio.ensure_future(
            acquire_handoff_endpoint(b.handoff, settings(), closed=lambda: shutting_down[0])
        )
        await asyncio.sleep(0.05)
        shutting_down[0] = True
        await releasing
        assert await asyncio.wait_for(pending, 5) is None
        assert handoff_endpoint._hosts == {} and not gated_listener["bound"]


def test_the_entrypoint_stops_registering_once_the_call_is_shutting_down() -> None:
    import inspect

    from receptionist import call_wiring

    source = inspect.getsource(agent_module.receptionist_session)
    assert "closed=lambda: shutdown.closing" in source
    # The flag lives on the shutdown object, which sets it before anything else runs.
    assert "self.closing = True" in inspect.getsource(call_wiring.CallShutdown.__call__)


# --- a cancelled candidate never aborts another call's valid join ---------------------------------


class _CancelledCall:
    """A registered call whose own validation is cancelled (its job ended mid-check)."""

    def accepting(self, ticket_id: str | None = None) -> bool:
        return True

    async def present(self, token: str, **_: Any) -> RoomGrant | None:
        raise asyncio.CancelledError


async def test_a_call_whose_validation_is_cancelled_never_aborts_another_calls_valid_join(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as a:
        token = await request_grant(site, await a.escalate())
        router = HandoffRouter()
        loop = asyncio.get_running_loop()
        _register_fake(router, _CancelledCall(), loop)  # settles first: it cancels at once
        router.register(a.handoff)  # the owner is slower: it validates against the server
        grant = await router.present(token)
        assert grant is not None and [m["room"] for m in a.minter.minted] == [ROOM_NAME]
        # The same through a call on ANOTHER event loop, the way the worker's calls run.
        other = HandoffRouter()
        _register_fake(other, _CancelledCall(), loop)
        other.register(a.handoff)

        def from_listener_thread() -> Any:
            return asyncio.run(other.present(token))

        assert await asyncio.to_thread(from_listener_thread) is None  # replay: refused, not aborted


async def test_a_cancelled_probe_task_is_a_failed_candidate_not_an_error(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as a:
        token = await request_grant(site, await a.escalate())
        router = HandoffRouter()
        loop = asyncio.get_running_loop()
        decoy = _Faulty("raise")
        _register_fake(router, decoy, loop)
        entry = router.register(a.handoff)
        real = HandoffRouter._probe

        async def probe(self: HandoffRouter, e: Any, *args: Any) -> RoomGrant | None:
            if e.runtime is decoy:
                raise asyncio.CancelledError  # the child task ends cancelled
            return await real(self, e, *args)

        monkeypatch.setattr(HandoffRouter, "_probe", probe)
        grant = await router.present(token)
        assert grant is not None and entry.runtime is a.handoff


async def test_cancelling_the_request_still_cancels_its_probes(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    router = HandoffRouter()
    loop = asyncio.get_running_loop()
    fake = _Faulty("stall")
    _register_fake(router, fake, loop)
    request = asyncio.ensure_future(router.present("t"))
    await asyncio.sleep(0.05)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(request, 5)
    assert all(task.done() for task in asyncio.all_tasks() if task is not asyncio.current_task())


# --- backend work is bounded per request, whatever the number of calls ----------------------------


async def _many_calls(
    stack: contextlib.AsyncExitStack,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    count: int,
) -> list[tuple[Harness, str, str]]:
    calls: list[tuple[Harness, str, str]] = []
    for n in range(count):
        h = await stack.enter_async_context(
            handoff_call(site, credential, trusted_credential, ref=f"room-synthetic-{n:04d}")
        )
        ticket = await h.escalate()
        calls.append((h, ticket, await request_grant(site, ticket)))
    return calls


def _validations(site: FakeSite) -> int:
    return len([r for r in site.requests if r.path.endswith(VALIDATE)])


async def test_a_join_asks_the_server_only_through_the_call_that_owns_the_ticket(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with contextlib.AsyncExitStack() as stack:
        calls = await _many_calls(stack, site, credential, trusted_credential, 6)
        router = HandoffRouter()
        for h, _ticket, _token in calls:
            router.register(h.handoff)
        endpoint = HandoffEndpoint(router, settings())
        for index in (5, 0, 3):  # any call, whatever its place in the registry
            h, ticket, token = calls[index]
            before = _validations(site)
            reply = await endpoint.process(
                origin=ORIGIN, content_type=JSON, body=post(token, ticket)
            )
            assert reply.status == 200
            assert _validations(site) - before == 1  # one validation, by the owning call alone
            assert [m["room"] for m in h.minter.minted] == [h.handoff._room_name]
        # No other call was asked, so none of them saw a wrong-session probe.
        assert sum(len(h.minter.minted) for h, _t, _k in calls) == 3


async def test_a_refused_presentation_costs_the_backend_at_most_one_validation(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with contextlib.AsyncExitStack() as stack:
        calls = await _many_calls(stack, site, credential, trusted_credential, 6)
        router = HandoffRouter()
        for h, _ticket, _token in calls:
            router.register(h.handoff)
        endpoint = HandoffEndpoint(router, settings())
        _h, ticket, _token = calls[2]
        before = _validations(site)
        for _ in range(5):  # a guesser who knows a waiting call's ticket
            reply = await endpoint.process(
                origin=ORIGIN, content_type=JSON, body=post(UNISSUED_TOKEN, ticket)
            )
            assert reply.status == 403
        assert _validations(site) - before == 5  # one per request, never one per waiting call
        before = _validations(site)
        for _ in range(5):  # ... and one who knows no ticket at all costs the backend nothing
            reply = await endpoint.process(
                origin=ORIGIN, content_type=JSON, body=post(UNISSUED_TOKEN, "HD-TICKET-UNKNOWN")
            )
            assert reply.status == 403
        assert _validations(site) == before


async def test_a_request_without_a_ticket_is_offered_to_a_small_constant_number_of_calls(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with contextlib.AsyncExitStack() as stack:
        calls = await _many_calls(stack, site, credential, trusted_credential, 6)
        router = HandoffRouter()
        for h, _ticket, _token in calls:
            router.register(h.handoff)
        before = _validations(site)
        assert await router.present("guess-token") is None
        assert _validations(site) - before == MAX_PROBES  # not 6: the budget caps the fan-out
        # The window still admits at most ROUTE_MAX_REQUESTS * calls requests per minute, so the
        # backend work of a minute is bounded by that times MAX_PROBES, not by the call count.


async def test_the_request_may_carry_only_a_token_and_a_ticket() -> None:
    seen: list[Any] = []

    class Spy:
        async def present(self, token: str, *, ticket_id: str | None = None) -> None:
            seen.append((token, ticket_id))

    endpoint = HandoffEndpoint(Spy(), settings())
    shapes: dict[str, dict[str, Any]] = {
        "both": {"handoff_token": UNISSUED_TOKEN, "ticket_id": "HD-1"},
        "token only": {"handoff_token": UNISSUED_TOKEN},
        "ticket not a string": {"handoff_token": UNISSUED_TOKEN, "ticket_id": 1},
        "ticket empty": {"handoff_token": UNISSUED_TOKEN, "ticket_id": ""},
        "ticket too long": {"handoff_token": UNISSUED_TOKEN, "ticket_id": "x" * 141},
        "extra field": {"handoff_token": UNISSUED_TOKEN, "ticket_id": "HD-1", "room": "r"},
        "ticket without token": {"ticket_id": "HD-1"},
    }
    for name, data in shapes.items():
        body = json.dumps(data).encode()
        reply = await endpoint.process(origin=ORIGIN, content_type=JSON, body=body)
        assert reply.status == 403 and reply.body == b'{"result":"refused"}', name
    # Only the two valid shapes (token alone, token with ticket) reach the router.
    assert seen == [(UNISSUED_TOKEN, "HD-1"), (UNISSUED_TOKEN, None)]


# --- the admission outcome is final once committed ------------------------------------------------


async def test_the_probe_timeout_never_cancels_a_call_that_has_admitted_the_staff_member(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handoff_endpoint, "PROBE_TIMEOUT", 0.3)
    async with handoff_call(
        site, credential, trusted_credential, ref=ROOM_NAME, close_on_transfer=False
    ) as a:
        ticket = await a.escalate()
        first = await request_grant(site, ticket)
        router = router_for(a)
        assert await router.present(first, ticket_id=ticket) is not None
        a.room.join(STAFF_USER)  # in the room, without audio: not completed, can be replaced
        await a.settle()
        removal_finished: list[str] = []

        async def slow_remove(identity: str) -> None:
            await asyncio.sleep(0.8)  # far beyond the probe timeout
            removal_finished.append(identity)

        a.handoff._remove = slow_remove
        release_grant(site, first)  # the server refuses a second person while it is pending
        second = await request_grant(site, ticket, OTHER_STAFF)
        grant = await router.present(second, ticket_id=ticket)  # replaces the first person
        assert grant is not None and grant.identity == OTHER_STAFF  # answered, not 403
        assert removal_finished == [STAFF_USER]  # the removal ran to its end, uncancelled
        assert a.handoff._admission is not None and a.handoff._admission.staff_user == OTHER_STAFF


async def test_a_stalled_validation_before_any_admission_still_times_out(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handoff_endpoint, "PROBE_TIMEOUT", 0.2)
    async with handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as a:
        ticket = await a.escalate()
        token = await request_grant(site, ticket)

        async def stall(*_: Any, **__: Any) -> Any:
            await asyncio.sleep(3600)

        a.handoff._trusted.call = stall  # type: ignore[method-assign]
        router = router_for(a)
        started = asyncio.get_running_loop().time()
        assert await router.present(token, ticket_id=ticket) is None
        assert asyncio.get_running_loop().time() - started < 3
        assert not a.handoff._lock.locked()  # the stalled work was cancelled, not left running


async def test_a_timeout_while_the_call_is_minting_leaves_no_admission_to_block_the_retry(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listener (its own loop) gives up while the call's loop is still inside the synchronous
    mint. The call must then not record an admission after the refusal was sent."""
    monkeypatch.setattr(handoff_endpoint, "PROBE_TIMEOUT", 0.2)
    async with handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as a:
        ticket = await a.escalate()
        token = await request_grant(site, ticket)
        endpoint = HandoffEndpoint(router_for(a), settings())
        real_mint = a.minter.mint
        release = threading.Event()
        first_mint = [True]

        def slow_mint(**kwargs: Any) -> Secret:
            if first_mint[0]:
                first_mint[0] = False
                threading.Timer(0.8, release.set).start()
                release.wait(10)  # the call's loop is blocked past the listener's timeout
            return real_mint(**kwargs)

        a.minter.mint = slow_mint  # type: ignore[method-assign]

        def from_listener_thread() -> Any:  # the listener's own loop, as in the worker
            body = post(token, ticket)
            return asyncio.run(endpoint.process(origin=ORIGIN, content_type=JSON, body=body))

        refused = await asyncio.to_thread(from_listener_thread)
        assert refused.status == 403  # the listener gave up first
        await a.settle()  # the call's loop resumes and finishes its (now abandoned) presentation
        assert a.handoff._admission is None  # ... and recorded nothing behind the refusal
        retry = await asyncio.to_thread(from_listener_thread)
        assert retry.status == 200  # the same grant is still presentable
        assert a.handoff._admission is not None and a.handoff._admission.staff_user == STAFF_USER
        again = await asyncio.to_thread(from_listener_thread)
        assert again.status == 403  # and once admitted, replay is refused as before


def test_the_listener_and_the_call_settle_an_admission_exactly_once() -> None:
    won_by_call = handoff_endpoint._Decision()
    assert won_by_call.admit() and not won_by_call.abandon()  # admitted: the listener collects
    won_by_listener = handoff_endpoint._Decision()
    assert won_by_listener.abandon() and not won_by_listener.admit()  # gave up: nothing recorded


# --- a ticket several live calls still list goes to the call of its latest escalation -----------


OLDER = ("2026-11-30 09:00:00.000000", "AIOP-90001")  # committed before the owner's escalation
NEWER = ("2026-12-02 09:00:00.000000", "AIOP-90002")  # committed after it


async def _reused_ticket(
    stack: contextlib.AsyncExitStack,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    *,
    stale: int,
    stale_is_newer: bool,
    stale_seen_last: bool = False,
    owner_registers_first: bool = False,
) -> tuple[Harness, list[Harness], str, str, HandoffRouter]:
    """``stale`` live calls that still list the owner's ticket. Frappe gives the grant to the
    session of the ticket's latest committed escalation (the owner), unless ``stale_is_newer``
    (their escalations were committed after it). The order this worker PROCESSED the responses in
    is separate: by default the owner's is processed last; ``stale_seen_last`` makes the stale
    calls' responses arrive after the owner's. The owner registers last unless
    ``owner_registers_first``."""
    others = [
        await stack.enter_async_context(
            handoff_call(site, credential, trusted_credential, ref=f"room-synthetic-{n:04d}")
        )
        for n in range(11, 11 + stale)
    ]
    owner = await stack.enter_async_context(
        handoff_call(site, credential, trusted_credential, ref=ROOM_NAME)
    )
    ticket = await owner.escalate()  # processed first: it holds the owner's server order
    token = await request_grant(site, ticket)
    owner_order = server_order_of(owner.warm, ticket)
    for n, other in enumerate(others):
        base = NEWER if stale_is_newer else OLDER
        assert isinstance(other.warm, WarmTickets)
        other.warm.add(ticket, (base[0], f"{base[1]}-{n}"))
    if not stale_seen_last:
        assert isinstance(owner.warm, WarmTickets)
        owner.warm.add(ticket, owner_order)  # the owner's response is processed last
    router = HandoffRouter()
    for h in (owner, *others) if owner_registers_first else (*others, owner):
        router.register(h.handoff)
    return owner, others, ticket, token, router


def server_order_of(warm: set[str], ticket: str) -> tuple[str, str] | None:
    assert isinstance(warm, WarmTickets)
    return warm._orders.get(ticket)


async def test_a_reused_ticket_is_validated_once_by_the_call_that_owns_the_latest_grant(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with contextlib.AsyncExitStack() as stack:
        owner, others, ticket, token, router = await _reused_ticket(
            stack, site, credential, trusted_credential, stale=4, stale_is_newer=False
        )
        assert all(h.handoff.accepting(ticket) for h in (*others, owner))  # all look eligible
        before = _validations(site)
        endpoint = HandoffEndpoint(router, settings())
        reply = await endpoint.process(origin=ORIGIN, content_type=JSON, body=post(token, ticket))
        assert reply.status == 200
        assert _validations(site) - before == 1  # no stale call was asked first
        assert [m["room"] for m in owner.minter.minted] == [ROOM_NAME]
        assert all(h.minter.minted == [] for h in others)
        assert all(h.handoff._presentations == 0 for h in others)  # no wrong-session denial


@pytest.mark.parametrize("owner_registers_first", [False, True])
async def test_the_servers_order_decides_even_when_older_escalations_are_processed_later(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    owner_registers_first: bool,
) -> None:
    """Older escalations whose responses arrive AFTER the owner's (so this worker stamped them
    last) must not rank ahead of the owner, however many there are or in what order the calls
    registered: the owner is admitted within the 3-validation cap."""
    async with contextlib.AsyncExitStack() as stack:
        owner, others, ticket, token, router = await _reused_ticket(
            stack,
            site,
            credential,
            trusted_credential,
            stale=5,
            stale_is_newer=False,
            stale_seen_last=True,
            owner_registers_first=owner_registers_first,
        )
        before = _validations(site)
        reply = await HandoffEndpoint(router, settings()).process(
            origin=ORIGIN, content_type=JSON, body=post(token, ticket)
        )
        assert reply.status == 200
        assert _validations(site) - before == 1  # the owner first, not three stale calls
        assert [m["room"] for m in owner.minter.minted] == [ROOM_NAME]
        assert all(h.minter.minted == [] and h.handoff._presentations == 0 for h in others)


async def test_a_ticket_without_a_server_order_falls_back_to_the_order_it_was_seen_in() -> None:
    warm = WarmTickets()
    warm.add("T-1")
    warm.add("T-2")
    assert warm.rank("T-2") > warm.rank("T-1")  # no server order: this worker's order
    warm.add("T-1", ("2026-12-01 10:00:00.000001", "AIOP-00001"))
    assert warm.rank("T-1") > warm.rank("T-2")  # any server order outranks none
    warm.add("T-1", ("2026-12-01 09:00:00.000000", "AIOP-00000"))  # an older response, late
    assert warm._orders["T-1"] == ("2026-12-01 10:00:00.000001", "AIOP-00001")


async def test_a_reused_ticket_whose_newest_call_refuses_falls_back_within_the_budget(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with contextlib.AsyncExitStack() as stack:
        owner, others, ticket, token, router = await _reused_ticket(
            stack, site, credential, trusted_credential, stale=1, stale_is_newer=True
        )
        before = _validations(site)
        grant = await router.present(token, ticket_id=ticket)
        assert grant is not None and [m["room"] for m in owner.minter.minted] == [ROOM_NAME]
        assert _validations(site) - before == 2  # the newer call refused, then the owner
        assert others[0].minter.minted == []


async def test_stale_calls_never_raise_the_backend_cost_of_a_request_above_the_budget(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with contextlib.AsyncExitStack() as stack:
        owner, _others, ticket, token, router = await _reused_ticket(
            stack, site, credential, trusted_credential, stale=5, stale_is_newer=True
        )
        before = _validations(site)
        assert await router.present(token, ticket_id=ticket) is None
        assert _validations(site) - before == MAX_PROBES  # bounded, and the server still decides
        assert owner.minter.minted == []


class _Ranked:
    """A registered call that holds the ticket at a given server order and either refuses at once
    or sits on an event loop that never answers."""

    def __init__(self, rank: int, mode: str = "refuse") -> None:
        self._rank = (1, "2026-12-03 00:00:00.000000", f"AIOP-{rank:05d}", 0)
        self.mode = mode
        self.asked = 0

    def escalation_rank(self, ticket_id: str) -> tuple[int, str, str, int]:
        return self._rank

    def accepting(self, ticket_id: str | None = None) -> bool:
        return True

    async def present(self, token: str, **_: Any) -> RoomGrant | None:
        self.asked += 1
        return None


@contextlib.contextmanager
def _blocked_loop(seconds: float) -> Iterator[asyncio.AbstractEventLoop]:
    """An event loop on its own thread that is busy (answers nothing) for ``seconds``."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    loop.call_soon_threadsafe(time.sleep, seconds)
    try:
        yield loop
    finally:
        # Once it is free again, let it finish the work cancelled meanwhile, then stop it.
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), loop).result()
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        loop.close()


async def test_stalled_stale_loops_never_hold_a_ticket_request_past_one_deadline(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handoff_endpoint, "PROBE_TIMEOUT", 0.6)
    monkeypatch.setattr(handoff_endpoint, "ROUTE_DEADLINE", 0.6)
    ticket = "HD-00001"
    asked_at: list[float] = []
    real_probe = HandoffRouter._probe

    async def recording(self: HandoffRouter, *args: Any, **kwargs: Any) -> RoomGrant | None:
        asked_at.append(asyncio.get_running_loop().time())
        return await real_probe(self, *args, **kwargs)

    monkeypatch.setattr(HandoffRouter, "_probe", recording)
    async with handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as owner:
        ticket = await owner.escalate()
        token = await request_grant(site, ticket)
        with contextlib.ExitStack() as blocked:
            router = HandoffRouter()
            for rank in range(10, 15):  # five newer calls whose loops are stuck
                loop = blocked.enter_context(_blocked_loop(1.5))
                _register_fake(router, _Ranked(rank), loop)
            router.register(owner.handoff)  # the owner ranks below all of them
            started = asyncio.get_running_loop().time()
            before = _validations(site)
            await router.present(token, ticket_id=ticket)  # the owner's share may or may not do
            elapsed = asyncio.get_running_loop().time() - started
        assert elapsed < 1.2  # one deadline, not one timeout per stuck loop (5 x 0.6)
        # No call was scheduled once the deadline had passed, so nothing waited past it.
        assert all(t - started < 0.6 for t in asked_at)
        assert _validations(site) - before <= MAX_PROBES


async def test_a_stuck_loop_leaves_the_owner_time_to_be_admitted(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handoff_endpoint, "PROBE_TIMEOUT", 2.0)
    monkeypatch.setattr(handoff_endpoint, "ROUTE_DEADLINE", 2.0)
    async with handoff_call(site, credential, trusted_credential, ref=ROOM_NAME) as owner:
        ticket = await owner.escalate()
        token = await request_grant(site, ticket)
        with _blocked_loop(2.5) as stuck:
            router = HandoffRouter()
            _register_fake(router, _Ranked(99), stuck)  # newer than the owner, never answers
            router.register(owner.handoff)
            started = asyncio.get_running_loop().time()
            grant = await router.present(token, ticket_id=ticket)
            elapsed = asyncio.get_running_loop().time() - started
        assert grant is not None and [m["room"] for m in owner.minter.minted] == [ROOM_NAME]
        assert elapsed < 2.0  # the stuck call used only its share of the one deadline


async def test_no_loop_is_waited_on_once_the_validation_budget_is_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handoff_endpoint, "PROBE_TIMEOUT", 2.0)
    monkeypatch.setattr(handoff_endpoint, "ROUTE_DEADLINE", 2.0)
    loop = asyncio.get_running_loop()
    router = HandoffRouter()
    refusers = [_Ranked(rank) for rank in range(20, 20 + MAX_PROBES)]
    for fake in refusers:
        _register_fake(router, fake, loop)  # newest: each takes one validation and refuses
    with _blocked_loop(1.0) as stuck:
        _register_fake(router, _Ranked(1), stuck)  # older, stuck: asked only if budget remained
        started = loop.time()
        assert await router.present("t", ticket_id="HD-00001") is None
        assert loop.time() - started < 0.5  # it never waited on the stuck loop
    assert all(f.asked == 1 for f in refusers)


# --- the port is held from startup, also while no call is active -------------------------------


def test_two_idle_workers_cannot_both_start(held_ports: dict[Any, socket.socket]) -> None:
    port = free_port()
    env = _env(port)
    agent_module.check_handoff_port(env)  # worker A: idle, no call yet
    assert not can_bind(port)  # the port is held already, not merely probed
    # Worker B is another process, which has its own `_held`: only the OS can refuse it.
    held_ports_a = dict(held_ports)
    held_ports.clear()
    with pytest.raises(handoff_endpoint.HandoffPortInUse, match="another worker process"):
        agent_module.check_handoff_port(env)
    held_ports.update(held_ports_a)


def test_one_process_cannot_hold_the_same_port_twice() -> None:
    port = free_port()
    agent_module.check_handoff_port(_env(port))
    with pytest.raises(handoff_endpoint.HandoffPortInUse):
        agent_module.check_handoff_port(_env(port))


def allow_loopback_port(monkeypatch: pytest.MonkeyPatch, port: int) -> None:
    """Let this test connect to its own held listener on 127.0.0.1:<port> and nothing else.

    The suite blocks every IP connect (conftest `_no_network`); the selector event loop (Linux)
    reaches it through `socket.connect`, the Windows proactor loop does not, so this test passed
    locally and failed in CI. Narrow exemption: any other address still hits the guard."""
    guarded = socket.socket.connect

    def connect(self: socket.socket, address: Any) -> None:
        if address == ("127.0.0.1", port):
            _socket.socket.connect(self, address)  # the C original, below the guard
        else:
            guarded(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)


async def test_the_held_port_serves_calls_and_stays_held_between_them(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handoff_endpoint, "_hosts", {})
    port = free_port()
    config = settings(port)
    hold_handoff_port(config)
    allow_loopback_port(monkeypatch, port)
    assert not can_bind(port)  # idle, before any call

    async def preflight() -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"OPTIONS /handoff/room-token HTTP/1.1\r\nHost: x\r\nConnection: close\r\n"
            b"Origin: " + ORIGIN.encode() + b"\r\nContent-Length: 0\r\n\r\n"
        )
        await writer.drain()
        reply = await asyncio.wait_for(reader.read(), 5)
        writer.close()
        return reply

    async with handoff_call(site, credential, trusted_credential) as a:
        for _ in range(2):  # a call, then the gap after the last call, then the next call
            registration = await acquire_handoff_endpoint(a.handoff, config)
            assert registration is not None
            assert (await preflight()).startswith(b"HTTP/1.1 204")  # served from the held socket
            await registration.aclose()
            assert not can_bind(port)  # idle again: the port is still ours, no worker can take it
        host = handoff_endpoint._hosts[handoff_endpoint._key(config)]
        assert len(host.router) == 0 and host._loop is not None  # the listener stayed up, empty
        await host.stop()  # test cleanup: the worker itself never stops it


# --- S1-2: the listener is always on from worker start, with zero calls ------------------------

ORIGIN_WEBSITE = "https://website.example"


def stop_worker_listeners() -> None:
    """Stops every listener a test started with :func:`handoff_endpoint.start_worker_listener`."""
    hosts = list(handoff_endpoint._hosts.values())
    handoff_endpoint._hosts.clear()
    for host in hosts:
        asyncio.run(host.stop())


def send(port: int, method: str, origin: str | None, body: bytes | None = None) -> tuple[int, str]:
    """One real HTTP request to the listener over a raw socket (the listener runs on its own
    thread, so a blocking call is fine). Returns the status and the ``Access-Control-Allow-Origin``
    echo.

    A numeric address and a raw socket, not ``urllib``: urllib resolves the host through
    ``socket.getaddrinfo``, which the hermetic suite blocks even for loopback. Each test that calls
    this takes :func:`allow_loopback_port` for its own port first."""
    payload = body or b""
    head = [
        f"{method} {handoff_endpoint.ROUTE} HTTP/1.1",
        f"Host: 127.0.0.1:{port}",
        "Connection: close",
        f"Content-Type: {JSON}",
        f"Content-Length: {len(payload)}",
    ]
    if origin is not None:
        head.append(f"Origin: {origin}")
    request = ("\r\n".join(head) + "\r\n\r\n").encode() + payload
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as conn:
        conn.settimeout(5)
        conn.connect(("127.0.0.1", port))
        conn.sendall(request)
        reply = b""
        while chunk := conn.recv(65536):
            reply += chunk
    lines = reply.partition(b"\r\n\r\n")[0].decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1])
    allow = ""
    for line in lines[1:]:
        name, _, value = line.partition(":")
        if name.strip().lower() == "access-control-allow-origin":
            allow = value.strip()
    return status, allow


def test_the_listener_starts_with_the_worker_and_serves_refusals_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = free_port()
    allow_loopback_port(monkeypatch, port)
    s = settings(port, (ORIGIN, ORIGIN_WEBSITE))
    try:
        handoff_endpoint.start_worker_listener(s)
        assert not can_bind(port)  # held and listening before any call exists
        assert len(handoff_endpoint._hosts[handoff_endpoint._key(s)].router) == 0
        assert send(port, "POST", ORIGIN, post("never-issued")) == (403, ORIGIN)
        assert send(port, "OPTIONS", ORIGIN) == (204, ORIGIN)
    finally:
        stop_worker_listeners()


def test_the_listener_stays_up_after_a_call_registers_and_leaves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = free_port()
    allow_loopback_port(monkeypatch, port)
    s = settings(port)
    try:
        handoff_endpoint.start_worker_listener(s)
        host = handoff_endpoint._hosts[handoff_endpoint._key(s)]
        asyncio.run(_register_then_leave(host))  # the call left; nothing is registered
        assert not can_bind(port)  # the worker still holds the port
        assert send(port, "POST", ORIGIN, post("never-issued")) == (403, ORIGIN)
    finally:
        stop_worker_listeners()


async def _register_then_leave(host: Any) -> None:
    """A call registers on the always-on listener, then withdraws; the listener stays up."""
    entry = host.router.register(mock.Mock())
    await host.release(entry)
    assert len(host.router) == 0 and not host.closing


def test_multi_origin_exact_match_and_unknown_origins_are_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = free_port()
    allow_loopback_port(monkeypatch, port)
    s = settings(port, (ORIGIN, ORIGIN_WEBSITE))
    try:
        handoff_endpoint.start_worker_listener(s)
        body = post("never-issued")
        assert send(port, "POST", ORIGIN, body) == (403, ORIGIN)
        assert send(port, "POST", ORIGIN_WEBSITE, body) == (403, ORIGIN_WEBSITE)
        assert send(port, "OPTIONS", ORIGIN_WEBSITE) == (204, ORIGIN_WEBSITE)
        for origin in (None, "https://evil.example", "https://website.example.evil", "*", "null"):
            status, echoed = send(port, "POST", origin, body)
            assert (status, echoed) == (403, "")
            assert send(port, "OPTIONS", origin) == (403, "")
    finally:
        stop_worker_listeners()


def test_the_listener_is_not_started_unless_the_endpoint_is_enabled() -> None:
    try:
        agent_module.check_handoff_port({"HANDOFF_STAFF_ORIGINS": ORIGIN})  # flag absent
        agent_module.check_handoff_port({"HANDOFF_ENDPOINT_ENABLED": "false"})
        assert not handoff_endpoint._hosts
        assert not handoff_endpoint._held
    finally:
        stop_worker_listeners()
