"""LEAK-01 masking residuals (Council C4): the five cases ``redact_contact`` used to let through.

Pure tests of ``call_redaction.py`` (stdlib only, no Frappe). One group per residual that fails on
the old masker, negative controls for legitimate text that must stay, and idempotency. The Frappe
suite proves the same masker inside ``management.mask_reason`` and the legacy-row patch.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

APP = Path(__file__).resolve().parents[1] / "apps/ai_call_center/ai_call_center"
MODULE = APP / "call_redaction.py"
PHONE = "[redacted:phone]"
EMAIL = "[redacted:email]"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("call_redaction_under_test", MODULE)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


redaction = _load()


def mask(text: str) -> str:
    masked: str = redaction.redact_contact(text)[0]
    return masked


# 1. a real date followed (or preceded) by more digit groups is the head of a longer number
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("call 1990-12-12 34 56", f"call {PHONE}"),
        ("tel 2015-06-01 23 45", f"tel {PHONE}"),
        ("call 12 34 1990-12-12", f"call {PHONE}"),
    ],
)
def test_a_date_with_more_digit_groups_is_masked_whole(text: str, expected: str) -> None:
    assert mask(text) == expected


# 2. a number split across a line break
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("call 876 555\n0142", f"call {PHONE}"),
        ("call 876 555\r\n0142", f"call {PHONE}"),
        ("call 876 555.\n\n0142", f"call {PHONE}"),
        ("call 876\n555\n0142", f"call {PHONE}"),
    ],
)
def test_a_phone_number_split_across_a_line_break_is_masked(text: str, expected: str) -> None:
    assert mask(text) == expected


# 3. slash, comma and underscore separators
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("call back 876/555/0142", f"call back {PHONE}"),
        ("call 876,555,0142", f"call {PHONE}"),
        ("call 876_555_0142", f"call {PHONE}"),
        ("call 876 555 / 0142", f"call {PHONE}"),
        ("call (876)/555-0142", f"call {PHONE}"),
    ],
)
def test_slash_comma_and_underscore_separators_join_a_number(text: str, expected: str) -> None:
    assert mask(text) == expected


# 4. an e-mail address whose domain has no dot
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("mail jo@localhost", f"mail {EMAIL}"),
        ("mail jo@corp now", f"mail {EMAIL} now"),
        ("mail jo@intranet.", f"mail {EMAIL}."),
        ("mail jo.smith@example.test", f"mail {EMAIL}"),
    ],
)
def test_an_email_without_a_dot_in_the_domain_is_masked(text: str, expected: str) -> None:
    assert mask(text) == expected


# 5. spelled-out digits
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("number is eight seven six five five five zero one four two", f"number is {PHONE}"),
        ("eight-seven-six, five-five-five, zero-one-four-two", PHONE),
        ("Number Eight Seven Six Five Five Five Zero", f"Number {PHONE}"),
        ("call 876 five five five 0142", f"call {PHONE}"),
    ],
)
def test_spelled_out_digits_are_masked(text: str, expected: str) -> None:
    assert mask(text) == expected


# negative controls: legitimate text that must stay
@pytest.mark.parametrize(
    "text",
    [
        "on 2026-12-01 ticket 0032",
        "ticket 0032 on 2026-12-01",
        "HD Ticket 0032 and 4 pm",
        "expires 2026-12-01",
        "2026-12-01 - 2026-12-02",
        "due 2026-12-01 10:30",
        "due 09:15-10:45 on 2026-12-01",
        "at 10:30 2026-12-01",
        "version 2.1.3 released",
        "v10.4.2 and v1_2_3",
        "ref 12345, floor 3",
        "123456 is six digits",
        "items 1, 2, 3, 4, 5, 6, 7",
        "1/2/3/4/5/6/7 of the plan",
        "4\n5\n6\n7\n8\n9\n0",
        "approve one or two of the five",
        "zone one team two, someone phoned",
        "one two three four five six",
        "mail me @ noon, @handle",
    ],
)
def test_legitimate_text_stays_intact(text: str) -> None:
    assert redaction.redact_contact(text) == (text, 0)


def test_two_numbers_apart_by_a_separator_are_masked_one_by_one_not_joined() -> None:
    assert mask("876 555 0199\n876 555 0200") == f"{PHONE}\n{PHONE}"
    assert mask("876 555 0199, 876 555 0200") == f"{PHONE}, {PHONE}"
    assert mask("ticket 0032\n(876) 555 0199") == f"ticket 0032\n{PHONE}"
    assert mask("2026-12-01 876 555 0199") == f"2026-12-01 {PHONE}"


@pytest.mark.parametrize(
    "text",
    [
        "call 1990-12-12 34 56",
        "call 876 555\n0142",
        "call 876/555/0142",
        "mail jo@localhost and jo@x.test",
        "eight seven six five five five zero one four two",
        "call 876 555 0199 and HD Ticket 0032 on 2026-12-01",
    ],
)
def test_masking_is_idempotent(text: str) -> None:
    once = mask(text)
    assert redaction.redact_contact(once) == (once, 0)


def test_the_rescrub_patch_is_registered_once_after_the_original_scrub() -> None:
    patches = (APP / "patches.txt").read_text(encoding="utf-8").splitlines()
    original = "ai_call_center.patches.v0_1.mask_proposal_reason_contacts"
    rescrub = "ai_call_center.patches.v0_1.mask_proposal_reason_residuals"
    assert patches.count(rescrub) == 1
    assert patches.index(rescrub) > patches.index(original)
    assert (APP / "patches/v0_1/mask_proposal_reason_residuals.py").is_file()
