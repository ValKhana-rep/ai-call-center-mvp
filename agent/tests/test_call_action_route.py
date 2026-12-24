"""S1-4c PR D: the worker's staff call-action route (``POST /handoff/call-action``).

The route verifies a one-use HS256 capability (hold-capability.md sections 3-5) and queues it into
the call's supervisor. These tests drive the real verifier, the real supervisor (with fake ports and
a fake clock), the real router and the real endpoint logic. Nothing opens a socket. Every key is
generated at run time: no secret literal is committed (gitleaks scans every commit).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import secrets
import zlib
from collections.abc import Callable, Mapping
from typing import Any
from unittest import mock

import jwt
import pytest
from aiohttp.streams import StreamReader
from aiohttp.test_utils import make_mocked_request

from receptionist import call_contract as cc
from receptionist import handoff_endpoint
from receptionist import hold_capability as hc
from receptionist.call_state import CallStateSettings
from receptionist.config import ConfigError, HandoffSettings, load_handoff_settings
from receptionist.handoff_endpoint import (
    CALL_ACTION_BODY_MAX,
    CALL_ACTION_ROUTE,
    REFUSED_BODY,
    CallActionEndpoint,
    HandoffEndpoint,
    HandoffRouter,
)
from receptionist.secrets import Secret
from receptionist.supervisor import UNAVAILABLE, CallSupervisor, StepClaim
from tests.test_supervisor import CALL_KEY, GUEST, STAFF, FakePorts, _transferred, settle

WALL = 1_000_000  # the wall clock of the tests, in whole seconds
STAFF_HOLD = "staff_hold"  # the call state after a hold (the supervisor's own name for it)
OTHER_ROOM = "acc-call-00000000000000000000000000"
ROOM_B = "acc-call-11111111111111111111111111"
OTHER_STAFF = "staff-2"
SESSION = "AI-SESSION-0001"
TICKET = "TICKET-0001"
GRANT = "GRANT-0001"
DESK_ORIGIN = "https://desk.invalid"
WEBSITE_ORIGIN = "https://website.invalid"
AUDIENCE = "acc-receptionist-call-action"
ISSUER = "acc-frappe"
JSON = "application/json"
NO_STORE = "no-store"


def _raw_key() -> bytes:
    """A capability key made at run time (never a literal)."""
    return secrets.token_urlsafe(32).encode()


def _random_bytes(count: int) -> bytes:
    """Random key bytes with no ASCII whitespace at either end: the capability key is normalised
    (stripped) as the issuer strips it, so such an edge would make the key a different one."""
    while True:
        raw = secrets.token_bytes(count)
        if raw.strip() == raw:
            return raw


def _mint(
    raw: bytes,
    iat: int = WALL,
    *,
    room: str = CALL_KEY,
    sub: str = STAFF,
    identity: str | None = None,
    action: str = "hold",
    epoch: int = 1,
    jti: str | None = None,
    exp: int | None = None,
    nbf: int | None = None,
    claim_gen: str = GRANT,
    session: str = SESSION,
    ticket: str = TICKET,
    alg: str = "HS256",
    kid: str = "hold-1",
    aud: str = AUDIENCE,
    iss: str = ISSUER,
    drop: tuple[str, ...] = (),
) -> str:
    payload: dict[str, Any] = {
        "iss": iss,
        "aud": aud,
        "iat": iat,
        "nbf": iat if nbf is None else nbf,
        "exp": iat + 60 if exp is None else exp,
        "jti": jti or secrets.token_urlsafe(16),
        "kid": kid,
        "sub": sub,
        "ticket": ticket,
        "session": session,
        "call_key": room,
        "room": room,
        "identity": sub if identity is None else identity,
        "claim_gen": claim_gen,
        "action": action,
        "epoch": epoch,
    }
    for name in drop:
        payload.pop(name)
    return jwt.encode(payload, raw, algorithm=alg, headers={"typ": "JWT", "kid": kid})


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _forged(header: Mapping[str, str], payload: Mapping[str, Any], signature: str) -> str:
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    return f"{_b64(json.dumps(header).encode())}.{body}.{signature}"


def _live_admission(
    state: dict[str, Any],
) -> Callable[[], hc.CapabilityAdmission | None]:
    """The worker's live admission, as the handoff runtime reports it (a test double)."""

    def live() -> hc.CapabilityAdmission | None:
        if state.get("none"):
            return None
        return hc.CapabilityAdmission(
            session_id=SESSION,
            ticket=TICKET,
            staff_user=STAFF,
            staff_identity=STAFF if state["connected"] else None,
            generation=GRANT,
        )

    return live


class _Call:
    """One real call: a supervisor on fake ports, admitted and transferred, with a wall clock."""

    def __init__(self, sup: CallSupervisor, ports: FakePorts, clock: list[float]) -> None:
        self.sup = sup
        self.ports = ports
        self.clock = clock
        self.live_state: dict[str, Any] = {"connected": True}
        self.live = _live_admission(self.live_state)
        self.raw = _raw_key()
        self.key = hc.key_from_bytes(self.raw)

    async def cap(self, token: str, now: float | None = None) -> tuple[int, str | None]:
        return await self.sup.capability_token(
            token, key=self.key, now=self.clock[0] if now is None else now, live_of=self.live
        )

    def token(self, **kwargs: Any) -> str:
        return _mint(self.raw, **kwargs)

    def epoch(self) -> int:
        return self.sup.machine.ctx.epoch


