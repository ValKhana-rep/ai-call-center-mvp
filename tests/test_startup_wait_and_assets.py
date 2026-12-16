"""Startup-order fixes for rootless Docker restores (frontend DNS wait, idempotent asset link).

Runtime behaviour of the two repo-owned entrypoints is exercised with bash, a stubbed ``getent``
and temporary directories; the image wiring is checked statically. Nothing here builds an image
or touches a container.

Observed on the host after the 2026-12-16 reboot: the frontend's nginx exited with
``[emerg] host not found in upstream "websocket:9000"`` (the websocket container joined the
network about 90 ms later), and the scheduler failed with ``ln: failed to create symbolic link
'.../sites/assets/assets': File exists`` (it raced the backend's asset link on the shared volume).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ROOT / "deploy" / "compose"
NGINX_WRAPPER = COMPOSE / "acc-nginx-entrypoint.sh"
MAIN_WRAPPER = COMPOSE / "acc-main-entrypoint.sh"
CONTAINERFILE = COMPOSE / "Containerfile.ai-call-center"
DOCKERIGNORE = COMPOSE / "Containerfile.ai-call-center.dockerignore"

BASH = shutil.which("bash") or "/bin/bash"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")

# getent stub: a host listed in STUB_OK resolves at once, one in STUB_LATE resolves on its
# third lookup, anything else never resolves. Every lookup is appended to a log file.
GETENT_STUB = """#!/bin/bash
# stub getent: getent hosts NAME
name="$2"
echo "$name" >> "$STUB_LOG"
case " $STUB_OK " in *" $name "*) exit 0 ;; esac
case " $STUB_LATE " in
  *" $name "*)
    n=$(grep -c -x "$name" "$STUB_LOG")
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
    getent.write_text(GETENT_STUB, encoding="utf-8")
    getent.chmod(0o755)
    upstream = tmp_path / "nginx-entrypoint.upstream.sh"
    upstream.write_text(UPSTREAM_STUB, encoding="utf-8")
    upstream.chmod(0o755)
    return {
        "bin": bin_dir,
        "upstream": upstream,
        "log": tmp_path / "getent.log",
        "mark": tmp_path / "upstream.args",
    }


def _run_nginx_wrapper(
    stubs: dict[str, Path], ok: str, late: str, deadline: str, args: tuple[str, ...] = ()
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{stubs['bin']}{os.pathsep}{os.environ.get('PATH', '')}",
        "STUB_OK": ok,
        "STUB_LATE": late,
        "STUB_LOG": str(stubs["log"]),
        "UPSTREAM_MARK": str(stubs["mark"]),
        "ACC_NGINX_UPSTREAM_ENTRYPOINT": str(stubs["upstream"]),
        "ACC_DNS_WAIT_SECONDS": deadline,
        "ACC_DNS_POLL_SECONDS": "0",
    }
    return subprocess.run(  # noqa: S603
        [BASH, str(NGINX_WRAPPER), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_nginx_wrapper_waits_for_late_names_then_execs_upstream(stubs: dict[str, Path]) -> None:
    # websocket appears only after a few lookups (the 90 ms race); backend is already there.
    result = _run_nginx_wrapper(stubs, ok="backend", late="websocket", deadline="30")

    assert result.returncode == 0, result.stderr
    assert "'websocket' resolves" in result.stdout
    # The upstream script ran exactly once, with the wrapper's arguments passed through unchanged.
    assert stubs["mark"].exists()
    assert stubs["mark"].read_text(encoding="utf-8").strip() == ""  # no arguments were given
    log_lines = stubs["log"].read_text(encoding="utf-8").split()
    assert log_lines.count("websocket") >= 3


def test_nginx_wrapper_passes_arguments_to_upstream(stubs: dict[str, Path]) -> None:
    result = _run_nginx_wrapper(
        stubs, ok="backend websocket", late="", deadline="30", args=("-g", "daemon off;")
    )

    assert result.returncode == 0, result.stderr
    assert stubs["mark"].read_text(encoding="utf-8").splitlines() == ["-g", "daemon off;"]


def test_nginx_wrapper_fails_with_clear_message_at_deadline(stubs: dict[str, Path]) -> None:
    # websocket never resolves: exit non-zero (so the restart policy applies), name the host,
    # and never run nginx.
    result = _run_nginx_wrapper(stubs, ok="backend", late="", deadline="0")

    assert result.returncode == 1
    assert "'websocket' did not resolve within 0s" in result.stderr
    assert not stubs["mark"].exists()


def test_nginx_wrapper_checks_both_names_before_exec(stubs: dict[str, Path]) -> None:
    # backend never resolves: the wrapper must not exec nginx even though websocket is fine.
    result = _run_nginx_wrapper(stubs, ok="websocket", late="", deadline="0")

    assert result.returncode == 1
    assert "'backend' did not resolve" in result.stderr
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


def _run_main(
    tmp_path: Path, assets: Path, baked: Path, *cmd: str
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "ACC_ASSETS_PATH": str(assets),
        "ACC_BAKED_PATH": str(baked),
    }
    return subprocess.run(  # noqa: S603
        [BASH, str(MAIN_WRAPPER), *(cmd or ("true",))],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=tmp_path,
    )


@pytest.fixture
def layout(tmp_path: Path) -> tuple[Path, Path]:
    baked = tmp_path / "bench" / "assets"
    baked.mkdir(parents=True)
    (baked / "marker.txt").write_text("baked", encoding="utf-8")
    assets = tmp_path / "bench" / "sites" / "assets"
    return assets, baked


def test_asset_link_created_on_fresh_volume(tmp_path: Path, layout: tuple[Path, Path]) -> None:
    assets, baked = layout
    result = _run_main(tmp_path, assets, baked)

    assert result.returncode == 0, result.stderr
    assert assets.is_symlink()
    assert os.readlink(assets) == str(baked)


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
    assert os.readlink(assets) == str(baked)
    # No nested link was created inside the baked directory (the upstream failure mode).
    assert not (baked / "assets").exists()
    assert not (baked / "assets").is_symlink()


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
    assert os.readlink(assets) == str(baked)
    assert not (stale / "assets").exists()


def test_asset_link_replaces_real_directory(tmp_path: Path, layout: tuple[Path, Path]) -> None:
    assets, baked = layout
    assets.mkdir(parents=True)
    (assets / "leftover.txt").write_text("old", encoding="utf-8")

    result = _run_main(tmp_path, assets, baked)

    assert result.returncode == 0, result.stderr
    assert assets.is_symlink()
    assert os.readlink(assets) == str(baked)


def test_main_wrapper_execs_command_with_arguments(
    tmp_path: Path, layout: tuple[Path, Path]
) -> None:
    assets, baked = layout
    result = _run_main(tmp_path, assets, baked, "sh", "-c", "echo ran:$0:$1", "bench", "schedule")

    assert result.returncode == 0, result.stderr
    assert "ran:bench:schedule" in result.stdout
