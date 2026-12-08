"""The receptionist introduces itself once, in the greeting (voice feedback on live call 1).

The greeting keeps the AI disclosure, later turns do not re-introduce unprompted, and a direct
identity question is always answered honestly."""

from __future__ import annotations

from receptionist.agent import GREETING_INSTRUCTIONS, INSTRUCTIONS


def test_greeting_still_discloses_the_virtual_receptionist() -> None:
    assert "virtual receptionist" in GREETING_INSTRUCTIONS


def test_instructions_limit_the_introduction_to_the_greeting() -> None:
    assert "Introduce yourself only in your opening greeting." in INSTRUCTIONS


def test_instructions_keep_honest_disclosure_when_asked() -> None:
    flat = " ".join(INSTRUCTIONS.split())
    assert (
        "whether you are a person or an AI, always answer honestly"
        " that you are an AI virtual receptionist" in flat
    )
