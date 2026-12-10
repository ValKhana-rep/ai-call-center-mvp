"""I10 (Gate A G-49 / R16): contact masking of Frappe Flow tool results, adversarial formats.

``apps/ai_call_center/ai_call_center/call_redaction.py`` (``redact_contact_strict``) and
``flow_mask.py`` have no Frappe import, so the root suite runs them directly. The Frappe side
(``tests/test_flow_masking.py``) checks the callback response, the rate limit and the audit row.

Every case is a synthetic contact value (``+1 876 555 01xx``, ``@mail-leak.test``); nothing is sent.
"""

from __future__ import annotations

import json
import random
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
APPS = REPO / "apps" / "ai_call_center"
if str(APPS) not in sys.path:
    sys.path.insert(0, str(APPS))

from ai_call_center import call_redaction, flow_mask  # type: ignore[import-not-found]  # noqa: E402

PHONE = "[redacted:phone]"
EMAIL = "[redacted:email]"


def strict(text: str) -> str:
    return str(call_redaction.redact_contact_strict(text)[0])


# --- the L-MASK-1 residual separators and adversarial formats ---


@pytest.mark.parametrize(
    "text",
    [
        "876 555 0199",  # the plain form (LEAK-01 already masks this)
        "876/555/0199",  # slash, the first residual separator
        "876,555,0199",  # comma
        "876, 555, 0199",  # comma and space
        "876_555_0199",  # underscore
        "876.555.0199",  # dot
        "876 / 555 , 0199 _ 0100",  # mixed separators and spaces
        "876-555_0199/0100",  # hyphen, underscore, slash
        "(876)/555-0199",  # parenthesis and slash
        "[876] 555/0199",  # square brackets
        "876:555:0199",  # colon
        "876|555|0199",  # pipe
        "+1/876/555/0199",  # country code with a slash
        "876\u2013555\u20140199",  # en dash and em dash
        "876\u2212555\u22120199",  # minus sign
        "876\uff0d555\uff0d0199",  # fullwidth hyphen-minus
        "876\u00a0555\u00a00199",  # no-break space
        "876\u3000555\u30000199",  # ideographic space
        "876\t555\t0199",  # tab
        "876\n555 0199",  # line break (LEAK-01 keeps this as a known residual; strict does not)
        "876\u200b555\u200b0199",  # zero-width space between digit groups
        "876\u2060555\u20600199",  # word joiner
        "876\u00ad555\u00ad0199",  # soft hyphen
        "876\u202a555\u202a0199\u202c",  # bidi embedding controls
        "\ufeff876 555 0199",  # byte order mark
        "\uff18\uff17\uff16 \uff15\uff15\uff15 \uff10\uff11\uff19\uff19",  # fullwidth digits
        "\u0668\u0667\u0666 \u0665\u0665\u0665 \u0660\u0661\u0669\u0669",  # Arabic-Indic digits
    ],
)
def test_a_phone_number_in_any_separator_format_is_masked(text: str) -> None:
    assert strict(text) == PHONE


@pytest.mark.parametrize(
    "text, expected",
    [
        ("call 876/555/0199 now", "call [redacted:phone] now"),
        ("call 876,555,0199, then 876_555_0100", "call [redacted:phone], then [redacted:phone]"),
        ("a 5550199 b", "a [redacted:phone] b"),  # 7 digits: the lower bound
        ("x 123456789012345678901234 y", "x [redacted:phone] y"),  # no upper bound
        ("876\u200b555\u200b0199 and 876/555/0199", "[redacted:phone] and [redacted:phone]"),
    ],
)
def test_adjacent_numbers_and_mixed_formats_are_each_masked(text: str, expected: str) -> None:
    assert strict(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "jo.contact@mail-leak.test",
        "jo.contact\u200b@mail-leak.test",  # zero-width space inside the address
        "jo.contact\u2063@mail-leak.test",  # invisible separator
        "jo.contact\uff20mail-leak.test",  # fullwidth at sign (NFKC makes it ASCII)
        "JO.CONTACT@MAIL-LEAK.TEST",
        "j\u00f6@m\u00fcnchen.de",  # Unicode local part and domain
        "jo@ex\u00e4mple.xn--p1ai",
        "mail a_b+c/d=e?f'g@example.test",
    ],
)
def test_an_e_mail_address_is_masked_whole(text: str) -> None:
    masked = strict(text)
    assert "@" not in masked
    assert "mail-leak" not in masked and "example.test" not in masked
    assert EMAIL in masked


