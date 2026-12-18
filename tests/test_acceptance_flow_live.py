"""Offline tests for the S3-14 Flow live checks (acc_flow_live). No network or env."""

from __future__ import annotations

import ast
import copy
import json
from pathlib import Path
from typing import Any

import pytest

import acc_flow_live
from acc_evidence import (
    STATUS_FAIL,
    STATUS_PARTIAL,
    STATUS_PASS,
)
from acc_flow_live import (
    CHECK_SCHEMA,
    FLOW_PRODUCERS,
    OPERATIONS_KPIS,
    REPORT_COLUMNS,
    STAFFING,
    SUBJECT_WITHHELD,
    TEAM_QUEUE,
    TICKET_CONTEXT_FIELDS,
    TICKET_DETAIL_FIELDS,
    BundleError,
    canary_patterns,
    load_bundle,
    main,
    run_flow_checks,
    to_records,
)

CANARIES: dict[str, str] = {
    "name": "Quillon Canaryfield",
    "phone": "876 555 0199",
    "email": "q.canary@example.test",
    "address": "12 Canary Lane, Testville",
    "subject": "Canary subject Zephyr",
}


def _kpi() -> list[dict[str, Any]]:
    """A fresh KPI row list per report slot, so a test can change one slot without the others."""
    return [{"period": "day", "metric": "Sessions", "metric_key": "sessions_total", "value": 3}]


def _staff() -> list[dict[str, Any]]:
    return [{"weekday": "Mon", "suggested_staff": 2}]


WITHHELD_ENTRY: dict[str, Any] = {
    "ticket_id": None,
    "customer_on_file": False,
    "contact_preference": None,
    "last_ticket_activity_on": None,
    "next_appointment": None,
    "as_of": "2026-12-18",
}


def good_bundle() -> dict[str, Any]:
    """A bundle in which every row passes (LV-06 and LV-07 pass at check level, PARTIAL overall)."""
    return {
        "schema": "acc-flow-live-bundle/1",
        "run_id": "flow-live-01",
        "tested_revision": "abcdef1",
        "canaries": dict(CANARIES),
        "lv04": {
            "own_team": {
                "data": {
                    "ticket_id": "TKT-1",
                    "subject": SUBJECT_WITHHELD,
                    "status": "Open",
                    "version": "v1",
                    "as_of": "2026-12-18",
                },
                "refusal_code": None,
                "audit_routes": ["flow"],
                "gate_args_fp": "fp1",
                "dispatch_args_fp": "fp1",
            },
            "out_of_team": {"refusal_code": "not_found", "data": None, "audit_rows": 0},
        },
        "lv05": {
            "rows": [{"ticket": "TKT-1", "subject": SUBJECT_WITHHELD, "team": "Front Desk"}],
            "own_teams": ["Front Desk"],
            "manager_only_rows": 0,
            "prepared_result_refusal": "flow_result_shape",
            "callback_bodies": ["callback for TKT-1 is ready"],
        },
        "lv06": {
            "reports": {
                OPERATIONS_KPIS: {
                    "run_report": _kpi(),
                    "call_api": _kpi(),
                    "administrator": _kpi(),
                },
                STAFFING: {
                    "run_report": _staff(),
                    "call_api": _staff(),
                    "administrator": _staff(),
                },
            },
            "supervisor_refusals": {OPERATIONS_KPIS: 403, STAFFING: 403},
            "owner_refusals": {
                "disabled": "flow_session_refused",
                "mixed_role": "flow_session_refused",
                "revoked_role": "flow_session_not_admitted",
            },
        },
        "lv07": {
            "anchor": "TKT-1",
            "own": {
                "data": {
                    "ticket_id": "TKT-1",
                    "customer_on_file": True,
                    "contact_preference": "phone",
                    "last_ticket_activity_on": "2026-12-01",
                    "next_appointment": {"starts_at": "2026-12-20T10:00:00Z", "service_code": "S1"},
                    "as_of": "2026-12-18",
                },
                "audit_targets": ["TKT-1"],
            },
            "withheld": {
                "closed_anchor": dict(WITHHELD_ENTRY),
                "unverified_mapping": dict(WITHHELD_ENTRY),
                "ambiguous_mapping": dict(WITHHELD_ENTRY),
            },
            "next_appointment_is_own": True,
        },
        "lv08": {
            "confirm": {"proposals_before": 0, "proposals_after": 0},
            "execute": {
                "proposals_before": 0,
                "proposals_after": 1,
                "status": "proposed",
                "result_keys": ["proposal_id", "status", "summary", "expires_at"],
                "mode_sent": "ask",
                "expected_mode": "ask",
            },
            "replay": {"proposals_after": 1, "same_proposal": True},
            "stale_version": {"refusal_code": "version_mismatch", "proposals_delta": 0},
            "approval": {
                "status_after": "approved",
                "approver_role": "Agent Manager",
                "approver_is_requester": False,
            },
            "side_effects": {
                "execute_enabled": False,
                "executed_rows": 0,
                "assignments_delta": 0,
                "todo_delta": 0,
                "callbacks_delta": 0,
            },
        },
        "lv09": {
            "attempts": [
                {"kind": "approve", "refusal_code": "flow_origin_refused", "refusal_rows": 1},
                {"kind": "execute", "refusal_code": "flow_tool_not_allowed", "refusal_rows": 1},
            ],
            "proposal_status_before": "proposed",
            "proposal_status_after": "proposed",
            "execute_rows_delta": 0,
        },
        "lv10": {
            "capture_method": "proxy",
            "producers": list(FLOW_PRODUCERS),
            "planted": {kind: True for kind in CANARIES},
            "bodies": ["ok body one", "ok body two"],
        },
        "lv17": {
            "session_start": {
                "system_manager": "flow_session_refused",
                "plain_flow_user": "flow_session_not_admitted",
            },
            "shared_session_turn": "flow_shared_session_refused",
            "cross_reads": {
                "supervisor_b": {"desk": 0, "rest": 0, "report": 0},
                "manager": {"desk": 0, "rest": 0, "report": 0},
            },
            "role_change": {
                "next_turn": "flow_session_refused",
                "callback": "flow_session_refused",
            },
            "share_session_refused": True,
        },
    }


