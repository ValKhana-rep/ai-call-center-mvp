"""R5 (e): scripted text-mode booking scenarios with the vendored FakeLLM (no network).

The FakeLLM answers only when the exact expected tool output reaches it, so each scenario
asserts the tool-call sequence and the tool results the model received, never model prose. The
customer's confirmation is recorded between turns by the test harness through the runtime
confirmation component — never by FakeLLM output.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from livekit.agents import AgentSession
from livekit.agents.llm import FunctionToolCall
from livekit.agents.voice.run_result import RunResult

from receptionist.agent import Receptionist
from receptionist.booking import PROPOSAL_MESSAGE, UNVERIFIED_SLOTS_MESSAGE
from receptionist.contract import CLIENT_CODES, ERROR_CODES, dump_tool_result
from receptionist.frappe_client import FrappeClient
from tests.booking_support import (
    BOOK,
    CANCEL,
    CONFIRM,
    DAY,
    FIND,
    OWN_APPOINTMENT,
    OWN_VERSION,
    PROPOSE,
    RESCHEDULE,
    SERVICE,
    seed_booking,
    verify,
)
from tests.conftest import MARKERS
from tests.contract_fake import FakeSite
from tests.fake_llm import FakeLLM, FakeLLMResponse

FINAL = "Scripted final reply."
EXPIRES = "2026-12-01T10:05:00-05:00"


def tool_step(trigger: str, name: str, arguments: dict[str, Any], call_id: str) -> FakeLLMResponse:
    return FakeLLMResponse(
        input=trigger,
        content="",
        ttft=0,
        duration=0,
        tool_calls=[FunctionToolCall(name=name, arguments=json.dumps(arguments), call_id=call_id)],
    )


def reply(trigger: str) -> FakeLLMResponse:
    return FakeLLMResponse(input=trigger, content=FINAL, ttft=0, duration=0)


def refused(code: str) -> str:
    message = ERROR_CODES[code].model_message if code in ERROR_CODES else CLIENT_CODES[code]
    return dump_tool_result(
        {"status": "rejected", "code": code, "retryable": False, "message": message}
    )


def slot(slot_id: str, hour: int, resource: str = "agent-pool") -> dict[str, str]:
    return {
        "slot_id": slot_id,
        "starts_at": f"{DAY}T{hour:02d}:00:00-05:00",
        "ends_at": f"{DAY}T{hour:02d}:30:00-05:00",
        "resource_id": resource,
    }


SLOTS = [
    slot("slot-20261202-0900", 9),
    slot("slot-20261202-1400", 14),
    slot("slot-20261202-1500", 15),
]


def proposed(action: str, summary: str) -> str:
    return dump_tool_result(
        {
            "status": "committed",
            "data": {"action": action, "summary": summary, "expires_at": EXPIRES},
            "message": PROPOSAL_MESSAGE,
        }
    )


def booked(hour: int) -> str:
    return dump_tool_result(
        {
            "status": "committed",
            "data": {
                "appointment_id": "APP-00003",
                "version": "2026-12-01 10:00:01.000000",
                "starts_at": f"{DAY}T{hour:02d}:00:00-05:00",
                "ends_at": f"{DAY}T{hour:02d}:30:00-05:00",
                "appointment_status": "Open",  # book-03-3 `_appointment_result`
            },
        }
    )


@asynccontextmanager
async def conversation(
    client: FrappeClient, trusted: FrappeClient, site: FakeSite, script: list[FakeLLMResponse]
) -> AsyncIterator[tuple[AgentSession[None], Receptionist]]:
    seed_booking(site)
    agent = Receptionist(client, trusted=trusted, clock=lambda: site.now)
    async with AgentSession(llm=FakeLLM(fake_responses=script)) as session:
        await session.start(agent)
        yield session, agent
        # Nothing secret reached the chat context: no credential, session token or
        # confirmation token (the confirmation token never leaves the runtime).
        history = json.dumps(session.history.to_dict(), default=str)
        for marker in MARKERS:
            assert marker not in history


async def say(session: AgentSession[None], text: str) -> RunResult[None]:
    result: RunResult[None] = await session.run(user_input=text)
    return result


async def harness_confirms(agent: Receptionist) -> None:
    """The trusted UI/harness records the customer's explicit on-screen choice."""
    confirmation = agent.customer_confirmation
    assert confirmation is not None
    view = confirmation.pending()
    assert view is not None
    assert await confirmation.record(view.ref, approved=True) == "confirmed"


