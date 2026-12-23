"""Static checks of the voice worker's stop limits (P-352, deploy/README.md section 12).

A stop sends SIGTERM to the worker (PID 1 of its container). The worker drains: it lets a running
call finish, and only when the drain runs out does it end the call. Two numbers decide this: the
drain limit (``--drain-timeout`` in the compose command) and the container's ``stop_grace_period``.
Every bound below is read from the files, none is copied here. The files are read as text and
matched with regular expressions, because the project has no YAML library. Nothing runs Docker.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ROOT / "deploy" / "compose" / "compose.receptionist.yaml"
CONTAINERFILE = ROOT / "deploy" / "compose" / "Containerfile.receptionist"
ENTRYPOINT = ROOT / "deploy" / "compose" / "acc-receptionist-entrypoint.sh"
CALL_CONTRACT = ROOT / "agent" / "src" / "receptionist" / "call_contract.py"
GUEST_CONTRACT = ROOT / "agent" / "src" / "receptionist" / "guest_contract.py"

# Seconds the drain must allow beyond a whole guest call: the normal end writes of the call.
DRAIN_MARGIN_S = 50
# Seconds the grace period must allow beyond the drain: the SDK's entrypoint wait (15 s), the room
# leave and the shutdown callbacks, when the drain runs out.
GRACE_MARGIN_S = 120


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _int_literal(raw: str) -> int:
    return int(raw.replace("_", ""))


def _connect_timeout_s() -> int:
    match = re.search(r'"connect_timeout_ms": (\d[\d_]*),', _text(CALL_CONTRACT))
    assert match, "connect_timeout_ms not found in call_contract.py"
    return _int_literal(match.group(1)) // 1000


def _longest_guest_call_s() -> int:
    pattern = r"^ADMISSION_MAX_CALL_S_MAX: Final = (\d[\d_]*)$"
    match = re.search(pattern, _text(GUEST_CONTRACT), re.M)
    assert match, "ADMISSION_MAX_CALL_S_MAX not found in guest_contract.py"
    return _int_literal(match.group(1))


def _worker_block() -> str:
    """The text of the ``receptionist:`` service in the worker compose file."""
    text = _text(COMPOSE)
    assert "\n  receptionist:\n" in text, "receptionist service not found"
    tail = text.split("\n  receptionist:\n", 1)[1]
    return re.split(r"\n  \S", tail, maxsplit=1)[0]


def _compose_command() -> list[str]:
    match = re.search(r"^    command: (\[.*\])$", _worker_block(), re.M)
    assert match, "the receptionist service has no `command:` list"
    command = json.loads(match.group(1))
    assert isinstance(command, list) and all(isinstance(item, str) for item in command)
    return command


def _drain_timeout_s() -> int:
    command = _compose_command()
    assert "--drain-timeout" in command, "the compose command has no --drain-timeout"
    index = command.index("--drain-timeout")
    assert index + 1 < len(command), "--drain-timeout has no value"
    return _int_literal(command[index + 1])


def _grace_period_s() -> int:
    match = re.search(r"^    stop_grace_period: (\d+)s$", _worker_block(), re.M)
    assert match, "the receptionist service has no stop_grace_period in whole seconds"
    return int(match.group(1))


def _containerfile_cmd() -> list[str]:
    matches = re.findall(r"^CMD (\[.*\])$", _text(CONTAINERFILE), re.M)
    assert len(matches) == 1, "the Containerfile must have exactly one CMD in exec form"
    cmd = json.loads(matches[0])
    assert isinstance(cmd, list) and all(isinstance(item, str) for item in cmd)
    return cmd


def test_drain_covers_connect_and_the_longest_guest_call() -> None:
    needed = _connect_timeout_s() + _longest_guest_call_s() + DRAIN_MARGIN_S
    assert _drain_timeout_s() >= needed, (
        f"--drain-timeout {_drain_timeout_s()} s is below connect {_connect_timeout_s()} s + "
        f"longest guest call {_longest_guest_call_s()} s + {DRAIN_MARGIN_S} s = {needed} s"
    )


def test_grace_period_covers_the_drain_and_the_shutdown() -> None:
    needed = _drain_timeout_s() + GRACE_MARGIN_S
    assert _grace_period_s() >= needed, (
        f"stop_grace_period {_grace_period_s()} s is below --drain-timeout "
        f"{_drain_timeout_s()} s + {GRACE_MARGIN_S} s = {needed} s"
    )


def test_drain_is_shorter_than_grace() -> None:
    assert _drain_timeout_s() < _grace_period_s()


def test_compose_command_is_the_image_cmd_plus_the_drain_flag() -> None:
    command = _compose_command()
    index = command.index("--drain-timeout")
    without_flag = command[:index] + command[index + 2 :]
    assert without_flag == _containerfile_cmd(), (
        "the compose command, without --drain-timeout N, must equal the Containerfile CMD"
    )


def test_entrypoint_still_execs_the_command() -> None:
    lines = [line for line in _text(ENTRYPOINT).splitlines() if line.strip()]
    assert lines[-1] == 'exec "$@"', 'the entrypoint must end in exec "$@" to keep PID 1'


def test_nothing_replaces_the_entrypoint_or_the_stop_signal() -> None:
    compose = _text(COMPOSE)
    containerfile = _text(CONTAINERFILE)
    worker = _worker_block()
    for key in ("init:", "stop_signal:", "entrypoint:"):
        assert key not in worker, f"the receptionist service must not set {key}"
    assert "--init" not in compose
    assert not re.search(r"^STOPSIGNAL\b", containerfile, re.M), "no STOPSIGNAL in Containerfile"
    entrypoints = re.findall(r"^ENTRYPOINT (.*)$", containerfile, re.M)
    assert entrypoints == ['["/usr/local/bin/acc-receptionist-entrypoint.sh"]']
