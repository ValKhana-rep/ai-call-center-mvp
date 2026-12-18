"""R2 (d): secrets never leak; the model cannot set runtime headers; replay and conflict."""

from __future__ import annotations

import json
import logging
import pickle

import httpx2
import pytest
from livekit.agents import AgentSession, llm
from livekit.agents.llm import FunctionToolCall

from receptionist.agent import Receptionist
from receptionist.booking import BookingRuntime
from receptionist.config import ApiCredential
from receptionist.contract import ERROR_CODES, dump_tool_result, tool_result
from receptionist.frappe_client import FrappeClient
from receptionist.secrets import Secret
from receptionist.tools import (
    KeyLedger,
    create_ticket,
    escalate,
    get_my_profile,
    search_kb,
    update_profile_field,
)
from tests.booking_support import CONTACT, OWN_APPOINTMENT, OWN_VERSION, seed_booking, verify
from tests.conftest import CONFIRMATION_MARKER, MARKERS, SESSION_TOKEN
from tests.contract_fake import FakeSite, profile_version_of
from tests.fake_llm import FakeLLM, FakeLLMResponse
from tests.profile_support import seed_profile

PROBE = "testonly.journal_probe"
SERVER_TEXT_MARKER = "MARKER-server-error-text"
CORRELATION_MARKER = "MARKER-correlation-id"


SLOT_1400 = "slot-20261202-1400-sunrise-sound-bath"
SLOT_0900 = "slot-20261202-0900-sunrise-sound-bath"


def assert_no_marker(text: str) -> None:
    for marker in MARKERS:
        assert marker not in text


def tool_schemas(agent: Receptionist) -> str:
    ctx = llm.ToolContext(agent.tools)
    schemas = [
        llm.utils.build_legacy_openai_schema(t)
        for t in ctx.function_tools.values()
        if isinstance(t, llm.FunctionTool)
    ]
    assert len(schemas) == len(ctx.function_tools)
    return json.dumps(schemas)


# --- replay and conflict (journal semantics through the client) -----------------------------


async def test_replay_with_the_same_key_returns_the_stored_result(
    client: FrappeClient, site: FakeSite
) -> None:
    first = await client.call(PROBE, {"title": "Synthetic replay"}, idempotency_key="rk-1")
    again = await client.call(PROBE, {"title": "Synthetic replay"}, idempotency_key="rk-1")
    assert first.status == again.status == "committed"
    assert again.operation_id == first.operation_id
    assert again.data == first.data == {"note": "NOTE-0001", "title": "Synthetic replay"}
    assert site.writes == 1


async def test_same_key_different_payload_is_an_idempotency_conflict(
    client: FrappeClient, site: FakeSite
) -> None:
    await client.call(PROBE, {"title": "Synthetic original"}, idempotency_key="rk-2")
    conflict = await client.call(PROBE, {"title": "Synthetic changed"}, idempotency_key="rk-2")
    assert (conflict.http_status, conflict.status, conflict.code) == (
        409,
        "rejected",
        "idempotency_conflict",
    )
    assert tool_result(conflict) == {
        "status": "rejected",
        "code": "idempotency_conflict",
        "retryable": False,
        "message": ERROR_CODES["idempotency_conflict"].model_message,
    }
    assert site.writes == 1


# --- the model cannot set X-AI-Session or the idempotency key --------------------------------


# The model-safe arguments the contract allows per tool (docs/12 §2); everything else (session,
# idempotency key, credentials, priority, team, assignee, owner) is runtime- or server-owned.
TOOL_ARGUMENTS = {
    "search_kb": ["query"],
    "create_ticket": ["category", "issue", "summary"],
    "escalate": ["category", "existing_ticket_id", "request_type", "summary"],
    # Booking (docs/12 §2): the confirmation token, the session and the customer are runtime- or
    # server-owned; `confirm_booking_choice` is not a model tool at all.
    "find_slots": ["local_date", "resource_id", "service_code"],
    "get_my_appointments": ["date"],
    "propose_booking": ["action", "appointment_id", "expected_version", "reason", "slot_id"],
    "book": ["slot_id"],
    "reschedule": ["appointment_id", "expected_version", "new_slot_id"],
    "cancel": ["appointment_id", "expected_version", "reason"],
    # Dining (S3-1): a table request, never an Appointment; no customer or ticket reference.
    "request_table": ["local_date", "local_time", "notes", "outlet_code", "party_size"],
    # Rooms (S3-1): a room-stay request, never an Appointment; no customer or ticket reference.
    "request_room_stay": ["check_in", "guests", "nights", "notes", "room_code"],
    # Verification (docs/12 §1.5): only the caller's contact reference. The challenge ID, the code,
    # `read_verification_token`, `complete_verification` and the session methods are runtime-only.
    "verify_customer": ["contact_ref"],
    "check_verification": [],
    # Profile (docs/12 §1.7): verified caller's own allow-listed fields; no contact/customer ID.
    "get_my_profile": [],
    "update_profile_field": ["expected_version", "field", "value"],
}