def expect_tool_turn(result: RunResult[None], name: str, args: dict[str, Any], output: str) -> None:
    result.expect.next_event().is_function_call(name=name, arguments=args)
    result.expect.next_event().is_function_call_output(output=output)
    result.expect.next_event().is_message(role="assistant")
    result.expect.no_more_events()


# --- (e1) verified caller books end to end -----------------------------------------------------


async def test_verified_caller_books_a_slot_end_to_end(
    client: FrappeClient, trusted: FrappeClient, site: FakeSite
) -> None:
    verify(client, site)
    slots = dump_tool_result(
        {"status": "ok", "data": {"slots": SLOTS, "timezone": "America/Jamaica"}}
    )
    proposal = proposed("book", "Book consultation 2026-12-02 14:00-14:30 (America/Jamaica)")
    find_args = {"service_code": SERVICE, "local_date": DAY}
    propose_args = {"action": "book", "slot_id": "slot-20261202-1400"}
    script = [
        tool_step("Any consultations on 2 December?", "find_slots", find_args, "fs-1"),
        reply(slots),
        tool_step("The 2 pm one, please.", "propose_booking", propose_args, "pb-1"),
        reply(proposal),
        tool_step("Yes, book it.", "book", {"slot_id": "slot-20261202-1400"}, "bk-1"),
        reply(booked(14)),
    ]
    async with conversation(client, trusted, site, script) as (session, agent):
        result = await say(session, "Any consultations on 2 December?")
        expect_tool_turn(result, "find_slots", find_args, slots)
        result = await say(session, "The 2 pm one, please.")
        expect_tool_turn(result, "propose_booking", propose_args, proposal)
        await harness_confirms(agent)
        result = await say(session, "Yes, book it.")
        expect_tool_turn(result, "book", {"slot_id": "slot-20261202-1400"}, booked(14))
    assert [r.path for r in site.requests] == [FIND, PROPOSE, CONFIRM, BOOK]
    assert site.appointments["APP-00003"].slot_id == "slot-20261202-1400"


async def test_yes_book_it_without_a_runtime_confirmation_sends_no_book_request(
    client: FrappeClient, trusted: FrappeClient, site: FakeSite
) -> None:
    verify(client, site)
    proposal = proposed("book", "Book consultation 2026-12-02 14:00-14:30 (America/Jamaica)")
    propose_args = {"action": "book", "slot_id": "slot-20261202-1400"}
    script = [
        tool_step("Book the 2 pm consultation.", "propose_booking", propose_args, "pb-1"),
        reply(proposal),
        # The model "hears" consent and calls book; no confirmation was recorded by the runtime.
        tool_step("Yes, book it.", "book", {"slot_id": "slot-20261202-1400"}, "bk-1"),
        reply(refused("confirmation_required")),
    ]
    async with conversation(client, trusted, site, script) as (session, _agent):
        result = await say(session, "Book the 2 pm consultation.")
        expect_tool_turn(result, "propose_booking", propose_args, proposal)
        result = await say(session, "Yes, book it.")
        expect_tool_turn(
            result, "book", {"slot_id": "slot-20261202-1400"}, refused("confirmation_required")
        )
    assert [r.path for r in site.requests] == [PROPOSE]
    assert len(site.appointments) == 2


# --- (e2) caller changes their mind after the proposal -----------------------------------------