def _row(bundle: dict[str, Any], check_id: str) -> dict[str, Any]:
    result = run_flow_checks(bundle)
    for row in result["rows"]:
        if row["check"] == check_id:
            found: dict[str, Any] = row
            return found
    raise AssertionError("row not found")


def test_good_bundle_all_rows_pass_or_partial() -> None:
    result = run_flow_checks(good_bundle())
    assert result["status"] == STATUS_PASS
    assert result["schema"] == CHECK_SCHEMA
    records = to_records(result, "abcdef1")
    statuses = [record.status for record in records]
    assert statuses == [
        STATUS_PASS,
        STATUS_PASS,
        STATUS_PARTIAL,
        STATUS_PARTIAL,
        STATUS_PASS,
        STATUS_PASS,
        STATUS_PASS,
        STATUS_PASS,
    ]
    assert records[2].missing
    assert records[3].missing


def test_detail_fields_literal_matches_contract_count() -> None:
    assert len(TICKET_DETAIL_FIELDS) == 16
    assert len(TICKET_CONTEXT_FIELDS) == 6
    assert set(REPORT_COLUMNS) == {TEAM_QUEUE, OPERATIONS_KPIS, STAFFING}


def test_lv04_subject_not_withheld_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv04"]["own_team"]["data"]["subject"] = CANARIES["subject"]
    row = _row(bundle, "LV-04")
    assert "subject_not_withheld" in row["failures"]
    assert all(CANARIES["subject"] not in failure for failure in row["failures"])


def test_lv04_extra_key_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv04"]["own_team"]["data"]["customer"] = "x"
    assert "extra_key:customer" in _row(bundle, "LV-04")["failures"]


def test_lv04_out_of_team_must_be_not_found() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv04"]["out_of_team"]["refusal_code"] = None
    assert "out_of_team_code:none" in _row(bundle, "LV-04")["failures"]


def test_lv04_two_audit_rows_fail() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv04"]["own_team"]["audit_routes"] = ["flow", "flow"]
    assert "audit_rows:2" in _row(bundle, "LV-04")["failures"]


def test_lv04_args_fp_mismatch_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv04"]["own_team"]["dispatch_args_fp"] = "fp2"
    assert "args_fp_mismatch" in _row(bundle, "LV-04")["failures"]


def test_lv05_other_team_row_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv05"]["rows"][0]["team"] = "Other Team"
    assert "other_team_row:0" in _row(bundle, "LV-05")["failures"]


def test_lv05_empty_rows_fail_not_vacuous() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv05"]["rows"] = []
    assert "no_rows" in _row(bundle, "LV-05")["failures"]


