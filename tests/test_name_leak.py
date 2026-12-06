"""Tests for the R11 name-leak counter (tests/name_leak.py in the app, loaded by path)."""

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

HELPER = (
    Path(__file__).resolve().parent.parent
    / "apps"
    / "ai_call_center"
    / "ai_call_center"
    / "tests"
    / "name_leak.py"
)


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("name_leak_under_test", HELPER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


count = _load().count_name_leaks

# The shape of the real refusal that produced the flake: ``exc`` is JSON text holding the traceback.
TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "apps/frappe/frappe/app.py", line 133, in application\n'
    '  File "apps/frappe/frappe/__init__.py", line 1145, in call\n'
    '  File "apps/frappe/frappe/__init__.py", line 1378, in get_list\n'
    "frappe.exceptions.PermissionError: You do not have permission to access field: "
    "<strong>HD Ticket.raised_by</strong>\n"
)


DENIED = "You do not have permission to access field: <strong>HD Ticket.raised_by</strong>"


def refusal(message: str = DENIED) -> dict[str, str]:
    return {
        "exception": f"frappe.exceptions.PermissionError: {message}",
        "exc_type": "PermissionError",
        "exc": json.dumps([TRACEBACK]),
        "_server_messages": json.dumps(
            [json.dumps({"message": message, "title": "Permission Error"})]
        ),
    }


def test_traceback_line_number_equal_to_the_name_does_not_count() -> None:
    body = refusal()
    assert "line 1145" in body["exc"]  # the incidental digits are really there ...
    assert count(body, "1145") == 0  # ... and are not a leak
    assert count(body, "133") == 0
    assert count(body, "1378") == 0


@pytest.mark.parametrize("text", ["code 11450", "x91145", "21145", "11456 rows", "11450"])
def test_digits_inside_larger_numbers_do_not_count(text: str) -> None:
    assert count({"message": text}, "1145") == 0
    assert count({text: "x"}, "1145") == 0


@pytest.mark.parametrize("text", ["ticket1145", "1145abc", "HD-1145", "a_1145", "v2.1145"])
def test_name_inside_identifiers_counts(text: str) -> None:
    assert count({"message": text}, "1145") == 1
    assert count({text: "x"}, "1145") == 1


@pytest.mark.parametrize("key", ["HD-1145", "1145", "Ticket 1145"])
def test_name_in_dict_keys_counts(key: str) -> None:
    assert count({key: "x"}, "1145") == 1
    assert count({"data": [{key: 1}]}, "1145") == 1


def test_key_inside_nested_json_text_counts() -> None:
    body = {"_server_messages": json.dumps([json.dumps({"ticket 1145": "x"})])}
    assert count(body, "1145") == 1


def test_numeric_leaves() -> None:
    assert count({"n": 1145}, "1145") == 1
    assert count({"n": 1145.0}, "1145") == 1
    assert count({"n": 11450}, "1145") == 0
    assert count({"n": 1145.5}, "1145") == 0
    assert count({"n": True}, "1145") == 0
    assert count({"n": True}, "1") == 0


def test_plain_message_with_line_text_counts() -> None:
    assert count({"message": "Denied, line 1145, in queue"}, "1145") == 1
    nested = {
        "_server_messages": json.dumps([json.dumps({"message": "Denied, line 1145, in queue"})])
    }
    assert count(nested, "1145") == 1


def test_frame_header_only_excluded_inside_top_level_exc() -> None:
    header = '  File "apps/x/view.py", line 1145, in handler\n'
    assert count({"exc": json.dumps([header])}, "1145") == 0
    assert count({"exc": header}, "1145") == 0
    # the same text outside the top-level ``exc`` field is not excluded
    assert count({"message": header}, "1145") == 1
    assert count({"exception": header}, "1145") == 1
    assert count({"data": {"exc": json.dumps([header])}}, "1145") == 1
    assert count({"_server_messages": json.dumps([json.dumps({"message": header})])}, "1145") == 1


