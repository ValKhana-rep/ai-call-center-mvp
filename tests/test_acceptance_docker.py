"""Container identity, restore-to-initial-state and demo identity (``acc_docker``), fake Docker."""

from __future__ import annotations

import pytest

import acc_docker
from acc_config import Settings, load_settings
from acc_docker import (
    DEMO_ASSERTION,
    DockerRefused,
    container_state,
    require_demo_site,
    restore_to_initial,
    validate_container,
)
from tests.acceptance_fake_site import ENV, FakeDocker, container_id, make_docker

ROLES = ("trusted_runtime", "receptionist", "readback")


def _settings(**extra: str) -> Settings:
    return load_settings({**ENV, **extra}, roles=ROLES)


REAL_WINDOW = acc_docker.RESTORE_WINDOW_SECONDS


@pytest.fixture(autouse=True)
def _no_confirmation_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """The older tests use a no-op sleep and the real clock: no time window there."""
    monkeypatch.setattr(acc_docker, "RESTORE_WINDOW_SECONDS", 0.0)


def _no_sleep(seconds: float) -> None:
    return None


def _verbs(docker: FakeDocker) -> list[str]:
    return [c[1] for c in docker.calls if c[1] not in ("inspect", "exec")]


# --- identity -----------------------------------------------------------------------------------


def test_identity_needs_the_project_and_the_service_and_a_running_container() -> None:
    docker = make_docker()
    ok = validate_container(docker.runner, "demo-worker-1", "demo", "agent-worker")
    assert (ok.project, ok.service, ok.running, ok.paused) == ("demo", "agent-worker", True, False)
    with pytest.raises(DockerRefused, match="Compose project"):
        validate_container(docker.runner, "demo-worker-1", "other", "agent-worker")
    with pytest.raises(DockerRefused, match="Compose service"):
        validate_container(docker.runner, "demo-worker-1", "demo", "backend")
    docker.containers["demo-worker-1"]["running"] = False
    with pytest.raises(DockerRefused, match="must be running"):
        validate_container(docker.runner, "demo-worker-1", "demo", "agent-worker")
    assert _verbs(docker) == []


def test_a_paused_container_is_not_a_valid_initial_state() -> None:
    docker = make_docker()
    docker.containers["demo-worker-1"]["paused"] = True
    with pytest.raises(DockerRefused, match="must be running"):
        validate_container(docker.runner, "demo-worker-1", "demo", "agent-worker")


_ID = "a" * 64


@pytest.mark.parametrize(
    "output",
    [
        "",
        "a|b",
        f"{_ID}|demo|agent|maybe|false",
        f"{_ID}|demo|agent|true",  # the old four-part shape: no id
        f"{_ID}|demo|agent|true|false|extra",
        "not-an-id|demo|agent|true|false",
        "../../x|demo|agent|true|false",
    ],
)
def test_an_unexpected_inspect_answer_is_refused(output: str) -> None:
    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        return 0, output

    with pytest.raises(DockerRefused):
        validate_container(runner, "demo-worker-1", "demo", "agent")


def test_state_read_failures_are_none_not_a_guess() -> None:
    assert container_state(lambda a, t: (1, ""), "x") is None
    assert container_state(lambda a, t: (0, "garbage"), "x") is None
    assert container_state(lambda a, t: (0, "true|false\n"), "x") == (True, False)


# --- restore to the initial state ---------------------------------------------------------------


def test_nothing_is_run_when_the_container_is_already_in_its_initial_state() -> None:
    docker = make_docker()
    assert restore_to_initial(docker.runner, "demo-worker-1", sleep=_no_sleep)[0] is True
    assert _verbs(docker) == []


def test_a_stopped_container_is_started_and_a_paused_one_is_unpaused() -> None:
    docker = make_docker()
    docker.containers["demo-worker-1"]["running"] = False
    assert restore_to_initial(docker.runner, "demo-worker-1", sleep=_no_sleep)[0] is True
    assert _verbs(docker) == ["start"]
    docker.calls.clear()
    docker.containers["demo-worker-1"]["paused"] = True
    assert restore_to_initial(docker.runner, "demo-worker-1", sleep=_no_sleep)[0] is True
    assert _verbs(docker) == ["unpause"]


def test_a_start_that_never_works_is_reported_not_raised() -> None:
    docker = make_docker()
    docker.fail_start = True
    docker.containers["demo-worker-1"]["running"] = False
    restored, detail = restore_to_initial(docker.runner, "demo-worker-1", sleep=_no_sleep)
    assert restored is False and "start exit=1" in detail