async def _transferred_call(**settings: int) -> _Call:
    ports = FakePorts()
    clock = [float(WALL)]
    sup = CallSupervisor(
        ports,
        call_key=CALL_KEY,
        guest_identity=GUEST,
        settings=CallStateSettings.from_mapping(settings),
        wall_clock=lambda: clock[0],
    )
    await _transferred(sup, ports)
    return _Call(sup, ports, clock)


# --- the verifier helpers (pure) ---------------------------------------------------------------


def test_the_verified_room_is_the_signed_room_and_needs_a_valid_signature() -> None:
    raw = _raw_key()
    key = hc.key_from_bytes(raw)
    assert hc.verified_room(_mint(raw, room=OTHER_ROOM), key) == OTHER_ROOM
    with pytest.raises(hc.CapabilityRefused) as wrong:
        hc.verified_room(_mint(_raw_key()), key)  # another key: bad signature
    assert wrong.value.reason == "bad_signature"


def test_the_verified_room_with_a_time_checks_the_token_before_any_routing() -> None:
    raw = _raw_key()
    key = hc.key_from_bytes(raw)
    expired = _mint(raw, WALL - 70, exp=WALL - 10)
    with pytest.raises(hc.CapabilityRefused) as refused:
        hc.verified_room(expired, key, now=float(WALL))
    assert refused.value.reason == "expired"


def test_the_key_file_is_read_once_and_refused_when_short_or_equal_to_another_secret(
    tmp_path: Any,
) -> None:
    raw = _raw_key()
    path = tmp_path / "call-action.key"
    path.write_bytes(raw + b"\n")  # a trailing newline is part of the file, as the issuer reads it
    path.chmod(0o600)
    loaded = hc.read_call_action_key(str(path), forbidden=())
    assert loaded.reveal().encode("latin-1") == raw

    short = tmp_path / "short.key"
    short.write_bytes(_raw_key()[:16])
    short.chmod(0o600)
    with pytest.raises(hc.CapabilityRefused) as too_short:
        hc.read_call_action_key(str(short), forbidden=())
    assert too_short.value.reason == "key_unavailable"

    for same in (raw, _raw_key()):  # the admission key text, then the LiveKit secret
        path.write_bytes(same)
        path.chmod(0o600)
        with pytest.raises(hc.CapabilityRefused) as equal:
            hc.read_call_action_key(str(path), forbidden=(same,))
        assert equal.value.reason == "key_unavailable"

    with pytest.raises(hc.CapabilityRefused) as unreadable:
        hc.read_call_action_key(str(tmp_path / "missing.key"), forbidden=())
    assert unreadable.value.reason == "key_unavailable"


def test_the_jti_store_is_one_use_and_keeps_its_entry_until_exp_plus_retention() -> None:
    now = [100.0]
    store = hc.MemoryJtiStore(clock=lambda: now[0])
    assert store.reserve("jti-a", 110.0) is True
    assert store.reserve("jti-a", 110.0) is False
    assert store.mark_consumed("jti-a") is True
    assert store.mark_consumed("jti-a") is False
    now[0] = 110.0 + hc.JTI_RETENTION_S - 1
    assert store.reserve("jti-a", 110.0) is False
    now[0] = 110.0 + hc.JTI_RETENTION_S + 1
    assert store.reserve("jti-a", 110.0) is True  # purged after exp + 10 s


# --- the supervisor: checks, order, codes ---------------------------------------------------------


async def test_h1_a_hold_in_transferred_is_200_then_the_same_token_is_replayed() -> None:
    call = await _transferred_call()
    token = call.token(epoch=call.epoch())
    assert await call.cap(token) == (200, None)
    assert call.sup.machine.state == STAFF_HOLD
    assert await call.cap(token) == (409, "capability_replayed")
    assert call.sup.machine.state == STAFF_HOLD


async def test_h3_h5_bad_tokens_are_401_and_change_nothing() -> None:
    call = await _transferred_call()
    raw = call.raw
    epoch = call.epoch()
    header = {"alg": "RS256", "typ": "JWT", "kid": "hold-1"}
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": WALL,
        "nbf": WALL,
        "exp": WALL + 60,
        "jti": "forged-one",
        "kid": "hold-1",
        "sub": STAFF,
        "ticket": TICKET,
        "session": SESSION,
        "call_key": CALL_KEY,
        "room": CALL_KEY,
        "identity": STAFF,
        "claim_gen": GRANT,
        "action": "hold",
        "epoch": epoch,
    }
    cases = [
        _mint(raw, epoch=epoch, alg="HS512"),
        _mint(raw, epoch=epoch, aud="wrong-audience"),
        _mint(raw, epoch=epoch, iss="wrong-issuer"),
        _mint(raw, epoch=epoch, drop=("epoch",)),
        _mint(raw, epoch=epoch, kid="hold-9"),
        _forged({"alg": "none", "typ": "JWT"}, claims, ""),
        _forged(header, claims, _b64(b"not-a-signature")),
    ]
    for token in cases:
        assert await call.cap(token) == (401, "invalid_capability")
    assert call.sup.machine.state == cc.STATE_TRANSFERRED
    assert "capability.refused" not in call.ports.audits


async def test_h4_expired_by_more_than_the_leeway_or_not_yet_valid_is_401() -> None:
    call = await _transferred_call()
    epoch = call.epoch()
    expired = call.token(iat=WALL - 66, exp=WALL - 6, epoch=epoch)
    early = call.token(iat=WALL + 6, nbf=WALL + 6, epoch=epoch)
    assert await call.cap(expired) == (401, "invalid_capability")
    assert await call.cap(early) == (401, "invalid_capability")
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


