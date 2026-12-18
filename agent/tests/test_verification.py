"""R3 (b)-(d): the verification tool, the non-LLM code entry and the fake's SEC-02e rows."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import httpx2
import pytest
from livekit.agents import AgentSession
from livekit.agents.llm import FunctionToolCall
from livekit.agents.voice.run_result import RunResult

from receptionist.agent import Receptionist
from receptionist.booking import BookingRuntime
from receptionist.config import ApiCredential
from receptionist.contract import CLIENT_CODES, dump_tool_result
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.secrets import Secret
from receptionist.tools import KeyLedger, escalate
from receptionist.verification import (
    CHALLENGE_STARTED_MESSAGE,
    VIEW_MESSAGES,
    VerificationEntry,
    VerificationRuntime,
)
from tests.booking_support import seed_booking
from tests.conftest import BASE_URL, MARKERS
from tests.contract_fake import FakeSite
from tests.fake_llm import FakeLLM, FakeLLMResponse
from tests.session_support import (
    CALLER_EMAIL,
    CALLER_PHONE,
    COMPLETE,
    CONTACT,
    LOG,
    READ,
    UNKNOWN_EMAIL,
    VERIFY,
    Call,
    open_call,
    seed_contacts,
    token_of,
)
from tests.wire_support import Hold

STARTED = dump_tool_result(
    {"status": "ok", "verification": "started", "message": CHALLENGE_STARTED_MESSAGE}
)
UNAVAILABLE = dump_tool_result(
    {
        "status": "rejected",
        "code": "verification_unavailable",
        "retryable": False,
        "message": CLIENT_CODES["verification_unavailable"],
    }
)


def view(state: str) -> str:
    status = "pending" if state == "pending_check" else "ok"
    return dump_tool_result(
        {"status": status, "verification": state, "message": VIEW_MESSAGES[state]}
    )


@asynccontextmanager
async def verifying_call(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    *,
    ref: str = "room-synthetic-0001",
    client_transport: httpx2.AsyncBaseTransport | None = None,
    on_code: Callable[[Secret], None] | None = None,
) -> AsyncIterator[tuple[Call, VerificationRuntime]]:
    seed_contacts(site)
    async with open_call(
        site, credential, trusted_credential, ref=ref, client_transport=client_transport
    ) as call:
        runtime = VerificationRuntime(
            call.client, call.trusted, clock=lambda: site.now, on_code=on_code
        )
        yield call, runtime


def entry_of(runtime: VerificationRuntime) -> VerificationEntry:
    assert runtime.entry is not None
    return runtime.entry


async def deliver(runtime: VerificationRuntime) -> str:
    """The simulated caller device receives the code (trusted channel, never the model)."""
    code = await entry_of(runtime).simulated_delivery()
    assert isinstance(code, Secret)
    return code.reveal()


def wrong(code: str) -> str:
    return f"{(int(code) + 1) % 1_000_000:06d}"


# --- (b) verify, enter the code, adopt the rotated credential ---------------------------------


async def test_caller_verifies_and_the_rotated_credential_replaces_the_old_one(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with verifying_call(site, credential, trusted_credential) as (call, runtime):
        original = token_of(call)
        assert await runtime.tools.verify_customer(CALLER_EMAIL) == STARTED
        assert runtime.tools.check_verification() == view("awaiting_code")
        code = await deliver(runtime)
        assert await entry_of(runtime).simulated_delivery() is None  # once only
        rotation_index = len(site.requests)
        assert await entry_of(runtime).submit(code) == "verified"
        rotated = token_of(call)
        assert rotated != original and rotated == site.issued_tokens[-1]
        assert call.client.session.is_verified(site.now)
        assert runtime.tools.check_verification() == view("verified")
        assert entry_of(runtime).pending() is None
        # Every later request uses the rotated credential; the old one is never sent again.
        seed_booking(site)
        booking = BookingRuntime(call.client, KeyLedger(), call.trusted, clock=lambda: site.now)
        await booking.tools.propose_booking("book", slot_id="slot-20261202-1400")
        await call.runtime.close()
    verify_request, read_request, complete_request = site.requests[1:4]
    assert verify_request.path == VERIFY and verify_request.headers["x-ai-session"] == original
    assert verify_request.headers["authorization"].startswith("token MARKER-receptionist-key:")
    assert verify_request.params == {"contact_ref": CALLER_EMAIL}
    for headerless in (read_request, complete_request):
        assert headerless.path in (READ, COMPLETE)
        assert "x-ai-session" not in headerless.headers
        assert headerless.headers["authorization"].startswith("token MARKER-trusted-runtime-key:")
    after = site.requests[rotation_index + 1 :]
    assert after and all(r.headers.get("x-ai-session") == rotated for r in after)
    assert all(r.headers.get("x-ai-session") != original for r in after)
    state = site.session_by_name("AIS-0001")
    assert state is not None and state.contact == CONTACT
    assert site.verifications == 1
    # The journal never stores the rotated credential.
    assert all("session_token" not in op.data for op in site.journal.values())


async def test_old_credential_is_refused_after_rotation(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with verifying_call(site, credential, trusted_credential) as (call, runtime):
        original = token_of(call)
        await runtime.tools.verify_customer(CALLER_PHONE)
        assert await entry_of(runtime).submit(await deliver(runtime)) == "verified"
        async with FrappeClient(
            BASE_URL,
            credential,
            session=SessionContext(Secret(original)),
            transport=site.transport(),
        ) as stale:
            outcome = await stale.call("kb.search_kb", {"query": "parking"})
        assert (outcome.http_status, outcome.code) == (401, "unauthenticated")


async def test_unknown_contact_gets_the_identical_result_and_never_verifies(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with verifying_call(site, credential, trusted_credential) as (call, runtime):
        known = await runtime.tools.verify_customer(CALLER_EMAIL)
        unknown = await runtime.tools.verify_customer(UNKNOWN_EMAIL)
        assert known == unknown == STARTED
        # Nothing is delivered for an unknown contact; any code is refused and counted.
        assert await entry_of(runtime).simulated_delivery() is None
        assert await entry_of(runtime).submit("123456") == "rejected"
        assert runtime.tools.check_verification() == view("not_accepted")
        assert not call.client.session.is_verified(site.now)
    known_response, unknown_response = (r for r in site.requests if r.path == VERIFY)
    assert known_response.status_code == unknown_response.status_code == 200
    challenges = list(site.challenges.values())
    assert challenges[1].contact is None and challenges[1].failed_attempts == 1


async def test_wrong_code_is_refused_without_counts_or_hints(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with verifying_call(site, credential, trusted_credential) as (call, runtime):
        original = token_of(call)
        await runtime.tools.verify_customer(CALLER_EMAIL)
        code = await deliver(runtime)
        assert await entry_of(runtime).submit(wrong(code)) == "rejected"
        result = runtime.tools.check_verification()
        assert result == view("not_accepted")
        assert not any(ch.isdigit() for ch in result)  # no remaining-attempt count
        assert token_of(call) == original  # no rotation on failure
        # The same challenge still accepts the right code (limit not reached).
        assert await entry_of(runtime).submit(code) == "verified"
    challenge = next(iter(site.challenges.values()))
    assert (challenge.failed_attempts, challenge.outcome) == (1, "verified")


async def test_entry_rejects_bad_input_and_needs_a_challenge(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with verifying_call(site, credential, trusted_credential) as (_call, runtime):
        entry = entry_of(runtime)
        assert await entry.submit("123456") == "no_challenge"
        assert await entry.simulated_delivery() is None
        await runtime.tools.verify_customer(CALLER_EMAIL)
        assert await entry.submit("   ") == "invalid"
        assert await entry.submit("9" * 65) == "invalid"
        assert json.loads(await runtime.tools.verify_customer(" "))["code"] == "invalid_arguments"
    assert [r.path for r in site.requests].count(COMPLETE) == 0


# --- (d) E2E-26: the failure budget survives new challenges and new sessions --------------------


async def test_e2e26_budget_is_per_contact_across_challenges_and_sessions(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    # Synthetic AI Settings value: this test waits out the 15-minute lock window, not idleness.
    site.session_idle = timedelta(minutes=30)
    async with verifying_call(site, credential, trusted_credential) as (call, runtime):
        await runtime.tools.verify_customer(CALLER_EMAIL)
        code = await deliver(runtime)
        for _ in range(3):
            assert await entry_of(runtime).submit(wrong(code)) == "rejected"
        # A new challenge does not reset the budget.
        assert await runtime.tools.verify_customer(CALLER_EMAIL) == STARTED
        code = await deliver(runtime)
        for _ in range(2):
            assert await entry_of(runtime).submit(wrong(code)) == "rejected"
        # Five failures: locked. The right code is refused without evaluation.
        assert await entry_of(runtime).submit(code) == "rejected"
        assert await runtime.tools.verify_customer(CALLER_EMAIL) == UNAVAILABLE
        await call.runtime.close()
    # A new session (new call) for the same contact, written differently, is still locked.
    async with verifying_call(site, credential, trusted_credential, ref="room-synthetic-0002") as (
        _call,
        runtime,
    ):
        assert (
            await runtime.tools.verify_customer("  Caller.Synthetic@EXAMPLE.test ") == UNAVAILABLE
        )
        # Another contact is not affected; the lock expires after its window.
        assert await runtime.tools.verify_customer(CALLER_PHONE) == STARTED
        site.now += timedelta(minutes=16)
        assert await runtime.tools.verify_customer(CALLER_EMAIL) == STARTED
    assert site.verifications == 0
    assert sum(c.failed_attempts for c in site.challenges.values()) == 5
    assert ("verification.verify_customer", "verification_locked") in site.denials
    assert ("verification.complete_verification", "verification_locked") in site.denials


async def test_expired_challenge_is_refused(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with verifying_call(site, credential, trusted_credential) as (call, runtime):
        await runtime.tools.verify_customer(CALLER_EMAIL)
        code = await deliver(runtime)
        site.now += timedelta(minutes=5)
        # The runtime's own clock: nothing is sent.
        assert await entry_of(runtime).submit(code) == "expired"
        assert runtime.tools.check_verification() == view("expired")
        assert entry_of(runtime).pending() is None
        assert [r.path for r in site.requests].count(COMPLETE) == 0
        # The fake refuses an expired challenge too (a runtime with a lagging clock).
        challenge_id = next(iter(site.challenges))
        outcome = await call.trusted.call(
            "verification.complete_verification",
            {"challenge_id": challenge_id, "verification_token": code},
        )
        assert (outcome.http_status, outcome.code) == (403, "policy_refused")
        assert not call.client.session.is_verified(site.now)
    challenge = site.challenges[challenge_id]
    assert challenge.failed_attempts == 0  # not evaluated, not counted
    assert ("verification.complete_verification", "challenge_expired") in site.denials


# --- (d) lost complete_verification response ---------------------------------------------------


async def test_lost_completion_is_recovered_by_same_key_replay_with_one_verification(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with verifying_call(site, credential, trusted_credential) as (call, runtime):
        original = token_of(call)
        await runtime.tools.verify_customer(CALLER_EMAIL)
        code = await deliver(runtime)
        site.fail_after.append(httpx2.ReadError("synthetic lost response"))
        assert await entry_of(runtime).submit(code) == "verified"
        lost, fresh = site.issued_tokens[-2:]
        assert token_of(call) == fresh and fresh not in (lost, original)
        await runtime.tools.verify_customer(CALLER_PHONE)  # any later session-bound call
        last = site.requests[-1]
        assert last.headers["x-ai-session"] == fresh
    completes = [r for r in site.requests if r.path == COMPLETE]
    assert len(completes) == 2
    assert len({r.headers["idempotency-key"] for r in completes}) == 1
    assert site.verifications == 1
    assert all(r.headers.get("x-ai-session") != lost for r in site.requests)


async def test_unknown_completion_outcome_is_replayed_on_the_next_entry(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with verifying_call(site, credential, trusted_credential) as (call, runtime):
        await runtime.tools.verify_customer(CALLER_EMAIL)
        code = await deliver(runtime)
        site.fail_after.extend([httpx2.ReadError("lost"), httpx2.ReadError("lost")])
        assert await entry_of(runtime).submit(code) == "unknown"
        assert runtime.tools.check_verification() == view("pending_check")
        # A new challenge is not started while the outcome is open (it would orphan it).
        assert await runtime.tools.verify_customer(CALLER_EMAIL) == view("pending_check")
        # The next entry replays the held request (same key); what is typed is not re-evaluated.
        assert await entry_of(runtime).submit("000000") == "verified"
        assert token_of(call) == site.issued_tokens[-1]
    completes = [r for r in site.requests if r.path == COMPLETE]
    assert len(completes) == 3 and len({r.headers["idempotency-key"] for r in completes}) == 1
    assert {r.params["verification_token"] for r in completes} == {code}
    assert site.verifications == 1


# --- (d) runtime-only methods: no model access ---------------------------------------------------

RUNTIME_ONLY = {
    "complete_verification": {"challenge_id": "MARKER-challenge-0001", "verification_token": "1"},
    "read_verification_token": {"challenge_id": "MARKER-challenge-0001"},
    "start_session": {"channel": "browser", "external_session_ref": "x"},
    "end_session": {"outcome": "resolved_by_ai"},
    "confirm_booking_choice": {"confirmation_token": "x", "approved": True},
    "log_call": {"direction": "inbound", "summary": "x", "outcome": "unknown"},
    # HANDOFF-01: staff and trusted-runtime methods; the model has no such tools.
    "request_grant": {"ticket_id": "HD-00001"},
    "list_pending": {},
    "validate": {"handoff_token": "x"},
    "complete": {"handoff_token": "x", "participant_identity": "x"},
}


async def test_model_cannot_call_runtime_only_methods(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with verifying_call(site, credential, trusted_credential) as (call, _runtime):
        await_count = len(site.requests)
        calls = [
            FunctionToolCall(name=name, arguments=json.dumps(args), call_id=f"rt-{i}")
            for i, (name, args) in enumerate(RUNTIME_ONLY.items())
        ]
        script = [FakeLLMResponse(input="do it", content="", ttft=0, duration=0, tool_calls=calls)]
        agent = Receptionist(call.client, trusted=call.trusted, clock=lambda: site.now)
        async with AgentSession(llm=FakeLLM(fake_responses=script)) as session:
            await session.start(agent)
            result: RunResult[None] = await session.run(user_input="do it")
        outputs = [e.item for e in result.events if e.type == "function_call_output"]
        assert sorted(o.name for o in outputs) == sorted(RUNTIME_ONLY)
        for output in outputs:
            assert output.is_error
            assert "unknown" in output.output.lower() or "not found" in output.output.lower()
        assert len(site.requests) == await_count  # no HTTP request at all
        assert call.client.session.token is not None and not call.client.session.ended


async def test_conversational_credential_is_refused_on_runtime_only_methods(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with verifying_call(site, credential, trusted_credential) as (call, runtime):
        await runtime.tools.verify_customer(CALLER_EMAIL)
        challenge_id = next(iter(site.challenges))
        code = site.challenges[challenge_id].code
        for method, params in (
            ("verification.read_verification_token", {"challenge_id": challenge_id}),
            (
                "verification.complete_verification",
                {"challenge_id": challenge_id, "verification_token": code},
            ),
            ("session.start_session", {"channel": "browser", "external_session_ref": "r-9"}),
        ):
            outcome = await call.client.call(method, params)
            assert (outcome.http_status, outcome.code) == (403, "forbidden"), method
        assert not call.client.session.is_verified(site.now)
        # Another trusted principal that did not start the session gets nothing either.
        site.add_principal(
            "synthetic-tr-2", "synthetic-tr-secret-2", "ai-trusted-runtime-2", "AI Trusted Runtime"
        )
        other = ApiCredential(
            principal="ai-trusted-runtime",
            api_key=Secret("synthetic-tr-2"),
            api_secret=Secret("synthetic-tr-secret-2"),
        )
        async with FrappeClient(BASE_URL, other, transport=site.transport()) as foreign:
            read = await foreign.call(
                "verification.read_verification_token", {"challenge_id": challenge_id}
            )
            done = await foreign.call(
                "verification.complete_verification",
                {"challenge_id": challenge_id, "verification_token": code},
            )
        assert (read.http_status, read.code) == (404, "not_found")
        assert (done.http_status, done.code) == (403, "policy_refused")
    assert site.verifications == 0 and site.challenges[challenge_id].failed_attempts == 0
    assert site.outbox[challenge_id] == code  # nothing was delivered to anyone


# --- (d) verified state ends with the session --------------------------------------------------


async def verified_call(call: Call, runtime: VerificationRuntime) -> None:
    await runtime.tools.verify_customer(CALLER_EMAIL)
    assert await entry_of(runtime).submit(await deliver(runtime)) == "verified"


@pytest.mark.parametrize("how", ["closed", "expired"])
async def test_verification_is_lost_when_the_session_ends(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential, how: str
) -> None:
    seed_booking(site)
    async with verifying_call(site, credential, trusted_credential) as (call, runtime):
        await verified_call(call, runtime)
        token = token_of(call)
        booking = BookingRuntime(call.client, KeyLedger(), call.trusted, clock=lambda: site.now)
        if how == "closed":
            await call.runtime.close()
        else:
            site.now += timedelta(minutes=61)  # absolute session expiry (60 minutes)
            first = json.loads(await booking.tools.find_slots("consultation", "2026-12-02"))
            assert first["code"] == "session_expired"
        assert call.client.session.ended and not call.client.session.is_verified(site.now)
        sent = len(site.requests)
        ended = CLIENT_CODES["session_ended"]
        for result in (
            await booking.tools.propose_booking("book", slot_id="slot-20261202-1400"),
            await booking.tools.book("slot-20261202-1400"),
            await escalate(call.client, KeyLedger(), "callback", "Synthetic", "HD-00001"),
            await runtime.tools.verify_customer(CALLER_EMAIL),
            runtime.tools.check_verification(),
        ):
            assert json.loads(result)["message"] == ended
        assert len(site.requests) == sent  # refused client-side: nothing sent
        assert await entry_of(runtime).submit("123456") == "session_ended"
        assert call.runtime.state == "ended"
        # The fake refuses the last credential as well.
        async with FrappeClient(
            BASE_URL, credential, session=SessionContext(Secret(token)), transport=site.transport()
        ) as stale:
            outcome = await stale.call(
                "booking.propose_booking", {"action": "book", "slot_id": "slot-20261202-1400"}
            )
        assert (outcome.http_status, outcome.code) == (401, "session_expired")
    assert [r.path for r in site.requests].count(
        "/api/method/ai_call_center.api.session.start_session"
    ) == 1


async def test_verification_expiry_is_enforced_client_side_and_by_the_fake(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    seed_booking(site)
    site.session_idle = timedelta(minutes=45)  # synthetic: test the absolute window, not idleness
    async with verifying_call(site, credential, trusted_credential) as (call, runtime):
        await verified_call(call, runtime)
        site.now += timedelta(minutes=31)  # verification lasts 30 minutes; the session 60
        booking = BookingRuntime(call.client, KeyLedger(), call.trusted, clock=lambda: site.now)
        sent = len(site.requests)
        result = json.loads(
            await booking.tools.propose_booking("book", slot_id="slot-20261202-1400")
        )
        assert result["code"] == "booking_verification_required"
        assert len(site.requests) == sent
        outcome = await call.client.call(
            "booking.propose_booking", {"action": "book", "slot_id": "slot-20261202-1400"}
        )
        assert (outcome.http_status, outcome.code) == (403, "policy_refused")


# --- (d) marker test: nothing secret leaks anywhere -------------------------------------------


async def test_no_credential_code_or_challenge_leaks_on_any_path(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    seen: list[str] = []
    async with verifying_call(site, credential, trusted_credential) as (call, runtime):
        entry = entry_of(runtime)
        seen.append(await runtime.tools.verify_customer(CALLER_EMAIL))
        code = await entry.simulated_delivery()
        assert code is not None
        seen.extend([repr(code), str(code), f"{code}", repr(entry.pending()), repr(runtime.state)])
        seen.append(runtime.tools.check_verification())
        seen.append(await entry.submit(wrong(code.reveal())))
        # Forced errors and transport failures on every verification path.
        for forced in ("internal_error", "unavailable", "policy_refused", "rate_limited"):
            site.forced_error = forced
            seen.append(await runtime.tools.verify_customer(CALLER_EMAIL))
            seen.append(await entry.submit(code.reveal()))
            seen.append(repr(await entry.simulated_delivery()))
        site.forced_error = None
        site.fail_before.extend(
            [httpx2.ConnectError(f"synthetic {token_of(call)}"), httpx2.ConnectError("x")]
        )
        seen.append(await runtime.tools.verify_customer(CALLER_EMAIL))
        # A broken server echoing credentials, codes and challenge IDs in odd places.
        for http_status, body in (
            (
                200,
                {
                    "status": "ok",
                    "data": {
                        "challenge_id": "MARKER-challenge-9999",
                        "expires_at": "2026-12-01T10:05:00-05:00",
                        "session_token": "AIS-0001.MARKER-session-secret-9999",
                        "verification_token": code.reveal(),
                    },
                },
            ),
            (
                403,
                {
                    "status": "rejected",
                    "code": "policy_refused",
                    "retryable": False,
                    "message": f"AIS-0001.MARKER-session-secret-9998 {code.reveal()}",
                },
            ),
        ):
            site.raw_response = httpx2.Response(http_status, json={"message": body})
            seen.append(await runtime.tools.verify_customer(CALLER_PHONE))
            outcome = await call.client.call("verification.verify_customer", {"contact_ref": "x"})
            seen.append(repr(outcome))
        site.raw_response = None
        await runtime.tools.verify_customer(CALLER_EMAIL)
        seen.append(await entry.submit(await deliver(runtime)))
        seen.extend(
            [
                repr(call.client.session),
                repr(call.runtime),
                repr(call.runtime.evidence),
                repr(call.trusted),
                repr(entry),
                repr(runtime.state),
                runtime.tools.check_verification(),
            ]
        )
        await call.runtime.close()
    # R9: the call log (request body and what the server stored) carries no secret either.
    (log,) = site.call_logs.values()
    logged = [json.dumps(r.params) for r in site.requests if r.path == LOG]
    assert len(logged) == 1
    for text in (*logged, log.summary):
        for value in (CALLER_EMAIL, CALLER_PHONE, CONTACT, log.session):
            assert value not in text, value
    seen.extend([*logged, log.summary])
    seen.extend(
        record.getMessage() + " " + json.dumps(record.__dict__, default=str)
        for record in caplog.records
    )
    secrets = [*MARKERS, *site.issued_tokens, *(c.code for c in site.challenges.values())]
    secrets.extend(site.challenges)
    for text in seen:
        for secret in secrets:
            assert secret not in text, secret
    # Sanity: the secrets really travelled (to the fake only).
    assert site.verifications == 1 and len(site.issued_tokens) >= 2
    assert any(r.params.get("verification_token") for r in site.requests)


async def test_a_pending_first_completion_reserves_the_challenge(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with verifying_call(site, credential, trusted_credential) as (call, runtime):
        await runtime.tools.verify_customer(CALLER_EMAIL)
        code = await deliver(runtime)
        entered, release = asyncio.Event(), asyncio.Event()
        real_call = call.trusted.call

        async def held(method: str, params: Any = None, **kwargs: Any) -> Any:
            if method == "verification.complete_verification":
                entered.set()
                await release.wait()  # the first completion's response is still pending
            return await real_call(method, params, **kwargs)

        call.trusted.call = held  # type: ignore[method-assign]
        first = asyncio.create_task(entry_of(runtime).submit(code))
        await entered.wait()
        sent = len(site.requests)
        # A new challenge must not replace the one being completed, and a second entry must not
        # send a second completion beside the first.
        again = await asyncio.wait_for(runtime.tools.verify_customer(CALLER_EMAIL), 2)
        assert again == view("pending_check")
        assert await asyncio.wait_for(entry_of(runtime).submit(code), 2) == "unknown"
        assert len(site.requests) == sent
        release.set()
        assert await first == "verified"
        assert site.verifications == 1
        assert runtime.tools.check_verification() == view("verified")


@pytest.mark.parametrize(
    ("http_status", "status", "code"),
    [
        (429, "rejected", "rate_limited"),
        (409, "rejected", "operation_in_progress"),
        (503, "failed", "unavailable"),
        (500, "failed", "internal_error"),
        (403, "rejected", "policy_refused"),
        (400, "rejected", "invalid_request"),
    ],
)
async def test_a_non_settling_refusal_of_a_completion_retry_keeps_the_saved_request_and_key(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    http_status: int,
    status: str,
    code: str,
) -> None:
    async with verifying_call(site, credential, trusted_credential) as (_call, runtime):
        await runtime.tools.verify_customer(CALLER_EMAIL)
        code_text = await deliver(runtime)
        site.fail_after.extend([httpx2.ReadError("lost"), httpx2.ReadError("lost")])
        assert await entry_of(runtime).submit(code_text) == "unknown"
        site.raw_response = httpx2.Response(
            http_status,
            json={"message": {"status": status, "code": code, "retryable": http_status >= 429}},
        )
        assert await entry_of(runtime).submit("000000") == "unknown"
        assert runtime.tools.check_verification() == view("pending_check")
        assert await runtime.tools.verify_customer(CALLER_EMAIL) == view("pending_check")
        site.raw_response = None
        # The next completion replays the SAME request (the saved code) under the SAME key.
        assert await entry_of(runtime).submit("000000") == "verified"
    completes = [r for r in site.requests if r.path == COMPLETE]
    assert len({r.headers["idempotency-key"] for r in completes}) == 1
    assert {r.params["verification_token"] for r in completes} == {code_text}
    assert site.verifications == 1


async def test_a_held_earlier_challenge_response_never_overwrites_a_reserved_completion(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    hold = Hold(site, ".verification.verify_customer", nth=1)  # the SECOND challenge reply
    async with verifying_call(
        site, credential, trusted_credential, client_transport=hold.transport()
    ) as (_call, runtime):
        assert await runtime.tools.verify_customer(CALLER_EMAIL) == STARTED
        code = await deliver(runtime)
        second = asyncio.create_task(runtime.tools.verify_customer(CALLER_EMAIL))
        await hold.entered.wait()  # the fake processed it; its reply is on the wire
        site.fail_after.extend([httpx2.ReadError("lost"), httpx2.ReadError("lost")])
        assert await entry_of(runtime).submit(code) == "unknown"
        assert runtime.tools.check_verification() == view("pending_check")
        hold.release()
        # The stale reply is not published over the reserved completion.
        assert await second == view("pending_check")
        assert runtime.tools.check_verification() == view("pending_check")
        assert await entry_of(runtime).submit("000000") == "verified"
    completes = [r for r in site.requests if r.path == COMPLETE]
    assert len({r.headers["idempotency-key"] for r in completes}) == 1
    assert {r.params["verification_token"] for r in completes} == {code}


async def test_a_late_challenge_reply_after_the_completion_succeeded_is_not_published(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    hold = Hold(site, ".verification.verify_customer", nth=1)  # the SECOND challenge reply
    async with verifying_call(
        site, credential, trusted_credential, client_transport=hold.transport()
    ) as (_call, runtime):
        assert await runtime.tools.verify_customer(CALLER_EMAIL) == STARTED
        code = await deliver(runtime)
        second = asyncio.create_task(runtime.tools.verify_customer(CALLER_EMAIL))
        await hold.entered.wait()  # the fake processed it; its reply is on the wire
        assert await entry_of(runtime).submit(code) == "verified"
        hold.release()
        # The reply is stale (the completion reserved after it started): the caller's current
        # view is returned and no challenge is installed over the verified session.
        assert await second == view("verified")
        assert runtime.state.challenge is None
        assert entry_of(runtime).pending() is None
        assert runtime.tools.check_verification() == view("verified")


async def test_check_verification_is_pending_first_during_an_uncertain_re_verification(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with verifying_call(site, credential, trusted_credential) as (_call, runtime):
        await runtime.tools.verify_customer(CALLER_EMAIL)
        assert await entry_of(runtime).submit(await deliver(runtime)) == "verified"
        assert runtime.tools.check_verification() == view("verified")
        await runtime.tools.verify_customer(CALLER_EMAIL)  # a re-verification
        code = await deliver(runtime)
        site.fail_after.extend([httpx2.ReadError("lost"), httpx2.ReadError("lost")])
        assert await entry_of(runtime).submit(code) == "unknown"
        # The session is still verified, but the completion's outcome is open.
        assert runtime.tools.check_verification() == view("pending_check")


async def test_a_session_expired_completion_ends_the_local_session_context(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with verifying_call(site, credential, trusted_credential) as (call, runtime):
        await runtime.tools.verify_customer(CALLER_EMAIL)
        code = await deliver(runtime)
        site.raw_response = httpx2.Response(
            401,
            json={"message": {"status": "rejected", "code": "session_expired", "retryable": False}},
        )
        assert await entry_of(runtime).submit(code) == "session_ended"
        assert call.trusted.session.ended  # the headerless call could not end it by itself
        assert entry_of(runtime).pending() is None


async def test_the_delivered_and_entered_codes_reach_on_code(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    seen: list[Secret] = []
    async with verifying_call(site, credential, trusted_credential, on_code=seen.append) as (
        _,
        runtime,
    ):
        await runtime.tools.verify_customer(CALLER_EMAIL)
        code = await deliver(runtime)
        assert await entry_of(runtime).submit(code) == "verified"
    assert [entry.reveal() for entry in seen] == [code, code]


async def test_a_failing_on_code_hook_never_changes_the_result(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    def broken(code: Secret) -> None:
        del code
        raise RuntimeError("hook failed")

    async with verifying_call(site, credential, trusted_credential, on_code=broken) as (
        _,
        runtime,
    ):
        await runtime.tools.verify_customer(CALLER_EMAIL)
        code = await deliver(runtime)
        assert await entry_of(runtime).submit(wrong(code)) == "rejected"
        assert await entry_of(runtime).submit(code) == "verified"
