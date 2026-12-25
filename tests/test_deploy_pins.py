"""Tests for deploy/lib/pins.py, the shared commit-verification helper (FND-01 / WF-02)."""

from __future__ import annotations

import copy
import json
import re
import subprocess
import time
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
    assert names == ["frappe", "erpnext", "crm", "telephony", "helpdesk", "insights"]
    assert pins.get_value(data, "sources.frappe.commit_sha") == (
        "314dec450f578db4f4cd1987b152563648b32010"
    )
    assert pins.get_value(data, "sources.insights.commit_sha") == (
        "5e46a016035d55d70739a6eb7f0cc97f8bee4341"
    )
    assert pins.get_value(data, "sources.insights.version") == "3.51.2"
    assert pins.get_value(data, "image.tag") == "ai-call-center-frappe:v16.65.0"
    assert pins.get_value(data, "bench.version") == "5.31.1"
    requirements = (REPO_ROOT / data["bench"]["requirements"]).read_text(encoding="utf-8")
    assert f"frappe-bench=={data['bench']['version']}" in requirements
    assert "--hash=sha256:" in requirements


def test_receptionist_image_pins_are_read_through_pins_py() -> None:
    data = pins.load()
    assert pins.get_value(data, "receptionist.tag") == "ai-call-center-receptionist:0.1.0"
    assert pins.get_value(data, "receptionist.uv_version") == "0.13.10"
    assert len(pins.get_value(data, "receptionist.uv_sha256_linux_x64")) == 64
    assert len(pins.get_value(data, "receptionist.uv_sha256_linux_arm64")) == 64
    # The worker's base image is the Frappe image's pinned Python base, not a second copy.
    assert pins.get_value(data, "image.python_base").startswith("python:3.14-slim-trixie@sha256:")
    pins.check_containerfile(data, REPO_ROOT / "deploy/compose/Containerfile.receptionist")
    # The agent requires exactly this uv version (agent/pyproject.toml [tool.uv] required-version).
    agent = (REPO_ROOT / "agent/pyproject.toml").read_text(encoding="utf-8")
    assert f'required-version = "=={data["receptionist"]["uv_version"]}"' in agent


def test_redis_cache_image_is_redis_8_with_a_digest() -> None:
    # Helpdesk's KB index (FT.CREATE) runs on redis_cache; Redis 7.4 has no RediSearch.
    text = (REPO_ROOT / "deploy" / "compose" / "compose.pins.yaml").read_text(encoding="utf-8")
    match = re.search(r"^  redis-cache:\n(?:    .*\n)*?    image: (\S+)$", text, re.MULTILINE)
    assert match is not None
    assert match.group(1) == (
        "redis:8.6.8-alpine@sha256:91c71f9ea78fa3fe268ff832a985c48e592244f707993773f8b3e1b244ac1137"
    )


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
        (lambda d: d.pop("receptionist"), "receptionist required"),
        (lambda d: d["receptionist"].update(uv_version="0.13"), "uv_version"),
        (lambda d: d["receptionist"].update(uv_sha256_linux_x64="ABC"), "uv_sha256_linux_x64"),
        (lambda d: d["receptionist"].update(tag=""), "receptionist.tag"),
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


