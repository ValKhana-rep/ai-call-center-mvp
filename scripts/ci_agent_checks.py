"""Run checks for the standalone ``agent/`` uv project when present.

Usage: ``python3 scripts/ci_agent_checks.py [REPO_ROOT]`` (used by the CI ``agent`` job;
``REPO_ROOT`` defaults to the current working directory).

Fails closed:
* if ``agent/`` does not exist (or is an empty directory), prints
  ``agent: no agent project on this ref`` and exits 0;
* if ``agent`` is a symlink or non-directory, or ``agent/`` has files without
  ``agent/pyproject.toml`` or without ``agent/uv.lock``, exits 1;
* if ``agent/pyproject.toml`` and ``agent/uv.lock`` exist, runs ``uv sync --locked --directory
  agent`` followed by ``ruff check .``, ``ruff format --check .``, ``mypy`` and ``pytest``
  inside ``agent/`` (with ``UV_FROZEN=1``), failing on the first non-zero exit code.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

AGENT_DIR_NAME = "agent"
AGENT_CHECKS: tuple[tuple[str, ...], ...] = (
    ("uv", "run", "--directory", AGENT_DIR_NAME, "ruff", "check", "."),
    ("uv", "run", "--directory", AGENT_DIR_NAME, "ruff", "format", "--check", "."),
    ("uv", "run", "--directory", AGENT_DIR_NAME, "mypy"),
    ("uv", "run", "--directory", AGENT_DIR_NAME, "pytest"),
)


def _run(cmd: tuple[str, ...], *, root: Path, env: dict[str, str], uv_bin: str) -> int:
    argv = [uv_bin, *cmd[1:]]
    print(f"+ {' '.join(cmd)}", flush=True)
    proc = subprocess.run(argv, cwd=root, env=env, check=False)  # noqa: S603 - fixed argv, no shell
    return proc.returncode


def run_agent_checks(root: Path) -> int:
    """Validate and check ``root / 'agent'``; return 0 on pass or non-zero on failure."""
    agent_dir = root / AGENT_DIR_NAME
    if agent_dir.is_symlink():
        print("Error: agent must not be a symlink", file=sys.stderr)
        return 1
    if not agent_dir.exists():
        print("agent: no agent project on this ref")
        return 0
    if not agent_dir.is_dir():
        print("Error: agent exists but is not a directory", file=sys.stderr)
        return 1
    if not any(agent_dir.iterdir()):
        print("agent: no agent project on this ref")
        return 0
    if not (agent_dir / "pyproject.toml").is_file():
        print("Error: agent/ exists without agent/pyproject.toml", file=sys.stderr)
        return 1
    if not (agent_dir / "uv.lock").is_file():
        print("Error: agent/pyproject.toml exists without agent/uv.lock", file=sys.stderr)
        return 1

    uv_bin = shutil.which("uv")
    if uv_bin is None:
        print("Error: 'uv' is required to check agent/ but was not found on PATH", file=sys.stderr)
        return 1

    base_env = dict(os.environ)
    base_env.pop("UV_FROZEN", None)
    base_env.pop("VIRTUAL_ENV", None)
    sync_cmd = ("uv", "sync", "--locked", "--directory", AGENT_DIR_NAME)
    rc = _run(sync_cmd, root=root, env=base_env, uv_bin=uv_bin)
    if rc != 0:
        return rc

    frozen_env = {**base_env, "UV_FROZEN": "1"}
    for cmd in AGENT_CHECKS:
        rc = _run(cmd, root=root, env=frozen_env, uv_bin=uv_bin)
        if rc != 0:
            return rc
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) > 1:
        print("usage: ci_agent_checks.py [REPO_ROOT]", file=sys.stderr)
        return 2
    root = Path(args[0]) if args else Path(".")
    return run_agent_checks(root)


if __name__ == "__main__":
    sys.exit(main())
