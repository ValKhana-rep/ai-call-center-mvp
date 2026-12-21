"""PR #55 Council changes (2026-12-10), the pure part (no Frappe).

B-1 version exemption, C-2 subject key, B-2 code-only error body, MSK-11 fail-closed, and the
linear-time e-mail matchers (Opus #61 prerequisite).

The Frappe side (the one rate-limit count at the gate, the callback on a real response) is in
``tests/test_flow_masking.py`` of the app (apps/ai_call_center). Every value is synthetic.
"""

from __future__ import annotations

import json
import random
import re
import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
APPS = REPO / "apps" / "ai_call_center"
if str(APPS) not in sys.path:
    sys.path.insert(0, str(APPS))

from ai_call_center import call_redaction, flow_mask  # type: ignore[import-not-found]  # noqa: E402

PHONE = "[redacted:phone]"
SUBJECT = "[subject withheld]"
VERSION = "2026-12-10 10:04:05.123456"


def body(content: object) -> bytes:
    text = content if isinstance(content, str) else json.dumps(content)
    return json.dumps({"message": {"content": text, "is_error": False}}).encode()


def masked(content: object) -> dict[str, Any]:
    out, _ = flow_mask.mask_callback_body(body(content))
    result: dict[str, Any] = json.loads(json.loads(out)["message"]["content"])
    return result


# --- B-1 / MSK-09: the exact-datetime exemption ---


@pytest.mark.parametrize("key", ["version", "expected_version"])
@pytest.mark.parametrize(
    "value",
    [VERSION, "2026-12-10 10:04:05", "2026-12-10 10:04:05.1", "1999-01-01 00:00:00.000000"],
)
def test_an_exact_datetime_under_version_keys_is_kept(key: str, value: str) -> None:
    assert masked({"ticket": {key: value}}) == {"ticket": {key: value}}


@pytest.mark.parametrize("key", ["version", "expected_version"])
def test_the_exemption_holds_at_any_depth(key: str) -> None:
    nested = {"a": [{"b": {"c": [{key: VERSION}]}}], key: VERSION}
    assert masked(nested) == nested
    out, _ = flow_mask.mask_callback_body(
        json.dumps({"message": {"content": "{}", key: VERSION}}).encode()
    )
    assert (
        json.loads(out)["message"][key] == VERSION
    )  # a version beside the content, in the message itself


def test_an_unmasked_datetime_would_have_been_destroyed_without_the_exemption() -> None:
    # the bug B-1 fixes: the strict phone matcher masks the 14 digits of a datetime
    assert call_redaction.redact_contact_strict(VERSION)[0] != VERSION
    assert call_redaction.redact_contact_strict(f"x {VERSION}")[0] != f"x {VERSION}"


@pytest.mark.parametrize("key", ["version", "expected_version"])
@pytest.mark.parametrize(
    "value",
    [
        f"{VERSION} 876 555 0199",  # an appended phone
        f"{VERSION}\n",  # a trailing newline
        f" {VERSION}",
        "2026-12-10T10:04:05.123456",  # not the stored format
        "2026-12-10 10:04:05.1234567",  # seven fractional digits
        "2026-12-10 10:04",
        "２０２６-12-10 10:04:05",  # noqa: RUF001  (fullwidth digits)
        "0876-55-50 19:90:00",  # the shape, not a calendar date or a time (N-1)
        "2026-02-30 10:04:05",
        "2026-12-10 24:00:00",
        "0000-12-10 10:04:05",
        "876 555 0199",
        "jo@mail-leak.test",
        "not a date",
        "",
    ],
)
def test_a_value_that_does_not_fully_match_is_replaced_whole(key: str, value: str) -> None:
    assert masked({"ticket": {key: value}}) == {"ticket": {key: flow_mask.WITHHELD}}
    assert flow_mask.WITHHELD == "[withheld]"


@pytest.mark.parametrize(
    "value", [8765550199, 20261210100405, ["876 555 0199"], {"x": "876 555 0199"}, True]
)
def test_a_non_text_value_under_a_version_key_is_replaced_whole(value: object) -> None:
    assert masked({"version": value}) == {"version": flow_mask.WITHHELD}


def test_an_absent_version_stays_absent() -> None:
    assert masked({"version": None}) == {"version": None}