def test_the_e_mail_and_phone_together_leave_no_contact_behind() -> None:
    # numbers joined by " / " are one run under the strict separators: one placeholder (fail closed)
    text = "jo.contact@mail-leak.test / 876/555/0199 / 876_555_0100"
    assert strict(text) == f"{EMAIL} / {PHONE}"
    assert strict("jo.contact@mail-leak.test / 876/555/0199") == f"{EMAIL} / {PHONE}"


# --- what must stay legible: digit runs and e-mail addresses only ---


@pytest.mark.parametrize(
    "text",
    [
        "HD Ticket 0032 backlog",
        "Callback at 4 pm, ref 12345, floor 3",
        "123456 is six digits",
        "status open, priority high",
        "Workload balancing after shift change",
        "expires 2026-12-01",
        "2026-02-28 \u2013 2026-03-01",  # a spaced dash range of two real dates: both kept
    ],
)
def test_ordinary_text_is_left_alone(text: str) -> None:
    assert strict(text) == text
    assert call_redaction.redact_contact_strict(text)[1] == 0


def test_a_real_date_is_kept_and_a_phone_beside_it_is_masked() -> None:
    assert strict("on 2026-12-01 call 876 555 0199") == f"on 2026-12-01 call {PHONE}"
    assert strict("2026-12-01, then 876/555/0199") == f"2026-12-01, then {PHONE}"


def test_a_date_joined_to_a_number_by_a_slash_or_underscore_is_masked_with_it() -> None:
    # Since PR #61 LEAK-01 masks the date when a short digit run touches it (``01/876``). The strict
    # masker used to keep the date there (it ran LEAK-01 on its own output); it now masks the union
    # with LEAK-01 (Opus review of PR #55, F-3).
    for text, expected in (
        ("on 2026-12-01/876/555/0199", f"on {PHONE}"),
        ("2026-12-01_876_555_0199 ok", f"{PHONE} ok"),
    ):
        assert call_redaction.redact_contact(text)[0] == expected
        assert strict(text) == expected


def test_a_date_glued_to_a_phone_by_a_separator_is_not_a_delimiter() -> None:
    # 2026-12-01 followed by a digit through a dash is one run, as in redact_contact
    assert strict("876-555-2026-12-01") == PHONE


def test_masking_is_idempotent_for_strict() -> None:
    once = strict("jo@mail-leak.test 876/555/0199 876\u200b555\u200b0100 HD Ticket 0032")
    assert strict(once) == once


def test_strict_counts_each_replacement() -> None:
    assert call_redaction.redact_contact_strict("876/555/0199 and jo@mail-leak.test") == (
        f"{PHONE} and {EMAIL}",
        2,
    )


_PLACEHOLDER = re.compile(r"\[redacted:\w+\]")


def _units_left(masked: str) -> int:
    """Digits and digit words that survive outside a placeholder."""
    return len(call_redaction._UNIT.findall(_PLACEHOLDER.sub("#", masked)))


def _leak01_on_the_original(text: str) -> str:
    """LEAK-01 on the original text (normalised like the strict masker), not on its output."""
    return str(call_redaction.redact_contact(call_redaction._without_format_characters(text))[0])


def test_the_strict_masker_is_never_weaker_than_leak01() -> None:
    # Opus review of PR #55 (F-3): the strict placeholder stops LEAK-01 joining digit words and
    # digits, so running LEAK-01 on the strict output left ``eight seven six`` of a number LEAK-01
    # masks whole. The strict masker now masks the union of both maskers' spans, computed on the
    # original text. The property: no digit or digit word that LEAK-01 masks in the original text
    # survives in the strict output.
    assert call_redaction.redact_contact("876 555 0199") == (PHONE, 1)
    assert strict("my number is eight seven six 555 0199") == f"my number is {PHONE}"
    assert strict("+1 eight seven six 555 0199") == PHONE
    assert strict("876|555 0199") == PHONE  # the opposite case: strict-only fragments
    samples = [
        "my number is eight seven six 555 0199",
        "+1 eight seven six 555 0199",
        "876|555 0199",
        "876/555/0199",
        "876 555 0199",
        "eight seven six five five five zero one nine nine",
        "1990-12-12 34 56",
        "34/56/1990-12-12",
        "+44 7911 1234\n56",
        "jo@localhost and jo@mail-leak.test",
        "876_555_0199, call me",
        "1234567 5 5-six\n )-/-123456",  # an earlier strict version masked the tail by accident
    ]
    for sample in samples:
        masked, _count = call_redaction.redact_contact_strict(sample)
        assert masked != sample, sample
        assert call_redaction.redact_contact(masked) == (masked, 0), sample
        assert _units_left(masked) <= _units_left(_leak01_on_the_original(sample)), (sample, masked)


