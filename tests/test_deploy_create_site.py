"""Static tests for deploy/create-site.sh.

Covers the compose project parameter and the Flow preflight (S1-14, section 12).

create-site.sh has no test hook, so these read the script. The realtime ordering tests stay in
test_deploy_realtime.py.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CREATE_SITE = REPO_ROOT / "deploy" / "create-site.sh"
TEXT = CREATE_SITE.read_text(encoding="utf-8")


def test_no_literal_frappe_project_remains() -> None:
    assert not re.search(r"-p\s+frappe\b", TEXT)
    assert 'docker compose -p "${COMPOSE_PROJECT}"' in TEXT


def test_compose_project_defaults_to_frappe_and_is_validated() -> None:
    assert 'COMPOSE_PROJECT="${COMPOSE_PROJECT:-frappe}"' in TEXT
    assert "^[a-z0-9][a-z0-9_-]*$" in TEXT
    assert "COMPOSE_PROJECT must match" in TEXT
    validation = TEXT.index('if ! [[ "${COMPOSE_PROJECT}" =~')
    assert validation < TEXT.index("FRAPPE_COMPOSE=(")


def test_preflight_requires_a_running_backend_in_the_named_project() -> None:
    assert '"${FRAPPE_COMPOSE[@]}" ps -q backend)"' in TEXT
    assert "no running backend in compose project ${COMPOSE_PROJECT}; set COMPOSE_PROJECT" in TEXT
    assert TEXT.index("ps -q backend") < TEXT.index("common_site_config.json must not pre-answer")


def test_a_local_running_daemon_is_refused_with_a_pointer_to_the_cutover() -> None:
    assert (
        "a local Flow daemon is running; run deploy/flow-cutover.sh "
        "(deploy/README.md section 12) instead"
    ) in TEXT
    assert "bench flow-server status" in TEXT
    assert '[[ "${flow_status_out}" == "flow server running on "* ]]' in TEXT


def test_a_backend_without_the_flow_runtime_mount_is_refused() -> None:
    assert '"${COMPOSE_PROJECT}_flow-runtime"' in TEXT
    assert "recreate the app services with compose.flow-server.yaml first" in TEXT


def test_flow_settings_are_written_only_when_they_differ() -> None:
    assert (
        'if [ "${flow_manager}" != supervisor ]; then '
        "backend bench set-config -g flow_server_manager supervisor; fi"
    ) in TEXT
    assert (
        'if [ "${flow_url}" != "http://backend:8000" ]; then '
        "backend bench set-config -g flow_server_url http://backend:8000; fi"
    ) in TEXT


def test_flow_server_starts_after_the_settings_and_before_the_migrate() -> None:
    refusal = TEXT.index("a local Flow daemon is running")
    manager_write = TEXT.index("backend bench set-config -g flow_server_manager supervisor")
    start = TEXT.index('"${FRAPPE_COMPOSE[@]}" up -d --wait flow-server')
    migrate = TEXT.index('backend bench --site "${SITE_NAME}" migrate')
    assert refusal < manager_write < start < migrate


def test_no_unconditional_flow_write_remains() -> None:
    # The old script set both keys on every run, with no preflight.
    # Each write now sits behind a comparison.
    lines = [line for line in TEXT.splitlines() if "set-config -g flow_server" in line]
    assert lines, "the settings are still written when they differ"
    assert all(line.strip().startswith("if ") for line in lines), lines


# ---- behavioural: the Flow block of create-site.sh, run on its own against stubs
# (POSIX only; CI runs it on Linux)

FLOW_BLOCK_STUB = r"""set -euo pipefail
LOG="$1"; COMMON="$2"
COMPOSE_PROJECT=acc-demo
docker() { echo "docker $*" >> "$LOG"; echo acc-demo_flow-runtime; }
fake_compose() {
  case "$*" in
    *"ps -q backend"*) echo cid-backend ;;
    *) echo "compose $*" >> "$LOG" ;;
  esac
}
FRAPPE_COMPOSE=(fake_compose)
backend() {
  echo "backend $*" >> "$LOG"
  case "$*" in
    *"flow-server status"*) echo "flow server not running" ;;
    *"common_site_config.json"*) cat "$COMMON" ;;
  esac
}
"""


def _flow_block() -> str:
    start = TEXT.index('flow_status_out="$(backend bench flow-server status')
    end = TEXT.index('backend bench --site "${SITE_NAME}" migrate')
    return TEXT[start:end]


@pytest.mark.skipif(sys.platform == "win32", reason="runs bash (CI runs it on Linux)")
@pytest.mark.parametrize(
    ("common", "expect_writes"),
    [
        # both Flow keys unset: must not exit under set -e
        ({"redis_queue": "redis://redis-queue:6379"}, True),
        (
            {
                "redis_queue": "x",
                "flow_server_manager": "supervisor",
                "flow_server_url": "http://backend:8000",
            },
            False,
        ),
    ],
    ids=["keys-unset", "keys-already-set"],
)
def test_the_flow_block_survives_unset_keys_and_writes_only_what_differs(
    tmp_path: Path, common: dict[str, str], expect_writes: bool
) -> None:
    log = tmp_path / "calls.log"
    log.write_text("", encoding="utf-8")
    conf = tmp_path / "common.json"
    conf.write_text(json.dumps(common), encoding="utf-8")
    script = tmp_path / "flow-block.sh"
    script.write_text(FLOW_BLOCK_STUB + _flow_block(), encoding="utf-8", newline="\n")
    result = subprocess.run(  # noqa: S603
        [  # noqa: S607 (bash from PATH: this test runs on the Linux CI runner)
            "bash",
            script.as_posix(),
            log.as_posix(),
            conf.as_posix(),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    wrote = [c for c in calls if "set-config -g flow_server_" in c]
    assert bool(wrote) is expect_writes, calls
    assert any(c == "compose up -d --wait flow-server" for c in calls)
    if expect_writes:
        assert "backend bench set-config -g flow_server_manager supervisor" in calls
        assert "backend bench set-config -g flow_server_url http://backend:8000" in calls