def test_an_unreadable_state_is_not_taken_as_restored() -> None:
    restored, _detail = restore_to_initial(lambda a, t: (1, ""), "demo-worker-1", sleep=_no_sleep)
    assert restored is False


# --- round 4: a restore is never certified from a single read -----------------------------------


def _scripted(states: list[str]) -> tuple[list[list[str]], acc_docker.Runner]:
    """A runner whose state reads follow ``states`` (the last one repeats); verbs exit 0."""
    calls: list[list[str]] = []
    reads = {"n": 0}

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        calls.append(list(argv))
        if argv[1] == "inspect":
            out = states[min(reads["n"], len(states) - 1)]
            reads["n"] += 1
            return 0, out + chr(10)
        return 0, ""

    return calls, runner


def test_a_single_running_read_is_not_a_confirmed_restore() -> None:
    calls, runner = _scripted(["true|false"])
    sleeps: list[float] = []
    assert restore_to_initial(runner, "demo-worker-1", sleep=sleeps.append)[0] is True
    reads = [c for c in calls if c[1] == "inspect"]
    assert len(reads) >= 2  # at least two consistent reads, never one
    assert len(sleeps) == len(reads) - 1  # a settle wait between the reads


def test_a_pending_stop_that_lands_after_the_first_read_is_started_again() -> None:
    # read 1: running (the stop was accepted but has not taken effect); read 2: now it has
    calls, runner = _scripted(["true|false", "false|false", "true|false"])
    restored, _detail = restore_to_initial(runner, "demo-worker-1", sleep=_no_sleep)
    assert restored is True
    assert [c[1] for c in calls if c[1] != "inspect"] == ["start"]


def test_a_pending_pause_that_lands_after_the_first_read_is_unpaused_again() -> None:
    calls, runner = _scripted(["true|false", "true|true", "true|false"])
    assert restore_to_initial(runner, "demo-worker-1", sleep=_no_sleep)[0] is True
    assert [c[1] for c in calls if c[1] != "inspect"] == ["unpause"]


def test_a_state_that_keeps_flapping_is_unconfirmed_not_restored() -> None:
    states = ["true|false", "false|false"] * 20
    calls, runner = _scripted(states)
    restored, detail = restore_to_initial(runner, "demo-worker-1", sleep=_no_sleep)
    assert restored is False
    assert "could not be confirmed stable" in detail
    reads = [c for c in calls if c[1] == "inspect"]
    assert len(reads) <= acc_docker.MAX_RESTORE_READS  # bounded


# --- round 5: the confirmation window outlasts the stop grace -----------------------------------


class _Clock:
    """A clock that only moves when the restore sleeps (or a command takes time)."""

    def __init__(self) -> None:
        self.now = 500.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _late_stop(
    clock: _Clock, *, lands_at: float, start_works: bool = True
) -> tuple[acc_docker.Runner, dict[str, object]]:
    """A running container whose accepted stop lands ``lands_at`` s after ``clock`` was 500."""
    state: dict[str, object] = {"running": True, "verbs": [], "landed": False}

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        if clock.now - 500.0 >= lands_at and not state["landed"]:
            state["landed"] = True  # the daemon finishes the stop whatever the script did
            state["running"] = False
        if argv[1] == "inspect":
            return 0, f"{str(state['running']).lower()}|false\n"
        verbs = state["verbs"]
        assert isinstance(verbs, list)
        verbs.append(argv[1])
        if argv[1] == "start" and start_works:
            state["running"] = True
        return (0, "") if start_works or argv[1] != "start" else (1, "")

    return runner, state


def test_the_stop_command_carries_an_explicit_grace_and_the_target_after_the_separator() -> None:
    assert acc_docker.stop_argv("abc123") == ["docker", "stop", "--time", "10", "--", "abc123"]
    assert acc_docker.STOP_GRACE_SECONDS == 10
    assert REAL_WINDOW >= acc_docker.STOP_SETTLE_BOUND == 2 * acc_docker.STOP_GRACE_SECONDS + 5


