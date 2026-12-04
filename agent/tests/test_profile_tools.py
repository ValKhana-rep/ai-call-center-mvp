"""R8: customer profile tools (``get_my_profile``, ``update_profile_field``) and SEC-02f fake."""

from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any

import httpx2
import pytest

from receptionist.config import ApiCredential
from receptionist.contract import CLIENT_CODES, ERROR_CODES, UNCERTAIN_MESSAGE
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.secrets import Secret
from receptionist.tools import (
    PROFILE_VERSION_CONFLICT_MESSAGE,
    KeyLedger,
    get_my_profile,
    update_profile_field,
)
from tests.booking_support import CONTACT, OTHER_CONTACT, OWN_APPOINTMENT, seed_booking, verify
from tests.conftest import BASE_URL, SESSION_TOKEN
from tests.contract_fake import ERRORS, FakeSite, profile_version_of
from tests.profile_support import (
    CUSTOMER,
    DISPLAY_NAME,
    EMAIL_ID,
    GET_PROFILE,
    LAST_NAME,
    OTHER_CUSTOMER,
    OTHER_EMAIL_ID,
    OTHER_PHONE,
    PHONE,
    UPDATE_PROFILE,
    seed_profile,
    verify_profile,
)

VERSION_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}\Z")


def loads(text: str) -> dict[str, Any]:
    result: dict[str, Any] = json.loads(text)
    return result


def refusal(code: str, *, message: str | None = None) -> dict[str, Any]:
    resolved_message = (
        message
        if message is not None
        else (ERROR_CODES[code].model_message if code in ERROR_CODES else CLIENT_CODES[code])
    )
    return {
        "status": "rejected",
        "code": code,
        "retryable": ERROR_CODES[code].retryable if code in ERROR_CODES else False,
        "message": resolved_message,
    }


def now_clock(site: FakeSite) -> Any:
    return lambda: site.now


# --- E2E-03: verified profile read, allow-listed fields only --------------------------------


async def test_verified_get_my_profile_returns_only_allow_listed_fields(
    client: FrappeClient, site: FakeSite
) -> None:
    seed_booking(site)
    prof = verify_profile(client, site)
    raw = await get_my_profile(client, clock=now_clock(site))
    result = loads(raw)
    assert result == {
        "status": "ok",
        "data": {
            "customer_id": CUSTOMER,
            "display_name": DISPLAY_NAME,
            "contact_preference": "",
            "history": {"tickets": ["HD-00001"], "appointments": [OWN_APPOINTMENT]},
            "version": profile_version_of(prof.modified),
        },
    }
    assert VERSION_RE.fullmatch(result["data"]["version"])
    for secret in (
        EMAIL_ID,
        PHONE,
        LAST_NAME,
        OTHER_CONTACT,
        OTHER_CUSTOMER,
        OTHER_EMAIL_ID,
        OTHER_PHONE,
        "HD-00002",
        "APP-SEED-0002",
        SESSION_TOKEN,
    ):
        assert secret not in raw
    assert [r.path for r in site.requests] == [GET_PROFILE]
    assert "idempotency-key" not in site.requests[0].headers


# --- E2E-28: allow-listed updates, persistence and forbidden fields -------------------------


