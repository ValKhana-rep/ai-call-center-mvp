"""Offline tests for the back-office round check functions (S3-7). Every input is a made-up fake.

No site, no network, no credentials. Names in the fixtures are synthetic identifiers.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

import acc_backoffice_checks as bo
from acc_backoffice_checks import (
    STATUS_FAIL,
    STATUS_PASS,
    check_kpi_ground_truth,
    check_n8n_deliveries,
    check_no_email_queue,
    check_p18_preflight,
    check_p19_spend_lines,
    check_scheduled_jobs,
    check_transcript_deny,
    run_backoffice_checks,
)

NOW = datetime(2026, 12, 17, 12, 0, 0)  # naive site clock
RECENT = "2026-12-17 11:59:00"  # 60 s old
EXPECTED_JOBS = ("ai_call_center.management.sweep_proposals",)


def _kpis(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {key: 3 for key in bo.GROUND_TRUTH_KPIS}
    values.update(overrides)
    return values


def _failures(result: dict[str, Any]) -> list[str]:
    return list(result["failures"])


def _delivery(
    name: str = "ev-1", status: str = "delivered", event: str = "ticket.resolved"
) -> dict[str, Any]:
    return {"name": name, "delivery_status": status, "event_type": event}


def _job(
    name: str = "ai_call_center.management.sweep_proposals", **overrides: Any
) -> dict[str, Any]:
    job: dict[str, Any] = {"name": name, "last_execution": RECENT, "interval_seconds": 3600}
    job.update(overrides)
    return job


def _samples(**overrides: dict[str, Any]) -> dict[str, dict[str, Any]]:
    samples: dict[str, dict[str, Any]] = {
        label: {"read_allowed": False, "rows_visible": 0} for label in bo.TRANSCRIPT_DENY_PRINCIPALS
    }
    samples.update(overrides)
    return samples


def _facts(**overrides: Any) -> dict[str, Any]:
    facts: dict[str, Any] = {
        "flow_daemon_running": True,
        "flow_pilot_enabled": True,
        "scheduler_enabled": True,
        "n8n_healthy": True,
        "insights_assert_compliant_clean": True,
        "insights_allow_download": 0,
        "hd_ticket_types": 4,
        "sla_rows": 3,
    }
    facts.update(overrides)
    return facts


def _lines(**overrides: str) -> dict[str, str]:
    lines = {"flow_openrouter": "ledger-flow", "wren_anthropic": "ledger-wren", "voice": "ledger-v"}
    lines.update(overrides)
    return lines


# (a) KPI ground truth


def test_kpis_equal_to_snapshot_diff_pass() -> None:
    result = check_kpi_ground_truth(_kpis(), _kpis())
    assert result["status"] == STATUS_PASS
    assert result["counts"] == {"compared": len(bo.GROUND_TRUTH_KPIS)}


def test_kpi_mismatch_is_named_and_fails() -> None:
    result = check_kpi_ground_truth(_kpis(call_logs=4), _kpis())
    assert result["status"] == STATUS_FAIL
    assert _failures(result) == ["kpi_mismatch:call_logs"]


def test_missing_snapshot_diff_fails_instead_of_passing_vacuously() -> None:
    expected = _kpis()
    del expected["bookings_committed"]
    result = check_kpi_ground_truth(_kpis(), expected)
    assert _failures(result) == ["no_snapshot_diff:bookings_committed"]


def test_missing_kpi_value_fails() -> None:
    kpis = _kpis()
    del kpis["sessions_total"]
    assert _failures(check_kpi_ground_truth(kpis, _kpis())) == ["kpi_not_a_count:sessions_total"]


@pytest.mark.parametrize("bad", [True, -1, 2.0, "3", None])
def test_non_count_kpi_values_fail(bad: object) -> None:
    result = check_kpi_ground_truth(_kpis(tickets_created_by_ai=bad), _kpis())
    assert _failures(result) == ["kpi_not_a_count:tickets_created_by_ai"]


def test_report_value_disagreeing_with_a_negative_diff_fails() -> None:
    # A diff may be negative (a count can fall). A report count is never negative, so it mismatches.
    result = check_kpi_ground_truth(
        _kpis(appointments_cancelled=0), _kpis(appointments_cancelled=-2)
    )
    assert _failures(result) == ["kpi_mismatch:appointments_cancelled"]


def test_appointments_cancelled_none_names_oc6_when_not_installed() -> None:
    # Without OC-6 (`Appointment.ai_cancelled_at`) the KPI has no value: fail closed, and say why.
    result = check_kpi_ground_truth(_kpis(appointments_cancelled=None), _kpis())
    assert result["status"] == STATUS_FAIL
    assert _failures(result) == [
        "kpi_not_a_count:appointments_cancelled (OC-6 ai_cancelled_at not installed)"
    ]


# (b) n8n deliveries


def test_all_delivered_rows_pass() -> None:
    result = check_n8n_deliveries([_delivery("a"), _delivery("b")])
    assert result["status"] == STATUS_PASS
    assert result["counts"]["delivered"] == 2


@pytest.mark.parametrize("state", sorted(bo.STUCK_STATES))
def test_stuck_states_fail_by_name(state: str) -> None:
    result = check_n8n_deliveries([_delivery("a", status=state)])
    assert result["status"] == STATUS_FAIL
    assert _failures(result) == [f"stuck:{state}:a"]
    assert result["counts"]["stuck"] == 1


def test_dead_letter_fails_and_is_counted_separately() -> None:
    result = check_n8n_deliveries([_delivery("a", status="dead_letter")])
    assert _failures(result) == ["dead_letter:a"]
    assert result["counts"]["dead_letter"] == 1


def test_lifecycle_row_in_delivery_fails_even_when_delivered() -> None:
    result = check_n8n_deliveries([_delivery("a", event="call.lifecycle")])
    assert _failures(result) == ["lifecycle_row:a"]
    assert result["counts"]["lifecycle"] == 1


def test_unknown_state_fails() -> None:
    assert _failures(check_n8n_deliveries([_delivery("a", status="mystery")])) == [
        "unknown_state:a"
    ]


def test_zero_rows_fail_by_default_so_an_idle_round_cannot_pass_vacuously() -> None:
    result = check_n8n_deliveries([])
    assert _failures(result) == ["too_few_rows:0<1"]


def test_zero_rows_pass_only_when_the_caller_allows_zero() -> None:
    assert check_n8n_deliveries([], min_rows=0)["status"] == STATUS_PASS


def test_malformed_delivery_row_fails_without_raising() -> None:
    rows: list[Any] = [{"name": "a"}, "not-a-row"]
    result = check_n8n_deliveries(rows)
    assert _failures(result) == ["malformed_row:0", "malformed_row:1"]


def test_negative_min_rows_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        check_n8n_deliveries([], min_rows=-1)


# (d) scheduled jobs


def test_job_that_ran_within_interval_passes() -> None:
    result = check_scheduled_jobs([_job()], EXPECTED_JOBS, NOW)
    assert result["status"] == STATUS_PASS
    assert result["counts"] == {"expected": 1, "ran_in_interval": 1}


def test_job_inside_the_grace_after_its_interval_passes() -> None:
    # 3600 s interval plus 300 s grace: a run 3820 s old is still inside the allowed window.
    last = "2026-12-17 10:56:20"
    result = check_scheduled_jobs([_job(last_execution=last)], EXPECTED_JOBS, NOW)
    assert result["status"] == STATUS_PASS


def test_overdue_job_fails_by_name() -> None:
    old = "2026-12-17 09:00:00"
    result = check_scheduled_jobs([_job(last_execution=old)], EXPECTED_JOBS, NOW)
    assert _failures(result) == ["overdue:ai_call_center.management.sweep_proposals"]


def test_job_that_never_ran_fails() -> None:
    result = check_scheduled_jobs([_job(last_execution=None)], EXPECTED_JOBS, NOW)
    assert _failures(result) == ["never_ran:ai_call_center.management.sweep_proposals"]


def test_missing_expected_job_fails() -> None:
    result = check_scheduled_jobs([], EXPECTED_JOBS, NOW)
    assert _failures(result) == ["job_missing:ai_call_center.management.sweep_proposals"]


def test_future_last_run_is_clock_skew_not_a_pass() -> None:
    future = "2026-12-17 13:00:00"
    result = check_scheduled_jobs([_job(last_execution=future)], EXPECTED_JOBS, NOW)
    assert _failures(result) == ["clock_skew:ai_call_center.management.sweep_proposals"]


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"interval_seconds": 0}, "bad_interval"),
        ({"interval_seconds": True}, "bad_interval"),
        ({"last_execution": "17/12/2026 11:59"}, "bad_timestamp"),
        ({"last_execution": "2026-12-17 11:59:00+00:00"}, "bad_timestamp"),
    ],
)
def test_bad_job_fields_fail_by_name(overrides: dict[str, Any], code: str) -> None:
    result = check_scheduled_jobs([_job(**overrides)], EXPECTED_JOBS, NOW)
    assert _failures(result) == [f"{code}:ai_call_center.management.sweep_proposals"]


def test_aware_now_is_refused() -> None:
    with pytest.raises(ValueError):
        check_scheduled_jobs([_job()], EXPECTED_JOBS, datetime(2026, 12, 17, tzinfo=UTC))


def test_unnamed_job_row_fails_as_malformed() -> None:
    result = check_scheduled_jobs([{"last_execution": RECENT}], [], NOW)
    assert _failures(result) == ["malformed_job:0"]


# (e) transcript deny


def test_deny_for_flow_insights_and_n8n_passes() -> None:
    result = check_transcript_deny(_samples())
    assert result["status"] == STATUS_PASS
    assert result["counts"] == {"principals": 3}


def test_readable_transcript_fails_by_principal() -> None:
    result = check_transcript_deny(_samples(insights={"read_allowed": True, "rows_visible": 0}))
    assert _failures(result) == ["transcript_readable:insights"]


def test_visible_transcript_rows_fail_with_the_count() -> None:
    result = check_transcript_deny(_samples(n8n={"read_allowed": False, "rows_visible": 2}))
    assert _failures(result) == ["transcript_rows_visible:n8n:2"]


def test_missing_principal_sample_fails() -> None:
    samples = _samples()
    del samples["flow"]
    assert _failures(check_transcript_deny(samples)) == ["sample_missing:flow"]


@pytest.mark.parametrize("reader", ["System Manager", "Administrator"])
def test_allowed_readers_are_refused_as_deny_samples(reader: str) -> None:
    samples = _samples(**{reader: {"read_allowed": True, "rows_visible": 5}})
    with pytest.raises(ValueError):
        check_transcript_deny(samples)


def test_unexpected_principal_label_is_refused() -> None:
    with pytest.raises(ValueError):
        check_transcript_deny(_samples(**{"ops-desk": {"read_allowed": False, "rows_visible": 0}}))


def test_malformed_transcript_sample_fails_without_raising() -> None:
    result = check_transcript_deny(_samples(flow={"read_allowed": "no", "rows_visible": 0}))
    assert _failures(result) == ["malformed_sample:flow"]


# (f) Email Queue


def test_no_email_queue_rows_pass() -> None:
    result = check_no_email_queue([])
    assert result["status"] == STATUS_PASS
    assert result["counts"] == {"rows": 0}


def test_email_queue_rows_fail_by_name_only() -> None:
    result = check_no_email_queue([{"name": "EMQ-0001"}, {"name": "EMQ-0002"}])
    assert _failures(result) == ["email_queue_row:EMQ-0001", "email_queue_row:EMQ-0002"]
    assert result["counts"] == {"rows": 2}


def test_email_queue_row_without_a_name_fails_as_malformed() -> None:
    assert _failures(check_no_email_queue([{}])) == ["malformed_row:0"]


# P-18 preflight facts


def test_p18_all_facts_present_and_correct_pass() -> None:
    result = check_p18_preflight(_facts())
    assert result["status"] == STATUS_PASS
    assert result["counts"] == {"facts": len(bo.P18_RULES)}


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("flow_daemon_running", False),
        ("flow_pilot_enabled", 1),  # must be exactly True, not a truthy int
        ("scheduler_enabled", False),
        ("n8n_healthy", False),
        ("insights_assert_compliant_clean", False),
        ("insights_allow_download", 1),
        ("insights_allow_download", True),  # a bool is not the integer 0
        ("hd_ticket_types", 0),
        ("sla_rows", 0),
    ],
)
def test_p18_wrong_fact_fails_by_name(key: str, value: object) -> None:
    result = check_p18_preflight(_facts(**{key: value}))
    assert result["status"] == STATUS_FAIL
    assert _failures(result) == [f"failed:{key}"]


def test_p18_missing_fact_fails_by_name() -> None:
    facts = _facts()
    del facts["n8n_healthy"]
    assert _failures(check_p18_preflight(facts)) == ["missing:n8n_healthy"]


# P-19 spend lines


def test_p19_distinct_ledgers_pass() -> None:
    result = check_p19_spend_lines(_lines())
    assert result["status"] == STATUS_PASS
    assert result["counts"] == {"lines": 3}


def test_p19_flow_line_sharing_a_ledger_fails_and_names_the_other_line() -> None:
    result = check_p19_spend_lines(_lines(voice="ledger-flow"))
    assert _failures(result) == ["shared_ledger:flow_openrouter:voice"]


def test_p19_missing_line_fails() -> None:
    lines = _lines()
    del lines["wren_anthropic"]
    assert _failures(check_p19_spend_lines(lines)) == ["missing_line:wren_anthropic"]


def test_p19_empty_ledger_fails_as_malformed() -> None:
    assert _failures(check_p19_spend_lines(_lines(voice=""))) == ["malformed_line:voice"]


def test_p19_never_copies_ledger_identifiers_into_the_result() -> None:
    result = check_p19_spend_lines(_lines(voice="ledger-flow"))
    assert "ledger-flow" not in json.dumps(result)


# Aggregator


def _good_bundle() -> dict[str, Any]:
    return {
        "kpis": {"kpis": _kpis(), "expected": _kpis()},
        "n8n_rows": [_delivery("a")],
        "scheduled": {"jobs": [_job()], "expected_jobs": list(EXPECTED_JOBS), "now": NOW},
        "transcript_samples": _samples(),
        "email_queue_rows": [],
        "preflight_facts": _facts(),
        "spend_lines": _lines(),
    }


def test_good_bundle_passes_every_check() -> None:
    report = run_backoffice_checks(_good_bundle())
    assert report["status"] == STATUS_PASS
    assert [r["check"] for r in report["checks"]] == [
        "BO-a-kpi-ground-truth",
        "BO-b-n8n-deliveries",
        "BO-d-scheduled-jobs",
        "BO-e-transcript-deny",
        "BO-f-email-queue",
        "P-18",
        "P-19",
    ]


def test_missing_section_fails_its_check_and_the_round() -> None:
    bundle = _good_bundle()
    del bundle["email_queue_rows"]
    report = run_backoffice_checks(bundle)
    assert report["status"] == STATUS_FAIL
    failing = [r for r in report["checks"] if r["status"] == STATUS_FAIL]
    assert [r["failures"] for r in failing] == [["section_missing:email_queue_rows"]]


def test_refused_input_becomes_a_failure_not_an_exception() -> None:
    bundle = _good_bundle()
    bundle["transcript_samples"] = _samples(Administrator={"read_allowed": True, "rows_visible": 0})
    report = run_backoffice_checks(bundle)
    transcript = next(r for r in report["checks"] if r["check"] == "BO-e-transcript-deny")
    assert transcript["failures"] == ["invalid_input:transcript_samples"]
    assert report["status"] == STATUS_FAIL


def test_failure_output_carries_names_and_counts_only() -> None:
    bundle = _good_bundle()
    bundle["n8n_rows"] = [_delivery("evt-stuck", status="pending")]
    bundle["email_queue_rows"] = [{"name": "EMQ-9"}]
    text = json.dumps(run_backoffice_checks(bundle))
    assert "evt-stuck" in text
    assert "EMQ-9" in text
    assert "@" not in text  # no e-mail-shaped content is ever copied out


def test_module_exposes_no_collector_or_cli() -> None:
    # The Hub-side collection and the preflight wiring belong to other tasks (S2-9). This module
    # is functions only.
    assert not hasattr(bo, "main")
