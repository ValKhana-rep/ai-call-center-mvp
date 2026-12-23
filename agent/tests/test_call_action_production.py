"""S1-4c PR D, fix round 1: the call-action route with the production wiring.

These tests compose the real pieces: the supervisor (fake ports, fake clock), the real
``HandoffRuntime`` driven through the handoff harness (a real validated grant, a real completion,
a fake room), the real router and the real entrypoint helpers. Nothing opens a socket. Keys are made
at run time; no secret literal is committed.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import secrets
from pathlib import Path
from typing import Any, cast
from unittest import mock

import pytest
from livekit import rtc

from receptionist import agent
from receptionist import call_contract as cc
from receptionist import hold_capability as hc
from receptionist.call_state import CallStateSettings, Event
from receptionist.handoff_endpoint import CALL_ACTION_BODY_MAX, HandoffEndpoint, HandoffRouter
from receptionist.supervisor import CallSupervisor
from tests.handoff_support import STAFF_USER, handoff_call, live_mic
from tests.test_call_action_route import (
    WALL,
    _mint,
    _raw_key,
    _register,
    _settings,
    _transferred_call,
)
from tests.test_handoff import done, ready
from tests.test_supervisor import CALL_KEY, GUEST, FakePorts, settle

SECOND = 1_000
ACTIONS = ("hold", "resume", "return_to_ai", "hang_up")
AGENT_SOURCE = Path(agent.__file__).read_text(encoding="utf-8")


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


async def _supervisor_transferred_for(staff: str) -> tuple[CallSupervisor, FakePorts, list[float]]:
    """A real supervisor, admitted for ``staff`` and transferred (the supervisor's own steps)."""
    ports = FakePorts()
    clock = [float(WALL)]
    sup = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({}),
        wall_clock=lambda: clock[0],
    )
    ports.now = 1 * SECOND
    await sup.submit(Event(cc.EVENT_CALL_CONNECTED, 1 * SECOND, sid="g1"))
    ports.now = 10 * SECOND
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 10 * SECOND, live=True, recipients=2))
    ports.now = 13 * SECOND
    await sup.submit(Event(cc.EVENT_AI_LINE_DONE, 13 * SECOND))
    ports.now = 20 * SECOND
    await sup.staff_token_request(staff)
    await sup.staff_joined(staff, "s1")
    await settle()
    ports.now = 22 * SECOND
    await sup.submit(Event(cc.EVENT_ADMISSION_COMPLETED, 22 * SECOND))
    assert sup.machine.state == cc.STATE_TRANSFERRED
    return sup, ports, clock


# --- B1: a shutdown that did not go through `ended` ---------------------------------------------


@pytest.mark.parametrize("action", ACTIONS)
async def test_b1_after_a_shutdown_every_new_action_is_409_call_ended_and_starts_nothing(
    action: str,
) -> None:
    call = await _transferred_call()
    await call.sup.aclose()  # the shutdown: the call is transferred, not ended
    assert call.sup.machine.state == cc.STATE_TRANSFERRED
    token = call.token(action=action, epoch=call.epoch())
    assert await call.cap(token) == (409, "call_ended")
    assert "start" not in call.ports.log
    assert call.sup.machine.state == cc.STATE_TRANSFERRED
    assert call.sup.ai_session is None


@pytest.mark.parametrize("action", ACTIONS)
async def test_b1_an_action_queued_when_the_shutdown_lands_is_refused_and_starts_nothing(
    action: str,
) -> None:
    call = await _transferred_call()
    token = call.token(action=action, epoch=call.epoch())
    async with call.sup._lock:  # the action waits behind a serial step
        waiting = asyncio.ensure_future(call.cap(token))
        await settle()
        assert not waiting.done()
        await call.sup.aclose()  # the shutdown lands while it waits
    assert await waiting == (409, "call_ended")
    assert "start" not in call.ports.log
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


async def test_b1_after_a_shutdown_no_input_arms_a_timer_or_changes_the_call() -> None:
    call = await _transferred_call()
    await call.sup.aclose()
    late = call.sup.event(cc.EVENT_STAFF_DISCONNECTED, sid="s1", reason="x")
    assert await call.sup.submit(late) is None
    assert await call.sup.submit(None) is None
    assert call.sup._timer is None
    assert call.sup.machine.state == cc.STATE_TRANSFERRED
    assert call.sup.revocation_instant == WALL  # the shutdown records the revocation instant