async def test_h6_another_calls_room_is_403_and_changes_nothing() -> None:
    call = await _transferred_call()
    token = call.token(room=OTHER_ROOM, epoch=call.epoch())
    assert await call.cap(token) == (403, "capability_mismatch")
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


async def test_h7_another_staff_member_or_another_grant_is_403() -> None:
    call = await _transferred_call()
    epoch = call.epoch()
    other_staff = call.token(sub=OTHER_STAFF, identity=OTHER_STAFF, epoch=epoch)
    other_grant = call.token(claim_gen="GRANT-0002", epoch=epoch)
    assert await call.cap(other_staff) == (403, "capability_mismatch")
    assert await call.cap(other_grant) == (403, "capability_mismatch")
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


async def test_h7_no_admission_or_a_disconnected_staff_member_is_403() -> None:
    call = await _transferred_call()
    call.live_state["none"] = True
    assert await call.cap(call.token(epoch=call.epoch())) == (403, "capability_mismatch")
    call.live_state["none"] = False
    call.live_state["connected"] = False  # the admitted staff member is not connected
    assert await call.cap(call.token(epoch=call.epoch())) == (403, "capability_mismatch")
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


async def test_h8_h19_a_token_issued_at_the_revocation_instant_is_refused() -> None:
    call = await _transferred_call()
    call.clock[0] = float(WALL)
    # a return to the AI leaves the admitted state: the instant is this second
    assert await call.cap(call.token(action="return_to_ai", epoch=call.epoch())) == (200, None)
    assert call.sup.revocation_instant == WALL
    tie = call.token(action="hold", epoch=call.epoch(), iat=WALL)
    assert await call.cap(tie) == (403, "capability_mismatch")
    later = call.token(action="hold", epoch=call.epoch(), iat=WALL + 1)
    # past the instant the table decides
    assert await call.cap(later) == (409, "action_not_allowed")
    # the return to the AI starts its recovery session after the answer: ai_active once it runs
    assert call.sup.machine.state == "ai_active"


async def test_h9_a_stale_epoch_is_409_and_changes_nothing() -> None:
    call = await _transferred_call()
    assert call.epoch() != 1
    assert await call.cap(call.token(epoch=1)) == (409, "stale_epoch")
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


async def test_h10_resume_in_transferred_is_409_action_not_allowed() -> None:
    call = await _transferred_call()
    token = call.token(action="resume", epoch=call.epoch())
    assert await call.cap(token) == (409, "action_not_allowed")
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


async def test_h11_a_hold_with_no_window_left_is_409_hold_window_exhausted() -> None:
    # The window is connected_at + max_call_ms - recovery_reserve_ms; it is spent at 91.5 s here,
    # and the call's own maximum (101 s) has not yet passed.
    call = await _transferred_call(max_call_ms=100_000, recovery_reserve_ms=10_000)
    call.ports.now = 91_500
    assert await call.cap(call.token(epoch=call.epoch())) == (409, "hold_window_exhausted")
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


async def test_h12_any_action_after_the_end_is_409_call_ended_even_when_expired() -> None:
    call = await _transferred_call()
    epoch = call.epoch()
    assert await call.cap(call.token(action="hang_up", epoch=epoch)) == (200, None)
    assert call.sup.machine.state == cc.TERMINAL_STATE
    assert call.sup.revocation_instant is not None
    assert await call.cap(call.token(epoch=epoch)) == (409, "call_ended")
    expired = call.token(iat=WALL - 70, exp=WALL - 10, epoch=epoch)
    assert await call.cap(expired) == (409, "call_ended")


async def test_h17_a_resume_right_after_a_hold_cancels_the_floor_check() -> None:
    call = await _transferred_call()
    epoch = call.epoch()
    assert await call.cap(call.token(epoch=epoch)) == (200, None)
    assert await call.cap(call.token(action="resume", epoch=call.epoch(), iat=WALL + 1)) == (
        200,
        None,
    )
    assert call.sup.machine.state == cc.STATE_TRANSFERRED
    assert call.sup.machine.ctx.verify == "none"


# --- queued inputs: the consume-time recheck under the supervisor lock ----------------------------


async def test_h15_a_revocation_while_queued_is_403_and_the_action_does_not_run() -> None:
    call = await _transferred_call()
    token = call.token(epoch=call.epoch())
    async with call.sup._lock:  # a serial step is in progress: the input queues behind it
        waiting = asyncio.ensure_future(call.cap(token))
        await settle()
        assert not waiting.done()
        call.clock[0] = float(WALL + 5)
        # a return to the AI leaves the admitted state: capabilities issued before now are revoked
        await call.sup._dispatch(
            call.sup._event(cc.EVENT_CAP_RETURN_TO_AI, epoch=call.epoch(), claims="current")
        )
    assert await waiting == (403, "capability_mismatch")
    # the return to the AI starts its recovery session after the answer: ai_active once it runs
    assert call.sup.machine.state == "ai_active"


async def test_h16_a_dropped_staff_connection_while_queued_is_403() -> None:
    call = await _transferred_call()
    token = call.token(epoch=call.epoch())
    async with call.sup._lock:
        waiting = asyncio.ensure_future(call.cap(token))
        await settle()
        call.live_state["connected"] = False
    assert await waiting == (403, "capability_mismatch")
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


async def test_h18_a_token_that_expires_while_queued_is_401() -> None:
    call = await _transferred_call()
    token = call.token(epoch=call.epoch())
    async with call.sup._lock:
        waiting = asyncio.ensure_future(call.cap(token))
        await settle()
        call.clock[0] = float(WALL + 61 + 6)  # exp plus the 5 s leeway has passed
    assert await waiting == (401, "invalid_capability")
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


