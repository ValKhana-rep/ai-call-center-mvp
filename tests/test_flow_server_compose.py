"""Static checks of deploy/compose/compose.flow-server.yaml (S1-14).

Which services mount the Flow socket volume.

No Docker or Compose is run. The file is read as text, the way the other deploy tests read
Compose files.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OVERRIDE = REPO_ROOT / "deploy" / "compose" / "compose.flow-server.yaml"
SOCKET_MOUNT = "flow-runtime:/home/frappe/frappe-bench/flow-server"
# The base stack (frappe_docker v4.2.0 compose.yaml) declares this named volume as top-level
# key `sites`.
BASE_SITES_VOLUME = "sites:/home/frappe/frappe-bench/sites"


def _services() -> dict[str, str]:
    """Top-level service name -> its block text (indented under ``services:``)."""
    text = OVERRIDE.read_text(encoding="utf-8")
    block = text.split("\nservices:\n", 1)[1].split("\nvolumes:\n", 1)[0]
    parts = re.split(r"^  ([a-z0-9][a-z0-9_-]*):\s*$", block, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_the_socket_volume_is_mounted_only_by_the_flow_and_app_services() -> None:
    mounted = {name for name, body in _services().items() if SOCKET_MOUNT in body}
    assert mounted == {"flow-server", "backend", "queue-short", "queue-long", "scheduler"}


def test_nginx_websocket_and_configurator_never_see_the_socket_volume() -> None:
    services = _services()
    for name in ("frontend", "websocket", "configurator"):
        assert name not in services or "flow-runtime" not in services[name]


def test_flow_server_runs_the_daemon_in_supervisor_mode() -> None:
    body = _services()["flow-server"]
    assert "FLOW_SERVER_MANAGER: supervisor" in body
    assert "restart: unless-stopped" in body


def test_flow_server_waits_for_the_configurator_and_redis() -> None:
    body = _services()["flow-server"]
    assert re.search(
        r"^    depends_on:\n      configurator:\n"
        r"        condition: service_completed_successfully\n",
        body,
        re.M,
    )
    assert re.search(r"^      redis-queue:\n        condition: service_started\s*$", body, re.M)


def test_flow_server_command_refuses_to_start_before_redis_queue_is_configured() -> None:
    body = _services()["flow-server"]
    assert "command:\n      - bash\n      - -c\n" in body
    assert (
        "grep -q '\"redis_queue\"' "
        "/home/frappe/frappe-bench/sites/common_site_config.json"
    ) in body
    assert "exec bench flow-server serve" in body
    assert "- redis-queue" not in body


def test_flow_server_healthcheck_sends_a_real_request_over_the_socket() -> None:
    body = _services()["flow-server"]
    assert "bench flow-server status | grep -q '^flow server running on '" in body
    assert "test -S" not in body


def test_flow_server_mounts_the_base_sites_volume_by_its_upstream_name() -> None:
    assert BASE_SITES_VOLUME in _services()["flow-server"]


def test_the_socket_volume_is_declared_and_no_port_is_published() -> None:
    text = OVERRIDE.read_text(encoding="utf-8")
    assert re.search(r"^volumes:\n  flow-runtime:\s*$", text, flags=re.MULTILINE)
    assert "ports:" not in text
