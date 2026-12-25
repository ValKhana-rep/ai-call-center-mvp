"""Tests for deploy/refresh.sh: frontend, configurator, image IDs, overlay, rollback snapshot.

Static tests read the script. Behavioural tests source it with ACC_REFRESH_SOURCE_ONLY=1 and replace
docker, the compose wrapper, curl, timeout and python3 with bash functions, so no Docker is needed.
They need a POSIX bash (Git Bash, Cygwin, or Linux/macOS); they are skipped when none is found, or
when bash is WSL, whose paths differ.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "deploy" / "refresh.sh"
REALTIME_CONF = REPO_ROOT / "deploy" / "lib" / "realtime_conf.py"
LIB = REPO_ROOT / "deploy" / "lib" / "flow_cutover.sh"
TEXT = SCRIPT.read_text(encoding="utf-8")

SHA = "9315479e370b4eb8c769ef97040fe3520fc1417d"
OLD_SHA = "cb1ee8fe5e9115045560dc7c471e725d14b5acdd"
ACC_REF = "ai-call-center-frappe:v16.56.0"
# Synthetic image IDs (64 hex digits after sha256:), not the Hub's.
ACC_IMAGE_ID = "sha256:" + "a1" * 32
STALE_IMAGE_ID = "sha256:" + "b2" * 32
SEVEN_IMAGE_SERVICES = {
    "backend",
    "scheduler",
    "queue-short",
    "queue-long",
    "websocket",
    "frontend",
    "configurator",
}
REFUSAL_UNKNOWN_SOURCE = (
    "cannot determine the live backend's ACC bind-mount source; refusing before any change"
)


def _body(name: str) -> str:
    """The text of one top-level array or function call, used for ordering checks."""
    return TEXT.split(name, 1)[1]


def _array(name: str) -> list[str]:
    match = re.search(rf"^{name}=\(([^)]*)\)", TEXT, re.M)
    assert match, f"array {name} not found"
    return match.group(1).split()


def _function(name: str) -> str:
    """The body of one top-level shell function, up to its closing brace."""
    return TEXT.split(f"{name}() {{", 1)[1].split("\n}\n", 1)[0]


def _bash() -> str | None:
    found = shutil.which("bash")
    if not found:
        return None
    probe = subprocess.run(  # noqa: S603
        [found, "-c", "uname -s"], capture_output=True, text=True, check=False
    )
    if probe.returncode != 0:
        return None
    if sys.platform == "win32" and "Linux" in probe.stdout:
        return None  # WSL: Windows paths are not visible inside it
    return found


BASH = _bash()
needs_bash = pytest.mark.skipif(
    BASH is None, reason="no usable POSIX bash for the behavioural refresh tests"
)


# ---- static: the procedure


def test_frontend_is_recreated_after_the_app_services() -> None:
    assert "frontend" in TEXT
    assert re.search(r"^FRONT_SERVICE=frontend\b", TEXT, re.M)
    recreate = _function("recreate_app_services")
    app_at = recreate.index('"${APP_SERVICES[@]}"')
    front_at = recreate.index('"$FRONT_SERVICE"')
    assert app_at < front_at, (
        "frontend must be recreated after backend, websocket and the other app services"
    )
    assert "--force-recreate" in recreate and "--wait" in recreate


def test_websocket_is_in_the_app_recreate_set() -> None:
    assert "websocket" in _array("APP_SERVICES")
    assert "websocket" not in _array("MOUNT_SERVICES")  # websocket has no ACC overlay mount


def test_websocket_is_in_the_health_gate() -> None:
    assert "websocket" in _array("HEALTH_SERVICES")


def test_configurator_is_a_one_shot_refreshed_first_and_not_waited_on_as_healthy() -> None:
    assert re.search(r"^CONFIG_SERVICE=configurator\b", TEXT, re.M)
    recreate = _function("recreate_app_services")
    config_at = recreate.index('"$CONFIG_SERVICE"')
    app_at = recreate.index('"${APP_SERVICES[@]}"')
    assert config_at < app_at, "the one-shot configurator runs before backend and websocket start"
    config_line = next(line for line in recreate.splitlines() if '"$CONFIG_SERVICE"' in line)
    assert "--wait" not in config_line, "a one-shot must never be waited on as healthy"
    assert "docker wait" in recreate, "the one-shot's exit status is read with docker wait"
    assert '"$rc" != 0' in recreate, "a non-zero configurator exit must fail"


def test_image_id_assertion_covers_the_seven_app_image_services() -> None:
    assert set(_array("IMAGE_SERVICES")) == SEVEN_IMAGE_SERVICES
    step_g = _body("# ---- g) mounts")
    assert "assert_images" in step_g
    assert step_g.index("assert_images") < step_g.index("run_py verify"), (
        "image check runs before verify"
    )


@pytest.mark.parametrize("name", ["db", "redis-cache", "redis-queue", "n8n"])
def test_db_redis_and_n8n_are_never_recreated_or_asserted(name: str) -> None:
    for array in ("APP_SERVICES", "MOUNT_SERVICES", "IMAGE_SERVICES"):
        assert name not in _array(array), f"{name} must stay out of {array}"
    assert not re.search(rf"^(CONFIG_SERVICE|FRONT_SERVICE)={re.escape(name)}\b", TEXT, re.M)
    for line in TEXT.splitlines():
        if "--force-recreate" in line:
            assert not re.search(rf"\b{re.escape(name)}\b", line), line


def test_frontend_address_lookup_has_its_own_bound_and_is_checked_at_preflight() -> None:
    assert re.search(r'^FRONT_DISCOVERY_MAX_TIME="\$\{FRONT_DISCOVERY_MAX_TIME:-30\}"', TEXT, re.M)
    lookup = '"$FRONT_DISCOVERY_MAX_TIME" "$DC" "${HDR_OVERLAY_ARGS[@]}" port'
    assert lookup in _function("frontend_base_url")
    assert "FRONT_DISCOVERY_MAX_TIME" in _function("check_health_settings")
    gate = _function("frontend_health_gate")
    assert "frontend_base_url" in gate, "the address is looked up inside the attempt loop"


def test_frontend_health_is_bounded_and_exits_non_zero_on_failure() -> None:
    gate = _function("frontend_health_gate")
    assert 'seq 1 "$FRONT_HEALTH_ATTEMPTS"' in gate, "attempts are an explicit bounded loop"
    assert "while " not in gate and "until " not in gate
    assert "/login" in gate and "/api/method/ping" in gate
    assert "return 1" in gate
    assert '"$code_login" = 200' in gate and '"$code_ping" = 200' in gate
    assert '"$rc_login" = 0' in gate and '"$rc_ping" = 0' in gate, "curl exit status is required"
    bounded = 'timeout "$FRONT_DISCOVERY_MAX_TIME" "$DC" "${HDR_OVERLAY_ARGS[@]}" port'
    assert bounded in TEXT, "port discovery is bounded"
    recreate = _function("recreate_app_services")
    assert "frontend_health_gate ||" in recreate and "fail_changed" in recreate
    assert re.search(r"^FRONT_HEALTH_ATTEMPTS=\"\$\{FRONT_HEALTH_ATTEMPTS:-30\}\"", TEXT, re.M)


def test_overlay_rewrite_accepts_legacy_and_release_layouts() -> None:
    edit = TEXT.split("overlay_edit() {", 1)[1].split("\nPY\n", 1)[0]
    assert "/app/ai_call_center$" in edit, "legacy app/ layout"
    assert "/releases/" in edit and "/apps/ai_call_center$" in edit, "release-tree layout"
    assert "exactly one overlay source line" in edit
    assert "copymode(src, tmp)" in edit, "the in-place rewrite keeps the mode, not the old mtime"


def test_rollback_snapshot_is_taken_before_the_overlay_is_changed() -> None:
    main_part = TEXT.split("# ---- c) NEW pre-refresh backup", 1)[1]
    assert "\nsnapshot_overlay_before\n" in main_part, "step c calls the snapshot"
    assert "\nrepoint_overlay\n" in main_part, "step d calls the repoint"
    assert main_part.index("\nsnapshot_overlay_before\n") < main_part.index("\nrepoint_overlay\n")
    snapshot_body = _function("snapshot_overlay_before")
    assert "PREV_SRC" in snapshot_body, "the saved copy names the previously live source"


def test_unknown_rollback_source_refuses_before_the_snapshot() -> None:
    assert REFUSAL_UNKNOWN_SOURCE in TEXT
    assert TEXT.index("\nrecord_prev_src\n") < TEXT.index("# ---- c) NEW pre-refresh backup")
    assert 'PREV_SRC=$(live_app_source) || PREV_SRC=""' in TEXT


def test_step_d_is_the_converge_function_and_runs_after_the_repoint() -> None:
    main_part = TEXT.split("# ---- d) repoint the overlay", 1)[1].split("# ---- e) migrate", 1)[0]
    assert "\nconverge_app_services\n" in main_part
    assert "ALL_CURRENT" not in TEXT, "the skip decision lives in converge_app_services"


def test_script_has_no_host_specific_or_secret_material() -> None:
    assert "/home/t3code" not in TEXT
    assert "t3code" not in TEXT
    addresses = [
        a
        for a in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", TEXT)
        if a not in ("127.0.0.1", "0.0.0.0")  # noqa: S104
    ]
    assert addresses == [], f"no IP addresses in the public script: {addresses}"
    assert "ACC_DEMO_DIR" in TEXT and "$HOME/acc-demo" in TEXT
    assert not re.search(r"(password|token|secret)=\S", TEXT, re.I)


def test_helper_files_are_shipped_under_deploy_refresh() -> None:
    for name in ("postcheck.py", "fixtures.py"):
        assert (REPO_ROOT / "deploy" / "refresh" / name).is_file(), name
    # The Flow library is copied next to postcheck.py like realtime_conf.py
    # (deploy/README.md section 8).
    assert (REPO_ROOT / "deploy" / "lib" / "flow_cutover.sh").is_file()
    assert 'FLOW_LIB="$REFRESH_DIR/flow_cutover.sh"' in TEXT
    assert "cp /path/to/checkout/deploy/lib/flow_cutover.sh ." in (
        REPO_ROOT / "deploy" / "README.md"
    ).read_text(encoding="utf-8")


# ---- static: the Flow steps (S1-14, deploy/README.md sections 8 and 14)


def test_flow_library_is_sourced_in_preflight_and_its_project_must_be_acc_demo() -> None:
    assert TEXT.index('source "$FLOW_LIB"') < TEXT.index(
        "# ---- a) the target must be on origin/main"
    )
    assert 'PROJECT" = acc-demo ]' in TEXT
    assert "flow_layer_present" in TEXT


def test_no_unconditional_flow_ownership_write_remains() -> None:
    assert "apply_flow_common" not in TEXT
    assert "set-config -g flow_server_manager supervisor" not in TEXT, (
        "the supervisor write is only in the library, "
        "behind the layer gate and the pre-cutover stop"
    )
    assert 'if [ "$FLOW_LAYER" = 1 ]; then flow_apply_settings; fi' in TEXT


def test_layer_absent_with_manager_supervisor_is_refused_before_any_change() -> None:
    assert "common_site_config says supervisor but dc.sh has no flow-server layer" in TEXT
    preflight = TEXT.split("# Flow (deploy/README.md section 14): everything is gated", 1)[1]
    preflight = preflight.split("# ---- a) the target", 1)[0]
    assert "gate" in preflight and "Flow layer absent" in preflight


def test_flow_preflight_refuses_paused_runs_before_any_change() -> None:
    preflight = TEXT.split("# Flow (deploy/README.md section 14): everything is gated", 1)[1]
    assert 'paused)" = 0 ] || gate "Flow run(s) are Paused' in preflight


def test_flow_steps_run_in_the_documented_order() -> None:
    order = [
        "\n  flow_pause\n",  # c2: pilot switch off (inside the FLOW_LAYER block)
        "\n  flow_drain\n",
        "\n  flow_stop_old_daemons\n",
        "\nconverge_app_services\n",
        '\nif [ "$FLOW_LAYER" = 1 ]; then flow_apply_settings; fi\n',
        "\napply_realtime_common\n",
        "\n  flow_migrate\n",
        "\n  flow_start\n",
        'bench --site "$SITE" migrate > "$SNAP/migrate.log"',
        "\n    flow_checks || fail_changed",
        "\n    flow_resume\n",
    ]
    positions = [TEXT.index(fragment) for fragment in order]
    assert positions == sorted(positions), "the Flow steps keep the documented order"


def test_the_flow_snapshot_is_written_after_the_backup_and_before_the_pause() -> None:
    assert (
        TEXT.index('take_backup "$SNAP"')
        < TEXT.index("flow_save flow-pre.txt")
        < TEXT.index("  flow_pause\n")
    )


def test_converge_forces_the_recreate_when_a_flow_mount_is_missing() -> None:
    converge = _function("converge_app_services")
    assert 'FLOW_LAYER:-0}" = 1' in converge or 'FLOW_LAYER" = 1' in converge
    assert 'flow_mount_volume "$svc" "$FLOW_MOUNT"' in converge
    assert '"${PROJECT}_flow-runtime"' in converge
    assert "all_current=0" in converge.split("flow_mount_volume", 1)[1][:200]


def test_flow_server_image_is_asserted_only_when_the_layer_is_in_use() -> None:
    step_g = _body("# ---- g) mounts")
    assert 'service_image_ok "$FLOW_SERVICE"' in step_g
    assert step_g.index('if [ "$FLOW_LAYER" = 1 ]') < step_g.index(
        'service_image_ok "$FLOW_SERVICE"'
    )
    assert "flow-server" not in _array("IMAGE_SERVICES"), "the seven-service set is unchanged"


def test_flow_gate_and_checks_run_after_the_health_gate_and_resume_last() -> None:
    step_j = _body("# ---- j) final gate")
    gate = step_j.index('health_gate "${GATE[@]}"')
    assert step_j.index('GATE+=("$FLOW_SERVICE")') < gate
    assert gate < step_j.index("flow_checks ||") < step_j.index("flow_resume")


def test_rollback_prints_the_flow_steps_first_with_container_removal_before_the_overlay() -> None:
    rollback = _function("rollback_help")
    assert rollback.index("flow_rollback_text") < rollback.index("1. Repoint the overlay")
    assert rollback.index("flow_rollback_text") < rollback.index("printf 'OVERLAY steps")
    lib = LIB.read_text(encoding="utf-8")
    assert "rm -s -f $FLOW_SERVICE" in lib
    assert lib.index("rm -s -f $FLOW_SERVICE") < lib.index("ai_call_center.flow_cutover.revert")


def test_refresh_script_has_no_compose_down_or_volume_removal() -> None:
    for line in TEXT.splitlines():
        if line.lstrip().startswith("#") or "Never run" in line:
            continue
        assert not re.search(r"(\$DC\"?|dc_run)\s.*(\sdown\b|\s-v\b|--volumes)", line), line
        assert not re.search(r"docker\s+compose\s.*(\sdown\b|\s-v\b)", line), line


# ---- behavioural: the functions, with stubs

PRELUDE = r"""
set -u
source "$SCRIPT" "$SHA"
NEW_SRC="$ACC/releases/$SHA/apps/ai_call_center"
SNAP="$ACC/snapshots/pre-refresh-test"
mkdir -p "$SNAP"
DRY=0
dc_stub() {
  echo "dc $*" >> "$STUB_LOG"
  # the header overlay (-f <file>) comes before the subcommand
  while [ "${1:-}" = -f ]; do shift 2; done
  case "$*" in
    *--force-recreate*frontend*) touch "$STATE/front-recreated" ;;
  esac
  case "$1" in
    ps)
      local svc="${*: -1}"
      if [ -n "${NO_CID:-}" ] && [ "$svc" = "$NO_CID" ]; then return 0; fi
      echo "cid-$svc"
      ;;
    config)
      if [ -n "${FAKE_CONFIG_FAIL:-}" ]; then return 1; fi
      if [ "$2" = --format ]; then cat "$STATE/config.json"; fi
      ;;
    port)
      local n=0
      if [ -e "$STATE/port-n" ]; then n=$(cat "$STATE/port-n"); fi
      echo $((n + 1)) > "$STATE/port-n"
      if [ $((n + 1)) -le "${FAKE_PORT_FAILS:-0}" ]; then return 0; fi
      echo "${FAKE_PORT:-127.0.0.1:8090}"
      ;;
    exec)
      case "$*" in
        *common_site_config.json*) cat "$STATE/common.json" ;;
        */site_config.json*) cat "$STATE/site.json" ;;
      esac
      ;;
  esac
  return 0
}
docker() {
  echo "docker $*" >> "$STUB_LOG"
  case "$1" in
    inspect)
      local svc="${2#cid-}"
      case "$*" in
        *Mounts*)
          if [ -n "${FAKE_INSPECT_FAIL:-}" ]; then return 1; fi
          cat "$STATE/mnt-$svc"
          ;;
        *State.Health*) echo "$(cut -d' ' -f1 "$STATE/state-$svc") no-healthcheck" ;;
        *ExitCode*) cat "$STATE/state-$svc" ;;
        *State.Status*) cut -d' ' -f1 "$STATE/state-$svc" ;;
        *) cat "$STATE/img-$svc" ;;
      esac
      ;;
    image) echo "$ACC_IMAGE_ID" ;;
    wait) echo "${FAKE_WAIT_RC:-0}"; return "${FAKE_WAIT_EXIT:-0}" ;;
  esac
  return 0
}
curl() {
  local url="${*: -1}" code rc
  echo "curl $url" >> "$STUB_LOG"
  if [ -e "$STATE/front-recreated" ] && [ -z "${FAKE_NO_RECOVERY:-}" ]; then
    code=200; rc=0
  elif [ "${url%/login}" != "$url" ]; then
    code="${FAKE_LOGIN:-200}"; rc="${FAKE_LOGIN_RC:-0}"
  else
    code="${FAKE_PING:-200}"; rc="${FAKE_PING_RC:-0}"
  fi
  printf '%s' "$code"
  return "$rc"
}
timeout() {
  echo "timeout $*" >> "$STUB_LOG"
  if [ -n "${FAKE_TIMEOUT_124:-}" ]; then return 124; fi
  shift
  "$@"
}
python3() { "$PY" "$@"; }
flock() { return 0; }  # Git Bash has no flock(1); the lock is not under test here
DC=dc_stub
"""

SERVICES_IMAGES = dict.fromkeys(SEVEN_IMAGE_SERVICES, ACC_REF)
STATE_SERVICES = (*SEVEN_IMAGE_SERVICES, "db")


def _overlay(*sources: str) -> str:
    """A minimal compose overlay shaped like the acc-demo overlay: one bind per source line."""
    lines = ["x-app-overlay: &app_overlay"]
    for src in sources:
        lines += [
            "  - type: bind",
            f"    source: {src}",
            "    target: /home/frappe/frappe-bench/apps/ai_call_center",
            "    read_only: true",
        ]
    return "\n".join(lines) + "\nservices:\n  backend:\n    volumes: *app_overlay\n"


class Sandbox:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.acc = root / "acc-demo"
        self.state = root / "state"
        # the header overlay lives under $HOME; a test writes one only when it needs it
        self.home = root / "home"
        self.acc.mkdir(parents=True)
        self.state.mkdir()
        self.home.mkdir()
        self.log = root / "calls.log"
        self.log.write_text("", encoding="utf-8")
        self.compose = self.acc / "compose.acc-demo.yaml"
        self.set_live(OLD_SHA, mount_all=True)
        services = ", ".join(f'"{s}": {{"image": "{img}"}}' for s, img in SERVICES_IMAGES.items())
        (self.state / "config.json").write_text(
            '{"services": {' + services + "}}", encoding="utf-8"
        )
        self.set_image_all(ACC_IMAGE_ID)
        self.set_image("configurator", ACC_IMAGE_ID)
        for svc in STATE_SERVICES:
            self.set_state(svc, "running")
        self.set_state("configurator", "exited 0")
        self.write_common(
            {"socketio_port": 9000, "webserver_host": "backend", "webserver_port": 8000}
        )
        self.write_site({"socketio_port": 8090})

    def release_dir(self, sha: str) -> str:
        return (self.acc / "releases" / sha / "apps" / "ai_call_center").as_posix()

    def set_live(self, sha: str, mount_all: bool) -> None:
        for svc in ("configurator", "backend", "queue-short", "queue-long", "scheduler"):
            (self.state / f"mnt-{svc}").write_text(
                self.release_dir(sha) if mount_all else "", encoding="utf-8"
            )

    def set_image(self, svc: str, image_id: str) -> None:
        (self.state / f"img-{svc}").write_text(image_id, encoding="utf-8")

    def set_image_all(self, image_id: str) -> None:
        for svc in SEVEN_IMAGE_SERVICES:
            self.set_image(svc, image_id)

    def set_state(self, svc: str, text: str) -> None:
        """Container state as docker reports it: 'running', or 'exited <code>' for a stopped one."""
        (self.state / f"state-{svc}").write_text(text, encoding="utf-8")

    def write_common(self, conf: dict[str, object]) -> None:
        """The backend's sites/common_site_config.json, as `exec ... cat` returns it."""
        (self.state / "common.json").write_text(json.dumps(conf), encoding="utf-8")

    def write_site(self, conf: dict[str, object]) -> None:
        """The site's site_config.json, as `exec ... cat` returns it."""
        (self.state / "site.json").write_text(json.dumps(conf), encoding="utf-8")

    def make_current(self) -> None:
        """Every check that decides 'already current' passes: the release is mounted, images
        match, the configurator exited 0 and every app service runs."""
        self.set_live(SHA, mount_all=True)

    def write_overlay(self, *sources: str) -> None:
        self.compose.write_text(_overlay(*sources), encoding="utf-8")

    def env(self, **extra: str) -> dict[str, str]:
        env = dict(os.environ)
        env.update(
            {
                "SCRIPT": SCRIPT.as_posix(),
                "SHA": SHA,
                "ACC": self.acc.as_posix(),
                "ACC_DEMO_DIR": self.acc.as_posix(),
                "HOME": self.home.as_posix(),
                "STATE": self.state.as_posix(),
                "STUB_LOG": self.log.as_posix(),
                "PY": sys.executable.replace("\\", "/"),
                "ACC_REFRESH_SOURCE_ONLY": "1",
                "ACC_IMAGE_ID": ACC_IMAGE_ID,
                "ACC_FRONTEND_URL": "http://127.0.0.1:9",
                "FRONT_HEALTH_INTERVAL": "0",
            }
        )
        env.update(extra)
        return env

    def run(self, body: str, **extra: str) -> subprocess.CompletedProcess[str]:
        assert BASH is not None
        return subprocess.run(  # noqa: S603
            [BASH, "-c", PRELUDE + body],
            env=self.env(**extra),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines()

    def curls(self) -> list[str]:
        return [line for line in self.calls() if line.startswith("curl ")]


@pytest.fixture
def sandbox(tmp_path: Path) -> Sandbox:
    return Sandbox(tmp_path)


def _new_src(sandbox: Sandbox) -> str:
    return sandbox.release_dir(SHA)


def _snap_dir(sandbox: Sandbox) -> Path:
    return sandbox.acc / "snapshots" / "pre-refresh-test"


def _rt(body: str) -> str:
    """Point the sourced script at the repo helper (deployments copy it to ACC_REFRESH_DIR)."""
    return f'REALTIME_CONF="{REALTIME_CONF.as_posix()}"\n' + body


@needs_bash
def test_overlay_rewrite_moves_legacy_app_line_to_the_release(sandbox: Sandbox) -> None:
    legacy = (sandbox.acc / "app" / "ai_call_center").as_posix()
    sandbox.write_overlay(legacy)
    before = sandbox.compose.read_text(encoding="utf-8")
    result = sandbox.run("repoint_overlay\n")
    assert result.returncode == 0, result.stderr
    after = sandbox.compose.read_text(encoding="utf-8")
    assert after == before.replace(f"source: {legacy}", f"source: {_new_src(sandbox)}")


@needs_bash
def test_overlay_rewrite_moves_release_tree_line_to_the_new_release(sandbox: Sandbox) -> None:
    old_src = sandbox.release_dir(OLD_SHA)
    sandbox.write_overlay(old_src)
    before = sandbox.compose.read_text(encoding="utf-8")
    result = sandbox.run("repoint_overlay\n")
    assert result.returncode == 0, result.stderr
    after = sandbox.compose.read_text(encoding="utf-8")
    assert after == before.replace(f"source: {old_src}", f"source: {_new_src(sandbox)}")
    assert after.count("source: ") == 1


@needs_bash
def test_in_place_repoint_moves_the_overlay_mtime(sandbox: Sandbox) -> None:
    # The live overlay must show when the refresh repointed it: an old mtime must not survive.
    sandbox.write_overlay(sandbox.release_dir(OLD_SHA))
    os.utime(sandbox.compose, (1_000_000_000, 1_000_000_000))
    result = sandbox.run("repoint_overlay\n")
    assert result.returncode == 0, result.stderr
    assert sandbox.compose.stat().st_mtime > 1_000_000_000 + 60


@needs_bash
@pytest.mark.parametrize(
    ("sources", "found"),
    [
        (("/srv/elsewhere/apps/other",), "found 0"),
        (("ACC/app/ai_call_center", "ACC/app/ai_call_center"), "found 2"),
    ],
)
def test_overlay_rewrite_refuses_unless_exactly_one_acc_line(
    sandbox: Sandbox, sources: tuple[str, ...], found: str
) -> None:
    resolved = tuple(s.replace("ACC", sandbox.acc.as_posix()) for s in sources)
    sandbox.write_overlay(*resolved)
    before = sandbox.compose.read_text(encoding="utf-8")
    result = sandbox.run("repoint_overlay\n")
    assert result.returncode != 0
    assert found in result.stderr
    assert sandbox.compose.read_text(encoding="utf-8") == before


@needs_bash
def test_snapshot_taken_before_repoint_keeps_the_previously_live_source(sandbox: Sandbox) -> None:
    old_src = sandbox.release_dir(OLD_SHA)
    sandbox.write_overlay(old_src)
    original = sandbox.compose.read_text(encoding="utf-8")
    result = sandbox.run("PREV_SRC=$(live_app_source)\nsnapshot_overlay_before\nrepoint_overlay\n")
    assert result.returncode == 0, result.stderr
    assert (_snap_dir(sandbox) / "compose.acc-demo.yaml.before").read_text(
        encoding="utf-8"
    ) == original
    assert f"source: {_new_src(sandbox)}" in sandbox.compose.read_text(encoding="utf-8")


@needs_bash
def test_snapshot_after_a_manual_repoint_still_names_the_live_source(sandbox: Sandbox) -> None:
    # 9315479 deploy case: overlay repointed by hand, containers still run the old release.
    old_src = sandbox.release_dir(OLD_SHA)
    sandbox.write_overlay(_new_src(sandbox))
    result = sandbox.run("PREV_SRC=$(live_app_source)\nsnapshot_overlay_before\nrepoint_overlay\n")
    assert result.returncode == 0, result.stderr
    saved = (_snap_dir(sandbox) / "compose.acc-demo.yaml.before").read_text(encoding="utf-8")
    assert f"source: {old_src}" in saved
    assert _new_src(sandbox) not in saved


@needs_bash
def test_snapshot_copy_keeps_the_original_mtime(sandbox: Sandbox) -> None:
    sandbox.write_overlay(sandbox.release_dir(OLD_SHA))
    os.utime(sandbox.compose, (1_000_000_000, 1_000_000_000))
    result = sandbox.run("PREV_SRC=$(live_app_source)\nsnapshot_overlay_before\n")
    assert result.returncode == 0, result.stderr
    saved = _snap_dir(sandbox) / "compose.acc-demo.yaml.before"
    assert int(saved.stat().st_mtime) == 1_000_000_000


@needs_bash
@pytest.mark.parametrize(
    "stub_env",
    [{"FAKE_INSPECT_FAIL": "1"}, {"NO_CID": "backend"}],
    ids=["docker-inspect-fails", "no-backend-container"],
)
def test_unknown_live_source_refuses_before_any_change(
    sandbox: Sandbox, stub_env: dict[str, str]
) -> None:
    sandbox.write_overlay(sandbox.release_dir(OLD_SHA))
    before = sandbox.compose.read_text(encoding="utf-8")
    result = sandbox.run("record_prev_src\n", **stub_env)
    assert result.returncode != 0
    assert REFUSAL_UNKNOWN_SOURCE in result.stderr
    changed = [c for c in sandbox.calls() if " up " in c or "backup" in c or "migrate" in c]
    assert changed == [], changed
    assert not (_snap_dir(sandbox) / "compose.acc-demo.yaml.before").exists()
    assert sandbox.compose.read_text(encoding="utf-8") == before


@needs_bash
def test_known_live_source_is_recorded(sandbox: Sandbox) -> None:
    result = sandbox.run("record_prev_src\nprintf '%s' \"$PREV_SRC\"\n")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == sandbox.release_dir(OLD_SHA)


@needs_bash
def test_recreate_order_is_configurator_then_app_services_then_frontend(sandbox: Sandbox) -> None:
    sandbox.write_overlay(sandbox.release_dir(OLD_SHA))
    result = sandbox.run("recreate_app_services\n")
    assert result.returncode == 0, result.stderr + result.stdout
    calls = sandbox.calls()

    def index(fragment: str) -> int:
        matches = [i for i, line in enumerate(calls) if fragment in line]
        assert matches, f"no call containing {fragment!r}: {calls}"
        return matches[0]

    config_at = index("up -d --no-deps --force-recreate configurator")
    assert "--wait" not in calls[config_at]
    assert index("docker wait") > config_at
    app_at = index("--wait backend queue-short queue-long scheduler websocket")
    front_at = index("--wait frontend")
    assert config_at < app_at < front_at
    assert any(line.startswith("curl ") and line.endswith("/api/method/ping") for line in calls)


def test_every_app_service_recreate_failure_is_guarded() -> None:
    # Each recreate call must carry its own fail_changed, so a failed `up` prints the rollback.
    recreate = _function("recreate_app_services")
    ups = [line for line in recreate.splitlines() if "act dc_run up" in line]
    assert len(ups) == 3
    assert all("|| fail_changed" in line for line in ups), ups


@needs_bash
def test_failed_configurator_exit_refuses(sandbox: Sandbox) -> None:
    sandbox.write_overlay(sandbox.release_dir(OLD_SHA))
    result = sandbox.run("recreate_app_services\n", FAKE_WAIT_RC="1")
    assert result.returncode != 0
    assert "configurator exited" in result.stderr
    assert not any("--force-recreate --wait backend" in line for line in sandbox.calls())


@needs_bash
def test_configurator_timeout_is_reported_as_not_finished(sandbox: Sandbox) -> None:
    sandbox.write_overlay(sandbox.release_dir(OLD_SHA))
    result = sandbox.run("recreate_app_services\n", FAKE_TIMEOUT_124="1")
    assert result.returncode != 0
    assert "did not finish within 300 s" in result.stderr
    assert "exited with status 124" not in result.stderr


@needs_bash
def test_frontend_health_gate_gives_up_after_bounded_attempts(sandbox: Sandbox) -> None:
    result = sandbox.run("frontend_health_gate\n", FAKE_LOGIN="502", FAKE_PING="502")
    assert result.returncode != 0
    assert "after 30 attempts" in result.stderr
    assert len(sandbox.curls()) == 60  # 30 attempts x (/login and /api/method/ping)


@needs_bash
def test_frontend_health_gate_passes_on_first_good_answer(sandbox: Sandbox) -> None:
    result = sandbox.run("frontend_health_gate\n")
    assert result.returncode == 0, result.stderr
    assert "attempt 1 of 30" in result.stdout
    assert len(sandbox.curls()) == 2


@needs_bash
@pytest.mark.parametrize("which", ["FAKE_LOGIN_RC", "FAKE_PING_RC"])
def test_curl_exit_28_with_http_200_fails_the_gate(sandbox: Sandbox, which: str) -> None:
    # A transfer that timed out after the status line is not a healthy answer.
    result = sandbox.run("frontend_health_gate\n", **{which: "28"})
    assert result.returncode != 0
    assert "curl exit 28" in result.stderr
    assert "after 30 attempts" in result.stderr
    assert len(sandbox.curls()) == 60


@needs_bash
def test_front_health_max_time_zero_is_rejected(sandbox: Sandbox) -> None:
    result = sandbox.run("frontend_health_gate\n", FRONT_HEALTH_MAX_TIME="0")
    assert result.returncode != 0
    assert "FRONT_HEALTH_MAX_TIME must be a positive integer" in result.stderr
    assert sandbox.curls() == []


@needs_bash
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("FRONT_HEALTH_ATTEMPTS", "0"),
        ("FRONT_HEALTH_ATTEMPTS", "many"),
        ("FRONT_HEALTH_MAX_TIME", "1.5"),
        ("FRONT_HEALTH_INTERVAL", "-1"),
        ("FRONT_HEALTH_INTERVAL", "two"),
        ("FRONT_DISCOVERY_MAX_TIME", "0"),
        ("FRONT_DISCOVERY_MAX_TIME", "soon"),
    ],
)
def test_invalid_frontend_health_settings_are_rejected(
    sandbox: Sandbox, name: str, value: str
) -> None:
    result = sandbox.run("frontend_health_gate\n", **{name: value})
    assert result.returncode != 0
    assert name in result.stderr
    assert sandbox.curls() == []


