"""Tests for scripts/check_md_links.py (loaded by path; it is a standalone script)."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_md_links.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_md_links", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cml = _load()


def _run(root: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = cml.main(root)
    assert isinstance(code, int)
    return code, capsys.readouterr().out


def test_inline_link_ok_and_missing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "a.md").write_text("x", encoding="utf-8")
    (tmp_path / "README.md").write_text("[ok](a.md) [bad](missing.md)\n", encoding="utf-8")
    code, out = _run(tmp_path, capsys)
    assert code == 1
    assert "README.md:1: broken link -> missing.md" in out
    assert "1 broken link(s)" in out


def test_external_and_anchor_links_ignored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "README.md").write_text(
        "[w](https://example.com/x) [m](mailto:a@example.com) [h](#top)\n",
        encoding="utf-8",
    )
    assert _run(tmp_path, capsys)[0] == 0


def test_reference_links_and_next_line_destination(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "doc.md").write_text("x", encoding="utf-8")
    (tmp_path / "next.md").write_text("x", encoding="utf-8")
    (tmp_path / "README.md").write_text(
        "See [good][g], [next][n], and [bad][b].\n\n"
        "[g]: doc.md#part\n"
        "[n]:\n  next.md 'title'\n"
        '[b]: ./gone.md "title"\n'
        "[w]: https://example.com\n",
        encoding="utf-8",
    )
    code, out = _run(tmp_path, capsys)
    assert code == 1
    assert "README.md:1: broken link -> ./gone.md" in out
    assert "1 broken link(s)" in out


def test_prose_looking_like_definition_inside_paragraph(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "README.md").write_text(
        "Introductory paragraph line\n"
        "[info]: missing.md\n"
        "continues the same paragraph.\n\n"
        "Reference in paragraph [info] stays plain text.\n",
        encoding="utf-8",
    )
    assert _run(tmp_path, capsys)[0] == 0


@pytest.mark.parametrize("fence", ["```", "~~~", "````"])
def test_fenced_blocks_skipped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fence: str
) -> None:
    body = f"{fence}md\n[x](missing.md)\n{fence}\n"
    (tmp_path / "README.md").write_text(body, encoding="utf-8")
    assert _run(tmp_path, capsys)[0] == 0


def test_list_nested_fenced_block_ignored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = (
        "- Step 1:\n"
        "  ```markdown\n"
        "  [sample broken](does-not-exist.md)\n"
        "  ![sample img](missing.png)\n"
        "  ```\n"
        "- Step 2: [after](real-missing.md)\n"
    )
    (tmp_path / "README.md").write_text(body, encoding="utf-8")
    code, out = _run(tmp_path, capsys)
    assert code == 1
    assert "does-not-exist.md" not in out
    assert "missing.png" not in out
    assert "README.md:6: broken link -> real-missing.md" in out
    assert "1 broken link(s)" in out


def test_escaped_and_percent_encoded_destination_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "file(1).md").write_text("x", encoding="utf-8")
    (tmp_path / "my notes.md").write_text("x", encoding="utf-8")
    (tmp_path / "README.md").write_text(
        "[esc](file\\(1\\).md) [pct](file%281%29.md) [sp](my%20notes.md)\n",
        encoding="utf-8",
    )
    assert _run(tmp_path, capsys)[0] == 0


def test_nul_byte_in_target_reported_not_crash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "README.md").write_text("[bad](evil%00.md)\n", encoding="utf-8")
    code, out = _run(tmp_path, capsys)
    assert code == 1
    assert "README.md:1: invalid link target -> evil%00.md" in out
    assert "1 broken link(s)" in out


def test_target_outside_repo_root_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (tmp_path / "outside.md").write_text("exists but outside", encoding="utf-8")
    (root / "README.md").write_text("root\n", encoding="utf-8")
    (root / "docs" / "a.md").write_text(
        "[up](../../outside.md)\n[ok](../README.md)\n",
        encoding="utf-8",
    )
    code, out = _run(root, capsys)
    assert code == 1
    assert "a.md:1: outside repository root -> ../../outside.md" in out
    assert "1 broken link(s)" in out


def test_image_links_checked(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "ok.png").write_bytes(b"png")
    (tmp_path / "README.md").write_text(
        "![good](ok.png) ![bad](missing.png)\n",
        encoding="utf-8",
    )
    code, out = _run(tmp_path, capsys)
    assert code == 1
    assert "README.md:1: broken link -> missing.png" in out
    assert "1 broken link(s)" in out


def test_skip_dirs_ignored(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "x.md").write_text("[x](missing.md)\n", encoding="utf-8")
    assert _run(tmp_path, capsys)[0] == 0


def test_root_relative_leading_slash_resolved_and_contained(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "repo"
    (root / "docs" / "sub").mkdir(parents=True)
    (tmp_path / "outside.md").write_text("outside", encoding="utf-8")
    (root / "README.md").write_text("root\n", encoding="utf-8")
    (root / "docs" / "sub" / "a.md").write_text(
        "[root](/README.md)\n[missing](/no-such.md)\n[escape](/../outside.md)\n",
        encoding="utf-8",
    )
    code, out = _run(root, capsys)
    assert code == 1
    assert "a.md:2: broken link -> /no-such.md" in out
    assert "a.md:3: outside repository root -> /../outside.md" in out
    assert "2 broken link(s)" in out


def test_reports_the_links_own_source_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "README.md").write_text(
        "# Title\n\nA paragraph that wraps\nonto a second line and then\n[bad](missing.md) here.\n",
        encoding="utf-8",
    )
    code, out = _run(tmp_path, capsys)
    assert code == 1
    assert "README.md:5: broken link -> missing.md" in out


def test_protocol_relative_links_are_external(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "README.md").write_text(
        "[cdn](//example.com/lib.js) and ![img](//example.com/a.png)\n", encoding="utf-8"
    )
    code, out = _run(tmp_path, capsys)
    assert code == 0, out
