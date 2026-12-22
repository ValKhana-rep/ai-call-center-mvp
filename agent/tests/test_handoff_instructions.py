"""With handoff disabled the model is never offered a live connection to a person (call 6).

The enabled instructions are pinned byte-for-byte; the disabled ones differ only in the two rules
that routed a request for a person to ``warm_transfer``. The server-side mapping of a
``warm_transfer`` result to ``HANDOFF_DISABLED_MESSAGE`` stays as defence in depth.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from receptionist import tools
from receptionist.agent import (
    _EMERGENCY_ESCALATE_DISABLED,
    _EMERGENCY_ESCALATE_ENABLED,
    _PERSON_REQUEST_DISABLED,
    _PERSON_REQUEST_ENABLED,
    _PROFILE_OFFER_DISABLED,
    _PROFILE_OFFER_ENABLED,
    INSTRUCTIONS,
    Receptionist,
    instructions_for,
)
from receptionist.business_time import DEFAULT_BUSINESS_TIMEZONE, date_instructions
from receptionist.frappe_client import FrappeClient
from receptionist.tools import HANDOFF_DISABLED_MESSAGE, HANDOFF_MESSAGES, KeyLedger
from tests.contract_fake import FakeSite

# sha256 of the enabled INSTRUCTIONS text (UTF-8). Changing it is a deliberate prompt change.
ENABLED_INSTRUCTIONS_SHA256 = "2db7eba8304ebb33d9d6652923ffd29da5836aae98d028607f6507c86021eb5b"
FIXED_CLOCK = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)

# Phrases that would offer, promise or imply a live connection to a person on this call.
LIVE_CONNECTION_PHRASES = (
    "connect you",
    "connect the caller",
    "connecting you",
    "i can connect",
    "transfer you",
    "transfer the caller",
    "put you through",
    "put them through",
    "offer a person",
    "speak to someone now",
    "a colleague can join",
)


def _flat(text: str) -> str:
    return " ".join(text.split())


def _receptionist(*, handoff_enabled: bool) -> Receptionist:
    return Receptionist(
        FrappeClient.__new__(FrappeClient),
        clock=lambda: FIXED_CLOCK,
        handoff_enabled=handoff_enabled,
    )


def test_the_enabled_instructions_are_byte_identical_to_the_snapshot() -> None:
    digest = hashlib.sha256(INSTRUCTIONS.encode("utf-8")).hexdigest()
    assert digest == ENABLED_INSTRUCTIONS_SHA256
    assert instructions_for(handoff_enabled=True) is INSTRUCTIONS


def test_the_enabled_agent_sends_the_instructions_unchanged() -> None:
    agent = _receptionist(handoff_enabled=True)
    expected = INSTRUCTIONS + "\n" + date_instructions(FIXED_CLOCK, DEFAULT_BUSINESS_TIMEZONE)
    assert str(agent.instructions) == expected
    assert _flat(_PERSON_REQUEST_ENABLED) in _flat(str(agent.instructions))


def test_the_disabled_agent_offers_no_live_connection() -> None:
    agent = _receptionist(handoff_enabled=False)
    text = _flat(str(agent.instructions)).lower()
    for phrase in LIVE_CONNECTION_PHRASES:
        assert phrase not in text, phrase
    # The only remaining mention of warm_transfer is the prohibition, never an offer.
    assert text.count("warm_transfer") == 1
    assert (
        "do not offer a live connection. never choose warm_transfer or transfer_simulated" in text
    )


def test_the_disabled_agent_offers_a_callback_or_a_message_instead() -> None:
    agent = _receptionist(handoff_enabled=False)
    text = _flat(str(agent.instructions))
    assert "a person cannot join this call right now" in text
    assert "Offer a callback, or to leave a message for the team" in text
    assert "escalate with request_type callback or message as the caller chooses" in text
    assert "offer a ticket or a callback instead" in text
    assert "offer a person or ticket instead" not in text


def test_the_disabled_instructions_keep_the_date_section() -> None:
    agent = _receptionist(handoff_enabled=False)
    assert str(agent.instructions).endswith(
        date_instructions(FIXED_CLOCK, DEFAULT_BUSINESS_TIMEZONE)
    )


def test_the_disabled_text_differs_from_the_enabled_text_only_in_the_three_rules() -> None:
    disabled = instructions_for(handoff_enabled=False)
    assert disabled != INSTRUCTIONS
    restored = (
        disabled.replace(_PERSON_REQUEST_DISABLED, _PERSON_REQUEST_ENABLED)
        .replace(_PROFILE_OFFER_DISABLED, _PROFILE_OFFER_ENABLED)
        .replace(_EMERGENCY_ESCALATE_DISABLED, _EMERGENCY_ESCALATE_ENABLED)
    )
    assert restored == INSTRUCTIONS


def test_each_enabled_rule_occurs_exactly_once_in_the_instructions() -> None:
    assert INSTRUCTIONS.count(_PERSON_REQUEST_ENABLED) == 1
    assert INSTRUCTIONS.count(_PROFILE_OFFER_ENABLED) == 1
    assert INSTRUCTIONS.count(_EMERGENCY_ESCALATE_ENABLED) == 1


def test_the_emergency_escalation_is_immediate_warm_transfer_when_enabled() -> None:
    text = _flat(INSTRUCTIONS)
    assert "escalate at once with request_type warm_transfer, even if the caller" in text
    assert "(see the rule under Tools)" not in text


async def test_a_warm_transfer_result_is_still_mapped_when_handoff_is_disabled(
    client: FrappeClient, site: FakeSite
) -> None:
    # Defence in depth: the model may still send warm_transfer; the result must not claim a
    # person is joining.
    site.handoff_status = "requested"
    disabled = json.loads(
        await tools.escalate(
            client, KeyLedger(), "warm_transfer", "Wants a person", handoff_enabled=False
        )
    )
    assert disabled["message"] == HANDOFF_DISABLED_MESSAGE
    enabled = json.loads(await tools.escalate(client, KeyLedger(), "warm_transfer", "Wants a"))
    assert enabled["message"] == HANDOFF_MESSAGES["requested"]


def _escalate_schema(agent: Receptionist) -> dict[str, Any]:
    from livekit.agents import llm

    tools_ = [
        t for t in agent.tools if isinstance(t, llm.FunctionTool) and t.info.name == "escalate"
    ]
    assert len(tools_) == 1
    schema: dict[str, Any] = llm.utils.build_legacy_openai_schema(tools_[0])["function"]
    return schema


def test_the_enabled_escalate_tool_still_offers_warm_transfer() -> None:
    schema = _escalate_schema(_receptionist(handoff_enabled=True))
    enum = schema["parameters"]["properties"]["request_type"]["enum"]
    assert "warm_transfer" in enum
    assert "a person joins this conversation" in _flat(
        schema["parameters"]["properties"]["request_type"]["description"]
    )


def test_the_disabled_escalate_tool_never_offers_warm_transfer_or_a_person_joining() -> None:
    schema = _escalate_schema(_receptionist(handoff_enabled=False))
    prop = schema["parameters"]["properties"]["request_type"]
    assert "warm_transfer" not in prop["enum"]
    assert sorted(prop["enum"]) == ["callback", "message", "transfer_simulated"]
    text = _flat(schema["description"] + " " + prop["description"]).lower()
    assert "warm_transfer" not in text
    assert "joins this conversation" not in text
    assert "connected with a person" not in text
    for phrase in LIVE_CONNECTION_PHRASES:
        assert phrase not in text, phrase
    assert "callback" in text and "message" in text


async def test_the_disabled_escalate_tool_keeps_the_runtime_guard_as_a_second_layer(
    client: FrappeClient, site: FakeSite
) -> None:
    from livekit.agents import llm

    site.handoff_status = "requested"
    agent = Receptionist(client, clock=lambda: FIXED_CLOCK, handoff_enabled=False)
    tool = next(
        t for t in agent.tools if isinstance(t, llm.FunctionTool) and t.info.name == "escalate"
    )
    # Second layer: even a warm_transfer sent past the schema gets the disabled message.
    result = json.loads(await tool(request_type="warm_transfer", summary="Wants a person"))
    assert result["message"] == HANDOFF_DISABLED_MESSAGE


def _disabled_text_variants() -> dict[str, str]:
    """The disabled escalate guidance as each registered builder emits it."""
    from livekit.agents import llm
    from livekit.plugins.google.utils import create_tools_config

    agent = _receptionist(handoff_enabled=False)
    out: dict[str, str] = {}
    schema = _escalate_schema(agent)
    request_type = schema["parameters"]["properties"]["request_type"]
    out["livekit"] = _flat(schema["description"] + " " + request_type["description"]).lower()
    tools_, _ = create_tools_config(llm.ToolContext(agent.tools))
    declarations = [d for t in tools_ for d in (t.function_declarations or [])]
    escalate = [d for d in declarations if d.name == "escalate"]
    assert len(escalate) == 1
    params = escalate[0].parameters_json_schema or {}
    out["google"] = _flat(
        (escalate[0].description or "") + " " + params["properties"]["request_type"]["description"]
    ).lower()
    return out


def test_the_disabled_escalate_tool_requires_an_explicit_callback_or_message_choice() -> None:
    for name, text in _disabled_text_variants().items():
        assert "only after the caller has explicitly chosen a callback or a message" in text, name
        assert "do not call this tool until the caller chooses" in text, name
        assert "or at once with message for an emergency" in text, name
        assert "when the caller asks to speak to a person" not in text, name
        assert "when the caller asks for a person, explain that nobody can join" in text, name


def _disabled_escalate(agent: Receptionist) -> Any:
    from livekit.agents import llm

    return next(
        t for t in agent.tools if isinstance(t, llm.FunctionTool) and t.info.name == "escalate"
    )


class _FakeSession:
    def __init__(self) -> None:
        self.replies: list[dict[str, Any]] = []

    def generate_reply(self, **kwargs: Any) -> None:
        self.replies.append(kwargs)


async def test_greet_false_skips_greeting(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeSession()
    monkeypatch.setattr(Receptionist, "session", property(lambda self: fake))
    greeting = _receptionist(handoff_enabled=True)
    await greeting.on_enter()
    assert len(fake.replies) == 1
    recovery_agent = Receptionist(
        FrappeClient.__new__(FrappeClient),
        clock=lambda: FIXED_CLOCK,
        greet=False,
    )
    await recovery_agent.on_enter()
    assert len(fake.replies) == 1  # a recovery session never greets again


def test_extra_instructions_appended_after_the_date_section() -> None:
    agent = Receptionist(
        FrappeClient.__new__(FrappeClient),
        clock=lambda: FIXED_CLOCK,
        extra_instructions="EXTRA-LINE-FOR-RECOVERY",
    )
    text = str(agent.instructions)
    assert text.endswith("\nEXTRA-LINE-FOR-RECOVERY")
    assert text.index("EXTRA-LINE-FOR-RECOVERY") > text.index(
        date_instructions(FIXED_CLOCK, DEFAULT_BUSINESS_TIMEZONE)
    )


async def test_chat_ctx_seed_kept_when_handoff_disabled(client: FrappeClient) -> None:
    from livekit.agents import llm

    seed = llm.ChatContext.empty()
    seed.add_message(role="user", content="SEED-ITEM-TEXT")
    agent = Receptionist(client, clock=lambda: FIXED_CLOCK, handoff_enabled=False, chat_ctx=seed)
    assert "SEED-ITEM-TEXT" in [
        item.text_content for item in agent.chat_ctx.items if isinstance(item, llm.ChatMessage)
    ]
    assert _disabled_escalate(agent) is not None  # the swap still happened


async def test_on_escalation_called_with_type_summary_and_booking_action(
    client: FrappeClient,
) -> None:
    calls: list[tuple[str, str, str | None]] = []
    agent = Receptionist(
        client,
        clock=lambda: FIXED_CLOCK,
        handoff_enabled=False,
        on_escalation=lambda request_type, summary, action: calls.append(
            (request_type, summary, action)
        ),
    )
    await _disabled_escalate(agent)(request_type="callback", summary="Wants a callback")
    assert calls == [("callback", "Wants a callback", None)]


async def test_on_escalation_failure_does_not_change_tool_result(client: FrappeClient) -> None:
    def broken(request_type: str, summary: str, action: str | None) -> None:
        raise RuntimeError("MARKER-escalation-hook")

    agent = Receptionist(
        client, clock=lambda: FIXED_CLOCK, handoff_enabled=False, on_escalation=broken
    )
    result = await _disabled_escalate(agent)(request_type="message", summary="Leave a note")
    assert isinstance(result, str)
    assert "MARKER" not in result
