"""Tests for deploy/lib/pins.py, the shared commit-verification helper (FND-01 / WF-02)."""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

import pins

REPO_ROOT = Path(__file__).resolve().parent.parent
CONTAINERFILE = REPO_ROOT / "deploy" / "compose" / "Containerfile.ai-call-center"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), *args],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _make_upstream(tmp_path: Path) -> tuple[Path, str]:
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q")
    _git(upstream, "config", "user.email", "ci@example.test")
    _git(upstream, "config", "user.name", "CI")
    (upstream / "hooks.py").write_text("app_name = 'demo'\n", encoding="utf-8")
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-q", "-m", "init")
    _git(upstream, "config", "uploadpack.allowReachableSHA1InWant", "true")
    return upstream, _git(upstream, "rev-parse", "HEAD")


def _local_pins(url: str, sha: str) -> dict[str, Any]:
    data = copy.deepcopy(pins.load())
    data["sources"] = [dict(data["sources"][0], url=url, commit_sha=sha)]
    return data


def test_repository_pins_are_valid_and_match_containerfile_frontend() -> None:
    data = pins.load()
    pins.check_containerfile(data, CONTAINERFILE)
    names = [s["name"] for s in data["sources"]]
    assert names == ["frappe", "erpnext", "crm", "telephony", "helpdesk"]
    assert pins.get_value(data, "sources.frappe.commit_sha") == (
        "49789a1711d4dde2be9c6888efe35651465f4b64"
    )
    assert pins.get_value(data, "bench.version") == "5.31.1"
    requirements = (REPO_ROOT / data["bench"]["requirements"]).read_text(encoding="utf-8")
    assert f"frappe-bench=={data['bench']['version']}" in requirements
    assert "--hash=sha256:" in requirements


UPPER_SHA = "8E10A348DAAA93853DE8C36DC55EC789A440C219"


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d["sources"][1].update(commit_sha="v16.55.0"), "commit_sha"),
        (lambda d: d["sources"][1].update(commit_sha=UPPER_SHA), "commit_sha"),
        (lambda d: d["sources"].append(dict(d["sources"][1])), "duplicate"),
        (lambda d: d["sources"].reverse(), "first source must be frappe"),
        (lambda d: d.update(sources=[]), "non-empty"),
        (lambda d: d["bench"].update(version="5.31"), "bench.version"),
        (lambda d: d["image"].update(python_base="python:3.14-slim-trixie"), "python_base"),
        (lambda d: d["sources"][0].update(url="http://github.com/frappe/frappe"), "url"),
    ],
)
def test_validate_rejects_malformed_pins(mutate: Any, message: str) -> None:
    data = copy.deepcopy(pins.load())
    mutate(data)
    with pytest.raises(pins.PinError, match=message):
        pins.validate(data)


def test_containerfile_frontend_must_match(tmp_path: Path) -> None:
    bad = tmp_path / "Containerfile"
    bad.write_text("# syntax=docker/dockerfile:1\nFROM scratch\n", encoding="utf-8")
    with pytest.raises(pins.PinError, match="first line"):
        pins.check_containerfile(pins.load(), bad)


def test_fetch_by_sha_verifies_head_and_refuses_existing_tree(tmp_path: Path) -> None:
    upstream, sha = _make_upstream(tmp_path)
    data = _local_pins(upstream.as_uri(), sha)
    dest = tmp_path / "verified"

    pins.fetch(data, dest)
    assert pins.head_sha(dest / "frappe") == sha
    pins.verify_apps(data, dest)

    with pytest.raises(pins.PinError, match="already exists"):
        pins.fetch(data, dest)


def test_fetch_fails_for_unknown_sha(tmp_path: Path) -> None:
    upstream, _ = _make_upstream(tmp_path)
    data = _local_pins(upstream.as_uri(), "0" * 40)
    with pytest.raises(subprocess.CalledProcessError):
        pins.fetch(data, tmp_path / "verified")


def test_verify_apps_detects_moved_head(tmp_path: Path) -> None:
    upstream, sha = _make_upstream(tmp_path)
    data = _local_pins(upstream.as_uri(), sha)
    pins.fetch(data, tmp_path / "verified")
    repo = tmp_path / "verified" / "frappe"
    identity = ("-c", "user.email=ci@example.test", "-c", "user.name=CI")
    _git(repo, *identity, "commit", "-q", "--allow-empty", "-m", "drift")
    with pytest.raises(pins.PinError, match="!= pinned"):
        pins.verify_apps(data, tmp_path / "verified")


def test_verify_frappe_docker_requires_pinned_head_and_clean_tree(tmp_path: Path) -> None:
    upstream, sha = _make_upstream(tmp_path)
    data = copy.deepcopy(pins.load())
    data["frappe_docker"]["commit_sha"] = sha
    pins.verify_frappe_docker(data, upstream)

    (upstream / "hooks.py").write_text("tampered = True\n", encoding="utf-8")
    with pytest.raises(pins.PinError, match="not clean"):
        pins.verify_frappe_docker(data, upstream)
    _git(upstream, "checkout", "-q", "--", "hooks.py")

    (upstream / ".env").write_text("X=1\n", encoding="utf-8")
    with pytest.raises(pins.PinError, match="not clean"):
        pins.verify_frappe_docker(data, upstream)


def test_cli_versions_and_get(capsys: pytest.CaptureFixture[str]) -> None:
    assert pins.main(["versions"]) == 0
    versions = json.loads(capsys.readouterr().out)
    assert versions["frappe"] == "16.56.0"
    assert pins.main(["get", "frappe_docker.commit_sha"]) == 0
    assert capsys.readouterr().out.strip() == "61d35da827ebc04d01b64c9e78385597ccebc9d8"
    assert pins.main(["get", "sources.nope.commit_sha"]) == 1