def test_the_strict_masker_never_leaves_what_leak01_masks_on_random_text() -> None:
    rng = random.Random(55)  # noqa: S311 (a seeded test generator, not a secret)
    atoms = [
        *("eight", "seven", "six", "one", "zero", "5", "55", "555", "0199", "876", "+1"),
        *("2026-12-01", "2026-02-30", "jo@mail-leak.test", "9", "12", "123456", "1234567"),
        *("hello", "\u200b", "\uff15\uff15"),
    ]
    gaps = ["", " ", " ", "-", "/", "\n", ".", "(", ")", "_", "|"]
    for _ in range(4000):
        sample = "".join(rng.choice(atoms) + rng.choice(gaps) for _ in range(rng.randint(1, 12)))
        masked = strict(sample)
        assert _units_left(masked) <= _units_left(_leak01_on_the_original(sample)), (sample, masked)
        assert strict(masked) == masked, sample  # idempotent


def _leak01_on_the_raw(text: str) -> str:
    """LEAK-01 on the text exactly as the caller sent it: no normalisation, format characters and
    fullwidth dashes intact."""
    return str(call_redaction.redact_contact(text)[0])


_RAW_REVIEW_CASES = [
    # Opus review of PR #55 at fcb8548, N-7: raw LEAK-01 masked units that the strict masker left
    "123456  seven-\u200b 123456\u00a05_five,5\u20130199:six|",
    "12_1999-01-31\uff0d(876),six5.876\u200b+1-five_zero)",
    "ref 2026\uff0d12\uff0d01 ph 876 555 0199",
    "ticket 0032\u200b phone 876-555-0199 ext 12",
    "876\u200b555\u200b0199",
    "+1\u00ad876\u00ad555\u00ad0199",
]


@pytest.mark.parametrize("sample", _RAW_REVIEW_CASES)
def test_the_strict_masker_is_never_weaker_than_leak01_on_the_raw_text(sample: str) -> None:
    masked = strict(sample)
    assert _units_left(masked) <= _units_left(_leak01_on_the_raw(sample)), (sample, masked)
    assert _units_left(masked) <= _units_left(_leak01_on_the_original(sample)), (sample, masked)
    assert strict(masked) == masked  # idempotent


def _split_units(text: str) -> tuple[int, int]:
    """(digits, digit words) outside a placeholder, counted separately."""
    found = call_redaction._UNIT.findall(_PLACEHOLDER.sub("#", text))
    return sum(len(unit) == 1 for unit in found), sum(len(unit) > 1 for unit in found)


def test_the_strict_masker_never_leaves_what_leak01_masks_in_the_raw_text() -> None:
    """N-7 property: on random text with zero-width spaces, soft hyphens and fullwidth dashes (the
    characters that make LEAK-01 group the raw text differently from the normalised text) no digit
    and no digit word that LEAK-01 masks in the RAW text survives in the strict output. The
    comparison is LEAK-01 on the raw text, not on the normalised text. Digits and words are
    counted apart, so a surviving word cannot hide behind a masked digit."""
    rng = random.Random(77)  # noqa: S311 (a seeded test generator, not a secret)
    atoms = [
        *(
            "eight",
            "seven",
            "six",
            "five",
            "one",
            "zero",
            "5",
            "55",
            "555",
            "0199",
            "876",
            "+1",
            "-",
            "1",
        ),
        *(
            "2026-12-01",
            "2026\uff0d12\uff0d01",
            "1999-01-31",
            "9",
            "12",
            "123456",
            "1234567",
            "hello",
        ),
        *("\u200b", "\u00ad", "\uff0d", "\u2013", "\uff15\uff15", "\u200d", "\ufeff"),
    ]
    gaps = [
        "",
        "",
        " ",
        " ",
        "-",
        "\u200b",
        "\u00ad",
        "\uff0d",
        "/",
        "\n",
        ".",
        "(",
        ")",
        "_",
        ",",
        "\u00a0",
        "|",
        ":",
    ]
    interesting = 0
    for _ in range(6000):
        sample = "".join(rng.choice(atoms) + rng.choice(gaps) for _ in range(rng.randint(1, 14)))
        masked = strict(sample)
        raw_digits, raw_words = _split_units(_leak01_on_the_raw(sample))
        digits, words = _split_units(masked)
        assert digits <= raw_digits and words <= raw_words, (sample, masked)
        assert strict(masked) == masked, sample  # idempotent
        interesting += sum(_split_units(_leak01_on_the_raw(sample))) < sum(
            _split_units(sample)
        )  # LEAK-01 masked something
    assert interesting > 500  # the generator reaches inputs in which LEAK-01 masks something