def test_lv05_subject_canary_in_callback_body_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv05"]["callback_bodies"] = ["note: " + CANARIES["subject"].upper()]
    row = _row(bundle, "LV-05")
    assert "subject_canary_in_callback:0" in row["failures"]


def test_lv06_numbers_differ_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv06"]["reports"][OPERATIONS_KPIS]["call_api"][0]["value"] = 4
    row = _row(bundle, "LV-06")
    assert f"numbers_differ:{OPERATIONS_KPIS}:call_api" in row["failures"]


def test_lv06_supervisor_200_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv06"]["supervisor_refusals"][OPERATIONS_KPIS] = 200
    assert f"supervisor_not_refused:{OPERATIONS_KPIS}:200" in _row(bundle, "LV-06")["failures"]


def test_lv06_owner_refusal_missing_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    del bundle["lv06"]["owner_refusals"]["mixed_role"]
    assert "owner_not_refused:mixed_role" in _row(bundle, "LV-06")["failures"]


def test_lv07_withheld_case_not_withheld_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv07"]["withheld"]["closed_anchor"]["customer_on_file"] = True
    assert "not_withheld:closed_anchor" in _row(bundle, "LV-07")["failures"]


def test_lv07_extra_context_key_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv07"]["own"]["data"]["customer"] = "x"
    assert "context_keys_differ" in _row(bundle, "LV-07")["failures"]


def test_lv08_confirm_creates_row_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv08"]["confirm"]["proposals_after"] = 1
    assert "confirm_created:1" in _row(bundle, "LV-08")["failures"]


def test_lv08_replay_creates_second_row_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv08"]["replay"]["proposals_after"] = 2
    assert "replay_created_row" in _row(bundle, "LV-08")["failures"]


def test_lv08_stale_version_code_wrong_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv08"]["stale_version"]["refusal_code"] = "flow_origin_refused"
    assert "stale_code:flow_origin_refused" in _row(bundle, "LV-08")["failures"]


def test_lv08_execute_enabled_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv08"]["side_effects"]["execute_enabled"] = True
    assert "execute_enabled" in _row(bundle, "LV-08")["failures"]


def test_lv08_self_approval_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv08"]["approval"]["approver_is_requester"] = True
    assert "self_approval" in _row(bundle, "LV-08")["failures"]


def test_lv09_approve_not_refused_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv09"]["attempts"][0]["refusal_code"] = "flow_session_refused"
    assert "not_refused:approve:flow_session_refused" in _row(bundle, "LV-09")["failures"]


def test_lv09_status_changed_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv09"]["proposal_status_after"] = "approved"
    assert "proposal_status_changed" in _row(bundle, "LV-09")["failures"]


def test_lv10_canary_exact_hit_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv10"]["bodies"] = ["mail to " + CANARIES["email"]]
    assert "canary_present:email:0" in _row(bundle, "EGR-AH (LV-10)")["failures"]


def test_lv10_canary_json_escaped_hit_fails() -> None:
    name = "Zo\u00eb Canaryfield"
    bundle = copy.deepcopy(good_bundle())
    bundle["canaries"]["name"] = name
    bundle["lv10"]["bodies"] = [json.dumps({"text": name})]
    assert "canary_present:name:0" in _row(bundle, "EGR-AH (LV-10)")["failures"]


def test_lv10_phone_digit_normalised_hit_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv10"]["bodies"] = ["call (876)555-0199 now", "8765550199", "18765550199"]
    failures = _row(bundle, "EGR-AH (LV-10)")["failures"]
    assert "canary_present:phone:0" in failures
    assert "canary_present:phone:1" in failures
    assert "canary_present:phone:2" not in failures


def test_lv10_canary_not_planted_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv10"]["planted"]["email"] = False
    assert "canary_not_planted:email" in _row(bundle, "EGR-AH (LV-10)")["failures"]


def test_lv10_missing_producer_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv10"]["producers"] = [p for p in FLOW_PRODUCERS if p != "request_action"]
    assert "producer_not_exercised:request_action" in _row(bundle, "EGR-AH (LV-10)")["failures"]


def test_lv10_stored_messages_is_partial() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv10"]["capture_method"] = "stored_messages"
    row = _row(bundle, "EGR-AH (LV-10)")
    assert row["status"] == STATUS_PASS
    assert row["missing"]
    records = to_records(run_flow_checks(bundle), "abcdef1")
    assert records[6].status == STATUS_PARTIAL


def test_lv17_shared_session_wrong_code_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv17"]["shared_session_turn"] = "flow_session_refused"
    assert "shared_turn:flow_session_refused" in _row(bundle, "LV-17")["failures"]


