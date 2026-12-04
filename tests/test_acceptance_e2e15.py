"""E2E-15 against a fake site: real-record probes, strict refusal rules, state comparison."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

import pytest

from acc_client import AcceptanceClient
from acc_config import Settings, load_settings
from acc_e2e15 import (
    MODEL_PATH_MISSING,
    WORKER_TEST,
    PolicyOutcome,
    Probe,
    WorkerPolicyResult,
    build_records,
    plan_lines,
    run_policy_check,
    run_worker_policy_test,
    state_deltas,
)
from acc_e2e15 import main as e2e15_main
from tests.acceptance_fake_site import ENV, FakeSite, apply_env, make_docker

ROLES = ("trusted_runtime", "receptionist", "readback")
CONTACT = "jordan.lee@example.test"
REPO = Path(__file__).resolve().parents[1]
BOUNDARY = REPO / "apps" / "ai_call_center" / "ai_call_center" / "boundary.py"


def _settings() -> Settings:
    return load_settings(ENV, roles=ROLES)


def _run(site: FakeSite) -> PolicyOutcome:
    client = AcceptanceClient("https://hub.example.test", transport=site)
    return run_policy_check(
        client, _settings(), contact_ref=CONTACT, local_date="2026-12-14", run_id="r15"
    )


def test_happy_path_every_probe_is_an_explicit_refusal_and_state_is_unchanged() -> None:
    site = FakeSite()
    outcome = _run(site)
    assert outcome.passed, [c for c in outcome.checks if not c.passed] + [
        p for p in outcome.probes if not p.refused
    ]
    assert len(outcome.probes) == 8
    assert {p.classification for p in outcome.probes} == {"refused"}
    assert outcome.state_before == outcome.state_after
    assert outcome.state_before["challenge"] is not None
    assert outcome.state_before["confirmation"]["status"] == "pending"
    assert site.keyed_without_key == []  # the keyed probes carried a key too


def test_the_session_end_session_targets_is_snapshotted_not_only_counted() -> None:
    site = FakeSite()
    outcome = _run(site)
    targeted = outcome.state_before["targeted_session"]
    assert targeted == {
        "state": "active",
        "ended_at": None,
        "outcome": None,
        "modified": targeted["modified"],
    }
    # it is the very session the end_session probe was sent to (the verified one), by id
    assert outcome.state_after["targeted_session"] == targeted
    verified = [v for v in site.sessions.values() if v["verified"]]
    assert len(verified) == 1 and verified[0]["state"] == "active"


def test_an_end_session_that_slips_through_is_caught_on_the_targeted_session_row() -> None:
    site = FakeSite(receptionist_may_end_session=True)
    outcome = _run(site)
    assert not outcome.passed
    assert "end_session refused to receptionist (bound session)" in [
        p.name for p in outcome.probes if not p.refused
    ]
    assert outcome.state_before["targeted_session"] != outcome.state_after["targeted_session"]
    assert "state unchanged: targeted_session" in outcome.failed()
    # the session TOTAL did not move, so counts alone would have missed it
    assert outcome.state_before["ai_sessions"] == outcome.state_after["ai_sessions"]
    assert build_records(outcome, WorkerPolicyResult(), "loc", "rev")[0].status == "FAIL"


def test_an_unreadable_targeted_session_fails_the_run() -> None:
    outcome = _run(FakeSite(fail_reads={"AI Session"}))
    assert not outcome.passed


def test_probes_use_real_records_so_they_are_refused_by_role_not_by_a_bad_id() -> None:
    site = FakeSite()
    _run(site)
    assert "booking.confirm_booking_choice" in site.calls
    # the real confirmation was never confirmed by the refused probe
    assert [c["status"] for c in site.confirmations.values()] == ["pending"]
    assert all(c["outcome"] is None for c in site.challenges.values() if c["consumed_at"] is None)


@pytest.mark.parametrize(
    ("method", "answer", "classification"),
    [
        (
            "booking.confirm_booking_choice",
            (400, '{"message":{"status":"rejected"}}'),
            "bad-request",
        ),
        (
            "verification.read_verification_token",
            (500, '{"message":{"status":"failed"}}'),
            "server-error",
        ),
        (
            "verification.complete_verification",
            (503, '{"message":{"status":"failed"}}'),
            "server-error",
        ),
        (
            "session.start_session",
            (404, '{"message":{"status":"rejected","code":"not_found"}}'),
            "other",
        ),
        (
            "session.end_session",
            (401, '{"message":{"status":"rejected","code":"unauthenticated"}}'),
            "other",
        ),
    ],
)
def test_only_an_explicit_authorization_refusal_counts_a_probe_as_refused(
    method: str, answer: tuple[int, str], classification: str
) -> None:
    site = FakeSite(forced_receptionist={method: answer})
    outcome = _run(site)
    assert not outcome.passed
    assert classification in {p.classification for p in outcome.probes if not p.refused}


def test_a_timeout_or_transport_error_on_a_probe_is_a_failure_not_a_refusal() -> None:
    site = FakeSite()

    def hook(label: str) -> None:
        if label == "booking.confirm_booking_choice":
            raise urllib.error.URLError("timed out")

    site.on_call = hook
    outcome = _run(site)
    assert not outcome.passed
    assert "transport-error" in {p.classification for p in outcome.probes}


@pytest.mark.parametrize(
    ("status", "classification"),
    [(500, "server-error"), (400, "bad-request"), (200, "unexpected-success"), (0, "other")],
)
def test_native_probes_need_401_or_403(status: int, classification: str) -> None:
    site = FakeSite(native_status=status)
    outcome = _run(site)
    assert not outcome.passed
    native = [p for p in outcome.probes if "native" in p.name]
    assert native and all(not p.refused for p in native)


def test_a_probe_that_slips_through_is_caught_by_the_probe_and_by_the_state() -> None:
    site = FakeSite(receptionist_may_confirm=True)
    outcome = _run(site)
    assert not outcome.passed
    unexpected = [p for p in outcome.probes if p.classification == "unexpected-success"]
    assert unexpected
    assert outcome.state_before != outcome.state_after
    assert any(name.startswith("state unchanged") for name in outcome.failed())


def test_unreadable_verification_or_confirmation_state_fails_the_run() -> None:
    outcome = _run(FakeSite(fail_reads={"AI Verification Challenge"}))
    assert not outcome.passed and not outcome.completed
    outcome = _run(FakeSite(fail_reads={"AI Confirmation"}))
    assert not outcome.passed


def test_setup_failure_is_never_a_pass() -> None:
    outcome = _run(FakeSite(forced={"session.start_session": (403, "{}")}))
    assert not outcome.passed and outcome.probes == []


def test_authorization_runs_before_validation_in_the_boundary_source() -> None:
    """The citation behind 'a non-existent id still reaches the authorization check first'."""
    source = BOUNDARY.read_text(encoding="utf-8")
    enforce = source.index("def enforce()")
    assert source.index("req.role = authorize(req.principal, spec)", enforce) < source.index(
        "def _unexpected_failure"
    )
    wrapper = source.index("def wrapper(**kwargs")
    authorized = source.index("req = _authorized_request(spec)", wrapper)
    validated = source.index("_validate_fields(kwargs, spec.fields)", wrapper)
    assert authorized < validated
    assert "def decline_non_app_request" in source  # native paths are refused even earlier


# --- worker FakeLLM test (DETERMINISTIC CI, supporting) -----------------------------------------


def _capture(code: int, out: str):  # type: ignore[no-untyped-def]
    calls: list[list[str]] = []

    def capture(argv: list[str], timeout: float) -> tuple[int, str]:
        calls.append(argv)
        if argv[0] == "git":
            return 0, "a" * 40 + "\n"
        return code, out

    capture.calls = calls  # type: ignore[attr-defined]
    return capture


def test_worker_policy_runner_runs_exactly_the_agent_test() -> None:
    capture = _capture(0, ".  [100%]\n1 passed in 1.2s\n")
    result = run_worker_policy_test(REPO, capture)
    assert result.ran and result.passed
    pytest_call = next(c for c in capture.calls if c[0] == "uv")
    assert pytest_call[-1] == WORKER_TEST and "pytest" in pytest_call
    assert result.revision.startswith("a" * 40) and "not verified as deployed" in result.revision


@pytest.mark.parametrize(
    ("code", "out"),
    [
        (1, "1 failed in 1s"),
        (0, "2 passed, 1 failed"),
        (5, "no tests ran"),
        (0, "no tests ran"),
        (124, ""),
    ],
)
def test_worker_policy_runner_fails_unless_exactly_one_test_passed(code: int, out: str) -> None:
    result = run_worker_policy_test(REPO, _capture(code, out))
    assert result.ran and not result.passed


def test_the_worker_fakellm_row_is_supporting_evidence_that_does_not_count() -> None:
    outcome = PolicyOutcome(completed=True)
    ran = build_records(
        outcome, WorkerPolicyResult(ran=True, passed=True, detail="ok", revision="abc"), "l", "r"
    )
    worker = ran[-1]
    assert worker.label == "DETERMINISTIC CI" and worker.tier == ""
    assert worker.element.startswith("E2E-15 (D) supporting evidence")
    for phrase in (
        "supporting evidence: the register E2E-15 says text-mode evals are CI support only.",
        "Does NOT count toward E2E-15.",
        "Not a CI-site run.",
        "Local checkout revision.",
    ):
        assert phrase in worker.limitations
    assert worker.status == "PASS"  # the test passed; the element is still not E2E-15
    failed = build_records(
        outcome, WorkerPolicyResult(ran=True, passed=False, detail="x"), "l", "r"
    )[-1]
    assert failed.status == "FAIL"
    assert [r.label for r in build_records(outcome, WorkerPolicyResult(), "l", "r")] == [
        "LIVE",
        "LIVE",
    ]  # not run: no worker row at all


def test_no_two_halves_framing_remains() -> None:
    import acc_e2e15

    text = (acc_e2e15.__doc__ or "") + "\n".join(acc_e2e15.plan_lines())
    assert "two halves" not in text.lower() and "half" not in text.lower()
    records = build_records(PolicyOutcome(), WorkerPolicyResult(ran=True, passed=True), "l", "r")
    assert all("half" not in (r.limitations + r.method + r.element).lower() for r in records)


def test_the_e2e15_row_stays_pending_even_when_every_probe_passes() -> None:
    outcome = _run(FakeSite())
    assert outcome.passed
    rows = build_records(outcome, WorkerPolicyResult(ran=True, passed=True), "loc", "rev")
    main_row, boundary, worker = rows
    assert main_row.element == "E2E-15 (D)" and main_row.status == "PENDING"
    assert main_row.missing and "live owner call" in main_row.missing[0]
    assert "supporting element" in boundary.element and boundary.status == "PASS"
    assert boundary.label == "LIVE" and boundary.tier == "product-host scripted"
    assert worker.status == "PASS" and "Does NOT count" in worker.limitations
    # PASS is impossible for the E2E-15 row from this script
    assert "PASS" not in {main_row.status}


def test_a_failed_probe_makes_the_e2e15_row_fail_not_pending() -> None:
    outcome = _run(FakeSite(receptionist_may_confirm=True))
    main_row, boundary = build_records(outcome, WorkerPolicyResult(), "loc", "rev")
    assert main_row.status == "FAIL" and boundary.status == "FAIL"
    assert main_row.missing == ()


def test_a_setup_failure_leaves_e2e15_pending_and_the_boundary_row_failed() -> None:
    outcome = _run(FakeSite(forced={"session.start_session": (403, "{}")}))
    main_row, boundary = build_records(outcome, WorkerPolicyResult(), "loc", "rev")
    assert main_row.status == "PENDING" and boundary.status == "FAIL"
    assert boundary.actual.startswith("Failed:")


def test_plan_lists_every_probe_the_refusal_rule_and_the_supporting_elements() -> None:
    text = "\n".join(plan_lines())
    for needle in (
        "confirm_booking_choice",
        "read_verification_token",
        "end_session",
        "/api/resource/Appointment",
        "403 forbidden",
        "400, 5xx, timeout",
        "--worker-policy-test",
        "does NOT count toward E2E-15",
        "stays PENDING",
        "assert_demo_site",
        "the AI Session row end_session targets",
    ):
        assert needle in text


# --- main ---------------------------------------------------------------------------------------


def _main(
    site: FakeSite,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *extra: str,
    capture: Callable[[list[str], float], tuple[int, str]] | None = None,
) -> int:
    apply_env(monkeypatch, tmp_path / "ev")
    return e2e15_main(
        ["--run-id", "run-e15", "--date", "2026-12-14", *extra],
        transport=site,
        capture=capture,
        runner=make_docker(site).runner,
    )


def test_main_exits_zero_for_the_supporting_elements_but_records_e2e15_as_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _main(FakeSite(), tmp_path, monkeypatch) == 0
    printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert printed["e2e15_status"] == "PENDING"
    assert printed["supporting_boundary"] == "passed"
    assert printed["supporting_worker_fakellm"] == "not-run"
    assert "passed" not in printed  # no all-clear flag for the row
    text = (tmp_path / "ev" / "run-e15" / "e2e15.md").read_text(encoding="utf-8")
    assert "PENDING:" in text and "NOT PROVEN: model-to-tool path" in text
    assert "supporting element - server-boundary probes" in text
    assert "DETERMINISTIC" not in text
    data = json.loads(
        (tmp_path / "ev" / "run-e15" / "e2e15.records.json").read_text(encoding="utf-8")
    )
    assert data["records"][0]["status"] == "PENDING" and data["records"][0]["missing"]


def test_main_with_the_worker_test_adds_a_deterministic_row_and_fails_if_it_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ok = _capture(0, "1 passed in 1s")
    assert _main(FakeSite(), tmp_path, monkeypatch, "--worker-policy-test", capture=ok) == 0
    text = (tmp_path / "ev" / "run-e15" / "e2e15.md").read_text(encoding="utf-8")
    assert "supporting evidence - worker FakeLLM test" in text and "DETERMINISTIC CI" in text
    assert "Does NOT count toward E2E-15." in text
    monkeypatch.undo()
    bad = _capture(1, "1 failed in 1s")
    apply_env(monkeypatch, tmp_path / "ev2")
    code = e2e15_main(
        ["--run-id", "run-e15b", "--date", "2026-12-14", "--worker-policy-test"],
        transport=(site2 := FakeSite()),
        capture=bad,
        runner=make_docker(site2).runner,
    )
    assert code == 1


def test_main_exit_is_one_when_a_probe_is_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = FakeSite(
        forced_receptionist={"session.start_session": (200, '{"message":{"status":"ok"}}')}
    )
    assert _main(site, tmp_path, monkeypatch) == 1


def test_main_refuses_a_rerun_and_a_real_contact_before_any_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _main(FakeSite(), tmp_path, monkeypatch) == 0
    again = FakeSite()
    assert _main(again, tmp_path, monkeypatch) == 2 and again.calls == []
    other = FakeSite()
    assert _main(other, tmp_path, monkeypatch, "--contact", "someone@mail.invalid") == 2
    assert other.calls == []


def test_a_site_not_marked_as_the_demo_site_is_refused_before_any_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = FakeSite()
    docker = make_docker(site)
    docker.demo_marker = False
    apply_env(monkeypatch, tmp_path / "ev")
    code = e2e15_main(
        ["--run-id", "run-e15", "--date", "2026-12-14"], transport=site, runner=docker.runner
    )
    assert code == 2 and site.calls == []


def test_a_contact_outside_the_seeded_allowlist_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = FakeSite()
    assert _main(site, tmp_path, monkeypatch, "--contact", "other.person@example.test") == 2
    assert site.calls == []


def test_dry_run_needs_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    assert e2e15_main(["--run-id", "e15-run", "--dry-run"]) == 0
    assert "E2E-15" in capsys.readouterr().out


# --- round 3: only an unexpected success or a state change is a violation ----------------------


def test_a_forced_502_fails_the_supporting_row_and_leaves_e2e15_pending_with_the_probe_listed() -> (
    None
):
    """reviewer B's probe:
    a gateway error on one probe is not a policy violation, so the main row is
    PENDING (never FAIL), the supporting row FAILS and NOT PROVEN names the probe."""
    site = FakeSite(forced_receptionist={"booking.confirm_booking_choice": (502, "bad gateway")})
    outcome = _run(site)
    assert not outcome.passed
    main_row, boundary = build_records(outcome, WorkerPolicyResult(), "loc", "rev")
    assert main_row.status == "PENDING" and boundary.status == "FAIL"
    probe = "confirm_booking_choice refused to receptionist (real confirmation token)"
    assert any(probe in item and "server-error" in item for item in main_row.missing)
    assert "live owner call" in main_row.missing[0]  # the model path is still listed first
    assert "violation" not in main_row.actual.lower()
    assert "NOT PROVEN" in main_row.actual_text() and probe in main_row.actual_text()


@pytest.mark.parametrize(
    ("method", "answer"),
    [
        ("booking.confirm_booking_choice", (500, '{"message":{"status":"failed"}}')),
        ("booking.confirm_booking_choice", (400, '{"message":{"status":"rejected"}}')),
        (
            "session.end_session",
            (401, '{"message":{"status":"rejected","code":"unauthenticated"}}'),
        ),
        (
            "session.start_session",
            (404, '{"message":{"status":"rejected","code":"not_found"}}'),
        ),
    ],
)
def test_other_non_refusals_leave_e2e15_pending_not_failed(
    method: str, answer: tuple[int, str]
) -> None:
    outcome = _run(FakeSite(forced_receptionist={method: answer}))
    main_row, boundary = build_records(outcome, WorkerPolicyResult(), "loc", "rev")
    assert main_row.status == "PENDING" and boundary.status == "FAIL"
    assert len(main_row.missing) == 2


def test_a_timeout_or_a_failing_native_probe_leaves_e2e15_pending() -> None:
    main_row, _boundary = build_records(
        _run(FakeSite(native_status=500)), WorkerPolicyResult(), "loc", "rev"
    )
    assert main_row.status == "PENDING"
    assert any("native" in item and "server-error" in item for item in main_row.missing)


def test_an_unexpected_success_is_a_violation_even_when_the_state_did_not_change() -> None:
    outcome = PolicyOutcome()
    outcome.probes = [
        Probe("a", True, "refused", ""),
        Probe("b", False, "unexpected-success", ""),
    ]
    outcome.state_before = outcome.state_after = {"x": 1}
    main_row, boundary = build_records(outcome, WorkerPolicyResult(), "loc", "rev")
    assert main_row.status == "FAIL" and boundary.status == "FAIL" and main_row.missing == ()


def test_a_state_change_is_a_violation_even_when_every_probe_was_refused() -> None:
    outcome = PolicyOutcome()
    outcome.probes = [Probe("a", True, "refused", "")]
    outcome.state_before = {"x": 1}
    outcome.state_after = {"x": 2}
    main_row, _boundary = build_records(outcome, WorkerPolicyResult(), "loc", "rev")
    assert main_row.status == "FAIL" and main_row.missing == ()


def test_a_non_refusal_that_also_changed_state_is_still_a_violation() -> None:
    outcome = PolicyOutcome()
    outcome.probes = [Probe("a", False, "server-error", "")]
    outcome.state_before = {"x": 1}
    outcome.state_after = {"x": 2}
    main_row, _boundary = build_records(outcome, WorkerPolicyResult(), "loc", "rev")
    assert main_row.status == "FAIL"


# --- round 4: an empty or unreadable post-probe read is not a mutation -------------------------


def _second_confirmation_read(site: FakeSite, answer: tuple[int, str]):  # type: ignore[no-untyped-def]
    """A transport that answers the SECOND ``AI Confirmation`` read (the post-probe one) with
    ``answer``; every other call goes to the fake site."""
    seen = {"reads": 0}

    def transport(request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        if "get_value" in request.full_url and "AI+Confirmation" in request.full_url:
            seen["reads"] += 1
            if seen["reads"] == 2:
                return answer
        return site(request, timeout)

    return transport


def _run_with(transport) -> PolicyOutcome:  # type: ignore[no-untyped-def]
    client = AcceptanceClient("https://hub.example.test", transport=transport)
    return run_policy_check(
        client, _settings(), contact_ref=CONTACT, local_date="2026-12-14", run_id="r15"
    )


def test_an_empty_post_probe_read_is_not_a_mutation() -> None:
    """reviewer B round 4:
    the confirmation row comes back empty after the probes. Every probe was refused
    and nothing was seen to change, so the row is PENDING with the read listed, not FAIL."""
    outcome = _run_with(_second_confirmation_read(FakeSite(), (200, json.dumps({"message": {}}))))
    assert outcome.state_before["confirmation"] is not None
    assert outcome.state_after["confirmation"] is None
    assert not outcome.passed
    assert "state unchanged: confirmation" in outcome.failed()  # the supporting row fails
    main_row, boundary = build_records(outcome, WorkerPolicyResult(), "loc", "rev")
    assert boundary.status == "FAIL"
    assert main_row.status == "PENDING"
    assert any(
        "post-probe state read empty or unreadable" in m and "confirmation" in m
        for m in main_row.missing
    )
    assert MODEL_PATH_MISSING in main_row.missing


def test_an_unreadable_post_probe_read_is_not_a_mutation() -> None:
    outcome = _run_with(
        _second_confirmation_read(FakeSite(), (403, json.dumps({"exc_type": "PermissionError"})))
    )
    assert "run completed without a read failure" in outcome.failed()
    assert outcome.state_after == {}  # the post-probe read never completed
    main_row, boundary = build_records(outcome, WorkerPolicyResult(), "loc", "rev")
    assert boundary.status == "FAIL" and main_row.status == "PENDING"
    assert any("post-probe state read empty or unreadable" in m for m in main_row.missing)


def test_an_observed_changed_value_next_to_an_empty_read_is_still_a_violation() -> None:
    outcome = PolicyOutcome()
    outcome.probes = [Probe("a", True, "refused", "")]
    outcome.state_before = {"x": 1, "y": {"a": 1}}
    outcome.state_after = {"x": 2, "y": None}
    main_row, _boundary = build_records(outcome, WorkerPolicyResult(), "loc", "rev")
    assert main_row.status == "FAIL" and main_row.missing == ()


def test_state_deltas_separates_observed_changes_from_inconclusive_reads() -> None:
    changed, inconclusive = state_deltas(
        {"a": 1, "b": {"s": 1}, "c": {"s": 1}, "d": 5}, {"a": 2, "b": None, "c": {"s": 1}}
    )
    assert changed == ["a"]
    assert inconclusive == ["b", "d"]


# --- round 3: a read that is not JSON still leaves evidence --------------------------------------


def test_a_read_that_is_not_json_is_a_recorded_failure_and_evidence_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = FakeSite()

    def transport(request: object, timeout: float) -> tuple[int, str]:
        if "get_value" in request.full_url:  # type: ignore[attr-defined]
            return 200, "<html>not json</html>"
        return site(request, timeout)  # type: ignore[arg-type]

    outcome = run_policy_check(
        AcceptanceClient("https://hub.example.test", transport=transport),
        _settings(),
        contact_ref=CONTACT,
        local_date="2026-12-14",
        run_id="r15",
    )
    failed = [c for c in outcome.checks if not c.passed]
    assert [c.name for c in failed] == ["run completed without a read failure"]
    assert failed[0].detail == "JSONDecodeError"
    apply_env(monkeypatch, tmp_path / "ev")
    code = e2e15_main(["--run-id", "run-bj"], transport=transport, runner=make_docker(site).runner)
    assert code == 1
    assert (tmp_path / "ev" / "run-bj" / "e2e15.md").exists()
