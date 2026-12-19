"""Synthetic threat and hermeticity tests for gitleaks history-range scans.

The ``--log-opts`` argument shapes exercised here mirror the inline bash
range-selection logic in ``.github/workflows/ci.yml``:

1. ``pull_request``: ``-m --full-history <base>..<head>``
2. ``push`` (valid non-zero ``BEFORE`` present in clone): ``-m --full-history <before>..<sha>``
3. ``push`` (missing/zero/unknown ``BEFORE``): ``-m --full-history <sha>``
4. ``merge_group``: ``-m --full-history <merge_group.base_sha>..<merge_group.head_sha>``
"""

import json
import os
import secrets
import shutil
import string
import subprocess
import textwrap
from dataclasses import dataclass
from pathlib import Path

import pytest

EXPECTED_RULE_ID = "github-pat"


@dataclass(frozen=True)
class HermeticGit:
    """Isolated git/gitleaks execution environment rooted under a tmp directory."""

    env: dict[str, str]
    hooks_dir: Path

    def git(self, repo: Path, *args: str) -> str:
        git_bin = shutil.which("git")
        assert git_bin is not None
        proc = subprocess.run(  # noqa: S603
            [
                git_bin,
                "-c",
                "commit.gpgsign=false",
                "-c",
                f"core.hooksPath={self.hooks_dir}",
                "-C",
                str(repo),
                *args,
            ],
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def init_repo(self, parent: Path, name: str = "repo") -> Path:
        repo = parent / name
        repo.mkdir()
        self.git(repo, "init", "--template=", "-b", "main")
        self.git(repo, "config", "user.name", "Test Bot")
        self.git(repo, "config", "user.email", "test@example.invalid")
        return repo

    def commit_file(self, repo: Path, filename: str, content: str, message: str) -> str:
        (repo / filename).write_text(content, encoding="utf-8")
        self.git(repo, "add", filename)
        self.git(repo, "commit", "-m", message)
        return self.git(repo, "rev-parse", "HEAD")


def _build_hermetic_env(tmp_path: Path) -> tuple[dict[str, str], Path]:
    """Build a subprocess env stripped of all ``GIT_*`` keys and host config."""
    home_dir = tmp_path / "_hermetic_home"
    xdg_dir = tmp_path / "_hermetic_xdg"
    hooks_dir = tmp_path / "_hermetic_hooks"
    global_cfg = tmp_path / "_hermetic_gitconfig"
    home_dir.mkdir(parents=True, exist_ok=True)
    xdg_dir.mkdir(parents=True, exist_ok=True)
    hooks_dir.mkdir(parents=True, exist_ok=True)
    global_cfg.write_text("", encoding="utf-8")

    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        {
            "HOME": str(home_dir),
            "XDG_CONFIG_HOME": str(xdg_dir),
            "GIT_CONFIG_GLOBAL": str(global_cfg),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.attributesFile",
            "GIT_CONFIG_VALUE_0": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CEILING_DIRECTORIES": str(tmp_path.parent),
        }
    )
    return env, hooks_dir


@pytest.fixture
def hermetic(tmp_path: Path) -> HermeticGit:
    """Provide an isolated git/gitleaks env with no host HOME/XDG/GIT_* leakage."""
    env, hooks_dir = _build_hermetic_env(tmp_path)
    return HermeticGit(env=env, hooks_dir=hooks_dir)


def _synthetic_secret() -> str:
    """Generate a high-entropy synthetic token at runtime (never literal in source)."""
    prefix = "ghp" + "_"
    alphabet = string.ascii_letters + string.digits
    return prefix + "".join(secrets.choice(alphabet) for _ in range(36))


def _gitleaks_bin() -> str:
    configured = os.environ.get("GITLEAKS_BIN", "").strip()
    if configured:
        if Path(configured).is_file():
            return configured
        if os.environ.get("CI", "").lower() == "true":
            pytest.fail(f"CI=true but GITLEAKS_BIN does not exist: {configured}")
    found = shutil.which("gitleaks")
    if found:
        return found
    if os.environ.get("CI", "").lower() == "true":
        pytest.fail("CI=true but gitleaks binary not found (GITLEAKS_BIN unset or missing)")
    pytest.skip("gitleaks binary not available locally (set GITLEAKS_BIN to run)")


