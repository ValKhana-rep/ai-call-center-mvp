"""Flow parity part A: root tests of the pure module ``flow_transport.py`` (no Frappe import).

SEC-41d (the one argument fingerprint: ``idempotency_key`` and transport fields excluded)
and the pure half of EGR-06 (T17: a result of any shape other than the published field
set of its producer is refused, never rewritten). The Frappe-side wiring (gate, boundary
wrapper, response hook) is covered by the Frappe modules ``test_flow_transport_*``.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO / "apps" / "ai_call_center" / "ai_call_center" / "flow_transport.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("flow_transport", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ft = _load()
TICKET_DETAIL = "ai_call_center.api.management_read.ticket_detail"
REQUEST_ACTION = "ai_call_center.api.management.request_action"
CONTEXT = "ai_call_center.api.management_read.ticket_context"
QUEUE = "AI Team Queue"
CANARY = "Marjorie Quillfeather"


# --- SEC-41d: the fingerprint ---------------------------------------------------------------------


def test_the_fingerprint_ignores_key_order() -> None:
    assert ft.flow_args_fp({"a": 1, "b": [1, 2]}) == ft.flow_args_fp({"b": [1, 2], "a": 1})


def test_the_fingerprint_ignores_the_idempotency_key_and_the_transport_field() -> None:
    base = {"action": "request_callback", "target_id": "0001"}
    assert ft.flow_args_fp({**base, "idempotency_key": "k-1"}) == ft.flow_args_fp(base)
    assert ft.flow_args_fp({**base, "idempotency_key": "k-2"}) == ft.flow_args_fp(base)
    assert ft.flow_args_fp({**base, "cmd": "x.y"}) == ft.flow_args_fp(base)
    assert ft.flow_args_fp({**base, "cmd": "x.y"}, ()) != ft.flow_args_fp(
        base
    )  # only the named set is dropped


@pytest.mark.parametrize(
    "changed",
    [
        {"target_id": "0002"},
        {"action": "reassign_ticket"},
        {"args": {"assignee": "a@example.test"}},
        {"expected_version": "2026-12-10 10:04:05"},
    ],
)
def test_any_business_value_change_changes_the_fingerprint(changed: dict[str, Any]) -> None:
    base = {"action": "request_callback", "target_id": "0001", "args": {}}
    assert ft.flow_args_fp({**base, **changed}) != ft.flow_args_fp(base)


def test_values_are_used_exactly_as_received() -> None:
    assert ft.flow_args_fp({"n": 1}) != ft.flow_args_fp({"n": "1"})
    assert ft.flow_args_fp({"n": 1}) != ft.flow_args_fp({"n": 1.0})
    assert ft.flow_args_fp({"n": True}) != ft.flow_args_fp({"n": 1})
    assert ft.flow_args_fp({"s": "é"}) != ft.flow_args_fp({"s": "é"})  # NFC and NFD differ


@pytest.mark.parametrize("value", [object(), {1, 2}, float("nan"), float("inf"), b"bytes"])
def test_a_value_that_is_not_json_is_refused(value: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        ft.flow_args_fp({"x": value})


# --- the published field sets ---------------------------------------------------------------------


def test_the_published_sets_have_no_cross_ticket_list_or_presence_flag() -> None:
    for fields in ft.FLOW_RESULT_FIELDS.values():
        assert not {"open_tickets", "open_tickets_truncated", "has_upcoming_appointment"} & fields
    assert ft.FLOW_RESULT_FIELDS[CONTEXT] == {
        "ticket_id",
        "customer_on_file",
        "contact_preference",
        "last_ticket_activity_on",
        "next_appointment",
        "as_of",
    }
    assert {"starts_at", "service_code"} == ft.NEXT_APPOINTMENT_FIELDS


def test_no_customer_naming_field_is_published() -> None:
    forbidden = {
        "customer",
        "contact",
        "raised_by",
        "description",
        "party",
        "appointment_id",
        "reason",
    }
    for fields in ft.FLOW_RESULT_FIELDS.values():
        assert not forbidden & fields
    for columns in ft.FLOW_REPORT_COLUMNS.values():
        assert not forbidden & columns


def test_the_report_envelope_matches_the_design() -> None:
    assert {
        "result",
        "columns",
        "message",
        "chart",
        "report_summary",
        "skip_total_row",
        "status",
        "execution_time",
        "add_total_row",
    } == ft.REPORT_ENVELOPE_KEYS
    for absent in (
        "custom_filters",
        "snapshot_report",
        "snapshot_at",
        "prepared_report",
        "doc",
        "error",
    ):
        assert absent not in ft.REPORT_ENVELOPE_KEYS


# --- T17 / EGR-06 (pure): the shape check ---------------------------------------------------------


def _wrap(content: Any, *, is_error: bool = False) -> dict[str, Any]:
    text = content if isinstance(content, str) else json.dumps(content)
    return {"message": {"content": text, "is_error": is_error}}


def _envelope(data: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"status": "ok", "correlation_id": "corr-0123456789ab", "data": data, **extra}


def _ticket_detail() -> dict[str, Any]:
    fields = dict.fromkeys(ft.FLOW_RESULT_FIELDS[TICKET_DETAIL], "x")
    return {**fields, "assigned_to": [], "assignable": []}


def _call_api_method(target: str, data: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return _wrap({"action": target, "title": "T", "result": _envelope(data, **extra)})


def _queue_columns(*names: str) -> list[dict[str, Any]]:
    return [{"fieldname": name, "label": name} for name in names]


def _queue_call(result: dict[str, Any]) -> dict[str, Any]:
    return _wrap({"action": ft.QUERY_REPORT, "title": "Run", "result": result})


QUEUE_ARGS = {"method": ft.QUERY_REPORT, "args": {"report_name": QUEUE}}
QUEUE_RUN = {"report_name": QUEUE}


def refused(parsed: Any, tool: str, args: Any) -> bool:
    return bool(ft.result_shape_refusal(parsed, tool, args))


def test_a_published_ticket_detail_passes() -> None:
    args = {"method": TICKET_DETAIL, "args": {"ticket_id": "0001"}}
    assert not refused(_call_api_method(TICKET_DETAIL, _ticket_detail()), "call_api", args)
    assert not refused(
        _call_api_method(TICKET_DETAIL, _ticket_detail(), operation_id="op-1"), "call_api", args
    )


def test_a_ticket_detail_with_an_extra_or_a_missing_key_is_refused() -> None:
    args = {"method": TICKET_DETAIL, "args": {"ticket_id": "0001"}}
    extra = {**_ticket_detail(), "customer": CANARY}
    assert refused(_call_api_method(TICKET_DETAIL, extra), "call_api", args)
    missing = _ticket_detail()
    del missing["version"]
    assert refused(_call_api_method(TICKET_DETAIL, missing), "call_api", args)


def test_a_producer_patched_to_add_a_list_or_a_flag_is_refused() -> None:
    args = {"method": CONTEXT, "args": {"ticket_id": "0001"}}
    data = {**dict.fromkeys(ft.FLOW_RESULT_FIELDS[CONTEXT]), "next_appointment": None}
    assert not refused(_call_api_method(CONTEXT, data), "call_api", args)
    for key in ("open_tickets", "open_tickets_truncated", "has_upcoming_appointment"):
        assert refused(_call_api_method(CONTEXT, {**data, key: []}), "call_api", args), key
    nested = {**data, "next_appointment": {"starts_at": "x", "service_code": "y"}}
    assert not refused(_call_api_method(CONTEXT, nested), "call_api", args)
    for bad in (
        {"starts_at": "x"},
        {"starts_at": "x", "service_code": "y", "party": CANARY},
        "text",
    ):
        assert refused(
            _call_api_method(CONTEXT, {**data, "next_appointment": bad}), "call_api", args
        )


def test_an_unknown_envelope_key_or_a_missing_data_is_refused() -> None:
    args = {"method": REQUEST_ACTION, "args": {}}
    data = dict.fromkeys(ft.FLOW_RESULT_FIELDS[REQUEST_ACTION], "x")
    assert not refused(_call_api_method(REQUEST_ACTION, data), "call_api", args)
    assert refused(_call_api_method(REQUEST_ACTION, data, exc=CANARY), "call_api", args)
    body = _wrap(
        {
            "action": REQUEST_ACTION,
            "title": "T",
            "result": {"status": "ok", "correlation_id": "c" * 12},
        }
    )
    assert refused(body, "call_api", args)


def test_a_method_that_is_not_in_the_published_set_is_refused() -> None:
    args = {"method": "ai_call_center.api.management.execute_action", "args": {}}
    assert refused(
        _call_api_method("ai_call_center.api.management.execute_action", {"x": 1}), "call_api", args
    )


def test_a_published_report_via_call_api_passes() -> None:
    result = {
        "result": [{"ticket": "0001", "subject": "[subject withheld]", "team": "A"}],
        "columns": _queue_columns("ticket", "subject", "team"),
        "message": "Scope: own teams.",
        "chart": None,
        "report_summary": None,
    }
    assert not refused(_queue_call(result), "call_api", QUEUE_ARGS)
    positional = {**result, "result": [["0001", "[subject withheld]", "A"]]}
    assert not refused(_queue_call(positional), "call_api", QUEUE_ARGS)


def test_a_report_with_an_extra_column_or_top_level_key_is_refused() -> None:
    base = {"result": [], "columns": _queue_columns("ticket", "subject")}
    assert not refused(_queue_call(base), "call_api", QUEUE_ARGS)
    assert refused(
        _queue_call({**base, "columns": _queue_columns("ticket", "customer")}),
        "call_api",
        QUEUE_ARGS,
    )
    for key in ("custom_filters", "doc", "error", "prepared_report", "snapshot_at", "anything"):
        assert refused(_queue_call({**base, key: CANARY}), "call_api", QUEUE_ARGS), key


def test_a_row_with_an_extra_key_or_the_wrong_length_is_refused() -> None:
    columns = _queue_columns("ticket", "subject")
    assert refused(
        _queue_call({"result": [{"ticket": "1", "customer": CANARY}], "columns": columns}),
        "call_api",
        QUEUE_ARGS,
    )
    assert refused(_queue_call({"result": [["1"]], "columns": columns}), "call_api", QUEUE_ARGS)
    assert refused(
        _queue_call({"result": [["1", "s", CANARY]], "columns": columns}), "call_api", QUEUE_ARGS
    )
    assert refused(_queue_call({"result": ["1"], "columns": columns}), "call_api", QUEUE_ARGS)


def test_a_run_report_result_passes_and_an_extra_key_is_refused() -> None:
    content = {
        "columns": _queue_columns("ticket", "team"),
        "row_count": 1,
        "rows": [{"ticket": "0001", "team": "A"}],
    }
    assert not refused(_wrap(content), "run_report", QUEUE_RUN)
    assert refused(_wrap({**content, "debug": CANARY}), "run_report", QUEUE_RUN)
    assert refused(
        _wrap({**content, "rows": [{"ticket": "1", "customer": CANARY}]}), "run_report", QUEUE_RUN
    )
    assert refused(
        _wrap({**content, "columns": _queue_columns("ticket", "raised_by")}),
        "run_report",
        QUEUE_RUN,
    )
    assert refused(_wrap({**content, "total_row": {"customer": CANARY}}), "run_report", QUEUE_RUN)


def test_a_report_name_outside_the_three_is_refused() -> None:
    content = {"columns": _queue_columns("ticket"), "row_count": 0, "rows": []}
    assert refused(_wrap(content), "run_report", {"report_name": "Sales Register"})
    assert refused(_wrap(content), "run_report", {})


@pytest.mark.parametrize(
    "parsed",
    [
        None,
        [],
        "text",
        {},
        {"message": "plain text"},
        {"message": {"content": "not json", "is_error": False}},
        {"message": {"content": "not json " + CANARY, "is_error": False}},
        {"message": {"content": 7, "is_error": False}},
        {"message": {"content": "{}", "is_error": True}},
        {"message": {"content": "{}", "is_error": False, "pending": True}},
        {"message": {"pending": True, "timeout": 5}},
        {"message": {"content": "[]", "is_error": False}},
    ],
)
def test_content_that_is_not_the_expected_json_is_refused(parsed: Any) -> None:
    assert refused(parsed, "run_report", QUEUE_RUN)
    assert refused(parsed, "call_api", {"method": TICKET_DETAIL, "args": {}})
    assert refused(parsed, "call_api", QUEUE_ARGS)


def test_only_the_two_acc_builtins_are_checked_here() -> None:
    assert not refused({"message": {"content": "anything"}}, "read_records", {})
    assert not refused({"anything": 1}, "execute", {})
    assert refused(_wrap({}), "call_api", {"method": 7})
    assert refused(_wrap({}), "call_api", {"args": {}})
    assert refused(
        {}, "run_report", "not-a-dict"
    )  # fail closed on a call the gate cannot have allowed


def test_agent_alias_pattern() -> None:
    assert ft.is_agent_alias("agent-bcdfghjkmn")
    for bad in (
        "agent-bcdfghjkm",  # 9 letters
        "agent-bcdfghjkmnp",  # 11 letters
        "agent-abcdfghjkm",  # a vowel
        "agent-bcdfghjkm1",  # a digit
        "Agent-bcdfghjkmn",  # uppercase prefix
        "agent-bcdfghjkmn\n",  # trailing newline
        "",
        None,
        "x@example.test",
    ):
        assert not ft.is_agent_alias(bad), bad


def test_ticket_detail_alias_lists_must_hold_aliases_only() -> None:
    args = {"method": TICKET_DETAIL, "args": {"ticket_id": "0001"}}
    alias = "agent-bcdfghjkmn"
    ok = {**_ticket_detail(), "assigned_to": [alias], "assignable": [alias]}
    assert not refused(_call_api_method(TICKET_DETAIL, ok), "call_api", args)
    for field in ("assigned_to", "assignable"):
        for bad in (["a@example.test"], ["user-1"], "agent-bcdfghjkmn", None):
            data = {**_ticket_detail(), field: bad}
            assert refused(_call_api_method(TICKET_DETAIL, data), "call_api", args), (field, bad)
