"""Tests for deploy/refresh.sh: frontend, configurator, image IDs, overlay, rollback snapshot.

Static tests read the script. Behavioural tests source it with ACC_REFRESH_SOURCE_ONLY=1 and replace
docker, the compose wrapper, curl, timeout and python3 with bash functions, so no Docker is needed.
They need a POSIX bash (Git Bash, Cygwin, or Linux/macOS); they are skipped when none is found, or
when bash is WSL, whose paths differ.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "deploy" / "refresh.sh"
TEXT = SCRIPT.read_text(encoding="utf-8")

SHA = "9315479e370b4eb8c769ef97040fe3520fc1417d"
OLD_SHA = "cb1ee8fe5e9115045560dc7c471e725d14b5acdd"
ACC_REF = "ai-call-center-frappe:v16.56.0"
ACC_IMAGE_ID = "sha256:7be2fed2118a2a4621e6a0994c7fdc81b009c8e2caa49e3aaea7da987f5047a6"
STALE_IMAGE_ID = "sha256:d74791a6165af8a1aeaea34d413bace54a33f2fa0ed5c3b7b7a8cf659017955c"
SEVEN_IMAGE_SERVICES = {
    "backend",
    "scheduler",
    "queue-short",
    "queue-long",
    "websocket",
    "frontend",
    "configurator",
}


def _body(name: str) -> str:
    """The text of one top-level array or function call, used for ordering checks."""
    return TEXT.split(name, 1)[1]


def _array(name: str) -> list[str]:
    match = re.search(rf"^{name}=\(([^)]*)\)", TEXT, re.M)
    assert match, f"array {name} not found"
    return match.group(1).split()


def _bash() -> str | None:
    found = shutil.which("bash")
    if not found:
        return None
    probe = subprocess.run([found, "-c", "uname -s"], capture_output=True, text=True, check=False)  # noqa: S603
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
    recreate = TEXT.split("recreate_app_services() {", 1)[1].split("\n}\n", 1)[0]
    app_at = recreate.index('"${APP_SERVICES[@]}"')
    front_at = recreate.index('"$FRONT_SERVICE"')
    assert app_at < front_at, (
        "frontend must be recreated after backend, websocket and the other app services"
    )
    assert "--force-recreate" in recreate and "--wait" in recreate


def test_websocket_is_in_the_app_recreate_set() -> None:
    assert "websocket" in _array("APP_SERVICES")
    assert "websocket" not in _array("MOUNT_SERVICES")  # websocket has no ACC overlay mount


def test_configurator_is_a_one_shot_refreshed_first_and_not_waited_on_as_healthy() -> None:
    assert re.search(r"^CONFIG_SERVICE=configurator\b", TEXT, re.M)
    recreate = TEXT.split("recreate_app_services() {", 1)[1].split("\n}\n", 1)[0]
    config_at = recreate.index('"$CONFIG_SERVICE"')
    app_at = recreate.index('"${APP_SERVICES[@]}"')
    assert config_at < app_at, "the one-shot configurator runs before backend and websocket start"
    config_line = next(line for line in recreate.splitlines() if '"$CONFIG_SERVICE"' in line)
    assert "--wait" not in config_line, "a one-shot must never be waited on as healthy"
    assert "docker wait" in recreate, "the one-shot's exit status is read with docker wait"
    assert re.search(r'rc" = 0 \]', recreate), "a non-zero configurator exit must fail"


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


def test_frontend_health_is_bounded_and_exits_non_zero_on_failure() -> None:
    gate = TEXT.split("frontend_health_gate() {", 1)[1].split("\n}\n", 1)[0]
    assert 'seq 1 "$FRONT_HEALTH_ATTEMPTS"' in gate, "attempts are an explicit bounded loop"
    assert "while " not in gate and "until " not in gate
    assert "/login" in gate and "/api/method/ping" in gate
    assert "return 1" in gate
    assert '"$code_login" = 200' in gate and '"$code_ping" = 200' in gate
    recreate = TEXT.split("recreate_app_services() {", 1)[1].split("\n}\n", 1)[0]
    assert "frontend_health_gate ||" in recreate and "fail_changed" in recreate
    assert re.search(r"^FRONT_HEALTH_ATTEMPTS=\"\$\{FRONT_HEALTH_ATTEMPTS:-6\}\"", TEXT, re.M)


def test_overlay_rewrite_accepts_legacy_and_release_layouts() -> None:
    edit = TEXT.split("overlay_edit() {", 1)[1].split("\nPY\n", 1)[0]
    assert "/app/ai_call_center$" in edit, "legacy app/ layout"
    assert "/releases/" in edit and "/apps/ai_call_center$" in edit, "release-tree layout"
    assert "exactly one overlay source line" in edit


def test_rollback_snapshot_is_taken_before_the_overlay_is_changed() -> None:
    main_part = TEXT.split("# ---- c) NEW pre-refresh backup", 1)[1]
    assert "\nsnapshot_overlay_before\n" in main_part, "step c calls the snapshot"
    assert "\nrepoint_overlay\n" in main_part, "step d calls the repoint"
    assert main_part.index("\nsnapshot_overlay_before\n") < main_part.index("\nrepoint_overlay\n")
    snapshot_body = TEXT.split("snapshot_overlay_before() {", 1)[1].split("\n}\n", 1)[0]
    assert "PREV_SRC" in snapshot_body, "the saved copy names the previously live source"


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
  case "$1" in
    ps)
      local svc="${*: -1}"
      if [ -n "${NO_BACKEND:-}" ] && [ "$svc" = backend ]; then return 0; fi
      echo "cid-$svc"
      ;;
    config)
      if [ "$2" = --format ]; then cat "$STATE/config.json"; fi
      ;;
    port)
      echo "${FAKE_PORT:-127.0.0.1:8090}"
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
        *Mounts*) cat "$STATE/mnt-$svc" ;;
        *) cat "$STATE/img-$svc" ;;
      esac
      ;;
    image) echo "$ACC_IMAGE_ID" ;;
    wait) echo "${FAKE_WAIT_RC:-0}" ;;
  esac
  return 0
}
curl() {
  echo "curl ${*: -1}" >> "$STUB_LOG"
  case "${*: -1}" in
    */login) echo "${FAKE_LOGIN:-200}" ;;
    *) echo "${FAKE_PING:-200}" ;;
  esac
  return 0
}
timeout() { shift; "$@"; }
python3() { "$PY" "$@"; }
DC=dc_stub
"""