def test_name_elsewhere_in_exc_counts() -> None:
    text = (
        '  File "apps/x/view.py", line 7, in handler\n'
        "frappe.exceptions.DoesNotExistError: Ticket 1145 not found\n"
    )
    assert count({"exc": json.dumps([text])}, "1145") == 1


@pytest.mark.parametrize("leaf", ["1145", 1145])
def test_exact_leaf_and_exact_key_count(leaf: object) -> None:
    assert count({"data": [{"name": leaf}]}, "1145") == 1
    assert count({"1145": "x"}, "1145") == 1


@pytest.mark.parametrize(
    "text",
    [
        "Ticket 1145 not found",
        "HD Ticket 1145",
        "ticket-1145",
        "(1145)",
        "1145, 1146",
        "name=1145;",
        "see #1145.",
    ],
)
def test_bounded_occurrence_in_a_message_counts(text: str) -> None:
    assert count(refusal(text), "1145") >= 1
    assert count({"message": text}, "1145") == 1


def test_a_real_leak_is_still_found_next_to_the_traceback() -> None:
    body = refusal("Ticket 1145 is not shared with you")
    # found in the exception text and in the server messages; the traceback adds nothing
    assert count(body, "1145") >= 2
    assert count(refusal(), "1145") == 0


def test_a_name_in_a_traceback_path_or_function_is_not_hidden() -> None:
    body = {"exc": json.dumps(['  File "apps/x/ticket/1145/view.py", line 7, in handler\n'])}
    assert count(body, "1145") == 1
    assert (
        count({"exc": json.dumps(['  File "apps/x/view.py", line 7, in ticket_1145\n'])}, "1145")
        == 1
    )
    assert (
        count({"exc": json.dumps(['  File "apps/x/view.py", line 7, in handler 1145\n'])}, "1145")
        == 1
    )


def test_nested_embedded_json_exact_leaf_counts() -> None:
    body = {"_server_messages": json.dumps([json.dumps({"docname": "1145"})])}
    assert count(body, "1145") == 1


def test_empty_name_is_rejected() -> None:
    with pytest.raises(ValueError):
        count({}, "")


EXC_ID = "a" * 20 + "0049" + "b" * 32  # 56 lowercase hex characters, the name inside by chance


def server_messages(entry: dict[str, object]) -> dict[str, str]:
    return {"_server_messages": json.dumps([json.dumps(entry)])}


def test_a_random_frappe_exc_id_containing_the_name_does_not_count() -> None:
    assert len(EXC_ID) == 56
    body = server_messages({"message": DENIED, "__frappe_exc_id": EXC_ID})
    assert count(body, "0049") == 0


def test_a_malformed_exc_id_containing_the_name_still_counts() -> None:
    for bad in (EXC_ID[:-1], EXC_ID + "c", EXC_ID.upper(), "g" + EXC_ID[1:], " " + EXC_ID):
        body = server_messages({"message": DENIED, "__frappe_exc_id": bad})
        assert count(body, "0049") == 1, bad


def test_the_name_beside_a_valid_exc_id_still_counts_in_text_key_and_numeric_leaf() -> None:
    entry: dict[str, object] = {"__frappe_exc_id": EXC_ID, "message": "Ticket 0049 is hidden"}
    assert count(server_messages(entry), "0049") == 1
    assert count(server_messages({**entry, "message": DENIED, "0049": "x"}), "0049") == 1
    assert count(server_messages({**entry, "message": DENIED, "docname": 49}), "0049") == 1
    everywhere = {**entry, "0049": "x", "docname": 49}
    assert count(server_messages(everywhere), "0049") == 3


def test_exc_id_outside_server_message_entries_still_counts() -> None:
    assert count({"__frappe_exc_id": EXC_ID}, "0049") == 1
    assert count({"data": {"__frappe_exc_id": EXC_ID}}, "0049") == 1
    nested = json.dumps([json.dumps({"x": {"__frappe_exc_id": EXC_ID}})])
    assert count({"_server_messages": nested}, "0049") == 1
    assert count({"exc": json.dumps([f'"__frappe_exc_id": "{EXC_ID}"'])}, "0049") == 1
