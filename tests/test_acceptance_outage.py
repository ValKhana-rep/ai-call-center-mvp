"""Disruption safety against a fake site and a fake Docker: validation, restore, honest results."""

from __future__ import annotations

import json
import signal
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

import acc_docker
import acc_outage
from acc_client import AcceptanceClient
from acc_config import NON_WORKER_SERVICES, Settings, load_settings
from acc_docker import validate_container
from acc_envelope import parse_envelope
from acc_evidence import render_json, render_markdown
from acc_flow import Counts
from acc_outage import (
    ACCEPTED_REJECTION_CODES,
    FAULTS,
    ROUTING_AUDIT_UNREAD,
    TARGETS,
    OutageOutcome,
    OutageRefused,
    build_records,
    classify_restart_book,
    fault_argvs,
    install_termination_handlers,
    plan_lines,
    routing_marker,
    run_container_restart,
    run_model_outage,
    wait_ready,
)
from acc_outage import main as outage_main
from tests.acceptance_fake_site import (
    ENV,
    FakeDocker,
    FakeSite,
    apply_env,
    container_id,
    make_docker,
    refusal,
)

ROLES = ("trusted_runtime", "receptionist", "readback")
WORKER = "demo-worker-1"
FRONTEND = "demo-frontend-1"
BACKEND = "demo-backend-1"
DATE = "2026-12-14"
WORKER_NOT_RESTORED = "DEMO NOT RESTORED"


REAL_SETTLE = acc_docker.SETTLE_SECONDS
REAL_WINDOW = acc_docker.RESTORE_WINDOW_SECONDS


@pytest.fixture(autouse=True)
def _no_settle_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests that go through ``main`` use the real ``time.sleep``: no settle wait here."""
    monkeypatch.setattr(acc_docker, "SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(acc_docker, "RESTORE_WINDOW_SECONDS", 0.0)


@pytest.fixture
def real_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shipped settle interval and confirmation window, driven by the tests' fake clock."""
    monkeypatch.setattr(acc_docker, "SETTLE_SECONDS", REAL_SETTLE)
    monkeypatch.setattr(acc_docker, "RESTORE_WINDOW_SECONDS", REAL_WINDOW)