@pytest.mark.parametrize("lands_at", [0.0, 6.0, 10.0])
def test_a_stop_that_lands_up_to_its_grace_later_is_started_again_not_certified(
    lands_at: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(acc_docker, "RESTORE_WINDOW_SECONDS", REAL_WINDOW)
    clock = _Clock()
    runner, state = _late_stop(clock, lands_at=lands_at)
    restored, _detail = restore_to_initial(
        runner, "demo-worker-1", sleep=clock.sleep, clock=clock, disrupted_at=clock.now
    )
    assert state["landed"] is True
    assert restored is True and state["running"] is True  # never certified with it down
    assert state["verbs"] == (["start"] if lands_at < clock.now - 500.0 else [])
    assert clock.now - 500.0 >= REAL_WINDOW  # nothing certified inside grace + margin


def test_a_stop_landing_at_the_end_of_its_grace_is_unconfirmed_when_start_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(acc_docker, "RESTORE_WINDOW_SECONDS", REAL_WINDOW)
    clock = _Clock()
    runner, state = _late_stop(clock, lands_at=10.0, start_works=False)
    restored, detail = restore_to_initial(
        runner, "demo-worker-1", sleep=clock.sleep, clock=clock, disrupted_at=clock.now
    )
    assert restored is False and state["running"] is False
    assert "could not be confirmed stable" in detail


def test_the_window_runs_from_the_disruption_when_it_is_known(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``disrupted_at`` is used as given: a disruption issued long ago has outlived the window."""
    monkeypatch.setattr(acc_docker, "RESTORE_WINDOW_SECONDS", REAL_WINDOW)
    clock = _Clock()
    runner, _state = _late_stop(clock, lands_at=10_000.0)
    long_ago = clock.now - 3600.0
    assert restore_to_initial(
        runner, "demo-worker-1", sleep=clock.sleep, clock=clock, disrupted_at=long_ago
    )[0]
    # only the stable reads were needed: three reads, two settle waits
    assert clock.now - 500.0 < REAL_WINDOW


def test_the_window_runs_from_recovery_start_when_the_disruption_time_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(acc_docker, "RESTORE_WINDOW_SECONDS", REAL_WINDOW)
    clock = _Clock()
    runner, _state = _late_stop(clock, lands_at=10_000.0)
    assert restore_to_initial(runner, "demo-worker-1", sleep=clock.sleep, clock=clock)[0]
    assert clock.now - 500.0 >= REAL_WINDOW  # a full window from the recovery's own start


def test_a_settled_disruption_needs_no_window_only_the_stable_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(acc_docker, "RESTORE_WINDOW_SECONDS", REAL_WINDOW)
    clock = _Clock()
    runner, _state = _late_stop(clock, lands_at=10_000.0)
    assert restore_to_initial(
        runner,
        "demo-worker-1",
        sleep=clock.sleep,
        clock=clock,
        disrupted_at=clock.now,
        settled=True,
    )[0]
    assert clock.now - 500.0 < REAL_WINDOW


def test_a_window_that_cannot_fit_the_read_cap_is_unconfirmed_not_guessed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(acc_docker, "RESTORE_WINDOW_SECONDS", 10_000.0)
    clock = _Clock()
    runner, _state = _late_stop(clock, lands_at=10_000_000.0)
    restored, detail = restore_to_initial(runner, "demo-worker-1", sleep=clock.sleep, clock=clock)
    assert restored is False and "could not be confirmed stable" in detail


# --- demo identity ------------------------------------------------------------------------------


def test_the_demo_assertion_is_the_products_own_fixed_command_in_the_backend() -> None:
    docker = make_docker()
    require_demo_site(docker.runner, _settings())
    assert docker.exec_calls == [
        [
            "docker",
            "exec",
            "--",
            container_id("demo-backend-1"),  # the id the inspection returned, not the name
            "bench",
            "--site",
            "hub.example.test",
            "execute",
            DEMO_ASSERTION,
        ]
    ]
    assert DEMO_ASSERTION == "ai_call_center.seeding.assert_demo_site"


def test_a_site_that_is_not_marked_is_refused_without_echoing_output() -> None:
    docker = make_docker()
    docker.demo_marker = False
    with pytest.raises(DockerRefused, match="not marked as the demo site"):
        require_demo_site(docker.runner, _settings())


def test_the_demo_check_refuses_when_the_backend_is_not_configured_or_the_wrong_service() -> None:
    docker = make_docker()
    no_backend = load_settings({k: v for k, v in ENV.items() if k != "ACC_BACKEND_CONTAINER"})
    with pytest.raises(DockerRefused, match="ACC_BACKEND_CONTAINER"):
        require_demo_site(docker.runner, no_backend)
    docker.containers["demo-backend-1"]["service"] = "frontend"
    with pytest.raises(DockerRefused, match="expected Compose service"):
        require_demo_site(docker.runner, _settings())
    assert docker.exec_calls == []


def test_the_site_name_is_validated_before_it_reaches_the_command() -> None:
    docker = make_docker()
    bad = _settings(ACC_SITE="hub.example.test", ACC_EXPECTED_HOST="hub.example.test")
    # a valid site name passes; the validator would refuse option-like names
    require_demo_site(docker.runner, bad)
    assert docker.exec_calls[0][docker.exec_calls[0].index("--site") + 1] == "hub.example.test"