async def test_allowed_update_display_name_and_contact_preference_persisted(
    client: FrappeClient, site: FakeSite
) -> None:
    prof = verify_profile(client, site)
    v1 = profile_version_of(prof.modified)
    ledger = KeyLedger()

    first = loads(
        await update_profile_field(
            client, ledger, "display_name", "  Updated Caller ", v1, clock=now_clock(site)
        )
    )
    assert first["status"] == "committed"
    v2 = first["data"]["version"]
    assert VERSION_RE.fullmatch(v2) and v2 != v1
    assert first["data"] == {
        "field": "display_name",
        "updated_value": "Updated Caller",
        "version": v2,
    }
    assert prof.display_name == "Updated Caller"
    assert len(ledger) == 0

    # Verification stays current after profile update: a second update on the new version works.
    second = loads(
        await update_profile_field(
            client, ledger, "contact_preference", "Email", v2, clock=now_clock(site)
        )
    )
    assert second["status"] == "committed"
    v3 = second["data"]["version"]
    assert second["data"] == {
        "field": "contact_preference",
        "updated_value": "Email",
        "version": v3,
    }
    reread = loads(await get_my_profile(client, clock=now_clock(site)))
    assert reread["data"]["display_name"] == "Updated Caller"
    assert reread["data"]["contact_preference"] == "Email"
    assert reread["data"]["version"] == v3
    assert (prof.email_id, prof.phone, prof.last_name) == (EMAIL_ID, PHONE, LAST_NAME)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("email_id", "evil@example.test"),
        ("phone", "+1-876-555-9999"),
        ("first_name", "Bypass"),
        ("last_name", "Bypass"),
        ("contact_id", OTHER_CONTACT),
        ("links", "Customer"),
        ("contact_preference", "SMS"),
        ("display_name", "line\nbreak"),
        ("display_name", "x" * 141),
        ("display_name", "   "),
    ],
)
async def test_forbidden_fields_and_values_refused_by_tool_without_write(
    client: FrappeClient, site: FakeSite, field: str, value: str
) -> None:
    prof = verify_profile(client, site)
    v1 = profile_version_of(prof.modified)
    result = loads(
        await update_profile_field(client, KeyLedger(), field, value, v1, clock=now_clock(site))
    )
    assert result == refusal("invalid_arguments")
    assert site.requests == []
    assert prof.display_name == DISPLAY_NAME
    assert prof.contact_preference == ""
    assert profile_version_of(prof.modified) == v1


async def test_forbidden_and_extra_fields_refused_by_fake_without_write(
    client: FrappeClient, site: FakeSite
) -> None:
    prof = verify_profile(client, site)
    v1 = profile_version_of(prof.modified)
    cases: list[dict[str, Any]] = [
        {"field": "email_id", "value": "x@example.test", "expected_version": v1},
        {"field": "first_name", "value": "X", "expected_version": v1},
        {"field": "last_name", "value": "X", "expected_version": v1},
        {"field": "contact_preference", "value": "SMS", "expected_version": v1},
        {"field": "display_name", "value": "line\nbreak", "expected_version": v1},
        {"field": "display_name", "value": "x" * 141, "expected_version": v1},
        {
            "field": "display_name",
            "value": "X",
            "expected_version": v1,
            "email_id": "x@example.test",
        },
        {"field": "display_name", "value": "X", "expected_version": v1, "links": []},
    ]
    for params in cases:
        outcome = await client.call("customer.update_profile_field", params)
        assert (outcome.http_status, outcome.code) == (400, "invalid_request"), params
    assert site.writes == 0
    assert prof.display_name == DISPLAY_NAME
    assert prof.email_id == EMAIL_ID


# --- Unverified, expired, invalidated, missing Contact, ended session -----------------------


async def test_unverified_expired_invalidated_and_missing_contact_refused_identically(
    client: FrappeClient, site: FakeSite
) -> None:
    prof = seed_profile(site)
    v1 = profile_version_of(prof.modified)
    ledger = KeyLedger()

    # Tool layer blocks unverified anonymous sessions without sending a request.
    assert loads(await get_my_profile(client, clock=now_clock(site))) == refusal(
        "profile_verification_required"
    )
    assert loads(
        await update_profile_field(
            client, ledger, "display_name", "Anon", v1, clock=now_clock(site)
        )
    ) == refusal("profile_verification_required")
    assert site.requests == []

    # Direct calls bypassing the tool gate: anonymous, expired, invalidated, and vanished Contact
    # all receive the identical 403 `policy_refused` response (no existence leak).
    def summary(outcome: Any) -> tuple[int | None, str, str | None, bool]:
        return (outcome.http_status, outcome.status, outcome.code, outcome.retryable)

    anon_read = await client.call("customer.get_my_profile")
    anon_write = await client.call(
        "customer.update_profile_field",
        {"field": "display_name", "value": "Anon", "expected_version": v1},
    )
    assert summary(anon_read) == summary(anon_write) == (403, "rejected", "policy_refused", False)

    # Expired verification (lagging runtime clock vs server clock).
    verify(client, site)
    site.sessions[SESSION_TOKEN].verification_expires_at = site.now + timedelta(minutes=30)
    site.now += timedelta(minutes=31)
    assert loads(await get_my_profile(client, clock=now_clock(site))) == refusal(
        "profile_verification_required"
    )
    expired_read = await client.call("customer.get_my_profile")
    assert summary(expired_read) == summary(anon_read)

    # Invalidated by an identifying staff change.
    verify(client, site)
    site.staff_edit_profile(CONTACT, identifying=True)
    invalidated_read = await client.call("customer.get_my_profile")
    assert summary(invalidated_read) == summary(anon_read)

    # Verified Contact removed.
    verify(client, site)
    site.remove_profile(CONTACT)
    gone_read = await client.call("customer.get_my_profile")
    assert summary(gone_read) == summary(anon_read)
    assert site.writes == 0