class Clock:
    """A monotonic clock the tests advance; ``sleep`` advances it too."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _settings(**extra: str) -> Settings:
    return load_settings({**ENV, **extra}, roles=ROLES)


def _with_stop_grace(docker: FakeDocker) -> FakeDocker:
    """Every ``docker stop`` must carry the fixed ``--time`` grace (else the test fails).

    The fake Docker only knows the four-word form, so the grace is checked and stripped before
    it, and the full argv is what ``docker.calls`` records.
    """
    plain = docker.runner

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        if argv[:2] != ["docker", "stop"]:
            return plain(argv, timeout)
        assert argv[2:4] == ["--time", str(acc_docker.STOP_GRACE_SECONDS)], argv
        code, out = plain([*argv[:2], *argv[4:]], timeout)
        docker.calls[-1] = list(argv)
        return code, out

    docker.runner = runner  # type: ignore[method-assign]
    return docker


def _world(site: FakeSite | None = None) -> tuple[FakeSite, FakeDocker, AcceptanceClient, Clock]:
    site = site or FakeSite()
    docker = _with_stop_grace(make_docker(site))
    return site, docker, AcceptanceClient("https://hub.example.test", transport=site), Clock()


def _outage(
    client: AcceptanceClient,
    docker: FakeDocker,
    clock: Clock,
    *,
    fault: str = "stop-container",
    include_routing: bool = False,
    run_id: str = "run",
) -> OutageOutcome:
    return run_model_outage(
        client,
        _settings(),
        docker.runner,
        owner_present=True,
        confirm_disruption=True,
        fault=fault,
        local_date=DATE,
        sleep=clock.sleep,
        clock=clock,
        include_routing=include_routing,
        run_id=run_id,
    )


def _restart(
    client: AcceptanceClient,
    docker: FakeDocker,
    clock: Clock,
    *,
    target: str = "frontend",
    ready_timeout: float = 120.0,
) -> OutageOutcome:
    return run_container_restart(
        client,
        _settings(),
        docker.runner,
        target=target,
        confirm_disruption=True,
        local_date=DATE,
        sleep=clock.sleep,
        clock=clock,
        ready_timeout=ready_timeout,
    )


def _verbs(docker: FakeDocker) -> list[str]:
    return [c[1] for c in docker.calls if c[1] not in ("inspect", "exec")]


# --- target validation ------------------------------------------------------------------------


def test_container_outside_the_demo_compose_project_is_refused() -> None:
    _site, docker, _client, _clock = _world()
    docker.add("other-db-1", "agent-worker", project="production")
    with pytest.raises(OutageRefused, match="demo Compose project"):
        validate_container(docker.runner, "other-db-1", "demo", "agent-worker")
    assert _verbs(docker) == []  # nothing but inspect ran


def test_a_container_of_the_wrong_compose_service_is_refused() -> None:
    """Right project, wrong service: stopping 'the worker' must never stop the database."""
    _site, docker, _client, _clock = _world()
    docker.add("demo-db-1", "db")
    with pytest.raises(OutageRefused, match="expected Compose service"):
        validate_container(docker.runner, "demo-db-1", "demo", "agent-worker")
    assert _verbs(docker) == []


def test_a_wrong_service_worker_is_refused_by_the_outage_before_anything_runs() -> None:
    site, docker, client, clock = _world()
    docker.containers[WORKER]["service"] = "db"
    with pytest.raises(OutageRefused, match="expected Compose service"):
        _outage(client, docker, clock)
    assert _verbs(docker) == [] and site.calls == []


def test_the_expected_worker_service_must_be_configured() -> None:
    _site, docker, client, _clock = _world()
    without = load_settings(
        {k: v for k, v in ENV.items() if k != "ACC_WORKER_SERVICE"}, roles=ROLES
    )
    with pytest.raises(OutageRefused, match="service name is not configured"):
        run_model_outage(
            client,
            without,
            docker.runner,
            owner_present=True,
            confirm_disruption=True,
            fault="stop-container",
        )
    assert _verbs(docker) == []


@pytest.mark.parametrize("state", [{"running": False}, {"paused": True}])
def test_a_target_that_was_not_running_before_the_disruption_is_refused(
    state: dict[str, bool],
) -> None:
    _site, docker, client, clock = _world()
    docker.containers[FRONTEND].update(state)
    with pytest.raises(OutageRefused, match="must be running"):
        _restart(client, docker, clock)
    assert _verbs(docker) == []


@pytest.mark.parametrize("name", ["--privileged", "-f", "a b", "a;rm", "../x", ""])
def test_container_names_that_could_be_options_are_refused_before_docker_runs(name: str) -> None:
    docker = FakeDocker()
    with pytest.raises(OutageRefused, match="not a valid Docker name"):
        validate_container(docker.runner, name, "demo", "agent-worker")
    assert docker.calls == []


def test_compose_project_is_required_and_inspect_failure_refuses() -> None:
    _site, docker, _client, _clock = _world()
    with pytest.raises(OutageRefused, match="ACC_COMPOSE_PROJECT"):
        validate_container(docker.runner, WORKER, None, "agent-worker")
    with pytest.raises(OutageRefused, match="could not be inspected"):
        validate_container(docker.runner, "no-such-container", "demo", "agent-worker")


def test_inspect_passes_the_name_after_double_dash_and_reads_both_compose_labels() -> None:
    _site, docker, _client, _clock = _world()
    identity = validate_container(docker.runner, WORKER, "demo", "agent-worker")
    argv = docker.calls[0]
    fmt = argv[argv.index("--format") + 1]
    assert argv[-2:] == ["--", WORKER]
    assert "com.docker.compose.project" in fmt and "com.docker.compose.service" in fmt
    assert (identity.running, identity.paused) == (True, False)


def test_every_fault_argv_has_double_dash_before_the_name() -> None:
    for fault in FAULTS:
        for argv in fault_argvs(fault, WORKER):
            assert argv[:1] == ["docker"] and argv[-2:] == ["--", WORKER]
    with pytest.raises(OutageRefused):
        fault_argvs("network-disconnect", WORKER)
    with pytest.raises(OutageRefused):
        fault_argvs("sh -c reboot", WORKER)


def test_no_arbitrary_command_is_accepted_for_the_model_outage() -> None:
    settings = _settings()
    assert not hasattr(settings, "model_outage_on_cmd")
    assert not hasattr(settings, "model_outage_off_cmd")
    assert FAULTS == ("stop-container", "pause-container")


# --- model outage -------------------------------------------------------------------------------


def test_model_outage_refuses_without_owner_flags_fault_or_worker_and_runs_nothing() -> None:
    _site, docker, client, _clock = _world()
    settings = _settings()
    for kwargs in (
        {"owner_present": False, "confirm_disruption": True, "fault": "stop-container"},
        {"owner_present": True, "confirm_disruption": False, "fault": "stop-container"},
        {"owner_present": True, "confirm_disruption": True, "fault": "reboot-host"},
    ):
        with pytest.raises(OutageRefused):
            run_model_outage(client, settings, docker.runner, **kwargs)  # type: ignore[arg-type]
    no_worker = load_settings(
        {k: v for k, v in ENV.items() if k != "ACC_WORKER_CONTAINER"}, roles=ROLES
    )
    with pytest.raises(OutageRefused, match="ACC_WORKER_CONTAINER"):
        run_model_outage(
            client,
            no_worker,
            docker.runner,
            owner_present=True,
            confirm_disruption=True,
            fault="stop-container",
        )
    assert docker.calls == []


def test_model_outage_happy_path_verifies_the_fault_checks_and_restores() -> None:
    site, docker, client, clock = _world()
    outcome = _outage(client, docker, clock)
    assert outcome.passed, outcome.failed()
    names = [c.name for c in outcome.checks]
    assert any(n.startswith("baseline:") for n in names)
    assert any(n.startswith("during outage:") for n in names)
    assert any(n.startswith("after recovery:") for n in names)
    verified = names.index("model unavailable: the worker (only caller of the model) is down")
    assert verified < next(i for i, n in enumerate(names) if n.startswith("during outage:"))
    assert _verbs(docker) == ["stop", "start"]
    assert docker.containers[WORKER]["running"] is True
    assert site.keyed_without_key == []
    assert acc_outage.ROUTING_NOT_RUN in outcome.missing and not outcome.routing_ran
    assert outcome.restore_confirmed and not outcome.restore_failed


def test_the_fault_state_is_read_again_after_the_probes_at_the_end_of_the_window() -> None:
    _site, docker, client, clock = _world()
    outcome = _outage(client, docker, clock)
    names = [c.name for c in outcome.checks]
    held = "fault still in force after the during-outage checks (state read at the end)"
    assert held in names
    assert names.index(held) > max(i for i, n in enumerate(names) if n.startswith("during outage:"))
    inspects_while_down = [c for c in docker.calls if c[1] == "inspect" and "State.Running" in c[5]]
    assert len(inspects_while_down) >= 2


def test_a_fault_that_does_not_hold_through_the_probes_fails_the_row() -> None:
    site, docker, client, clock = _world()

    def hook(label: str) -> None:
        # something brings the worker back in the middle of the during-outage probes
        if docker.containers[WORKER]["running"] is False and label == "booking.find_slots":
            docker.containers[WORKER]["running"] = True

    site.on_call = hook
    outcome = _outage(client, docker, clock)
    assert not outcome.passed
    assert "fault still in force after the during-outage checks (state read at the end)" in (
        outcome.failed()
    )
    assert build_records("model-outage", outcome, "loc", "rev")[0].status == "FAIL"


def test_pause_mechanism_pauses_and_unpauses() -> None:
    _site, docker, client, clock = _world()
    outcome = _outage(client, docker, clock, fault="pause-container")
    assert outcome.passed, outcome.failed()
    assert _verbs(docker) == ["pause", "unpause"]


def test_routing_check_runs_under_synthetic_data_when_asked_and_records_the_ticket() -> None:
    site, docker, client, clock = _world()
    outcome = _outage(client, docker, clock, include_routing=True, run_id="run-r1")
    assert outcome.passed, outcome.failed()
    assert outcome.routing_ran and outcome.ticket.startswith("HD-")
    assert len(site.tickets) == 1
    record = build_records("model-outage", outcome, "loc", "rev")[0]
    assert outcome.ticket in record.actual and "reset_demo" in record.limitations
    assert "deletes nothing" in record.limitations and "baseline backup restore" in (
        record.limitations
    )
    assert "marker ACC routing probe run-r1" in record.actual


def test_the_routing_ticket_carries_a_run_specific_marker_and_is_always_recorded() -> None:
    site, docker, client, clock = _world()
    first = _outage(client, docker, clock, include_routing=True, run_id="marker-a")
    assert site.tickets[0]["subject"] == routing_marker("marker-a") == "ACC routing probe marker-a"
    assert first.ticket_marker == "ACC routing probe marker-a"
    # a second run in the same namespace of the site gets a different, findable subject
    site2, docker2, client2, clock2 = _world()
    _outage(client2, docker2, clock2, include_routing=True, run_id="marker-b")
    assert site2.tickets[0]["subject"] != site.tickets[0]["subject"]


def test_when_no_ticket_id_comes_back_the_marker_is_recorded_instead() -> None:
    site = FakeSite(forced={"ticket.create_ticket": (503, '{"message":{"status":"failed"}}')})
    _site, docker, client, clock = _world(site)
    outcome = _outage(client, docker, clock, include_routing=True, run_id="lost-1")
    assert not outcome.passed
    assert outcome.ticket == outcome.ticket_marker == "ACC routing probe lost-1"
    record = build_records("model-outage", outcome, "loc", "rev")[0]
    assert "ACC routing probe lost-1" in record.actual and record.status == "FAIL"


def test_routing_audit_is_read_from_the_real_audit_doctype_not_trusted_from_the_response() -> None:
    site, docker, client, clock = _world()
    outcome = _outage(client, docker, clock, include_routing=True)
    assert "during outage: a persisted audit row (AI Operation) records the ticket creation" in [
        c.name for c in outcome.checks
    ]
    reads = [c for c in site.calls if c == "frappe.client.get_value" or "get_value" in c]
    assert reads  # the audit read went to the native read path, not to the response


def test_a_response_operation_id_with_no_persisted_audit_row_fails() -> None:
    site, docker, client, clock = _world()
    original = site._m_ticket_create_ticket

    def phantom(params: dict[str, Any], key: str | None, session: str | None) -> tuple[int, str]:
        result = original(params, key, session)
        site.operations.clear()  # the response names an operation that was never persisted
        return result

    site._m_ticket_create_ticket = phantom  # type: ignore[method-assign]
    outcome = _outage(client, docker, clock, include_routing=True)
    assert not outcome.passed
    assert "during outage: a persisted audit row (AI Operation) records the ticket creation" in (
        outcome.failed()
    )


def test_an_audit_row_that_targets_another_ticket_fails() -> None:
    site, docker, client, clock = _world()
    original = site._m_ticket_create_ticket

    def mismatched(params: dict[str, Any], key: str | None, session: str | None) -> tuple[int, str]:
        result = original(params, key, session)
        for audit in site.operations.values():
            audit["target_name"] = "HD-OTHER"
        return result

    site._m_ticket_create_ticket = mismatched  # type: ignore[method-assign]
    assert not _outage(client, docker, clock, include_routing=True).passed


def test_an_unreadable_audit_doctype_is_pending_not_passed_and_not_failed() -> None:
    site = FakeSite(fail_reads={"AI Operation"})
    _site, docker, client, clock = _world(site)
    outcome = _outage(client, docker, clock, include_routing=True)
    assert outcome.passed, outcome.failed()  # nothing failed
    assert ROUTING_AUDIT_UNREAD in outcome.missing  # but the audit element is not proven
    record = build_records("model-outage", outcome, "loc", "rev")[0]
    assert record.status == "PARTIAL" and ROUTING_AUDIT_UNREAD in record.missing
    assert "NOT PROVEN" in record.actual_text() and "AI Operation" in record.actual_text()


def test_the_model_outage_row_without_routing_is_never_reported_as_a_full_pass() -> None:
    _site, docker, client, clock = _world()
    outcome = _outage(client, docker, clock)
    assert outcome.passed  # every executed check passed ...
    record = build_records("model-outage", outcome, "loc", "rev")[0]
    assert record.status == "PARTIAL"  # ... and the row still is not PASS
    assert acc_outage.ROUTING_NOT_RUN in record.missing
    assert acc_outage.SHALLOW_BOOKING in record.missing
    assert acc_outage.SHALLOW_VERIFICATION in record.missing
    assert "PASS" not in record.actual_text().split(":", 1)[0]
    assert record.actual_text().startswith("PARTIAL: ")


def test_with_routing_the_row_is_still_partial_because_booking_and_verification_are_shallow() -> (
    None
):
    _site, docker, client, clock = _world()
    outcome = _outage(client, docker, clock, include_routing=True)
    record = build_records("model-outage", outcome, "loc", "rev")[0]
    assert record.status == "PARTIAL"
    assert record.missing == (acc_outage.SHALLOW_BOOKING, acc_outage.SHALLOW_VERIFICATION)
    assert "api/verification.py:45" in acc_outage.SHALLOW_VERIFICATION


def test_a_challenge_for_an_unknown_contact_is_issued_so_it_proves_nothing_about_completion() -> (
    None
):
    """Why the verification element stays unproven: the read in api/verification.py:45."""
    source = (
        Path(__file__).resolve().parents[1]
        / "apps"
        / "ai_call_center"
        / "ai_call_center"
        / "api"
        / "verification.py"
    ).read_text(encoding="utf-8")
    assert "def verify_customer" in source


def test_a_fault_that_cannot_be_verified_fails_and_asserts_nothing_during_the_outage() -> None:
    _site, docker, client, clock = _world()
    docker.ignore_stop = True  # docker stop "succeeds" but the worker keeps running
    outcome = _outage(client, docker, clock)
    assert not outcome.passed and not outcome.induced
    assert "model unavailable: the worker (only caller of the model) is down" in outcome.failed()
    assert not any(c.name.startswith("during outage:") for c in outcome.checks)
    # the container is already in its initial state: no restore command is run, none is needed
    assert _verbs(docker) == ["stop"] and outcome.restore_confirmed and not outcome.restore_failed


def test_a_failed_pause_does_not_produce_a_false_demo_not_restored(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _site, docker, client, clock = _world()
    docker.fail_disrupt = True  # docker pause exits 1 and changes nothing
    outcome = _outage(client, docker, clock, fault="pause-container")
    assert not outcome.passed and not outcome.induced
    assert _verbs(docker) == ["pause"]  # no `unpause` of a container that was never paused
    assert not outcome.restore_failed and outcome.restore_confirmed
    assert WORKER_NOT_RESTORED not in capsys.readouterr().err
    assert "fault induced by the allowlisted mechanism" in outcome.failed()


def test_baseline_failure_means_no_fault_is_induced() -> None:
    site = FakeSite(forced={"ping": (503, "{}")})
    _site, docker, client, clock = _world(site)
    outcome = _outage(client, docker, clock)
    assert not outcome.passed
    assert _verbs(docker) == []
    assert any("Baseline failed" in note for note in outcome.notes)
    assert build_records("model-outage", outcome, "loc", "rev")[0].status == "FAIL"


def _interrupting_runner(
    docker: FakeDocker, *, on_inspect_after_down: int = 0, on_verb: str | None = None
) -> Any:
    """A runner that raises KeyboardInterrupt on selected calls once the worker is down."""
    state = {"down": False, "inspects": 0}
    inner = docker.runner

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        if argv[1] in ("stop", "pause"):
            state["down"] = True
        if state["down"] and argv[1] == "inspect":
            state["inspects"] += 1
        if on_verb is not None and argv[1] == on_verb:
            raise KeyboardInterrupt
        if (
            state["down"]
            and argv[1] == "inspect"
            and state["inspects"] in range(2, 2 + on_inspect_after_down)
        ):
            raise KeyboardInterrupt
        return inner(argv, timeout)

    return runner


def test_an_error_during_the_outage_still_restores() -> None:
    site, docker, client, clock = _world()
    state = {"down": False}
    docker_inner = docker.runner

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        if argv[1] == "stop":
            state["down"] = True
        return docker_inner(argv, timeout)

    def hook(label: str) -> None:
        if state["down"] and label == "verification.verify_customer":
            raise RuntimeError("boom")

    site.on_call = hook
    outcome = run_model_outage(
        client,
        _settings(),
        runner,
        owner_present=True,
        confirm_disruption=True,
        fault="stop-container",
        local_date=DATE,
        sleep=clock.sleep,
        clock=clock,
    )
    assert not outcome.passed
    assert "run completed without an unexpected error" in outcome.failed()
    assert docker.containers[WORKER]["running"] is True  # restored by the finally block


def test_ctrl_c_during_the_outage_restores_and_is_reported() -> None:
    site, docker, client, clock = _world()
    state = {"down": False}
    docker_inner = docker.runner

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        if argv[1] == "stop":
            state["down"] = True
        return docker_inner(argv, timeout)

    def hook(label: str) -> None:
        if state["down"] and label == "booking.find_slots":
            raise KeyboardInterrupt

    site.on_call = hook
    outcome = run_model_outage(
        client,
        _settings(),
        runner,
        owner_present=True,
        confirm_disruption=True,
        fault="stop-container",
        local_date=DATE,
        sleep=clock.sleep,
        clock=clock,
    )
    assert outcome.interrupted and not outcome.passed
    assert docker.containers[WORKER]["running"] is True


def test_an_interrupt_raised_by_the_disrupting_command_itself_still_restores() -> None:
    """The disruption is inside the try: even if it is interrupted after taking effect."""
    _site, docker, client, clock = _world()
    docker_inner = docker.runner

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        result = docker_inner(argv, timeout)
        if argv[1] == "stop":
            raise KeyboardInterrupt
        return result

    outcome = run_model_outage(
        client,
        _settings(),
        runner,
        owner_present=True,
        confirm_disruption=True,
        fault="stop-container",
        local_date=DATE,
        sleep=clock.sleep,
        clock=clock,
    )
    assert outcome.interrupted and outcome.disrupted
    assert docker.containers[WORKER]["running"] is True


def _pending_disruption_runner(
    docker: FakeDocker, verb: str, *, lands_on_read: int
) -> tuple[Any, dict[str, int]]:
    """Docker accepts ``verb`` but the SIGTERM interrupts the script before it takes effect.

    The command raises ``KeyboardInterrupt`` without changing anything; the disruption then lands
    just before the ``lands_on_read``-th state read that follows (Docker finishing it late).
    """
    seen = {"reads": 0, "pending": 0}
    inner = docker.runner

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        if argv[1] == verb:
            seen["pending"] = 1
            raise KeyboardInterrupt
        if argv[1] == "inspect" and seen["pending"] == 1:
            seen["reads"] += 1
            if seen["reads"] == lands_on_read:
                seen["pending"] = 2
                late = (
                    acc_docker.stop_argv(WORKER)
                    if verb == "stop"
                    else [argv[0], verb, "--", WORKER]
                )
                inner(late, timeout)
        return inner(argv, timeout)

    return runner, seen


@pytest.mark.parametrize(
    ("fault", "verb", "undo"),
    [("stop-container", "stop", "start"), ("pause-container", "pause", "unpause")],
)
def test_a_disruption_that_lands_after_the_signal_is_not_certified_as_restored(
    fault: str, verb: str, undo: str
) -> None:
    """reviewer B round 4: SIGTERM after Docker accepted the stop/pause, before it took effect.

    Recovery's first read sees the worker running; the pending disruption then completes. The old
    recovery certified the restore from that one read.
    """
    _site, docker, client, clock = _world()
    runner, seen = _pending_disruption_runner(docker, verb, lands_on_read=2)
    outcome = run_model_outage(
        client,
        _settings(),
        runner,
        owner_present=True,
        confirm_disruption=True,
        fault=fault,
        local_date=DATE,
        sleep=clock.sleep,
        clock=clock,
    )
    assert seen["pending"] == 2  # the disruption did land after the first recovery read
    assert outcome.interrupted and outcome.disrupted
    assert undo in _verbs(docker)  # the restore command ran again after it landed
    assert docker.containers[WORKER]["running"] is True
    assert docker.containers[WORKER]["paused"] is False
    assert outcome.restore_confirmed and not outcome.restore_failed


def test_a_state_that_cannot_be_confirmed_stable_is_demo_not_restored(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The worker keeps dropping after every start: unconfirmed, loud (main maps it to exit 3)."""
    _site, docker, client, clock = _world()
    inner = docker.runner
    state = {"down": False}

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        if argv[1] == "stop":
            state["down"] = True
        result = inner(argv, timeout)
        if state["down"] and argv[1] == "inspect" and argv[-1] == container_id(WORKER):
            # the pending stop keeps landing after each start
            docker.containers[WORKER]["running"] = False
        return result

    outcome = run_model_outage(
        client,
        _settings(),
        runner,
        owner_present=True,
        confirm_disruption=True,
        fault="stop-container",
        local_date=DATE,
        sleep=clock.sleep,
        clock=clock,
    )
    assert outcome.restore_failed and not outcome.restore_confirmed and not outcome.passed
    assert WORKER_NOT_RESTORED in capsys.readouterr().err
    assert any("could not be confirmed stable" in c.detail for c in outcome.checks)