def _owner_gitleaks_flags(control_dir: Path) -> list[str]:
    """Return owner-controlled gitleaks flags stored outside the scanned repo."""
    control_dir.mkdir(parents=True, exist_ok=True)
    cfg = control_dir / "gitleaks.toml"
    cfg.write_text("[extend]\nuseDefault = true\n", encoding="utf-8")
    empty_ignore = control_dir / ".gitleaksignore"
    empty_ignore.write_text("", encoding="utf-8")
    return [
        "--config",
        str(cfg),
        "--ignore-gitleaks-allow",
        "--gitleaks-ignore-path",
        str(empty_ignore),
    ]


def _run_gitleaks(
    gitleaks: str,
    repo: Path,
    hermetic: HermeticGit,
    log_opts: str,
    *,
    report_path: Path | None = None,
    extra_args: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    args = [
        "git",
        f"--log-opts={log_opts}",
        *(extra_args or []),
        "--redact",
        "--no-banner",
        "--exit-code",
        "1",
    ]
    if report_path is not None:
        args = [*args, "--report-format", "json", "--report-path", str(report_path)]
    return subprocess.run(  # noqa: S603
        [gitleaks, *args],
        cwd=repo,
        env=hermetic.env,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_gitleaks_dir(
    gitleaks: str,
    repo: Path,
    hermetic: HermeticGit,
    *,
    report_path: Path | None = None,
    extra_args: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    args = [
        "dir",
        ".",
        *(extra_args or []),
        "--redact",
        "--no-banner",
        "--exit-code",
        "1",
    ]
    if report_path is not None:
        args = [*args, "--report-format", "json", "--report-path", str(report_path)]
    return subprocess.run(  # noqa: S603
        [gitleaks, *args],
        cwd=repo,
        env=hermetic.env,
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_gitleaks_finding(
    gitleaks: str,
    repo: Path,
    hermetic: HermeticGit,
    log_opts: str,
    report_path: Path,
    *,
    expected_rule_id: str,
    expected_file: str,
    expected_commit: str,
) -> None:
    proc = _run_gitleaks(gitleaks, repo, hermetic, log_opts, report_path=report_path)
    if proc.returncode == 0:
        pytest.fail(f"expected gitleaks finding (exit 1), got clean exit 0; stderr={proc.stderr!r}")
    if proc.returncode != 1:
        pytest.fail(
            f"gitleaks scanner error (exit {proc.returncode}, expected 1): "
            f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
        )
    if not report_path.is_file():
        pytest.fail(f"gitleaks exited 1 but JSON report is missing: {report_path}")
    try:
        findings = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        pytest.fail(f"gitleaks JSON report unreadable or invalid ({exc}): {report_path}")
    if not isinstance(findings, list):
        pytest.fail(f"gitleaks JSON report must be a list, got {type(findings).__name__}")
    matched = any(
        isinstance(item, dict)
        and item.get("RuleID") == expected_rule_id
        and item.get("File") == expected_file
        and item.get("Commit") == expected_commit
        for item in findings
    )
    if not matched:
        pytest.fail(
            f"expected finding (RuleID={expected_rule_id!r}, File={expected_file!r}, "
            f"Commit={expected_commit!r}) not in report: {findings!r}"
        )


def _assert_gitleaks_clean(
    gitleaks: str,
    repo: Path,
    hermetic: HermeticGit,
    log_opts: str,
) -> None:
    proc = _run_gitleaks(gitleaks, repo, hermetic, log_opts)
    if proc.returncode == 1:
        pytest.fail(f"unexpected gitleaks finding on clean control: stderr={proc.stderr!r}")
    if proc.returncode != 0:
        pytest.fail(
            f"gitleaks scanner error on clean control (exit {proc.returncode}): "
            f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
        )


def test_hermetic_fixture_ignores_parent_git_dir_and_work_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    # Set up a disposable sentinel repo before poisoning the parent env.
    setup_env, setup_hooks = _build_hermetic_env(tmp_path / "setup")
    setup = HermeticGit(env=setup_env, hooks_dir=setup_hooks)
    sentinel = setup.init_repo(tmp_path, "sentinel")
    sentinel_head = setup.commit_file(sentinel, "sentinel.txt", "untouched\n", "sentinel init")
    sentinel_objects = setup.git(sentinel, "count-objects", "-v")

    # Poison parent env with GIT_DIR and GIT_WORK_TREE pointing at the sentinel repo.
    monkeypatch.setenv("GIT_DIR", str(sentinel / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(sentinel))

    isolated: HermeticGit = request.getfixturevalue("hermetic")
    assert not any(
        k.startswith("GIT_")
        and k
        not in {
            "GIT_ATTR_NOSYSTEM",
            "GIT_CONFIG_COUNT",
            "GIT_CONFIG_GLOBAL",
            "GIT_CONFIG_KEY_0",
            "GIT_CONFIG_NOSYSTEM",
            "GIT_CONFIG_VALUE_0",
            "GIT_TERMINAL_PROMPT",
            "GIT_CEILING_DIRECTORIES",
        }
        for k in isolated.env
    )
    assert isolated.env["GIT_CEILING_DIRECTORIES"] == str(tmp_path.parent)

    repo = isolated.init_repo(tmp_path, "isolated_repo")
    isolated_head = isolated.commit_file(repo, "isolated.txt", "hello\n", "isolated commit")
    assert isolated_head != sentinel_head
    assert not (sentinel / "isolated.txt").exists()
    assert setup.git(sentinel, "rev-parse", "HEAD") == sentinel_head
    assert setup.git(sentinel, "count-objects", "-v") == sentinel_objects


def test_threat_a_ordinary_commit_in_range(tmp_path: Path, hermetic: HermeticGit) -> None:
    gitleaks = _gitleaks_bin()
    repo = hermetic.init_repo(tmp_path, "positive")
    base = hermetic.commit_file(repo, "app.txt", "clean\n", "base")
    leak_sha = hermetic.commit_file(repo, "leak.txt", f"token={_synthetic_secret()}\n", "add")
    head = hermetic.commit_file(repo, "leak.txt", "redacted\n", "remove secret")

    # Shape 1 (pull_request: base..head) & Shape 2 (push with baseline: before..sha)
    range_opts = f"-m --full-history {base}..{head}"
    _assert_gitleaks_finding(
        gitleaks,
        repo,
        hermetic,
        range_opts,
        tmp_path / "threat_a_range.json",
        expected_rule_id=EXPECTED_RULE_ID,
        expected_file="leak.txt",
        expected_commit=leak_sha,
    )

    # Clean control exercising the same ordinary-commit range traversal.
    clean_repo = hermetic.init_repo(tmp_path, "clean")
    c_base = hermetic.commit_file(clean_repo, "app.txt", "clean\n", "base")
    hermetic.commit_file(clean_repo, "leak.txt", "placeholder\n", "add clean")
    c_head = hermetic.commit_file(clean_repo, "leak.txt", "updated\n", "update clean")

    _assert_gitleaks_clean(gitleaks, clean_repo, hermetic, f"-m --full-history {c_base}..{c_head}")


def test_threat_b_secret_only_in_intermediate_merge_commit(
    tmp_path: Path, hermetic: HermeticGit
) -> None:
    gitleaks = _gitleaks_bin()
    repo = hermetic.init_repo(tmp_path, "positive")
    base = hermetic.commit_file(repo, "shared.txt", "v1\n", "base")

    hermetic.git(repo, "checkout", "-b", "side")
    hermetic.commit_file(repo, "side.txt", "side clean\n", "side work")

    hermetic.git(repo, "checkout", "main")
    hermetic.commit_file(repo, "main.txt", "main clean\n", "main work")

    # Introduce a secret only during conflict/merge resolution, then clean it in a later commit.
    hermetic.git(repo, "merge", "--no-ff", "--no-commit", "side")
    (repo / "shared.txt").write_text(f"merge_secret={_synthetic_secret()}\n", encoding="utf-8")
    hermetic.git(repo, "add", "shared.txt")
    hermetic.git(repo, "commit", "-m", "merge with secret")
    merge_sha = hermetic.git(repo, "rev-parse", "HEAD")
    head = hermetic.commit_file(repo, "shared.txt", "v2 clean\n", "cleanup")

    # Shape 1 & Shape 2: -m --full-history <base>..<head>
    range_opts = f"-m --full-history {base}..{head}"
    _assert_gitleaks_finding(
        gitleaks,
        repo,
        hermetic,
        range_opts,
        tmp_path / "threat_b_range.json",
        expected_rule_id=EXPECTED_RULE_ID,
        expected_file="shared.txt",
        expected_commit=merge_sha,
    )

    # Clean control exercising the same --no-ff merge topology and range traversal.
    clean_repo = hermetic.init_repo(tmp_path, "clean")
    c_base = hermetic.commit_file(clean_repo, "shared.txt", "v1\n", "base")
    hermetic.git(clean_repo, "checkout", "-b", "side")
    hermetic.commit_file(clean_repo, "side.txt", "side clean\n", "side work")
    hermetic.git(clean_repo, "checkout", "main")
    hermetic.commit_file(clean_repo, "main.txt", "main clean\n", "main work")
    hermetic.git(clean_repo, "merge", "--no-ff", "--no-commit", "side")
    (clean_repo / "shared.txt").write_text("merge_clean=ok\n", encoding="utf-8")
    hermetic.git(clean_repo, "add", "shared.txt")
    hermetic.git(clean_repo, "commit", "-m", "clean merge")
    c_head = hermetic.commit_file(clean_repo, "shared.txt", "v2 clean\n", "cleanup")

    _assert_gitleaks_clean(gitleaks, clean_repo, hermetic, f"-m --full-history {c_base}..{c_head}")


def test_threat_c_push_missing_baseline_scans_tip_ancestry_only(
    tmp_path: Path, hermetic: HermeticGit
) -> None:
    gitleaks = _gitleaks_bin()
    repo = hermetic.init_repo(tmp_path)
    hermetic.commit_file(repo, "init.txt", "clean\n", "init")

    # Unrelated branch with a secret must NOT be scanned when scanning main's ancestry.
    hermetic.git(repo, "checkout", "-b", "unrelated")
    hermetic.commit_file(repo, "unrelated.txt", f"token={_synthetic_secret()}\n", "unrelated leak")

    hermetic.git(repo, "checkout", "main")
    clean_tip = hermetic.commit_file(repo, "main.txt", "still clean\n", "clean main")
    # Shape 3 (push without baseline): -m --full-history <sha>
    _assert_gitleaks_clean(gitleaks, repo, hermetic, f"-m --full-history {clean_tip}")

    # A secret in main's own ancestry (even if removed before tip) IS detected.
    leak_sha = hermetic.commit_file(repo, "hist.txt", f"token={_synthetic_secret()}\n", "leak")
    leaky_tip = hermetic.commit_file(repo, "hist.txt", "clean again\n", "cleanup")
    _assert_gitleaks_finding(
        gitleaks,
        repo,
        hermetic,
        f"-m --full-history {leaky_tip}",
        tmp_path / "threat_c_push.json",
        expected_rule_id=EXPECTED_RULE_ID,
        expected_file="hist.txt",
        expected_commit=leak_sha,
    )


def test_pr_suppression_files_and_allow_comment_do_not_suppress_scans(
    tmp_path: Path, hermetic: HermeticGit
) -> None:
    gitleaks = _gitleaks_bin()
    owner_flags = _owner_gitleaks_flags(tmp_path / "owner_ctrl")
    repo = hermetic.init_repo(tmp_path, "suppressed")
    base = hermetic.commit_file(repo, "init.txt", "clean\n", "init")

    # PR-controlled .gitleaks.toml allowlisting ghp_.* tokens.
    hermetic.commit_file(
        repo,
        ".gitleaks.toml",
        "[extend]\nuseDefault = true\n[allowlist]\nregexes = ['''ghp_.*''']\n",
        "pr gitleaks config",
    )
    # Secret with inline gitleaks:allow comment.
    secret = _synthetic_secret()
    leak_sha = hermetic.commit_file(
        repo,
        "suppressed.txt",
        f"token={secret} # gitleaks:allow\n",
        "add secret with allow comment",
    )
    head = hermetic.commit_file(repo, "suppressed.txt", "clean\n", "cleanup")

    # `dir .` on a working tree that still has a secret + .gitleaks.toml + gitleaks:allow.
    (repo / "working_secret.txt").write_text(f"token={secret} # gitleaks:allow\n", encoding="utf-8")
    dir_report = tmp_path / "dir_report.json"
    dir_proc = _run_gitleaks_dir(
        gitleaks,
        repo,
        hermetic,
        report_path=dir_report,
        extra_args=owner_flags,
    )
    assert dir_proc.returncode == 1, f"dir scan unexpectedly passed: {dir_proc.stderr!r}"
    dir_findings = json.loads(dir_report.read_text(encoding="utf-8"))
    assert any(
        item.get("RuleID") == EXPECTED_RULE_ID and item.get("File") == "working_secret.txt"
        for item in dir_findings
    )

    # `git --log-opts=...` must still fail with exit 1 under owner flags.
    git_report = tmp_path / "git_report.json"
    git_proc = _run_gitleaks(
        gitleaks,
        repo,
        hermetic,
        f"--no-textconv --text --no-ext-diff -m --full-history {base}..{head}",
        report_path=git_report,
        extra_args=owner_flags,
    )
    assert git_proc.returncode == 1, f"git scan unexpectedly passed: {git_proc.stderr!r}"
    git_findings = json.loads(git_report.read_text(encoding="utf-8"))
    assert any(
        item.get("RuleID") == EXPECTED_RULE_ID
        and item.get("File") == "suppressed.txt"
        and item.get("Commit") == leak_sha
        for item in git_findings
    )

    # Verify CI workflow fails closed if a PR introduces .gitleaksignore (since gitleaks v8.30.1
    # cmd/root.go unconditionally loads <source>/.gitleaksignore even with --gitleaks-ignore-path).
    workflow_text = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
    ).read_text(encoding="utf-8")
    assert "[[ -e .gitleaksignore || -L .gitleaksignore ]]" in workflow_text


def test_pr_gitattributes_binary_diff_does_not_suppress_git_history_scan(
    tmp_path: Path, hermetic: HermeticGit
) -> None:
    gitleaks = _gitleaks_bin()
    owner_flags = _owner_gitleaks_flags(tmp_path / "owner_ctrl_attr")
    repo = hermetic.init_repo(tmp_path, "attr_bypass")
    base = hermetic.commit_file(repo, "init.txt", "clean\n", "init")

    # PR-controlled .gitattributes marking *.txt as binary / -diff.
    hermetic.commit_file(repo, ".gitattributes", "*.txt binary -diff\n", "mark txt binary")
    leak_sha = hermetic.commit_file(repo, "masked.txt", f"token={_synthetic_secret()}\n", "leak")
    head = hermetic.commit_file(repo, "masked.txt", "clean\n", "cleanup")

    git_report = tmp_path / "attr_report.json"
    git_proc = _run_gitleaks(
        gitleaks,
        repo,
        hermetic,
        f"--no-textconv --text --no-ext-diff -m --full-history {base}..{head}",
        report_path=git_report,
        extra_args=owner_flags,
    )
    assert git_proc.returncode == 1, f"gitattributes bypassed scan: {git_proc.stderr!r}"
    git_findings = json.loads(git_report.read_text(encoding="utf-8"))
    assert any(
        item.get("RuleID") == EXPECTED_RULE_ID
        and item.get("File") == "masked.txt"
        and item.get("Commit") == leak_sha
        for item in git_findings
    )


def _extract_secret_scan_script() -> str:
    workflow_lines = (
        (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    in_step = False
    in_run = False
    script_lines: list[str] = []
    for line in workflow_lines:
        if line.strip().startswith("- name: Secret scan"):
            in_step = True
            continue
        if in_step and line.strip() == "run: |":
            in_run = True
            continue
        if in_run:
            if line.strip().startswith("- name:") or (line and not line.startswith(" ")):
                break
            script_lines.append(line)
    assert script_lines, "Could not extract Secret scan run script from ci.yml"
    return textwrap.dedent("\n".join(script_lines))


def test_workflow_gitleaksignore_guard_exits_nonzero_before_scanning(
    tmp_path: Path, hermetic: HermeticGit
) -> None:
    bash_bin = shutil.which("bash")
    if bash_bin is None:
        pytest.skip("bash not available on this platform")

    repo = hermetic.init_repo(tmp_path, "ignore_guard")
    (repo / ".gitleaksignore").write_text("dummy:rule:1\n", encoding="utf-8")

    # Stub curl and gitleaks so any attempt to download or scan leaves a marker and fails.
    bin_dir = tmp_path / "stub_bin"
    bin_dir.mkdir()
    marker = tmp_path / "invoked.marker"
    for tool in ("curl", "gitleaks"):
        stub = bin_dir / tool
        stub.write_text(
            f"#!/usr/bin/env bash\ntouch '{marker.as_posix()}'\nexit 99\n", encoding="utf-8"
        )
        stub.chmod(0o755)

    env = dict(hermetic.env)
    env["PATH"] = f"{bin_dir.as_posix()}{os.pathsep}{env.get('PATH', '')}"
    env["GITLEAKS_VERSION"] = "8.30.1"
    env["GITLEAKS_SHA256"] = "0" * 64
    env["GITLEAKS_BIN"] = (bin_dir / "gitleaks").as_posix()
    env["EVENT_NAME"] = "pull_request"
    env["BASE_SHA"] = "0" * 40
    env["HEAD_SHA"] = "1" * 40

    proc = subprocess.run(  # noqa: S603
        [bash_bin, "-c", _extract_secret_scan_script()],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert ".gitleaksignore is not permitted" in proc.stderr
    assert not marker.exists(), "Secret scan attempted download/scan despite .gitleaksignore"


def _extract_range_logic() -> str:
    """The workflow's history-range ``case`` logic: from ``sha_re=`` to the final gitleaks call."""
    script = _extract_secret_scan_script().splitlines()
    start = next(i for i, line in enumerate(script) if line.startswith("sha_re="))
    return "\n".join(script[start:])


_ZERO = "0" * 40
_RANGE_PRELUDE = "set -euo pipefail\nowner_flags=(--stub-owner-flags)\n"


@pytest.mark.parametrize(
    ("event", "before", "expected"),
    [
        ("pull_request", None, "{base}..{head}"),
        ("push", "base", "{base}..{head}"),
        ("push", "", "{head}"),
        ("push", _ZERO, "{head}"),
        ("push", "f" * 40, "{head}"),
        ("push", "not-a-sha", "ERROR"),
        ("pull_request", "bad-base", "ERROR"),
        ("push", "bad-head", "ERROR"),
        ("merge_group", None, "{base}..{head}"),
        ("merge_group", "bad-base", "ERROR"),
        ("merge_group", "bad-head", "ERROR"),
        ("workflow_dispatch", None, "ERROR"),
    ],
)
def test_workflow_range_case_logic_with_stub_gitleaks(
    tmp_path: Path, hermetic: HermeticGit, event: str, before: str | None, expected: str
) -> None:
    bash_bin = shutil.which("bash")
    if bash_bin is None:
        pytest.skip("bash not available on this platform")

    repo = hermetic.init_repo(tmp_path, "range_logic")
    base = hermetic.commit_file(repo, "a.txt", "a\n", "base")
    head = hermetic.commit_file(repo, "b.txt", "b\n", "head")

    args_file = tmp_path / "gitleaks.args"
    stub = tmp_path / "gitleaks"
    stub.write_text(
        f"#!/usr/bin/env bash\nprintf '%s\n' \"$@\" > '{args_file.as_posix()}'\n", encoding="utf-8"
    )
    stub.chmod(0o755)

    env = dict(hermetic.env)
    env.update(
        {
            "GITLEAKS_BIN": stub.as_posix(),
            "EVENT_NAME": event,
            "BASE_SHA": "zzz" if before == "bad-base" else base,
            "HEAD_SHA": head,
            "MERGE_GROUP_BASE_SHA": "zzz" if before == "bad-base" else base,
            "MERGE_GROUP_HEAD_SHA": "bad" if before == "bad-head" else head,
            "GITHUB_SHA": "bad" if before == "bad-head" else head,
            "BEFORE": {None: "", "base": base, "bad-base": "", "bad-head": ""}.get(before, before)
            or "",
        }
    )
    proc = subprocess.run(  # noqa: S603
        [
            bash_bin,
            "-c",
            "set -euo pipefail\nowner_flags=(--stub-owner-flags)\n" + _extract_range_logic(),
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    if expected == "ERROR":
        assert proc.returncode != 0, proc.stdout
        assert "Error:" in proc.stderr
        assert not args_file.exists(), "gitleaks must not run on invalid range inputs"
        return

    assert proc.returncode == 0, proc.stderr
    args = args_file.read_text(encoding="utf-8").splitlines()
    assert args[0] == "git"
    log_opts = next(a for a in args if a.startswith("--log-opts="))
    assert log_opts.endswith(" " + expected.format(base=base, head=head))
    assert "--no-textconv --text --no-ext-diff -m --full-history" in log_opts
    assert "--stub-owner-flags" in args


def test_workflow_gitleaksignore_guard_rejects_dangling_symlink(
    tmp_path: Path, hermetic: HermeticGit
) -> None:
    bash_bin = shutil.which("bash")
    if bash_bin is None:
        pytest.skip("bash not available on this platform")
    repo = hermetic.init_repo(tmp_path, "ignore_symlink")
    try:
        (repo / ".gitleaksignore").symlink_to(tmp_path / "does-not-exist")
    except OSError:
        pytest.skip("symlinks not permitted on this platform")
    guard = _extract_secret_scan_script().split("tarball=", 1)[0]
    proc = subprocess.run(  # noqa: S603
        [bash_bin, "-c", guard],
        cwd=repo,
        env=dict(hermetic.env),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert ".gitleaksignore is not permitted" in proc.stderr