async def test_ended_session_refuses_profile_tools_client_and_server_side(
    client: FrappeClient, site: FakeSite
) -> None:
    prof = verify_profile(client, site)
    v1 = profile_version_of(prof.modified)
    site.sessions[SESSION_TOKEN].state = "ended"
    # Server answers 401 `session_expired`; client ends the local context.
    first = loads(await get_my_profile(client, clock=now_clock(site)))
    assert first == refusal("session_expired")
    assert client.session.ended
    sent = len(site.requests)
    # Subsequent tool calls refuse locally as `session_ended` without sending anything.
    assert loads(await get_my_profile(client, clock=now_clock(site))) == refusal("session_ended")
    assert loads(
        await update_profile_field(
            client, KeyLedger(), "display_name", "Ended", v1, clock=now_clock(site)
        )
    ) == refusal("session_ended")
    assert len(site.requests) == sent


# --- Cross-contact requests refused identically ---------------------------------------------


async def test_cross_contact_requests_refused_identically_without_existence_leak(
    client: FrappeClient, site: FakeSite
) -> None:
    prof = verify_profile(client, site)
    other = site.profiles[OTHER_CONTACT]
    v1 = profile_version_of(prof.modified)
    responses = []
    for target in (OTHER_CONTACT, "CONT-DOES-NOT-EXIST"):
        for extra in (
            {"contact_id": target},
            {"contact": target},
            {"customer_id": OTHER_CUSTOMER},
        ):
            read_outcome = await client.call("customer.get_my_profile", extra)
            write_outcome = await client.call(
                "customer.update_profile_field",
                {"field": "display_name", "value": "Cross", "expected_version": v1, **extra},
            )
            for out in (read_outcome, write_outcome):
                assert (out.http_status, out.status, out.code, out.retryable) == (
                    400,
                    "rejected",
                    "invalid_request",
                    False,
                )
                responses.append((out.http_status, out.status, out.code, out.retryable))
    assert len(set(responses)) == 1
    assert other.display_name == "Other"
    assert prof.display_name == DISPLAY_NAME
    assert site.writes == 0


# --- Role, session credential & HTTP verb enforcement ---------------------------------------


async def test_profile_methods_require_receptionist_role_and_valid_session(
    site: FakeSite, client: FrappeClient, trusted: FrappeClient
) -> None:
    prof = verify_profile(client, site)
    v1 = profile_version_of(prof.modified)
    # Trusted runtime and staff principals are refused (403 forbidden).
    site.add_principal("staff-k", "staff-s", "staff@example.test", "Agent", "System Manager")
    staff_cred = ApiCredential("staff@example.test", Secret("staff-k"), Secret("staff-s"))
    async with FrappeClient(BASE_URL, staff_cred, transport=site.transport()) as staff:
        for caller in (trusted, staff):
            r = await caller.call("customer.get_my_profile")
            w = await caller.call(
                "customer.update_profile_field",
                {"field": "display_name", "value": "X", "expected_version": v1},
            )
            assert (r.http_status, r.code) == (403, "forbidden")
            assert (w.http_status, w.code) == (403, "forbidden")
    # Missing or unknown session credential -> 401 unauthenticated.
    async with FrappeClient(
        BASE_URL,
        ApiCredential(
            "ai-receptionist",
            Secret("MARKER-receptionist-key"),
            Secret("MARKER-receptionist-secret"),
        ),
        session=SessionContext(Secret("unknown.token")),
        transport=site.transport(),
    ) as bad:
        assert (await bad.call("customer.get_my_profile")).code == "unauthenticated"
    assert site.writes == 0