async def test_h19_a_revocation_at_the_token_iat_while_queued_is_403() -> None:
    call = await _transferred_call()
    token = call.token(epoch=call.epoch(), iat=WALL)
    async with call.sup._lock:
        waiting = asyncio.ensure_future(call.cap(token))
        await settle()
        # the revocation lands in the same wall second as the token's iat: a tie is refused
        await call.sup._dispatch(
            call.sup._event(cc.EVENT_CAP_RETURN_TO_AI, epoch=call.epoch(), claims="current")
        )
    assert await waiting == (403, "capability_mismatch")
    assert call.sup.revocation_instant == WALL


async def test_two_identical_requests_at_the_same_moment_exactly_one_acts() -> None:
    call = await _transferred_call()
    token = call.token(epoch=call.epoch())
    results = await asyncio.gather(call.cap(token), call.cap(token))
    assert sorted(results, key=lambda r: r[0]) == [(200, None), (409, "capability_replayed")]
    assert call.sup.machine.state == STAFF_HOLD


async def test_a_consume_that_raises_changes_nothing_and_the_next_action_still_runs() -> None:
    call = await _transferred_call()
    token = call.token(epoch=call.epoch())

    def broken(_jti: str) -> bool:
        raise RuntimeError("store down")

    with (
        mock.patch.object(call.sup._jti, "mark_consumed", side_effect=broken),
        pytest.raises(RuntimeError),
    ):
        await call.cap(token)
    assert call.sup.machine.state == cc.STATE_TRANSFERRED
    assert await call.cap(call.token(epoch=call.epoch())) == (200, None)
    assert call.sup.machine.state == STAFF_HOLD


async def test_the_capability_input_is_stamped_inside_the_lock() -> None:
    call = await _transferred_call()
    call.ports.now = 30 * 1_000
    token = call.token(epoch=call.epoch())
    async with call.sup._lock:
        waiting = asyncio.ensure_future(call.cap(token))
        await settle()
        call.ports.now = 31 * 1_000  # the clock moves while the input waits in the queue
    assert await waiting == (200, None)
    assert call.sup.machine.ctx.now == 31 * 1_000


# --- the router: routing by the VERIFIED room, timeouts, failures ---------------------------------


class _Stub:
    """A registered call's runtime. The capability route needs none of its presentation state."""

    def escalation_rank(self, _ticket: str) -> None:
        return None

    def accepting(self, _ticket: str | None = None) -> bool:
        return False


def _register(router: HandoffRouter, call: _Call, room: str = CALL_KEY) -> None:
    async def action(
        token: str, now: float, key: Secret, claim: Any = None
    ) -> tuple[int, str | None]:
        return await call.sup.capability_token(
            token, key=key, now=now, live_of=call.live, claim=claim
        )

    router.register(_Stub(), room=room, capability=action)  # type: ignore[arg-type]


async def test_a_token_for_call_a_never_acts_on_call_b_in_the_same_worker() -> None:
    a = await _transferred_call()
    b = await _transferred_call()
    router = HandoffRouter()
    _register(router, a, CALL_KEY)
    _register(router, b, ROOM_B)
    token = a.token(epoch=a.epoch())
    assert await router.call_action(token, now=float(WALL), key=a.key, timeout=5) == (200, None)
    assert a.sup.machine.state == STAFF_HOLD
    assert b.sup.machine.state == cc.STATE_TRANSFERRED


async def test_a_room_with_no_registered_call_is_403_and_a_pre_restart_token_too() -> None:
    raw = _raw_key()
    key = hc.key_from_bytes(raw)
    router = HandoffRouter()
    token = _mint(raw, room=OTHER_ROOM)
    assert await router.call_action(token, now=float(WALL), key=key, timeout=5) == (
        403,
        "capability_mismatch",
    )
    expired = _mint(raw, WALL - 70, room=OTHER_ROOM, exp=WALL - 10)
    assert await router.call_action(expired, now=float(WALL), key=key, timeout=5) == (
        401,
        "invalid_capability",
    )


async def test_a_step_that_outlives_the_timeout_is_503_and_is_never_applied() -> None:
    """Round 3, item 1b: a 503 from the wait limit means not applied. The route abandons the claim
    before the step starts, so the queued step applies nothing; the token stays used."""
    call = await _transferred_call()
    router = HandoffRouter()
    _register(router, call)
    token = call.token(epoch=call.epoch())
    async with call.sup._lock:  # the serial step is blocked past the route's timeout
        assert await router.call_action(token, now=float(WALL), key=call.key, timeout=0.05) == (
            503,
            "unavailable",
        )
    await settle()  # the queued step runs now and finds its claim abandoned
    assert await router.call_action(token, now=float(WALL), key=call.key, timeout=5) == (
        409,
        "capability_replayed",
    )
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


async def test_an_exception_in_the_call_is_503_and_the_call_is_unchanged() -> None:
    call = await _transferred_call()
    router = HandoffRouter()

    async def broken(
        token: str, now: float, key: Secret, claim: StepClaim
    ) -> tuple[int, str | None]:
        claim.settle(UNAVAILABLE)  # what the real step does when it fails before its commit
        raise RuntimeError("the call's step broke")

    router.register(_Stub(), room=CALL_KEY, capability=broken)  # type: ignore[arg-type]
    token = call.token(epoch=call.epoch())
    assert await router.call_action(token, now=float(WALL), key=call.key, timeout=5) == (
        503,
        "unavailable",
    )
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


