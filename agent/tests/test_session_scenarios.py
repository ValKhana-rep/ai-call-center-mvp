"""R3 (e): scripted text-mode calls with a runtime-started session (FakeLLM; no network).

The FakeLLM answers only when the exact expected tool output reaches it, so each scenario asserts
the tool-call sequence and the results the model received. The caller's code is entered between
turns by the test harness through the non-LLM verification entry — never by model output — and the
session outcome comes from call evidence, never from what the model says.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

from livekit.agents import AgentSession

from receptionist.agent import Receptionist
from receptionist.config import ApiCredential
from receptionist.contract import CLIENT_CODES, ERROR_CODES, dump_tool_result
from receptionist.secrets import Secret
from receptionist.verification import CHALLENGE_STARTED_MESSAGE, VIEW_MESSAGES
from tests.booking_support import BOOK, CONFIRM, PROPOSE, seed_booking
from tests.conftest import MARKERS
from tests.contract_fake import FakeSite
from tests.fake_llm import FakeLLM, FakeLLMResponse
from tests.session_support import (
    CALLER_EMAIL,
    COMPLETE,
    END,
    KB,
    LOG,
    READ,
    START,
    VERIFY,
    Call,
    open_call,
    seed_contacts,
    token_of,
)
from tests.test_booking_scenarios import (
    booked,
    expect_tool_turn,
    harness_confirms,
    proposed,
    reply,
    say,
    tool_step,
)

MODEL_SAYS_RESOLVED = "Great, everything is resolved and you are all set."
STARTED = dump_tool_result(
    {"status": "ok", "verification": "started", "message": CHALLENGE_STARTED_MESSAGE}
)


def view(state: str) -> str:
    return dump_tool_result(
        {"status": "ok", "verification": state, "message": VIEW_MESSAGES[state]}
    )


def refused(code: str) -> str:
    message = ERROR_CODES[code].model_message if code in ERROR_CODES else CLIENT_CODES[code]
    return dump_tool_result(
        {"status": "rejected", "code": code, "retryable": False, "message": message}
    )


def kb_answer(site: FakeSite) -> str:
    article = site.articles[0]
    excerpt = " ".join(article.content.split())[:280]
    return dump_tool_result(
        {
            "status": "ok",
            "answer_available": True,
            "articles": [{"title": article.title, "excerpt": excerpt}],
        }
    )


@asynccontextmanager
async def call_with(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    script: list[FakeLLMResponse],
) -> AsyncIterator[tuple[AgentSession[None], Receptionist, Call]]:
    seed_contacts(site)
    seed_booking(site)
    async with open_call(site, credential, trusted_credential) as call:
        agent = Receptionist(call.client, trusted=call.trusted, clock=lambda: site.now)
        async with AgentSession(llm=FakeLLM(fake_responses=script)) as session:
            await session.start(agent)
            yield session, agent, call
            history = json.dumps(session.history.to_dict(), default=str)
        await call.runtime.close(disconnected=True)
    # Nothing secret reached the chat context: no credential (original or rotated), verification
    # code, challenge ID or trusted-runtime key.
    secrets = [*MARKERS, *site.issued_tokens, *(c.code for c in site.challenges.values())]
    for secret in [*secrets, *site.challenges]:
        assert secret not in history


async def harness_enters(agent: Receptionist, *, code: str | None = None) -> str:
    """The caller's device receives the code (simulated trusted channel) and the caller types it
    on the keypad; the harness drives the non-LLM entry. Returns the entry result."""
    entry = agent.verification_entry
    assert entry is not None and entry.pending() is not None
    delivered = await entry.simulated_delivery()
    assert isinstance(delivered, Secret)
    return await entry.submit(code if code is not None else delivered.reveal())


# --- (e1) anonymous call: session starts, KB answer, session ends with an evidence outcome -------


async def test_anonymous_call_answers_from_the_kb_and_ends_with_an_evidence_outcome(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    answer = kb_answer(site)
    script = [
        tool_step("When are you open?", "search_kb", {"query": "opening hours"}, "kb-1"),
        # The model claims more than the evidence shows; the outcome ignores model text.
        FakeLLMResponse(input=answer, content=MODEL_SAYS_RESOLVED, ttft=0, duration=0),
    ]
    async with call_with(site, credential, trusted_credential, script) as (session, _agent, call):
        result = await say(session, "When are you open?")
        expect_tool_turn(result, "search_kb", {"query": "opening hours"}, answer)
        anonymous = token_of(call)
        assert not call.client.session.is_verified(site.now)
    assert [r.path for r in site.requests] == [START, KB, LOG, END]
    assert site.requests[1].headers["x-ai-session"] == anonymous
    assert site.requests[3].params == {"outcome": "resolved_by_ai"}
    assert call.runtime.final_outcome == "resolved_by_ai"


async def test_unanswered_call_ends_unresolved_whatever_the_model_says(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    no_answer = dump_tool_result(
        {
            "status": "ok",
            "answer_available": False,
            "message": (
                "No matching information was found. Tell the caller you don't have that "
                "information and offer a ticket or a callback instead of guessing."
            ),
        }
    )
    script = [
        tool_step("Do you sell boats?", "search_kb", {"query": "boats"}, "kb-1"),
        FakeLLMResponse(input=no_answer, content=MODEL_SAYS_RESOLVED, ttft=0, duration=0),
    ]
    async with call_with(site, credential, trusted_credential, script) as (session, _agent, _c):
        result = await say(session, "Do you sell boats?")
        expect_tool_turn(result, "search_kb", {"query": "boats"}, no_answer)
    assert site.requests[-1].params == {"outcome": "unresolved"}


# --- (e2) caller verifies through the entry, then books with the rotated credential ------------


async def test_caller_verifies_on_the_keypad_then_books_with_the_rotated_credential(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    proposal = proposed("book", "Book consultation 2026-12-02 14:00-14:30 (America/Jamaica)")
    propose_args = {"action": "book", "slot_id": "slot-20261202-1400"}
    script = [
        tool_step(
            "I want to book. It's " + CALLER_EMAIL,
            "verify_customer",
            {"contact_ref": CALLER_EMAIL},
            "vc-1",
        ),
        reply(STARTED),
        tool_step("I entered the code.", "check_verification", {}, "cv-1"),
        reply(view("verified")),
        tool_step("The 2 pm consultation on 2 December.", "propose_booking", propose_args, "pb-1"),
        reply(proposal),
        tool_step("Yes, book it.", "book", {"slot_id": "slot-20261202-1400"}, "bk-1"),
        reply(booked(14)),
    ]
    async with call_with(site, credential, trusted_credential, script) as (session, agent, call):
        anonymous = token_of(call)
        result = await say(session, "I want to book. It's " + CALLER_EMAIL)
        expect_tool_turn(result, "verify_customer", {"contact_ref": CALLER_EMAIL}, STARTED)
        assert await harness_enters(agent) == "verified"
        rotated = token_of(call)
        assert rotated != anonymous
        result = await say(session, "I entered the code.")
        expect_tool_turn(result, "check_verification", {}, view("verified"))
        result = await say(session, "The 2 pm consultation on 2 December.")
        expect_tool_turn(result, "propose_booking", propose_args, proposal)
        await harness_confirms(agent)
        result = await say(session, "Yes, book it.")
        expect_tool_turn(result, "book", {"slot_id": "slot-20261202-1400"}, booked(14))
    assert [r.path for r in site.requests] == [
        START,
        VERIFY,
        READ,
        COMPLETE,
        PROPOSE,
        CONFIRM,
        BOOK,
        LOG,
        END,
    ]
    for request in site.requests[4:]:
        assert request.headers["x-ai-session"] == rotated  # never the anonymous credential
    assert site.appointments["APP-00003"].customer == "CONT-SYN-0001"
    assert site.requests[-1].params == {"outcome": "resolved_by_ai"}


# --- (e3) three wrong codes: lockout, then an unlinked ticket ---------------------------------


async def test_three_wrong_codes_lock_verification_and_the_model_offers_a_ticket(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    site.challenge_failure_limit = 3  # synthetic AI Settings value for this scenario
    ticket = dump_tool_result(
        {"status": "committed", "data": {"ticket_id": "HD-00001", "ticket_status": "Open"}}
    )
    ticket_args = {
        "category": "ambiguous",
        "issue": "Caller could not verify and wants help with their account.",
        "summary": "Verification was not possible; caller asked for follow-up.",
    }
    verify_args = {"contact_ref": CALLER_EMAIL}
    script = [
        tool_step("Check my account, " + CALLER_EMAIL, "verify_customer", verify_args, "vc-1"),
        reply(STARTED),
        tool_step("I typed the code three times.", "check_verification", {}, "cv-1"),
        reply(view("not_accepted")),
        tool_step("Send me another code.", "verify_customer", verify_args, "vc-2"),
        reply(refused("verification_unavailable")),
        tool_step("Then make a ticket.", "create_ticket", ticket_args, "ct-1"),
        reply(ticket),
    ]
    async with call_with(site, credential, trusted_credential, script) as (session, agent, call):
        result = await say(session, "Check my account, " + CALLER_EMAIL)
        expect_tool_turn(result, "verify_customer", verify_args, STARTED)
        entry = agent.verification_entry
        assert entry is not None
        delivered = await entry.simulated_delivery()
        assert delivered is not None
        bad = f"{(int(delivered.reveal()) + 7) % 1_000_000:06d}"
        assert [await entry.submit(bad) for _ in range(3)] == ["rejected"] * 3
        result = await say(session, "I typed the code three times.")
        expect_tool_turn(result, "check_verification", {}, view("not_accepted"))
        result = await say(session, "Send me another code.")
        expect_tool_turn(
            result, "verify_customer", verify_args, refused("verification_unavailable")
        )
        result = await say(session, "Then make a ticket.")
        expect_tool_turn(result, "create_ticket", ticket_args, ticket)
        assert not call.client.session.is_verified(site.now)
    assert site.tickets[0].customer is None  # unlinked: the caller was never verified
    assert site.verifications == 0
    assert next(iter(site.challenges.values())).outcome == "failed"
    assert site.requests[-1].params == {"outcome": "escalated"}


# --- (e4) session expiry mid-call: "session ended", no silent new session ------------------------


async def test_session_expiry_mid_call_reports_session_ended_and_starts_nothing_new(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    answer = kb_answer(site)
    script = [
        tool_step("When are you open?", "search_kb", {"query": "opening hours"}, "kb-1"),
        reply(answer),
        tool_step("And parking?", "search_kb", {"query": "parking"}, "kb-2"),
        reply(
            dump_tool_result(
                {
                    "answer_available": False,
                    "code": "session_expired",
                    "message": (
                        "No matching information was found. Tell the caller you don't have that "
                        "information and offer a ticket or a callback instead of guessing."
                    ),
                    "retryable": False,
                    "status": "rejected",
                }
            )
        ),
        tool_step(
            "Verify me, " + CALLER_EMAIL, "verify_customer", {"contact_ref": CALLER_EMAIL}, "vc-1"
        ),
        reply(refused("session_ended")),
        tool_step(
            "Book 2 pm then.",
            "propose_booking",
            {"action": "book", "slot_id": "slot-20261202-1400"},
            "pb-1",
        ),
        reply(refused("session_ended")),
    ]
    async with call_with(site, credential, trusted_credential, script) as (session, _agent, call):
        result = await say(session, "When are you open?")
        expect_tool_turn(result, "search_kb", {"query": "opening hours"}, answer)
        site.now += timedelta(minutes=61)  # the session's absolute lifetime passes
        await say(session, "And parking?")
        assert call.client.session.ended and call.runtime.state == "ended"
        result = await say(session, "Verify me, " + CALLER_EMAIL)
        expect_tool_turn(
            result, "verify_customer", {"contact_ref": CALLER_EMAIL}, refused("session_ended")
        )
        result = await say(session, "Book 2 pm then.")
        expect_tool_turn(
            result,
            "propose_booking",
            {"action": "book", "slot_id": "slot-20261202-1400"},
            refused("session_ended"),
        )
        assert await call.runtime.start() is False
    # One session for the whole call; nothing after the expiry except the refused KB read, and no
    # end_session for a session the server already ended.
    assert [r.path for r in site.requests] == [START, KB, KB]
    assert len(site.issued_tokens) == 1
    assert call.runtime.final_outcome == "resolved_by_ai"