# The invisible characters of the C-1 cases, by code point (none is written out in the source).
_INVISIBLE = (0x200B, 0xAD, 0x2060, 0x200D, 0xFEFF, 0xFF0D, 0x2013)
ZWSP, SHY, WJ, ZWJ, BOM, FWDASH, ENDASH = (chr(c) for c in _INVISIBLE)

_EMAIL_REVIEW_CASES = [
    # Opus review of PR #69 at c3f47fd, C-1: two addresses glued by an invisible character.
    # Normalising removes the character, and the matcher then takes the first address up to the
    # second ``@``; LEAK-01 on the raw text masks both addresses.
    f"x@y.test876123456{ZWSP}x@y.test123456",
    f"a@b.test1{SHY}c@d.test2",
    f"a@b.test1{WJ}c@d.test2 ph 876 555 0199",
    f"mail a1@b2.test{ZWJ}3c@d4.test5 now",
    f"a@b.test1{ZWSP}{ZWSP}c@d.test2{ZWSP}q@r.test3",
]


@pytest.mark.parametrize("sample", _EMAIL_REVIEW_CASES)
def test_two_addresses_glued_by_an_invisible_character_are_both_masked(sample: str) -> None:
    masked = strict(sample)
    assert "@" not in masked  # no address, and no fragment of one, survives
    assert not re.search(r"\d", _PLACEHOLDER.sub("#", masked))  # nor a digit of one
    assert masked.count(EMAIL) >= 1
    assert _split_units(masked) <= _split_units(_leak01_on_the_raw(sample))
    assert strict(masked) == masked  # idempotent


def test_the_review_case_leaves_nothing_of_either_address() -> None:
    masked, count = call_redaction.redact_contact_strict(f"x@y.test876123456{ZWSP}x@y.test123456")
    assert masked == EMAIL
    assert count == 1


def test_digits_that_a_wider_address_hides_do_not_free_the_number_beside_them() -> None:
    """The address LEAK-01 finds in the raw text hides the digits that, in the normalised text,
    joined ``0199`` to a number LEAK-01 masks there. What the masker masked before C-1 is still
    masked (it is carried over): ``0199`` does not survive."""
    sample = f"q@r.test123456five{ZWSP}x@y.test876123456{ZWJ}0199/"
    masked = strict(sample)
    assert "0199" not in masked and "@" not in masked, masked
    assert _units_left(masked) <= _units_left(_leak01_on_the_original(sample))
    assert _units_left(masked) <= _units_left(_leak01_on_the_raw(sample))


def test_the_strict_masker_is_never_weaker_than_leak01_on_raw_text_with_e_mails() -> None:
    """C-1 property: the N-7 property over an alphabet that holds e-mail addresses, also glued to
    one another and to digits by zero-width space, soft hyphen, word joiner and zero-width joiner.
    For every string: no ``@`` that LEAK-01 masks in the RAW text survives (the strict output
    holds no more ``@`` than LEAK-01's output on the raw text), no digit and no digit word that
    LEAK-01 masks in the raw text survives, and masking the output changes nothing."""
    rng = random.Random(69)  # noqa: S311 (a seeded test generator, not a secret)
    atoms = [
        *("x@y.test", "x@y.test876123456", "a1@b2.test", "jo@mail-leak.test"),
        *("q@r.test123456", "m@n.test5"),
        *("876", "555", "0199", "5", "55", "1", "123456", "+1", "-", "hello"),
        *("eight", "seven", "five", "zero"),
        *("2026-12-01", "1999-01-31"),
        *(ZWSP, SHY, WJ, ZWJ, BOM, FWDASH, ENDASH),
    ]
    gaps = ["", "", "", " ", " ", "-", ZWSP, ZWSP, SHY, WJ, ZWJ, "/", "\n", ".", "_", ",", ":"]
    glued = 0
    for _ in range(6000):
        sample = "".join(rng.choice(atoms) + rng.choice(gaps) for _ in range(rng.randint(1, 12)))
        masked = strict(sample)
        raw_out = _leak01_on_the_raw(sample)
        assert masked.count("@") <= raw_out.count("@"), (sample, masked)
        raw_digits, raw_words = _split_units(raw_out)
        digits, words = _split_units(masked)
        assert digits <= raw_digits and words <= raw_words, (sample, masked)
        assert strict(masked) == masked, sample  # idempotent
        glued += raw_out.count(EMAIL) > _leak01_on_the_original(sample).count(EMAIL)
    assert glued > 50  # the generator reaches inputs where the raw text holds extra addresses