async def test_changed_mind_needs_a_new_proposal_and_a_new_confirmation(
    client: FrappeClient, trusted: FrappeClient, site: FakeSite
) -> None:
    verify(client, site)
    first = proposed("book", "Book consultation 2026-12-02 14:00-14:30 (America/Jamaica)")
    second = proposed("book", "Book consultation 2026-12-02 15:00-15:30 (America/Jamaica)")
    args_a = {"action": "book", "slot_id": "slot-20261202-1400"}
    args_b = {"action": "book", "slot_id": "slot-20261202-1500"}
    script = [
        tool_step("Book 2 pm on 2 December.", "propose_booking", args_a, "pb-1"),
        reply(first),
        tool_step("Actually, make it 3 pm.", "propose_booking", args_b, "pb-2"),
        reply(second),
        tool_step("Yes, 3 pm, book it.", "book", {"slot_id": "slot-20261202-1500"}, "bk-1"),
        reply(refused("confirmation_required")),
        tool_step(
            "I confirmed it on the screen.", "book", {"slot_id": "slot-20261202-1500"}, "bk-2"
        ),
        reply(booked(15)),
    ]
    async with conversation(client, trusted, site, script) as (session, agent):
        result = await say(session, "Book 2 pm on 2 December.")
        expect_tool_turn(result, "propose_booking", args_a, first)
        await harness_confirms(agent)  # confirms 2 pm
        result = await say(session, "Actually, make it 3 pm.")
        expect_tool_turn(result, "propose_booking", args_b, second)
        # The 2 pm confirmation does not carry over to 3 pm.
        result = await say(session, "Yes, 3 pm, book it.")
        expect_tool_turn(
            result, "book", {"slot_id": "slot-20261202-1500"}, refused("confirmation_required")
        )
        await harness_confirms(agent)  # confirms 3 pm
        result = await say(session, "I confirmed it on the screen.")
        expect_tool_turn(result, "book", {"slot_id": "slot-20261202-1500"}, booked(15))
    assert [r.path for r in site.requests] == [PROPOSE, CONFIRM, PROPOSE, CONFIRM, BOOK]
    assert site.appointments["APP-00003"].slot_id == "slot-20261202-1500"
    first_confirmation = next(iter(site.confirmations.values()))
    assert first_confirmation.consumed_at is None  # the 2 pm confirmation was never used


# --- (e3) reschedule with a stale version ------------------------------------------------------


async def test_reschedule_with_a_stale_version_takes_the_conflict_path(
    client: FrappeClient, trusted: FrappeClient, site: FakeSite
) -> None:
    verify(client, site)
    propose_args = {
        "action": "reschedule",
        "slot_id": "slot-20261202-1400",
        "appointment_id": OWN_APPOINTMENT,
        "expected_version": OWN_VERSION,
    }
    proposal = proposed(
        "reschedule",
        "Move the appointment to consultation 2026-12-02 14:00-14:30 (America/Jamaica)",
    )
    move_args = {
        "appointment_id": OWN_APPOINTMENT,
        "new_slot_id": "slot-20261202-1400",
        "expected_version": OWN_VERSION,
    }
    conflict = refused("version_conflict")
    script = [
        tool_step(
            "Move my appointment to 2 pm on 2 December.", "propose_booking", propose_args, "p"
        ),
        reply(proposal),
        tool_step("Yes, move it.", "reschedule", move_args, "rs-1"),
        reply(conflict),
    ]
    async with conversation(client, trusted, site, script) as (session, agent):
        result = await say(session, "Move my appointment to 2 pm on 2 December.")
        expect_tool_turn(result, "propose_booking", propose_args, proposal)
        await harness_confirms(agent)
        site.staff_edit(OWN_APPOINTMENT)  # staff changed it in the meantime
        result = await say(session, "Yes, move it.")
        expect_tool_turn(result, "reschedule", move_args, conflict)
    assert json.loads(conflict)["status"] == "rejected"
    assert "offer to start again" in json.loads(conflict)["message"]
    assert [r.path for r in site.requests] == [PROPOSE, CONFIRM, RESCHEDULE]
    assert site.appointments[OWN_APPOINTMENT].slot_id == "slot-20261203-1000"


# --- (e4) cancel with confirmation -------------------------------------------------------------