@needs_bash
def test_current_stack_restarts_only_the_frontend_before_its_health_checks(
    sandbox: Sandbox,
) -> None:
    # Every service is current, yet nginx holds its start-time upstreams: restart the frontend.
    sandbox.make_current()
    result = sandbox.run("converge_app_services\n")
    assert result.returncode == 0, result.stderr + result.stdout
    assert "skipping the app-service recreate" in result.stdout
    calls = sandbox.calls()
    assert not any("force-recreate configurator" in c for c in calls), calls
    assert not any("--wait backend" in c for c in calls), calls
    assert not any("docker wait" in c for c in calls), calls
    frontend_at = _index(calls, "--force-recreate --wait frontend")
    first_curl = next(i for i, c in enumerate(calls) if c.startswith("curl "))
    assert frontend_at < first_curl, "the frontend restart comes before the health checks"
    assert len(sandbox.curls()) == 2


@needs_bash
def test_frontend_still_failing_after_its_recreate_refuses(sandbox: Sandbox) -> None:
    sandbox.make_current()
    result = sandbox.run(
        "converge_app_services\n",
        FAKE_LOGIN="502",
        FAKE_PING="502",
        FAKE_NO_RECOVERY="1",
    )
    assert result.returncode != 0
    assert "after the frontend recreate" in result.stderr
    assert "Pre-refresh snapshot" in result.stdout, "the rollback procedure is printed"


