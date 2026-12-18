"""Runs the Demo Wren sidecar Node suite (deploy/wren-sidecar) from root pytest.

CI's root-checks job runs ``uv run pytest`` on a GitHub Ubuntu runner, which ships Node, so the
``node --test`` cases run there too. The test never skips: if node or npm is missing from PATH it
fails with a clear message.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

JS_TESTS = Path(__file__).resolve().parents[1] / "deploy" / "wren-sidecar"
TIMEOUT_SECONDS = 300
TAIL_LINES = 60


def _tail(text: str) -> str:
    return "\n".join(text.splitlines()[-TAIL_LINES:])


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    # Fixed argv, no shell; the executables come from PATH lookup above.
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        argv,
        cwd=JS_TESTS,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )


def test_wren_sidecar_node_suite_passes() -> None:
    node = shutil.which("node")
    npm = shutil.which("npm")
    if node is None or npm is None:
        missing = [name for name, path in (("node", node), ("npm", npm)) if path is None]
        raise AssertionError(
            f"{' and '.join(missing)} not found on PATH. The Demo Wren sidecar Node suite "
            "(deploy/wren-sidecar) must run, not skip. "
            "Install Node 22 or later and rerun."
        )

    manifest = json.loads((JS_TESTS / "package.json").read_text(encoding="utf-8"))
    has_dependencies = bool(manifest.get("dependencies") or manifest.get("devDependencies"))
    if has_dependencies and not (JS_TESTS / "node_modules").is_dir():
        try:
            install = _run([npm, "ci", "--ignore-scripts"])
        except subprocess.TimeoutExpired as exc:
            raise AssertionError(f"npm ci timed out after {TIMEOUT_SECONDS}s") from exc
        assert install.returncode == 0, (
            f"npm ci --ignore-scripts failed (exit {install.returncode}).\n"
            f"--- output tail ---\n{_tail(install.stdout + install.stderr)}"
        )

    try:
        result = _run([npm, "test"])
    except subprocess.TimeoutExpired as exc:
        raise AssertionError(f"npm test timed out after {TIMEOUT_SECONDS}s") from exc
    assert result.returncode == 0, (
        f"npm test in deploy/wren-sidecar failed (exit {result.returncode}).\n"
        f"--- output tail ---\n{_tail(result.stdout + result.stderr)}"
    )