def test_tool_schema_exposes_only_business_arguments(client: FrappeClient) -> None:
    agent = Receptionist(client)
    ctx = llm.ToolContext(agent.tools)
    assert sorted(ctx.function_tools) == sorted(TOOL_ARGUMENTS)
    for name, arguments in TOOL_ARGUMENTS.items():
        tool = ctx.function_tools[name]
        assert isinstance(tool, llm.FunctionTool)
        schema = llm.utils.build_legacy_openai_schema(tool)
        assert sorted(schema["function"]["parameters"]["properties"]) == arguments
        text = json.dumps(schema).lower()
        for forbidden in (
            "session",
            "idempotency",
            "authorization",
            "token",
            "secret",
            "priority",
            "assignee",
            "owner",
            "team",
            "transferred",
            "confirmation_token",
            "confirm_booking_choice",
            "customer_id",
            "assign",
            "status",
            "challenge",
            "verification_token",
            "complete_verification",
            "read_verification",
            "start_session",
            "end_session",
        ):
            assert forbidden not in text, (name, forbidden)
    escalate = ctx.function_tools["escalate"]
    assert isinstance(escalate, llm.FunctionTool)
    request_type = llm.utils.build_legacy_openai_schema(escalate)["function"]["parameters"][
        "properties"
    ]["request_type"]
    assert request_type["enum"] == ["callback", "message", "transfer_simulated", "warm_transfer"]
    create = ctx.function_tools["create_ticket"]
    assert isinstance(create, llm.FunctionTool)
    category = llm.utils.build_legacy_openai_schema(create)["function"]["parameters"]["properties"][
        "category"
    ]
    # kb-tkt-2 `ticket_rules.CATEGORIES`: the closed server enum, nothing else.
    assert category["enum"] == ["faq", "booking", "billing_complaint", "ambiguous", "sensitive"]
    propose = ctx.function_tools["propose_booking"]
    assert isinstance(propose, llm.FunctionTool)
    action = llm.utils.build_legacy_openai_schema(propose)["function"]["parameters"]["properties"][
        "action"
    ]
    assert action["enum"] == ["book", "reschedule", "cancel"]
    update_profile = ctx.function_tools["update_profile_field"]
    assert isinstance(update_profile, llm.FunctionTool)
    profile_field = llm.utils.build_legacy_openai_schema(update_profile)["function"]["parameters"][
        "properties"
    ]["field"]
    assert profile_field["enum"] == ["display_name", "contact_preference"]