def test_fetch_fails_for_unknown_sha(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps = _record_sleeps(monkeypatch)
    upstream, _ = _make_upstream(tmp_path)
    data = _local_pins(upstream.as_uri(), "0" * 40)
    with pytest.raises(subprocess.CalledProcessError):
        pins.fetch(data, tmp_path / "verified")
    assert sleeps == [5, 15, 45]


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
    assert versions["frappe"] == "16.65.0"
    assert versions["insights"] == "3.51.2"
    assert pins.main(["get", "frappe_docker.commit_sha"]) == 0
    assert capsys.readouterr().out.strip() == "61d35da827ebc04d01b64c9e78385597ccebc9d8"
    assert pins.main(["get", "sources.nope.commit_sha"]) == 1


def test_flow_package_is_hash_locked_and_asserted_in_build() -> None:
    # Council D1: frappe 16.65 pulls frappe-flow 0.1.30 unhashed; the image reinstalls it locked.
    lock = (REPO_ROOT / "deploy" / "requirements-flow.txt").read_text(encoding="utf-8")
    assert "frappe-flow==0.1.30 \\" in lock
    assert "litellm==1.103.2 \\" in lock
    # 2 frappe-flow artifacts (wheel + sdist) and 8 litellm artifacts are locked.
    assert lock.count("--hash=sha256:") == 10
    assert "--hash=sha256:84ec434b01a5ecbf1949a6fdbb8bb8805df1184bc270fc0420b11f9067ba6dab" in lock

    containerfile = (REPO_ROOT / "deploy" / "compose" / "Containerfile.ai-call-center").read_text(
        encoding="utf-8"
    )
    assert "--require-hashes --no-deps --force-reinstall" in containerfile
    assert "requirements-flow.txt" in containerfile

    build = (REPO_ROOT / "deploy" / "build-image.sh").read_text(encoding="utf-8")
    assert 'FLOW_VERSION="0.1.30"' in build
    assert (
        (REPO_ROOT / "deploy" / "licenses" / "frappe-flow-0.1.30-LICENSE.txt")
        .read_text(encoding="utf-8")
        .startswith("MIT License")
    )


def test_insights_is_installed_after_its_frappe_floor_with_security_section() -> None:
    # Insights' Desk embedding needs Frappe >= v16.60.0 (R3-INSIGHTS.md); the pin must meet it.
    data = pins.load()
    version = pins.get_value(data, "sources.frappe.version")
    assert tuple(int(p) for p in version.split(".")) >= (16, 60, 0)

    script = (REPO_ROOT / "deploy" / "create-site.sh").read_text(encoding="utf-8")
    line = next(ln for ln in script.splitlines() if ln.startswith("APPS_IN_ORDER=("))
    apps = line[len("APPS_IN_ORDER=(") : -1].split()
    assert "insights" in apps
    assert apps.index("insights") > apps.index("helpdesk")
    assert apps[-1] == "ai_call_center"

    readme = (REPO_ROOT / "deploy" / "README.md").read_text(encoding="utf-8")
    assert "### 5.1 Insights security settings (required)" in readme
    heading = "### 5.1 Insights security settings (required)"
    section = readme.split(heading, 1)[1].split("\n## ", 1)[0]
    required_terms = (
        "stored = 1",
        "AI Action Log",
        "public dashboards",
        "Run as owner",
        "Insights Admin",
    )
    for required in required_terms:
        assert required in section, required


def _frappe_only() -> dict[str, Any]:
    data = copy.deepcopy(pins.load())
    data["sources"] = data["sources"][:1]
    return data


def _git_failure(code: int = 128) -> subprocess.CalledProcessError:
    return subprocess.CalledProcessError(code, ["git", "fetch"], stderr="fatal: 403")


def _install_fake_git(
    monkeypatch: pytest.MonkeyPatch,
    fetch_outcomes: list[BaseException | None],
    head: str,
) -> list[tuple[str, ...]]:
    """Replace the git call: fetches follow fetch_outcomes in order, rev-parse returns head."""
    calls: list[tuple[str, ...]] = []
    outcomes = list(fetch_outcomes)

    def fake_git(*args: str, cwd: Path | None = None) -> str:
        calls.append(args)
        if "fetch" in args:
            outcome = outcomes.pop(0)
            if outcome is not None:
                raise outcome
            return ""
        if "rev-parse" in args:
            return head
        return ""

    monkeypatch.setattr(pins, "_git", fake_git)
    return calls


def _record_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    sleeps: list[int] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    return sleeps


def _fetch_calls(calls: list[tuple[str, ...]]) -> int:
    return sum(1 for call in calls if "fetch" in call)


def test_fetch_retries_network_failure_and_succeeds_on_third_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data = _frappe_only()
    sha = data["sources"][0]["commit_sha"]
    calls = _install_fake_git(monkeypatch, [_git_failure(), _git_failure(), None], head=sha)
    sleeps = _record_sleeps(monkeypatch)

    pins.fetch(data, tmp_path / "verified")

    assert _fetch_calls(calls) == 3
    assert sleeps == [5, 15]
    err_lines = capsys.readouterr().err.splitlines()
    assert len(err_lines) == 2
    assert all(line.startswith("frappe: fetch attempt") for line in err_lines)
    assert all("https://" not in line for line in err_lines)


def test_fetch_raises_original_error_after_four_attempts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _frappe_only()
    sha = data["sources"][0]["commit_sha"]
    failures: list[BaseException | None] = [_git_failure(code) for code in (1, 2, 3, 128)]
    calls = _install_fake_git(monkeypatch, failures, head=sha)
    sleeps = _record_sleeps(monkeypatch)

    with pytest.raises(subprocess.CalledProcessError) as info:
        pins.fetch(data, tmp_path / "verified")

    assert info.value is failures[-1]
    assert _fetch_calls(calls) == 4
    assert sleeps == [5, 15, 45]


def test_fetch_success_on_first_attempt_does_not_sleep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data = _frappe_only()
    sha = data["sources"][0]["commit_sha"]
    calls = _install_fake_git(monkeypatch, [None], head=sha)
    sleeps = _record_sleeps(monkeypatch)

    pins.fetch(data, tmp_path / "verified")

    assert _fetch_calls(calls) == 1
    assert sleeps == []
    assert capsys.readouterr().err == ""


def test_head_mismatch_after_successful_fetch_is_not_retried(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _frappe_only()
    wrong_head = "0" * 40
    calls = _install_fake_git(monkeypatch, [None, None, None, None], head=wrong_head)
    sleeps = _record_sleeps(monkeypatch)

    with pytest.raises(pins.PinError, match="!= pinned"):
        pins.fetch(data, tmp_path / "verified")

    assert _fetch_calls(calls) == 1
    assert sleeps == []


NLTK_COMMIT = "550b6625bcef1f2abff2ff770a5a0d272c9c6b2a"
NLTK_TAGGER_SHA256 = "6025f530624335c67d6547d44757b357b4e79bae030a0383e9887a92c1718f0b"


def test_image_bakes_nltk_data_and_procps_for_helpdesk_offline() -> None:
    # P-104 / P-121 / P-131: helpdesk.search.download_corpus (frappe/helpdesk at the pinned
    # commit) looks for three nltk zips and downloads any that is missing. The image holds the POS
    # tagger for real (pinned, checksum-verified). Its tokenizer and corpus zips are placeholders
    # the build writes, so nothing is downloaded and Helpdesk loses noun phrases. procps gives ps.
    data = pins.load()
    assert pins.get_value(data, "image.nltk_data_commit") == NLTK_COMMIT
    assert (
        pins.get_value(data, "image.nltk_data_sha256_averaged_perceptron_tagger_eng")
        == NLTK_TAGGER_SHA256
    )

    containerfile = CONTAINERFILE.read_text(encoding="utf-8")
    assert re.search(r"\bprocps\b", containerfile)
    assert "/usr/share/nltk_data" in containerfile
    assert "sha256sum -c -" in containerfile
    assert "/home/frappe/nltk_data" not in containerfile
    assert "ARG NLTK_DATA_COMMIT\n" in containerfile
    assert "ARG NLTK_SHA256_AVERAGED_PERCEPTRON_TAGGER_ENG\n" in containerfile

    build = (REPO_ROOT / "deploy" / "build-image.sh").read_text(encoding="utf-8")
    assert "check-image-offline.sh" in build
    assert "--build-arg=NLTK_DATA_COMMIT=$(pin image.nltk_data_commit)" in build
    assert (
        "--build-arg=NLTK_SHA256_AVERAGED_PERCEPTRON_TAGGER_ENG="
        "$(pin image.nltk_data_sha256_averaged_perceptron_tagger_eng)"
    ) in build

    proof = (REPO_ROOT / "deploy" / "check-image-offline.sh").read_text(encoding="utf-8")
    assert "--network none" in proof
    assert "ps" in proof
    for resource in (
        "taggers/averaged_perceptron_tagger_eng.zip",
        "tokenizers/punkt_tab.zip",
        "corpora/brown.zip",
    ):
        assert resource in proof
    # The offline proof checks the tagger (pos_tags) and the noun phrase loss (MissingCorpusError).
    assert "pos_tags" in proof
    assert "MissingCorpusError" in proof


def test_nltk_tagger_download_retries_with_bounded_limits() -> None:
    # The tagger download is the only NLTK download left in the image. A transient 5xx or a stalled
    # connection must not fail the build, but the retry is bounded in attempts, total time and per
    # attempt, and the checksum line still follows the download.
    lines = CONTAINERFILE.read_text(encoding="utf-8").splitlines()
    starts = [i for i, line in enumerate(lines) if "curl -fsSL" in line and "--retry" in line]
    assert len(starts) == 1
    # The command continues on the next line (-o and the URL).
    command = " ".join(line.strip() for line in lines[starts[0] : starts[0] + 2])
    for option in (
        "curl -fsSL",
        "--retry 5",
        "--retry-max-time 300",
        "--connect-timeout 15",
        "--max-time 120",
    ):
        assert option in command, option
    assert "--retry-delay" not in command
    assert "--retry-all-errors" not in command
    assert '"${base}/$1/$2.zip"' in command
    assert any("sha256sum -c -" in lines[j] for j in range(starts[0] + 2, starts[0] + 4))


def test_no_real_brown_or_punkt_tab_is_fetched_or_pinned() -> None:
    # The image does not fetch, pin or verify the real NLTK brown and punkt_tab packages. Their
    # zips are placeholders the build writes itself, and the offline proof checks that they stay so.
    data = pins.load()
    assert all("brown" not in key and "punkt" not in key for key in data["image"])

    containerfile = CONTAINERFILE.read_text(encoding="utf-8")
    assert "NLTK_SHA256_BROWN" not in containerfile
    assert "NLTK_SHA256_PUNKT_TAB" not in containerfile
    assert "fetch corpora brown" not in containerfile
    assert "fetch tokenizers punkt_tab" not in containerfile
    # Each placeholder zip is written by its own zip command from the one README text file, and the
    # four punkt files are created empty.
    assert (
        'python3 -m zipfile -c "${root}/corpora/brown.zip" "${stage}/README.txt"' in containerfile
    )
    assert (
        'python3 -m zipfile -c "${root}/tokenizers/punkt_tab.zip" "${stage}/README.txt"'
        in containerfile
    )
    assert ': > "${root}/tokenizers/punkt_tab/english/${f}"' in containerfile
    assert (
        "for f in collocations.tab sent_starters.txt abbrev_types.txt ortho_context.tab"
        in containerfile
    )

    build = (REPO_ROOT / "deploy" / "build-image.sh").read_text(encoding="utf-8")
    assert "NLTK_SHA256_BROWN" not in build
    assert "NLTK_SHA256_PUNKT_TAB" not in build

    pins_py = (REPO_ROOT / "deploy" / "lib" / "pins.py").read_text(encoding="utf-8")
    assert "brown" not in pins_py
    assert "punkt" not in pins_py


def test_validate_rejects_malformed_nltk_pins() -> None:
    data = copy.deepcopy(pins.load())
    data["image"]["nltk_data_commit"] = "v16"
    with pytest.raises(pins.PinError, match="nltk_data_commit"):
        pins.validate(data)
    data = copy.deepcopy(pins.load())
    data["image"]["nltk_data_sha256_averaged_perceptron_tagger_eng"] = "ABC"
    with pytest.raises(pins.PinError, match="nltk_data_sha256_averaged_perceptron_tagger_eng"):
        pins.validate(data)