async def test_a_call_loop_that_is_closed_is_503_and_never_ends_the_call() -> None:
    call = await _transferred_call()
    router = HandoffRouter()
    _register(router, call)
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()
    for entry in router._entries:  # the call's loop has gone: its step can never run
        entry.loop = closed_loop
    token = call.token(epoch=call.epoch())
    assert await router.call_action(token, now=float(WALL), key=call.key, timeout=0.05) == (
        503,
        "unavailable",
    )
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


# --- the endpoint: transport refusals, constant bodies, the configured origin and key ------------


def _settings(*, origin: str | None = DESK_ORIGIN, key: Secret | None = None) -> HandoffSettings:
    return HandoffSettings(
        host="127.0.0.1",
        port=8787,
        staff_origins=(WEBSITE_ORIGIN, DESK_ORIGIN),
        livekit_api_key=Secret("livekit-" + secrets.token_hex(4)),
        livekit_api_secret=Secret(secrets.token_urlsafe(24)),
        call_action_origin=origin,
        call_action_key=key,
    )


def _request(
    body: bytes | None,
    *,
    method: str = "POST",
    path: str = CALL_ACTION_ROUTE,
    origin: str | None = DESK_ORIGIN,
    content_type: str | None = JSON,
) -> Any:
    loop = asyncio.get_running_loop()
    headers: dict[str, str] = {}
    if origin is not None:
        headers["Origin"] = origin
    if content_type is not None:
        headers["Content-Type"] = content_type
    stream = StreamReader(mock.Mock(_reading_paused=False), 2**16, loop=loop)
    if body is not None:
        stream.feed_data(body)
    stream.feed_eof()
    return make_mocked_request(
        method, path, headers=headers, payload=stream, client_max_size=CALL_ACTION_BODY_MAX
    )


async def _served(call: _Call, *, origin: str | None = DESK_ORIGIN) -> CallActionEndpoint:
    router = HandoffRouter()
    _register(router, call)
    return CallActionEndpoint(
        router, _settings(origin=origin, key=call.key), now=lambda: float(WALL)
    )


async def test_the_route_answers_200_with_an_empty_body_and_no_store_for_the_desk() -> None:
    call = await _transferred_call()
    endpoint = await _served(call)
    body = json.dumps({"capability": call.token(epoch=call.epoch())}).encode()
    reply = await endpoint.handle(_request(body))
    assert (reply.status, reply.body) == (200, b"{}")
    assert reply.extra["Cache-Control"] == NO_STORE
    assert reply.allow_origin is None  # no CORS header on this route


async def test_transport_refusals_are_constant_and_exact() -> None:
    call = await _transferred_call()
    endpoint = await _served(call)
    good = json.dumps({"capability": call.token(epoch=call.epoch())}).encode()
    cases = [
        (_request(good, method="GET"), 405, b'{"error":"method_not_allowed"}'),
        (_request(good, path=CALL_ACTION_ROUTE + "?x=1"), 400, b'{"error":"query_not_allowed"}'),
        (_request(good, content_type="text/plain"), 415, b'{"error":"unsupported_media_type"}'),
        (_request(b" " * (CALL_ACTION_BODY_MAX + 1)), 413, b'{"error":"body_too_large"}'),
        (_request(b'{"capability":"x","extra":1}'), 400, b'{"error":"invalid_request"}'),
        (_request(b"not json"), 400, b'{"error":"invalid_request"}'),
        (_request(good, origin=WEBSITE_ORIGIN), 403, b'{"error":"origin_refused"}'),
        (_request(good, origin="https://other.invalid"), 403, b'{"error":"origin_refused"}'),
        (_request(good, origin=None), 403, b'{"error":"origin_refused"}'),
    ]
    for request, status, body in cases:
        reply = await endpoint.handle(request)
        assert (reply.status, reply.body) == (status, body)
        assert reply.extra["Cache-Control"] == NO_STORE
        assert reply.allow_origin is None
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


async def test_a_missing_origin_or_key_setting_answers_503_for_every_request() -> None:
    call = await _transferred_call()
    body = json.dumps({"capability": call.token(epoch=call.epoch())}).encode()
    no_origin = CallActionEndpoint(
        HandoffRouter(), _settings(origin=None, key=call.key), now=lambda: float(WALL)
    )
    no_key = CallActionEndpoint(HandoffRouter(), _settings(key=None), now=lambda: float(WALL))
    for endpoint in (no_origin, no_key):
        for origin in (DESK_ORIGIN, WEBSITE_ORIGIN, None):
            reply = await endpoint.handle(_request(body, origin=origin))
            assert (reply.status, reply.body) == (503, b'{"error":"unavailable"}')


async def test_an_origin_only_on_the_staff_list_is_refused_the_desk_is_the_only_origin() -> None:
    call = await _transferred_call()
    endpoint = await _served(call, origin=DESK_ORIGIN)
    body = json.dumps({"capability": call.token(epoch=call.epoch())}).encode()
    reply = await endpoint.handle(_request(body, origin=WEBSITE_ORIGIN))
    assert (reply.status, reply.body) == (403, b'{"error":"origin_refused"}')


async def test_a_second_worker_process_answers_503(monkeypatch: pytest.MonkeyPatch) -> None:
    call = await _transferred_call()
    endpoint = await _served(call)
    body = json.dumps({"capability": call.token(epoch=call.epoch())}).encode()
    monkeypatch.setattr("receptionist.handoff_endpoint.os.getpid", lambda: 4_000_000_123)
    reply = await endpoint.handle(_request(body))
    assert (reply.status, reply.body) == (503, b'{"error":"unavailable"}')
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


