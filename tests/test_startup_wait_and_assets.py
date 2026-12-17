"""Startup-order fixes for rootless Docker restores (frontend DNS wait, idempotent asset link).

Runtime behaviour of the two repo-owned entrypoints is exercised with bash, stubbed ``getent`` and
``ln`` commands and temporary directories; the image wiring is checked statically. Nothing here
builds an image, touches a container or uses the network.

Observed on the host after the 2026-12-16 reboot: the frontend's nginx exited with
``[emerg] host not found in upstream "websocket:9000"`` (the websocket container joined the
network about 90 ms later), and the scheduler failed with ``ln: failed to create symbolic link
'.../sites/assets/assets': File exists`` (it raced the backend's asset link on the shared volume).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ROOT / "deploy" / "compose"
NGINX_WRAPPER = COMPOSE / "acc-nginx-entrypoint.sh"
MAIN_WRAPPER = COMPOSE / "acc-main-entrypoint.sh"
CONTAINERFILE = COMPOSE / "Containerfile.ai-call-center"
DOCKERIGNORE = COMPOSE / "Containerfile.ai-call-center.dockerignore"

BASH = shutil.which("bash") or "/bin/bash"
REAL_LN = shutil.which("ln") or "/bin/ln"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")
# Git Bash on Windows does not create real symlinks; CI runs these on Linux, where none is skipped.
needs_symlinks = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX symlinks and file modes are required (runs on Linux CI)"
)

# getent stub: a host listed in STUB_OK resolves at once, one in STUB_LATE resolves on its
# third lookup, anything else never resolves. Every lookup's name is appended to a log file; a
# lookup in any database other than ahosts is logged as `bad-db:<db>` and fails.
GETENT_STUB = """#!/bin/bash
if [ "$1" != "ahosts" ]; then
  echo "bad-db:$1" >> "$STUB_LOG"
  exit 3
fi
name="$2"
echo "$name" >> "$STUB_LOG"
case " $STUB_OK " in *" $name "*) exit 0 ;; esac
case " $STUB_LATE " in
  *" $name "*)
    n=$(grep -c -x -F -- "$name" "$STUB_LOG")
    [ "$n" -ge 3 ] && exit 0
    ;;
