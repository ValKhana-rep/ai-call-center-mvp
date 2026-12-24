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


# --- the worker's connect retries (P-426) -------------------------------------------------------
# WORKER_MAX_RETRY is derived from three limits: the connect timeout, the longest call and the
# finalize window. The SDK pauses min(2 n, 10) s before each retry and gives up after max_retry
# tries (livekit-agents 1.8.12, worker.py _connection_task; agent/tests checks that formula).

AGENT_PY = ROOT / "agent" / "src" / "receptionist" / "agent.py"
DERIVE_AGAIN = "derive WORKER_MAX_RETRY again (agent.py) from the three limits"


def _int_const(path: Path, name: str) -> int:
    match = re.search(rf"^{name}: Final = (\d[\d_]*)\b", _text(path), re.M)
    assert match, f"{name} not found in {path.name}"
    return _int_literal(match.group(1))


def _contract_ms(name: str) -> int:
    match = re.search(rf'"{name}": (\d[\d_]*)', _text(CALL_CONTRACT))
    assert match, f"{name} not found in call_contract.py"
    return _int_literal(match.group(1))


def _global_max_call_s() -> int:
    return _int_const(GUEST_CONTRACT, "GLOBAL_MAX_CALL_S")


def _finalize_window_s() -> int:
    return _contract_ms("finalize_window_ms") // 1000


def _sdk_pauses_s(tries: int) -> int:
    """Seconds the SDK pauses over ``tries`` tries: min(2 n, 10) before the try n + 1."""
    return sum(min(2 * n, 10) for n in range(tries))


def test_the_server_is_given_the_retry_limit_constant() -> None:
    assert "server = AgentServer(max_retry=WORKER_MAX_RETRY)" in _text(AGENT_PY)


def test_the_pauses_cover_connect_the_longest_call_and_the_finalize_window() -> None:
    tries = _int_const(AGENT_PY, "WORKER_MAX_RETRY")
    needed = _connect_timeout_s() + _global_max_call_s() + _finalize_window_s()
    assert _sdk_pauses_s(tries) >= needed, (
        f"{tries} tries pause {_sdk_pauses_s(tries)} s, below connect {_connect_timeout_s()} s "
        f"+ longest call {_global_max_call_s()} s + finalize window {_finalize_window_s()} s "
        f"= {needed} s: {DERIVE_AGAIN}"
    )


def test_the_longest_call_limit_is_the_global_one() -> None:
    assert _contract_ms("max_call_ms") == _global_max_call_s() * 1000


def test_the_three_limits_are_the_ones_the_retry_limit_was_derived_from() -> None:
    limits = (_connect_timeout_s(), _global_max_call_s(), _finalize_window_s())
    assert limits == (130, 900, 600), f"the limits are {limits}: {DERIVE_AGAIN}"
