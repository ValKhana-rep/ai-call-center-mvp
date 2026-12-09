"""Docker helpers shared by the acceptance scripts: container identity, restore, demo identity.

Commands run without a shell and the runner is injected, so tests need no Docker. Every container
name is validated and follows ``--`` on every command.

Container identity (:func:`validate_container`): a container is accepted only when
``docker inspect``
shows BOTH the expected Compose project (``com.docker.compose.project``) AND the expected Compose
service (``com.docker.compose.service``), and it is running and not paused right now. That state is
the *initial state*: a disruption is restored only to it (:func:`restore_to_initial`), and the
restore looks at the container's state first, so a disruption that never took hold is not "restored"
with a command that would fail.

The container ID the inspection returns is what every later command targets (stop, pause, start,
unpause, state reads, ``exec``), never the mutable name: a name can be re-pointed at another
container between the check and the command, an ID cannot.

Demo identity (:func:`require_demo_site`): before a script sends any credential or writes anything,
the site must prove it is the demo site. The product already defines that check for ``reset_demo``:
``ai_call_center.seeding.assert_demo_site`` refuses unless the site config carries
``ai_call_center_site_marker = "demo"`` AND lists the site's own name in
``ai_call_center_reset_allowed_sites`` (``seeding.py``). It reads two config keys and writes
nothing.
Site config is not readable through the API, so the script runs that assertion through ``bench
execute`` in the backend container (the same path ``docs/08`` uses for ``reset_demo``), a fixed argv
with the site name validated. It never reads the whole site configuration.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Protocol

from acc_config import DOCKER_NAME_RE, Settings, validate_docker_name

PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
COMMAND_TIMEOUT = 120.0
DEMO_ASSERTION = "ai_call_center.seeding.assert_demo_site"
# The only methods :func:`bench_read` runs. All are reads. The listing is ``frappe.get_list``, which
# never saves user settings (``frappe.client.get_list`` does, via ``reportview.validate_args``).
BENCH_LIST_METHOD = "frappe.get_list"
BENCH_READ_METHODS = ("frappe.client.get", "frappe.client.get_single_value", BENCH_LIST_METHOD)
# The one listing :func:`bench_read` runs, with exactly these arguments: the identifiers of the
# newest AI Sessions. The same query is sent over HTTP (``/api/v2/document/AI%20Session``) to
# compare the two answers.
BINDING_LIST_KWARGS: Mapping[str, Any] = MappingProxyType(
    {
        "doctype": "AI Session",
        "fields": ("name", "creation"),
        "order_by": "creation desc, name desc",
        "limit_page_length": 5,
    }
)
RESTORE_ATTEMPTS = 3
# A stop or pause that Docker accepted can take effect AFTER the script was interrupted. Every
# ``docker stop`` the scripts issue carries this explicit, fixed grace (:func:`stop_argv`). Moby's
# stop can take up to that grace, then up to another ~10 s waiting for the process to die after
# SIGKILL, before a direct kill (``daemon/stop.go``, ``daemon/kill.go``): the bound on a stop
# settling is therefore twice the grace plus a margin, :data:`STOP_SETTLE_BOUND`.
STOP_GRACE_SECONDS = 10
STOP_SETTLE_BOUND = 2 * STOP_GRACE_SECONDS + 5
# The evidence that a disruption settled is the exit of the ``docker stop`` / ``docker pause`` CLI
# the script ran as a tracked child (:func:`spawn_tracked`): the CLI returns only after the daemon
# has finished. Without that evidence (no handle, or a CLI child that was itself killed) the
# restore is certified only after ``STABLE_READS`` consecutive consistent reads, one settle interval
# apart, the last of them at least ``RESTORE_WINDOW_SECONDS`` (= :data:`STOP_SETTLE_BOUND`) after
# the disruption was issued, or after recovery started when that time is unknown. The whole wait
# is bounded by :data:`MAX_RESTORE_READS`.
RESTORE_WINDOW_SECONDS = float(STOP_SETTLE_BOUND)
STABLE_READS = 3
SETTLE_SECONDS = 4.0
MAX_RESTORE_READS = 16
CONTAINER_ID_RE = re.compile(r"^[0-9a-f]{12,64}$")

Runner = Callable[[list[str], float], tuple[int, str]]
Sleep = Callable[[float], None]
Clock = Callable[[], float]

# What recovery learned about the disruption command: it exited 0 (the daemon finished), it is still
# running, or there is no evidence (no handle, or the CLI child was killed by a signal or exited
# nonzero, which can be a dropped connection while the daemon carries on with the stop).
SETTLED = "settled"
STILL_RUNNING = "still running"
NO_EVIDENCE = "no evidence"


class CommandHandle(Protocol):
    """A running disruption command: ``wait`` returns its exit code, or ``None`` while it runs."""

    def wait(self, timeout: float) -> int | None: ...


Spawner = Callable[[list[str]], CommandHandle]


class DockerRefused(RuntimeError):
    """A step was refused: bad target, wrong project/service, not running, or not demo."""


@dataclass(frozen=True)
class ContainerIdentity:
    """A validated container and the state it was in before any disruption.

    ``container_id`` is what the inspection returned; commands target it, not ``name``.
    """

    name: str
    container_id: str
    project: str
    service: str
    running: bool
    paused: bool


def default_runner(argv: list[str], timeout: float) -> tuple[int, str]:
    """Run one command without a shell: (exit code, stdout). 124 on timeout, 127 if missing."""
    try:
        completed = subprocess.run(  # noqa: S603 - argv list, no shell
            argv, check=False, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        return 124, ""
    except FileNotFoundError:
        return 127, ""
    return completed.returncode, completed.stdout


class _ProcessHandle:
    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self._proc = proc

    def wait(self, timeout: float) -> int | None:
        try:
            return self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None


class _Finished:
    def __init__(self, code: int) -> None:
        self._code = code

    def wait(self, timeout: float) -> int | None:
        return self._code


def spawn_tracked(argv: list[str]) -> CommandHandle:
    """Start a disruption command as a tracked child in its OWN session, without a shell.

    The new session (a new process group on Windows) means a terminal SIGINT, SIGHUP or SIGTERM
    aimed at the script does not reach the ``docker`` CLI, so the stop keeps running and its exit
    can still be waited for. 127 (never started) if ``docker`` is missing.
    """
    try:
        if sys.platform == "win32":
            proc = subprocess.Popen(  # noqa: S603 - argv list, no shell
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            )
        else:
            proc = subprocess.Popen(  # noqa: S603 - argv list, no shell
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    except FileNotFoundError:
        return _Finished(127)
    return _ProcessHandle(proc)


def disruption_settlement(handle: CommandHandle | None, remaining: float) -> str:
    """Whether the disruption command is known to have settled, waiting up to ``remaining`` s.

    Never kills the command. Only a clean exit 0 is evidence (``SETTLED``): the CLI returns 0 only
    after the daemon finished the stop. Any other exit says nothing about the daemon: a negative
    code is a signal (the CLI died), and a nonzero code can be the connection dropping after the
    daemon accepted the request, which Moby carries on with anyway. Both are ``NO_EVIDENCE``, the
    same as having no handle, so the window backstop applies.
    """
    if handle is None:
        return NO_EVIDENCE
    code = handle.wait(max(0.0, remaining))
    if code is None:
        return STILL_RUNNING
    return SETTLED if code == 0 else NO_EVIDENCE


def _label(key: str) -> str:
    return '{{ index .Config.Labels "' + key + '" }}'


def identity_argv(name: str) -> list[str]:
    """``id|project|service|running|paused`` for one container, name after ``--``."""
    fmt = "|".join(
        [
            "{{.Id}}",
            _label(PROJECT_LABEL),
            _label(SERVICE_LABEL),
            "{{.State.Running}}",
            "{{.State.Paused}}",
        ]
    )
    return ["docker", "inspect", "--type", "container", "--format", fmt, "--", name]


def stop_argv(target: str) -> list[str]:
    """``docker stop`` with the fixed grace of :data:`STOP_GRACE_SECONDS`, target after ``--``.

    The grace is explicit (never Docker's default) so the restore's confirmation window is
    provably longer than the time an accepted stop can still take to land.
    """
    return ["docker", "stop", "--time", str(STOP_GRACE_SECONDS), "--", target]


def state_argv(target: str) -> list[str]:
    fmt = "{{.State.Running}}|{{.State.Paused}}"
    return ["docker", "inspect", "--type", "container", "--format", fmt, "--", target]


def _flag(text: str) -> bool | None:
    return {"true": True, "false": False}.get(text)


def container_state(runner: Runner, target: str) -> tuple[bool, bool] | None:
    """``(running, paused)`` from ``docker inspect``, or ``None`` if it cannot be read."""
    code, out = runner(state_argv(target), COMMAND_TIMEOUT)
    parts = out.strip().split("|")
    if code != 0 or len(parts) != 2:
        return None
    running, paused = _flag(parts[0]), _flag(parts[1])
    if running is None or paused is None:
        return None
    return running, paused


def validate_container(
    runner: Runner, name: str, project: str | None, service: str | None
) -> ContainerIdentity:
    """Refuse a container that is not the expected service in the demo project, running now."""
    if not project:
        raise DockerRefused("ACC_COMPOSE_PROJECT is required for any disruptive step")
    if not service:
        raise DockerRefused("the expected Compose service name is not configured for this target")
    if not DOCKER_NAME_RE.match(name):
        raise DockerRefused("container name is not a valid Docker name")
    validate_docker_name(project, "ACC_COMPOSE_PROJECT")
    validate_docker_name(service, "the Compose service name")
    code, out = runner(identity_argv(name), COMMAND_TIMEOUT)
    if code != 0:
        raise DockerRefused(f"container could not be inspected (exit={code})")
    parts = out.strip().split("|")
    if len(parts) != 5:
        raise DockerRefused("container inspect answered in an unexpected shape")
    container_id = parts[0]
    found_project, found_service = parts[1], parts[2]
    running, paused = _flag(parts[3]), _flag(parts[4])
    if not CONTAINER_ID_RE.match(container_id):
        raise DockerRefused("container inspect did not return a container id")
    if found_project != project:
        raise DockerRefused("container does not belong to the demo Compose project")
    if found_service != service:
        raise DockerRefused("container is not the expected Compose service")
    if running is None or paused is None:
        raise DockerRefused("container state could not be read")
    if not running or paused:
        raise DockerRefused("container must be running (and not paused) before a disruption")
    return ContainerIdentity(name, container_id, found_project, found_service, running, paused)


def restore_to_initial(
    runner: Runner,
    target: str,
    *,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
    disrupted_at: float | None = None,
    settled: bool = False,
    settle: float | None = None,
    stable_reads: int | None = None,
) -> tuple[bool, str]:
    """Bring a container back to its initial state (running, not paused) and confirm it STAYS
    there. Never raises on a docker failure; returns ``(restored, detail)``. ``target`` is the
    container ID from the identity check.

    The state is read first on every round, so nothing is run when the container is already
    restored and only the needed verb is run otherwise: ``start`` when it is not running,
    ``unpause`` when it is paused (both idempotent). One read is never enough: a disruption that
    Docker accepted before an interrupt can still be pending, so the restore is certified only
    after ``stable_reads`` consecutive reads of the initial state, ``settle`` seconds apart, AND
    (unless ``settled``: the disruption command exited 0, so nothing is pending) only once
    :data:`RESTORE_WINDOW_SECONDS` (:data:`STOP_SETTLE_BOUND`) have passed since the disruption verb
    was issued (``disrupted_at``, a ``clock`` reading), or since this recovery started when that is
    unknown: a stop Docker accepted before an interrupt can still land inside Moby's bound, so
    reads inside that window prove nothing. A read that shows the container down again
    resets the count and runs the verb again. Past :data:`RESTORE_ATTEMPTS` verbs or
    :data:`MAX_RESTORE_READS` reads the state is reported unconfirmed (``False``), never guessed.
    """
    settle = SETTLE_SECONDS if settle is None else settle
    stable_reads = STABLE_READS if stable_reads is None else stable_reads
    started = clock()
    quiet_from = disrupted_at if disrupted_at is not None else started
    certify_after = started if settled else quiet_from + RESTORE_WINDOW_SECONDS
    last = "no restore needed"
    verbs = 0
    stable = 0
    for _ in range(MAX_RESTORE_READS):
        state = container_state(runner, target)
        if state == (True, False):
            stable += 1
            if stable >= stable_reads and clock() >= certify_after:
                return True, last
            sleep(settle)
            continue
        if stable:
            last = "the container went down again while its state was being confirmed"
        stable = 0
        if verbs >= RESTORE_ATTEMPTS:
            break
        verbs += 1
        verb = "start" if state is None or not state[0] else "unpause"
        code, _out = runner(["docker", verb, "--", target], COMMAND_TIMEOUT)
        last = f"{verb} exit={code}"
        sleep(settle)
    return False, f"{last}; the restored state could not be confirmed stable"


def backend_target(runner: Runner, settings: Settings) -> tuple[str, str]:
    """``(container_id, site)`` of the validated, running backend service in the demo project."""
    if not settings.backend_container:
        raise DockerRefused("ACC_BACKEND_CONTAINER is required to run bench in the backend")
    # ``bench --site all`` runs on every site (frappe/utils/bench_helper.py): one site only.
    if settings.site.lower() == "all" or not DOCKER_NAME_RE.fullmatch(settings.site):
        raise DockerRefused("ACC_SITE must name one concrete site")
    identity = validate_container(
        runner, settings.backend_container, settings.compose_project, settings.backend_service
    )
    return identity.container_id, settings.site


def _bench_argv(container_id: str, site: str, method: str) -> list[str]:
    return ["docker", "exec", "--", container_id, "bench", "--site", site, "execute", method]


def _jsonable(kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """A plain dict with tuples as lists (what ``json`` writes), to compare and to dump."""
    return {k: list(v) if isinstance(v, tuple) else v for k, v in kwargs.items()}


def bench_read(
    runner: Runner, container_id: str, site: str, method: str, kwargs: Mapping[str, Any]
) -> str:
    """Run one allowlisted read with ``bench execute`` and return its stdout.

    Frappe evaluates ``--kwargs`` as Python, so it is only ever ``json.dumps`` of a string-to-string
    mapping (string literals in both languages), or of the one fixed listing mapping (strings, a
    list of strings and an int: literals in both languages). Fixed argv, no shell, site config
    never read.
    """
    if method not in BENCH_READ_METHODS:
        raise DockerRefused("bench read method is not allowlisted")
    if method == BENCH_LIST_METHOD:
        if _jsonable(kwargs) != _jsonable(BINDING_LIST_KWARGS):
            raise DockerRefused("bench listing arguments are not the fixed ones")
    elif not all(isinstance(value, str) for value in kwargs.values()):
        raise DockerRefused("bench read arguments must be strings")
    # Dispatch the validated canonical value, never the caller's (5.0 == 5 would pass the check).
    payload = _jsonable(BINDING_LIST_KWARGS) if method == BENCH_LIST_METHOD else _jsonable(kwargs)
    argv = [*_bench_argv(container_id, site, method), "--kwargs", json.dumps(payload)]
    code, out = runner(argv, COMMAND_TIMEOUT)
    if code != 0:
        raise DockerRefused(f"bench execute {method} failed (exit={code})")
    return out


def require_demo_site(runner: Runner, settings: Settings) -> tuple[str, str]:
    """Refuse unless the site's own config marks it as the allowlisted demo site.

    Runs before any credential is sent or any record is written. The backend container must be the
    ``backend`` service in the demo Compose project and running. The command is fixed and writes
    nothing; its output is never recorded. Returns the ``(container_id, site)`` it checked.
    """
    if not settings.backend_container:
        raise DockerRefused("ACC_BACKEND_CONTAINER is required to check the demo site marker")
    container_id, site = backend_target(runner, settings)
    code, _out = runner(_bench_argv(container_id, site, DEMO_ASSERTION), COMMAND_TIMEOUT)
    if code != 0:
        raise DockerRefused(
            "the site is not marked as the demo site: seeding.assert_demo_site refused "
            f"(exit={code}); expected ai_call_center_site_marker=demo and the site name in "
            "ai_call_center_reset_allowed_sites"
        )
    return container_id, site