# --- Version conflict & 409 operation_in_progress without retry loops -----------------------


async def test_stale_version_conflict_without_write_and_no_retry_loop(
    client: FrappeClient, site: FakeSite
) -> None:
    prof = verify_profile(client, site)
    v1 = profile_version_of(prof.modified)
    ledger = KeyLedger()

    # Concurrent non-identifying staff edit moves version; verification stays current.
    site.staff_edit_profile(CONTACT, display_name="Staff Edited")
    conflict = loads(
        await update_profile_field(
            client, ledger, "display_name", "Stale Write", v1, clock=now_clock(site)
        )
    )
    assert conflict == refusal("version_conflict", message=PROFILE_VERSION_CONFLICT_MESSAGE)
    assert len(site.requests) == 1  # no retry loop
    assert prof.display_name == "Staff Edited"
    assert site.writes == 0
    assert len(ledger) == 0

    # Re-read the profile, then update using the fresh version.
    fresh = loads(await get_my_profile(client, clock=now_clock(site)))
    v2 = fresh["data"]["version"]
    assert v2 != v1
    committed = loads(
        await update_profile_field(
            client, ledger, "display_name", "Fresh Write", v2, clock=now_clock(site)
        )
    )
    assert committed["status"] == "committed"
    assert prof.display_name == "Fresh Write"

    # Using v2 again after the own update committed is also a version_conflict without write.
    again = loads(
        await update_profile_field(
            client, ledger, "display_name", "Again", v2, clock=now_clock(site)
        )
    )
    assert again == refusal("version_conflict", message=PROFILE_VERSION_CONFLICT_MESSAGE)
    assert prof.display_name == "Fresh Write"
    assert site.writes == 1


async def test_operation_in_progress_reported_without_retry_loop_and_keeps_key(
    client: FrappeClient, site: FakeSite
) -> None:
    prof = verify_profile(client, site)
    v1 = profile_version_of(prof.modified)
    ledger = KeyLedger()
    site.method_errors["ai_call_center.api.customer.update_profile_field"] = "operation_in_progress"

    refused = loads(
        await update_profile_field(
            client, ledger, "display_name", "Contended", v1, clock=now_clock(site)
        )
    )
    assert refused == refusal("operation_in_progress")
    assert len(site.requests) == 1  # reported without retry loop
    assert len(ledger) == 1  # retryable: key kept for caller's next attempt
    assert prof.display_name == DISPLAY_NAME

    site.method_errors.clear()
    retried = loads(
        await update_profile_field(
            client, ledger, "display_name", "Contended", v1, clock=now_clock(site)
        )
    )
    assert retried["status"] == "committed"
    assert len(site.requests) == 2
    assert (
        site.requests[0].headers["idempotency-key"] == site.requests[1].headers["idempotency-key"]
    )
    assert len(ledger) == 0


# --- Idempotent replay, conflict and replay after verification lost -------------------------


