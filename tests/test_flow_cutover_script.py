"""Tests for deploy/flow-cutover.sh and its library deploy/lib/flow_cutover.sh.

S1-14, deploy/README.md section 14.

Behavioural tests run the real script against a fake compose wrapper (a bash file that logs
every call and answers from a state directory), a fake `docker`, and small shims for `python3`
(the test interpreter) and `curl`. No Docker, no Frappe. They need a POSIX environment and are
skipped on Windows; CI runs them on Linux.
Static tests read the scripts and check for host-specific text, destructive verbs and the
rollback order.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "deploy" / "flow-cutover.sh"
LIB = REPO_ROOT / "deploy" / "lib" / "flow_cutover.sh"
SITE = "demo-clinic.localhost"
PROJECT = "acc-demo"
REDIS_URL = "redis://redis-queue:6379"
EXPECTED_REDIS_HASH = hashlib.sha256(("FLOW_REDIS_URL=" + REDIS_URL).encode()).hexdigest()
MANIFEST_REL = "private/backups/flow-callback-migration-20261218T000000Z/manifest.json"

FAKE_WRAPPER = (
    r"""#!/usr/bin/env bash
# Test double for the compose wrapper. Logs every call; answers from $STATE.
S="$STATE"
echo "dc $*" >> "$STUB_LOG"
daemon_up() { grep -qs "flow server running" "$S"/status-*; }
url_loopback() { case "$(cat "$S/url")" in *127.0.0.1*|*localhost*) return 0 ;; esac; return 1; }
# Skip overlay pairs (-f <file>) that the script puts before the subcommand.
while [ "${1:-}" = "-f" ]; do shift 2; done
cmd="$1"; shift
case "$cmd" in
  config)
    case "$1" in
      --services) cat "$S/services" ;;
      --format) printf '{"name": "%s"}\n' "$(cat "$S/project")" ;;
    esac
    exit 0 ;;
  port) echo "0.0.0.0:8090"; exit 0 ;;
  ps)
    svc="${*: -1}"
    if [ -e "$S/absent-$svc" ]; then exit 0; fi
    echo "cid-$svc"; exit 0 ;;
  up)
    for svc in "$@"; do
      case "$svc" in
        backend|queue-short|queue-long|scheduler)
          echo "$(cat "$S/project")_flow-runtime" > "$S/mnt-flow-$svc"
          echo "running" > "$S/state-$svc" ;;
        flow-server)
          echo "$(cat "$S/project")_flow-runtime" > "$S/mnt-flow-$svc"
          echo "running" > "$S/state-$svc"
          echo "running healthy" > "$S/hstatus-$svc"
          for s in backend queue-short queue-long scheduler flow-server; do
            echo "flow server running on /x/flow.sock · sites: $(cat "$S/site")" > "$S/status-$s"
          done ;;
      esac
    done
    exit 0 ;;
  exec)
    [ "$1" = -T ] && shift
    svc="$1"; shift
    case "$*" in
      *"set-config"*)
        key="${*: -2:1}"; val="${*: -1}"
        case "$key" in
          flow_server_manager) echo "$val" > "$S/mgr" ;;
          flow_server_url) echo "$val" > "$S/url" ;;
          ai_call_center_flow_pilot_enabled) echo "$val" > "$S/pilot" ;;
        esac
        exit 0 ;;
      *common_site_config.json*)
        printf '{"redis_queue": "%s", "flow_server_manager": "%s", "flow_server_url": "%s"}\n' \
          "$REDIS_URL" "$(cat "$S/mgr")" "$(cat "$S/url")"
        exit 0 ;;
      "test -d"*) [ ! -e "$S/no-site" ]; exit $? ;;
      *"execute"*"activity"*) cat "$S/activity.json"; exit 0 ;;
      *"execute"*"migrate"*)
        # Modelled on flow_cutover.migrate: the inventory (apply False) refuses nothing;"""
    r""" apply checks the URL and the
        # daemon in the same order as the real code, then rewrites the loopback callback once.
        if [[ "$*" == *True* ]]; then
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
      *"daemon.pid"*) echo 4242; exit 0 ;;
      *"sha256sum"*) cat "$S/redis-daemon-hash"; exit 0 ;;
      *) exit 0 ;;
    esac ;;
  stop|kill|rm) exit 0 ;;
  *) exit 0 ;;
esac
"""
)

