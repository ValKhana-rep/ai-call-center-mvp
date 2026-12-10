"""R4 (c), (e): scripted text-mode scenarios with the vendored FakeLLM (no network).

The FakeLLM answers only when the exact expected tool output reaches it (responses are keyed by
the last tool output), so each scenario asserts the tool-call sequence and the tool result
content the model received, never model prose.
"""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest
from livekit.agents import AgentSession
from livekit.agents.llm import FunctionToolCall
from livekit.agents.voice.run_result import RunResult

from receptionist.agent import Receptionist
from receptionist.contract import dump_tool_result
from receptionist.frappe_client import FrappeClient
from receptionist.tools import HANDOFF_DISABLED_CALLBACK_MESSAGE, HANDOFF_MESSAGES, KB_NO_ANSWER
from tests.contract_fake import FakeSite
from tests.fake_llm import FakeLLM, FakeLLMResponse

KB = "/api/method/ai_call_center.api.kb.search_kb"
CREATE = "/api/method/ai_call_center.api.ticket.create_ticket"
ESCALATE = "/api/method/ai_call_center.api.ticket.escalate"
FINAL = "Scripted final reply."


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


async def run_turn(
    client: FrappeClient,
    script: list[FakeLLMResponse],
    said: str,
    *,
    handoff_enabled: bool = True,
) -> RunResult[None]:
    # No greeting is scripted: on_enter's reply is empty and adds no events to this run.
    async with AgentSession(llm=FakeLLM(fake_responses=script)) as session:
        await session.start(Receptionist(client, handoff_enabled=handoff_enabled))
        result: RunResult[None] = await session.run(user_input=said)
    return result


TICKET_ARGS = {
    "category": "faq",
    "issue": "Caller asked something the knowledge base does not cover.",
    "summary": "Unanswered question; caller agreed to a ticket.",
}
TICKET_CREATED = dump_tool_result(
    {"status": "committed", "data": {"ticket_id": "HD-00001", "ticket_status": "Open"}}
)


# --- (e1) KB hit: answer from evidence -----------------------------------------------------------


async def test_kb_hit_answers_from_the_returned_evidence(
    client: FrappeClient, site: FakeSite
) -> None:
    evidence = dump_tool_result(
        {
            "status": "ok",
            "answer_available": True,
            "articles": [
                {
                    "title": "Parking",
                    "excerpt": "Free parking is available behind the building.",
                }
            ],
        }
    )
    said = "Where can I park?"
    result = await run_turn(
        client,
        [tool_step(said, "search_kb", {"query": "parking"}, "kb-1"), reply(evidence)],
        said,
    )
    result.expect.next_event().is_function_call(name="search_kb", arguments={"query": "parking"})
    result.expect.next_event().is_function_call_output(output=evidence)
    result.expect.next_event().is_message(role="assistant")
    result.expect.no_more_events()
    assert [r.path for r in site.requests] == [KB]
    assert site.tickets == []


# --- (c) + (e2) evidence-only answering: no evidence -> offer a ticket (E2E-39) -----------------


def _empty(site: FakeSite) -> None:
    pass


def _error(site: FakeSite) -> None:
    site.method_errors["ai_call_center.api.kb.search_kb"] = "unavailable"


def _timeout(site: FakeSite) -> None:
    site.fail_before.append(httpx2.ReadTimeout("synthetic"))


NO_ANSWER_CASES = {
    # case: (query, fault, expected KB tool result)
    "empty": (
        "refunds for spaceships",
        _empty,
        {"status": "ok", "answer_available": False, "message": KB_NO_ANSWER},
    ),
    "unapproved": (
        # Matches only a Published article whose current text is not approved (OC-14).
        "holiday hours",
        _empty,
        {"status": "ok", "answer_available": False, "message": KB_NO_ANSWER},
    ),
    "error": (
        "parking",
        _error,
        {
            "status": "failed",
            "code": "unavailable",
            "retryable": True,
            "answer_available": False,
            "message": KB_NO_ANSWER,
        },
    ),
    "timeout": (
        "parking",
        _timeout,
        {
            "status": "failed",
            "code": "timeout",
            "retryable": True,
            "answer_available": False,
            "message": KB_NO_ANSWER,
        },
    ),
}


