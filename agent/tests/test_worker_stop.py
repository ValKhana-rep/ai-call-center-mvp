"""The worker's stop, with a real process and a real SIGTERM (P-352, deploy/README.md section 12).

Each case starts the real worker command, read from compose.receptionist.yaml, through the real
entrypoint script (``sh deploy/compose/acc-receptionist-entrypoint.sh <command>``), with
``RECEPTIONIST_SECRETS_DIR`` on an empty directory. Only the number after ``--drain-timeout`` is
replaced by a short one, and case 2 also runs once without the flag. The handoff endpoint is on, as
in production, so the thread job executor is used, on free loopback ports.

Fake: the call (``tests/worker_stop_driver.py``, a small entrypoint that registers a shutdown
callback) and the LiveKit server (a closed loopback port). Real: ``receptionist.agent.main``, the
SDK's CLI and ``start``, the signal handling, the drain, the thread executor and the shutdown
callbacks. The driver is switched on through a ``sitecustomize.py`` that the test writes into a
temporary directory on PYTHONPATH; it does not change the command line.

Waits are on marks, on a log line, or on process exit, each with a limit. There are no fixed sleeps.
Every worker process is killed at the end of its case.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parents[1]
REPO = AGENT_DIR.parent
COMPOSE = REPO / "deploy" / "compose" / "compose.receptionist.yaml"
ENTRYPOINT = REPO / "deploy" / "compose" / "acc-receptionist-entrypoint.sh"
SRC = AGENT_DIR / "src"

SCENARIO_ENV = "WORKER_STOP_SCENARIO"
MARKS_ENV = "WORKER_STOP_MARKS"
# The limit for the shutdown in case 2: the drain, the SDK's 15 s wait for the call's entrypoint,
# the room leave, then the shutdown callbacks (about 17 s; the rest is for a slow machine).
SHUTDOWN_LIMIT_S = 60.0
# The run without the flag must still wait this long after the run with it has shut its call down.
NO_FLAG_EXTRA_S = 5.0
START_LIMIT_S = 60.0
EXIT_LIMIT_S = 60.0
# The drain limit used by the short cases. The real value (780) is replaced only in these cases.
LONG_DRAIN_S = 30
# The call in case 2 needs the drain to run out: a short, real drain limit.
SHORT_DRAIN_S = 2

_COMMAND_RE = re.compile(r"^    command: (\[.*\])$", re.M)
_WORKER_RE = re.compile(r"\n  receptionist:\n(.*?)(?=\n  \S|\Z)", re.S)


def _compose_command() -> list[str]:
    """The ``command:`` list of the worker service, as written in the compose file."""
    service = _WORKER_RE.search(COMPOSE.read_text(encoding="utf-8"))
    assert service, "the receptionist service is not in compose.receptionist.yaml"
    match = _COMMAND_RE.search(service.group(1))
    assert match, "the receptionist service has no `command:` list"
    command: list[str] = json.loads(match.group(1))
    assert "--drain-timeout" in command, "the compose command has no --drain-timeout"
    return command


def _command(drain_s: int | None) -> list[str]:
    """The worker command with its drain limit replaced, or with the flag removed (``None``)."""
    command = _compose_command()
    index = command.index("--drain-timeout")
    if drain_s is None:
        return command[:index] + command[index + 2 :]
    command[index + 1] = str(drain_s)
    return command


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _closed_port() -> int:
    """A loopback port nothing listens on: the LiveKit server is absent."""
    return _free_port()


_SITECUSTOMIZE = (
    "import os\n"
    f"if os.environ.get({SCENARIO_ENV!r}):\n"
    "    from tests.worker_stop_driver import install\n"
    "    install()\n"
)


class Worker:
    """One real worker process, started the way the compose service starts it."""

    def __init__(self, tmp: Path, scenario: str, drain_s: int | None) -> None:
        self.marks_path = tmp / "marks.txt"
        self.log_path = tmp / "worker.log"
        self.marks_path.touch()
        hooks = tmp / "hooks"
        hooks.mkdir()
        (hooks / "sitecustomize.py").write_text(_SITECUSTOMIZE, encoding="utf-8")
        secrets_dir = tmp / "secrets"
        secrets_dir.mkdir()
        # Synthetic values, made at run time: no key-shaped literal is written in this file.
        env = {
            "PATH": os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", "")]),
            "HOME": str(tmp),
            "LANG": "C.UTF-8",
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": os.pathsep.join([str(hooks), str(AGENT_DIR), str(SRC)]),
            "RECEPTIONIST_SECRETS_DIR": str(secrets_dir),
            "HANDOFF_ENDPOINT_ENABLED": "true",
            "HANDOFF_STAFF_ORIGIN": "https://staff.invalid",
            "HANDOFF_ENDPOINT_PORT": str(_free_port()),
            "LIVEKIT_URL": f"ws://127.0.0.1:{_closed_port()}",
            "LIVEKIT_API_KEY": "worker-stop-" + secrets.token_hex(4),
            "LIVEKIT_API_SECRET": secrets.token_hex(24),
            SCENARIO_ENV: scenario,
            MARKS_ENV: str(self.marks_path),
        }
        self._log = self.log_path.open("wb")
        command = ["sh", str(ENTRYPOINT), *_command(drain_s)]
        self.proc = subprocess.Popen(  # noqa: S603 - fixed argv, the real command from compose
            command,
            cwd=tmp,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )
        self.exited_at: float | None = None

    def marks(self) -> dict[str, float]:
        found: dict[str, float] = {}
        for line in self.marks_path.read_text(encoding="utf-8").splitlines():
            stamp, name = line.split(" ", 1)
            found.setdefault(name, float(stamp))
        return found

    def log(self) -> str:
        return self.log_path.read_text(encoding="utf-8", errors="replace")

    def _tail(self) -> str:
        return "\n".join(self.log().splitlines()[-40:])

    def _alive(self) -> bool:
        if self.proc.poll() is None:
            return True
        if self.exited_at is None:
            self.exited_at = time.time()
        return False

    def wait_mark(self, name: str, limit: float) -> float:
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            if name in self.marks():
                return self.marks()[name]
            if not self._alive():
                break
            time.sleep(0.05)
        code = self.proc.poll()
        state = "still running" if code is None else f"exited with code {code}"
        raise AssertionError(
            f"mark {name!r} not seen in {limit} s ({state}); worker log:\n{self._tail()}"
        )

    def wait_log(self, text: str, limit: float) -> None:
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            if text in self.log():
                return
            if not self._alive():
                break
            time.sleep(0.05)
        raise AssertionError(
            f"log line {text!r} not seen in {limit} s; worker log:\n{self._tail()}"
        )

    def signal(self, sig: int) -> float:
        stamp = time.time()
        self.proc.send_signal(sig)
        return stamp

    def wait_exit(self, limit: float) -> int:
        try:
            code = self.proc.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            raise AssertionError(
                f"worker still running {limit} s after the signal:\n{self._tail()}"
            ) from None
        self.exited_at = time.time()
        return code

    def still_running_until(self, when: float) -> bool:
        """True when the worker is still running at the wall-clock time ``when``."""
        while time.time() < when:
            if self.proc.poll() is not None:
                return False
            time.sleep(0.05)
        return self.proc.poll() is None

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=EXIT_LIMIT_S)
        self._log.close()


StartWorker = Callable[[str, str, int | None], Worker]


@pytest.fixture
def start_worker(tmp_path: Path) -> Iterator[StartWorker]:
    started: list[Worker] = []

    def start(name: str, scenario: str, drain_s: int | None) -> Worker:
        home = tmp_path / name
        home.mkdir()
        worker = Worker(home, scenario, drain_s)
        started.append(worker)
        return worker

    yield start
    for worker in started:
        worker.close()


def test_sigterm_during_a_call_lets_it_end_then_runs_its_shutdown(
    start_worker: StartWorker,
) -> None:
    """Case 1: the call ends by itself after a few seconds. The stop waits for it; its shutdown
    callback runs after the call has ended; the process then exits with code 0, not by a kill."""
    worker = start_worker("ends", "ends", LONG_DRAIN_S)
    worker.wait_mark("entry_start", START_LIMIT_S)
    stopped = worker.signal(signal.SIGTERM)
    code = worker.wait_exit(EXIT_LIMIT_S)
    marks = worker.marks()
    # The call ran as a thread of the process that got the signal: the entrypoint script handed its
    # process over (exec), and the thread executor is in use, as in production.
    assert f"entry_pid_{worker.proc.pid}" in marks, marks
    assert code == 0, f"exit code {code}, expected 0 (a kill is negative); log:\n{worker._tail()}"
    assert stopped < marks["entry_end"] < marks["callback"], marks
    assert marks["callback"] < (worker.exited_at or 0.0), marks


def test_the_drain_limit_reaches_the_server_so_the_shutdown_runs(
    start_worker: StartWorker,
) -> None:
    """Case 2: a call that never ends, with the flag ``--drain-timeout 2``. The drain limit runs
    out, the call's shutdown callback runs, and the process exits by itself.

    The proof that the flag is what makes this happen runs side by side: the same call with the
    flag taken out of the command (the SDK default drain is one hour), stopped at the same moment.
    Its shutdown callback must not run while the other one has already shut down, and it is then
    ended hard.
    """
    with_flag = start_worker("flag", "never", SHORT_DRAIN_S)
    without_flag = start_worker("noflag", "never", None)
    with_flag.wait_mark("entry_start", START_LIMIT_S)
    without_flag.wait_mark("entry_start", START_LIMIT_S)
    stopped = with_flag.signal(signal.SIGTERM)
    without_flag.signal(signal.SIGTERM)

    callback = with_flag.wait_mark("callback", SHUTDOWN_LIMIT_S)
    assert callback - stopped >= SHORT_DRAIN_S, "the callback ran before the drain limit"
    code = with_flag.wait_exit(EXIT_LIMIT_S)
    assert code == 0, f"exit code {code}, expected 0; log:\n{with_flag._tail()}"

    assert without_flag.still_running_until(callback + NO_FLAG_EXTRA_S), (
        "without the flag the worker exited inside the window with code "
        f"{without_flag.proc.poll()}; marks: {without_flag.marks()}; log:\n{without_flag._tail()}"
    )
    without_flag.wait_log("draining worker", 1.0)  # it got the stop, and it is still waiting
    assert "callback" not in without_flag.marks(), (
        "without the flag the shutdown ran inside the window"
    )
    without_flag.close()


def test_sigterm_with_no_call_exits_at_once(start_worker: StartWorker) -> None:
    """Case 3: no call. The worker's own exit follows the stop within a few seconds, code 0."""
    worker = start_worker("idle", "idle", LONG_DRAIN_S)
    worker.wait_mark("ready", START_LIMIT_S)
    stopped = worker.signal(signal.SIGTERM)
    code = worker.wait_exit(15.0)
    assert code == 0, f"exit code {code}, expected 0; log:\n{worker._tail()}"
    assert (worker.exited_at or 0.0) - stopped < 10.0


def test_a_second_sigterm_exits_at_once_without_the_shutdown(start_worker: StartWorker) -> None:
    """Case 4: a second stop during a running call ends the process at once, exit code 1, and the
    shutdown callback does not run.

    SDK behaviour we rely on; it is why the README says stop once. The SDK's signal handler exits
    with ``os._exit(1)`` on a second signal once the drain has started (livekit/agents
    cli/cli.py, ``_force_exit``), before any shutdown runs.
    """
    worker = start_worker("twice", "never", LONG_DRAIN_S)
    worker.wait_mark("entry_start", START_LIMIT_S)
    worker.signal(signal.SIGTERM)
    worker.wait_log("draining worker", START_LIMIT_S)
    worker.signal(signal.SIGTERM)
    code = worker.wait_exit(15.0)
    assert code == 1, f"exit code {code}, expected 1; log:\n{worker._tail()}"
    assert "callback" not in worker.marks(), "a second stop must not run the shutdown"