@needs_bash
def test_current_stack_then_health_gate_reports_every_service(sandbox: Sandbox) -> None:
    # Opus N7: the skip path still runs the frontend gate; the service health gate sees websocket.
    sandbox.make_current()
    result = sandbox.run('converge_app_services\nhealth_gate "${HEALTH_SERVICES[@]}"\n')
    assert result.returncode == 0, result.stderr + result.stdout
    assert "websocket" in result.stdout
    assert len(sandbox.curls()) == 2


@needs_bash
def test_configurator_with_nonzero_exit_is_not_treated_as_current(sandbox: Sandbox) -> None:
    sandbox.make_current()
    sandbox.set_state("configurator", "exited 1")
    result = sandbox.run("converge_app_services\n")
    assert result.returncode == 0, result.stderr + result.stdout
    assert "skipping" not in result.stdout
    assert any("up -d --no-deps --force-recreate configurator" in c for c in sandbox.calls())


@needs_bash
@pytest.mark.parametrize("svc", ["backend", "websocket"])
def test_a_stopped_app_service_is_not_treated_as_current(sandbox: Sandbox, svc: str) -> None:
    sandbox.make_current()
    sandbox.set_state(svc, "exited 0")
    result = sandbox.run("converge_app_services\n")
    assert result.returncode == 0, result.stderr + result.stdout
    assert "skipping" not in result.stdout
    assert any("up -d --no-deps --force-recreate configurator" in c for c in sandbox.calls())