async def test_model_cannot_set_reserved_ticket_fields_or_runtime_headers(
    client: FrappeClient, site: FakeSite
) -> None:
    reserved = {
        "priority": "Urgent",
        "assignee": "model-chosen-assignee",
        "owner": "model-chosen-owner",
        "team": "model-chosen-team",
        "customer": "model-chosen-customer",
        "X-AI-Session": "model-chosen-session",
        "idempotency_key": "model-chosen-key",
    }
    fake = FakeLLM(
        fake_responses=[
            FakeLLMResponse(
                input="ticket with extras",
                content="",
                ttft=0,
                duration=0,
                tool_calls=[
                    FunctionToolCall(
                        name="create_ticket",
                        arguments=json.dumps(
                            {"category": "faq", "issue": "i", "summary": "s", **reserved}
                        ),
                        call_id="call-t",
                    ),
                    FunctionToolCall(
                        name="escalate",
                        arguments=json.dumps(
                            {"request_type": "callback", "summary": "s", **reserved}
                        ),
                        call_id="call-e",
                    ),
                ],
            )
        ]
    )
    async with AgentSession(llm=fake) as session:
        await session.start(Receptionist(client))
        await session.run(user_input="ticket with extras")
    assert sorted(json.dumps(r.params, sort_keys=True) for r in site.requests) == sorted(
        [
            json.dumps({"category": "faq", "issue": "i", "summary": "s"}, sort_keys=True),
            # escalate always sends its category; the model's default "ambiguous" is the value
            # sent when the model supplies none (the reserved fields are still dropped).
            json.dumps(
                {"request_type": "callback", "summary": "s", "category": "ambiguous"},
                sort_keys=True,
            ),
        ]
    )
    for sent in site.requests:
        assert sent.headers["x-ai-session"] == SESSION_TOKEN
        assert "model-chosen" not in json.dumps(sent.headers)
    # Priority came from the server's rule; nothing the model sent reached the tickets.
    assert sorted((t.priority, t.team) for t in site.tickets) == [
        ("High", "Front Desk"),  # escalation default
        ("Low", "Front Desk"),  # faq default
    ]
    assert "model-chosen" not in repr(site.tickets)


async def test_model_supplied_header_lookalikes_never_become_headers(
    client: FrappeClient, site: FakeSite
) -> None:
    # Extra tool arguments from the model: rejected by the tool schema or ignored; the runtime
    # still sends its own session token and the request never carries the model's values.
    fake = FakeLLM(
        fake_responses=[
            FakeLLMResponse(
                input="search with extras",
                content="",
                ttft=0,
                duration=0,
                tool_calls=[
                    FunctionToolCall(
                        name="search_kb",
                        arguments=json.dumps(
                            {
                                "query": "parking",
                                "X-AI-Session": "model-chosen-session",
                                "idempotency_key": "model-chosen-key",
                            }
                        ),
                        call_id="call-x",
                    )
                ],
            )
        ]
    )
    async with AgentSession(llm=fake) as session:
        await session.start(Receptionist(client))
        await session.run(user_input="search with extras")
    # Extra arguments are dropped by the tool's argument model; the tool ran with `query` only.
    assert [r.params for r in site.requests] == [{"query": "parking", "limit": "5"}]
    for sent in site.requests:
        assert sent.headers.get("x-ai-session") == SESSION_TOKEN
        assert "idempotency-key" not in sent.headers
        assert "model-chosen" not in json.dumps(sent.headers)
        assert "model-chosen" not in json.dumps(sent.params)


async def test_params_never_become_headers_in_the_client(
    client: FrappeClient, site: FakeSite
) -> None:
    outcome = await client.call(
        PROBE, {"title": "Synthetic", "X-AI-Session": "evil", "Idempotency-Key": "evil"}
    )
    sent = site.requests[0]
    assert sent.headers["x-ai-session"] == SESSION_TOKEN
    assert sent.headers["idempotency-key"] != "evil"
    # The server rejects the unknown body fields (docs/12 §2: reject unknown fields).
    assert (outcome.status, outcome.code) == ("rejected", "invalid_request")


# --- marker test: credentials and the session token never leak ------------------------------


