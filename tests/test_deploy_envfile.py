"""Tests for deploy/lib/envfile.py, the dotenv subset shared by create-site.sh and Compose."""

from __future__ import annotations

from pathlib import Path

import pytest

import envfile

REPO_ROOT = Path(__file__).resolve().parent.parent
GOOD = "DB_PASSWORD=s3cret-db\nADMIN_PASSWORD='adm in'\nN8N_ENCRYPTION_KEY=\"abc123\"\n"


def test_parses_supported_subset() -> None:
    text = "# comment\n\n  # indented comment\n" + GOOD + "EMPTY=\r\n"
    assert envfile.parse(text) == {
        "DB_PASSWORD": "s3cret-db",
        "ADMIN_PASSWORD": "adm in",
        "N8N_ENCRYPTION_KEY": "abc123",
        "EMPTY": "",
    }


@pytest.mark.parametrize(
    "line",
    [
        "DB_PASSWORD=abc # inline comment",
        "DB_PASSWORD=abc#hash",
        "DB_PASSWORD=$OTHER",
        "DB_PASSWORD=${OTHER}",
        'DB_PASSWORD="has $interp"',
        'DB_PASSWORD="esc\\n"',
        "DB_PASSWORD='unterminated",
        "DB_PASSWORD=\"mismatch'",
        "DB_PASSWORD=two words",
        "DB_PASSWORD= leading",
        "DB_PASSWORD =x",
        "export DB_PASSWORD=x",
        "1BAD=x",
        "NOEQUALS",
        "DB_PASSWORD=`cmd`",
    ],
)
def test_rejects_lines_outside_subset(line: str) -> None:
    with pytest.raises(envfile.EnvFileError, match="line 1"):
        envfile.parse(line + "\n")


def test_rejects_duplicate_keys() -> None:
    with pytest.raises(envfile.EnvFileError, match="duplicate key DB_PASSWORD"):
        envfile.parse("DB_PASSWORD=a\nDB_PASSWORD=b\n")


@pytest.mark.parametrize("key", ["DB_PASSWORD", "ADMIN_PASSWORD", "N8N_ENCRYPTION_KEY"])
def test_preflight_rejects_placeholders_and_missing(key: str) -> None:
    values = envfile.parse(GOOD)
    values[key] = "CHANGE_ME_SOMETHING"
    with pytest.raises(envfile.EnvFileError, match=key):
        envfile.preflight(values)
    del values[key]
    with pytest.raises(envfile.EnvFileError, match=key):
        envfile.preflight(values)


def test_env_example_parses_but_fails_preflight() -> None:
    values = envfile.parse((REPO_ROOT / "deploy/compose/.env.example").read_text(encoding="utf-8"))
    assert values["DB_PASSWORD"].startswith("CHANGE_ME")
    with pytest.raises(envfile.EnvFileError):
        envfile.preflight(values)


def test_cli_get_does_not_echo_on_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env = tmp_path / ".env"
    env.write_text(GOOD, encoding="utf-8")
    assert envfile.main(["get", str(env), "DB_PASSWORD"]) == 0
    assert capsys.readouterr().out == "s3cret-db"

    env.write_text(GOOD + "DB_PASSWORD=s3cret-db\n", encoding="utf-8")
    assert envfile.main(["check", str(env)]) == 1
    captured = capsys.readouterr()
    assert "duplicate" in captured.err
    assert "s3cret-db" not in captured.err + captured.out
