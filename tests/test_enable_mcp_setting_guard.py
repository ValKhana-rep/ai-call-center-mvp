"""Guard: the Frappe tests switch System Settings ``enable_mcp`` only through ``set_enable_mcp``.

``frappe.db.set_single_value`` alone can leave this process with a stale copy of the setting (see
the docstring of ``set_enable_mcp`` in ``support.py``). The Frappe tests run in CI only, so this
root test reads their sources. The one raw switch it allows is the control of the stale-copy test
in ``test_nod_mcp_allowlist.py``, which shows that fault on purpose.
"""

from __future__ import annotations

import re
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1] / "apps" / "ai_call_center" / "ai_call_center" / "tests"
RAW_SWITCH = re.compile(
    r"""set_single_value\(\s*["']System Settings["']\s*,\s*["']enable_mcp["']"""
)
ALLOWED = {"support.py": 1, "test_nod_mcp_allowlist.py": 1}  # the helper; the one control


def test_enable_mcp_is_switched_only_through_the_helper() -> None:
    files = sorted(TESTS.rglob("*.py"))
    assert files, f"no test files under {TESTS}"
    found = {}
    for path in files:
        count = len(RAW_SWITCH.findall(path.read_text(encoding="utf-8")))
        if count:
            found[path.relative_to(TESTS).as_posix()] = count
    assert found == ALLOWED, f"raw enable_mcp switches (use set_enable_mcp): {found}"
