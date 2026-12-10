"""LEAK-01 masking residuals (Council C4): the five cases ``redact_contact`` used to let through.

Pure tests of ``call_redaction.py`` (stdlib only, no Frappe). One group per residual that fails on
the old masker, negative controls for legitimate text that must stay, and idempotency. The Frappe
suite proves the same masker inside ``management.mask_reason`` and the legacy-row patch.

Review round 1 (PR #61) adds the run-time bounds, dates next to more digit groups through every
join separator, and the join-rule gaps (spelled digits across separators, a single digit inside
a number, long international numbers, a digit word glued to a numeral).
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from collections.abc import Callable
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


# --- review round 1 (PR #61): backtracking, separators next to dates, join-rule gaps ---------


# 1. run time. Every case runs in its own interpreter with a hard kill: the old masker needed hours
# for some of them, and a test must fail, not hang. ``REASON_MAX_CHARS`` is 500; 10,000 is "well
# beyond".
_RUNNER = """
import importlib.util, json, sys, time
spec = importlib.util.spec_from_file_location("call_redaction_timed", sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
text = json.loads(sys.stdin.read())
started = time.perf_counter()
module.redact_contact(text)
print(time.perf_counter() - started)
"""
_TIME_LIMIT = 0.5  # seconds per input; the fixed masker needs a few milliseconds
_HARD_KILL = 20


def _seconds(text: str) -> float:
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", _RUNNER, str(MODULE)],
        input=json.dumps(text),
        capture_output=True,
        text=True,
        timeout=_HARD_KILL,
        check=True,
    )
    return float(done.stdout)


# inputs with whitespace between short tokens: they stress the phone matching only (the e-mail
# matcher is separate, see the next test)
_SLOW_INPUTS: dict[str, Callable[[int], str]] = {
    "spaces in a gap": lambda n: "12" + " " * n + "x 34",
    "tabs in a gap": lambda n: "12" + "\t" * n + "x 34",
    "mixed gap characters": lambda n: "12" + "  \t\n/,_.()-" * (n // 10) + "x 34",
    "valid gap, long": lambda n: "12" + "\n " * (n // 2) + "34",
    "digits before a date": lambda n: "1 " * (n // 2) + "x 2026-12-01",
    "digits and breaks before a date": lambda n: "1\n" * (n // 2) + "x 2026-12-01",
    "gap after a date": lambda n: "2026-12-01" + " /\n," * (n // 4) + "x",
    "many dates": lambda n: "2026-12-01 " * (n // 11),
    "dates between lines of digits": lambda n: "12\n2026-12-01\n" * (n // 14),
    "digit words in a list": lambda n: "one, " * (n // 5),
    "single digits bridging groups": lambda n: "12 / 1 / " * (n // 9),
    "single digits on lines": lambda n: "1\n" * (n // 2),
    "parentheses": lambda n: "(1 " * (n // 3),
    "clock times before a date": lambda n: "10: " * (n // 4) + "2026-12-01",
    "masked numbers before a date": lambda n: "[redacted:phone]:" * (n // 17) + "2026-12-01",
    "international chain": lambda n: "+44 7911 1234\n56 " * (n // 18),
}


@pytest.mark.parametrize("size", [500, 10_000])
@pytest.mark.parametrize("name", list(_SLOW_INPUTS))
def test_worst_case_inputs_run_in_linear_time(name: str, size: int) -> None:
    text = _SLOW_INPUTS[name](size)
    assert size * 0.5 <= len(text) <= size * 1.2
    assert _seconds(text) < _TIME_LIMIT


# one unbroken token of e-mail local-part characters is quadratic in the e-mail matcher (as on
# main); inside the 500 character reason cap that is under a millisecond
@pytest.mark.parametrize("token", ["a", "1", "12/1/", "1-", "+", "one"])
def test_an_unbroken_token_at_the_reason_cap_is_fast(token: str) -> None:
    assert _seconds((token * 500)[:500]) < _TIME_LIMIT


# 2. a date followed or preceded by more digit groups through ANY join separator, in either order
@pytest.mark.parametrize(
    "text",
    [
        "call 1990-12-12\n34 56",
        "call 1990-12-12\r\n34 56",
        "call 1990-12-12/34/56",
        "call 1990-12-12, 3456",
        "call 1990-12-12, 34 56",
        "call 1990-12-12_34_56",
        "call 1990-12-12 three four",
        "call 1990-12-12 +34 56",
        "call 1990-12-12/5/550142",
        "call +1990-12-12",
        "call 34 56\n1990-12-12",
        "call 34 56\r\n1990-12-12",
        "call 34/56/1990-12-12",
        "call 34_56_1990-12-12",
        "call three four 1990-12-12",
        "call 550142/5/1990-12-12",
    ],
)
def test_a_date_joined_to_more_digits_through_any_separator_is_masked_whole(text: str) -> None:
    assert mask(text) == f"call {PHONE}"


def test_a_line_break_next_to_a_date_acts_the_same_whatever_the_break_is() -> None:
    for before, after in [("34 56", "1990-12-12"), ("ticket 0032", "2026-12-01")]:
        results = {mask(f"{before}{brk}{after}") for brk in ("\n", "\r\n", "\r", "\u2028", "\x85")}
        assert len(results) == 1
        assert PHONE in results.pop()


@pytest.mark.parametrize(
    "text",
    [
        "expires 2026-12-01\nticket 0032",
        "ticket 0032 expires 2026-12-01\nnext",
        "due 2026-12-01\n10:30",
        "at 10:30\n2026-12-01",
        "2026-12-01 one more week",
        "one 2026-12-01",
        "2026-12-01\n5 tickets",
        "7\n2026-12-01",
        "2026-12-01\n2026-12-02",
        "2026-12-01, 2026-12-02 and 2026-12-03",
        "from 2026-12-01 / to 2026-12-02",
        "window 2026-12-01_2026-12-02",
    ],
)
def test_a_date_stays_when_no_digit_group_touches_it(text: str) -> None:
    assert redaction.redact_contact(text) == (text, 0)


# 3. join-rule gaps
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # spelled-out digits across , / _ and line breaks
        ("eight, seven, six, five, five, five, zero, one, four, two", PHONE),
        ("eight/seven/six/five/five/five/zero/one/four/two", PHONE),
        ("eight_seven_six_five_five_five_zero_one_four_two", PHONE),
        ("eight\nseven\nsix\nfive\nfive\nfive\nzero\none\nfour\ntwo", PHONE),
        ("call eight seven six, five five five, zero one four two", f"call {PHONE}"),
        # a single digit between two groups
        ("call 876/5/550142", f"call {PHONE}"),
        ("call 876/55/5/0142", f"call {PHONE}"),
        ("call 876 55\n5\n0142", f"call {PHONE}"),
        ("call +33/6/12/34/56", f"call {PHONE}"),
        ("call 876, 5, 550142", f"call {PHONE}"),
        # international numbers split after ten or more digits
        ("call +44 7911 1234\n56", f"call {PHONE}"),
        ("call +44/7911/1234/56", f"call {PHONE}"),
        ("call 0044 7911 1234/56", f"call {PHONE}"),
        ("call 1234/5678/90/12", f"call {PHONE}"),
        ("call +1 876 555 0199, 14", f"call {PHONE}"),
        # a digit word glued to a numeral
        ("call 876five550142", f"call {PHONE}"),
        ("call 876five five five 0142", f"call {PHONE}"),
        ("call 8765five five0142", f"call {PHONE}"),
    ],
)
def test_the_join_rule_closes_the_gaps_reviewers_found(text: str, expected: str) -> None:
    assert mask(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "one, two, three, four, five, six",
        "approve one, two or three",
        "1, 2, 3, 4, 5, 6, 7",
        "1\n2\n3\n4\n5\n6\n7",
        "1/12/3/14/5",
        "pick 12, 3 or 15",
        "ref 12345, floor 3",
        "he phoned one two and someone else",
        "call phone one",
        "call 876 555 0199, 15 minutes",
        "ticket 0032, 15 minutes",
    ],
)
def test_the_new_join_rules_leave_ordinary_text_alone(text: str) -> None:
    masked = mask(text)
    if "0199" in text:
        assert masked == text.replace("876 555 0199", PHONE)
    else:
        assert masked == text


def test_two_separate_numbers_stay_two_after_the_join_changes() -> None:
    assert mask("+44 7911 123456\n+44 7911 123457") == f"{PHONE}\n{PHONE}"
    assert mask("876 555 0199 / 876 555 0200") == f"{PHONE} / {PHONE}"
    assert mask("call 876 555 0199,\n(876) 555 0200") == f"call {PHONE},\n{PHONE}"
    assert mask("0032\n+44 7911 123456") == f"0032\n{PHONE}"


@pytest.mark.parametrize(
    "text",
    [
        "call 1990-12-12\n34 56",
        "call 34/56/1990-12-12",
        "call +1990-12-12",
        "eight, seven, six, five, five, five, zero, one, four, two",
        "call 876/5/550142",
        "call +44 7911 1234\n56",
        "call 876five550142",
        "due 2026-12-01 10:5550199",
        "5550199:30 2026-12-01",
        "at 10:5550199 2026-12-01",
    ],
)
def test_the_new_rules_are_idempotent(text: str) -> None:
    once = mask(text)
    assert redaction.redact_contact(once) == (once, 0)
