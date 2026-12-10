"""T20 turn method table, T18 contact refusal and the answers walk (FLOW-PARITY-DESIGN Rev. 3.5).

``apps/ai_call_center/ai_call_center/flow_turn.py`` has no Frappe import, so the root suite runs it
directly. The Frappe side (``test_flow_turn_guard``) drives the same table through the real turn
guard and pins it to the pinned Flow API. Everything here is synthetic.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
APPS = REPO / "apps" / "ai_call_center"
if str(APPS) not in sys.path:
    sys.path.insert(0, str(APPS))

from ai_call_center import flow_turn  # type: ignore[import-not-found]  # noqa: E402

PINNED = "ACC Pilot Model"
READABLE = flow_turn.Verdict()


def verdict(method: str, form: dict[str, Any], verified: bool = True) -> Any:
    return flow_turn.turn_verdict(method, form, pinned_model=PINNED, verified=verified)


def reason(method: str, form: dict[str, Any], verified: bool = True) -> str | None:
    return (
        str(verdict(method, form, verified).reason)
        if verdict(method, form, verified).reason
        else None
    )


# --- the table itself ------------


def test_the_table_lists_exactly_the_thirty_whitelisted_methods_of_the_pinned_api() -> None:
    assert set(flow_turn.TABLE) == {
        "boot",
        "is_enabled",
        "create_session",
        "session",
        "list_sessions",
        "skills",
        "run",
        "resume",
        "screen_result",
        "save_secret",
        "abort",
        "cancel_pending",
        "rewind",
        "compact",
        "entries",
        "system_prompt",
        "set_model",
        "set_title",
        "set_approval_mode",
        "set_prefs",
        "delete_session",
        "list_shares",
        "share_session",
        "unshare_session",
        "set_general_access",
        "find_users",
        "sync_session",
        "submit_feedback",
        "attach_file",
        "cleanup_attachments",
    }
    assert len(flow_turn.TABLE) == 30


def test_the_declared_parameters_of_the_turn_methods_are_the_pinned_signatures() -> None:
    assert flow_turn.TABLE["run"].params == ("session", "message", "attachments")
    assert flow_turn.TABLE["resume"].params == ("session", "answers", "approval_seq")
    assert flow_turn.TABLE["compact"].params == ("session",)
    assert flow_turn.TABLE["screen_result"].params == ("session", "token", "screen", "error")
    assert flow_turn.TABLE["submit_feedback"].params == ("run_name", "rating", "comment")
    assert flow_turn.TABLE["set_model"].params == ("session", "model")
    assert flow_turn.TABLE["create_session"].params == ("agent", "model", "title", "approval_mode")


def test_scopes_follow_the_declared_parameters() -> None:
    for name, row in flow_turn.TABLE.items():
        if row.scope == flow_turn.SCOPE_SESSION:
            assert "session" in row.params, name
        if row.scope == flow_turn.SCOPE_RUN:
            assert "run_name" in row.params, name
        if row.scope == flow_turn.SCOPE_AGENT:
            assert "agent" in row.params, name
        if row.scope == flow_turn.SCOPE_NONE:
            assert "session" not in row.params, name


def test_only_rows_with_a_rule_to_check_are_checked() -> None:
    checked = {name for name, row in flow_turn.TABLE.items() if row.checked}
    assert checked == {
        "run",
        "resume",
        "compact",
        "abort",
        "cancel_pending",
        "rewind",
        "screen_result",
        "set_general_access",
        "submit_feedback",
        "set_model",
        "create_session",
    }


@pytest.mark.parametrize("method", ["", "run_extra", "frappe.flow.api.api.run", "Run", None, 7])
def test_a_method_outside_the_table_is_unreadable(method: Any) -> None:
    assert reason(method, {"session": "S"}) == flow_turn.UNREADABLE


def test_a_form_that_is_not_a_mapping_is_unreadable() -> None:
    assert flow_turn.turn_verdict("run", ["x"], pinned_model=PINNED).reason == flow_turn.UNREADABLE


def test_labels_never_carry_a_request_chosen_string() -> None:
    assert flow_turn.label("run") == "run"
    assert flow_turn.label("anything else") == flow_turn.UNLISTED
    assert flow_turn.label(flow_turn.AMBIGUOUS) == flow_turn.AMBIGUOUS
    assert flow_turn.label(None) == flow_turn.UNLISTED


# --- run ------------


def test_run_with_a_message_and_no_attachments_returns_the_message_to_scan() -> None:
    for form in (
        {"session": "S", "message": "hello"},
        {"session": "S", "message": "hello", "attachments": None},
        {"session": "S", "message": "hello", "attachments": ""},
        {"session": "S", "message": "hello", "attachments": []},
        {"session": "S", "message": "hello", "attachments": "[]"},
    ):
        result = verdict("run", form)
        assert result.reason is None, form
        assert result.texts == ("hello",)


@pytest.mark.parametrize(
    "form",
    [
        {"session": "S"},
        {"session": "S", "message": None},
        {"session": "S", "message": 7},
        {"session": "S", "message": ["a"]},
        {"session": "S", "message": "m", "attachments": "not json"},
        {"session": "S", "message": "m", "attachments": "{}"},
        {"session": "S", "message": "m", "attachments": {"a": 1}},
        {"session": "S", "message": "m", "attachments": [1]},
        {"session": "S", "message": "m", "attachments": ["f", None]},
        {"session": "S", "message": "m", "attachments": 5},
        {"session": "S", "message": "m", "attachments": "null"},
        {"session": "S", "message": "m", "attachments": 0},
    ],
)
def test_run_with_an_unreadable_field_is_refused_unreadable(form: dict[str, Any]) -> None:
    assert reason("run", form) == flow_turn.UNREADABLE


@pytest.mark.parametrize("attachments", [["FILE-1"], '["FILE-1"]', ["a", "b"], [""]])
def test_run_with_any_attachment_is_refused_before_the_text_is_scanned(attachments: Any) -> None:
    result = verdict("run", {"session": "S", "message": "hello", "attachments": attachments})
    assert result.reason == flow_turn.ATTACHMENT_REFUSED
    assert result.texts == ()


def test_run_is_judged_the_same_when_it_steers_an_active_run() -> None:
    """Steering is a Flow-side outcome of the same call: the guard has one rule for ``run``."""
    assert verdict("run", {"session": "S", "message": "next"}).texts == ("next",)


# --- resume: the answers walk ------------


def test_resume_scans_every_string_key_and_value_and_stringifies_numbers() -> None:
    answers = {
        "call-1": "Approve",
        "call-2": {"note": ["a", {"deep": "b"}], "n": 12345678901, "f": 1.5},
    }
    for raw in (answers, json.dumps(answers)):
        result = verdict("resume", {"session": "S", "answers": raw})
        assert result.reason is None
        assert set(result.texts) == {
            "call-1", "Approve", "call-2", "note", "a", "deep", "b", "n", "12345678901", "f", "1.5",
        }  # fmt: skip


def test_resume_bool_and_none_carry_no_text_and_leaves_are_listed_once() -> None:
    result = verdict(
        "resume", {"session": "S", "answers": {"a": True, "b": None, "c": "x", "d": "x"}}
    )
    assert result.reason is None
    assert result.texts == ("a", "b", "c", "d", "x")


def test_resume_with_no_answers_object_is_unreadable() -> None:
    for form in (
        {"session": "S"},
        {"session": "S", "answers": None},
        {"session": "S", "answers": ["a"]},
        {"session": "S", "answers": "Approve"},
        {"session": "S", "answers": "[1]"},
        {"session": "S", "answers": "{broken"},
        {"session": "S", "answers": "null"},
        {"session": "S", "answers": 5},
    ):
        assert reason("resume", form) == flow_turn.UNREADABLE, form


def _nest(depth: int) -> dict[str, Any]:
    node: dict[str, Any] = {"leaf": "x"}
    for _ in range(depth - 1):
        node = {"k": node}
    return node


def test_resume_depth_eight_is_readable_and_depth_nine_is_not() -> None:
    assert verdict("resume", {"session": "S", "answers": _nest(8)}).reason is None
    assert reason("resume", {"session": "S", "answers": _nest(9)}) == flow_turn.UNREADABLE
    assert (
        reason("resume", {"session": "S", "answers": json.dumps(_nest(9))}) == flow_turn.UNREADABLE
    )
    deep_list: Any = ["x"]
    for _ in range(8):
        deep_list = [deep_list]
    assert reason("resume", {"session": "S", "answers": {"a": deep_list}}) == flow_turn.UNREADABLE


def test_resume_pathological_nesting_is_unreadable_not_an_error() -> None:
    text = '{"a":' * 5000 + "1" + "}" * 5000
    assert reason("resume", {"session": "S", "answers": text}) == flow_turn.UNREADABLE


def test_resume_size_cap_is_sixty_four_kib_of_the_raw_value() -> None:
    at_cap = '{"a":"' + "x" * (flow_turn.ANSWERS_MAX_BYTES - len('{"a":""}')) + '"}'
    assert len(at_cap.encode()) == flow_turn.ANSWERS_MAX_BYTES
    assert verdict("resume", {"session": "S", "answers": at_cap}).reason is None
    assert reason("resume", {"session": "S", "answers": at_cap + " "}) == flow_turn.UNREADABLE
    as_dict = {"a": "x" * flow_turn.ANSWERS_MAX_BYTES}
    assert reason("resume", {"session": "S", "answers": as_dict}) == flow_turn.UNREADABLE


@pytest.mark.parametrize("leaf", [b"bytes", {1, 2}, object(), complex(1, 2)])
def test_resume_a_leaf_of_an_unsupported_type_is_unreadable(leaf: Any) -> None:
    assert reason("resume", {"session": "S", "answers": {"a": leaf}}) == flow_turn.UNREADABLE


def test_resume_a_non_string_key_is_unreadable() -> None:
    assert reason("resume", {"session": "S", "answers": {1: "a"}}) == flow_turn.UNREADABLE


def test_resume_a_number_beyond_the_string_conversion_limit_is_unreadable() -> None:
    huge = 10**5000
    assert reason("resume", {"session": "S", "answers": {"a": huge}}) == flow_turn.UNREADABLE


@pytest.mark.parametrize("seq", [None, "", 0, 3, "3", "007"])
def test_approval_seq_is_an_integer_selector(seq: Any) -> None:
    form = {"session": "S", "answers": {"c": "Approve"}, "approval_seq": seq}
    assert verdict("resume", form).reason is None


@pytest.mark.parametrize(
    "seq", [True, 1.5, "abc", "-1", "1 ", "Jane Doe", ["1"], {"a": 1}, "1" * 19]
)
def test_approval_seq_that_is_anything_else_is_unreadable(seq: Any) -> None:
    form = {"session": "S", "answers": {"c": "Approve"}, "approval_seq": seq}
    assert reason("resume", form) == flow_turn.UNREADABLE


# --- compact and the other no-text methods ------------


def test_compact_is_admitted_on_a_verified_session_with_no_content_field() -> None:
    assert verdict("compact", {"session": "S"}, verified=True) == READABLE


def test_compact_on_a_session_not_verified_is_unreadable() -> None:
    assert reason("compact", {"session": "S"}, verified=False) == flow_turn.UNREADABLE


@pytest.mark.parametrize("method", ["compact", "rewind", "abort", "cancel_pending"])
@pytest.mark.parametrize("field", ["message", "answers", "attachments"])
@pytest.mark.parametrize("value", ["text", None, {}, []])
def test_a_content_field_on_a_no_text_method_is_unreadable(
    method: str, field: str, value: Any
) -> None:
    assert reason(method, {"session": "S", field: value}) == flow_turn.UNREADABLE


@pytest.mark.parametrize("method", ["rewind", "abort", "cancel_pending"])
def test_the_other_no_text_methods_are_admitted_without_a_content_field(method: str) -> None:
    assert verdict(method, {"session": "S", "target_seq": "3"}, verified=False) == READABLE


# --- the refused and model rows ------------


@pytest.mark.parametrize(
    "form",
    [
        {"session": "S", "token": "t", "screen": {"a": 1}},
        {"session": "S", "token": "t", "error": "boom"},
        {"session": "S", "token": "t", "screen": "plain"},
        {"session": "S"},
    ],
)
def test_screen_result_is_refused_in_both_forms(form: dict[str, Any]) -> None:
    assert reason("screen_result", form) == flow_turn.METHOD_REFUSED


@pytest.mark.parametrize("comment", [None, "", "   ", "\n\t "])
def test_feedback_with_an_empty_comment_is_admitted(comment: Any) -> None:
    assert (
        verdict("submit_feedback", {"run_name": "R", "rating": "Down", "comment": comment})
        == READABLE
    )
    assert verdict("submit_feedback", {"run_name": "R", "rating": "Up"}) == READABLE


@pytest.mark.parametrize("comment", ["too slow", " x ", "\u200b", 5, ["a"], {"a": 1}, 0, False])
def test_feedback_with_a_non_empty_comment_is_refused(comment: Any) -> None:
    form = {"run_name": "R", "rating": "Down", "comment": comment}
    assert reason("submit_feedback", form) == flow_turn.METHOD_REFUSED


def test_set_model_admits_only_the_pinned_model() -> None:
    assert verdict("set_model", {"session": "S", "model": PINNED}) == READABLE
    wrong: list[Any] = [
        "Other Model",
        PINNED.lower(),
        PINNED + " ",
        " " + PINNED,
        "custom_openai/x",
    ]
    for model in wrong:
        assert reason("set_model", {"session": "S", "model": model}) == flow_turn.METHOD_REFUSED, (
            model
        )
    unreadable: list[Any] = [None, "", "  ", 5, ["a"]]
    for model in unreadable:
        assert reason("set_model", {"session": "S", "model": model}) == flow_turn.UNREADABLE, model
    assert reason("set_model", {"session": "S"}) == flow_turn.UNREADABLE


def test_create_session_admits_no_model_or_the_pinned_one() -> None:
    for form in (
        {},
        {"model": None},
        {"model": ""},
        {"agent": "A", "title": "t"},
        {"model": PINNED},
    ):
        assert verdict("create_session", form) == READABLE, form
    for model in ("Other", PINNED + "x", " " + PINNED, 5, ["a"], {"a": 1}):
        assert reason("create_session", {"agent": "A", "model": model}) == flow_turn.METHOD_REFUSED


NON_TURN_METHODS = [
    "boot",
    "is_enabled",
    "session",
    "list_sessions",
    "skills",
    "save_secret",
    "entries",
    "system_prompt",
    "set_title",
    "set_approval_mode",
    "set_prefs",
    "delete_session",
    "list_shares",
    "share_session",
    "unshare_session",
    "find_users",
    "sync_session",
    "attach_file",
    "cleanup_attachments",
]


@pytest.mark.parametrize("method", NON_TURN_METHODS)
def test_the_classified_non_turn_methods_are_admitted_whatever_they_carry(method: str) -> None:
    assert verdict(method, {"session": "S", "message": "x", "model": "anything"}) == READABLE


# The orchestrator ruling on the five methods the Council rows do not name (integrated commit 1).
RULING_ADMITTED = ["set_prefs", "delete_session", "cleanup_attachments", "unshare_session"]


@pytest.mark.parametrize("method", RULING_ADMITTED)
def test_the_ruling_admits_the_methods_that_take_no_model_input_like_set_title(method: str) -> None:
    row = flow_turn.TABLE[method]
    assert row.rule == flow_turn.TABLE["set_title"].rule == flow_turn.ADMIT
    assert not row.checked  # no field is read and no lookup is made
    assert (
        verdict(method, {"session": "S", "user": "x@example.test", "prefs": {"a": 1}}) == READABLE
    )
    for field in ("message", "answers", "comment", "title"):
        assert field not in row.params, (method, field)


def test_set_general_access_is_refused_because_it_can_widen_a_session() -> None:
    row = flow_turn.TABLE["set_general_access"]
    assert row.params == ("session", "access") and row.rule == flow_turn.REFUSE and row.checked
    for access in ("Restricted", "Everyone", "", None, 3):
        assert (
            reason("set_general_access", {"session": "S", "access": access})
            == flow_turn.METHOD_REFUSED
        )
    assert reason("set_general_access", {}) == flow_turn.METHOD_REFUSED  # whatever the form carries
    assert (
        flow_turn.turn_verdict("set_general_access", [], pinned_model=PINNED).reason
        == flow_turn.UNREADABLE
    )


def test_only_set_general_access_and_screen_result_are_always_refused() -> None:
    refuse = {name for name, row in flow_turn.TABLE.items() if row.rule == flow_turn.REFUSE}
    assert refuse == {"set_general_access"}
    always = {
        name
        for name in flow_turn.TABLE
        if reason(name, {"session": "S", "model": PINNED}) == flow_turn.METHOD_REFUSED
    }
    assert always == {"screen_result", "set_general_access"}


# --- T18: contact data in the typed text ------------


@pytest.mark.parametrize(
    "text",
    [
        "call 876 555 0199 please",
        "mail jane@example.test now",
        "account 12345678901",
        "876-555-0199",
        "\uff18\uff17\uff16 \uff15\uff15\uff15 \uff10\uff11\uff19\uff19",  # full-width digits
        "8\u200b7\u200b6 555 0199",  # zero-width characters
    ],
)
def test_contact_data_in_a_leaf_is_refused(text: str) -> None:
    assert flow_turn.contact_refusal([text]) == flow_turn.CONTACT_REFUSED
    assert flow_turn.contact_refusal(["fine", text]) == flow_turn.CONTACT_REFUSED


@pytest.mark.parametrize(
    "text",
    ["Approve", "show the queue", "ticket 1042", "\uff21\uff22\uff23", "caf\u00e9", "a\u200bb", ""],
)
def test_text_without_contact_data_is_admitted_and_normalisation_alone_does_not_trigger(
    text: str,
) -> None:
    assert flow_turn.contact_refusal([text]) is None


def test_digits_of_different_leaves_are_never_joined() -> None:
    assert flow_turn.contact_refusal(["876 555", "0199"]) is None
    assert flow_turn.contact_refusal(["876 555 0199"]) == flow_turn.CONTACT_REFUSED


def test_a_masker_that_raises_leaves_the_turn_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(text: str) -> Any:
        raise RuntimeError("masker down")

    monkeypatch.setattr(flow_turn.call_redaction, "redact_contact_strict", boom)
    assert flow_turn.contact_refusal(["anything"]) == flow_turn.UNREADABLE


def test_resume_answers_run_through_the_contact_rule_leaf_by_leaf() -> None:
    answers = {"call": {"note": "reach me on 876 555 0199"}}
    result = verdict("resume", {"session": "S", "answers": answers})
    assert flow_turn.contact_refusal(result.texts) == flow_turn.CONTACT_REFUSED
    by_key = verdict("resume", {"session": "S", "answers": {"876 555 0199": "Approve"}})
    assert flow_turn.contact_refusal(by_key.texts) == flow_turn.CONTACT_REFUSED
    as_number = verdict("resume", {"session": "S", "answers": {"c": 8765550199}})
    assert flow_turn.contact_refusal(as_number.texts) == flow_turn.CONTACT_REFUSED
    ok = verdict("resume", {"session": "S", "answers": {"call-1": "Approve"}})
    assert flow_turn.contact_refusal(ok.texts) is None