# --- round 5: a stop that lands at the end of its grace -----------------------------------------


def _late_stop_runner(
    docker: FakeDocker, clock: Clock, *, land_after: float, break_start: bool = False
) -> tuple[Any, dict[str, Any]]:
    """The daemon accepted ``docker stop`` but the script was interrupted before it landed.

    The stop command raises ``KeyboardInterrupt`` without changing anything; the daemon then
    completes it ``land_after`` seconds after it was issued, whatever the script does meanwhile
    (it lands just before the first command at or after that time). With ``break_start`` the
    container then cannot be started again.
    """
    seen: dict[str, Any] = {"issued": None, "landed_at": None, "target": ""}
    inner = docker.runner

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        if argv[1] == "stop":
            assert argv[2:4] == ["--time", str(acc_docker.STOP_GRACE_SECONDS)]
            seen["issued"], seen["target"] = clock.now, argv[-1]
            docker.calls.append(list(argv))
            raise KeyboardInterrupt
        issued = seen["issued"]
        if issued is not None and seen["landed_at"] is None and clock.now >= issued + land_after:
            seen["landed_at"] = clock.now
            inner(acc_docker.stop_argv(seen["target"]), timeout)
            docker.fail_start = break_start
        return inner(argv, timeout)

    return runner, seen


def _interrupted_flow(
    flow: str, client: AcceptanceClient, runner: Any, clock: Clock
) -> tuple[OutageOutcome, str]:
    """Run E2E-14 (``model-outage``, stop-container) or E2E-24 (``container-restart``)."""
    if flow == "model-outage":
        outcome = run_model_outage(
            client,
            _settings(),
            runner,
            owner_present=True,
            confirm_disruption=True,
            fault="stop-container",
            local_date=DATE,
            sleep=clock.sleep,
            clock=clock,
        )
        return outcome, WORKER
    outcome = run_container_restart(
        client,
        _settings(),
        runner,
        target="frontend",
        confirm_disruption=True,
        local_date=DATE,
        sleep=clock.sleep,
        clock=clock,
    )
    return outcome, FRONTEND


def _never_confirmed_while_down(outcome: OutageOutcome, docker: FakeDocker, name: str) -> None:
    if outcome.restore_confirmed:
        assert docker.containers[name]["running"] is True
        assert docker.containers[name]["paused"] is False


def test_the_stop_grace_is_explicit_and_shorter_than_the_confirmation_window() -> None:
    assert fault_argvs("stop-container", "abc")[0] == [
        "docker",
        "stop",
        "--time",
        "10",
        "--",
        "abc",
    ]
    assert acc_docker.stop_argv("abc") == fault_argvs("stop-container", "abc")[0]
    assert REAL_WINDOW >= acc_docker.STOP_GRACE_SECONDS + 4
    assert REAL_SETTLE * (acc_docker.STABLE_READS - 1) < REAL_WINDOW  # the window is not the reads


@pytest.mark.parametrize("flow", ["model-outage", "container-restart"])
def test_every_stop_a_flow_issues_carries_the_fixed_grace(flow: str) -> None:
    _site, docker, client, clock = _world()
    runner = _late_stop_runner(docker, clock, land_after=0.0)[0]
    outcome, name = _interrupted_flow(flow, client, runner, clock)
    stops = [c for c in docker.calls if c[1] == "stop"]
    assert stops and all(c == acc_docker.stop_argv(container_id(name)) for c in stops)
    assert outcome.disrupted


@pytest.mark.parametrize("flow", ["model-outage", "container-restart"])
@pytest.mark.parametrize("land_after", [6.0, 10.0])
def test_a_stop_landing_inside_its_grace_after_an_interrupt_is_detected_and_restarted(
    flow: str, land_after: float, real_window: None
) -> None:
    """The old three reads (0/4/8 s) saw "running" and certified before a stop landing at 10 s.

    6 s is the control (inside the old window); 10 s is the daemon's full default grace.
    """
    _site, docker, client, clock = _world()
    runner, seen = _late_stop_runner(docker, clock, land_after=land_after)
    outcome, name = _interrupted_flow(flow, client, runner, clock)
    assert seen["landed_at"] is not None  # the accepted stop did land after the interrupt
    assert outcome.interrupted and outcome.disrupted
    assert "start" in _verbs(docker)  # restarted after it landed
    assert docker.containers[name]["running"] is True
    assert outcome.restore_confirmed and not outcome.restore_failed
    _never_confirmed_while_down(outcome, docker, name)
    # nothing was certified inside the stop grace plus its margin
    assert clock.now >= seen["issued"] + REAL_WINDOW