FAKE_DOCKER = (
    r"""#!/usr/bin/env bash
# Test double for docker: only `docker inspect CID --format FMT`, answered from $STATE"""
    r""" by the format's content.
S="$STATE"
echo "docker $*" >> "$STUB_LOG"
[ "$1" = inspect ] || exit 0
svc="${2#cid-}"
fmt="$4"
case "$fmt" in
  *ExitCode*) cat "$S/state-$svc" 2>/dev/null ;;
  *Health*) cat "$S/hstatus-$svc" 2>/dev/null || echo "running none" ;;
  *Mounts*)
    case "$fmt" in
      *flow-server*) cat "$S/mnt-flow-$svc" 2>/dev/null ;;
      *) cat "$S/mnt-sites-$svc" 2>/dev/null ;;
    esac ;;
  *Image*) cat "$S/img-$svc" 2>/dev/null ;;
  *) cut -d ' ' -f 1 "$S/state-$svc" 2>/dev/null ;;
esac
exit 0
"""
)

FAKE_CURL = "#!/usr/bin/env bash\necho 200\nexit 0\n"
SHIM_PYTHON3 = '#!/bin/sh\nexec "{interp}" "$@"\n'

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="behavioural tests run on POSIX (CI)"
)


def _write_exec(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")
    path.chmod(0o755)


class Stack:
    """A fake stack: state files under <root>/state, fakes under <root>/bin.

    Every compose call is recorded in calls.log.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.state = root / "state"
        self.bin = root / "bin"
        self.state.mkdir(parents=True)
        self.bin.mkdir()
        self.log = root / "calls.log"
        self.log.write_text("", encoding="utf-8")
        self.wrapper = root / "dc.sh"
        _write_exec(self.wrapper, FAKE_WRAPPER)
        _write_exec(self.bin / "docker", FAKE_DOCKER)
        _write_exec(self.bin / "curl", FAKE_CURL)
        interp = sys.executable.replace("\\", "/")
        _write_exec(self.bin / "python3", SHIM_PYTHON3.format(interp=interp))
        self.set_state_defaults()

    def put(self, name: str, text: str) -> None:
        (self.state / name).write_text(text, encoding="utf-8")

    def set_state_defaults(self) -> None:
        """A pre-cutover stack.

        Local daemon answering in backend, pilot on, no flow-server, no flow mounts.
        """
        self.put(
            "services",
            "backend\nflow-server\nqueue-short\nqueue-long\nscheduler\nfrontend\nredis-queue\n",
        )
        self.put("project", PROJECT + "\n")
        self.put("site", SITE + "\n")
        self.put("mgr", "local\n")
        self.put("url", "http://127.0.0.1:8000\n")
        self.put("pilot", "1\n")
        self.put("redis-daemon-hash", EXPECTED_REDIS_HASH + "\n")
        self.put(
            "activity.json",
            json.dumps(
                {"running": 0, "paused": 0, "daemon": "down", "pilot": True, "paused_runs": []}
            )
            + "\n",
        )
        self.put(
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
        self.put(
            "migrate-apply.json",
            json.dumps(
                {
                    "status": "applied",
                    "counts": {"rewritten": 1},
                    "sids": ["S0"],
                    "backup": "private/backups/flow-callback-migration-20261218T000000Z",
                    "manifest": MANIFEST_REL,
                }
            )
            + "\n",
        )
        # the session meta still holds the loopback callback until the apply
        self.put("callback", "loopback\n")
        self.put(
            "inv-migrated.json",
            json.dumps(
                {
                    "status": "dry_run",
                    "target_host": "backend:8000",
                    "to_rewrite": [],
                    "current": ["S0"],
                    "other_host": [],
                    "no_callback": [],
                    "unreadable": [],
                }
            )
            + "\n",
        )
        self.put(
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
        self.put("state-backend", "running\n")
        self.put("state-redis-queue", "running\n")
        self.put("state-configurator", "exited 0\n")
        self.put("img-backend", "sha256:aa\n")
        self.put("img-flow-server", "sha256:aa\n")
        self.put("mnt-sites-backend", PROJECT + "_sites\n")
        self.put("mnt-sites-flow-server", PROJECT + "_sites\n")
        self.put("status-backend", f"flow server running on /x/flow.sock · sites: {SITE}\n")

    def make_cut_over(self) -> None:
        """The state after a successful cutover.

        Supervisor, flow-server healthy, every mount in place.
        """
        self.put("mgr", "supervisor\n")
        self.put("url", "http://backend:8000\n")
        self.put("callback", "migrated\n")
        self.put("state-flow-server", "running\n")
        self.put("hstatus-flow-server", "running healthy\n")
        for svc in ("backend", "queue-short", "queue-long", "scheduler", "flow-server"):
            self.put(f"mnt-flow-{svc}", PROJECT + "_flow-runtime\n")
        self.put("status-queue-short", f"flow server running on /x/flow.sock · sites: {SITE}\n")

    def env(self, **extra: str) -> dict[str, str]:
        env = dict(os.environ)
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        env["HOME"] = home.as_posix()
        env["PATH"] = f"{self.bin}{os.pathsep}{env.get('PATH', '')}"
        env.update(
            {
                "STATE": self.state.as_posix(),
                "STUB_LOG": self.log.as_posix(),
                "REDIS_URL": REDIS_URL,
                "FLOW_DRAIN_INTERVAL": "0",
                "FLOW_DRAIN_MAX_SECONDS": "5",
            }
        )
        env.update(extra)
        return env

    def run(
        self, *args: str, state_dir: str = "state-out", **extra: str
    ) -> subprocess.CompletedProcess[str]:
        cmd = [
            "bash",
            SCRIPT.as_posix(),
            "--dc",
            self.wrapper.as_posix(),
            "--project",
            PROJECT,
            "--site",
            SITE,
            "--state-dir",
            (self.root / state_dir).as_posix(),
            *args,
        ]
        return subprocess.run(  # noqa: S603
            cmd,
            env=self.env(**extra),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            cwd=self.root,
        )

    def calls(self) -> list[str]:
        lines = self.log.read_text(encoding="utf-8").splitlines()
        return [line for line in lines if line.startswith("dc ")]

    def index(self, fragment: str) -> int:
        matches = [i for i, call in enumerate(self.calls()) if fragment in call]
        assert matches, f"no compose call contains {fragment!r}; calls: {self.calls()}"
        return matches[0]


@pytest.fixture
def stack(tmp_path: Path) -> Stack:
    return Stack(tmp_path)


# ---- behaviour: the cutover script ----


def test_a_project_mismatch_refuses_before_any_change(stack: Stack) -> None:
    # the wrapper renders another project than --project acc-demo
    stack.put("project", "acc-preview\n")
    refused = stack.run("--apply")
    assert refused.returncode != 0
    assert "compose project" in refused.stderr
    assert not any("set-config" in call or " up " in call for call in stack.calls())


def test_dry_run_is_the_default_and_changes_nothing(stack: Stack) -> None:
    result = stack.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[dry-run]" in result.stdout
    calls = stack.calls()
    assert not any("set-config" in call for call in calls)
    assert not any("flow-server stop" in call for call in calls)
    assert not any(" up " in call for call in calls)
    assert not any("True" in call for call in calls), (
        "the migration apply is printed, never executed"
    )
    assert "would rewrite: S0" in result.stdout, "the dry run lists the sessions it would rewrite"
    saved = (stack.root / "state-out" / "migrate-dry-run.json").read_text(encoding="utf-8")
    assert "S0" in saved, "the inventory is saved in dry-run mode"
    assert not any("verify_sessions" in call for call in calls), (
        "a dry run never calls verify_sessions (it saves rows)"
    )
    assert "would verify sessions: S0" in result.stdout
    assert (stack.state / "mgr").read_text(encoding="utf-8").strip() == "local"
    assert (stack.state / "pilot").read_text(encoding="utf-8").strip() == "1"


def test_apply_runs_the_steps_in_the_specified_order(stack: Stack) -> None:
    result = stack.run("--apply")
    assert result.returncode == 0, result.stdout + result.stderr
    pilot_off = stack.index("set-config ai_call_center_flow_pilot_enabled 0")
    stop = stack.index("flow-server stop")
    settings = stack.index("set-config -g flow_server_manager supervisor")
    recreate = stack.index("--force-recreate --wait backend queue-short queue-long scheduler")
    migrate_apply = stack.index('"apply": True')
    start = stack.index("--force-recreate --wait flow-server")
    pilot_on = stack.index("set-config ai_call_center_flow_pilot_enabled 1")
    assert pilot_off < stop < settings < recreate < migrate_apply < start < pilot_on
    assert (stack.state / "mgr").read_text(encoding="utf-8").strip() == "supervisor"
    assert (stack.state / "pilot").read_text(encoding="utf-8").strip() == "1"
    saved = stack.root / "state-out"
    assert (saved / "pre.txt").is_file() and (saved / "post.txt").is_file()
    assert "token" not in (saved / "migrate-apply.json").read_text(encoding="utf-8").lower()


def test_an_already_cut_over_stack_runs_only_the_checks(stack: Stack) -> None:
    stack.make_cut_over()
    result = stack.run("--apply")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "already cut over" in result.stdout
    calls = stack.calls()
    assert not any("set-config" in call for call in calls)
    assert not any(" up " in call or "flow-server stop" in call for call in calls)
    assert any("verify_sessions" in call and "S0" in call for call in calls), (
        "the session check runs on S0"
    )


def test_the_redis_check_prints_only_same_or_differ(stack: Stack) -> None:
    other = hashlib.sha256(b"FLOW_REDIS_URL=redis://elsewhere:6379").hexdigest()
    stack.put("redis-daemon-hash", other + "\n")
    result = stack.run("--apply")
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "differs from redis_queue" in combined
    assert EXPECTED_REDIS_HASH not in combined, "no hash of the value is printed"
    assert REDIS_URL not in combined, "no Redis URL is printed"
    assert "rm -s -f flow-server" in result.stdout, "the Flow rollback is printed on a failure"


def test_a_drain_timeout_leaves_the_pilot_off(stack: Stack) -> None:
    busy = {"running": 1, "paused": 0, "daemon": "answering", "pilot": True, "paused_runs": []}
    stack.put("activity.json", json.dumps(busy) + "\n")
    result = stack.run("--apply", FLOW_DRAIN_MAX_SECONDS="0")
    assert result.returncode != 0
    assert "drain timed out" in result.stdout + result.stderr
    calls = stack.calls()
    assert any("set-config ai_call_center_flow_pilot_enabled 0" in call for call in calls)
    assert not any("set-config ai_call_center_flow_pilot_enabled 1" in call for call in calls)
    assert not any("flow-server stop" in call for call in calls), (
        "nothing is stopped after a drain timeout"
    )


def test_paused_flow_runs_refuse_at_preflight(stack: Stack) -> None:
    paused = {"running": 0, "paused": 2, "daemon": "down", "pilot": True, "paused_runs": ["a", "b"]}
    stack.put("activity.json", json.dumps(paused) + "\n")
    result = stack.run("--apply")
    assert result.returncode != 0
    assert "Paused" in result.stderr
    assert not any("set-config" in call or " up " in call for call in stack.calls())


def test_a_local_daemon_that_does_not_stop_blocks_the_settings(stack: Stack) -> None:
    stack.put("stuck-backend", "")
    result = stack.run("--apply")
    assert result.returncode != 0
    assert "did not stop" in result.stdout + result.stderr
    assert not any("flow_server_manager" in call for call in stack.calls()), (
        "settings are never written"
    )


# ---- static: the scripts ----

DESTRUCTIVE_COMPOSE = re.compile(
    r"(\$DC\"?|dc_run|docker compose|compose)\b.*(\s(down|rm)\b.*\s-v\b|\bdown\b|--volumes\b)"
)
HOST_TEXT = re.compile(
    r"\b\d{1,3}(?:\.\d{1,3}){3}\b|t3code|/home/(?!frappe/)|C:[/\\]|E:[/\\]|\\Users\\"
)


def test_the_scripts_have_no_destructive_compose_verbs_and_no_kill() -> None:
    for path in (SCRIPT, LIB):
        text = path.read_text(encoding="utf-8")
        for line in text.splitlines():
            if line.lstrip().startswith("#"):
                continue
            assert not DESTRUCTIVE_COMPOSE.search(line), f"{path.name}: {line.strip()}"
            assert not re.search(r"\bkill\b|\bpkill\b", line), f"{path.name}: {line.strip()}"


def test_the_scripts_contain_no_host_specific_text() -> None:
    for path in (SCRIPT, LIB):
        found = [m.group(0) for m in HOST_TEXT.finditer(path.read_text(encoding="utf-8"))]
        # loopback literals only: the frontend port rewrite and the callback host
        allowed = {"127.0.0.1", "0.0.0.0"}  # noqa: S104 (a text check, not a socket bind)
        assert [f for f in found if f not in allowed] == [], path.name


def test_the_script_is_a_dry_run_unless_apply_is_given() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert "DRY=1" in text
    assert "--apply) DRY=0" in text


def test_the_library_has_no_top_level_side_effects_and_uses_a_fixed_query_table() -> None:
    # Sourcing with set -u and no DC defined must succeed and print nothing:
    # no top-level command runs.
    sourced = subprocess.run(  # noqa: S603
        [  # noqa: S607 (bash from PATH: this test runs on the Linux CI runner)
            "bash",
            "-c",
            'set -u; source "$1"; echo sourced',
            "bash",
            LIB.as_posix(),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert sourced.returncode == 0, sourced.stderr
    assert sourced.stdout.strip() == "sourced"
    lines = LIB.read_text(encoding="utf-8").splitlines()
    code = [line.split("  #")[0] for line in lines if not line.startswith("#")]
    assert not any(re.search(r"\beval\b", line) for line in code), (
        "no eval: queries are selected by name"
    )


def test_the_rollback_text_stops_the_container_before_the_layer_is_removed() -> None:
    text = LIB.read_text(encoding="utf-8")
    assert "rm -s -f $FLOW_SERVICE" in text
    assert text.index("rm -s -f $FLOW_SERVICE") < text.index("ai_call_center.flow_cutover.revert")
    # the warning about a plain up with the layer present
    assert "plain" in text and "up -d" in text


def test_the_frontend_recreate_wrapper_carries_the_wren_edge_overlay() -> None:
    # flow_recreate_app_services recreates the frontend through dc_run (HDR_OVERLAY_ARGS).
    # The Wren edge overlay must be in that list, or the recreated frontend drops off wren_edge.
    text = SCRIPT.read_text(encoding="utf-8")
    overlay = text.index('WREN_EDGE_OVERLAY="$SCRIPT_DIR/compose/compose.wren-frontend.yaml"')
    dc_run = text.index("dc_run() {")
    assert text.index("# END hub-https header overlay") < overlay < dc_run
    assert 'HDR_OVERLAY_ARGS+=(-f "$WREN_EDGE_OVERLAY")' in text[overlay:dc_run]
