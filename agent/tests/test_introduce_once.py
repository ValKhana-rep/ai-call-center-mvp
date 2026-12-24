"""The receptionist introduces itself once, in the greeting (voice feedback on live call 1).

The greeting names Azure Haven and says the receptionist is an AI assistant, with no persona name.
Later turns do not re-introduce unprompted, and a direct identity question is always answered
honestly."""

from __future__ import annotations

from receptionist.agent import GREETING_INSTRUCTIONS, INSTRUCTIONS


def test_greeting_names_azure_haven_and_discloses_the_ai() -> None:
    assert "Azure Haven" in GREETING_INSTRUCTIONS
    assert "AI assistant" in GREETING_INSTRUCTIONS


def test_greeting_tells_of_the_transcript_between_the_ai_sentence_and_the_offer() -> None:
    notice = "this call is written down as a transcript kept for about 30 days"
    assert (
        GREETING_INSTRUCTIONS.index("not a person")
        < GREETING_INSTRUCTIONS.find(notice)
        < GREETING_INSTRUCTIONS.index("offer to help")
    )


def test_greeting_has_no_persona_name() -> None:
    assert "Wren" not in GREETING_INSTRUCTIONS
    assert "named" not in GREETING_INSTRUCTIONS.lower()


def test_instructions_name_azure_haven_as_the_ai_receptionist() -> None:
    flat = " ".join(INSTRUCTIONS.split())
    assert "You are the AI receptionist for Azure Haven" in flat
    assert "You are an AI assistant, not a person." in flat


def test_instructions_limit_the_introduction_to_the_greeting() -> None:
    assert "Introduce yourself only in your opening greeting." in INSTRUCTIONS


def test_instructions_keep_honest_disclosure_when_asked() -> None:
    flat = " ".join(INSTRUCTIONS.split())
    assert (
        "whether you are a person or an AI, always answer honestly"
        " that you are the Azure Haven AI receptionist, an AI assistant and not a person" in flat
    )