SERVICES_IMAGES = dict.fromkeys(SEVEN_IMAGE_SERVICES, ACC_REF)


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
        self.acc.mkdir(parents=True)
        self.state.mkdir()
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


@pytest.fixture
def sandbox(tmp_path: Path) -> Sandbox:
    return Sandbox(tmp_path)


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


@needs_bash
def test_failed_configurator_exit_refuses(sandbox: Sandbox) -> None:
    sandbox.write_overlay(sandbox.release_dir(OLD_SHA))
    result = sandbox.run("recreate_app_services\n", FAKE_WAIT_RC="1")
    assert result.returncode != 0
    assert "configurator exited" in result.stderr
    assert not any("--force-recreate --wait backend" in line for line in sandbox.calls())


@needs_bash
def test_frontend_health_gate_gives_up_after_bounded_attempts(sandbox: Sandbox) -> None:
    result = sandbox.run("frontend_health_gate\n", FAKE_LOGIN="502", FAKE_PING="502")
    assert result.returncode != 0
    assert "after 6 attempts" in result.stderr
    curls = [line for line in sandbox.calls() if line.startswith("curl ")]
    assert len(curls) == 12  # 6 attempts x (/login and /api/method/ping)


@needs_bash
def test_frontend_health_gate_passes_on_first_good_answer(sandbox: Sandbox) -> None:
    result = sandbox.run("frontend_health_gate\n")
    assert result.returncode == 0, result.stderr
    assert "attempt 1 of 6" in result.stdout
    assert len([line for line in sandbox.calls() if line.startswith("curl ")]) == 2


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


def _new_src(sandbox: Sandbox) -> str:
    return sandbox.release_dir(SHA)


def _snap_dir(sandbox: Sandbox) -> Path:
    return sandbox.acc / "snapshots" / "pre-refresh-test"


@pytest.mark.parametrize("name", ["postcheck.py", "fixtures.py"])
def test_helper_python_files_compile(name: str) -> None:
    source = (REPO_ROOT / "deploy" / "refresh" / name).read_text(encoding="utf-8")
    compile(source, name, "exec")