# --- structured masking: JSON tool results ---


def test_a_structured_result_is_masked_value_by_value_keys_included() -> None:
    value = {
        "876/555/0199": "key holds a number",
        "ticket": {"phone": "876\u200b555\u200b0199", "note": "mail jo@mail-leak.test", "n": 12},
        "rows": ["876_555_0100", 5, None, True],
    }
    masked, count = flow_mask.mask_value(value)
    assert masked == {
        PHONE: "key holds a number",
        "ticket": {"phone": PHONE, "note": f"mail {EMAIL}", "n": 12},
        "rows": [PHONE, 5, None, True],
    }
    assert count == 4


def test_a_json_tool_result_carried_as_text_is_masked_as_data() -> None:
    content = json.dumps({"detail": "call 876\u2013555\u20130199", "id": "HD Ticket 0032"})
    masked, count = flow_mask.mask_content(content)
    assert json.loads(masked) == {"detail": "call [redacted:phone]", "id": "HD Ticket 0032"}
    assert count == 1


def test_a_plain_text_tool_result_is_masked_as_text() -> None:
    assert flow_mask.mask_content("reach 876/555/0199") == (f"reach {PHONE}", 1)


def test_a_json_scalar_text_is_masked_as_text() -> None:
    assert flow_mask.mask_content("8765550199") == (PHONE, 1)


def test_a_callback_body_keeps_its_shape_and_masks_the_result() -> None:
    body = json.dumps(
        {
            "message": {
                "content": json.dumps({"phone": "+1 876 555 0199", "ok": True}),
                "is_error": False,
                "prompt": "Reassign to team, contact 876/555/0100?",
            }
        }
    ).encode("utf-8")
    out, count = flow_mask.mask_callback_body(body)
    parsed = json.loads(out)
    assert parsed["message"]["is_error"] is False
    assert json.loads(parsed["message"]["content"]) == {"phone": PHONE, "ok": True}
    assert parsed["message"]["prompt"] == f"Reassign to team, contact {PHONE}?"
    assert count == 2  # the phone in the result, and the number in the prompt
    assert b"555" not in out


def test_a_frappe_error_body_is_masked_as_a_whole() -> None:
    body = json.dumps(
        {"exc_type": "Forbidden", "exception": "caller 876_555_0199 refused"}
    ).encode()
    out, _ = flow_mask.mask_callback_body(body)
    assert json.loads(out)["exception"] == f"caller {PHONE} refused"


def test_an_unparseable_body_fails_closed_to_the_fixed_error() -> None:
    out, count = flow_mask.mask_callback_body(b"<html>876 555 0199</html>")
    assert count == 0
    assert out == flow_mask.FAILED_BODY
    parsed = json.loads(out)
    assert parsed["message"]["is_error"] is True
    assert flow_mask.FAILED_CONTENT in parsed["message"]["content"]
    assert b"555" not in out


def test_an_empty_body_is_null_and_stays_null() -> None:
    assert flow_mask.mask_callback_body(b"") == (b"null", 0)
    assert flow_mask.mask_callback_body(None) == (b"null", 0)


def test_a_body_with_invalid_utf8_fails_closed() -> None:
    out, _ = flow_mask.mask_callback_body(b"\xff\xfe 876 555 0199")
    assert out == flow_mask.FAILED_BODY


def test_no_digit_run_of_seven_or_more_survives_a_masked_body() -> None:
    samples = [
        "876\uff0d555\uff0d0199",
        "876 / 555 , 0199",
        "8765550199\u200b0100",
        "x\u00a0876\u3000555\u30000199",
    ]
    for sample in samples:
        masked = json.loads(
            flow_mask.mask_callback_body(json.dumps({"message": {"content": sample}}).encode())[0]
        )
        digits = re.findall(r"\d", masked["message"]["content"])
        assert len(digits) < 7, sample