async def test_markers_never_appear_in_logs_schemas_results_or_exceptions(
    client: FrappeClient,
    trusted: FrappeClient,
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    seen: list[str] = []

    # Successful, empty, error, transport-failure and malformed-response paths.
    seen.append(await search_kb(client, "opening hours"))
    seen.append(await search_kb(client, "nothing matches this"))
    site.forced_error = "unauthenticated"
    seen.append(await search_kb(client, "parking"))
    site.forced_error = None
    site.fail_before.append(httpx2.ConnectError(f"synthetic {SESSION_TOKEN}"))
    seen.append(await search_kb(client, "parking"))
    site.fail_before.extend([httpx2.ReadTimeout("x"), httpx2.ReadTimeout("x")])
    seen.append(dump_tool_result(tool_result(await client.call(PROBE, {"title": "t"}))))
    site.raw_response = httpx2.Response(500, text=f"Traceback ... {SESSION_TOKEN}")
    seen.append(await search_kb(client, "parking"))
    site.raw_response = None

    # Ticket tools: success, refusal, uncertain and client-blocked paths.
    ledger = KeyLedger()
    tool_results: list[str] = [
        await create_ticket(client, ledger, "general", "Synthetic issue", "Synthetic summary"),
        await escalate(client, ledger, "warm_transfer", "Synthetic summary"),
        await escalate(client, ledger, "callback", "Synthetic summary", "HD-00001"),
    ]
    site.write_status = "unknown"
    tool_results.append(await create_ticket(client, ledger, "general", "Other", "Other"))
    site.write_status = "committed"
    # Server error text and a correlation ID in an error envelope (extra keys a broken server
    # might add) never reach tool results.
    for http_status, body in (
        (
            403,
            {
                "status": "rejected",
                "code": "policy_refused",
                "correlation_id": CORRELATION_MARKER,
                "retryable": False,
                "message": SERVER_TEXT_MARKER,
                "exc": SERVER_TEXT_MARKER,
            },
        ),
        (
            200,
            {
                "status": "committed",
                "correlation_id": CORRELATION_MARKER,
                "operation_id": "AIOP-1",
                "data": {
                    "ticket_id": "HD-00002",
                    "handoff_status": "queued",
                    "debug": SERVER_TEXT_MARKER,
                    "status": SERVER_TEXT_MARKER * 40,
                },
            },
        ),
        (
            202,
            {
                "status": "unknown",
                "correlation_id": CORRELATION_MARKER,
                "error": SERVER_TEXT_MARKER,
            },
        ),
    ):
        site.raw_response = httpx2.Response(http_status, json={"message": body})
        tool_results.append(await create_ticket(client, KeyLedger(), "g", "i", "s"))
        tool_results.append(await escalate(client, KeyLedger(), "callback", "s"))
    site.raw_response = None
    for text in tool_results:
        assert SERVER_TEXT_MARKER not in text
        assert CORRELATION_MARKER not in text
    seen.extend(tool_results)

    # Booking tools and the runtime confirmation component: success, refusal, conflict,
    # uncertain and malformed-response paths (the confirmation token never leaves the runtime).
    seed_booking(site)
    verify(client, site)
    runtime = BookingRuntime(client, KeyLedger(), trusted, clock=lambda: site.now)
    assert runtime.confirmation is not None
    booking_results: list[str] = [
        await runtime.tools.find_slots("sunrise-sound-bath", "2026-12-02"),
        await runtime.tools.book(SLOT_1400),
        await runtime.tools.propose_booking("book", slot_id=SLOT_1400),
    ]
    view = runtime.confirmation.pending()
    assert view is not None
    seen.extend([repr(view), repr(runtime.store), repr(runtime.confirmation)])
    seen.append(await runtime.confirmation.record(view.ref, approved=True))
    seen.extend([repr(runtime.store), repr(runtime.confirmation.pending())])
    site.write_status = "unknown"
    booking_results.append(await runtime.tools.book(SLOT_1400))
    site.write_status = "committed"
    booking_results.append(await runtime.tools.book(SLOT_1400))
    # A new proposal waits for the open write: settle it first (the replay commits).
    site.finalize_operations()
    booking_results.append(await runtime.tools.book(SLOT_1400))
    booking_results.append(
        await runtime.tools.propose_booking(
            "reschedule",
            slot_id=SLOT_0900,
            appointment_id=OWN_APPOINTMENT,
            expected_version=OWN_VERSION,
        )
    )
    view = runtime.confirmation.pending()
    assert view is not None
    seen.append(await runtime.confirmation.record(view.ref, approved=True))
    site.staff_edit(OWN_APPOINTMENT)
    booking_results.append(await runtime.tools.reschedule(OWN_APPOINTMENT, SLOT_0900, OWN_VERSION))
    # A broken server echoing the confirmation token or server text in odd places.
    for http_status, body in (
        (
            200,
            {
                "status": "committed",
                "correlation_id": CORRELATION_MARKER,
                "data": {
                    "confirmation_token": f"{CONFIRMATION_MARKER}9999",
                    "display_summary": "Synthetic summary",
                    "expires_at": "2026-12-01T10:05:00-05:00",
                    "debug": SERVER_TEXT_MARKER,
                },
            },
        ),
        (
            200,
            {
                "status": "ok",
                "correlation_id": CORRELATION_MARKER,
                "data": {
                    "slots": [
                        {
                            "slot_id": "S-1",
                            "starts_at": "2026-12-02T09:00:00-05:00",
                            "ends_at": "2026-12-02T09:30:00-05:00",
                            "customer": SERVER_TEXT_MARKER,
                            "confirmation_token": f"{CONFIRMATION_MARKER}9998",
                        }
                    ],
                    "timezone": "America/Jamaica",
                },
            },
        ),
        (
            403,
            {
                "status": "rejected",
                "code": "policy_refused",
                "correlation_id": CORRELATION_MARKER,
                "retryable": False,
                "message": f"{SERVER_TEXT_MARKER} {CONFIRMATION_MARKER}9997",
            },
        ),
    ):
        site.raw_response = httpx2.Response(http_status, json={"message": body})
        booking_results.append(await runtime.tools.find_slots("sunrise-sound-bath", "2026-12-02"))
        booking_results.append(await runtime.tools.propose_booking("book", slot_id=SLOT_0900))
    site.raw_response = None
    view = runtime.confirmation.pending()
    if view is not None:
        seen.append(await runtime.confirmation.record(view.ref, approved=True))
    booking_results.append(await runtime.tools.book(SLOT_0900))
    for text in booking_results:
        assert SERVER_TEXT_MARKER not in text
        assert CORRELATION_MARKER not in text
    seen.extend(booking_results)
    # Sanity: confirmation tokens really travelled to the fake (in request bodies only).
    assert any(CONFIRMATION_MARKER in json.dumps(r.params) for r in site.requests)

    # Profile tools: success, conflict, uncertain, and poisoned server payloads.
    prof = seed_profile(site)
    prof_v1 = profile_version_of(prof.modified)
    prof_ledger = KeyLedger()
    profile_results: list[str] = [
        await get_my_profile(client),
        await update_profile_field(client, prof_ledger, "display_name", "Marker Check", prof_v1),
        await update_profile_field(client, prof_ledger, "display_name", "Stale Check", prof_v1),
    ]
    site.raw_response = httpx2.Response(
        200,
        json={
            "message": {
                "status": "ok",
                "correlation_id": CORRELATION_MARKER,
                "data": {
                    "contact_id": CONTACT,
                    "customer_id": "Demo Clinic - Patient A",
                    "display_name": "Safe",
                    "contact_preference": "Phone",
                    "history": {"tickets": [], "appointments": []},
                    "version": prof_v1,
                    "session_token": SESSION_TOKEN,
                    "verification_token": "999999",
                    "confirmation_token": f"{CONFIRMATION_MARKER}9996",
                    "debug": SERVER_TEXT_MARKER,
                },
            }
        },
    )
    profile_results.append(await get_my_profile(client))
    site.raw_response = None
    for text in profile_results:
        assert SERVER_TEXT_MARKER not in text
        assert CORRELATION_MARKER not in text
        assert "999999" not in text
    seen.extend(profile_results)

    # Tool schemas and object representations.
    seen.append(tool_schemas(Receptionist(client, trusted=trusted)))
    seen.append(repr(trusted))
    seen.append(repr(trusted_credential))
    seen.extend([repr(client), repr(credential), str(credential.api_secret), repr(client.session)])
    seen.append(f"{credential.api_key} {credential.api_secret!r} {client.session.token}")

    # Exceptions raised by the client and the secret wrapper.
    for action in (
        lambda: Secret(""),
        lambda: pickle.dumps(credential.api_secret),
    ):
        with pytest.raises((ValueError, TypeError)) as info:
            action()
        seen.extend([str(info.value), repr(info.value)])
    with pytest.raises(ValueError) as info:
        await client.call(PROBE, {"title": "t"}, idempotency_key="bad key with spaces")
    seen.extend([str(info.value), repr(info.value)])

    seen.extend(
        record.getMessage() + " " + json.dumps(record.__dict__, default=str)
        for record in caplog.records
    )
    assert caplog.records, "expected the client to log its calls"
    for text in seen:
        assert_no_marker(text)
    for record in caplog.records:
        assert SERVER_TEXT_MARKER not in record.getMessage() + json.dumps(
            record.__dict__, default=str
        )
    # Sanity: the markers were really sent where they belong.
    assert any(r.headers.get("x-ai-session") == SESSION_TOKEN for r in site.requests)