# --- B2: the worker's own room connection ---------------------------------------------------------


@pytest.mark.parametrize(
    "state",
    [rtc.ConnectionState.CONN_RECONNECTING, rtc.ConnectionState.CONN_DISCONNECTED],
)
async def test_b2_a_staff_action_is_403_at_arrival_while_the_room_connection_is_down(
    site: Any, credential: Any, trusted_credential: Any, state: Any
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        await done(h)
        sup, _ports, clock = await _supervisor_transferred_for(STAFF_USER)
        admission = h.handoff.capability_admission()
        assert admission is not None and admission.staff_identity == STAFF_USER
        raw = _raw_key()
        call_token = _mint(
            raw,
            WALL,
            sub=STAFF_USER,
            session=admission.session_id,
            ticket=admission.ticket,
            claim_gen=admission.generation,
            epoch=sup.machine.ctx.epoch,
            action="hold",
        )
        # The participant list is only a cache while the worker's own connection is down.
        cast(Any, h.room).connection_state = state
        result = await sup.capability_token(
            call_token,
            key=hc.key_from_bytes(raw),
            now=clock[0],
            live_of=h.handoff.capability_admission,
        )
        assert result == (403, "capability_mismatch")
        assert sup.machine.state == cc.STATE_TRANSFERRED


@pytest.mark.parametrize(
    "state",
    [rtc.ConnectionState.CONN_RECONNECTING, rtc.ConnectionState.CONN_DISCONNECTED],
)
async def test_b2_a_queued_staff_action_is_403_at_consume_when_the_connection_drops(
    site: Any, credential: Any, trusted_credential: Any, state: Any
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        await done(h)
        sup, _ports, clock = await _supervisor_transferred_for(STAFF_USER)
        admission = h.handoff.capability_admission()
        assert admission is not None
        raw = _raw_key()
        call_token = _mint(
            raw,
            WALL,
            sub=STAFF_USER,
            session=admission.session_id,
            ticket=admission.ticket,
            claim_gen=admission.generation,
            epoch=sup.machine.ctx.epoch,
            action="hold",
        )
        key = hc.key_from_bytes(raw)
        async with sup._lock:  # the connection is fine at arrival; it drops while queued
            waiting = asyncio.ensure_future(
                sup.capability_token(
                    call_token, key=key, now=clock[0], live_of=h.handoff.capability_admission
                )
            )
            await settle()
            cast(Any, h.room).connection_state = state  # the worker's own connection
        assert await waiting == (403, "capability_mismatch")
        assert sup.machine.state == cc.STATE_TRANSFERRED


# --- P1: the production wiring, one mutation at a time -----------------------------------------


async def test_p1_the_completed_admission_is_kept_after_the_transfer(
    site: Any, credential: Any, trusted_credential: Any
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        await done(h)
        assert h.handoff.transferred
        admission = h.handoff.capability_admission()
        assert admission is not None and admission.staff_user == STAFF_USER
        assert admission.staff_identity == STAFF_USER and admission.generation


async def test_p1_reopen_drops_the_completed_admission(
    site: Any, credential: Any, trusted_credential: Any
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        await done(h)
        h.handoff.reopen()
        assert h.handoff.capability_admission() is None


async def test_p1_a_staff_member_who_left_the_room_is_not_present(
    site: Any, credential: Any, trusted_credential: Any
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        await done(h)
        h.room.leave(STAFF_USER)
        admission = h.handoff.capability_admission()
        assert admission is not None and admission.staff_identity is None


async def test_p1_a_new_admitted_staff_member_revokes_the_previous_one() -> None:
    ports = FakePorts()
    clock = [float(WALL)]
    sup = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping({}),
        wall_clock=lambda: clock[0],
    )
    ports.now = 1 * SECOND
    await sup.submit(Event(cc.EVENT_CALL_CONNECTED, 1 * SECOND, sid="g1"))
    ports.now = 10 * SECOND
    await sup.submit(Event(cc.EVENT_AI_ESCALATE, 10 * SECOND, live=True, recipients=2))
    ports.now = 13 * SECOND
    await sup.submit(Event(cc.EVENT_AI_LINE_DONE, 13 * SECOND))
    # the previously admitted person is another one; the next A01 for STAFF_USER replaces them
    sup._admitted = (sup.machine.ctx.escalations, "previous-staff@example.test")
    result = await sup.staff_token_request(STAFF_USER)
    assert getattr(result, "row_id", None) == "A01"
    assert sup.revocation_instant == WALL


async def test_p1_leaving_staff_hold_by_return_to_ai_revokes() -> None:
    call = await _transferred_call()
    epoch = call.epoch()
    assert await call.cap(call.token(epoch=epoch)) == (200, None)
    assert call.sup.machine.state == "staff_hold"
    assert call.sup.revocation_instant is None  # the hold keeps the admission
    call.clock[0] = float(WALL + 1)
    token = call.token(action="return_to_ai", epoch=call.epoch(), iat=WALL + 1)
    assert await call.cap(token) == (200, None)
    assert call.sup.revocation_instant == WALL + 1


async def test_p1_a_timer_that_fell_due_is_applied_before_a_queued_action() -> None:
    call = await _transferred_call(staff_hold_soft_ms=2_000, staff_hold_hard_max_ms=5_000)
    assert await call.cap(call.token(epoch=call.epoch())) == (200, None)  # staff_hold, timers
    call.ports.now = 60 * SECOND  # the hold's hard limit has fallen due
    call.clock[0] = float(WALL + 60)
    result = await call.cap(call.token(action="resume", epoch=call.epoch(), iat=WALL + 60))
    assert result != (200, None)  # the timer moved the call on first; resume no longer applies
    assert call.sup.machine.state != "staff_hold"


async def test_p1_a_capability_that_transitions_re_arms_the_next_timer() -> None:
    call = await _transferred_call(staff_hold_soft_ms=2_000, staff_hold_hard_max_ms=5_000)
    # the setup armed the call's maximum-duration timer; the hold must replace it with the hold's
    assert await call.cap(call.token(epoch=call.epoch())) == (200, None)
    nxt = call.sup.machine.next_deadline()
    assert nxt is not None and call.sup._timer is not None
    expected = asyncio.get_running_loop().time() + (nxt[0] - call.ports.now) / 1000
    assert abs(call.sup._timer.when() - expected) < 0.05  # the armed timer is the next deadline


def test_p1_the_entrypoint_registers_the_route_with_the_call_room_and_its_capability() -> None:
    tree = ast.parse(AGENT_SOURCE)
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "acquire_handoff_endpoint"
    ]
    assert len(calls) == 1
    keywords = {kw.arg: ast.unparse(kw.value) for kw in calls[0].keywords}
    assert keywords.get("room") == "binding.call_key"
    assert keywords.get("capability") == "call_action"
    action = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "call_action"
    )
    assert "supervisor.capability_token" in ast.unparse(action)
    assert "handoff.capability_admission" in ast.unparse(action)


def test_p1_the_worker_start_loads_the_capability_key_into_the_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _raw_key()
    path = tmp_path / "call-action.key"
    path.write_bytes(raw)
    path.chmod(0o600)
    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        agent,
        "start_worker_listener",
        lambda settings, guest=None: captured.setdefault("s", settings),
    )
    env = {
        "HANDOFF_ENDPOINT_ENABLED": "true",
        "HANDOFF_ENDPOINT_PORT": "8787",
        "HANDOFF_STAFF_ORIGIN": "https://desk.invalid",
        "LIVEKIT_API_KEY": "livekit-" + secrets.token_hex(4),
        "LIVEKIT_API_SECRET": secrets.token_urlsafe(24),
        "ACC_CALL_ACTION_ORIGIN": "https://desk.invalid",
        "ACC_CALL_ACTION_KEY_FILE": str(path),
        "ACC_CALL_ADMISSION_KEY": _b64url(secrets.token_bytes(32)),
    }
    agent.check_handoff_port(env)
    settings = captured["s"]
    assert settings.call_action_origin == "https://desk.invalid"
    assert settings.call_action_key is not None
    assert settings.call_action_key.reveal().encode("latin-1") == raw


def test_p1_the_listener_application_raises_its_body_limit_for_the_route() -> None:
    app = HandoffEndpoint(HandoffRouter(), _settings()).app()
    assert app._client_max_size == CALL_ACTION_BODY_MAX


async def test_p1_a_step_that_outlives_the_timeout_is_not_applied_and_the_token_is_spent() -> None:
    """There is no firm bound on a step's time before its commit (round 3, item 2b). A step that
    is still queued when the route's wait ends finds its claim abandoned: the route's 503 means
    not applied, the audit names no hold, and the same token is then refused as replayed."""
    call = await _transferred_call()
    router = HandoffRouter()
    _register(router, call)
    token = call.token(epoch=call.epoch())
    holds_before = call.ports.audits.count("hold.started")
    async with call.sup._lock:  # the call's step is blocked past the route's wait
        late = await router.call_action(token, now=float(WALL), key=call.key, timeout=0.05)
    assert late == (503, "unavailable")
    await settle()  # the blocked step runs now and finds its claim abandoned
    assert await router.call_action(token, now=float(WALL), key=call.key, timeout=5) == (
        409,
        "capability_replayed",
    )
    assert call.ports.audits.count("hold.started") == holds_before  # not applied
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


def test_the_route_class_uses_no_frappe_or_trusted_client() -> None:
    """Static part of the no-Frappe rule: no name in the route's code is a Frappe client."""
    tree = ast.parse((Path(agent.__file__).parent / "handoff_endpoint.py").read_text("utf-8"))
    route = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "CallActionEndpoint"
    )
    names = {node.id for node in ast.walk(route) if isinstance(node, ast.Name)}
    names |= {node.attr for node in ast.walk(route) if isinstance(node, ast.Attribute)}
    assert not [name for name in names if "frappe" in name.lower() or "trusted" in name.lower()]


