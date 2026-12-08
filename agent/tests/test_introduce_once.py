"""The receptionist introduces itself once, in the greeting (voice feedback on live call 1).

The greeting keeps the AI disclosure; the module-level instructions forbid re-introducing."""

from __future__ import annotations

from receptionist.agent import GREETING_INSTRUCTIONS, INSTRUCTIONS


def test_greeting_still_discloses_the_virtual_receptionist() -> None:
    assert "virtual receptionist" in GREETING_INSTRUCTIONS


def test_instructions_forbid_introducing_again() -> None:
    assert "You have already introduced yourself in your greeting." in INSTRUCTIONS
    assert "Never introduce yourself again" in INSTRUCTIONS
    assert "repeat that you are the virtual receptionist" in INSTRUCTIONS
