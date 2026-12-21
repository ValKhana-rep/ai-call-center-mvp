"""Tests for scripts/check_test_determinism.py (loaded by path; it is a standalone script)."""

import importlib.util
import textwrap
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "check_test_determinism.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_test_determinism", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ctd = _load()

# The pre-fix lines of PR #27 (merge c6ec41c, parent carries the substring assert) and PR #33
# (merge 0291763), verbatim from their diffs.
PR27_PRE_FIX = """
self.assertNotIn(ticket["name"], json.dumps(report.body, default=str))
"""
PR33_PRE_FIX = """
for ticket in (other, teamless, shared):
    self.assertNotIn(ticket["name"], json.dumps(queue.body, default=str))
"""
PR33_FIX = """
text = json.dumps(queue.body, default=str)
self.assertIsNone(re.search(rf"(?<![0-9]){re.escape(ticket['name'])}(?![0-9])", text), text)
"""


def _write(root: Path, rel: str, body: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def _run(root: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = ctd.main(root)
    assert isinstance(code, int)
    return code, capsys.readouterr().out


# DET001: substring checks on generated names inside json.dumps


# Line numbers count the "import json" line and the snippet's own leading newline.
@pytest.mark.parametrize(
    ("snippet", "assert_line"),
    [
        (PR27_PRE_FIX, 3),
        (PR33_PRE_FIX, 4),
        ("assert ticket.name not in json.dumps(body)\n", 2),
    ],
)
def test_det001_flags_name_substring_in_json_dumps(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], snippet: str, assert_line: int
) -> None:
    path = "apps/ai_call_center/ai_call_center/tests/test_a.py"
    _write(tmp_path, path, "import json\n" + snippet)
    code, out = _run(tmp_path, capsys)
    assert code == 1
    assert "DET001" in out
    assert "compare parsed fields, not a substring of json.dumps" in out
    assert f"test_a.py:{assert_line}:" in out


@pytest.mark.parametrize(
    "snippet",
    [
        "self.assertEqual(count_name_leaks(report.body, ticket['name']), 0, report.body)\n",
        PR33_FIX,
        "assert token not in json.dumps(state)\n",
    ],
)
def test_det001_passes_parsed_or_non_name_checks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], snippet: str
) -> None:
    _write(tmp_path, "tests/test_a.py", "import json\nimport re\n" + snippet)
    code, out = _run(tmp_path, capsys)
    assert code == 0, out


# DET002: regex or re call over the text of a source file


def test_det002_flags_regex_over_source_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(
        tmp_path,
        "agent/tests/test_source.py",
        """
        import re
        from pathlib import Path
        HOOKS = Path(__file__).resolve().parents[1] / "src" / "hooks.py"
        def test_hook_text() -> None:
            assert re.search(r"x = 1", HOOKS.read_text(encoding="utf-8"))
        """,
    )
    code, out = _run(tmp_path, capsys)
    assert code == 1
    assert "DET002" in out
    assert "assert on behaviour, not on source text" in out


def test_det002_flags_compiled_pattern_over_inline_source_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(
        tmp_path,
        "tests/test_inline.py",
        """
        import re
        from pathlib import Path
        def test_inline() -> None:
            assert re.findall(
                r"def f", (Path(__file__).parent / "../apps/x/flow_guard.py").read_text()
            )
            assert re.compile(r"f").search(Path("apps/y/mod.py").read_text())
        """,
    )
    code, out = _run(tmp_path, capsys)
    assert code == 1
    assert out.count("DET002") == 2


def test_det002_passes_regex_over_config_value_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(
        tmp_path,
        "tests/test_config.py",
        """
        import re
        from pathlib import Path
        ENV_EXAMPLE = Path(__file__).resolve().parents[1] / "deploy" / ".env.example"
        def test_env() -> None:
            names = set(re.findall(r"^([A-Z_]+)=", ENV_EXAMPLE.read_text(), flags=re.M))
            assert "HTTP_PUBLISH_PORT" in names
        """,
    )
    code, out = _run(tmp_path, capsys)
    assert code == 0, out


# Scope and parse errors


def test_only_test_trees_are_scanned(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tmp_path, "scripts/tool.py", "import json\nassert 'x' not in json.dumps(y)\n")
    _write(
        tmp_path,
        "apps/ai_call_center/ai_call_center/module.py",
        "import json\nassert a['name'] not in json.dumps(b)\n",
    )
    code, out = _run(tmp_path, capsys)
    assert code == 0, out
    assert "ok (0 test file(s))" in out


def test_apps_tests_directory_is_scanned(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(
        tmp_path,
        "apps/ai_call_center/ai_call_center/tests/test_nod.py",
        "import json\nself.assertNotIn(t['name'], json.dumps(b))\n",
    )
    code, out = _run(tmp_path, capsys)
    assert code == 1
    assert "test_nod.py:2:" in out


# A file the running interpreter cannot parse (for example 3.14-only ``except A, B:`` on 3.12)
# is a skip note on stderr, not a failure: syntax is enforced by ruff/compile on CI.
def test_unparseable_test_file_is_skipped_not_failed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, "tests/test_broken.py", "def broken(:\n")
    code = ctd.main(tmp_path)
    captured = capsys.readouterr()
    assert code == 0
    assert "DET000 skipped: tests/test_broken.py:1 cannot parse with Python" in captured.err
    assert "DET000" not in captured.out


def test_repo_test_trees_pass_on_this_checkout(capsys: pytest.CaptureFixture[str]) -> None:
    code, out = _run(REPO, capsys)
    assert code == 0, out