async def test_cap_route_makes_no_frappe_call(
    site: Any, credential: Any, trusted_credential: Any
) -> None:
    """The route makes no Frappe call (desk-methods.md, the issuance is unkeyed): the fake site
    records no request while a capability is verified and applied."""
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        await done(h)
        before = len(site.requests)
        sup, _ports, clock = await _supervisor_transferred_for(STAFF_USER)
        admission = h.handoff.capability_admission()
        assert admission is not None
        raw = _raw_key()
        call_token = _mint(
            raw,
            WALL,
            sub=STAFF_USER,
            session=admission.session_id,
            ticket=admission.ticket,
            claim_gen=admission.generation,
            epoch=sup.machine.ctx.epoch,
            action="hold",
        )
        result = await sup.capability_token(
            call_token,
            key=hc.key_from_bytes(raw),
            now=clock[0],
            live_of=h.handoff.capability_admission,
        )
        assert result == (200, None)
        assert len(site.requests) == before


async def test_p_c_a_shutdown_during_the_timer_advance_refuses_a_skewed_queued_token() -> None:
    """The shutdown lands while the queued step waits in the timer advance. A token whose iat is
    ahead of the clock by skew (within the leeway) is not yet revoked by the shutdown's second, so
    only the check after the advance refuses it."""
    call = await _transferred_call()
    token = call.token(epoch=call.epoch(), iat=WALL + 3)
    advanced: list[int] = []

    async def advance_then_shut(now_ms: int) -> None:
        advanced.append(now_ms)
        await call.sup.aclose()  # the shutdown lands during the advance

    with mock.patch.object(call.sup, "_advance_timers", advance_then_shut):
        result = await call.cap(token)
    assert advanced  # the advance ran while the step held the lock
    assert result == (409, "call_ended")
    assert "start" not in call.ports.log
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


async def test_p_d_a_closed_call_never_starts_a_recovery_session() -> None:
    """The guard before ai.session_start: a closed call starts no session (the mutation `if True`
    makes this fail: the start and the grant revocation are then recorded)."""
    call = await _transferred_call()
    await call.sup.aclose()
    await call.sup._run_effect("ai.session_start")
    await settle()
    assert "start" not in call.ports.log
    assert "revoke" not in call.ports.log
