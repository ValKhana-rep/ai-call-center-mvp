"""Multi-call handoff (option A): one endpoint per worker process serves every active call and
routes a single-use grant to the call that owns it. Hermetic: fake site, fake rooms and minters; no
socket is opened (the listener's start and stop are replaced by recorders)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from livekit.agents import JobExecutorType, room_io

from receptionist import agent as agent_module
from receptionist import handoff_endpoint
from receptionist.config import ApiCredential, HandoffSettings
from receptionist.handoff_endpoint import (
    ROUTE_MAX_REQUESTS,
    HandoffEndpoint,
    HandoffRouter,
    acquire_handoff_endpoint,
)
from receptionist.secrets import Secret
from receptionist.session_policy import room_options
from tests.contract_fake import FakeSite
from tests.handoff_support import (
    COMPLETE,
    ROOM_NAME,
    STAFF_USER,
    Harness,
    handoff_call,
    live_mic,
    request_grant,
)
from tests.test_handoff import count, done

ROOM_B = "room-synthetic-0002"
ORIGIN = "http://127.0.0.1:5173"
JSON = "application/json"
VALIDATE = "handoff.validate"


def settings(port: int = 8787) -> HandoffSettings:
    return HandoffSettings(
        host="127.0.0.1",
        port=port,
        staff_origin=ORIGIN,
        livekit_api_key=Secret("MARKER-livekit-key"),
        livekit_api_secret=Secret("MARKER-livekit-secret-synthetic-0123456789"),
    )


def post(token: str) -> bytes:
    return json.dumps({"handoff_token": token}).encode()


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
    assert room_options().delete_room_on_close is False
    assert room_io.RoomOptions().delete_room_on_close is False