async def test_replay_returns_stored_result_and_changed_body_conflicts(
    client: FrappeClient, site: FakeSite
) -> None:
    prof = verify_profile(client, site)
    v1 = profile_version_of(prof.modified)
    ledger = KeyLedger()

    # Uncertain outcome (pending) keeps the key; retry replays without a second write.
    site.write_status = "pending"
    pending = loads(
        await update_profile_field(
            client, ledger, "display_name", "Replayed Name", v1, clock=now_clock(site)
        )
    )
    assert pending == {
        "status": "pending",
        "message": UNCERTAIN_MESSAGE,
        "operation_id": "AIOP-00001",
    }
    site.finalize_operations()
    site.write_status = "committed"
    replayed = loads(
        await update_profile_field(
            client, ledger, "display_name", "Replayed Name", v1, clock=now_clock(site)
        )
    )
    assert replayed["status"] == "committed"
    assert replayed["data"]["updated_value"] == "Replayed Name"
    keys = [r.headers["idempotency-key"] for r in site.requests if r.path == UPDATE_PROFILE]
    assert len(keys) == 2 and keys[0] == keys[1]
    assert site.writes == 1

    # Direct client replay with same key and changed body -> 409 idempotency_conflict.
    conflict = await client.call(
        "customer.update_profile_field",
        {"field": "display_name", "value": "Different", "expected_version": v1},
        idempotency_key=keys[0],
    )
    assert (conflict.http_status, conflict.code) == (409, "idempotency_conflict")
    assert site.writes == 1

    # Lost-response transport failure on keyed call -> client retries once with same key.
    v2 = replayed["data"]["version"]
    site.fail_after.append(httpx2.ReadTimeout("lost"))
    recovered = loads(
        await update_profile_field(
            client, ledger, "contact_preference", "Phone", v2, clock=now_clock(site)
        )
    )
    assert recovered["status"] == "committed"
    assert recovered["data"]["updated_value"] == "Phone"
    assert site.writes == 2

    # Replay after verification is lost -> 403 policy_refused, no operation_id or data.
    site.invalidate_verification(CONTACT)
    lost_verif = await client.call(
        "customer.update_profile_field",
        {"field": "display_name", "value": "Replayed Name", "expected_version": v1},
        idempotency_key=keys[0],
    )
    assert (lost_verif.http_status, lost_verif.code) == (403, "policy_refused")
    assert lost_verif.operation_id is None and lost_verif.data == {}


# --- Malformed server responses & §2.1 error table ------------------------------------------


async def test_invalid_server_payload_and_every_error_code_are_model_safe(
    client: FrappeClient, site: FakeSite
) -> None:
    prof = verify_profile(client, site)
    v1 = profile_version_of(prof.modified)
    # Invalid get_my_profile payload (missing version / bad preference) -> invalid_response.
    site.raw_response = httpx2.Response(
        200,
        json={
            "message": {
                "status": "ok",
                "correlation_id": "c" * 8,
                "data": {"contact_id": CONTACT},
            }
        },
    )
    assert loads(await get_my_profile(client, clock=now_clock(site))) == {
        "status": "failed",
        "code": "invalid_response",
        "retryable": False,
        "message": CLIENT_CODES["invalid_response"],
    }
    # Invalid update_profile_field committed payload -> unknown (keeps key).
    ledger = KeyLedger()
    site.raw_response = httpx2.Response(
        200,
        json={"message": {"status": "committed", "correlation_id": "c" * 8, "data": {}}},
    )
    assert loads(
        await update_profile_field(client, ledger, "display_name", "X", v1, clock=now_clock(site))
    ) == {"status": "unknown", "message": UNCERTAIN_MESSAGE}
    assert len(ledger) == 1
    site.raw_response = None

    # Every §2.1 error code maps cleanly without leaking internals.
    for code, (_, status, retryable) in ERRORS.items():
        if code in ("session_expired", "policy_refused"):
            continue  # policy_refused on a profile call: tests/test_idle_verification.py
        site.forced_error = code
        out = loads(
            await update_profile_field(
                client, KeyLedger(), "display_name", "X", v1, clock=now_clock(site)
            )
        )
        expected_msg = (
            PROFILE_VERSION_CONFLICT_MESSAGE
            if code == "version_conflict"
            else ERROR_CODES[code].model_message
        )
        assert out == {
            "status": status,
            "code": code,
            "retryable": retryable,
            "message": expected_msg,
        }
    site.forced_error = None


# --- owner decision: the Contact identifier is not disclosed to the model's context --------------


async def test_profile_tool_results_never_carry_the_contact_identifier(
    client: FrappeClient, site: FakeSite
) -> None:
    seed_booking(site)
    prof = verify_profile(client, site)
    v1 = profile_version_of(prof.modified)
    read = await get_my_profile(client, clock=now_clock(site))
    updated = await update_profile_field(
        client, KeyLedger(), "display_name", "Updated Caller", v1, clock=now_clock(site)
    )
    for raw in (read, updated):
        assert loads(raw)["status"] in ("ok", "committed")
        assert "contact_id" not in raw and CONTACT not in raw
    # The server still sent it (the validation of the reply is unchanged): only the projection
    # that reaches the model drops it.
    assert any(r.path == GET_PROFILE for r in site.requests)
