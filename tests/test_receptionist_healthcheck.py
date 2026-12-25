"""The voice worker's container healthcheck (P-436, deploy/README.md section 12).

The script asks the worker's own health endpoint first, also when the handoff endpoint is off.
The endpoint answers 200 while LiveKit is connected and 503 otherwise. Each probe is limited to
2 s, also for a server that accepts a connection and sends nothing, and no proxy variable is
followed.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "compose" / "acc-receptionist-healthcheck.sh"
DEFAULT_HEALTH_PORT = "8081"
SH = shutil.which("sh") or "/bin/sh"


class _Health(BaseHTTPRequestHandler):
    status = 200

    def do_GET(self) -> None:  # http.server naming
        body = b"OK" if self.server.status == 200 else b"not connected to livekit"  # type: ignore[attr-defined]
        self.send_response(self.server.status)  # type: ignore[attr-defined]
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def health_server() -> Iterator[Callable[[int], int]]:
    """Start a health endpoint with the given status; returns (port, set_status)."""
    servers: list[HTTPServer] = []

    def start(status: int) -> int:
        server = HTTPServer(("127.0.0.1", 0), _Health)
        server.status = status  # type: ignore[attr-defined]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return int(server.server_address[1])

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture
def silent_server() -> Iterator[int]:
    """A TCP server that accepts a connection and sends nothing until it is closed."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    held: list[socket.socket] = []
    stop = threading.Event()

    def accept_forever() -> None:
        listener.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except OSError:
                continue
            held.append(conn)

    thread = threading.Thread(target=accept_forever, daemon=True)
    thread.start()
    yield int(listener.getsockname()[1])
    stop.set()
    thread.join(timeout=2)
    for conn in held:
        conn.close()
    listener.close()


@pytest.fixture
def listener() -> Iterator[int]:
    """A TCP listener that accepts; returns its port."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    yield int(sock.getsockname()[1])
    sock.close()


def _run(
    tmp_path: Path,
    health_port: int,
    *,
    endpoint: bool,
    handoff_port: int = 0,
    env_extra: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], float]:
    """Run the real script, with only its health port changed to the local test server."""
    text = SCRIPT.read_text(encoding="utf-8")
    patched, count = re.subn(
        r"^health_port=\S+$", f"health_port={health_port}", text, flags=re.MULTILINE
    )
    assert count == 1, "the script must name its health port in one line: health_port=..."
    script = tmp_path / "healthcheck.sh"
    script.write_text(patched, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    python = bin_dir / "python"
    if not python.exists():
        python.symlink_to(sys.executable)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "HANDOFF_ENDPOINT_ENABLED": "true" if endpoint else "false",
        "HANDOFF_ENDPOINT_HOST": "127.0.0.1",
        "HANDOFF_ENDPOINT_PORT": str(handoff_port),
    }
    env.update(env_extra or {})
    started = time.monotonic()
    result = subprocess.run(  # noqa: S603 - fixed argv: the repository's own script under sh
        [SH, str(script)], env=env, capture_output=True, text=True, timeout=20, check=False
    )
    return result, time.monotonic() - started


def test_script_names_the_default_worker_health_port() -> None:
    assert f"health_port={DEFAULT_HEALTH_PORT}" in SCRIPT.read_text(encoding="utf-8")


def test_endpoint_off_and_health_200_is_healthy(
    tmp_path: Path, health_server: Callable[[int], int]
) -> None:
    result, _ = _run(tmp_path, health_server(200), endpoint=False)
    assert result.returncode == 0, result.stdout + result.stderr


def test_endpoint_off_still_asks_the_health_endpoint(
    tmp_path: Path, health_server: Callable[[int], int]
) -> None:
    result, _ = _run(tmp_path, health_server(503), endpoint=False)
    assert result.returncode != 0, (
        "a 503 from the worker must be unhealthy even with the endpoint off"
    )


def test_nothing_listening_on_the_health_port_is_unhealthy(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, _free_port(), endpoint=False)
    assert result.returncode != 0


def test_a_silent_health_server_is_unhealthy_within_the_limit(
    tmp_path: Path, silent_server: int
) -> None:
    result, elapsed = _run(tmp_path, silent_server, endpoint=False)
    assert result.returncode != 0
    assert elapsed < 4.5, f"the probe must stop at 2 s, took {elapsed:.2f} s"


def test_endpoint_on_needs_both_the_health_endpoint_and_the_listener(
    tmp_path: Path, health_server: Callable[[int], int], listener: int
) -> None:
    ok, _ = _run(tmp_path, health_server(200), endpoint=True, handoff_port=listener)
    assert ok.returncode == 0, ok.stdout + ok.stderr


def test_endpoint_on_with_no_listener_is_unhealthy(
    tmp_path: Path, health_server: Callable[[int], int]
) -> None:
    result, _ = _run(tmp_path, health_server(200), endpoint=True, handoff_port=_free_port())
    assert result.returncode != 0


def test_endpoint_on_with_health_503_is_unhealthy(
    tmp_path: Path, health_server: Callable[[int], int], listener: int
) -> None:
    result, _ = _run(tmp_path, health_server(503), endpoint=True, handoff_port=listener)
    assert result.returncode != 0


def test_no_proxy_variable_is_followed(tmp_path: Path, health_server: Callable[[int], int]) -> None:
    dead_proxy = f"http://127.0.0.1:{_free_port()}"
    env_extra = {"HTTP_PROXY": dead_proxy, "http_proxy": dead_proxy, "ALL_PROXY": dead_proxy}
    result, _ = _run(tmp_path, health_server(200), endpoint=False, env_extra=env_extra)
    assert result.returncode == 0, result.stdout + result.stderr


def test_output_is_short_and_names_no_address(
    tmp_path: Path, health_server: Callable[[int], int]
) -> None:
    port = health_server(503)
    result, _ = _run(tmp_path, port, endpoint=False)
    text = result.stdout + result.stderr
    assert len(text) < 200
    assert str(port) not in text and "127.0.0.1" not in text


def test_the_script_is_posix_sh_and_passes_a_syntax_check() -> None:
    if shutil.which("sh") is None:
        pytest.skip("no sh on this machine")
    subprocess.run([SH, "-n", str(SCRIPT)], check=True)  # noqa: S603 - fixed argv


def test_endpoint_on_without_a_listener_prints_one_short_line_and_no_traceback(
    tmp_path: Path, health_server: Callable[[int], int]
) -> None:
    result, _ = _run(tmp_path, health_server(200), endpoint=True, handoff_port=_free_port())
    text = result.stdout + result.stderr
    assert result.returncode != 0
    assert "Traceback" not in text, text
    assert len(text) < 200, text
