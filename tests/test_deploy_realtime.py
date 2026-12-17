"""Realtime (socket.io) settings of the deploy scripts (deploy/README.md section 11).

deploy/lib/realtime_conf.py decides what create-site.sh and refresh.sh write, and
deploy/refresh/postcheck.py checks the result (here with a stub frappe module, no site).
create-site.sh has no test hook, so it is checked statically. refresh.sh's realtime steps are
tested behaviourally in tests/test_deploy_refresh.py.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

import realtime_conf

REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER = REPO_ROOT / "deploy" / "lib" / "realtime_conf.py"
POSTCHECK = REPO_ROOT / "deploy" / "refresh" / "postcheck.py"
CREATE_SITE = REPO_ROOT / "deploy" / "create-site.sh"
REFRESH = REPO_ROOT / "deploy" / "refresh.sh"
README = REPO_ROOT / "deploy" / "README.md"
ENV_EXAMPLE = REPO_ROOT / "deploy" / "compose" / ".env.example"
NOPROXY = REPO_ROOT / "deploy" / "compose" / "compose.noproxy-local.yaml"
MARK = "SYNTHETIC-MARKER-7F3A"  # a fake config value that must never reach any output
CONFIGURED_COMMON: dict[str, Any] = {
    "socketio_port": 9000,
    "webserver_host": "backend",
    "webserver_port": 8000,
}


# ---- the helper: what to write


def test_plan_common_sets_both_keys_on_an_empty_config() -> None:
    assert realtime_conf.plan_common({}) == [
        ("common", "webserver_host", "backend"),
        ("common", "webserver_port", "8000"),
    ]


@pytest.mark.parametrize("port", [8000, "8000"])
def test_plan_common_is_idempotent(port: object) -> None:
    assert realtime_conf.plan_common({"webserver_host": "backend", "webserver_port": port}) == []


def test_plan_common_corrects_a_wrong_host_only() -> None:
    common = {"webserver_host": "localhost", "webserver_port": 8000}
    assert realtime_conf.plan_common(common) == [("common", "webserver_host", "backend")]


def test_plan_common_rejects_a_boolean_port() -> None:
    common = {"webserver_host": "backend", "webserver_port": True}
    assert realtime_conf.plan_common(common) == [("common", "webserver_port", "8000")]


def test_plan_common_never_plans_socketio_port() -> None:
    changes = realtime_conf.plan_common({"socketio_port": 8090})
    assert all(key != "socketio_port" for _scope, key, _value in changes)


def test_plan_site_sets_the_published_port() -> None:
    assert realtime_conf.plan_site({}, 8090) == [("site", "socketio_port", "8090")]


@pytest.mark.parametrize("stored", [8090, "8090"])
def test_plan_site_is_idempotent(stored: object) -> None:
    assert realtime_conf.plan_site({"socketio_port": stored}, 8090) == []


def test_plan_site_replaces_the_internal_port() -> None:
    assert realtime_conf.plan_site({"socketio_port": 9000}, 8090) == [
        ("site", "socketio_port", "8090")
    ]


@pytest.mark.parametrize("port", [80, 443])
def test_plan_site_plans_nothing_for_80_and_443(port: int) -> None:
    assert realtime_conf.plan_site({}, port) == []
    assert realtime_conf.plan_site({"socketio_port": 9000}, port) == []


def test_parse_port_accepts_digits_with_whitespace() -> None:
    assert realtime_conf.parse_port(" 8090\n") == 8090


@pytest.mark.parametrize(
    "text", ["", "0", "65536", "http", "8o80", "-1", "8090.0", "\u0668\u0660\u0669\u0660"]
)
def test_parse_port_rejects(text: str) -> None:
    with pytest.raises(realtime_conf.RealtimeConfError):
        realtime_conf.parse_port(text)


def _cli(args: list[str], stdin: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [sys.executable, "-I", str(HELPER), *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_cli_plan_site_prints_only_the_changed_setting() -> None:
    conf = {"db_name": MARK, "encryption_key": MARK, "socketio_port": 9000}
    result = _cli(["plan-site", "8090"], json.dumps(conf))
    assert result.returncode == 0, result.stderr
    assert result.stdout == "site socketio_port 8090\n"
    assert MARK not in result.stdout + result.stderr


def test_cli_plan_common_prints_only_the_changed_settings() -> None:
    result = _cli(["plan-common"], json.dumps({"redis_cache": "redis://" + MARK}))
    assert result.returncode == 0, result.stderr
    assert result.stdout == "common webserver_host backend\ncommon webserver_port 8000\n"
    assert MARK not in result.stdout + result.stderr


def test_cli_prints_nothing_when_current() -> None:
    result = _cli(["plan-common"], json.dumps(CONFIGURED_COMMON))
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize(
    ("args", "stdin", "code"),
    [
        (["plan-site", "8090"], "not json " + MARK, 1),
        (["plan-site", "8090"], "[1, 2]", 1),
        (["plan-site", "http"], "{}", 1),
        (["plan-common"], json.dumps(MARK), 1),
        (["plan"], "{}", 2),
        ([], "{}", 2),
    ],
)
def test_cli_errors_print_nothing_on_stdout_and_never_echo_input(
    args: list[str], stdin: str, code: int
) -> None:
    result = _cli(args, stdin)
    assert result.returncode == code
    assert result.stdout == ""
    assert MARK not in result.stderr


# ---- postcheck.py: the realtime checks, with a stub frappe


def _load_postcheck(
    monkeypatch: pytest.MonkeyPatch, common: dict[str, Any], site_conf: dict[str, Any], public: str
) -> Any:
    fake = types.ModuleType("frappe")
    # get_common_site_config() reads common_site_config.json only; frappe.conf adds the site on top.
    setattr(fake, "get_common_site_config", lambda *a, **k: dict(common))  # noqa: B010
    setattr(fake, "conf", {**common, **site_conf})  # noqa: B010
    monkeypatch.setitem(sys.modules, "frappe", fake)
    monkeypatch.setenv("SITE", "demo-clinic.localhost")
    monkeypatch.setenv("PUBLIC_HTTP_PORT", public)
    spec = importlib.util.spec_from_file_location("postcheck_realtime_under_test", POSTCHECK)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _realtime(
    monkeypatch: pytest.MonkeyPatch, common: dict[str, Any], site_conf: dict[str, Any], public: str
) -> tuple[Any, dict[str, dict[str, Any]]]:
    pc = _load_postcheck(monkeypatch, common, site_conf, public)
    pc.realtime_checks()
    return pc, {c["check"]: c for c in pc.CHECKS}


@pytest.mark.parametrize("stored", [8090, "8090"])
def test_postcheck_realtime_passes_on_a_configured_site(
    monkeypatch: pytest.MonkeyPatch, stored: object
) -> None:
    pc, results = _realtime(monkeypatch, CONFIGURED_COMMON, {"socketio_port": stored}, "8090")
    assert len(pc.CHECKS) == 3
    assert all(c["ok"] for c in pc.CHECKS), pc.CHECKS
    assert pc.CHECK_RT_SITE in results


def test_postcheck_realtime_fails_without_the_webserver_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pc, results = _realtime(monkeypatch, {"socketio_port": 9000}, {"socketio_port": 8090}, "8090")
    assert results[pc.CHECK_RT_WEBSERVER]["ok"] is False


def test_postcheck_realtime_fails_when_socketio_port_is_set_globally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    common = {**CONFIGURED_COMMON, "socketio_port": 8090}
    pc, results = _realtime(monkeypatch, common, {}, "8090")
    assert results[pc.CHECK_RT_LISTEN]["ok"] is False


def test_postcheck_realtime_fails_when_pages_get_the_internal_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pc, results = _realtime(monkeypatch, CONFIGURED_COMMON, {}, "8090")
    assert results[pc.CHECK_RT_SITE]["ok"] is False
    assert results[pc.CHECK_RT_SITE]["detail"] == "socketio_port=9000 published=8090"


@pytest.mark.parametrize(
    ("public", "name"),
    [
        ("", "CHECK_RT_SITE_UNKNOWN"),
        ("80", "CHECK_RT_SITE_DEFAULT"),
        ("443", "CHECK_RT_SITE_DEFAULT"),
    ],
)
def test_postcheck_realtime_site_check_not_required(
    monkeypatch: pytest.MonkeyPatch, public: str, name: str
) -> None:
    pc, results = _realtime(monkeypatch, CONFIGURED_COMMON, {}, public)
    assert len(pc.CHECKS) == 3
    assert results[getattr(pc, name)]["ok"] is True
    assert pc.CHECK_RT_SITE not in results


def test_postcheck_realtime_details_carry_no_other_config_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    common = {
        "webserver_host": MARK,
        "webserver_port": MARK,
        "socketio_port": MARK,
        "redis_cache": "redis://" + MARK,
    }
    site_conf = {"db_name": MARK, "encryption_key": MARK, "socketio_port": MARK}
    pc, _results = _realtime(monkeypatch, common, site_conf, "8090")
    assert MARK not in json.dumps(pc.CHECKS)
    assert not any(c["ok"] for c in pc.CHECKS)


def test_postcheck_constants_match_the_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    pc = _load_postcheck(monkeypatch, {}, {}, "")
    assert pc.REALTIME_WEBSERVER_HOST == realtime_conf.WEBSERVER_HOST
    assert pc.REALTIME_WEBSERVER_PORT == realtime_conf.WEBSERVER_PORT
    assert frozenset(pc.DEFAULT_HTTP_PORTS) == realtime_conf.DEFAULT_HTTP_PORTS


def test_postcheck_main_runs_realtime_checks_in_both_verify_modes() -> None:
    text = POSTCHECK.read_text(encoding="utf-8")
    main = text.split("def main():", 1)[1]
    call = main.index('guarded("realtime checks", realtime_checks)')
    assert main.index('guarded("booking checks", booking_checks)') < call
    assert call < main.index('if MODE == "verify-fixtures":')


# ---- create-site.sh (static: it has no test hook)


def test_create_site_applies_realtime_settings_after_install_and_before_migrate() -> None:
    text = CREATE_SITE.read_text(encoding="utf-8")
    assert 'REALTIME=(python3 "${REPO_ROOT}/deploy/lib/realtime_conf.py")' in text
    install = text.index('install-app "${app}"')
    plan = text.index('"${REALTIME[@]}" plan-common')
    migrate = text.index('backend bench --site "${SITE_NAME}" migrate')
    assert install < plan < migrate


def test_create_site_reads_the_published_port_with_the_compose_default() -> None:
    text = CREATE_SITE.read_text(encoding="utf-8")
    assert 'get "${ENV_FILE}" HTTP_PUBLISH_PORT' in text
    assert 'HTTP_PUBLISH_PORT="${HTTP_PUBLISH_PORT:-8080}"' in text
    assert 'plan-site "${HTTP_PUBLISH_PORT}"' in text
    assert "${HTTP_PUBLISH_PORT:-8080}" in NOPROXY.read_text(encoding="utf-8")
    assert "HTTP_PUBLISH_PORT=8080" in ENV_EXAMPLE.read_text(encoding="utf-8")


def test_create_site_restarts_websocket_then_frontend_only_after_a_common_change() -> None:
    text = CREATE_SITE.read_text(encoding="utf-8")
    websocket = text.index('"${FRAPPE_COMPOSE[@]}" restart websocket')
    frontend = text.index('"${FRAPPE_COMPOSE[@]}" restart frontend')
    assert websocket < frontend
    guard = text.rindex('if [ -n "${common_plan}" ]; then', 0, websocket)
    assert "\nfi\n" not in text[guard:websocket], "restarts are in the common-change branch"


def test_create_site_rechecks_the_settings_after_writing() -> None:
    text = CREATE_SITE.read_text(encoding="utf-8")
    assert "realtime settings did not persist" in text
    assert text.count('"${REALTIME[@]}" plan-common') == 2
    assert text.count('"${REALTIME[@]}" plan-site') == 2
    assert 'set-config -gp "${key}" "${value}"' in text, "webserver_port is stored as a number"


def test_create_site_restarts_websocket_before_the_site_setting() -> None:
    # A failure after the common write must not leave a stale websocket behind a retry.
    text = CREATE_SITE.read_text(encoding="utf-8")
    common_write = text.index('set-config -gp "${key}" "${value}"')
    common_check = text.index("common_after=")
    websocket = text.index('"${FRAPPE_COMPOSE[@]}" restart websocket')
    site_plan = text.index('"${REALTIME[@]}" plan-site')
    site_write = text.index('set-config -p socketio_port "${value}"')
    assert common_write < common_check < websocket < site_plan < site_write


@pytest.mark.parametrize("script", [CREATE_SITE, REFRESH], ids=["create-site", "refresh"])
def test_socketio_port_is_set_per_site_and_never_globally(script: Path) -> None:
    text = script.read_text(encoding="utf-8")
    assert "set-config -p socketio_port" in text
    assert not re.search(r"set-config\s+-g\w*\s+[\"']?socketio_port", text)


# ---- documentation


def test_readme_documents_the_realtime_settings_and_the_nginx_requirement() -> None:
    text = README.read_text(encoding="utf-8")
    heading = "## 11. Realtime (socket.io) settings"
    assert heading in text
    section = text.split(heading, 1)[1]
    for required in (
        "webserver_host",
        "socketio_port",
        "proxy_set_header Host ${FRAPPE_SITE_NAME_HEADER};",
        "Invalid origin",
        "Helpdesk",
        "PUBLIC_HTTP_PORT",
    ):
        assert required in section, required
    assert "cp /path/to/checkout/deploy/lib/realtime_conf.py ." in text


def test_env_example_explains_the_published_port() -> None:
    lines = ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
    at = lines.index("HTTP_PUBLISH_PORT=8080")
    assert "socketio_port" in lines[at - 2] + lines[at - 1]