def _index(calls: list[str], fragment: str) -> int:
    matches = [i for i, line in enumerate(calls) if fragment in line]
    assert matches, f"no call containing {fragment!r}: {calls}"
    return matches[0]


def _step1_block(sandbox: Sandbox) -> str:
    """Step 1 of the printed rollback: the ( ... ) block, taken from rollback_help's output."""
    result = sandbox.run("rollback_help\n")
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "(")
    end = next(i for i in range(start + 1, len(lines)) if lines[i].strip() == ")")
    return "\n".join(line.strip() for line in lines[start : end + 1]) + "\n"


def _prepare_rollback(sandbox: Sandbox) -> None:
    """The overlay snapshot that the printed rollback copies back into place."""
    snap = _snap_dir(sandbox)
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "compose.acc-demo.yaml.before").write_text(
        _overlay(sandbox.release_dir(OLD_SHA)), encoding="utf-8"
    )


# The block runs plain, and under the strict mode the operator may have set in the shell.
ROLLBACK_PREFIXES = {"plain": "", "prefixed": "set -euo pipefail\n"}
PREFIX_IDS = list(ROLLBACK_PREFIXES)


@needs_bash
@pytest.mark.parametrize("prefix", list(ROLLBACK_PREFIXES.values()), ids=PREFIX_IDS)
def test_rollback_step1_runs_the_configurator_then_app_then_frontend_then_probes(
    sandbox: Sandbox, prefix: str
) -> None:
    sandbox.write_overlay(sandbox.release_dir(SHA))  # the failed run's overlay, to be restored
    _prepare_rollback(sandbox)
    block = _step1_block(sandbox)
    sandbox.log.write_text("", encoding="utf-8")
    result = sandbox.run(prefix + block)
    assert result.returncode == 0, result.stderr + result.stdout
    assert sandbox.compose.read_text(encoding="utf-8") == _overlay(sandbox.release_dir(OLD_SHA))
    calls = sandbox.calls()
    config_at = _index(calls, "up -d --no-deps --force-recreate configurator")
    wait_at = _index(calls, "docker wait cid-configurator")
    app_at = _index(calls, "--wait backend queue-short queue-long scheduler websocket")
    front_at = _index(calls, "--force-recreate --wait frontend")
    login_at = _index(calls, "curl http://127.0.0.1:8090/login")
    ping_at = _index(calls, "curl http://127.0.0.1:8090/api/method/ping")
    assert config_at < wait_at < app_at < front_at < login_at < ping_at, calls


@needs_bash
@pytest.mark.parametrize("prefix", list(ROLLBACK_PREFIXES.values()), ids=PREFIX_IDS)
@pytest.mark.parametrize(
    ("stub_env", "case"),
    [
        ({"FAKE_WAIT_RC": "1", "FAKE_WAIT_EXIT": "1"}, "configurator-exit-1"),
        ({"NO_CID": "configurator"}, "empty-configurator-id"),
        ({"FAKE_WAIT_RC": "0", "FAKE_WAIT_EXIT": "1"}, "wait-prints-0-exits-1"),
    ],
    ids=["configurator-exit-1", "empty-configurator-id", "wait-prints-0-exits-1"],
)
def test_rollback_step1_starts_no_service_when_the_configurator_did_not_exit_0(
    sandbox: Sandbox, prefix: str, stub_env: dict[str, str], case: str
) -> None:
    sandbox.write_overlay(sandbox.release_dir(SHA))
    _prepare_rollback(sandbox)
    block = _step1_block(sandbox)
    sandbox.log.write_text("", encoding="utf-8")
    result = sandbox.run(prefix + block, **stub_env)
    assert result.returncode != 0, case
    calls = sandbox.calls()
    assert not any("--wait backend" in c for c in calls), (case, calls)
    assert not any("--wait frontend" in c for c in calls), (case, calls)
    assert not any(c.startswith("curl ") for c in calls), (case, calls)


@needs_bash
@pytest.mark.parametrize("prefix", list(ROLLBACK_PREFIXES.values()), ids=PREFIX_IDS)
@pytest.mark.parametrize(
    "stub_env",
    [
        {"FAKE_LOGIN": "502"},
        {"FAKE_LOGIN_RC": "28"},  # a timed-out transfer can still print 200
        {"FAKE_PING": "502"},
    ],
    ids=["login-502", "login-curl-exit-28", "ping-502"],
)
def test_rollback_step1_fails_when_the_frontend_probes_are_not_200(
    sandbox: Sandbox, prefix: str, stub_env: dict[str, str]
) -> None:
    sandbox.write_overlay(sandbox.release_dir(SHA))
    _prepare_rollback(sandbox)
    block = _step1_block(sandbox)
    sandbox.log.write_text("", encoding="utf-8")
    result = sandbox.run(prefix + block, FAKE_NO_RECOVERY="1", **stub_env)
    assert result.returncode != 0
    calls = sandbox.calls()
    _index(calls, "--force-recreate --wait frontend")
    assert any("/login" in c for c in calls)
    assert any("/api/method/ping" in c for c in calls) == ("FAKE_PING" in stub_env)


@needs_bash
def test_image_assertion_passes_when_every_service_runs_its_configured_image(
    sandbox: Sandbox,
) -> None:
    result = sandbox.run("if assert_images; then echo ASSERT_OK; else echo ASSERT_FAILED; fi\n")
    assert "ASSERT_OK" in result.stdout, result.stdout + result.stderr


@needs_bash
def test_image_assertion_names_a_stale_one_shot(sandbox: Sandbox) -> None:
    sandbox.set_image("configurator", STALE_IMAGE_ID)
    result = sandbox.run("if assert_images; then echo ASSERT_OK; else echo ASSERT_FAILED; fi\n")
    assert "ASSERT_FAILED" in result.stdout
    assert "image mismatch: configurator" in result.stderr
    assert "backend" not in result.stderr


MAIN_START = 'say "mode: '


@needs_bash
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("FRONT_HEALTH_MAX_TIME", "0"),
        ("FRONT_DISCOVERY_MAX_TIME", "0"),
        ("FRONT_HEALTH_ATTEMPTS", "many"),
        ("FRONT_HEALTH_INTERVAL", "-1"),
    ],
)
def test_bad_frontend_setting_is_refused_at_preflight_before_any_change(
    sandbox: Sandbox, name: str, value: str
) -> None:
    # Opus N1: the run body (from its first say) runs past the source-only hook, with the stubs.
    sandbox.write_overlay(sandbox.release_dir(OLD_SHA))
    before = sandbox.compose.read_text(encoding="utf-8")
    (sandbox.acc / "refresh").mkdir()
    body = MAIN_START + TEXT.split(MAIN_START, 1)[1]
    main = sandbox.root / "main-body.sh"
    main.write_text(body, encoding="utf-8")
    result = sandbox.run(f'source "{main.as_posix()}"\n', **{name: value})
    assert result.returncode != 0
    assert "REFUSED: invalid FRONT_HEALTH_* setting" in result.stderr
    assert name in result.stderr
    changed = [c for c in sandbox.calls() if re.search(r" up | backup| migrate|config -q|cp ", c)]
    assert changed == [], changed
    assert sandbox.compose.read_text(encoding="utf-8") == before
    assert not (_snap_dir(sandbox) / "compose.acc-demo.yaml.before").exists()


@needs_bash
def test_step_d_compose_config_failure_after_the_repoint_goes_through_fail_changed(
    sandbox: Sandbox,
) -> None:
    # Sol other 2: a failing config -q after the repoint must print the rollback, not exit silently.
    sandbox.write_overlay(sandbox.release_dir(OLD_SHA))
    step_d = re.search(r"^act dc_run config -q \|\| fail_changed .*$", TEXT, re.M)
    assert step_d, "step d validates the overlay through fail_changed"
    result = sandbox.run("repoint_overlay\n" + step_d.group(0) + "\n", FAKE_CONFIG_FAIL="1")
    assert result.returncode != 0
    assert "compose config validation failed after repointing" in result.stderr
    assert "Pre-refresh snapshot" in result.stdout, "the rollback procedure is printed"
    assert f"source: {_new_src(sandbox)}" in sandbox.compose.read_text(encoding="utf-8")


def _step_g_mount_loop() -> str:
    """The step g loop that checks each app-mounting container's mount source."""
    start = TEXT.index('  for svc in "${MOUNT_SERVICES[@]}"; do\n    CID=')
    end = TEXT.index("\n  done\n", start) + len("\n  done\n")
    return TEXT[start:end]


@needs_bash
def test_step_g_mount_check_refuses_a_service_without_a_container(sandbox: Sandbox) -> None:
    # Opus N2: an empty container id must stop the run, not pass an empty mount comparison.
    sandbox.make_current()
    result = sandbox.run(_step_g_mount_loop(), NO_CID="backend")
    assert result.returncode != 0
    assert "backend container not found" in result.stderr
    assert "Pre-refresh snapshot" in result.stdout, "the rollback procedure is printed"


