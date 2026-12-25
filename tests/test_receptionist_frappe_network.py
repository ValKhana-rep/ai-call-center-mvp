"""The worker's external Frappe network is named by the environment, with no default.

A Compose project other than `frappe` has another network (`<project>_default`). A fixed name
would let the worker look healthy while it never reaches Frappe (deploy/README.md section 12).
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "deploy" / "compose" / "compose.receptionist.yaml"
README = ROOT / "deploy" / "README.md"
VARIABLE = "RECEPTIONIST_FRAPPE_NETWORK"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _readme_section_12() -> str:
    text = _text(README)
    start = text.index("\n## 12. Voice worker container")
    end = text.index("\n## 13. ", start)
    return text[start:end]


def test_external_network_name_comes_from_the_environment_without_a_default() -> None:
    text = _text(COMPOSE)
    assert "name: frappe_default" not in text
    match = re.search(r"\$\{" + VARIABLE + r":\?([^}]*)\}", text)
    assert match is not None, f"the external network name must be ${{{VARIABLE}:?...}}"
    assert ":-" not in match.group(0)
    assert re.search(r"\n  frappe:\n    name: \$\{" + VARIABLE + r":\?", text)


def test_compose_comments_do_not_name_the_frappe_project() -> None:
    comments = "\n".join(
        line.strip() for line in _text(COMPOSE).splitlines() if line.strip().startswith("#")
    )
    assert "project `frappe`" not in comments
    assert VARIABLE in comments


def test_readme_section_12_documents_the_variable_and_the_check() -> None:
    section = _readme_section_12()
    assert f"| `{VARIABLE}` |" in section
    assert f"--network <{VARIABLE}>" in section
    assert "docker inspect" in section
    assert "<project>_default" in section