@pytest.mark.parametrize("flow", ["model-outage", "container-restart"])
@pytest.mark.parametrize("land_after", [6.0, 10.0])
def test_a_late_stop_that_cannot_be_restarted_is_demo_not_restored(
    flow: str,
    land_after: float,
    real_window: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _site, docker, client, clock = _world()
    runner, seen = _late_stop_runner(docker, clock, land_after=land_after, break_start=True)
    outcome, name = _interrupted_flow(flow, client, runner, clock)
    assert seen["landed_at"] is not None
    assert docker.containers[name]["running"] is False  # still down
    assert outcome.restore_failed and not outcome.restore_confirmed and not outcome.passed
    _never_confirmed_while_down(outcome, docker, name)
    assert WORKER_NOT_RESTORED in capsys.readouterr().err
    assert WORKER_NOT_RESTORED in build_records(flow, outcome, "l", "r")[0].actual


def test_a_second_and_third_ctrl_c_during_recovery_are_retried_and_still_restore() -> None:
    _site, docker, client, clock = _world()
    # Ctrl-C on two of the state inspections that follow the stop (the fault check, then recovery)
    runner = _interrupting_runner(docker, on_inspect_after_down=2)
    outcome = run_model_outage(
        client,
        _settings(),
        runner,
        owner_present=True,
        confirm_disruption=True,
        fault="stop-container",
        local_date=DATE,
        sleep=clock.sleep,
        clock=clock,
    )
    assert outcome.interrupted
    assert docker.containers[WORKER]["running"] is True
    assert outcome.restore_confirmed and not outcome.restore_failed


def test_ctrl_c_on_every_recovery_attempt_ends_in_demo_not_restored(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _site, docker, client, clock = _world()
    # every `docker start` is interrupted: three attempts, none completes
    runner = _interrupting_runner(docker, on_verb="start")
    outcome = run_model_outage(
        client,
        _settings(),
        runner,
        owner_present=True,
        confirm_disruption=True,
        fault="stop-container",
        local_date=DATE,
        sleep=clock.sleep,
        clock=clock,
    )
    assert outcome.restore_failed and outcome.interrupted and not outcome.restore_confirmed
    assert WORKER_NOT_RESTORED in capsys.readouterr().err
    assert WORKER_NOT_RESTORED in build_records("model-outage", outcome, "l", "r")[0].actual


def test_an_error_while_waiting_for_readiness_is_contained_and_reported(
    capsys: pytest.CaptureFixture[str],
) -> None:
    site, docker, client, clock = _world()

    def hook(label: str) -> None:
        # after the container is back, the readiness ping blows up instead of answering
        if docker.containers[WORKER]["running"] and label == "ping" and clock.now > 1000.0:
            raise RuntimeError("readiness exploded")

    site.on_call = hook
    original_sleep = clock.sleep

    def tick(seconds: float) -> None:
        original_sleep(seconds)

    clock.now = 1000.0
    runner_inner = docker.runner

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        if argv[1] == "start":
            clock.now += 1.0  # time moves once the restore starts
        return runner_inner(argv, timeout)

    outcome = run_model_outage(
        client,
        _settings(),
        runner,
        owner_present=True,
        confirm_disruption=True,
        fault="stop-container",
        local_date=DATE,
        sleep=tick,
        clock=clock,
    )
    assert outcome.restore_failed and not outcome.passed
    assert WORKER_NOT_RESTORED in capsys.readouterr().err


def test_restore_failure_is_loud_and_marks_the_outcome(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _site, docker, client, clock = _world()
    docker.fail_start = True
    outcome = _outage(client, docker, clock)
    assert outcome.restore_failed and not outcome.passed
    assert WORKER_NOT_RESTORED in capsys.readouterr().err
    assert WORKER_NOT_RESTORED in build_records("model-outage", outcome, "l", "r")[0].actual


def _outage_argv(run_id: str, *extra: str, fault: str = "stop-container") -> list[str]:
    return [
        "model-outage",
        "--run-id",
        run_id,
        "--owner-present",
        "--confirm-disruption",
        "--fault",
        fault,
        *extra,
    ]


def test_main_exits_three_and_writes_evidence_when_the_demo_is_not_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    site, docker, _client, _clock = _world()
    docker.fail_start = True
    apply_env(monkeypatch, tmp_path / "ev")
    code = outage_main(_outage_argv("out-run"), transport=site, runner=docker.runner)
    assert code == 3
    assert WORKER_NOT_RESTORED in capsys.readouterr().err
    text = (tmp_path / "ev" / "out-run" / "model-outage.md").read_text(encoding="utf-8")
    assert WORKER_NOT_RESTORED in text and "FAIL:" in text


def test_main_exits_three_even_if_something_escapes_the_recovery_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Any escape after the disruption began: DEMO NOT RESTORED, evidence written, exit 3."""
    site, docker, _client, _clock = _world()

    def exploding_recover(*args: object, **kwargs: object) -> bool:
        raise KeyboardInterrupt  # not even the guarded recovery gets to finish

    monkeypatch.setattr(acc_outage, "recover", exploding_recover)
    apply_env(monkeypatch, tmp_path / "ev")
    code = outage_main(_outage_argv("out-esc"), transport=site, runner=docker.runner)
    assert code == 3
    assert WORKER_NOT_RESTORED in capsys.readouterr().err
    text = (tmp_path / "ev" / "out-esc" / "model-outage.md").read_text(encoding="utf-8")
    assert WORKER_NOT_RESTORED in text
    assert docker.containers[WORKER]["running"] is False  # the demo really was left down


def test_main_exits_130_on_interrupt_after_restoring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, docker, _client, _clock = _world()
    state = {"down": False}
    inner = docker.runner

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        if argv[1] in ("stop", "pause"):
            state["down"] = True
        return inner(argv, timeout)

    def hook(label: str) -> None:
        if state["down"] and label == "booking.find_slots":
            raise KeyboardInterrupt

    site.on_call = hook
    apply_env(monkeypatch, tmp_path / "ev")
    code = outage_main(
        _outage_argv("out-int", fault="pause-container"), transport=site, runner=runner
    )
    assert code == 130
    assert docker.containers[WORKER]["running"] is True


def test_main_interrupt_before_any_disruption_exits_130_without_restoring_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, docker, _client, _clock = _world()
    site.on_call = lambda label: (
        (_ for _ in ()).throw(KeyboardInterrupt) if label == "ping" else None
    )
    apply_env(monkeypatch, tmp_path / "ev")
    code = outage_main(_outage_argv("out-pre"), transport=site, runner=docker.runner)
    assert code == 130 and _verbs(docker) == []


def test_main_refuses_a_rerun_before_any_disruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, docker, _client, _clock = _world()
    apply_env(monkeypatch, tmp_path / "ev")
    argv = _outage_argv("out-two")
    assert outage_main(argv, transport=site, runner=docker.runner) == 0
    docker.calls.clear()
    assert outage_main(argv, transport=site, runner=docker.runner) == 2
    assert docker.calls == []


def test_main_refuses_a_site_that_is_not_the_marked_demo_site_before_any_disruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, docker, _client, _clock = _world()
    docker.demo_marker = False
    apply_env(monkeypatch, tmp_path / "ev")
    assert outage_main(_outage_argv("out-nodemo"), transport=site, runner=docker.runner) == 2
    assert site.calls == [] and _verbs(docker) == []


def test_main_exit_zero_with_a_partial_row_says_so_in_the_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    site, docker, _client, _clock = _world()
    apply_env(monkeypatch, tmp_path / "ev")
    assert outage_main(_outage_argv("out-part"), transport=site, runner=docker.runner) == 0
    printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert printed["status"] == "PARTIAL" and printed["missing"]
    text = (tmp_path / "ev" / "out-part" / "model-outage.md").read_text(encoding="utf-8")
    assert "PARTIAL:" in text and "NOT PROVEN:" in text and "NOT RUN" in text


# --- readiness ----------------------------------------------------------------------------------


def test_readiness_bound_is_a_monotonic_deadline_even_when_the_site_hangs() -> None:
    clock = Clock()
    timeouts: list[float] = []

    def hanging(request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        timeouts.append(timeout)
        clock.now += timeout  # every probe hangs for its whole timeout
        raise urllib.error.URLError("timed out")

    client = AcceptanceClient("https://hub.example.test", transport=hanging)
    start = clock.now
    ready = wait_ready(client, _settings().credential("receptionist"), 12.0, clock.sleep, clock)
    assert ready is False
    assert clock.now - start <= 12.0 + 1e-9  # the bound holds including the probes' own time
    assert max(timeouts) <= 5.0


@pytest.mark.parametrize("budget", [0.3, 0.9, 5.5])
def test_a_probe_never_gets_more_time_than_the_budget_has_left(budget: float) -> None:
    clock = Clock()
    timeouts: list[float] = []

    def hanging(request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        timeouts.append(timeout)
        clock.now += timeout
        raise urllib.error.URLError("timed out")

    client = AcceptanceClient("https://hub.example.test", transport=hanging)
    start = clock.now
    wait_ready(client, _settings().credential("receptionist"), budget, clock.sleep, clock)
    assert clock.now - start <= budget + 1e-9  # no 1-second minimum pushes it over
    assert timeouts and timeouts[0] <= budget


def test_no_probe_is_sent_when_no_budget_is_left() -> None:
    clock = Clock()
    site = FakeSite()
    client = AcceptanceClient("https://hub.example.test", transport=site)
    assert (
        wait_ready(client, _settings().credential("receptionist"), 0.0, clock.sleep, clock) is False
    )
    assert site.calls == []


def test_readiness_returns_true_as_soon_as_ping_answers() -> None:
    clock = Clock()
    client = AcceptanceClient("https://hub.example.test", transport=FakeSite())
    assert wait_ready(client, _settings().credential("receptionist"), 120.0, clock.sleep, clock)
    assert clock.now == 1000.0


# --- container restart (E2E-24) -----------------------------------------------------------------


def test_the_targets_are_the_containers_that_serve_booking_not_the_worker() -> None:
    assert TARGETS == ("backend", "frontend")
    _site, docker, client, clock = _world()
    with pytest.raises(OutageRefused, match="target must be one of"):
        _restart(client, docker, clock, target="worker")
    assert _verbs(docker) == []
    with pytest.raises(SystemExit):
        outage_main(["container-restart", "--run-id", "rst-run", "--target", "worker"])


@pytest.mark.parametrize("target", ["frontend", "backend"])
def test_a_restart_of_the_container_that_serves_booking_resumes_the_workflow(target: str) -> None:
    site, docker, client, clock = _world()
    outcome = _restart(client, docker, clock, target=target)
    assert outcome.passed, outcome.failed()
    assert outcome.resolution == "resumed"
    names = [c.name for c in outcome.checks]
    assert f"site does not serve the API while the {target} is down" in names
    assert _verbs(docker) == ["stop", "start"]
    assert len(site.appointments) == 1 and len(site.events) == 1
    # the order: propose and confirm happen BEFORE the restart, book AFTER it
    order = site.calls
    assert order.index("booking.confirm_booking_choice") < order.index("booking.book")
    assert site.keyed_without_key == []
    assert build_records("container-restart", outcome, "l", "r")[0].status == "PASS"


def test_a_target_that_leaves_the_site_serving_is_not_the_container_that_serves_booking() -> None:
    _site, docker, client, clock = _world()
    docker.on_change = None  # stopping it does not take the site down
    outcome = _restart(client, docker, clock, target="backend")
    assert not outcome.passed
    assert "site does not serve the API while the backend is down" in outcome.failed()


def test_a_commit_with_zero_appointments_fails() -> None:
    site, docker, client, clock = _world()
    site.book_commits_without_appointment = True  # committed envelope and an Event, no Appointment
    outcome = _restart(client, docker, clock)
    assert not outcome.passed and outcome.resolution == "NOT consistent"
    assert "workflow resumed: committed with exactly one Appointment linked to the Event" in (
        outcome.failed()
    )


def test_a_commit_whose_appointment_does_not_link_to_the_event_fails() -> None:
    site, docker, client, clock = _world()
    site.appointment_links_wrong_event = True
    outcome = _restart(client, docker, clock)
    assert not outcome.passed
    detail = next(c.detail for c in outcome.checks if c.name.startswith("workflow resumed"))
    assert "returned Event: False" in detail


def test_a_commit_with_an_extra_appointment_fails() -> None:
    site, docker, client, clock = _world()
    original = site._m_booking_book

    def with_extra(params: dict[str, Any], key: str | None, session: str | None) -> tuple[int, str]:
        result = original(params, key, session)
        first = next(iter(site.appointments.values()))
        site.appointments["APMT-extra"] = {**first, "status": "Closed", "ai_operation": "op-x"}
        return result

    site._m_booking_book = with_extra  # type: ignore[method-assign]
    assert not _restart(client, docker, clock).passed


def test_a_visible_contract_rejection_with_nothing_changed_counts_as_failing_visibly() -> None:
    site, docker, client, clock = _world()
    site.book_failure = refusal(403, "policy_refused")
    outcome = _restart(client, docker, clock)
    assert outcome.passed and outcome.resolution == "failed visibly"
    assert build_records("container-restart", outcome, "l", "r")[0].status == "PASS"


@pytest.mark.parametrize("code", sorted(ACCEPTED_REJECTION_CODES))
def test_every_accepted_rejection_code_is_a_visible_failure_with_its_own_http_status(
    code: str,
) -> None:
    site, docker, client, clock = _world()
    status = "failed" if code in ("operation_failed", "unavailable") else "rejected"
    body = {"message": {"status": status, "code": code, "correlation_id": "c"}}
    site.book_failure = (ACCEPTED_REJECTION_CODES[code], json.dumps(body))
    outcome = _restart(client, docker, clock)
    assert outcome.passed and outcome.resolution == "failed visibly"


def test_an_accepted_code_with_the_wrong_http_status_is_not_visible() -> None:
    site, docker, client, clock = _world()
    site.book_failure = refusal(400, "policy_refused")  # policy_refused is a 403 in the contract
    outcome = _restart(client, docker, clock)
    assert not outcome.passed and outcome.resolution == "NOT visible"


def test_a_400_invalid_request_is_not_a_visible_contract_failure() -> None:
    site, docker, client, clock = _world()
    site.book_failure = refusal(400, "invalid_request")
    outcome = _restart(client, docker, clock)
    assert not outcome.passed and outcome.resolution == "NOT visible"


def test_a_400_invalid_request_with_an_extra_appointment_fails() -> None:
    site, docker, client, clock = _world()
    site.book_failure = refusal(400, "invalid_request")
    site.book_partial_appointment = True  # a Closed Appointment for the contact and slot appears
    outcome = _restart(client, docker, clock)
    assert not outcome.passed
    detail = next(c.detail for c in outcome.checks if c.name.startswith("workflow failed visibly"))
    assert "no new Appointment in any status: False" in detail


def test_even_an_accepted_code_fails_when_an_appointment_was_left_behind() -> None:
    site, docker, client, clock = _world()
    site.book_failure = refusal(409, "slot_no_longer_available")
    site.book_partial_appointment = True
    outcome = _restart(client, docker, clock)
    assert not outcome.passed
    detail = next(c.detail for c in outcome.checks if c.name.startswith("workflow failed visibly"))
    assert "accepted contract rejection: True" in detail
    assert "no new Appointment in any status: False" in detail


def test_a_rejection_that_changed_the_confirmation_fails() -> None:
    before = Counts(0, 0, 0, 0, 0)
    book = parse_envelope(
        403, json.dumps({"message": {"status": "rejected", "code": "policy_refused"}})
    )
    outcome = OutageOutcome()
    classify_restart_book(
        outcome,
        book,
        before=before,
        after=before,
        confirmation_before={"status": "confirmed", "modified": "t1"},
        confirmation_after={"status": "consumed", "modified": "t2"},
        appointment=None,
    )
    assert outcome.checks[-1].passed is False and outcome.resolution == "failed visibly"
    assert "confirmation unchanged: False" in outcome.checks[-1].detail


@pytest.mark.parametrize(
    "answer",
    [
        (500, '{"message":{"status":"failed","code":"internal_error"}}'),
        (401, '{"message":{"status":"rejected","code":"unauthenticated"}}'),
        (404, '{"message":{"status":"rejected","code":"not_found"}}'),
        (200, "not json at all"),
        (202, '{"message":{"status":"pending"}}'),
    ],
)
def test_anything_else_is_not_a_visible_failure(answer: tuple[int, str]) -> None:
    site, docker, client, clock = _world()
    site.book_failure = answer
    outcome = _restart(client, docker, clock)
    assert not outcome.passed and outcome.resolution == "NOT visible"


def test_a_transport_error_after_readiness_fails() -> None:
    site, docker, client, clock = _world()
    site.on_call = lambda label: setattr(site, "up", False) if label == "booking.book" else None
    outcome = _restart(client, docker, clock)
    assert not outcome.passed and outcome.resolution in ("NOT visible", "")


def test_partial_state_after_a_failed_book_is_caught() -> None:
    site, docker, client, clock = _world()
    site.book_failure = (500, '{"message":{"status":"failed","code":"internal_error"}}')
    site.book_partial_event = True
    outcome = _restart(client, docker, clock)
    assert not outcome.passed
    assert (
        "workflow failed visibly (contract rejection code), no Appointment, confirmation unchanged"
        in outcome.failed()
    )


def test_if_the_container_cannot_be_started_again_the_workflow_is_not_continued(
    capsys: pytest.CaptureFixture[str],
) -> None:
    site, docker, client, clock = _world()
    docker.fail_start = True
    outcome = _restart(client, docker, clock, ready_timeout=10.0)
    assert outcome.restore_failed and not outcome.passed
    assert WORKER_NOT_RESTORED in capsys.readouterr().err
    assert "booking.book" not in site.calls


def test_ctrl_c_while_the_container_is_down_still_starts_it() -> None:
    site, docker, client, clock = _world()
    site.on_call = None
    docker_inner = docker.runner

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        result = docker_inner(argv, timeout)
        if argv[1] == "stop":
            raise KeyboardInterrupt
        return result

    outcome = run_container_restart(
        client,
        _settings(),
        runner,
        target="frontend",
        confirm_disruption=True,
        local_date=DATE,
        sleep=clock.sleep,
        clock=clock,
    )
    assert outcome.interrupted
    assert docker.containers[FRONTEND]["running"] is True


def test_container_restart_refuses_bad_input_and_runs_nothing() -> None:
    _site, docker, client, _clock = _world()
    settings = _settings()
    with pytest.raises(OutageRefused):
        run_container_restart(
            client, settings, docker.runner, target="backend", confirm_disruption=False
        )
    with pytest.raises(OutageRefused):
        run_container_restart(
            client, settings, docker.runner, target="database", confirm_disruption=True
        )
    docker.containers[BACKEND]["project"] = "production"
    with pytest.raises(OutageRefused, match="demo Compose project"):
        run_container_restart(
            client, settings, docker.runner, target="backend", confirm_disruption=True
        )
    assert _verbs(docker) == []


def test_a_wrong_service_container_is_refused_for_the_restart() -> None:
    _site, docker, client, clock = _world()
    docker.containers[BACKEND]["service"] = "scheduler"
    with pytest.raises(OutageRefused, match="expected Compose service"):
        _restart(client, docker, clock, target="backend")
    assert _verbs(docker) == []


def test_restart_does_not_stop_anything_when_the_baseline_fails() -> None:
    _site, docker, client, clock = _world(FakeSite(forced={"ping": (503, "{}")}))
    outcome = _restart(client, docker, clock)
    assert not outcome.passed and _verbs(docker) == []


def test_restart_does_not_stop_anything_when_the_workflow_cannot_be_set_up() -> None:
    site = FakeSite(forced={"session.start_session": (403, "{}")})
    _site, docker, client, clock = _world(site)
    outcome = _restart(client, docker, clock)
    assert not outcome.passed and _verbs(docker) == []


def test_restart_does_not_stop_anything_when_the_confirmation_cannot_be_read_back() -> None:
    site = FakeSite(fail_reads={"AI Confirmation"})
    _site, docker, client, clock = _world(site)
    outcome = _restart(client, docker, clock)
    assert not outcome.passed and _verbs(docker) == []


# --- round 4: the assent must be persisted before the restart (E2E-24) -------------------------


def test_restart_does_not_stop_anything_when_the_assent_did_not_persist() -> None:
    """reviewer B round 4:
    ``confirm_booking_choice`` answers ok but the row never became confirmed. The
    later ``book`` would be refused by policy, which must not read as "failed visibly"."""
    site = FakeSite(confirm_does_not_persist=True)
    _site, docker, client, clock = _world(site)
    outcome = _restart(client, docker, clock)
    assert not outcome.passed
    assert _verbs(docker) == []  # nothing was stopped
    assert not outcome.disrupted and not outcome.induced
    assert (
        "the customer's assent persisted before the restart (confirmation row confirmed)"
        in outcome.failed()
    )
    assert "booking.book" not in site.calls  # and no book was sent, so nothing "failed visibly"
    assert outcome.resolution == ""
    assert build_records("container-restart", outcome, "l", "r")[0].status == "FAIL"


def test_restart_with_a_persisted_assent_still_records_it_and_proceeds() -> None:
    _site, docker, client, clock = _world()
    outcome = _restart(client, docker, clock)
    assent = "the customer's assent persisted before the restart (confirmation row confirmed)"
    assert assent in [c.name for c in outcome.checks] and assent not in outcome.failed()
    assert _verbs(docker) == ["stop", "start"]


# --- plans and records --------------------------------------------------------------------------


def test_plans_mark_owner_steps_validation_and_the_loud_failure() -> None:
    text = "\n".join(plan_lines("model-outage"))
    for needle in (
        "OWNER-GATED",
        "NOT SCRIPTED",
        "DEMO NOT RESTORED",
        "stop-container",
        "--include-routing",
        "com.docker.compose.project",
        "com.docker.compose.service",
        "assert_demo_site",
        "AFTER the probes",
        "at best PARTIAL",
        "AI Operation audit row",
    ):
        assert needle in text
    restart = "\n".join(plan_lines("container-restart"))
    assert "in-flight" in restart.lower() or "propose_booking" in restart
    assert "FAILED VISIBLY" in restart and "COMMITTED" in restart
    assert "--target backend|frontend" in restart and "worker" not in restart.split("0 ")[0]


def test_outage_main_dry_run_needs_no_credentials() -> None:
    assert (
        outage_main(
            ["model-outage", "--run-id", "out-run", "--fault", "stop-container", "--dry-run"]
        )
        == 0
    )
    assert (
        outage_main(
            ["container-restart", "--run-id", "rst-run", "--target", "backend", "--dry-run"]
        )
        == 0
    )
    assert (
        outage_main(
            [
                "container-restart",
                "--run-id",
                "rst-run",
                "--target",
                "backend",
                "--contact",
                "x@y.invalid",
                "--dry-run",
            ]
        )
        == 2
    )


def test_outage_records_are_live_complete_and_say_what_was_not_run() -> None:
    outcome = OutageOutcome()
    live = build_records("model-outage", outcome, "loc", "rev")[0]
    assert live.label == "LIVE" and live.element.startswith("E2E-14")
    assert "--include-routing" in live.limitations and live.status == "FAIL"
    restart = build_records("container-restart", outcome, "loc", "rev")[0]
    assert restart.element.startswith("E2E-24") and "in-flight" in restart.expected.lower()
    assert "reset_demo" in restart.limitations and "deletes nothing" in restart.limitations


def test_refusal_helper_is_the_boundary_envelope_shape() -> None:
    status, body = refusal(409, "slot_no_longer_available")
    assert status == 409 and json.loads(body)["message"]["code"] == "slot_no_longer_available"


# --- round 3: container ids, worker service denylist, signals -------------------------------------


def _disruptive(docker: FakeDocker) -> list[list[str]]:
    return [c for c in docker.calls if c[1] in ("stop", "pause", "start", "unpause")]


def test_the_identity_inspection_returns_the_container_id_the_commands_then_target() -> None:
    _site, docker, _client, _clock = _world()
    identity = validate_container(docker.runner, WORKER, "demo", "agent-worker")
    assert identity.container_id == container_id(WORKER) != identity.name
    fmt = docker.calls[0][docker.calls[0].index("--format") + 1]
    assert "{{.Id}}" in fmt


@pytest.mark.parametrize("fault", ["stop-container", "pause-container"])
def test_model_outage_disrupts_and_restores_by_container_id_never_by_name(fault: str) -> None:
    _site, docker, client, clock = _world()
    outcome = _outage(client, docker, clock, fault=fault)
    assert outcome.passed or outcome.restore_confirmed
    commands = _disruptive(docker)
    assert [c[1] for c in commands] == (
        ["stop", "start"] if fault == "stop-container" else ["pause", "unpause"]
    )
    assert all(c[-2:] == ["--", container_id(WORKER)] for c in commands)
    # no command after the identity check names the container: state reads use the id too
    later = docker.calls[1:]
    assert all(WORKER not in argv for argv in later)


@pytest.mark.parametrize("target", ["frontend", "backend"])
def test_container_restart_stops_and_starts_by_container_id_never_by_name(target: str) -> None:
    _site, docker, client, clock = _world()
    outcome = _restart(client, docker, clock, target=target)
    assert outcome.passed, outcome.failed()
    name = FRONTEND if target == "frontend" else BACKEND
    commands = _disruptive(docker)
    assert [c[1] for c in commands] == ["stop", "start"]
    assert all(c[-2:] == ["--", container_id(name)] for c in commands)
    assert all(name not in argv for argv in docker.calls[1:])


def test_a_name_re_pointed_after_the_identity_check_cannot_redirect_the_disruption() -> None:
    """Between the check and the command the worker's NAME is pointed at the database container.
    By name that would stop the database; by id it still stops (and restores) the worker."""
    _site, docker, client, clock = _world()
    docker.add("demo-db-1", "db")
    inner = docker.runner

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        result = inner(argv, timeout)
        if argv[:2] == ["docker", "inspect"] and "{{.Id}}" in argv[argv.index("--format") + 1]:
            docker.rebind[WORKER] = "demo-db-1"  # the swap, right after the identity check
        return result

    outcome = run_model_outage(
        client,
        _settings(),
        runner,
        owner_present=True,
        confirm_disruption=True,
        fault="stop-container",
        local_date=DATE,
        sleep=clock.sleep,
        clock=clock,
    )
    assert outcome.passed or outcome.restore_confirmed
    assert docker.containers["demo-db-1"]["running"] is True  # never touched
    assert all(c[-1] == container_id(WORKER) for c in _disruptive(docker))
    assert docker.containers[WORKER]["running"] is True  # stopped and restored by id


def test_a_name_re_pointed_after_the_identity_check_cannot_redirect_a_restart() -> None:
    _site, docker, client, clock = _world()
    docker.add("demo-db-1", "db")
    inner = docker.runner

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        result = inner(argv, timeout)
        if argv[:2] == ["docker", "inspect"] and "{{.Id}}" in argv[argv.index("--format") + 1]:
            docker.rebind[FRONTEND] = "demo-db-1"
        return result

    run_container_restart(
        client,
        _settings(),
        runner,
        target="frontend",
        confirm_disruption=True,
        local_date=DATE,
        sleep=clock.sleep,
        clock=clock,
    )
    assert docker.containers["demo-db-1"]["running"] is True
    assert all(c[-1] == container_id(FRONTEND) for c in _disruptive(docker))
    assert docker.containers[FRONTEND]["running"] is True


@pytest.mark.parametrize("service", sorted(NON_WORKER_SERVICES))
def test_a_worker_service_that_is_another_compose_service_is_refused(service: str) -> None:
    site, docker, client, clock = _world()
    docker.add("demo-other-1", service)
    settings = _settings(ACC_WORKER_CONTAINER="demo-other-1", ACC_WORKER_SERVICE=service)
    with pytest.raises(OutageRefused, match="not the agent worker"):
        run_model_outage(
            client,
            settings,
            docker.runner,
            owner_present=True,
            confirm_disruption=True,
            fault="stop-container",
            local_date=DATE,
            sleep=clock.sleep,
            clock=clock,
        )
    assert _disruptive(docker) == [] and site.calls == []


def test_a_worker_service_equal_to_a_configured_backend_or_frontend_service_is_refused() -> None:
    _site, docker, client, clock = _world()
    docker.add("demo-api-1", "api")
    for var in ("ACC_BACKEND_SERVICE", "ACC_FRONTEND_SERVICE"):
        settings = _settings(
            **{var: "api"}, ACC_WORKER_CONTAINER="demo-api-1", ACC_WORKER_SERVICE="api"
        )
        with pytest.raises(OutageRefused, match="not the agent worker"):
            run_model_outage(
                client,
                settings,
                docker.runner,
                owner_present=True,
                confirm_disruption=True,
                fault="stop-container",
                local_date=DATE,
                sleep=clock.sleep,
                clock=clock,
            )
    assert _disruptive(docker) == []


def test_the_denylist_covers_every_service_the_deployment_compose_files_define() -> None:
    import re

    compose = Path(__file__).resolve().parents[1] / "deploy" / "compose"
    defined: set[str] = set()
    for name in (
        "compose.pins.yaml",
        "compose.noproxy-local.yaml",
        "compose.n8n.yaml",
        "compose.flow-server.yaml",
    ):
        text = (compose / name).read_text(encoding="utf-8")
        block = (
            text.split("\nservices:\n", 1)[1]
            if "\nservices:\n" in text
            else text.split("services:\n", 1)[1]
        )
        block = re.split(r"^\S", block, maxsplit=1, flags=re.MULTILINE)[0]
        defined |= set(re.findall(r"^  ([a-z0-9][a-z0-9_-]*):\s*$", block, flags=re.MULTILINE))
    assert defined >= {"db", "redis-cache", "redis-queue", "frontend", "n8n", "flow-server"}
    assert defined <= NON_WORKER_SERVICES
    assert "agent-worker" not in NON_WORKER_SERVICES


def test_termination_handlers_raise_keyboard_interrupt_and_are_restored() -> None:
    names = [n for n in ("SIGTERM", "SIGHUP") if hasattr(signal, n)]
    assert "SIGTERM" in names
    before = {n: signal.getsignal(getattr(signal, n)) for n in names}
    restore = install_termination_handlers()
    try:
        for name in names:
            handler = signal.getsignal(getattr(signal, name))
            assert callable(handler)
            with pytest.raises(KeyboardInterrupt):
                handler(getattr(signal, name), None)
    finally:
        restore()
    assert before == {n: signal.getsignal(getattr(signal, n)) for n in names}


def _signalling_site(name: str) -> tuple[FakeSite, FakeDocker, Any]:
    """A site that delivers ``name`` to the process's installed handler mid-outage."""
    site, docker, _client, _clock = _world()
    state = {"down": False, "sent": False}
    inner = docker.runner

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        if argv[1] in ("stop", "pause"):
            state["down"] = True
        return inner(argv, timeout)

    def hook(label: str) -> None:
        if state["down"] and label == "booking.find_slots" and not state["sent"]:
            state["sent"] = True
            number = getattr(signal, name)
            handler = signal.getsignal(number)
            assert callable(handler)  # main installed it
            handler(number, None)

    site.on_call = hook
    return site, docker, runner


@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_a_termination_signal_during_the_outage_runs_the_guarded_recovery(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not hasattr(signal, name):
        pytest.skip(f"{name} does not exist on this platform")
    site, docker, runner = _signalling_site(name)
    apply_env(monkeypatch, tmp_path / "ev")
    code = outage_main(_outage_argv("out-sig"), transport=site, runner=runner)
    assert code == 130  # interrupted, and the recovery ran first
    assert docker.containers[WORKER]["running"] is True
    assert [c[1] for c in _disruptive(docker)] == ["stop", "start"]
    text = (tmp_path / "ev" / "out-sig" / "model-outage.md").read_text(encoding="utf-8")
    assert "FAIL:" in text


@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_a_termination_signal_with_a_failed_recovery_exits_three_demo_not_restored(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if not hasattr(signal, name):
        pytest.skip(f"{name} does not exist on this platform")
    site, docker, runner = _signalling_site(name)
    docker.fail_start = True
    apply_env(monkeypatch, tmp_path / "ev")
    code = outage_main(_outage_argv("out-sig3"), transport=site, runner=runner)
    assert code == 3
    assert WORKER_NOT_RESTORED in capsys.readouterr().err
    text = (tmp_path / "ev" / "out-sig3" / "model-outage.md").read_text(encoding="utf-8")
    assert WORKER_NOT_RESTORED in text


def test_the_previous_signal_handlers_are_back_after_main_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, docker, _client, _clock = _world()
    before = signal.getsignal(signal.SIGTERM)
    apply_env(monkeypatch, tmp_path / "ev")
    outage_main(_outage_argv("out-hdl"), transport=site, runner=docker.runner)
    assert signal.getsignal(signal.SIGTERM) == before


# --- round 3: confirmation consumption on the committed path (E2E-24) ---------------------------


def test_a_commit_that_never_consumed_the_confirmation_fails() -> None:
    """reviewer B's probe:
    ``book`` answers committed (Appointment, Event, counts) but the confirmation
    stays ``confirmed``, which the product's ``confirmations.consume`` never allows."""
    site = FakeSite(book_leaves_confirmation_unconsumed=True)
    _site, docker, client, clock = _world(site)
    outcome = _restart(client, docker, clock, target="frontend")
    assert not outcome.passed
    assert outcome.resolution == "NOT consistent"
    assert "workflow resumed: committed with exactly one Appointment linked to the Event" in (
        outcome.failed()
    )
    assert "confirmation consumed by the booking operation: False" in outcome.checks[-1].detail
    assert build_records("container-restart", outcome, "l", "r")[0].status == "FAIL"


def test_a_committed_restart_records_that_the_confirmation_was_consumed() -> None:
    _site, docker, client, clock = _world()
    outcome = _restart(client, docker, clock, target="frontend")
    assert outcome.passed, outcome.failed()
    assert "confirmation consumed by the booking operation: True" in outcome.checks[-1].detail


def _committed_book() -> Any:
    return parse_envelope(
        200,
        json.dumps(
            {
                "message": {
                    "status": "committed",
                    "operation_id": "op-1",
                    "data": {"appointment_id": "APMT-1", "calendar_event_id": "EV-1"},
                }
            }
        ),
    )


@pytest.mark.parametrize(
    ("after", "consumed"),
    [
        (
            {"status": "consumed", "consumed_at": "t2", "consumed_by_operation": "op-1"},
            True,
        ),
        ({"status": "confirmed", "consumed_at": None, "consumed_by_operation": None}, False),
        ({"status": "consumed", "consumed_at": None, "consumed_by_operation": "op-1"}, False),
        ({"status": "consumed", "consumed_at": "t2", "consumed_by_operation": "op-2"}, False),
        ({"status": "consumed", "consumed_at": "t2", "consumed_by_operation": None}, False),
        (
            {
                "status": "consumed",
                "consumed_at": "t2",
                "consumed_by_operation": "op-1",
                "revoked_at": "t3",
            },
            False,
        ),
        ({"status": "revoked", "consumed_at": None, "consumed_by_operation": None}, False),
        (None, False),
    ],
)
def test_a_commit_is_consistent_only_when_the_confirmation_is_consumed_by_the_booking(
    after: dict[str, Any] | None, consumed: bool
) -> None:
    outcome = OutageOutcome()
    classify_restart_book(
        outcome,
        _committed_book(),
        before=Counts(-1, 0, 0, 0, 0),
        after=Counts(1, 1, 1, 1, 1),
        confirmation_before={"status": "confirmed", "consumed_at": None},
        confirmation_after=after,
        appointment={"ai_operation": "op-1", "calendar_event": "EV-1"},
    )
    assert outcome.checks[-1].passed is consumed
    assert outcome.resolution == ("resumed" if consumed else "NOT consistent")


def test_the_e2e24_row_names_the_target_it_ran_against() -> None:
    outcome = OutageOutcome()
    outcome.completed = True
    outcome.check("x", True, "ok")
    for target in ("backend", "frontend"):
        record = build_records("container-restart", outcome, "l", "r", target=target)[0]
        assert record.element.endswith(f"target {target}")
    assert build_records("container-restart", outcome, "l", "r")[0].element == (
        "E2E-24 (R) container restart"
    )


def test_main_writes_the_target_into_the_e2e24_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, docker, _client, _clock = _world()
    apply_env(monkeypatch, tmp_path / "ev")
    code = outage_main(
        ["container-restart", "--run-id", "rst-tgt", "--target", "backend", "--confirm-disruption"],
        transport=site,
        runner=docker.runner,
    )
    assert code == 0
    text = (tmp_path / "ev" / "rst-tgt" / "container-restart.md").read_text(encoding="utf-8")
    assert "E2E-24 (R) container restart - target backend" in text


# --- round 3: E2E-14 routing needs a usable ticket id and a matching audit row ------------------


def test_a_successful_routing_response_without_a_ticket_id_fails_the_row() -> None:
    site = FakeSite(ticket_omits_id=True)
    _site, docker, client, clock = _world(site)
    outcome = _outage(client, docker, clock, include_routing=True, run_id="no-id")
    assert not outcome.passed
    assert "during outage: the routing response carries a usable ticket id" in outcome.failed()
    assert len(site.tickets) == 1  # the ticket exists and the counts moved: only the id is missing
    # the marker is recorded so the leftover ticket can be found
    assert outcome.ticket == outcome.ticket_marker == "ACC routing probe no-id"
    record = build_records("model-outage", outcome, "loc", "rev")[0]
    assert record.status == "FAIL" and "ACC routing probe no-id" in record.actual


def test_a_ticket_id_that_is_empty_counts_as_missing() -> None:
    site, docker, client, clock = _world()
    original = site._m_ticket_create_ticket

    def empty_id(params: dict[str, Any], key: str | None, session: str | None) -> tuple[int, str]:
        status, text = original(params, key, session)
        payload = json.loads(text)
        payload["message"]["data"]["ticket_id"] = ""
        return status, json.dumps(payload)

    site._m_ticket_create_ticket = empty_id  # type: ignore[method-assign]
    outcome = _outage(client, docker, clock, include_routing=True)
    assert "during outage: the routing response carries a usable ticket id" in outcome.failed()


def test_routing_that_cannot_match_an_audit_row_lists_the_audit_element_as_not_proven() -> None:
    """A committed response without an operation id cannot be matched to an AI Operation row."""
    site = FakeSite()
    _site, docker, client, clock = _world(site)
    original = site._m_ticket_create_ticket

    def no_operation(
        params: dict[str, Any], key: str | None, session: str | None
    ) -> tuple[int, str]:
        status, text = original(params, key, session)
        payload = json.loads(text)
        del payload["message"]["operation_id"]
        return status, json.dumps(payload)

    site._m_ticket_create_ticket = no_operation  # type: ignore[method-assign]
    outcome = _outage(client, docker, clock, include_routing=True)
    assert not outcome.passed  # an operation id is required too
    assert acc_outage.ROUTING_AUDIT_NOT_SHOWN in outcome.missing
    # round 4: the FAIL record carries the entry, so Markdown and JSON list it under NOT PROVEN
    record = build_records("model-outage", outcome, "loc", "rev")[0]
    assert record.status == "FAIL"
    assert acc_outage.ROUTING_AUDIT_NOT_SHOWN in record.missing
    markdown = render_markdown([record], title="E2E-14")
    assert "NOT PROVEN" in markdown and acc_outage.ROUTING_AUDIT_NOT_SHOWN in markdown
    payload = json.loads(render_json([record], {"run": "x"}))
    assert acc_outage.ROUTING_AUDIT_NOT_SHOWN in payload["records"][0]["missing"]


def test_the_fault_claim_is_two_state_reads_not_continuous_monitoring() -> None:
    _site, docker, client, clock = _world()
    outcome = _outage(client, docker, clock)
    record = build_records("model-outage", outcome, "loc", "rev")[0]
    assert "two state reads" in record.limitations and "not continuous" in record.limitations
    assert "throughout" not in record.expected
    assert not any("throughout" in line for line in acc_outage.plan_lines("model-outage"))


# --- round 6: the stop CLI is a tracked child; recovery waits for its exit -----------------------


class _TrackedStop:
    """The daemon's stop, as a tracked ``docker stop`` CLI that returns when the stop settles.

    ``settle_after`` s after the stop was issued the container goes down and the CLI exits (0). The
    first ``wait`` raises ``KeyboardInterrupt`` (the operator's Ctrl-C reaching the script; the CLI
    child runs in its own session and carries on). The container goes down just before the first
    command, or the end of a ``wait``, at or after that time. With ``cli_killed`` the CLI child
    itself died (exit ``-9``) while the daemon still finishes the stop. With ``early_exit`` the CLI
    exits with that code about 1 s after the stop was issued (a dropped connection reports 1) while
    the daemon still lands the stop at ``settle_after``.
    """

    def __init__(
        self,
        docker: FakeDocker,
        clock: Clock,
        *,
        settle_after: float,
        interrupt: bool = True,
        cli_killed: bool = False,
        early_exit: int | None = None,
    ) -> None:
        self.docker, self.clock = docker, clock
        self.settle_after, self.interrupt, self.cli_killed = settle_after, interrupt, cli_killed
        self.early_exit = early_exit
        self.issued: float | None = None
        self.landed_at: float | None = None
        self.target = ""
        self.killed = False  # recovery must never kill the CLI
        self.waits: list[float] = []
        self._inner = docker.runner

    def land_if_due(self) -> None:
        issued = self.issued
        if issued is None or self.landed_at is not None:
            return
        if self.clock.now >= issued + self.settle_after:
            self.landed_at = self.clock.now
            self._inner(acc_docker.stop_argv(self.target), 1.0)

    def runner(self, argv: list[str], timeout: float) -> tuple[int, str]:
        self.land_if_due()
        return self._inner(argv, timeout)

    def spawn(self, argv: list[str]) -> Any:
        assert argv == acc_docker.stop_argv(argv[-1])
        self.issued, self.target = self.clock.now, argv[-1]
        self.docker.calls.append(list(argv))
        return self

    def wait(self, timeout: float) -> int | None:
        self.waits.append(timeout)
        if self.cli_killed:
            return -9
        if self.interrupt:
            self.interrupt = False
            raise KeyboardInterrupt
        assert self.issued is not None
        if self.early_exit is not None:
            self.clock.now = max(self.clock.now, self.issued + 1.0)
            self.land_if_due()
            return self.early_exit
        done_at = self.issued + self.settle_after
        if done_at <= self.clock.now + timeout:
            self.clock.now = max(self.clock.now, done_at)
            self.land_if_due()
            return 0
        self.clock.now += timeout
        self.land_if_due()
        return None


def _tracked_flow(
    flow: str, client: AcceptanceClient, stop: _TrackedStop, clock: Clock
) -> tuple[OutageOutcome, str]:
    common: dict[str, Any] = {
        "local_date": DATE,
        "sleep": clock.sleep,
        "clock": clock,
        "spawn": stop.spawn,
    }
    if flow == "model-outage":
        outcome = run_model_outage(
            client,
            _settings(),
            stop.runner,
            owner_present=True,
            confirm_disruption=True,
            fault="stop-container",
            **common,
        )
        return outcome, WORKER
    outcome = run_container_restart(
        client,
        _settings(),
        stop.runner,
        target="frontend",
        confirm_disruption=True,
        **common,
    )
    return outcome, FRONTEND


@pytest.mark.parametrize("flow", ["model-outage", "container-restart"])
@pytest.mark.parametrize("settle_after", [6.0, 10.0, 20.0])
def test_a_stop_settling_after_the_interrupt_is_waited_for_then_restarted_and_certified(
    flow: str, settle_after: float, real_window: None
) -> None:
    _site, docker, client, clock = _world()
    stop = _TrackedStop(docker, clock, settle_after=settle_after)
    outcome, name = _tracked_flow(flow, client, stop, clock)
    assert stop.landed_at is not None  # the accepted stop did land after the interrupt
    assert outcome.interrupted and outcome.disrupted
    assert "start" in _verbs(docker)  # restarted after it settled, not before
    assert docker.containers[name]["running"] is True
    assert outcome.restore_confirmed and not outcome.restore_failed
    _never_confirmed_while_down(outcome, docker, name)
    assert stop.issued is not None and clock.now >= stop.issued + settle_after
    assert not stop.killed
    # the wait for the CLI is bounded by Moby's bound (twice the grace plus a margin)
    assert stop.waits and max(stop.waits[1:]) <= acc_docker.STOP_SETTLE_BOUND == 25


@pytest.mark.parametrize("flow", ["model-outage", "container-restart"])
def test_a_clean_exit_zero_certifies_before_the_window_would_have_elapsed(
    flow: str, real_window: None
) -> None:
    """The fast path: exit 0 is the evidence, so no 25 s backstop is waited out."""
    _site, docker, client, clock = _world()
    stop = _TrackedStop(docker, clock, settle_after=6.0)
    outcome, name = _tracked_flow(flow, client, stop, clock)
    assert outcome.restore_confirmed and docker.containers[name]["running"] is True
    assert stop.issued is not None
    assert clock.now < stop.issued + acc_docker.STOP_SETTLE_BOUND


@pytest.mark.parametrize("flow", ["model-outage", "container-restart"])
@pytest.mark.parametrize("interrupt", [True, False])
def test_a_cli_exiting_one_early_never_certifies_before_the_stop_lands(
    flow: str, interrupt: bool, real_window: None
) -> None:
    """The CLI exits 1 at about 1 s (connection dropped), yet the daemon stops it at 20 s."""
    _site, docker, client, clock = _world()
    stop = _TrackedStop(docker, clock, settle_after=20.0, interrupt=interrupt, early_exit=1)
    outcome, name = _tracked_flow(flow, client, stop, clock)
    assert stop.landed_at is not None and stop.issued is not None
    assert stop.landed_at - stop.issued >= 20.0
    _never_confirmed_while_down(outcome, docker, name)
    if outcome.restore_confirmed:
        assert clock.now >= stop.issued + acc_docker.STOP_SETTLE_BOUND
        assert docker.containers[name]["running"] is True
        assert "start" in _verbs(docker)
    else:
        assert outcome.restore_failed
    assert not stop.killed


@pytest.mark.parametrize("flow", ["model-outage", "container-restart"])
def test_a_cli_exiting_one_early_certifies_only_after_the_window_with_the_container_up(
    flow: str, real_window: None
) -> None:
    _site, docker, client, clock = _world()
    stop = _TrackedStop(docker, clock, settle_after=20.0, early_exit=1)
    outcome, name = _tracked_flow(flow, client, stop, clock)
    assert outcome.restore_confirmed and not outcome.restore_failed
    assert docker.containers[name]["running"] is True
    assert stop.issued is not None and clock.now >= stop.issued + acc_docker.STOP_SETTLE_BOUND


@pytest.mark.parametrize("flow", ["model-outage", "container-restart"])
def test_a_stop_that_never_settles_within_the_bound_is_demo_not_restored(
    flow: str, real_window: None, capsys: pytest.CaptureFixture[str]
) -> None:
    _site, docker, client, clock = _world()
    stop = _TrackedStop(docker, clock, settle_after=40.0)
    outcome, _name = _tracked_flow(flow, client, stop, clock)
    assert outcome.restore_failed and not outcome.restore_confirmed and not outcome.passed
    assert not {"start", "unpause"} & set(_verbs(docker))  # nothing restored on a guess
    assert stop.landed_at is None and not stop.killed
    assert stop.issued is not None and clock.now - stop.issued <= acc_docker.STOP_SETTLE_BOUND + 1
    assert WORKER_NOT_RESTORED in capsys.readouterr().err
    assert WORKER_NOT_RESTORED in build_records(flow, outcome, "l", "r")[0].actual
    assert any("not known to have settled" in c.detail for c in outcome.checks)


def _stop_for_mode(docker: FakeDocker, clock: Clock, mode: str) -> _TrackedStop:
    """A tracked stop that lands at 20 s whose CLI gives no clean-exit evidence."""
    if mode == "cli-killed":
        return _TrackedStop(docker, clock, settle_after=20.0, cli_killed=True)
    return _TrackedStop(
        docker, clock, settle_after=20.0, early_exit=int(mode.removeprefix("cli-exit-"))
    )


@pytest.mark.parametrize("flow", ["model-outage", "container-restart"])
@pytest.mark.parametrize("mode", ["no-handle", "cli-killed", "cli-exit-1", "cli-exit-255"])
def test_with_no_usable_handle_the_window_backstop_catches_a_late_stop(
    flow: str, mode: str, real_window: None
) -> None:
    """The CLI child was killed (or never tracked) and the daemon still stops it at 20 s."""
    _site, docker, client, clock = _world()
    if mode == "no-handle":
        runner, seen = _late_stop_runner(docker, clock, land_after=20.0)
        outcome, name = _interrupted_flow(flow, client, runner, clock)
        landed, issued = seen["landed_at"], seen["issued"]
    else:
        stop = _stop_for_mode(docker, clock, mode)
        outcome, name = _tracked_flow(flow, client, stop, clock)
        landed, issued = stop.landed_at, stop.issued
    assert landed is not None  # the stop landed at 20 s, after a 16 s certification would have
    assert "start" in _verbs(docker)  # detected down and restarted
    assert docker.containers[name]["running"] is True
    assert outcome.restore_confirmed and not outcome.restore_failed
    _never_confirmed_while_down(outcome, docker, name)
    assert clock.now >= issued + acc_docker.STOP_SETTLE_BOUND  # the full backstop window passed


@pytest.mark.parametrize("flow", ["model-outage", "container-restart"])
@pytest.mark.parametrize("mode", ["no-handle", "cli-killed", "cli-exit-1", "cli-exit-255"])
def test_with_no_usable_handle_a_late_stop_that_cannot_be_restarted_is_not_restored(
    flow: str, mode: str, real_window: None, capsys: pytest.CaptureFixture[str]
) -> None:
    _site, docker, client, clock = _world()
    if mode == "no-handle":
        runner, seen = _late_stop_runner(docker, clock, land_after=20.0, break_start=True)
        outcome, name = _interrupted_flow(flow, client, runner, clock)
        assert seen["landed_at"] is not None
    else:
        docker.fail_start = True
        stop = _stop_for_mode(docker, clock, mode)
        outcome, name = _tracked_flow(flow, client, stop, clock)
        assert stop.landed_at is not None
    assert docker.containers[name]["running"] is False
    assert outcome.restore_failed and not outcome.restore_confirmed
    _never_confirmed_while_down(outcome, docker, name)
    assert WORKER_NOT_RESTORED in capsys.readouterr().err


def test_a_tracked_stop_that_exits_normally_needs_no_interrupt_and_restores(
    real_window: None,
) -> None:
    """The ordinary run: the CLI returns, the fault is verified, and recovery restarts."""
    _site, docker, client, clock = _world()
    stop = _TrackedStop(docker, clock, settle_after=2.0, interrupt=False)
    outcome, name = _tracked_flow("model-outage", client, stop, clock)
    assert outcome.induced and outcome.restore_confirmed and outcome.passed
    assert docker.containers[name]["running"] is True


def test_a_tracked_pause_is_spawned_and_restored(real_window: None) -> None:
    _site, docker, client, clock = _world()
    inner = docker.runner
    spawned: list[list[str]] = []

    class Handle:
        def __init__(self) -> None:
            self.interrupt = True

        def wait(self, timeout: float) -> int | None:
            if self.interrupt:
                self.interrupt = False
                raise KeyboardInterrupt
            return 0

    def spawn(argv: list[str]) -> Handle:
        spawned.append(list(argv))
        inner(argv, 1.0)  # the pause lands
        return Handle()

    outcome = run_model_outage(
        client,
        _settings(),
        inner,
        owner_present=True,
        confirm_disruption=True,
        fault="pause-container",
        local_date=DATE,
        sleep=clock.sleep,
        clock=clock,
        spawn=spawn,
    )
    assert spawned == [["docker", "pause", "--", container_id(WORKER)]]
    assert outcome.restore_confirmed and docker.containers[WORKER]["paused"] is False


def test_main_exits_three_when_the_tracked_stop_never_settles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    site, docker, _client, _clock = _world()

    class Stuck:
        def __init__(self) -> None:
            self.first = True

        def wait(self, timeout: float) -> int | None:
            if self.first:
                self.first = False
                raise KeyboardInterrupt
            return None  # still running at the bound

    apply_env(monkeypatch, tmp_path / "ev")
    code = outage_main(
        _outage_argv("out-stuck"),
        transport=site,
        runner=docker.runner,
        spawn=lambda argv: Stuck(),
    )
    assert code == 3
    assert WORKER_NOT_RESTORED in capsys.readouterr().err


def test_spawn_tracked_runs_the_command_in_its_own_session_without_a_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class FakePopen:
        def __init__(self, argv: list[str], **kwargs: Any) -> None:
            captured["argv"], captured["kwargs"] = argv, kwargs

        def wait(self, timeout: float) -> int:
            return 0

    monkeypatch.setattr("acc_docker.subprocess.Popen", FakePopen)
    monkeypatch.setattr("acc_docker.sys.platform", "linux")
    handle = acc_docker.spawn_tracked(["docker", "stop", "--", "abc"])
    assert captured["argv"] == ["docker", "stop", "--", "abc"]
    assert captured["kwargs"]["start_new_session"] is True
    assert "shell" not in captured["kwargs"]
    assert handle.wait(1.0) == 0


def test_spawn_tracked_reports_running_then_the_exit_code_of_a_real_child() -> None:
    handle = acc_docker.spawn_tracked([sys.executable, "-c", "import time; time.sleep(0.5)"])
    assert handle.wait(0.0) is None  # still running: wait never kills it
    assert handle.wait(30.0) == 0


def test_spawn_tracked_reports_127_when_the_command_is_missing() -> None:
    assert acc_docker.spawn_tracked(["acc-no-such-docker-binary"]).wait(0.0) == 127


def test_settlement_evidence_is_only_a_clean_exit_zero() -> None:
    class Fixed:
        def __init__(self, code: int | None) -> None:
            self.code = code

        def wait(self, timeout: float) -> int | None:
            return self.code

    assert acc_docker.disruption_settlement(None, 5.0) == acc_docker.NO_EVIDENCE
    assert acc_docker.disruption_settlement(Fixed(-9), 5.0) == acc_docker.NO_EVIDENCE
    assert acc_docker.disruption_settlement(Fixed(None), 5.0) == acc_docker.STILL_RUNNING
    assert acc_docker.disruption_settlement(Fixed(0), 5.0) == acc_docker.SETTLED
    assert acc_docker.disruption_settlement(Fixed(1), 5.0) == acc_docker.NO_EVIDENCE
    assert acc_docker.disruption_settlement(Fixed(255), 5.0) == acc_docker.NO_EVIDENCE