async def test_no_token_key_or_jti_appears_in_logs_audits_or_replies(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    call = await _transferred_call()
    endpoint = await _served(call)
    token = call.token(epoch=call.epoch())
    jti = jwt.decode(token, options={"verify_signature": False})["jti"]
    key_text = call.raw.decode()
    body = json.dumps({"capability": token}).encode()
    replies = [
        await endpoint.handle(_request(body)),
        await endpoint.handle(_request(body)),  # the replay
        await endpoint.handle(_request(b'{"capability":"' + b"x" * 200 + b'"}', origin=None)),
    ]
    secrets_seen = (token, jti, key_text)
    for reply in replies:
        for secret in secrets_seen:
            assert secret.encode() not in reply.body
    for secret in secrets_seen:
        assert secret not in caplog.text
        assert all(secret not in name for name in call.ports.audits)


# --- configuration: the origin and the key are read at start, never widened ----------------------


def _handoff_env(**extra: str) -> dict[str, str]:
    env = {
        "HANDOFF_ENDPOINT_ENABLED": "true",
        "HANDOFF_ENDPOINT_PORT": "8787",
        "HANDOFF_STAFF_ORIGINS": f"{WEBSITE_ORIGIN},{DESK_ORIGIN}",
        "LIVEKIT_API_KEY": "livekit-" + secrets.token_hex(4),
        "LIVEKIT_API_SECRET": secrets.token_urlsafe(24),
    }
    env.update(extra)
    return env


def test_the_call_action_origin_is_one_exact_origin_with_no_default() -> None:
    settings = load_handoff_settings(_handoff_env())
    assert settings is not None and settings.call_action_origin is None
    exact = load_handoff_settings(_handoff_env(ACC_CALL_ACTION_ORIGIN=DESK_ORIGIN))
    assert exact is not None and exact.call_action_origin == DESK_ORIGIN
    for invalid in ("https://desk.invalid/", "*", "desk.invalid", "https://desk.invalid/x"):
        loaded = load_handoff_settings(_handoff_env(ACC_CALL_ACTION_ORIGIN=invalid))
        assert loaded is not None and loaded.call_action_origin is None


def test_a_call_action_origin_with_an_empty_port_turns_only_its_route_off() -> None:
    for invalid in ("https://desk.invalid:", "http://[::1]:"):
        loaded = load_handoff_settings(_handoff_env(ACC_CALL_ACTION_ORIGIN=invalid))
        assert loaded is not None and loaded.call_action_origin is None
    ipv6 = load_handoff_settings(_handoff_env(ACC_CALL_ACTION_ORIGIN="http://[::1]"))
    assert ipv6 is not None and ipv6.call_action_origin == "http://[::1]"


def test_a_disabled_handoff_has_no_listener_and_so_no_route() -> None:
    assert load_handoff_settings({"HANDOFF_ENDPOINT_ENABLED": "false"}) is None
    assert load_handoff_settings({}) is None


def test_the_route_is_on_the_handoff_listener_only() -> None:
    router = HandoffRouter()
    call_app = HandoffEndpoint(router, _settings()).app()
    assert CALL_ACTION_ROUTE in {r.canonical for r in call_app.router.resources()}


def test_a_missing_key_file_never_blocks_the_start_and_names_only_the_variable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    key = hc.load_call_action_key({"ACC_CALL_ACTION_KEY_FILE": "/nonexistent-path-for-test/key"})
    assert key is None
    assert "ACC_CALL_ACTION_KEY_FILE" in caplog.text
    assert "/nonexistent-path-for-test/key" not in caplog.text


def test_a_key_equal_to_the_admission_key_or_the_livekit_secret_is_refused(
    tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    raw = _raw_key()
    path = tmp_path / "call-action.key"
    path.write_bytes(raw)
    path.chmod(0o600)
    admission_text = raw.decode()
    livekit = _raw_key().decode()
    for env in (
        {"ACC_CALL_ACTION_KEY_FILE": str(path), "ACC_CALL_ADMISSION_KEY": admission_text},
        {"ACC_CALL_ACTION_KEY_FILE": str(path), "LIVEKIT_API_SECRET": raw.decode()},
    ):
        assert hc.load_call_action_key(env) is None
    assert "ACC_CALL_ACTION_KEY_FILE" in caplog.text
    assert admission_text not in caplog.text
    assert livekit not in caplog.text


# --- fix round 1: P2-P6 (transport, cancellation, encodings, key file), B3 (key forms) ---------


def _broken_request(exc: BaseException | None = None, *, pending: bool = False) -> Any:
    """A request whose body read fails with ``exc``, or never finishes (``pending``)."""
    loop = asyncio.get_running_loop()
    headers = {"Origin": DESK_ORIGIN, "Content-Type": JSON}
    stream = StreamReader(mock.Mock(_reading_paused=False), 2**16, loop=loop)
    if exc is not None:
        stream.set_exception(exc)
    elif not pending:
        stream.feed_eof()
    return make_mocked_request(
        "POST",
        CALL_ACTION_ROUTE,
        headers=headers,
        payload=stream,
        client_max_size=CALL_ACTION_BODY_MAX,
    )


async def test_p2_a_lone_surrogate_in_the_token_is_401_and_logs_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    call = await _transferred_call()
    endpoint = await _served(call)
    good = call.token(epoch=call.epoch())
    bad = good[:20] + "\ud800" + good[20:]
    reply = await endpoint.handle(_request(json.dumps({"capability": bad}).encode()))
    assert (reply.status, reply.body) == (401, b'{"error":"invalid_capability"}')
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


async def test_p3_a_cancelled_step_is_503_and_the_connection_is_answered() -> None:
    raw = _raw_key()
    key = hc.key_from_bytes(raw)
    router = HandoffRouter()

    async def cancelled(
        token: str, now: float, key: Secret, claim: StepClaim
    ) -> tuple[int, str | None]:
        claim.settle(UNAVAILABLE)  # what the real step does when it is cancelled before its commit
        raise asyncio.CancelledError()

    router.register(_Stub(), room=CALL_KEY, capability=cancelled)  # type: ignore[arg-type]
    token = _mint(raw, WALL)
    assert await router.call_action(token, now=float(WALL), key=key, timeout=5) == (
        503,
        "unavailable",
    )


async def test_p4_a_bad_content_encoding_body_is_a_fixed_400_without_a_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    call = await _transferred_call()
    endpoint = await _served(call)
    reply = await endpoint.handle(_broken_request(zlib.error("incorrect header check")))
    assert (reply.status, reply.body) == (400, b'{"error":"invalid_request"}')
    assert all(record.exc_info is None for record in caplog.records)
    assert call.sup.machine.state == cc.STATE_TRANSFERRED


async def test_p4_the_room_token_route_refuses_a_bad_encoding_body_without_a_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    presenter = mock.AsyncMock()
    endpoint = HandoffEndpoint(presenter, _settings())
    response = await endpoint._post(_broken_request(zlib.error("incorrect header check")))
    assert response.status == 403 and response.body == REFUSED_BODY
    assert all(record.exc_info is None for record in caplog.records)
    presenter.present.assert_not_called()


async def test_p5_a_slow_body_read_is_503_unavailable_not_body_too_large(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handoff_endpoint, "READ_TIMEOUT", 0.05)
    call = await _transferred_call()
    endpoint = await _served(call)
    reply = await endpoint.handle(_broken_request(pending=True))
    assert (reply.status, reply.body) == (503, b'{"error":"unavailable"}')


@pytest.mark.parametrize(
    ("mode", "accepted"),
    [(0o600, True), (0o400, True), (0o640, False), (0o644, False), (0o604, False)],
)
def test_p6_the_key_file_is_refused_when_group_or_other_can_read_it(
    tmp_path: Any,
    caplog: pytest.LogCaptureFixture,
    mode: int,
    accepted: bool,
) -> None:
    path = tmp_path / "call-action.key"
    path.write_bytes(_raw_key())
    path.chmod(mode)
    env = {"ACC_CALL_ACTION_KEY_FILE": str(path)}
    loaded = hc.load_call_action_key(env)
    assert (loaded is not None) is accepted
    if not accepted:
        assert "ACC_CALL_ACTION_KEY_FILE" in caplog.text
        assert str(path) not in caplog.text


def _capability_file(form: str, adm_raw: bytes, adm_text: str, lk_text: str) -> bytes:
    """The capability key file as its raw bytes, in each form a secret may take."""
    lk_raw = base64.urlsafe_b64decode(lk_text + "=" * (-len(lk_text) % 4))
    return {
        "admission-text": adm_text.encode(),
        "admission-decoded": adm_raw,
        "admission-zero-padded": adm_raw + b"\x00",
        "livekit-text": lk_text.encode(),
        "livekit-decoded": lk_raw,
    }[form]


@pytest.mark.parametrize(
    "form",
    [
        "admission-text",
        "admission-decoded",
        "admission-zero-padded",
        "livekit-text",
        "livekit-decoded",
    ],
)
def test_b3_a_key_file_in_any_form_of_either_secret_is_refused(tmp_path: Any, form: str) -> None:
    adm_raw = _random_bytes(32)
    adm_text = _b64url(adm_raw)
    lk_text = _b64url(_random_bytes(32))  # edge-safe: see _random_bytes
    path = tmp_path / "call-action.key"
    path.write_bytes(_capability_file(form, adm_raw, adm_text, lk_text))
    path.chmod(0o600)
    env = {
        "ACC_CALL_ACTION_KEY_FILE": str(path),
        "ACC_CALL_ADMISSION_KEY": adm_text,
        "LIVEKIT_API_SECRET": lk_text,
    }
    assert hc.load_call_action_key(env) is None


def test_b3_a_capability_equal_to_the_digest_of_a_long_admission_key_is_refused(
    tmp_path: Any,
) -> None:
    """A key longer than the HMAC block is hashed first: its digest is the same HMAC key."""
    adm_raw = _random_bytes(80)
    while hashlib.sha256(adm_raw).digest().strip() != hashlib.sha256(adm_raw).digest():
        adm_raw = _random_bytes(80)  # the digest is the capability key: no edge whitespace
    adm_text = _b64url(adm_raw)
    path = tmp_path / "call-action.key"
    path.write_bytes(hashlib.sha256(adm_raw).digest())
    path.chmod(0o600)
    assert (
        hc.load_call_action_key(
            {"ACC_CALL_ACTION_KEY_FILE": str(path), "ACC_CALL_ADMISSION_KEY": adm_text}
        )
        is None
    )


@pytest.mark.parametrize(
    ("set_secret", "file_form", "refused"),
    [
        ("admission", "livekit-decoded", False),  # LiveKit not set: its form is not compared
        ("admission", "admission-decoded", True),
        ("livekit", "admission-decoded", False),  # admission not set: its form is not compared
        ("livekit", "livekit-decoded", True),
    ],
)
def test_b3_a_secret_that_is_not_set_is_not_compared(
    tmp_path: Any, set_secret: str, file_form: str, refused: bool
) -> None:
    adm_raw = _random_bytes(32)
    adm_text = _b64url(adm_raw)
    lk_text = _b64url(_random_bytes(32))  # edge-safe: see _random_bytes
    path = tmp_path / "call-action.key"
    path.write_bytes(_capability_file(file_form, adm_raw, adm_text, lk_text))
    path.chmod(0o600)
    env = {"ACC_CALL_ACTION_KEY_FILE": str(path)}
    if set_secret == "admission":
        env["ACC_CALL_ADMISSION_KEY"] = adm_text
    else:
        env["LIVEKIT_API_SECRET"] = lk_text
    assert (hc.load_call_action_key(env) is None) is refused


# --- P-A, P-E: the key draws are edge-safe; padded and unpadded secrets are the same key ----------


def test_p_a_2000_draws_of_the_b3_key_forms_through_the_real_loader(tmp_path: Any) -> None:
    """Every LiveKit secret, given as its decoded bytes in the key file, is refused; every unrelated
    key is accepted. 2000 draws, through the real loader; none is refused for its own whitespace."""
    path = tmp_path / "call-action.key"
    for _ in range(2000):
        raw = _random_bytes(32)
        lk_text = _b64url(raw)
        path.write_bytes(raw)
        path.chmod(0o600)
        assert (
            hc.load_call_action_key(
                {"ACC_CALL_ACTION_KEY_FILE": str(path), "LIVEKIT_API_SECRET": lk_text}
            )
            is None
        )
        path.write_bytes(_random_bytes(32))
        assert (
            hc.load_call_action_key(
                {"ACC_CALL_ACTION_KEY_FILE": str(path), "LIVEKIT_API_SECRET": lk_text}
            )
            is not None
        )


@pytest.mark.parametrize("secret_name", ["ACC_CALL_ADMISSION_KEY", "LIVEKIT_API_SECRET"])
@pytest.mark.parametrize("env_padded", [True, False])
@pytest.mark.parametrize("file_form", ["decoded", "padded-text", "unpadded-text"])
def test_p_e_a_secret_with_or_without_base64url_padding_is_the_same_key(
    tmp_path: Any, secret_name: str, env_padded: bool, file_form: str
) -> None:
    raw = _random_bytes(32)
    text = _b64url(raw)
    padded = text + "=" * (-len(text) % 4)
    file_bytes = {
        "decoded": raw,
        "padded-text": padded.encode(),
        "unpadded-text": text.encode(),
    }[file_form]
    path = tmp_path / "call-action.key"
    path.write_bytes(file_bytes)
    path.chmod(0o600)
    env = {"ACC_CALL_ACTION_KEY_FILE": str(path), secret_name: padded if env_padded else text}
    assert hc.load_call_action_key(env) is None


@pytest.mark.parametrize("env_padded", [True, False])
def test_p_e_a_really_different_key_is_still_accepted_with_a_padded_secret(
    tmp_path: Any, env_padded: bool
) -> None:
    raw = _random_bytes(32)
    text = _b64url(raw)
    other = _random_bytes(32)
    other_text = _b64url(other)
    padded = text + "=" * (-len(text) % 4)
    path = tmp_path / "call-action.key"
    path.write_bytes(other_text.encode() if env_padded else other)
    path.chmod(0o600)
    env = {
        "ACC_CALL_ACTION_KEY_FILE": str(path),
        "LIVEKIT_API_SECRET": padded if env_padded else text,
    }
    assert hc.load_call_action_key(env) is not None


# --- round 3, item 2: a malformed origin is a ConfigError for either variable -------------------


def test_2_a_malformed_call_action_origin_is_no_origin_not_a_crash() -> None:
    """urlsplit raises ValueError on "https://[desk"; the call-action origin then reads as absent
    (the route answers 503), and the handoff settings still load."""
    loaded = load_handoff_settings(_handoff_env(ACC_CALL_ACTION_ORIGIN="https://[desk"))
    assert loaded is not None and loaded.call_action_origin is None


def test_2_a_malformed_handoff_staff_origin_is_the_staff_list_config_error() -> None:
    env = _handoff_env(HANDOFF_STAFF_ORIGIN="https://[desk")
    env.pop("HANDOFF_STAFF_ORIGINS")
    with pytest.raises(ConfigError, match="HANDOFF_STAFF_ORIGINS entries must each be one exact"):
        load_handoff_settings(env)


# --- round 3, item 4: a declared oversize body is refused before any read ----------------------


async def test_4_a_declared_oversize_body_is_refused_before_the_read() -> None:
    call = await _transferred_call()
    endpoint = await _served(call)
    loop = asyncio.get_running_loop()
    stream = StreamReader(mock.Mock(_reading_paused=False), 2**16, loop=loop)
    stream.feed_eof()
    request = make_mocked_request(
        "POST",
        CALL_ACTION_ROUTE,
        headers={
            "Origin": DESK_ORIGIN,
            "Content-Type": JSON,
            "Content-Length": str(CALL_ACTION_BODY_MAX + 1),
        },
        payload=stream,
        client_max_size=CALL_ACTION_BODY_MAX,
    )
    spy = mock.AsyncMock(return_value=b"")
    with mock.patch.object(type(request), "read", spy):
        reply = await endpoint.handle(request)
    assert (reply.status, reply.body) == (413, b'{"error":"body_too_large"}')
    spy.assert_not_awaited()  # the route never reads up to 64 KB of a refused request