async def test_cancel_with_confirmation(
    client: FrappeClient, trusted: FrappeClient, site: FakeSite
) -> None:
    verify(client, site)
    reason = "Synthetic schedule clash"
    propose_args = {
        "action": "cancel",
        "appointment_id": OWN_APPOINTMENT,
        "expected_version": OWN_VERSION,
        "reason": reason,
    }
    proposal = proposed(
        "cancel", "Cancel the appointment on consultation 2026-12-03 10:00-10:30 (America/Jamaica)"
    )
    cancel_args = {
        "appointment_id": OWN_APPOINTMENT,
        "expected_version": OWN_VERSION,
        "reason": reason,
    }
    cancelled = dump_tool_result(
        {
            "status": "committed",
            "data": {
                "appointment_id": OWN_APPOINTMENT,
                "version": "2026-12-01 10:00:01.000000",
                "starts_at": "2026-12-03T10:00:00-05:00",
                "ends_at": "2026-12-03T10:30:00-05:00",
                "appointment_status": "Closed",
                "cancelled": True,
            },
        }
    )
    script = [
        tool_step("Please cancel my appointment.", "propose_booking", propose_args, "p"),
        reply(proposal),
        tool_step("Yes, cancel it.", "cancel", cancel_args, "cn-1"),
        reply(cancelled),
    ]
    async with conversation(client, trusted, site, script) as (session, agent):
        result = await say(session, "Please cancel my appointment.")
        expect_tool_turn(result, "propose_booking", propose_args, proposal)
        await harness_confirms(agent)
        result = await say(session, "Yes, cancel it.")
        expect_tool_turn(result, "cancel", cancel_args, cancelled)
    assert [r.path for r in site.requests] == [PROPOSE, CONFIRM, CANCEL]
    appointment = site.appointments[OWN_APPOINTMENT]
    assert appointment.status == "Closed" and appointment.ai_cancelled_at is not None


# --- (e5) anonymous caller: availability only --------------------------------------------------


async def test_anonymous_caller_gets_availability_only_and_is_told_to_verify(
    client: FrappeClient, trusted: FrappeClient, site: FakeSite
) -> None:
    slots = dump_tool_result(
        {
            "status": "ok",
            "data": {"slots": SLOTS, "timezone": "America/Jamaica"},
            "message": UNVERIFIED_SLOTS_MESSAGE,
        }
    )
    find_args = {"service_code": SERVICE, "local_date": DAY}
    propose_args = {"action": "book", "slot_id": "slot-20261202-1400"}
    needs_verification = refused("booking_verification_required")
    script = [
        tool_step("What times are free on 2 December?", "find_slots", find_args, "fs-1"),
        reply(slots),
        tool_step("Book the 2 pm one.", "propose_booking", propose_args, "pb-1"),
        reply(needs_verification),
    ]
    async with conversation(client, trusted, site, script) as (session, agent):
        result = await say(session, "What times are free on 2 December?")
        expect_tool_turn(result, "find_slots", find_args, slots)
        result = await say(session, "Book the 2 pm one.")
        expect_tool_turn(result, "propose_booking", propose_args, needs_verification)
        assert agent.customer_confirmation is not None
        assert agent.customer_confirmation.pending() is None
    assert "verification" in json.loads(needs_verification)["message"]
    assert [r.path for r in site.requests] == [FIND]  # the proposal was never sent
    assert site.confirmations == {}


# --- (d) the model cannot set reserved fields --------------------------------------------------


async def test_model_cannot_set_reserved_booking_fields(
    client: FrappeClient, trusted: FrappeClient, site: FakeSite
) -> None:
    verify(client, site)
    reserved = {
        "customer": "model-chosen-customer",
        "customer_id": "model-chosen-customer",
        "status": "Closed",
        "assigned_to": "model-chosen-agent",
        "appointment_with": "model-chosen-party",
        "confirmation_token": "model-chosen-confirmation",
        "approved": True,
    }
    script = [
        FakeLLMResponse(
            input="Book 2 pm with extras.",
            content="",
            ttft=0,
            duration=0,
            tool_calls=[
                FunctionToolCall(
                    name="propose_booking",
                    arguments=json.dumps(
                        {"action": "book", "slot_id": "slot-20261202-1400", **reserved}
                    ),
                    call_id="pb-x",
                ),
            ],
        ),
        FakeLLMResponse(
            input="Book it with extras.",
            content="",
            ttft=0,
            duration=0,
            tool_calls=[
                FunctionToolCall(
                    name="book",
                    arguments=json.dumps({"slot_id": "slot-20261202-1400", **reserved}),
                    call_id="bk-x",
                ),
            ],
        ),
    ]
    async with conversation(client, trusted, site, script) as (session, _agent):
        await say(session, "Book 2 pm with extras.")
        # A model-supplied confirmation_token/approved never substitutes for the runtime path.
        await say(session, "Book it with extras.")
    assert [r.path for r in site.requests] == [PROPOSE]
    assert site.requests[0].params == {"action": "book", "slot_id": "slot-20261202-1400"}
    assert "model-chosen" not in json.dumps([r.headers for r in site.requests])
    assert all(c.confirmed_at is None for c in site.confirmations.values())
    assert len(site.appointments) == 2