@needs_bash
def test_step_g_mount_check_passes_when_every_service_mounts_the_release(sandbox: Sandbox) -> None:
    sandbox.make_current()
    result = sandbox.run(_step_g_mount_loop())
    assert result.returncode == 0, result.stderr + result.stdout


@needs_bash
def test_a_failed_frontend_address_lookup_is_retried_on_the_next_attempt(
    sandbox: Sandbox,
) -> None:
    # Opus L1: one failed lookup must not fail the gate; the next attempt looks it up again.
    result = sandbox.run("frontend_health_gate\n", ACC_FRONTEND_URL="", FAKE_PORT_FAILS="1")
    assert result.returncode == 0, result.stderr + result.stdout
    assert "attempt 2 of 30" in result.stdout
    assert len(sandbox.curls()) == 2


@needs_bash
def test_frontend_address_lookup_is_bounded_by_its_own_setting(sandbox: Sandbox) -> None:
    result = sandbox.run(
        "frontend_health_gate\n", ACC_FRONTEND_URL="", FRONT_DISCOVERY_MAX_TIME="7"
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "timeout 7 dc_stub port frontend 8080" in sandbox.calls()


@needs_bash
def test_warns_when_the_live_backend_already_mounts_the_target(sandbox: Sandbox) -> None:
    # Opus N5: a warning, not a refusal: a retry after a partial run is legitimate.
    assert "\nwarn_if_prev_is_target\n" in TEXT, "step b calls the warning"
    assert TEXT.index('NEW_SRC="$REL/apps/ai_call_center"') < TEXT.index(
        "\nwarn_if_prev_is_target\n"
    )
    result = sandbox.run('PREV_SRC="$NEW_SRC"\nwarn_if_prev_is_target\n')
    assert result.returncode == 0, result.stderr
    assert "live backend already mounts the target release" in result.stderr
    assert "Use the snapshot from the run that first changed the overlay" in result.stderr


@needs_bash
def test_no_warning_when_the_live_backend_runs_an_earlier_release(sandbox: Sandbox) -> None:
    result = sandbox.run(f'PREV_SRC="{sandbox.release_dir(OLD_SHA)}"\nwarn_if_prev_is_target\n')
    assert result.returncode == 0, result.stderr
    assert "already mounts" not in result.stderr


@pytest.mark.parametrize("name", ["postcheck.py", "fixtures.py"])
def test_helper_python_files_compile(name: str) -> None:
    source = (REPO_ROOT / "deploy" / "refresh" / name).read_text(encoding="utf-8")
    compile(source, name, "exec")


# ---- realtime (socket.io) settings, deploy/README.md section 11


def test_realtime_steps_run_after_the_recreate_and_before_migrate() -> None:
    main_part = TEXT.split("# ---- d) repoint the overlay", 1)[1].split("# ---- e) migrate", 1)[0]
    converge = main_part.index("\nconverge_app_services\n")
    common = main_part.index("\napply_realtime_common\n")
    site = main_part.index("\napply_realtime_site\n")
    assert converge < common < site


def test_postcheck_gets_the_published_port() -> None:
    assert '-e PUBLIC_HTTP_PORT="$PUBLIC_HTTP_PORT"' in _function("run_py")
    assert re.search(r'^PUBLIC_HTTP_PORT=""', TEXT, re.M)


def test_missing_realtime_helper_is_refused_at_preflight() -> None:
    assert 'REALTIME_CONF="$REFRESH_DIR/realtime_conf.py"' in TEXT
    gate_at = TEXT.index('[ -r "$REALTIME_CONF" ] || gate')
    assert gate_at < TEXT.index("# ---- a) the target must be on origin/main")
    assert gate_at > TEXT.index("# ---- 0. preflights")


@needs_bash
def test_realtime_common_already_set_changes_nothing(sandbox: Sandbox) -> None:
    result = sandbox.run(_rt("apply_realtime_common\n"))
    assert result.returncode == 0, result.stderr + result.stdout
    assert "already set" in result.stdout
    calls = sandbox.calls()
    assert not any("set-config" in c for c in calls), calls
    assert not any("--force-recreate" in c for c in calls), calls
    assert sandbox.curls() == []


@needs_bash
def test_realtime_common_written_then_websocket_then_frontend_recreated(
    sandbox: Sandbox,
) -> None:
    sandbox.write_common({"socketio_port": 9000})
    result = sandbox.run(_rt("apply_realtime_common\n"))
    assert result.returncode == 0, result.stderr + result.stdout
    calls = sandbox.calls()
    host_at = _index(calls, "exec -T backend bench set-config -g webserver_host backend")
    port_at = _index(calls, "exec -T backend bench set-config -gp webserver_port 8000")
    websocket_at = _index(calls, "--force-recreate --wait websocket")
    frontend_at = _index(calls, "--force-recreate --wait frontend")
    assert host_at < port_at < websocket_at < frontend_at
    assert len(sandbox.curls()) == 2, "the frontend health check runs after the recreate"
    assert not any("socketio_port" in c for c in calls if "set-config" in c)


@needs_bash
def test_realtime_site_port_set_to_the_published_port(sandbox: Sandbox) -> None:
    sandbox.write_site({})
    result = sandbox.run(_rt('apply_realtime_site\necho "public=$PUBLIC_HTTP_PORT"\n'))
    assert result.returncode == 0, result.stderr + result.stdout
    assert "public=8090" in result.stdout
    _index(
        sandbox.calls(),
        "exec -T backend bench --site demo-clinic.localhost set-config -p socketio_port 8090",
    )


@needs_bash
@pytest.mark.parametrize("stored", [8090, "8090"])
def test_realtime_site_port_already_set_is_left_alone(sandbox: Sandbox, stored: object) -> None:
    sandbox.write_site({"socketio_port": stored})
    result = sandbox.run(_rt("apply_realtime_site\n"))
    assert result.returncode == 0, result.stderr + result.stdout
    assert not any("set-config" in c for c in sandbox.calls())


@needs_bash
@pytest.mark.parametrize("published", ["0.0.0.0:80", "[::]:443"])
def test_realtime_site_port_not_needed_on_80_or_443(sandbox: Sandbox, published: str) -> None:
    sandbox.write_site({})
    result = sandbox.run(_rt("apply_realtime_site\n"), FAKE_PORT=published)
    assert result.returncode == 0, result.stderr + result.stdout
    assert not any("set-config" in c for c in sandbox.calls())


@needs_bash
def test_realtime_site_port_unknown_published_port_warns(sandbox: Sandbox) -> None:
    sandbox.write_site({})
    body = 'apply_realtime_site\necho "public=[$PUBLIC_HTTP_PORT]"\n'
    result = sandbox.run(_rt(body), FAKE_PORT_FAILS="1")
    assert result.returncode == 0, result.stderr + result.stdout
    assert "socketio_port is not managed" in result.stderr
    assert "public=[]" in result.stdout
    assert not any("set-config" in c for c in sandbox.calls())


@needs_bash
def test_realtime_site_port_invalid_published_port_fails_with_rollback(sandbox: Sandbox) -> None:
    sandbox.write_site({})
    result = sandbox.run(_rt("apply_realtime_site\n"), FAKE_PORT="127.0.0.1:http")
    assert result.returncode != 0
    assert "cannot plan the site's socketio_port" in result.stderr
    assert "Pre-refresh snapshot" in result.stdout, "the rollback procedure is printed"
    assert not any("set-config" in c for c in sandbox.calls())


# ---- behavioural: full runs of refresh.sh with the Flow layer
# (S1-14, deploy/README.md section 8 and 14)
#
# Real refresh.sh, real git (a temporary repository is the source), real python3 (the test
# interpreter), and fake compose wrapper, docker, curl and flock on PATH.
# Every call is logged; the state directory answers the wrapper.

FLOW_SITE = "demo-clinic.localhost"
FLOW_PROJECT = "acc-demo"
FLOW_REDIS_URL = "redis://redis-queue:6379"
FLOW_REDIS_HASH = hashlib.sha256(("FLOW_REDIS_URL=" + FLOW_REDIS_URL).encode()).hexdigest()
FLOW_IMAGE_SERVICES = (
    "configurator",
    "backend",
    "queue-short",
    "queue-long",
    "scheduler",
    "websocket",
    "frontend",
)

FLOW_FAKE_WRAPPER = (
    r"""#!/usr/bin/env bash
# Test double for the compose wrapper (dc.sh) of acc-demo. Logs every call; answers from $STATE.
S="$STATE"
echo "dc $*" >> "$STUB_LOG"
daemon_up() { grep -qs "flow server running" "$S"/status-*; }
url_loopback() { case "$(cat "$S/url")" in *127.0.0.1*|*localhost*) return 0 ;; esac; return 1; }
cmd="$1"; shift
case "$cmd" in
  config)
    case "$1" in
      --services) cat "$S/services" ;;
      --format) cat "$S/config.json" ;;
    esac
    exit 0 ;;
  port) echo "0.0.0.0:8090"; exit 0 ;;
  ps)
    svc="${*: -1}"
    if [ -e "$S/absent-$svc" ]; then exit 0; fi
    echo "cid-$svc"; exit 0 ;;
  up)
    new=$(cat "$S/new-src")
    for svc in "$@"; do
      case "$svc" in
        configurator)
          echo "$new" > "$S/mnt-src-$svc"; echo "exited 0" > "$S/state-$svc" ;;
        backend|queue-short|queue-long|scheduler|websocket)
          echo "$new" > "$S/mnt-src-$svc"; echo "running" > "$S/state-$svc" ;;
        frontend)
          echo "running" > "$S/state-$svc" ;;
        flow-server)
          echo "acc-demo_flow-runtime" > "$S/mnt-flow-flow-server"
          echo "running healthy" > "$S/hstatus-flow-server"
          echo "running" > "$S/state-flow-server"
          for s in backend queue-short queue-long scheduler flow-server; do
            echo "flow server running on /x/flow.sock · sites: $(cat "$S/site")" > "$S/status-$s"
          done ;;
      esac
      case "$svc" in
        backend|queue-short|queue-long|scheduler)
          if [ -e "$S/flow-layer" ]; then echo "acc-demo_flow-runtime" > "$S/mnt-flow-$svc"; fi ;;
      esac
    done
    exit 0 ;;
  stop|kill|rm) exit 0 ;;
  exec)
    [ "$1" = -T ] && shift
    svc=""; rest=(); found=0
    for a in "$@"; do
      if [ "$found" = 0 ]; then
        case "$a" in
          backend|configurator|flow-server|queue-short|queue-long|scheduler|websocket|"""
    r"""frontend|redis-queue) svc="$a"; found=1 ;;
        esac
      else
        rest+=("$a")
      fi
    done
    args="${rest[*]}"
    case "$args" in
      *set-config*)
        key="${rest[-2]}"; val="${rest[-1]}"
        case "$key" in
          flow_server_manager) echo "$val" > "$S/mgr" ;;
          flow_server_url) echo "$val" > "$S/url" ;;
          ai_call_center_flow_pilot_enabled) echo "$val" > "$S/pilot" ;;
        esac
        exit 0 ;;
      *common_site_config.json*)
        printf '{"redis_queue": "%s", "webserver_host": "backend","""
    r""" "webserver_port": 8000, "flow_server_manager": "%s","""
    r""" "flow_server_url": "%s"}\n' \
          "$REDIS_URL" "$(cat "$S/mgr")" "$(cat "$S/url")"
        exit 0 ;;
      *site_config.json*) echo '{"socketio_port": 8090}'; exit 0 ;;
      *env/bin/python*) echo '@@JSON@@{"ok": true, "mode": "verify", "checks": [], "state": {}}';"""
    r""" exit 0 ;;
      *"execute"*"activity"*) cat "$S/activity.json"; exit 0 ;;
      *"execute"*"migrate"*)
        # Modelled on flow_cutover.migrate (see the cutover test): inventory refuses nothing;"""
    r""" apply checks the URL and
        # the daemon in the real order, then rewrites the loopback callback once.
        if [[ "$args" == *True* ]]; then
          if url_loopback; then echo '{"status": "not_configured"}'
          elif daemon_up; then echo '{"status": "refused", "reason": "daemon_running"}'
          elif [ "$(cat "$S/callback")" = loopback ]; then cat "$S/migrate-apply.json";"""
    r""" echo migrated > "$S/callback"
          else echo '{"status": "nothing_to_do"}'; fi
        else
          if [ "$(cat "$S/callback")" = loopback ]; then cat "$S/migrate-dry.json";"""
    r""" else cat "$S/inv-migrated.json"; fi
        fi
        exit 0 ;;
      *"execute"*"verify_sessions"*) cat "$S/verify.json"; exit 0 ;;
      *"flow-server status"*) cat "$S/status-$svc" 2>/dev/null ||"""
    r""" echo "flow server not running"; exit 0 ;;
      *"flow-server stop"*)
        if [ ! -e "$S/stuck-$svc" ]; then echo "flow server not running" > "$S/status-$svc"; fi
        exit 0 ;;
      *daemon.pid*) echo 4242; exit 0 ;;
      *sha256sum*) cat "$S/redis-daemon-hash"; exit 0 ;;
      *scheduler\ status*) echo "Scheduler is enabled for site $(cat "$S/site")"; exit 0 ;;
      *database.sql.gz*) echo "/home/frappe/frappe-bench/sites/$(cat "$S/site")/"""
    r"""private/backups/20261218T000000Z-database.sql.gz"; exit 0 ;;
      *bench\ --site*migrate*)
        if [ -e "$S/migrate-fail" ]; then echo "migrate failed (test)" >&2; exit 1; fi
        exit 0 ;;
      *) exit 0 ;;
    esac ;;
  *) exit 0 ;;
esac
"""
)

FLOW_FAKE_DOCKER = r"""#!/usr/bin/env bash
# Test double for docker: inspect, cp, wait and image inspect, answered from $STATE.
S="$STATE"
echo "docker $*" >> "$STUB_LOG"
case "$1" in
  wait) echo 0; exit 0 ;;
  cp) for last; do :; done; printf 'x' > "$last"; exit 0 ;;
  image) echo "sha256:aa"; exit 0 ;;
  inspect)
    svc="${2#cid-}"; fmt="$4"
    case "$fmt" in
      *ExitCode*) cat "$S/state-$svc" 2>/dev/null ;;
      *Health*) cat "$S/hstatus-$svc" 2>/dev/null || echo "running no-healthcheck" ;;
      *Mounts*)
        case "$fmt" in
          *apps/ai_call_center*) cat "$S/mnt-src-$svc" 2>/dev/null ;;
          *flow-server*) cat "$S/mnt-flow-$svc" 2>/dev/null ;;
          *) echo "$(cat "$S/project")_sites" ;;
        esac ;;
      *Image*) echo "sha256:aa" ;;
      *) cut -d ' ' -f 1 "$S/state-$svc" 2>/dev/null ;;
    esac
    exit 0 ;;
  *) exit 0 ;;
esac
"""

FLOW_FAKE_CURL = "#!/usr/bin/env bash\necho 200\nexit 0\n"
FLOW_FAKE_FLOCK = "#!/usr/bin/env bash\nexit 0\n"
FLOW_SHIM_PYTHON3 = '#!/bin/sh\nexec "{interp}" "$@"\n'


def _exec_file(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")
    path.chmod(0o755)


class FlowRefreshStack:
    """A temporary acc-demo.

    Contains dc.sh, the overlay, the refresh directory, a git repository as origin, and state.
    """

    def __init__(self, root: Path, *, layer: bool = True, manager: str = "local") -> None:
        self.root = root
        self.acc = root / "acc-demo"
        self.state = root / "state"
        self.bin = root / "bin"
        self.repo = root / "repo"
        self.refresh_dir = self.acc / "refresh"
        for path in (self.acc, self.state, self.bin, self.refresh_dir, self.repo):
            path.mkdir(parents=True)
        self.log = root / "calls.log"
        self.log.write_text("", encoding="utf-8")
        self.target = self._make_repo()
        self.new_src = (self.acc / "releases" / self.target / "apps" / "ai_call_center").as_posix()
        # The previously live source, a release tree: the overlay gets exactly one ACC source line.
        self.old_src = (self.acc / "releases" / OLD_SHA / "apps" / "ai_call_center").as_posix()
        self.wrapper = self.acc / "dc.sh"
        _exec_file(self.wrapper, FLOW_FAKE_WRAPPER)
        _exec_file(self.bin / "docker", FLOW_FAKE_DOCKER)
        _exec_file(self.bin / "curl", FLOW_FAKE_CURL)
        _exec_file(self.bin / "flock", FLOW_FAKE_FLOCK)
        interp = sys.executable.replace("\\", "/")
        _exec_file(self.bin / "python3", FLOW_SHIM_PYTHON3.format(interp=interp))
        (self.acc / "compose.acc-demo.yaml").write_text(_overlay(self.old_src), encoding="utf-8")
        shutil.copy(REALTIME_CONF, self.refresh_dir / "realtime_conf.py")
        shutil.copy(
            REPO_ROOT / "deploy" / "lib" / "flow_cutover.sh",
            self.refresh_dir / "flow_cutover.sh",
        )
        shutil.copy(
            REPO_ROOT / "deploy" / "refresh" / "postcheck.py",
            self.refresh_dir / "postcheck.py",
        )
        self._write_state(layer=layer, manager=manager)

    def _make_repo(self) -> str:
        def git(*args: str) -> str:
            return subprocess.run(  # noqa: S603
                [  # noqa: S607 (git from PATH: the test needs the system git)
                    "git",
                    "-c",
                    "user.name=test",
                    "-c",
                    "user.email=test@example.test",
                    "-C",
                    self.repo.as_posix(),
                    *args,
                ],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

        git("init", "-q")
        git("symbolic-ref", "HEAD", "refs/heads/main")
        (self.repo / "apps" / "ai_call_center").mkdir(parents=True)
        (self.repo / "apps" / "ai_call_center" / "__init__.py").write_text("", encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "-m", "release")
        git("remote", "add", "origin", self.repo.as_posix())
        return git("rev-parse", "HEAD")

    def _write_state(self, *, layer: bool, manager: str) -> None:
        def put(name: str, text: str) -> None:
            (self.state / name).write_text(text, encoding="utf-8")

        services = [
            "backend",
            "queue-short",
            "queue-long",
            "scheduler",
            "websocket",
            "frontend",
            "configurator",
            "db",
        ]
        if layer:
            services.append("flow-server")
            put("flow-layer", "1\n")
        put("services", "\n".join(services) + "\n")
        image = {"image": "ai-call-center-frappe:v16.56.0"}
        service_map = dict.fromkeys((*FLOW_IMAGE_SERVICES, "flow-server"), image)
        put("config.json", json.dumps({"name": FLOW_PROJECT, "services": service_map}) + "\n")
        put("project", FLOW_PROJECT + "\n")
        put("site", FLOW_SITE + "\n")
        put("new-src", self.new_src + "\n")
        put("mgr", manager + "\n")
        put("url", "http://127.0.0.1:8000\n")
        put("pilot", "1\n")
        put("redis-daemon-hash", FLOW_REDIS_HASH + "\n")
        put(
            "activity.json",
            json.dumps(
                {"running": 0, "paused": 0, "daemon": "down", "pilot": True, "paused_runs": []}
            )
            + "\n",
        )
        put(
            "migrate-dry.json",
            json.dumps(
                {
                    "status": "dry_run",
                    "target_host": "backend:8000",
                    "to_rewrite": [
                        {
                            "sid": "S0",
                            "rel": "private/flow/sessions/p/S0.meta.json",
                            "old_host": "127.0.0.1:8000",
                            "new_host": "backend:8000",
                        }
                    ],
                    "current": [],
                    "other_host": [],
                    "no_callback": [],
                    "unreadable": [],
                }
            )
            + "\n",
        )
        put(
            "migrate-apply.json",
            json.dumps(
                {
                    "status": "applied",
                    "counts": {"rewritten": 1},
                    "sids": ["S0"],
                    "backup": "private/backups/flow-callback-migration-20261218T000000Z",
                    "manifest": "private/backups/flow-callback-migration-20261218T000000Z/"
                    "manifest.json",
                }
            )
            + "\n",
        )
        put(
            "verify.json",
            json.dumps(
                {
                    "status": "checked",
                    "sessions": {
                        "S0": {"load": "loaded", "callback_host": "backend:8000", "sync": "synced"}
                    },
                }
            )
            + "\n",
        )
        put("callback", "loopback\n")
        inv_migrated = {
            "status": "dry_run",
            "target_host": "backend:8000",
            "to_rewrite": [],
            "current": ["S0"],
            "other_host": [],
            "no_callback": [],
            "unreadable": [],
        }
        put("inv-migrated.json", json.dumps(inv_migrated) + "\n")
        put("status-backend", f"flow server running on /x/flow.sock · sites: {FLOW_SITE}\n")
        for svc in services:
            put(f"state-{svc}", "running\n")
            put(f"mnt-src-{svc}", self.old_src + "\n")
        put("state-configurator", "exited 0\n")
        put("img-backend", "sha256:aa\n")

    def set_activity(self, **fields: object) -> None:
        data = {
            "running": 0,
            "paused": 0,
            "daemon": "down",
            "pilot": True,
            "paused_runs": [],
            "running_runs": [],
        }
        data.update(fields)
        (self.state / "activity.json").write_text(json.dumps(data) + "\n", encoding="utf-8")

    def run(self, *extra: str, **env: str) -> subprocess.CompletedProcess[str]:
        assert BASH is not None
        environ = dict(os.environ)
        environ["PATH"] = f"{self.bin.as_posix()}{os.pathsep}{environ.get('PATH', '')}"
        environ.update(
            {
                "STATE": self.state.as_posix(),
                "STUB_LOG": self.log.as_posix(),
                "REDIS_URL": FLOW_REDIS_URL,
                "ACC_DEMO_DIR": self.acc.as_posix(),
                "ACC_REPO_DIR": self.repo.as_posix(),
                "ACC_REFRESH_DIR": self.refresh_dir.as_posix(),
                "ACC_FRONTEND_URL": "http://127.0.0.1:8090",
                "FRONT_HEALTH_INTERVAL": "0",
                "FLOW_DRAIN_INTERVAL": "0",
                "FLOW_DRAIN_MAX_SECONDS": "5",
            }
        )
        environ.update(env)
        return subprocess.run(  # noqa: S603
            [
                BASH,
                SCRIPT.as_posix(),
                self.target,
                "--live-sha",
                self.target,
                "--mem-floor-mib",
                "1",
                *extra,
            ],
            env=environ,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )

    def calls(self) -> list[str]:
        lines = self.log.read_text(encoding="utf-8").splitlines()
        return [line for line in lines if line.startswith("dc ")]

    def index(self, fragment: str) -> int:
        matches = [i for i, call in enumerate(self.calls()) if fragment in call]
        assert matches, f"no compose call contains {fragment!r}"
        return matches[0]

    def mgr(self) -> str:
        return (self.state / "mgr").read_text(encoding="utf-8").strip()


@pytest.fixture
def flow_stack(tmp_path: Path) -> FlowRefreshStack:
    return FlowRefreshStack(tmp_path)


needs_git = pytest.mark.skipif(
    shutil.which("git") is None, reason="git is needed for the source repository"
)


@needs_bash
@needs_git
def test_no_layer_refresh_runs_without_any_flow_step(tmp_path: Path) -> None:
    stack = FlowRefreshStack(tmp_path, layer=False, manager="local")
    result = stack.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Flow layer absent: Flow ownership unchanged (manager=local)" in result.stdout
    flow_calls = [
        c for c in stack.calls() if "flow-server" in c or "flow_server" in c or "flow_cutover" in c
    ]
    assert flow_calls == [], flow_calls
    assert stack.mgr() == "local"
    evidence = sorted((stack.acc / "evidence").glob("refresh-*.txt"))
    assert evidence, "the evidence file is written"
    evidence_text = evidence[-1].read_text(encoding="utf-8")
    assert "flow: layer absent, unchanged (manager=local)" in evidence_text


@needs_bash
@needs_git
def test_supervisor_without_the_layer_is_refused_before_any_change(tmp_path: Path) -> None:
    stack = FlowRefreshStack(tmp_path, layer=False, manager="supervisor")
    result = stack.run()
    assert result.returncode != 0
    assert "no daemon would run" in result.stderr
    assert not any("backup" in c or " up " in c for c in stack.calls()), "no backup and no recreate"
    assert stack.mgr() == "supervisor"


@needs_bash
@needs_git
def test_flow_steps_run_in_the_documented_order_with_the_layer(
    flow_stack: FlowRefreshStack,
) -> None:
    result = flow_stack.run()
    assert result.returncode == 0, result.stdout + result.stderr
    order = [
        "set-config ai_call_center_flow_pilot_enabled 0",
        "flow-server stop",
        "--force-recreate --wait backend",
        "set-config -g flow_server_manager supervisor",
        '"apply": True',
        "--force-recreate --wait flow-server",
        "bench --site demo-clinic.localhost migrate",
        "set-config ai_call_center_flow_pilot_enabled 1",
    ]
    positions = [flow_stack.index(fragment) for fragment in order]
    assert positions == sorted(positions), positions
    evidence = sorted((flow_stack.acc / "evidence").glob("refresh-*.txt"))
    assert "flow: layer present" in evidence[-1].read_text(encoding="utf-8")
    assert flow_stack.mgr() == "supervisor"
    assert (flow_stack.state / "pilot").read_text(encoding="utf-8").strip() == "1"


@needs_bash
@needs_git
def test_drain_timeout_names_the_running_runs_and_leaves_the_pilot_off(
    flow_stack: FlowRefreshStack,
) -> None:
    flow_stack.set_activity(running=1, daemon="answering", running_runs=["RUN-7"])
    result = flow_stack.run(FLOW_DRAIN_MAX_SECONDS="0")
    combined = result.stdout + result.stderr
    assert result.returncode != 0
    assert "Running Flow runs still open: RUN-7" in combined
    assert "drain timed out" in combined
    calls = flow_stack.calls()
    assert any("set-config ai_call_center_flow_pilot_enabled 0" in c for c in calls)
    assert not any("set-config ai_call_center_flow_pilot_enabled 1" in c for c in calls)
    assert not any("flow-server stop" in c or " up " in c for c in calls), (
        "nothing changes after a drain timeout"
    )
    assert flow_stack.mgr() == "local"


@needs_bash
@needs_git
def test_a_failure_after_the_change_prints_the_flow_rollback_first(
    flow_stack: FlowRefreshStack,
) -> None:
    (flow_stack.state / "migrate-fail").write_text("", encoding="utf-8")
    result = flow_stack.run()
    assert result.returncode != 0
    out = result.stdout
    flow_at = out.index("FLOW (the flow-server layer is in use)")
    overlay_at = out.index("OVERLAY steps (after the Flow steps):")
    repoint_at = out.index("1. Repoint the overlay")
    assert flow_at < overlay_at < repoint_at
    # The backup step names the .before file earlier; compare inside the printed rollback only.
    assert flow_at < out.index("rm -s -f flow-server", flow_at) < overlay_at
    assert out.index("compose.acc-demo.yaml.before", overlay_at) > overlay_at


# ---- Hub header overlay (deploy/hub-https/RUNBOOK.md, section 3a(b))
#
# refresh.sh and create-site.sh carry the same block (BEGIN/END markers). It sets
# HDR_OVERLAY_ARGS to either nothing or "-f <overlay>". refresh.sh sends every compose call
# through dc_run; create-site.sh appends the args to FRAPPE_COMPOSE. The tests run the real
# text of both blocks.

HDR_BEGIN = "# BEGIN hub-https header overlay"
HDR_END = "# END hub-https header overlay"
HDR_OVERLAY_REL = Path("acc-hub-https") / "compose.nginx-header.yaml"
CREATE_SITE_TEXT = (REPO_ROOT / "deploy" / "create-site.sh").read_text(encoding="utf-8")


def _hdr_block(text: str) -> str:
    """The shared overlay block, markers included, exactly as one script carries it."""
    assert text.count(HDR_BEGIN) == 1 and text.count(HDR_END) == 1
    body = text.split(HDR_BEGIN, 1)[1].split(HDR_END, 1)[0]
    return HDR_BEGIN + body + HDR_END + "\n"


def _write_hdr_overlay(home: Path) -> Path:
    path = home / HDR_OVERLAY_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("services: {}\n", encoding="utf-8")
    return path


def _compose_calls(sandbox: Sandbox) -> list[str]:
    return [line for line in sandbox.calls() if line.startswith("dc ")]


def test_header_overlay_block_is_identical_in_refresh_and_create_site() -> None:
    assert _hdr_block(TEXT) == _hdr_block(CREATE_SITE_TEXT)
    flow_cutover = (REPO_ROOT / "deploy" / "flow-cutover.sh").read_text(encoding="utf-8")
    assert _hdr_block(TEXT) == _hdr_block(flow_cutover)


def test_compose_calls_all_go_through_the_overlay_wrapper() -> None:
    # A bare "$DC" call would bypass the overlay. Exempt: the wrapper itself, printf dry-run lines,
    # and the "Never run" line of the printed rollback.
    bare = [
        line
        for line in TEXT.splitlines()
        if '"$DC"' in line
        and "dc_run() {" not in line
        and "printf" not in line
        and "HDR_OVERLAY_ARGS" not in line
        and "Never run" not in line
    ]
    assert bare == [], bare


@needs_bash
def test_header_overlay_is_in_every_compose_call_when_present(sandbox: Sandbox) -> None:
    _write_hdr_overlay(sandbox.home)
    sandbox.write_overlay(sandbox.release_dir(OLD_SHA))
    result = sandbox.run("recreate_app_services\n")
    assert result.returncode == 0, result.stderr + result.stdout
    calls = _compose_calls(sandbox)
    assert any("--force-recreate" in line and "frontend" in line for line in calls), calls
    # Git Bash reports $HOME as /tmp/..., so the path is matched by its relative suffix.
    suffix = HDR_OVERLAY_REL.as_posix()
    assert [line for line in calls if "-f " not in line or suffix not in line] == [], calls


@needs_bash
def test_header_overlay_is_absent_from_compose_calls_when_missing(sandbox: Sandbox) -> None:
    sandbox.write_overlay(sandbox.release_dir(OLD_SHA))
    result = sandbox.run("recreate_app_services\n")
    assert result.returncode == 0, result.stderr + result.stdout
    calls = _compose_calls(sandbox)
    assert calls, "the recreate made compose calls"
    assert not any("compose.nginx-header" in line or "acc-hub-https" in line for line in calls)
    assert "hub-https header overlay present" not in result.stdout + result.stderr


@needs_bash
def test_header_notice_names_the_file_and_prints_no_path(sandbox: Sandbox) -> None:
    _write_hdr_overlay(sandbox.home)
    result = sandbox.run("true\n")
    assert result.returncode == 0, result.stderr
    out = result.stdout + result.stderr
    assert "compose.nginx-header.yaml" in out
    assert sandbox.home.as_posix() not in out and str(sandbox.home) not in out


def _run_create_site_overlay(home: Path) -> subprocess.CompletedProcess[str]:
    """create-site.sh overlay block and its append line, run with a stand-in FRAPPE_COMPOSE."""
    assert BASH is not None
    append = 'FRAPPE_COMPOSE+=("${HDR_OVERLAY_ARGS[@]}")'
    assert append in CREATE_SITE_TEXT
    body = (
        "set -euo pipefail\n"
        'FRAPPE_COMPOSE=(docker compose -p frappe -f "/base/compose.yaml")\n'
        + _hdr_block(CREATE_SITE_TEXT)
        + append
        + "\n"
        + 'printf "%s\\n" "${FRAPPE_COMPOSE[@]}"\n'
    )
    env = dict(os.environ)
    env["HOME"] = home.as_posix()
    return subprocess.run(  # noqa: S603
        [BASH, "-c", body], env=env, capture_output=True, text=True, timeout=60, check=False
    )


@needs_bash
def test_create_site_adds_the_overlay_to_its_compose_list_when_present(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write_hdr_overlay(home)
    result = _run_create_site_overlay(home)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[-2] == "-f" and lines[-1].endswith(HDR_OVERLAY_REL.as_posix()), lines
    assert "compose.nginx-header.yaml" in result.stdout
    # The compose args carry the full path by design; the log lines before them must not.
    assert home.as_posix() not in "\n".join(lines[:-2])


@needs_bash
def test_create_site_leaves_the_compose_list_alone_when_missing(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    result = _run_create_site_overlay(home)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[-1] == "/base/compose.yaml", lines
    assert "compose.nginx-header" not in result.stdout


# ---- Demo Wren edge overlay (deploy/README.md section 13)
#
# The overlay file is tracked, so its presence says nothing about the stack. It belongs in the
# Demo's own compose wrapper (dc.sh), never added by a script because it exists. create-site.sh
# builds its own compose list, so it takes an explicit opt-in: WREN_FRONTEND_OVERLAY=1.


@pytest.mark.parametrize("name", ["refresh.sh", "flow-cutover.sh"])
def test_wrapper_scripts_add_nothing_about_wren(name: str) -> None:
    text = (REPO_ROOT / "deploy" / name).read_text(encoding="utf-8")
    assert "wren" not in text.lower()


def _wren_block(text: str) -> str:
    start = text.index("# The Demo Wren edge overlay")
    return text[start : text.index("\nfi\n", start) + len("\nfi\n")]


def _run_create_site_wren(tmp_path: Path, opt_in: str | None) -> subprocess.CompletedProcess[str]:
    """create-site.sh Wren block with a stand-in compose list; the overlay file exists."""
    assert BASH is not None
    repo = tmp_path / "repo"
    overlay = repo / "deploy" / "compose" / "compose.wren-frontend.yaml"
    overlay.parent.mkdir(parents=True)
    overlay.write_text("services: {}\n", encoding="utf-8")
    body = (
        "set -euo pipefail\n"
        f'REPO_ROOT="{repo.as_posix()}"\n'
        'FRAPPE_COMPOSE=(docker compose -p frappe -f "/base/compose.yaml")\n'
        + _wren_block(CREATE_SITE_TEXT)
        + 'printf "%s\\n" "${FRAPPE_COMPOSE[@]}"\n'
    )
    env = dict(os.environ)
    env.pop("WREN_FRONTEND_OVERLAY", None)
    if opt_in is not None:
        env["WREN_FRONTEND_OVERLAY"] = opt_in
    return subprocess.run(  # noqa: S603
        [BASH, "-c", body], env=env, capture_output=True, text=True, timeout=60, check=False
    )


def test_create_site_wren_overlay_is_added_before_the_first_compose_call() -> None:
    wren = CREATE_SITE_TEXT.index("# The Demo Wren edge overlay")
    assert CREATE_SITE_TEXT.index(HDR_END) < wren < CREATE_SITE_TEXT.index("backend() {")


@needs_bash
@pytest.mark.parametrize("opt_in", [None, "", "0"])
def test_create_site_without_opt_in_adds_nothing_about_wren(
    tmp_path: Path, opt_in: str | None
) -> None:
    result = _run_create_site_wren(tmp_path, opt_in)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == "/base/compose.yaml"
    assert "wren" not in result.stdout.replace(tmp_path.as_posix(), "").lower()


@needs_bash
def test_create_site_adds_the_wren_overlay_on_opt_in(tmp_path: Path) -> None:
    result = _run_create_site_wren(tmp_path, "1")
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[-2] == "-f", lines
    assert lines[-1].endswith("deploy/compose/compose.wren-frontend.yaml"), lines
    # The compose args carry the full path by design; the log lines before them must not.
    assert tmp_path.as_posix() not in "\n".join(lines[: lines.index("docker")])


# ---- P-124: the release tree is readable by the container user, also when an old tree is reused --


def _git_release_repo(root: Path) -> tuple[Path, str]:
    """A throwaway repository with an apps/ai_call_center tree, and the sha of its only commit."""
    repo = root / "repo"
    app = repo / "apps" / "ai_call_center" / "ai_call_center"
    app.mkdir(parents=True)
    (app / "__init__.py").write_text("__version__ = '0'\n", encoding="utf-8")
    (app / "hooks.py").write_text("def on_install():\n    return None\n", encoding="utf-8")
    git = ["git", "-C", repo.as_posix()]
    identity = ["-c", "user.name=fixture", "-c", "user.email=fixture@example.test"]
    subprocess.run([*git, "init", "-q"], check=True, capture_output=True)  # noqa: S603
    subprocess.run([*git, "add", "-A"], check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [*git, *identity, "commit", "-q", "-m", "fixture"], check=True, capture_output=True
    )
    head = subprocess.run(  # noqa: S603
        [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    )
    return repo, head.stdout.strip()


def _container_unreadable(rel: Path) -> list[str]:
    """Paths under the release tree that other users cannot read (files) or search (directories)."""
    bad: list[str] = []
    for path in [rel, *rel.rglob("*")]:
        need = (stat.S_IROTH | stat.S_IXOTH) if path.is_dir() else stat.S_IROTH
        if path.stat().st_mode & need != need:
            bad.append(path.relative_to(rel).as_posix() or ".")
    return bad


def _simulate_old_build_modes(rel: Path) -> None:
    """Owner-only modes, as a tree built under umask 077 is left."""
    for path in [rel, *rel.rglob("*")]:
        os.chmod(path, 0o700 if path.is_dir() else 0o600)


@needs_bash
@needs_git
def test_release_tree_built_under_umask_077_is_container_readable(
    sandbox: Sandbox, tmp_path: Path
) -> None:
    repo, sha = _git_release_repo(tmp_path)
    rel = sandbox.acc / "releases" / sha
    result = sandbox.run(
        f'umask 077\nbuild_release_tree "{sha}" "{rel.as_posix()}"\n'
        'printf "caller umask %s\\n" "$(umask)"\n'
        f'release_tree_readable "{rel.as_posix()}"\n',
        ACC_REPO_DIR=repo.as_posix(),
    )
    assert result.returncode == 0, result.stderr
    assert "caller umask 0077" in result.stdout, "the build must not change the caller's umask"
    assert _container_unreadable(rel) == []
    revision = (rel / "apps" / "ai_call_center" / "REVISION").read_text(encoding="utf-8")
    assert revision.strip() == sha


@needs_bash
@needs_git
def test_a_reused_tree_with_owner_only_modes_is_made_readable_and_still_verifies(
    sandbox: Sandbox, tmp_path: Path
) -> None:
    repo, sha = _git_release_repo(tmp_path)
    rel = sandbox.acc / "releases" / sha
    built = sandbox.run(
        f'umask 077\nbuild_release_tree "{sha}" "{rel.as_posix()}"\n', ACC_REPO_DIR=repo.as_posix()
    )
    assert built.returncode == 0, built.stderr
    _simulate_old_build_modes(rel)
    assert _container_unreadable(rel), "precondition: the old tree is not readable"
    reused = sandbox.run(
        f'build_release_tree "{sha}" "{rel.as_posix()}"\n'
        f'release_tree_readable "{rel.as_posix()}"\n',
        ACC_REPO_DIR=repo.as_posix(),
    )
    assert reused.returncode == 0, reused.stderr
    assert "already built and verified" in reused.stdout
    assert _container_unreadable(rel) == []


@needs_bash
@needs_git
def test_releases_folder_others_cannot_search_is_refused_before_any_change(
    sandbox: Sandbox, tmp_path: Path
) -> None:
    repo, sha = _git_release_repo(tmp_path)
    rel = sandbox.acc / "releases" / sha
    built = sandbox.run(
        f'umask 077\nbuild_release_tree "{sha}" "{rel.as_posix()}"\n', ACC_REPO_DIR=repo.as_posix()
    )
    assert built.returncode == 0, built.stderr
    _simulate_old_build_modes(rel)
    releases = sandbox.acc / "releases"
    os.chmod(releases, 0o700)
    result = sandbox.run(
        f'release_tree_readable "{rel.as_posix()}"\n', ACC_REPO_DIR=repo.as_posix()
    )
    assert result.returncode != 0
    assert "REFUSED" in result.stderr
    assert "releases" in result.stderr
    assert _container_unreadable(rel), "refusing must not change the tree"


def test_readability_is_proven_in_step_b_before_the_backup_and_recreate() -> None:
    proof = TEXT.index('release_tree_readable "$REL"')
    assert proof < TEXT.index("# ---- c) NEW pre-refresh backup")
    assert proof < TEXT.index("# ---- d) repoint the overlay")


@needs_bash
@needs_git
@pytest.mark.parametrize("tool", ["git", "tar", "sha256sum"])
def test_a_failing_archive_tar_or_checksum_stops_the_release_build(
    sandbox: Sandbox, tmp_path: Path, tool: str
) -> None:
    # Regression guard: each tool of the build is a shim that exits 1. The build must stop there,
    # print nothing after it and leave no release folder behind.
    repo, sha = _git_release_repo(tmp_path)
    shims = tmp_path / "failing-bin"
    shims.mkdir()
    shim = shims / tool
    shim.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    shim.chmod(0o755)
    rel = sandbox.acc / "releases" / sha
    result = sandbox.run(
        f'umask 077\nbuild_release_tree "{sha}" "{rel.as_posix()}"\nprintf "AFTER BUILD\\n"\n',
        ACC_REPO_DIR=repo.as_posix(),
        PATH=f"{shims.as_posix()}{os.pathsep}{os.environ.get('PATH', '')}",
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "AFTER BUILD" not in result.stdout
    assert "built and verified" not in result.stdout
    assert not rel.exists()


def _shim(directory: Path, name: str, body: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _readable_check_refused(result: subprocess.CompletedProcess[str]) -> bool:
    return result.returncode != 0 and "REFUSED" in result.stderr


@needs_bash
@needs_git
def test_a_directory_without_others_read_or_search_is_refused_even_when_chmod_does_nothing(
    sandbox: Sandbox, tmp_path: Path
) -> None:
    # Before the fix, -o precedence kept a directory without o+rx out of the find's output.
    repo, sha = _git_release_repo(tmp_path)
    rel = sandbox.acc / "releases" / sha
    built = sandbox.run(
        f'umask 077\nbuild_release_tree "{sha}" "{rel.as_posix()}"\n', ACC_REPO_DIR=repo.as_posix()
    )
    assert built.returncode == 0, built.stderr
    sub = rel / "apps" / "ai_call_center" / "ai_call_center"
    os.chmod(sub, 0o700)
    shims = tmp_path / "noop-chmod"
    _shim(shims, "chmod", "exit 0")
    result = sandbox.run(
        f'release_tree_readable "{rel.as_posix()}"\n',
        ACC_REPO_DIR=repo.as_posix(),
        PATH=f"{shims.as_posix()}{os.pathsep}{os.environ.get('PATH', '')}",
    )
    assert _readable_check_refused(result), result.stdout + result.stderr
    assert "running stack has not been changed" in result.stderr


@needs_bash
@needs_git
def test_a_find_that_fails_on_the_tree_refuses_and_is_not_read_as_nothing_bad(
    sandbox: Sandbox, tmp_path: Path
) -> None:
    repo, sha = _git_release_repo(tmp_path)
    rel = sandbox.acc / "releases" / sha
    built = sandbox.run(
        f'umask 077\nbuild_release_tree "{sha}" "{rel.as_posix()}"\n', ACC_REPO_DIR=repo.as_posix()
    )
    assert built.returncode == 0, built.stderr
    real_find = shutil.which("find")
    assert real_find is not None
    shims = tmp_path / "tree-find-fails"
    _shim(
        shims,
        "find",
        f'case "$*" in *{rel.as_posix()}*) exit 1 ;; esac\nexec {real_find} "$@"',
    )
    result = sandbox.run(
        f'release_tree_readable "{rel.as_posix()}"\n',
        ACC_REPO_DIR=repo.as_posix(),
        PATH=f"{shims.as_posix()}{os.pathsep}{os.environ.get('PATH', '')}",
    )
    assert _readable_check_refused(result), result.stdout + result.stderr
    assert "running stack has not been changed" in result.stderr


@needs_bash
@needs_git
def test_a_find_that_fails_on_the_releases_folder_refuses_and_is_not_read_as_searchable(
    sandbox: Sandbox, tmp_path: Path
) -> None:
    repo, sha = _git_release_repo(tmp_path)
    rel = sandbox.acc / "releases" / sha
    built = sandbox.run(
        f'umask 077\nbuild_release_tree "{sha}" "{rel.as_posix()}"\n', ACC_REPO_DIR=repo.as_posix()
    )
    assert built.returncode == 0, built.stderr
    real_find = shutil.which("find")
    assert real_find is not None
    shims = tmp_path / "releases-find-fails"
    _shim(shims, "find", f'case "$*" in *-maxdepth*) exit 1 ;; esac\nexec {real_find} "$@"')
    result = sandbox.run(
        f'release_tree_readable "{rel.as_posix()}"\n',
        ACC_REPO_DIR=repo.as_posix(),
        PATH=f"{shims.as_posix()}{os.pathsep}{os.environ.get('PATH', '')}",
    )
    assert _readable_check_refused(result), result.stdout + result.stderr
    assert "running stack has not been changed" in result.stderr
