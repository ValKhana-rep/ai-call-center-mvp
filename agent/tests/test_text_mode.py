"""R1 (d): text-mode run with the vendored FakeLLM; no room, server, key or network."""

from __future__ import annotations

import asyncio
import json

from livekit.agents import AgentSession
from livekit.agents.llm import FunctionToolCall
from livekit.agents.voice.run_result import RunResult

from receptionist.agent import GREETING_INSTRUCTIONS, Receptionist
from receptionist.frappe_client import FrappeClient
from receptionist.tools import search_kb
from tests.contract_fake import FakeSite
from tests.fake_llm import FakeLLM, FakeLLMResponse

GREETING = "Hello, you have reached the Azure Haven AI receptionist. How can I help?"
QUESTION = "When are you open?"
ANSWER = "We are open Monday to Friday from nine to five."


async def test_agent_greets_and_tool_result_reaches_the_model(
    client: FrappeClient, site: FakeSite
) -> None:
    # The exact tool output the model must receive; computed through an independent client
    # call so the scripted LLM answers only if that exact text reaches it.
    expected_output = await search_kb(client, "opening hours")
    site.requests.clear()
    assert json.loads(expected_output)["answer_available"] is True

    fake = FakeLLM(
        fake_responses=[
            FakeLLMResponse(input=GREETING_INSTRUCTIONS, content=GREETING, ttft=0, duration=0),
            FakeLLMResponse(
                input=QUESTION,
                content="",
                ttft=0,
                duration=0,
                tool_calls=[
                    FunctionToolCall(
                        name="search_kb",
                        arguments=json.dumps({"query": "opening hours"}),
                        call_id="call-kb-1",
                    )
                ],
            ),
            FakeLLMResponse(input=expected_output, content=ANSWER, ttft=0, duration=0),
        ]
    )
    async with AgentSession(llm=fake) as session:
        await session.start(Receptionist(client))
        # on_enter greeting
        for _ in range(100):
            if any(
                getattr(item, "role", None) == "assistant" and item.text_content == GREETING
                for item in session.history.items
                if item.type == "message"
            ):
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("agent did not greet")

        result: RunResult[None] = await session.run(user_input=QUESTION)
        result.expect.next_event().is_function_call(
            name="search_kb", arguments={"query": "opening hours"}
        )
        result.expect.next_event().is_function_call_output(output=expected_output)
        result.expect.next_event().is_message(role="assistant")
        result.expect.no_more_events()

    # The tool went through the client to the contract fake exactly once.
    assert [r.path for r in site.requests] == ["/api/method/ai_call_center.api.kb.search_kb"]
    # The assistant's final answer is the scripted reply keyed by that exact tool output.
    final = [
        item.text_content
        for item in session.history.items
        if item.type == "message" and item.role == "assistant"
    ]
    assert final[-1] == ANSWER
