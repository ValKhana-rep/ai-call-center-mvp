"""R3 (a), (c): the trusted runtime's session lifecycle against the contract fake's session rows."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx2
import pytest

from receptionist.config import ApiCredential
from receptionist.contract import CLIENT_CODES, CallOutcome
from receptionist.frappe_client import FrappeClient, SessionContext, SessionEndedError
from receptionist.secrets import Secret
from receptionist.session_runtime import SessionEvidence, SessionRuntime
from receptionist.tools import KeyLedger, create_ticket, search_kb
from tests.conftest import BASE_URL, SESSION_SECRET_MARKER
from tests.contract_fake import AI_RECEPTIONIST, FakeSite
from tests.session_support import (
    END,
    END_LOG,
    KB,
    START,
    START_LOG,
    connect_log,
    finish,
    open_call,
    seed_contacts,
    token_of,
)


def keys_of(site: FakeSite, path: str) -> list[str]:
    return [r.headers["idempotency-key"] for r in site.requests if r.path == path]


# --- (a) start: trusted principal, credential held as Secret, header injected ----------------


async def test_start_binds_the_credential_and_the_conversation_sends_it(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        token = call.client.session.token
        assert isinstance(token, Secret)
        assert token.reveal() == site.issued_tokens[-1]
        assert SESSION_SECRET_MARKER not in repr(call.client.session) + repr(call.runtime)
        assert call.runtime.state == "active" and call.runtime.session_id == "AIS-0001"
        assert json.loads(await search_kb(call.client, "opening hours"))["answer_available"]
    start, kb = site.requests
    assert start.path == START
    # Started by the trusted runtime, with no session header; only business fields in the body.
    assert start.headers["authorization"].startswith("token MARKER-trusted-runtime-key:")
    assert "x-ai-session" not in start.headers
    assert start.params == {"channel": "browser", "external_session_ref": "room-synthetic-0001"}
    assert kb.path == KB
    assert kb.headers["authorization"].startswith("token MARKER-receptionist-key:")
    assert kb.headers["x-ai-session"] == site.issued_tokens[-1]
    state = site.session_by_name("AIS-0001")
    assert state is not None
    assert (state.owner, state.service_user) == ("ai-trusted-runtime", "ai-receptionist")
    # The journal keeps no credential (response-only field).
    assert all("session_token" not in op.data for op in site.journal.values())


async def test_lost_start_response_is_replayed_and_only_the_fresh_credential_is_used(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    site.fail_after.append(httpx2.ReadError("synthetic lost response"))
    async with open_call(site, credential, trusted_credential) as call:
        lost, fresh = site.issued_tokens
        assert token_of(call) == fresh
        await search_kb(call.client, "parking")
    # One session; the replay used the same key and returned a fresh credential.
    assert site.session_seq == 1
    assert len(set(keys_of(site, START))) == 1 and len(keys_of(site, START)) == 2
    assert all(r.headers.get("x-ai-session") != lost for r in site.requests)
    # The lost credential no longer binds (server: overwritten hash).
    async with FrappeClient(
        BASE_URL,
        credential,
        session=SessionContext(Secret(lost)),
        transport=site.transport(),
    ) as stale:
        outcome = await stale.call("kb.search_kb", {"query": "parking"})
    assert (outcome.http_status, outcome.code) == (401, "unauthenticated")


async def test_start_retries_the_same_logical_call_after_an_unknown_outcome(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    # Both client attempts lose the response: `unknown`; the runtime replays with the same key.
    site.fail_after.extend([httpx2.ReadError("lost"), httpx2.ReadError("lost")])
    async with open_call(site, credential, trusted_credential) as call:
        assert token_of(call) == site.issued_tokens[-1]
    assert len(site.issued_tokens) == 3 and site.session_seq == 1
    assert len(set(keys_of(site, START))) == 1


async def test_runtime_never_starts_a_second_session(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        await connect_log(call)
        assert await call.runtime.start() is False
        await finish(call)
        assert await call.runtime.start() is False
        with pytest.raises(SessionEndedError):
            call.client.session.set(Secret("synthetic-new-credential"))
    assert [r.path for r in site.requests] == [START, START_LOG, END_LOG, END]


async def test_failed_start_disables_session_bound_calls_without_sending(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    site.method_errors["ai_call_center.api.session.start_session"] = "forbidden"
    async with open_call(site, credential, trusted_credential, start=False) as call:
        assert await call.runtime.start() is False
        assert call.runtime.state == "ended" and call.client.session.ended
        result = json.loads(await create_ticket(call.client, KeyLedger(), "faq", "i", "s"))
        assert (result["code"], result["message"]) == (
            "session_ended",
            CLIENT_CODES["session_ended"],
        )
    assert [r.path for r in site.requests] == [START]
    assert site.tickets == []


def test_runtime_refuses_the_wrong_principals(
    credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    context = SessionContext()
    conversational = FrappeClient(BASE_URL, credential, session=context)
    trusted = FrappeClient(BASE_URL, trusted_credential, session=context)
    other = FrappeClient(BASE_URL, trusted_credential)
    for first, second in ((trusted, conversational), (trusted, trusted), (conversational, other)):
        with pytest.raises(ValueError):
            SessionRuntime(first, second, external_session_ref="room-1")


# --- (a) close: evidence-derived outcome --------------------------------------------------------


async def test_close_ends_the_session_with_the_evidence_outcome(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with open_call(site, credential, trusted_credential) as call:
        await connect_log(call)
        await search_kb(call.client, "opening hours")
        assert await finish(call) == "resolved_by_ai"
        assert await call.runtime.close() == "resolved_by_ai"  # idempotent, nothing re-sent
        assert call.client.session.ended and call.runtime.state == "ended"
        after = json.loads(await search_kb(call.client, "parking"))
        assert after["code"] == "session_ended"
    end = site.requests[-1]
    assert [r.path for r in site.requests] == [START, START_LOG, KB, END_LOG, END]
    assert end.params == {"outcome": "resolved_by_ai"}
    assert "x-ai-session" in end.headers
    state = site.session_by_name("AIS-0001")
    assert state is not None and (state.state, state.outcome) == ("ended", "resolved_by_ai")


@pytest.mark.parametrize(
    ("outcomes", "disconnected", "expected"),
    [
        ([], True, "abandoned"),
        ([], False, "unknown"),
        ([("kb.search_kb", "ok", {"items": [{"title": "t"}]})], False, "resolved_by_ai"),
        ([("kb.search_kb", "ok", {"items": []})], False, "unresolved"),
        ([("booking.book", "committed", {})], False, "resolved_by_ai"),
        ([("booking.book", "unknown", {})], False, "unknown"),
        ([("customer.get_my_profile", "ok", {})], False, "resolved_by_ai"),
        ([("customer.update_profile_field", "committed", {})], False, "resolved_by_ai"),
        ([("customer.update_profile_field", "unknown", {})], False, "unknown"),
        ([("customer.update_profile_field", "rejected", {})], True, "unresolved"),
        (
            [("booking.book", "unknown", {}), ("booking.book", "committed", {})],
            False,
            "resolved_by_ai",
        ),
        (
            [("kb.search_kb", "ok", {"items": []}), ("ticket.create_ticket", "committed", {})],
            False,
            "escalated",
        ),
        ([("ticket.escalate", "committed", {})], True, "escalated"),
        # Session-level refusals and non-business calls are not evidence.
        ([("session.start_session", "committed", {})], True, "abandoned"),
        ([("kb.search_kb", "rejected", {})], True, "unresolved"),
    ],
)
def test_outcome_is_derived_from_call_evidence_only(
    outcomes: list[tuple[str, str, dict[str, object]]], disconnected: bool, expected: str
) -> None:
    evidence = SessionEvidence()
    for method, status, data in outcomes:
        code = "policy_refused" if status == "rejected" else None
        evidence.observe(CallOutcome(method=method, status=status, code=code, data=dict(data)))  # type: ignore[arg-type]
    assert evidence.outcome(disconnected=disconnected) == expected


# --- (c) the fake's session binding ---------------------------------------------------------


async def test_fake_refuses_missing_unknown_foreign_and_ended_sessions(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    site.add_principal(
        "synthetic-key-2", "synthetic-secret-2", "ai-receptionist-2", AI_RECEPTIONIST
    )
    async with open_call(site, credential, trusted_credential) as call:
        token = token_of(call)
        foreign_credential = ApiCredential(
            principal="ai-receptionist-2",
            api_key=Secret("synthetic-key-2"),
            api_secret=Secret("synthetic-secret-2"),
        )
        cases = {
            "missing": (credential, None),
            "unknown": (credential, token + "x"),
            "foreign": (foreign_credential, token),
        }
        for name, (who, presented) in cases.items():
            async with FrappeClient(
                BASE_URL,
                who,
                session=SessionContext(Secret(presented) if presented else None),
                transport=site.transport(),
            ) as other:
                outcome = await other.call("kb.search_kb", {"query": "parking"})
            assert (outcome.http_status, outcome.code) == (401, "unauthenticated"), name
        # The conversational principal cannot start a session (role check).
        outcome = await call.client.call(
            "session.start_session", {"channel": "browser", "external_session_ref": "r-2"}
        )
        assert (outcome.http_status, outcome.code) == (403, "forbidden")
        # The credential is accepted only in the header; a body field is an unknown field.
        outcome = await call.trusted.call(
            "session.start_session",
            {"channel": "browser", "external_session_ref": "r-3", "session_token": token},
        )
        assert outcome.code == "invalid_request"
        # A second start for an active external reference conflicts.
        outcome = await call.trusted.call(
            "session.start_session",
            {"channel": "browser", "external_session_ref": "room-synthetic-0001"},
        )
        assert outcome.code == "idempotency_conflict"
        await call.runtime.close()
        async with FrappeClient(
            BASE_URL, credential, session=SessionContext(Secret(token)), transport=site.transport()
        ) as stale:
            outcome = await stale.call("kb.search_kb", {"query": "parking"})
        assert (outcome.http_status, outcome.code) == (401, "session_expired")
        assert stale.session.ended  # the client drops a session the server ended


async def test_start_replay_is_refused_once_the_session_is_no_longer_anonymous(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    params = {"channel": "simulated", "external_session_ref": "room-replay"}
    async with FrappeClient(BASE_URL, trusted_credential, transport=site.transport()) as trusted:
        first = await trusted.call("session.start_session", params, idempotency_key="k-start")
        again = await trusted.call("session.start_session", params, idempotency_key="k-start")
        assert first.succeeded and again.succeeded
        assert first.data["session_id"] == again.data["session_id"]
        assert first.data["session_token"] != again.data["session_token"]
        state = site.session_by_name(first.data["session_id"])
        assert state is not None
        state.verified, state.state = True, "verified"
        refused = await trusted.call("session.start_session", params, idempotency_key="k-start")
        assert (refused.http_status, refused.code) == (403, "policy_refused")
        site.now += timedelta(hours=2)
        state.verified, state.state = False, "anonymous"
        refused = await trusted.call("session.start_session", params, idempotency_key="k-start")
        assert refused.code == "policy_refused"


# --- R9 item 6: lifecycle methods are trusted-runtime only (owner decision 2026-12-01) ----------


async def test_conversational_credential_never_authorizes_lifecycle_methods(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    # sec-02b `bd6b47a` api/session.py: start_session and end_session take `AI Trusted Runtime`
    # only; sec-02e api/verification.py: complete_verification likewise. The boundary role check
    # answers 403 `forbidden` (`role_missing`) before anything is read or changed.
    seed_contacts(site)
    async with open_call(site, credential, trusted_credential) as call:
        started = await call.client.call(
            "verification.verify_customer", {"contact_ref": "caller.synthetic@example.test"}
        )
        challenge_id = started.data["challenge_id"]
        code = site.challenges[challenge_id].code
        for method, params in (
            ("session.start_session", {"channel": "browser", "external_session_ref": "r-x"}),
            ("session.end_session", {"outcome": "resolved_by_ai"}),
            (
                "verification.complete_verification",
                {"challenge_id": challenge_id, "verification_token": code},
            ),
        ):
            outcome = await call.client.call(method, params)
            assert (outcome.http_status, outcome.status, outcome.code) == (
                403,
                "rejected",
                "forbidden",
            ), method
        state = site.session_by_name("AIS-0001")
        assert state is not None and state.state == "anonymous" and not state.verified
        assert site.session_seq == 1 and site.verifications == 0
        assert not call.client.session.ended
        # The runtime itself ends the session with the trusted principal.
        assert await call.runtime.close() == "unknown"
    end = next(r for r in site.requests if r.path == END and r.status_code == 200)
    assert end.headers["authorization"].startswith("token MARKER-trusted-runtime-key:")


async def test_end_session_by_a_trusted_runtime_that_does_not_own_the_session_is_refused(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    site.add_principal(
        "synthetic-tr-2", "synthetic-tr-secret-2", "ai-trusted-runtime-2", "AI Trusted Runtime"
    )
    other = ApiCredential(
        principal="ai-trusted-runtime",
        api_key=Secret("synthetic-tr-2"),
        api_secret=Secret("synthetic-tr-secret-2"),
    )
    async with open_call(site, credential, trusted_credential) as call:
        async with FrappeClient(
            BASE_URL,
            other,
            session=SessionContext(call.client.session.token),
            transport=site.transport(),
        ) as foreign:
            outcome = await foreign.call("session.end_session", {"outcome": "abandoned"})
        # Not bound to it: the same 401 as an unknown credential (OC-1); nothing changes.
        assert (outcome.http_status, outcome.code) == (401, "unauthenticated")
        state = site.session_by_name("AIS-0001")
        assert state is not None and state.state == "anonymous"


async def test_end_session_bound_as_the_service_user_is_refused_even_with_the_trusted_role(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    # bd6b47a api/session.py:98-100: a service user that also holds `AI Trusted Runtime` binds as
    # the session's receptionist, not its owner -> 401 `unauthenticated`, nothing changed.
    site.principals["MARKER-receptionist-key"].roles = (AI_RECEPTIONIST, "AI Trusted Runtime")
    async with open_call(site, credential, trusted_credential) as call:
        outcome = await call.client.call("session.end_session", {"outcome": "abandoned"})
        assert (outcome.http_status, outcome.code) == (401, "unauthenticated")
        state = site.session_by_name("AIS-0001")
        assert state is not None and state.state == "anonymous"