esac
exit 2
"""

# Stands in for the upstream frappe_docker nginx-entrypoint.sh: records its argv and exits 0.
UPSTREAM_STUB = """#!/bin/bash
printf '%s\\n' "$@" > "$UPSTREAM_MARK"
exit 0
"""


@pytest.fixture
def stubs(tmp_path: Path) -> dict[str, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    getent = bin_dir / "getent"
    getent.write_text(GETENT_STUB, encoding="utf-8", newline="\n")
    getent.chmod(0o755)
    upstream = tmp_path / "nginx-entrypoint.upstream.sh"
    upstream.write_text(UPSTREAM_STUB, encoding="utf-8", newline="\n")
    upstream.chmod(0o755)
    return {
        "bin": bin_dir,
        "upstream": upstream,
        "log": tmp_path / "getent.log",
        "mark": tmp_path / "upstream.args",
    }


def _run_nginx_wrapper(
    stubs: dict[str, Path],
    *,
    ok: str = "",
    late: str = "",
    deadline: str = "30",
    poll: str = "0",
    backend: str | None = "backend:8000",
    socketio: str | None = "websocket:9000",
    args: tuple[str, ...] = (),
    upstream: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{stubs['bin']}{os.pathsep}{os.environ.get('PATH', '')}",
        "STUB_OK": ok,
        "STUB_LATE": late,
        "STUB_LOG": str(stubs["log"]),
        "UPSTREAM_MARK": str(stubs["mark"]),
        "ACC_NGINX_UPSTREAM_ENTRYPOINT": str(upstream or stubs["upstream"]),
        "ACC_DNS_WAIT_SECONDS": deadline,
        "ACC_DNS_POLL_SECONDS": poll,
    }
    if backend is not None:
        env["BACKEND"] = backend
    if socketio is not None:
        env["SOCKETIO"] = socketio
    return subprocess.run(  # noqa: S603
        [BASH, str(NGINX_WRAPPER), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _lookups(stubs: dict[str, Path]) -> list[str]:
    log = stubs["log"]
    return log.read_text(encoding="utf-8").split() if log.exists() else []


def test_nginx_wrapper_waits_for_hosts_from_backend_and_socketio(stubs: dict[str, Path]) -> None:
    # The names come from BACKEND and SOCKETIO (ports stripped), not from a fixed list.
    result = _run_nginx_wrapper(
        stubs, ok="api-svc ws-svc", backend="api-svc:8000", socketio="ws-svc:9000"
    )

    assert result.returncode == 0, result.stderr
    assert sorted(set(_lookups(stubs))) == ["api-svc", "ws-svc"]
    assert stubs["mark"].exists()


def test_nginx_wrapper_waits_for_late_names_then_execs_upstream(stubs: dict[str, Path]) -> None:
    # websocket appears only after a few lookups (the 90 ms race); backend is already there.
    result = _run_nginx_wrapper(stubs, ok="backend", late="websocket")

    assert result.returncode == 0, result.stderr
    assert "'websocket' resolves" in result.stdout
    # The upstream script ran exactly once, with no arguments (none were given).
    assert stubs["mark"].read_text(encoding="utf-8").strip() == ""
    lookups = _lookups(stubs)
    assert lookups.count("websocket") >= 3
    assert not [entry for entry in lookups if entry.startswith("bad-db:")]


def test_nginx_wrapper_without_backend_or_socketio_execs_at_once(stubs: dict[str, Path]) -> None:
    # Upstream then defaults both to 0.0.0.0:<port>; nothing to wait for and getent is never run.
    result = _run_nginx_wrapper(stubs, backend=None, socketio=None, deadline="0")

    assert result.returncode == 0, result.stderr
    assert not stubs["log"].exists()
    assert stubs["mark"].exists()


@pytest.mark.parametrize(
    ("backend", "socketio"),
    [
        ("10.0.0.5:8000", "[::1]:9000"),
        ("0.0.0.0:8000", "localhost:9000"),
        ("[fd00::5]:8000", ""),
        ("127.0.0.1", "::1"),
    ],
)
def test_nginx_wrapper_does_not_wait_for_ip_literals(
    stubs: dict[str, Path], backend: str, socketio: str
) -> None:
    result = _run_nginx_wrapper(stubs, backend=backend, socketio=socketio, deadline="0")

    assert result.returncode == 0, result.stderr
    assert not stubs["log"].exists()
    assert stubs["mark"].exists()


def test_nginx_wrapper_strips_port_from_bracketless_and_portless_names(
    stubs: dict[str, Path],
) -> None:
    result = _run_nginx_wrapper(stubs, ok="backend", backend="backend", socketio="backend:9000")

    assert result.returncode == 0, result.stderr
    # The same host in both variables is looked up once.
    assert _lookups(stubs) == ["backend"]


def test_nginx_wrapper_passes_arguments_to_upstream(stubs: dict[str, Path]) -> None:
    result = _run_nginx_wrapper(stubs, ok="backend websocket", args=("-g", "daemon off;", "a b"))

    assert result.returncode == 0, result.stderr
    assert stubs["mark"].read_text(encoding="utf-8").splitlines() == ["-g", "daemon off;", "a b"]


def test_nginx_wrapper_fails_with_clear_message_at_deadline(stubs: dict[str, Path]) -> None:
    # websocket never resolves: exit 1 (so the restart policy applies), name the host, and never
    # run nginx.
    result = _run_nginx_wrapper(stubs, ok="backend", deadline="0")

    assert result.returncode == 1
    assert "'websocket' did not resolve within 0s" in result.stderr
    assert "'backend'" not in result.stderr
    assert not stubs["mark"].exists()


def test_nginx_wrapper_checks_both_names_before_exec(stubs: dict[str, Path]) -> None:
    # backend never resolves: the wrapper must not exec nginx even though websocket is fine.
    result = _run_nginx_wrapper(stubs, ok="websocket", deadline="0")

    assert result.returncode == 1
    assert "'backend' did not resolve" in result.stderr
    assert not stubs["mark"].exists()


def test_nginx_wrapper_deadline_is_shared_and_bounded(stubs: dict[str, Path]) -> None:
    # backend resolves late (third lookup, after two 1-second polls), websocket never. A shared
    # 3-second deadline fails after about 3 s; a deadline per host would take about 5 to 6 s.
    started = time.monotonic()
    result = _run_nginx_wrapper(stubs, late="backend", deadline="3", poll="1")
    elapsed = time.monotonic() - started

    assert result.returncode == 1
    assert "'backend' resolves" in result.stdout
    assert "'websocket' did not resolve within 3s" in result.stderr
    assert elapsed < 4.5
    assert not stubs["mark"].exists()


@pytest.mark.parametrize(
    ("backend", "socketio", "waited"),
    [
        ("10.0.0.5:8000", "ws-svc:9000", "ws-svc"),
        (None, "ws-svc:9000", "ws-svc"),
        ("api-svc:8000", None, "api-svc"),
    ],
)
def test_nginx_wrapper_waits_for_the_only_waitable_name(
    stubs: dict[str, Path], backend: str | None, socketio: str | None, waited: str
) -> None:
    result = _run_nginx_wrapper(stubs, ok=waited, backend=backend, socketio=socketio, deadline="0")

    assert result.returncode == 0, result.stderr
    assert _lookups(stubs) == [waited]
    assert stubs["mark"].exists()


def test_nginx_wrapper_prints_waiting_line_once(stubs: dict[str, Path]) -> None:
    result = _run_nginx_wrapper(stubs, ok="backend", late="websocket")

    assert result.returncode == 0, result.stderr
    assert _lookups(stubs).count("websocket") >= 3
    assert result.stderr.count("waiting up to") == 1
    assert "nginx-entrypoint: waiting up to 30s for: backend websocket\n" in result.stderr


def test_nginx_wrapper_prints_no_waiting_line_without_names(stubs: dict[str, Path]) -> None:
    result = _run_nginx_wrapper(stubs, backend=None, socketio=None)

    assert result.returncode == 0, result.stderr
    assert "waiting up to" not in result.stdout + result.stderr


@pytest.mark.parametrize("variable", ["ACC_DNS_WAIT_SECONDS", "ACC_DNS_POLL_SECONDS"])
@pytest.mark.parametrize("value", ["abc", "-5", "1.5", "9999999999"])
def test_nginx_wrapper_invalid_seconds_fall_back_to_default(
    stubs: dict[str, Path], variable: str, value: str
) -> None:
    is_wait = variable == "ACC_DNS_WAIT_SECONDS"
    default = "120" if is_wait else "1"
    result = _run_nginx_wrapper(
        stubs,
        ok="backend websocket",
        deadline=value if is_wait else "30",
        poll="0" if is_wait else value,
    )

    assert result.returncode == 0, result.stderr
    assert f"warning: {variable}='{value}'" in result.stderr
    assert f"using {default}" in result.stderr
    assert stubs["mark"].exists()


def test_nginx_wrapper_leading_zero_is_decimal(stubs: dict[str, Path]) -> None:
    result = _run_nginx_wrapper(stubs, ok="backend websocket", deadline="08")

    assert result.returncode == 0, result.stderr
    assert "warning" not in result.stderr


def test_nginx_wrapper_missing_upstream_exits_1_with_message(
    stubs: dict[str, Path], tmp_path: Path
) -> None:
    missing = tmp_path / "no-such-entrypoint.sh"
    result = _run_nginx_wrapper(stubs, ok="backend websocket", upstream=missing)

    assert result.returncode == 1
    assert f"upstream entrypoint '{missing}' is missing or not executable" in result.stderr
    assert not stubs["log"].exists()


@needs_symlinks
def test_nginx_wrapper_non_executable_upstream_exits_1_with_message(
    stubs: dict[str, Path],
) -> None:
    stubs["upstream"].chmod(0o644)
    result = _run_nginx_wrapper(stubs, ok="backend websocket")

    assert result.returncode == 1
    assert "is missing or not executable" in result.stderr
    assert not stubs["mark"].exists()


def test_upstream_frontend_script_is_kept_by_containerfile() -> None:
    text = CONTAINERFILE.read_text(encoding="utf-8")
    assert (
        "COPY --from=frappe_docker resources/core/nginx/nginx-entrypoint.sh "
        "/usr/local/bin/nginx-entrypoint.upstream.sh" in text
    )
    assert "COPY deploy/compose/acc-nginx-entrypoint.sh /usr/local/bin/nginx-entrypoint.sh" in text
    # The nginx template itself is still the upstream one (no repo-owned template in this change).
    assert "resources/core/nginx/nginx-template.conf /templates/nginx/frappe.conf.template" in text


def test_containerfile_sets_socketio_host_header_with_build_guards() -> None:
    text = CONTAINERFILE.read_text(encoding="utf-8")
    # /socket.io sends Host = the site name (deploy/README.md section 11); the build fails unless
    # the stock Origin line is found once, the Host line after it is rewritten, and the template
    # keeps exactly one `Host $host` line (the @webserver location).
    template = "/templates/nginx/frappe.conf.template"
    assert r"\1proxy_set_header Host ${FRAPPE_SITE_NAME_HEADER};|}'" in text
    origin = r"^[[:space:]]*proxy_set_header Origin \$proxy_x_forwarded_proto://"
    assert f"grep -c '{origin}\\${{FRAPPE_SITE_NAME_HEADER}};$' {template})\" = 1" in text
    site_host = r"^[[:space:]]*proxy_set_header Host \${FRAPPE_SITE_NAME_HEADER};$"
    assert f"grep -c '{site_host}' {template})\" = 1" in text
    stock_host = r"^[[:space:]]*proxy_set_header Host \$host;$"
    assert f"grep -c '{stock_host}' {template})\" = 1" in text


def test_backend_entrypoint_is_repo_owned_in_containerfile() -> None:
    text = CONTAINERFILE.read_text(encoding="utf-8")
    assert "resources/core/main-entrypoint.sh" not in text
    assert "COPY deploy/compose/acc-main-entrypoint.sh /usr/local/bin/entrypoint.sh" in text


def test_build_context_allowlists_both_wrappers() -> None:
    lines = DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
    assert "!deploy/compose/acc-nginx-entrypoint.sh" in lines
    assert "!deploy/compose/acc-main-entrypoint.sh" in lines


def test_wrappers_have_valid_bash_syntax() -> None:
    for script in (NGINX_WRAPPER, MAIN_WRAPPER):
        subprocess.run([BASH, "-n", str(script)], check=True)  # noqa: S603


# --- asset link -------------------------------------------------------------------------------


def _main_env(assets: Path, baked: Path, bin_dir: Path | None = None) -> dict[str, str]:
    path = os.environ.get("PATH", "")
    return {
        "PATH": f"{bin_dir}{os.pathsep}{path}" if bin_dir else path,
        "ACC_ASSETS_PATH": str(assets),
        "ACC_BAKED_PATH": str(baked),
        "REAL_LN": REAL_LN,
    }


def _run_main(
    tmp_path: Path, assets: Path, baked: Path, *cmd: str, bin_dir: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [BASH, str(MAIN_WRAPPER), *(cmd or ("true",))],
        env=_main_env(assets, baked, bin_dir),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=tmp_path,
    )


def _ln_stub(tmp_path: Path, body: str) -> Path:
    bin_dir = tmp_path / "ln-bin"
    bin_dir.mkdir()
    stub = bin_dir / "ln"
    stub.write_text("#!/bin/bash\n" + body, encoding="utf-8", newline="\n")
    stub.chmod(0o755)
    return bin_dir


def _assert_correct_link(assets: Path, baked: Path) -> None:
    assert assets.is_symlink()
    assert os.readlink(assets) == str(baked)
    # No nested link inside the baked directory (the upstream failure mode).
    assert not (baked / "assets").exists()
    assert not (baked / "assets").is_symlink()


@pytest.fixture
def layout(tmp_path: Path) -> tuple[Path, Path]:
    baked = tmp_path / "bench" / "assets"
    baked.mkdir(parents=True)
    (baked / "marker.txt").write_text("baked", encoding="utf-8")
    assets = tmp_path / "bench" / "sites" / "assets"
    return assets, baked


@needs_symlinks
def test_asset_link_created_on_fresh_volume(tmp_path: Path, layout: tuple[Path, Path]) -> None:
    assets, baked = layout
    result = _run_main(tmp_path, assets, baked)

    assert result.returncode == 0, result.stderr
    _assert_correct_link(assets, baked)


@needs_symlinks
def test_asset_link_tolerates_link_already_created_by_other_container(
    tmp_path: Path, layout: tuple[Path, Path]
) -> None:
    # The state that made the scheduler fail: the backend has already linked sites/assets.
    assets, baked = layout
    assets.parent.mkdir(parents=True)
    assets.symlink_to(baked)

    first = _run_main(tmp_path, assets, baked)
    second = _run_main(tmp_path, assets, baked)

    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    _assert_correct_link(assets, baked)


@needs_symlinks
def test_asset_link_survives_other_container_linking_just_before_ln(
    tmp_path: Path, layout: tuple[Path, Path]
) -> None:
    # Another container wins the race: the correct link appears between the script's checks
    # and its own ln. The upstream `ln -s` then nests a link inside the baked directory.
    assets, baked = layout
    bin_dir = _ln_stub(
        tmp_path,
        'echo "$@" >> "$(dirname "$0")/ln.log"\n'
        '"$REAL_LN" -s "$ACC_BAKED_PATH" "$ACC_ASSETS_PATH"\nexec "$REAL_LN" "$@"\n',
    )

    result = _run_main(tmp_path, assets, baked, bin_dir=bin_dir)

    assert result.returncode == 0, result.stderr
    # The stub, not the real ln, served the script's call.
    assert (bin_dir / "ln.log").read_text(encoding="utf-8").split()[0] == "-sfnT"
    _assert_correct_link(assets, baked)


@needs_symlinks
def test_asset_link_accepts_correct_link_when_ln_fails(
    tmp_path: Path, layout: tuple[Path, Path]
) -> None:
    # ln fails because another container created the same link first: readlink decides.
    assets, baked = layout
    bin_dir = _ln_stub(
        tmp_path,
        '"$REAL_LN" -s "$ACC_BAKED_PATH" "$ACC_ASSETS_PATH"\n'
        'echo "ln: simulated race: File exists" >&2\nexit 1\n',
    )

    result = _run_main(tmp_path, assets, baked, bin_dir=bin_dir)

    assert result.returncode == 0, result.stderr
    _assert_correct_link(assets, baked)


@needs_symlinks
def test_asset_link_fails_with_ln_error_when_link_is_wrong(
    tmp_path: Path, layout: tuple[Path, Path]
) -> None:
    assets, baked = layout
    bin_dir = _ln_stub(tmp_path, 'echo "ln: stub says Permission denied" >&2\nexit 1\n')

    result = _run_main(tmp_path, assets, baked, "touch", str(tmp_path / "ran"), bin_dir=bin_dir)

    assert result.returncode == 1
    assert f"Could not link {assets} to {baked}: ln: stub says Permission denied" in result.stderr
    assert not (tmp_path / "ran").exists()


@needs_symlinks
def test_asset_link_concurrent_runs_all_succeed(tmp_path: Path, layout: tuple[Path, Path]) -> None:
    assets, baked = layout
    env = _main_env(assets, baked)
    procs = [
        subprocess.Popen(  # noqa: S603
            [BASH, str(MAIN_WRAPPER), "true"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=tmp_path,
        )
        for _ in range(16)
    ]
    outcomes = [(proc.communicate(timeout=60)[1], proc.returncode) for proc in procs]

    assert [code for _, code in outcomes] == [0] * 16, [err for err, _ in outcomes]
    _assert_correct_link(assets, baked)


@needs_symlinks
def test_asset_link_replaces_link_to_other_target(
    tmp_path: Path, layout: tuple[Path, Path]
) -> None:
    assets, baked = layout
    stale = tmp_path / "old-assets"
    stale.mkdir()
    assets.parent.mkdir(parents=True)
    assets.symlink_to(stale)

    result = _run_main(tmp_path, assets, baked)

    assert result.returncode == 0, result.stderr
    _assert_correct_link(assets, baked)
    assert not (stale / "assets").exists()


@needs_symlinks
def test_asset_link_replaces_real_directory(tmp_path: Path, layout: tuple[Path, Path]) -> None:
    assets, baked = layout
    assets.mkdir(parents=True)
    (assets / "leftover.txt").write_text("old", encoding="utf-8")

    result = _run_main(tmp_path, assets, baked)

    assert result.returncode == 0, result.stderr
    _assert_correct_link(assets, baked)
    assert not (baked / "leftover.txt").exists()


def test_main_wrapper_execs_command_with_arguments(
    tmp_path: Path, layout: tuple[Path, Path]
) -> None:
    assets, baked = layout
    result = _run_main(tmp_path, assets, baked, "sh", "-c", "echo ran:$0:$1", "bench", "schedule")

    assert result.returncode == 0, result.stderr
    assert "ran:bench:schedule" in result.stdout