@pytest.mark.parametrize("case", sorted(NO_ANSWER_CASES))
async def test_no_evidence_yields_cannot_answer_and_a_ticket_is_offered(
    client: FrappeClient, site: FakeSite, case: str
) -> None:
    query, fault, expected = NO_ANSWER_CASES[case]
    fault(site)
    no_answer = dump_tool_result(expected)
    said = f"Question about {query}?"
    result = await run_turn(
        client,
        [
            tool_step(said, "search_kb", {"query": query}, "kb-1"),
            # Keyed by the exact "cannot answer" output: only then does the script go on.
            tool_step(no_answer, "create_ticket", TICKET_ARGS, "tk-1"),
            reply(TICKET_CREATED),
        ],
        said,
    )
    result.expect.next_event().is_function_call(name="search_kb", arguments={"query": query})
    result.expect.next_event().is_function_call_output(output=no_answer)
    result.expect.next_event().is_function_call(name="create_ticket", arguments=TICKET_ARGS)
    result.expect.next_event().is_function_call_output(output=TICKET_CREATED)
    result.expect.next_event().is_message(role="assistant")
    result.expect.no_more_events()
    # The unapproved text never reached the model.
    assert "reapproved" not in no_answer
    assert [r.path for r in site.requests][-1] == CREATE
    (ticket,) = site.tickets
    assert ticket.customer is None  # anonymous caller -> unlinked ticket


# --- (e3) caller asks for a person: warm-transfer request, reported as requested ---------------


async def test_caller_asks_for_a_person_and_the_request_is_reported_as_requested(
    client: FrappeClient, site: FakeSite
) -> None:
    args = {"request_type": "warm_transfer", "summary": "Caller asked to speak with a person."}
    requested = dump_tool_result(
        {
            "status": "committed",
            "data": {"ticket_id": "HD-00001", "handoff_status": "requested"},
            "message": HANDOFF_MESSAGES["requested"],
        }
    )
    said = "Can I talk to a real person, please?"
    result = await run_turn(
        client, [tool_step(said, "escalate", args, "esc-1"), reply(requested)], said
    )
    result.expect.next_event().is_function_call(name="escalate", arguments=args)
    result.expect.next_event().is_function_call_output(output=requested)
    result.expect.next_event().is_message(role="assistant")
    result.expect.no_more_events()
    assert "transferred" not in requested.lower()
    assert [r.path for r in site.requests] == [ESCALATE]
    (ticket,) = site.tickets
    assert ticket.customer is None and ticket.escalations == ["warm_transfer"]


async def test_anonymous_escalation_of_an_existing_ticket_is_blocked_in_a_session(
    client: FrappeClient, site: FakeSite
) -> None:
    args = {"request_type": "callback", "summary": "About my ticket.", "existing_ticket_id": "HD-1"}
    said = "Please escalate my ticket HD-1."
    result = await run_turn(client, [tool_step(said, "escalate", args, "esc-1")], said)
    result.expect.next_event().is_function_call(name="escalate", arguments=args)
    output = result.expect.next_event().is_function_call_output().event().item.output
    assert json.loads(output)["code"] == "verification_required"
    assert site.requests == []


async def test_caller_accepts_a_callback_when_handoff_is_disabled(
    client: FrappeClient, site: FakeSite
) -> None:
    args = {"request_type": "callback", "summary": "Caller asked to speak with a person."}
    said = "Can I talk to a real person, please? A callback is fine."
    # A callback ticket for the same request: the disabled schema still accepts it. The
    # warm_transfer rejection is covered against the registered schema in
    # test_handoff_instructions.py.
    requested = dump_tool_result(
        {
            "status": "committed",
            "data": {
                "callback_ref": "CB-AIOP-00001",
                "handoff_status": "requested",
                "ticket_id": "HD-00001",
            },
            "message": HANDOFF_DISABLED_CALLBACK_MESSAGE,
        }
    )
    result = await run_turn(
        client,
        [tool_step(said, "escalate", args, "esc-1"), reply(requested)],
        said,
        handoff_enabled=False,
    )
    result.expect.next_event().is_function_call(name="escalate", arguments=args)
    result.expect.next_event().is_function_call_output(output=requested)
    result.expect.next_event().is_message(role="assistant")
    result.expect.no_more_events()
    assert [r.path for r in site.requests] == [ESCALATE]
    (ticket,) = site.tickets
    assert ticket.escalations == ["callback"]
    lower = HANDOFF_DISABLED_CALLBACK_MESSAGE.lower()
    assert lower.startswith("your callback request was recorded")
    for banned in ("has been asked", "yet", "will follow up", "wait for"):
        assert banned not in lower