def test_the_same_datetime_under_another_key_is_masked() -> None:
    out = masked(
        {"modified": VERSION, "versions": VERSION, "Version": VERSION, "note": f"v {VERSION}"}
    )
    assert all(value != VERSION for value in out.values())
    assert PHONE in out["modified"]


def test_every_other_value_beside_a_version_is_still_masked() -> None:
    out = masked({"version": VERSION, "phone": "876 555 0199", "email": "jo@mail-leak.test"})
    assert out == {"version": VERSION, "phone": PHONE, "email": "[redacted:email]"}


def test_a_version_key_that_hides_in_a_masked_key_is_not_exempt() -> None:
    # keys are masked as values too; a key that is not exactly ``version`` gets no exemption
    out = masked({"version 876 555 0199": VERSION})
    assert list(out) == [f"version {PHONE}"]
    assert out[f"version {PHONE}"] != VERSION


def test_the_version_count_is_zero_when_kept_and_one_when_replaced() -> None:
    assert flow_mask.mask_value({"version": VERSION}) == ({"version": VERSION}, 0)
    assert flow_mask.mask_value({"version": "x 876 555 0199"}) == ({"version": "[withheld]"}, 1)


# --- C-2 / MSK-10: the subject key ---


@pytest.mark.parametrize(
    "value", ["Marjorie Quillfeather", "", "876 555 0199", None, 7, ["a"], {"x": "Bob"}]
)
def test_the_subject_value_becomes_the_placeholder_whatever_it_is(value: object) -> None:
    assert masked({"ticket": {"subject": value}}) == {"ticket": {"subject": SUBJECT}}


def test_the_subject_rule_holds_at_any_depth_and_in_rows() -> None:
    rows = {
        "result": [{"ticket": "0032", "subject": "Dana Whitfield, 12 Hope Rd"}],
        "a": {"b": [{"subject": "Z"}]},
    }
    out = masked(rows)
    assert out["result"][0]["subject"] == SUBJECT
    assert out["a"]["b"][0]["subject"] == SUBJECT
    assert out["result"][0]["ticket"] == "0032"
    assert "Dana" not in json.dumps(out)


def test_the_subject_beside_the_content_is_replaced_too() -> None:
    out, _ = flow_mask.mask_callback_body(
        json.dumps({"message": {"content": "{}", "subject": "Dana"}, "subject": "Dana"}).encode()
    )
    parsed = json.loads(out)
    assert parsed["subject"] == SUBJECT
    assert parsed["message"]["subject"] == SUBJECT


@pytest.mark.parametrize(
    "key", ["Subject", "SUBJECT", "subject_line", "subjects", " subject", "subject "]
)
def test_only_the_exact_subject_key_is_replaced(key: str) -> None:
    # other keys keep their ordinary masking (the typed columns hold no free text)
    assert masked({key: "Dana Whitfield"}) == {key: "Dana Whitfield"}


def test_a_subject_is_replaced_in_text_that_is_not_json_only_by_the_contact_masker() -> None:
    # not JSON data: the placeholder rule needs a key, so only the strict contact masker applies
    out, _ = flow_mask.mask_callback_body(body("subject: Dana 876 555 0199"))
    assert json.loads(out)["message"]["content"] == f"subject: Dana {PHONE}"


def test_a_subject_that_is_already_the_placeholder_counts_nothing() -> None:
    assert flow_mask.mask_value({"subject": SUBJECT}) == ({"subject": SUBJECT}, 0)
    assert flow_mask.mask_value({"subject": "Dana"}) == ({"subject": SUBJECT}, 1)


def test_a_version_and_a_subject_together() -> None:
    out = masked({"ticket": {"subject": "Dana Whitfield", "version": VERSION, "status": "Open"}})
    assert out == {"ticket": {"subject": SUBJECT, "version": VERSION, "status": "Open"}}


# --- MSK-11: any exception fails closed ---


