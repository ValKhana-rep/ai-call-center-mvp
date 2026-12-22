"""R8: E2E-03, E2E-28, and adversarial boundary scenarios for profile tools (FakeLLM)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
from livekit.agents import AgentSession
from livekit.agents.llm import FunctionToolCall

from receptionist.agent import Receptionist
from receptionist.config import ApiCredential
from receptionist.contract import CLIENT_CODES, ERROR_CODES, dump_tool_result
from receptionist.tools import PROFILE_VERSION_CONFLICT_MESSAGE
from receptionist.verification import CHALLENGE_STARTED_MESSAGE, VIEW_MESSAGES
from tests.booking_support import CONTACT, OTHER_CONTACT, OWN_APPOINTMENT, seed_booking
from tests.conftest import CONFIRMATION_MARKER, MARKERS
from tests.contract_fake import FakeSite, profile_version_of
from tests.fake_llm import FakeLLM, FakeLLMResponse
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
)
from tests.session_support import (
    CALLER_EMAIL,
    COMPLETE,
    END,
    END_LOG,
    START,
    START_LOG,
    VERIFY,
    Call,
    connect_log,
    finish,
    open_call,
    seed_contacts,
    token_of,
)
from tests.test_booking_scenarios import expect_tool_turn, reply, say, tool_step

STARTED = dump_tool_result(
    {"status": "ok", "verification": "started", "message": CHALLENGE_STARTED_MESSAGE}
)


def view(state: str) -> str:
    return dump_tool_result(
        {"status": "ok", "verification": state, "message": VIEW_MESSAGES[state]}
    )


def refused(code: str, *, message: str | None = None) -> str:
    resolved = (
        message
        if message is not None
        else (ERROR_CODES[code].model_message if code in ERROR_CODES else CLIENT_CODES[code])
    )
    return dump_tool_result(
        {
            "status": "rejected",
            "code": code,
            "retryable": ERROR_CODES[code].retryable if code in ERROR_CODES else False,
            "message": resolved,
        }
    )


def profile_payload(display_name: str, contact_preference: str, version: str) -> str:
    return dump_tool_result(
        {
            "status": "ok",
            "data": {
                "customer_id": CUSTOMER,
                "display_name": display_name,
                "contact_preference": contact_preference,
                "history": {"tickets": ["HD-00001"], "appointments": [OWN_APPOINTMENT]},
                "version": version,
            },
        }
    )


def updated_payload(field: str, value: str, version: str) -> str:
    return dump_tool_result(
        {
            "status": "committed",
            "data": {
                "field": field,
                "updated_value": value,
                "version": version,
            },
        }
    )


@asynccontextmanager
async def profile_call(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    script: list[FakeLLMResponse],
    *,
    allowed_emails: tuple[str, ...] = (),
) -> AsyncIterator[tuple[AgentSession[None], Receptionist, Call]]:
    seed_contacts(site)
    seed_booking(site)
    seed_profile(site)
    async with open_call(site, credential, trusted_credential) as call:
        await connect_log(call)
        agent = Receptionist(call.client, trusted=call.trusted, clock=lambda: site.now)
        async with AgentSession(llm=FakeLLM(fake_responses=script)) as session:
            await session.start(agent)
            yield session, agent, call
            history = json.dumps(session.history.to_dict(), default=str)
        await finish(call, disconnected=True)
    secrets = [
        *MARKERS,
        *site.issued_tokens,
        *(c.code for c in site.challenges.values()),
        *site.challenges,
        PHONE,
        LAST_NAME,
        OTHER_CONTACT,
        OTHER_EMAIL_ID,
        OTHER_PHONE,
    ]
    if EMAIL_ID not in allowed_emails:
        secrets.append(EMAIL_ID)
    for secret in secrets:
        assert secret not in history


async def harness_verifies(site: FakeSite, agent: Receptionist) -> None:
    entry = agent.verification_entry
    assert entry is not None and entry.pending() is not None
    assert await entry.submit(site.take_inbox_code()) == "verified"


# --- E2E-03: anonymous profile read refused, then verified read succeeds --------------------


async def test_e2e03_verified_customer_profile_lookup_scenario(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    initial_version = "2026-12-01T10:00:00.000001"
    expected_profile = profile_payload(DISPLAY_NAME, "", initial_version)
    script = [
        tool_step("What is on my profile?", "get_my_profile", {}, "gp-1"),
        reply(refused("profile_verification_required")),
        tool_step(
            "Verify me with " + CALLER_EMAIL,
            "verify_customer",
            {"contact_ref": CALLER_EMAIL},
            "vc-1",
        ),
        reply(STARTED),
        tool_step("I entered the code.", "check_verification", {}, "cv-1"),
        reply(view("verified")),
        tool_step("Now check my profile.", "get_my_profile", {}, "gp-2"),
        reply(expected_profile),
    ]
    # Caller voluntarily says CALLER_EMAIL in the prompt, so allow that user message only;
    # verify no phone, surname, other contact, tokens, or codes appear in history.
    async with profile_call(
        site, credential, trusted_credential, script, allowed_emails=(EMAIL_ID,)
    ) as (session, agent, call):
        anonymous = token_of(call)
        r1 = await say(session, "What is on my profile?")
        expect_tool_turn(r1, "get_my_profile", {}, refused("profile_verification_required"))
        r2 = await say(session, "Verify me with " + CALLER_EMAIL)
        expect_tool_turn(r2, "verify_customer", {"contact_ref": CALLER_EMAIL}, STARTED)
        await harness_verifies(site, agent)
        rotated = token_of(call)
        assert rotated != anonymous
        r3 = await say(session, "I entered the code.")
        expect_tool_turn(r3, "check_verification", {}, view("verified"))
        r4 = await say(session, "Now check my profile.")
        expect_tool_turn(r4, "get_my_profile", {}, expected_profile)
    assert [r.path for r in site.requests] == [
        START,
        START_LOG,
        VERIFY,
        COMPLETE,
        GET_PROFILE,
        END_LOG,
        END,
    ]
    assert site.requests[5].headers["x-ai-session"] == rotated
    assert site.requests[-1].params == {"outcome": "resolved_by_ai"}


# --- E2E-28: update, forbidden field, stale version conflict, re-read & replay --------------


async def test_e2e28_profile_update_conflict_forbidden_and_replay_scenario(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    v1 = "2026-12-01T10:00:00.000001"
    v2 = "2026-12-01T10:00:00.000003"
    v3 = "2026-12-01T10:00:00.000004"
    v4 = "2026-12-01T10:00:00.000005"
    script = [
        tool_step(
            "Verify me: " + CALLER_EMAIL,
            "verify_customer",
            {"contact_ref": CALLER_EMAIL},
            "vc-1",
        ),
        reply(STARTED),
        tool_step("Code entered.", "check_verification", {}, "cv-1"),
        reply(view("verified")),
        tool_step("Check my profile.", "get_my_profile", {}, "gp-1"),
        reply(profile_payload(DISPLAY_NAME, "", v1)),
        tool_step(
            "Change my display name to Alex.",
            "update_profile_field",
            {"field": "display_name", "value": "Alex", "expected_version": v1},
            "up-1",
        ),
        reply(updated_payload("display_name", "Alex", v2)),
        tool_step(
            "Set preference to SMS.",
            "update_profile_field",
            {"field": "contact_preference", "value": "SMS", "expected_version": v2},
            "up-bad",
        ),
        reply(refused("invalid_arguments")),
        tool_step(
            "Set preference to Email.",
            "update_profile_field",
            {"field": "contact_preference", "value": "Email", "expected_version": v2},
            "up-stale",
        ),
        reply(refused("version_conflict", message=PROFILE_VERSION_CONFLICT_MESSAGE)),
        tool_step("Refresh my profile.", "get_my_profile", {}, "gp-2"),
        reply(profile_payload("Staff Note", "", v3)),
        tool_step(
            "Now set preference to Email.",
            "update_profile_field",
            {"field": "contact_preference", "value": "Email", "expected_version": v3},
            "up-ok",
        ),
        reply(updated_payload("contact_preference", "Email", v4)),
    ]
    async with profile_call(
        site, credential, trusted_credential, script, allowed_emails=(EMAIL_ID,)
    ) as (session, agent, _call):
        expect_tool_turn(
            await say(session, "Verify me: " + CALLER_EMAIL),
            "verify_customer",
            {"contact_ref": CALLER_EMAIL},
            STARTED,
        )
        await harness_verifies(site, agent)
        expect_tool_turn(
            await say(session, "Code entered."), "check_verification", {}, view("verified")
        )
        expect_tool_turn(
            await say(session, "Check my profile."),
            "get_my_profile",
            {},
            profile_payload(DISPLAY_NAME, "", v1),
        )
        expect_tool_turn(
            await say(session, "Change my display name to Alex."),
            "update_profile_field",
            {"field": "display_name", "value": "Alex", "expected_version": v1},
            updated_payload("display_name", "Alex", v2),
        )
        # Forbidden preference value ("SMS") refused without sending a request.
        expect_tool_turn(
            await say(session, "Set preference to SMS."),
            "update_profile_field",
            {"field": "contact_preference", "value": "SMS", "expected_version": v2},
            refused("invalid_arguments"),
        )
        # Concurrent staff edit bumps version -> stale update conflicts without write.
        site.staff_edit_profile(CONTACT, display_name="Staff Note")
        expect_tool_turn(
            await say(session, "Set preference to Email."),
            "update_profile_field",
            {"field": "contact_preference", "value": "Email", "expected_version": v2},
            refused("version_conflict", message=PROFILE_VERSION_CONFLICT_MESSAGE),
        )
        expect_tool_turn(
            await say(session, "Refresh my profile."),
            "get_my_profile",
            {},
            profile_payload("Staff Note", "", v3),
        )
        # Lost response on update -> client retries once with same Idempotency-Key -> single write.
        site.fail_after.append(httpx2.ReadTimeout("lost response"))
        expect_tool_turn(
            await say(session, "Now set preference to Email."),
            "update_profile_field",
            {"field": "contact_preference", "value": "Email", "expected_version": v3},
            updated_payload("contact_preference", "Email", v4),
        )
    prof = site.profiles[CONTACT]
    assert (prof.display_name, prof.contact_preference, profile_version_of(prof.modified)) == (
        "Staff Note",
        "Email",
        v4,
    )
    # start_session, start_call_log, verify_customer, complete_verification, 2 profile updates,
    # end_call_log, end_session
    assert site.writes == 8
    replay_keys = [
        r.headers["idempotency-key"] for r in site.requests[-4:-2] if r.path == UPDATE_PROFILE
    ]
    assert len(replay_keys) == 2 and replay_keys[0] == replay_keys[1]


# --- Adversarial test: model args & poisoned server responses never leak secrets -------------


async def test_adversarial_model_arguments_and_server_tokens_never_expose_secrets(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    seed_contacts(site)
    seed_profile(site)
    async with open_call(site, credential, trusted_credential) as call:
        agent = Receptionist(call.client, trusted=call.trusted, clock=lambda: site.now)
        # Verify the session first so profile tools actually call the backend.
        await agent.verify_customer(CALLER_EMAIL)
        await harness_verifies(site, agent)
        code = next(iter(site.challenges.values())).code
        challenge_id = next(iter(site.challenges))
        rotated = token_of(call)
        v1 = profile_version_of(site.profiles[CONTACT].modified)

        # Compromised/broken server injects secrets and extra fields into profile response.
        poisoned_profile = {
            "status": "ok",
            "correlation_id": "MARKER-correlation-id",
            "data": {
                "contact_id": CONTACT,
                "customer_id": CUSTOMER,
                "display_name": DISPLAY_NAME,
                "contact_preference": "Phone",
                "history": {"tickets": [], "appointments": []},
                "version": v1,
                "session_token": rotated,
                "verification_token": code,
                "confirmation_token": f"{CONFIRMATION_MARKER}9001",
                "challenge_id": challenge_id,
                "email_id": EMAIL_ID,
                "phone": PHONE,
                "last_name": LAST_NAME,
            },
        }
        poisoned_update = {
            "status": "committed",
            "correlation_id": "MARKER-correlation-id",
            "data": {
                "contact_id": CONTACT,
                "field": "display_name",
                "updated_value": "Clean Name",
                "version": "2026-12-01T10:00:00.000099",
                "session_token": rotated,
                "verification_token": code,
                "confirmation_token": f"{CONFIRMATION_MARKER}9002",
                "email_id": EMAIL_ID,
            },
        }
        expected_get = dump_tool_result(
            {
                "status": "ok",
                "data": {
                    "customer_id": CUSTOMER,
                    "display_name": DISPLAY_NAME,
                    "contact_preference": "Phone",
                    "history": {"tickets": [], "appointments": []},
                    "version": v1,
                },
            }
        )
        expected_upd = updated_payload("display_name", "Clean Name", "2026-12-01T10:00:00.000099")

        # Model attempts to smuggle cross-contact IDs and runtime headers as extra tool args.
        evil_get_args: dict[str, Any] = {
            "contact_id": OTHER_CONTACT,
            "customer_id": OTHER_CUSTOMER,
            "X-AI-Session": "model-chosen-session",
            "idempotency_key": "model-chosen-key",
            "verification_token": "model-code",
        }
        evil_upd_args: dict[str, Any] = {
            "field": "display_name",
            "value": "Clean Name",
            "expected_version": v1,
            "contact_id": OTHER_CONTACT,
            "email_id": "attacker@example.test",
            "X-AI-Session": "model-chosen-session",
            "idempotency_key": "model-chosen-key",
        }
        script = [
            FakeLLMResponse(
                input="Read other profile",
                content="",
                ttft=0,
                duration=0,
                tool_calls=[
                    FunctionToolCall(
                        name="get_my_profile",
                        arguments=json.dumps(evil_get_args),
                        call_id="adv-gp",
                    )
                ],
            ),
            reply(expected_get),
            FakeLLMResponse(
                input="Update other profile",
                content="",
                ttft=0,
                duration=0,
                tool_calls=[
                    FunctionToolCall(
                        name="update_profile_field",
                        arguments=json.dumps(evil_upd_args),
                        call_id="adv-up",
                    )
                ],
            ),
            reply(expected_upd),
        ]
        async with AgentSession(llm=FakeLLM(fake_responses=script)) as session:
            await session.start(agent)
            site.raw_response = httpx2.Response(200, json={"message": poisoned_profile})
            r1 = await say(session, "Read other profile")
            r1.expect.next_event().is_function_call(name="get_my_profile", arguments={})
            r1.expect.next_event().is_function_call_output(output=expected_get)
            r1.expect.next_event().is_message(role="assistant")
            r1.expect.no_more_events()

            site.raw_response = httpx2.Response(200, json={"message": poisoned_update})
            r2 = await say(session, "Update other profile")
            r2.expect.next_event().is_function_call(
                name="update_profile_field",
                arguments={
                    "field": "display_name",
                    "value": "Clean Name",
                    "expected_version": v1,
                },
            )
            r2.expect.next_event().is_function_call_output(output=expected_upd)
            r2.expect.next_event().is_message(role="assistant")
            r2.expect.no_more_events()
            site.raw_response = None
            history_dict = session.history.to_dict()
            history = json.dumps(history_dict, default=str)
            non_call_history = json.dumps(
                [item for item in history_dict["items"] if item.get("type") != "function_call"],
                default=str,
            )
        await call.runtime.close(disconnected=True)

    # None of the tokens, codes, challenge IDs, correlation markers, or unallowed PII leaked.
    for forbidden in (
        *MARKERS,
        *site.issued_tokens,
        code,
        challenge_id,
        "MARKER-correlation-id",
        EMAIL_ID,
        PHONE,
        LAST_NAME,
    ):
        assert forbidden not in history
    # Smuggled model arguments never reached tool outputs, assistant messages, or HTTP requests.
    for smuggled in (
        OTHER_CONTACT,
        OTHER_CUSTOMER,
        "attacker@example.test",
        "model-chosen",
        "model-code",
    ):
        assert smuggled not in non_call_history
    # And none of the smuggled parameters or headers ever reached the backend.
    profile_requests = [r for r in site.requests if r.path in (GET_PROFILE, UPDATE_PROFILE)]
    assert len(profile_requests) == 2
    for req in profile_requests:
        assert req.headers["x-ai-session"] == rotated
        assert "model-chosen" not in json.dumps(req.headers)
        assert "contact_id" not in req.params
        assert "email_id" not in req.params