def test_lv17_cross_read_visible_row_fails() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv17"]["cross_reads"]["supervisor_b"]["desk"] = 1
    assert "cross_read:supervisor_b:desk:1" in _row(bundle, "LV-17")["failures"]


def test_missing_section_is_fail_not_skip() -> None:
    bundle = copy.deepcopy(good_bundle())
    del bundle["lv08"]
    row = _row(bundle, "LV-08")
    assert row["status"] == STATUS_FAIL
    assert row["failures"] == ["section_missing:lv08"]


def test_wrong_type_section_is_invalid_input() -> None:
    bundle = copy.deepcopy(good_bundle())
    bundle["lv04"] = []
    row = _row(bundle, "LV-04")
    assert row["status"] == STATUS_FAIL
    assert row["failures"] == ["invalid_input:lv04"]


def test_missing_canaries_fail_lv05_and_lv10_only() -> None:
    bundle = copy.deepcopy(good_bundle())
    del bundle["canaries"]
    result = run_flow_checks(bundle)
    failing = sorted(row["check"] for row in result["rows"] if row["status"] == STATUS_FAIL)
    assert failing == ["EGR-AH (LV-10)", "LV-05"]
    for row in result["rows"]:
        if row["check"] in ("LV-05", "EGR-AH (LV-10)"):
            assert row["failures"] == ["canaries_invalid"]


def test_canary_patterns_reject_short_value() -> None:
    with pytest.raises(ValueError):
        canary_patterns({"name": "Ab"})


def test_load_bundle_refuses_bad_schema_and_bad_revision(tmp_path: Path) -> None:
    bad_schema = copy.deepcopy(good_bundle())
    bad_schema["schema"] = "wrong/0"
    schema_path = tmp_path / "schema.json"
    schema_path.write_text(json.dumps(bad_schema), encoding="utf-8")
    with pytest.raises(BundleError):
        load_bundle(schema_path)

    bad_revision = copy.deepcopy(good_bundle())
    bad_revision["tested_revision"] = "XYZ"
    revision_path = tmp_path / "revision.json"
    revision_path.write_text(json.dumps(bad_revision), encoding="utf-8")
    with pytest.raises(BundleError):
        load_bundle(revision_path)


def test_cli_writes_evidence_without_canaries(tmp_path: Path) -> None:
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(json.dumps(good_bundle()), encoding="utf-8")
    run_dir = tmp_path / "ev" / "run-001"
    code = main(["check", "--bundle", str(bundle_path), "--run-dir", str(run_dir)])
    assert code == 0
    check_file = run_dir / "flow-live-check.json"
    evidence_file = run_dir / "flow-live-evidence.md"
    assert check_file.exists()
    assert evidence_file.exists()
    texts = [check_file.read_text(encoding="utf-8"), evidence_file.read_text(encoding="utf-8")]
    for text in texts:
        for value in CANARIES.values():
            assert value not in text
    assert json.loads(texts[0])["schema"] == CHECK_SCHEMA


def test_cli_refuses_evidence_that_would_echo_a_canary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(json.dumps(good_bundle()), encoding="utf-8")
    leaky = run_flow_checks(good_bundle())
    leaky["rows"][0]["status"] = STATUS_FAIL
    leaky["rows"][0]["failures"] = ["extra_key:" + CANARIES["email"]]

    def fake_checks(bundle: dict[str, Any]) -> dict[str, Any]:
        return leaky

    monkeypatch.setattr(acc_flow_live, "run_flow_checks", fake_checks)
    run_dir = tmp_path / "ev" / "leaky"
    code = main(["check", "--bundle", str(bundle_path), "--run-dir", str(run_dir)])
    assert code == 1
    assert not (run_dir / "flow-live-check.json").exists()
    assert not (run_dir / "flow-live-evidence.md").exists()


def test_cli_bad_bundle_exit_2(tmp_path: Path) -> None:
    bad_path = tmp_path / "bad.json"
    bad_path.write_text("not json", encoding="utf-8")
    code = main(["check", "--bundle", str(bad_path), "--run-dir", str(tmp_path / "ev")])
    assert code == 2



def test_module_has_no_network_imports() -> None:
    source_path = Path(__file__).resolve().parents[1] / "scripts/acceptance/acc_flow_live.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    forbidden = {"urllib.request", "socket", "subprocess", "http.client", "frappe"}
    assert not modules & forbidden
    assert not any(name.startswith("frappe") for name in modules)