@pytest.mark.parametrize(
    "error", [KeyError("k"), ZeroDivisionError(), AttributeError("a"), RuntimeError("r"), OSError()]
)
def test_a_masker_exception_of_any_type_returns_the_fixed_error(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def boom(_parsed: object) -> object:
        raise error

    monkeypatch.setattr(flow_mask, "mask_callback_payload", boom)
    out, count = flow_mask.mask_callback_body(body({"phone": "876 555 0199"}))
    assert (out, count) == (flow_mask.FAILED_BODY, 0)
    assert b"555" not in out


def test_a_deeply_nested_body_fails_closed() -> None:
    deep = ("[" * 5000 + '"876 555 0199"' + "]" * 5000).encode()
    out, _ = flow_mask.mask_callback_body(deep)
    assert out == flow_mask.FAILED_BODY


# --- B-2: the code-only error body and the classification ---


def test_the_error_body_has_one_shape_and_nothing_else() -> None:
    out = flow_mask.error_body("flow_tool_refused", "corr-0123456789ab")
    assert out == (
        b'{"message":{"content":"{\\"code\\":\\"flow_tool_refused\\",\\"correlation_id\\":\\"corr-0123456789ab\\"}",'
        b'"is_error":true}}'
    )
    parsed = json.loads(out)
    assert set(parsed) == {"message"}
    assert set(parsed["message"]) == {"content", "is_error"}
    assert parsed["message"]["is_error"] is True
    assert json.loads(parsed["message"]["content"]) == {
        "code": "flow_tool_refused",
        "correlation_id": "corr-0123456789ab",
    }


@pytest.mark.parametrize(
    "code",
    [
        None,
        "",
        7,
        "Marjorie Quillfeather",
        "876 555 0199",
        "jo@mail-leak.test",
        "has-hyphen",
        "UPPER",
        "1x",
        "a" * 65,
        "x\n",
    ],
)
def test_a_code_that_is_not_a_plain_token_falls_back_to_tool_error(code: object) -> None:
    out = flow_mask.error_body(code, "corr-0123456789ab")
    assert json.loads(json.loads(out)["message"]["content"])["code"] == "tool_error"
    assert b"Marjorie" not in out and b"555" not in out and b"mail-leak" not in out


@pytest.mark.parametrize(
    "correlation_id",
    [None, "", 7, "Marjorie Quillfeather", "876 555 0199", "short", "a b c d e f g h", "x" * 200],
)
def test_a_correlation_id_that_is_not_an_identifier_is_dropped(correlation_id: object) -> None:
    out = flow_mask.error_body("tool_error", correlation_id)
    assert json.loads(json.loads(out)["message"]["content"])["correlation_id"] == ""


@pytest.mark.parametrize("status", [400, 403, 417, 500, 503])
def test_an_http_error_status_is_an_error_whatever_the_body(status: int) -> None:
    assert flow_mask.has_error_signal({"message": {"content": "{}", "is_error": False}}, status)
    assert flow_mask.has_error_signal(None, status)


@pytest.mark.parametrize("status", [None, 200, 204, 302, 399])
def test_a_success_status_is_not_an_error_by_itself(status: int | None) -> None:
    assert not flow_mask.has_error_signal({"message": {"content": "{}", "is_error": False}}, status)
    assert not flow_mask.has_error_signal(None, status)
    assert not flow_mask.has_error_signal([], status)


@pytest.mark.parametrize("marker", sorted(flow_mask.ERROR_MARKERS))
def test_every_framework_error_field_marks_an_error_at_the_top_or_in_the_message(
    marker: str,
) -> None:
    assert flow_mask.has_error_signal({marker: "x"}, 200)
    assert flow_mask.has_error_signal({"message": {"content": "{}", marker: "x"}}, 200)
    assert not flow_mask.has_error_signal(
        {"message": {"content": "{}", "deeper": {marker: "x"}}}, 200
    )


def test_is_error_marks_an_error_at_the_top_or_in_the_message() -> None:
    assert flow_mask.has_error_signal({"message": {"content": "x", "is_error": True}}, 200)
    assert flow_mask.has_error_signal({"is_error": True}, 200)
    assert not flow_mask.has_error_signal({"message": {"content": "x", "is_error": False}}, 200)


def test_the_error_markers_are_exactly_the_documented_set() -> None:
    assert {
        "exc",
        "exc_type",
        "_exc_source",
        "_server_messages",
        "_error_message",
        "_debug_messages",
    } == flow_mask.ERROR_MARKERS


# --- Opus #61 prerequisite: the e-mail matchers are linear ---

LONG = 100_000
BUDGET_SECONDS = (
    # a quadratic scan takes about 18 s at 100,000 characters, so 5 s still separates linear from
    # quadratic work; 1.0 s was flaky under CI and two-agent CPU load (1.004 s on main 55278c6)
    5.0
)


def _long_inputs() -> list[tuple[str, str]]:
    return [
        ("unbroken token", "a" * LONG),
        ("hyphens", "a-" * (LONG // 2)),
        ("dots", "a." * (LONG // 2)),
        ("local part then a long label", "a" * (LONG // 2) + "@" + "b" * (LONG // 2) + "-"),
        ("many at signs", "@a" * (LONG // 2)),
        ("a long dotted domain without a top-level domain", "x@" + "b." * (LONG // 2)),
        ("percent and plus runs", "a%+" * (LONG // 3)),
        ("unicode word characters", "é" * LONG),
    ]


@pytest.mark.parametrize(("name", "text"), _long_inputs(), ids=[name for name, _ in _long_inputs()])
@pytest.mark.parametrize(
    "function",
    [call_redaction.redact, call_redaction.redact_contact, call_redaction.redact_contact_strict],
    ids=["redact", "redact_contact", "redact_contact_strict"],
)
def test_a_long_unbroken_token_is_masked_in_bounded_time(
    name: str, text: str, function: object
) -> None:
    start = time.perf_counter()
    function(text)  # type: ignore[operator]
    assert time.perf_counter() - start < BUDGET_SECONDS, name


def test_a_long_callback_body_is_masked_in_bounded_time() -> None:
    start = time.perf_counter()
    flow_mask.mask_callback_body(body({"note": "a" * LONG, "rows": ["b" * LONG]}))
    assert time.perf_counter() - start < BUDGET_SECONDS


# The patterns before the change, kept here only to show the new ones match exactly the same text.
_OLD_RULE_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_OLD_LOCAL = r"[\w!#$%&'*+/=?^`{|}~.-]+"
_OLD_LABEL = r"\w(?:[\w-]*\w)?"
_OLD_EMAIL = re.compile(
    rf"{_OLD_LOCAL}@{_OLD_LABEL}(?:\.{_OLD_LABEL})*"
)  # the domain needs no dot (#61)


def test_the_new_matchers_find_exactly_what_the_old_ones_found() -> None:
    new_rule = call_redaction.RULES[0][1]
    new_email = call_redaction._EMAIL
    assert isinstance(new_rule, call_redaction._EmailMatcher)
    alphabet = "ab1.-_%+@@/!é \n"
    rng = random.Random(55)  # noqa: S311  (a fixed seed, test data only)
    fixed = [
        "jo.contact@mail-leak.test",
        "x@y@z.com",
        "a@b",
        "a@b.c",
        "a@b.co",
        "@a.com",
        "a@.com",
        "a..b@c.d-e.fr",
        "+tag%x@sub.dom.example.org",
        "ok a@b.com, b@c.org;c@d.net",
        "first.last@xn--p1ai.xn--p1ai",
        "a@b.cd!e@f.gh",  # an address that starts where the previous match ends, inside one run
        "a@b.cd~e@f.gh$g@h.ij",
        "a@b.c!d@e.f!g@h.i",
    ]
    samples = fixed + [
        "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40))) for _ in range(20000)
    ]
    for sample in samples:
        assert new_rule.spans(sample) == [m.span() for m in _OLD_RULE_EMAIL.finditer(sample)], (
            sample
        )
        assert new_email.spans(sample) == [m.span() for m in _OLD_EMAIL.finditer(sample)], sample
        replaced, count = new_email.subn("#", sample)
        assert (replaced, count) == _OLD_EMAIL.subn("#", sample), sample


def test_two_addresses_glued_together_are_both_masked() -> None:
    # the second starts where the first ends, inside one run of local-part characters: both must go
    text = "a@b.cd!e@f.gh"
    assert call_redaction.redact_contact(text) == ("[redacted:email][redacted:email]", 2)
    assert call_redaction.redact(text)[0].count("[redacted:email]") == 2


@pytest.mark.parametrize(
    "text",
    [
        "jo.contact@mail-leak.test",
        "mail x@y.test now",
        "A.B+c@d-e.example.co.uk",
        "üser@bücher.example",
    ],
)
def test_an_address_is_still_masked_whole(text: str) -> None:
    assert call_redaction.redact_contact(text)[1] >= 1
    assert call_redaction.redact_contact_strict(text)[1] >= 1
    assert "[redacted:email]" in call_redaction.redact_contact_strict(text)[0]
