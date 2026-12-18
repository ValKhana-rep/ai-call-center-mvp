"""Static tests for deploy/create-site.sh: the compose project parameter and the Flow preflight (S1-14, section 12).

create-site.sh has no test hook, so these read the script. The realtime ordering tests stay in test_deploy_realtime.py.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CREATE_SITE = REPO_ROOT / "deploy" / "create-site.sh"
TEXT = CREATE_SITE.read_text(encoding="utf-8")


def test_no_literal_frappe_project_remains() -> None:
    assert not re.search(r"-p\s+frappe\b", TEXT)
    assert 'docker compose -p "${COMPOSE_PROJECT}"' in TEXT


def test_compose_project_defaults_to_frappe_and_is_validated() -> None:
    assert 'COMPOSE_PROJECT="${COMPOSE_PROJECT:-frappe}"' in TEXT
    assert '^[a-z0-9][a-z0-9_-]*$' in TEXT
    assert "COMPOSE_PROJECT must match" in TEXT
    validation = TEXT.index('if ! [[ "${COMPOSE_PROJECT}" =~')
    assert validation < TEXT.index("FRAPPE_COMPOSE=(")


def test_preflight_requires_a_running_backend_in_the_named_project() -> None:
    assert '"${FRAPPE_COMPOSE[@]}" ps -q backend)"' in TEXT
    assert "no running backend in compose project ${COMPOSE_PROJECT}; set COMPOSE_PROJECT" in TEXT
    assert TEXT.index("ps -q backend") < TEXT.index("common_site_config.json must not pre-answer")


def test_a_local_running_daemon_is_refused_with_a_pointer_to_the_cutover() -> None:
    assert "a local Flow daemon is running; run deploy/flow-cutover.sh (deploy/README.md section 12) instead" in TEXT
    assert 'bench flow-server status' in TEXT
    assert '[[ "${flow_status_out}" == "flow server running on "* ]]' in TEXT


def test_a_backend_without_the_flow_runtime_mount_is_refused() -> None:
    assert '"${COMPOSE_PROJECT}_flow-runtime"' in TEXT
    assert "recreate the app services with compose.flow-server.yaml first" in TEXT


def test_flow_settings_are_written_only_when_they_differ() -> None:
    assert 'if [ "${flow_manager}" != supervisor ]; then backend bench set-config -g flow_server_manager supervisor; fi' in TEXT
    assert 'if [ "${flow_url}" != "http://backend:8000" ]; then backend bench set-config -g flow_server_url http://backend:8000; fi' in TEXT


def test_flow_server_starts_after_the_settings_and_before_the_migrate() -> None:
    refusal = TEXT.index("a local Flow daemon is running")
    manager_write = TEXT.index("backend bench set-config -g flow_server_manager supervisor")
    start = TEXT.index('"${FRAPPE_COMPOSE[@]}" up -d --wait flow-server')
    migrate = TEXT.index('backend bench --site "${SITE_NAME}" migrate')
    assert refusal < manager_write < start < migrate


def test_no_unconditional_flow_write_remains() -> None:
    # The old script set both keys on every run, with no preflight. Each write now sits behind a comparison.
    lines = [line for line in TEXT.splitlines() if "set-config -g flow_server" in line]
    assert lines, "the settings are still written when they differ"
    assert all(line.strip().startswith("if ") for line in lines), lines
