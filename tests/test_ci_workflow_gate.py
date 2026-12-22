"""Gate invariant for ``.github/workflows/ci.yml`` (WF-03).

The repository ruleset requires the single status check ``ci``. After WF-03 that check is the
final gate job: it must run with ``if: always()``, ``needs`` every other job, and fail unless
every needed job's result is exactly ``success``. Within the workflow files in this repository,
no other job may produce a check run named ``ci`` (by job id or by ``name:``).

No YAML library is a project dependency, so this reads the workflow with a small, strict,
indentation-based reader for block-style jobs with consistent job indentation and per-job
child indentation, and a flow-style ``needs`` list. Single-line scalars may be plain, single- or
double-quoted, with an optional trailing ``# comment``; anything else (block scalars, anchors,
aliases, tags, expressions, escapes) is rejected. If the layout changes, these tests fail
loudly rather than pass vacuously.

The gate-script tests need ``bash``. Like the gitleaks-dependent tests in
tests/test_secret_scan_range.py, they skip when it is missing locally and fail under
``CI=true``, where the root-pytest skip floor also rejects any skip.
"""

import os
import re
import shutil
import subprocess
import textwrap
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO / ".github" / "workflows"
CI_YML = WORKFLOWS / "ci.yml"
GATE = "ci"
UPSTREAM_JOBS = ("root-checks", "frappe-tests", "image", "agent")
JOB_ID_RE = re.compile(r"^  ([A-Za-z0-9_-]+):\s*$")
UNSUPPORTED_PLAIN_START = tuple("&*!|>{[%@`'\"")


def _scalar(raw: str) -> str:
    """Value of a single-line YAML scalar: plain or quoted, optional trailing comment."""
    raw = raw.strip()
    if not raw:
        raise ValueError("empty scalar")
    if raw[0] in ("'", '"'):
        quote = raw[0]
        end = raw.find(quote, 1)
        if end == -1:
            raise ValueError(f"unterminated quoted scalar: {raw!r}")
        value, rest = raw[1:end], raw[end + 1 :].strip()
        if rest and not rest.startswith("#"):
            raise ValueError(f"unsupported text after quoted scalar: {raw!r}")
        if quote == '"' and "\\" in value:
            raise ValueError(f"escapes in double-quoted scalars are unsupported: {raw!r}")
    else:
        if raw.startswith("#"):
            raise ValueError(f"comment instead of a value: {raw!r}")
        # A plain scalar ends at the first whitespace-preceded '#' (YAML comment start).
        value = re.split(r"\s+#", raw, maxsplit=1)[0].rstrip()
        if value.startswith(UNSUPPORTED_PLAIN_START) or ": " in value or value.endswith(":"):
            raise ValueError(f"unsupported plain scalar: {raw!r}")
    if "${{" in value:
        raise ValueError(f"expressions are unsupported here: {raw!r}")
    return value


@dataclass(frozen=True)
class Job:
    job_id: str
    lines: list[str]
    child_indent: int

    def key(self, name: str) -> str | None:
        found = [
            m.group(1)
            for line in self.lines
            if (m := re.match(rf"^ {{{self.child_indent}}}{re.escape(name)}:\s*(.*?)\s*$", line))
        ]
        assert len(found) <= 1, f"job {self.job_id} repeats key {name!r}"
        return found[0] if found else None

    @property
    def check_name(self) -> str:
        # GitHub names a (non-matrix) job's check run after its `name:`, else its job id;
        # the workflow name is not part of the required-status-check context.
        name = self.key("name")
        return _scalar(name) if name is not None else self.job_id


def _jobs_from_text(text: str, source: str = "<text>") -> dict[str, Job]:
    lines = text.splitlines()
    assert all("\t" not in line for line in lines), f"{source}: tabs unsupported"
    start = lines.index("jobs:")
    jobs: dict[str, Job] = {}
    current: str | None = None
    job_indent: int | None = None
    child_indent: int | None = None
    nested_allowed = False
    for line in lines[start + 1 :]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            break
        if job_indent is None:
            job_indent = indent
        assert indent >= job_indent, f"{source}: inconsistent job indentation: {line!r}"
        if indent == job_indent:
            m = re.fullmatch(r" *([A-Za-z0-9_-]+):\s*", line)
            assert m, f"{source}: unsupported job-id line {line!r}"
            current = m.group(1)
            assert current not in jobs, f"{source}: duplicate job id {current!r}"
            child_indent = None
            jobs[current] = Job(current, [], 0)
        else:
            assert current is not None
            if child_indent is None:
                child_indent = indent
                assert re.match(r"^ *[A-Za-z0-9_-]+:", line), (
                    f"{source}: unsupported child: {line!r}"
                )
                jobs[current] = Job(current, [], child_indent)
            assert indent >= child_indent, f"{source}: inconsistent child indentation: {line!r}"
            if indent == child_indent:
                child = re.fullmatch(r" *([A-Za-z0-9_-]+):\s*(.*)", line)
                assert child, f"{source}: unsupported child key: {line!r}"
                assert child.group(1) in {
                    "name",
                    "runs-on",
                    "permissions",
                    "needs",
                    "if",
                    "environment",
                    "concurrency",
                    "outputs",
                    "env",
                    "defaults",
                    "steps",
                    "timeout-minutes",
                    "strategy",
                    "continue-on-error",
                    "container",
                    "services",
                    "uses",
                    "with",
                    "secrets",
                }, f"{source}: unsupported job key: {line!r}"
                value = child.group(2).strip()
                nested_allowed = not value or value in ("|", ">", "|-", ">-")
            else:
                assert nested_allowed, f"{source}: unexpected nested line: {line!r}"
            jobs[current].lines.append(line)
    assert jobs and all(job.child_indent for job in jobs.values()), f"no readable jobs in {source}"
    return jobs


def _jobs(path: Path) -> dict[str, Job]:
    return _jobs_from_text(path.read_text(encoding="utf-8"), str(path))


def _top_block(text: str, key: str) -> str:
    """A top-level key's line plus its indented continuation lines.

    A column-0 comment does not end a YAML block, so such lines are skipped (not returned) and
    the block ends only at the next non-comment column-0 line."""
    lines = text.splitlines()
    start = lines.index(f"{key}:")
    block = [lines[start]]
    for line in lines[start + 1 :]:
        if line.startswith("#"):
            continue
        if line and not line.startswith(" "):
            break
        block.append(line)
    return "\n".join(block).rstrip() + "\n"


def _run_blocks(path: Path) -> list[str]:
    """Every `run:` script (block or inline) in the workflow."""
    lines = path.read_text(encoding="utf-8").splitlines()
    blocks: list[str] = []
    i = 0
    while i < len(lines):
        m = re.match(r"^(\s*)(?:- )?run:\s*(.*)$", lines[i])
        if m:
            indent = len(m.group(1))
            if m.group(2) in ("|", ">", "|-", ">-"):
                body: list[str] = []
                i += 1
                while i < len(lines) and (
                    not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > indent
                ):
                    body.append(lines[i])
                    i += 1
                blocks.append("\n".join(body))
                continue
            blocks.append(m.group(2))
        i += 1
    return blocks


def _gate_script_from_job(gate: Job) -> str:
    body: list[str] = []
    in_run = False
    for line in gate.lines:
        if line.strip() == "run: |":
            in_run = True
            continue
        if in_run:
            if line.strip().startswith("- name:"):
                break
            body.append(line)
    assert body, "could not extract the gate job's run script"
    return textwrap.dedent("\n".join(body))


def _gate_script() -> str:
    return _gate_script_from_job(_jobs(CI_YML)[GATE])


def _flow_list(raw: str, key: str) -> list[str]:
    m = re.fullmatch(r"\[(.*)\]", raw.strip())
    assert m, f"{key} must be a flow list, got {raw!r}"
    items = [item.strip() for item in m.group(1).split(",")]
    assert items and all(items), f"{key} must not contain empty items: {raw!r}"
    return [_scalar(item) for item in items]


def _needs(job: Job) -> list[str]:
    raw = job.key("needs")
    assert raw is not None, f"job {job.job_id} has no needs"
    m = re.fullmatch(r"\[(.*)\]", raw)
    assert m, f"gate needs must be a flow list, got {raw!r}"
    return [item.strip() for item in m.group(1).split(",") if item.strip()]


def _ci_producers(workflows: dict[str, str]) -> list[tuple[str, str]]:
    """(workflow, job id) of every job whose check run would be named `ci` (compared
    case-insensitively), plus every job whose id is `ci`, whatever its `name:`."""
    producers: list[tuple[str, str]] = []
    for wf, text in workflows.items():
        for job in _jobs_from_text(text, wf).values():
            if job.check_name.casefold() == GATE or job.job_id.casefold() == GATE:
                producers.append((wf, job.job_id))
    return producers


def _workflow_texts() -> dict[str, str]:
    files = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
    return {wf.name: wf.read_text(encoding="utf-8") for wf in files}


def test_exactly_one_check_named_ci_across_all_workflows() -> None:
    assert _ci_producers(_workflow_texts()) == [("ci.yml", GATE)]
    # The gate's own name is the plain scalar `ci` (no comment, no quotes).
    assert _jobs(CI_YML)[GATE].key("name") == GATE


@pytest.mark.parametrize(
    ("raw", "value"),
    [
        ("ci", "ci"),
        ("ci # the gate", "ci"),
        ("ci   #comment", "ci"),
        ("'ci'", "ci"),
        ('"ci"', "ci"),
        ('"ci" # quoted + comment', "ci"),
        ("Root checks", "Root checks"),
        ("c#i", "c#i"),  # '#' not preceded by whitespace is part of a plain scalar
    ],
)
def test_scalar_reader(raw: str, value: str) -> None:
    assert _scalar(raw) == value


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "# only a comment",
        "'ci",
        '"c\\i"',
        "'ci' trailing",
        "|",
        ">-",
        "&a ci",
        "*a",
        "!!str ci",
        "${{ 'ci' }}",
        "a: b",
        "{x: ci}",
        "[ci]",
    ],
)
def test_scalar_reader_rejects_unsupported_syntax(raw: str) -> None:
    with pytest.raises(ValueError):
        _scalar(raw)


def _wf(*jobs: str) -> str:
    return "name: x\non: push\njobs:\n" + "".join(jobs)


GATE_JOB = "  ci:\n    name: ci\n    runs-on: ubuntu-24.04\n"


@pytest.mark.parametrize(
    "other",
    [
        "  lint:\n    name: ci # sneaky\n    runs-on: ubuntu-24.04\n",
        "  lint:\n    name: 'ci'\n    runs-on: ubuntu-24.04\n",
        '  lint:\n    name: "CI"\n    runs-on: ubuntu-24.04\n',
        "  lint:\n    name: Ci   # mixed case\n    runs-on: ubuntu-24.04\n",
    ],
)
def test_name_collision_detects_comments_quotes_and_case(other: str) -> None:
    producers = _ci_producers({"ci.yml": _wf(GATE_JOB, other)})
    assert producers == [("ci.yml", "ci"), ("ci.yml", "lint")]


def test_name_collision_detects_job_id_versus_name_across_workflows() -> None:
    # A job with id `ci` (and another name) in one workflow while `name: ci` is elsewhere.
    other = _wf("  ci:\n    name: Something else\n    runs-on: ubuntu-24.04\n")
    gate_by_name = _wf("  gate:\n    name: ci\n    runs-on: ubuntu-24.04\n")
    producers = _ci_producers({"a.yml": gate_by_name, "b.yml": other})
    assert producers == [("a.yml", "gate"), ("b.yml", "ci")]


@pytest.mark.parametrize(
    "jobs",
    [
        "  'ci':\n    runs-on: ubuntu-24.04\n",  # quoted job id
        "  ci: # comment\n    runs-on: ubuntu-24.04\n",
        GATE_JOB + GATE_JOB,  # duplicate job id
        GATE_JOB + "  lint:\n    name: |\n      ci\n",  # block-scalar name
        GATE_JOB + "  lint:\n    name: ${{ 'ci' }}\n",
        GATE_JOB + "  lint:\n    name: a\n    name: ci\n",  # repeated key
    ],
)
def test_reader_rejects_unsupported_job_syntax(jobs: str) -> None:
    with pytest.raises((AssertionError, ValueError)):
        _ci_producers({"ci.yml": _wf(jobs)})


def _validate_gate_workflow(text: str, *, min_upstream: int = 1) -> None:
    jobs = _jobs_from_text(text)
    assert GATE in jobs, f"missing gate job {GATE!r}"
    gate = jobs[GATE]
    gate_text = "\n".join(gate.lines)
    assert gate.check_name == GATE
    assert gate.key("if") == "always()"
    assert gate.key("strategy") is None, "a matrix would rename the gate's check run"
    needs = _needs(gate)
    assert len(needs) == len(set(needs))
    assert set(needs) == set(jobs) - {GATE}
    assert len(needs) >= min_upstream
    assert f'REQUIRED_JOB_COUNT: "{len(needs)}"' in gate_text
    assert "NEEDS_RESULTS: ${{ join(needs.*.result, ' ') }}" in gate_text
    script = _gate_script_from_job(gate)
    assert not re.search(r"\bskipped\b", script), "gate script must not tolerate skipped"
    assert re.search(
        r'for result in "\$\{results\[@\]\}"; do\s+'
        r'if \[\[ "\$\{result\}" != "success" \]\]; then\s+'
        r"[\s\S]*?exit 1\s+fi\s+done",
        script,
    ), "gate script must fail closed on any result != 'success'"


def test_gate_runs_always_and_needs_every_other_job() -> None:
    _validate_gate_workflow(CI_YML.read_text(encoding="utf-8"), min_upstream=4)


def test_no_other_job_is_conditional_or_needs_anything() -> None:
    # Keep the upstream graph flat and unconditional so a skip is never expected; the gate
    # would fail on one anyway.
    for job in _jobs(CI_YML).values():
        assert job.key("timeout-minutes") is not None, job.job_id
        if job.job_id == GATE:
            continue
        assert job.key("if") is None, job.job_id
        assert job.key("needs") is None, job.job_id


PASS2_NAME = "Run ai_call_center tests for this shard (second run, same site - re-runnability)"
# The only step condition in the file: pass 2 + residue skip pull_request runs and nothing else.
PASS2_IF = "github.event_name != 'pull_request'"

IF_KEY_RE = re.compile(r"^\s*(?:- )?if:")
# Every job-level or step-level `if:` line, per job. Today these are the gate's own job-level
# `if: always()` and the pass-2 step condition in frappe-tests; any new condition must be added
# here deliberately.
ALLOWED_IF_LINES: dict[str, list[str]] = {
    "root-checks": [],
    "frappe-tests": [f"        if: {PASS2_IF}"],
    "image": [],
    "agent": [],
    GATE: ["    if: always()"],
}


def test_job_and_step_conditions_are_pinned() -> None:
    jobs = _jobs(CI_YML)
    assert sorted(jobs) == sorted([*UPSTREAM_JOBS, GATE])
    for job_id, allowed in ALLOWED_IF_LINES.items():
        found = [line for line in jobs[job_id].lines if IF_KEY_RE.match(line)]
        assert found == allowed, job_id


def test_no_continue_on_error_anywhere() -> None:
    assert "continue-on-error" not in CI_YML.read_text(encoding="utf-8")


PUSH_PATHS = ["deploy/pins.json", "agent/uv.lock"]

TRIGGER_BLOCK = (
    "on:\n"
    "  pull_request:\n"
    "    branches: [main]\n"
    "  push:\n"
    "    branches: [main]\n"
    "    # Only the two cache keys (pip/yarn on deploy/pins.json, uv on agent/uv.lock)."
    " Caches from\n"
    "    # merge_group runs are not visible to PRs, so main still needs a run when they change.\n"
    "    paths:\n"
    "      - deploy/pins.json\n"
    "      - agent/uv.lock\n"
    "  merge_group:\n"
    "    types: [checks_requested]\n"
)


def _check_triggers(text: str) -> None:
    triggers = _top_block(text, "on")
    assert triggers == TRIGGER_BLOCK, f"trigger block must equal main's: {triggers!r}"
    for forbidden in ("pull_request_target", "workflow_run", "workflow_dispatch"):
        assert forbidden not in text


def _event_sections(text: str) -> dict[str, str]:
    """Event name -> its indented lines inside the top-level `on:` block."""
    sections: dict[str, list[str]] = {}
    current = ""
    for line in _top_block(text, "on").splitlines()[1:]:
        match = re.match(r"^  ([a-z_]+):\s*$", line)
        if match:
            current = match.group(1)
            sections[current] = []
        elif current and line.strip():
            sections[current].append(line)
    return {name: "\n".join(lines) for name, lines in sections.items()}


def test_triggers_are_pinned() -> None:
    _check_triggers(CI_YML.read_text(encoding="utf-8"))


def test_push_paths_are_exactly_the_cache_key_files() -> None:
    text = CI_YML.read_text(encoding="utf-8")
    sections = _event_sections(text)
    assert set(sections) == {"pull_request", "push", "merge_group"}
    push_paths = [
        line.strip()[2:] for line in sections["push"].splitlines() if line.strip().startswith("- ")
    ]
    assert push_paths == PUSH_PATHS


def test_pull_request_and_merge_group_have_no_path_filters() -> None:
    sections = _event_sections(CI_YML.read_text(encoding="utf-8"))
    for event in ("pull_request", "merge_group"):
        assert "paths" not in sections[event], event
        assert "paths-ignore" not in sections[event], event
    assert "paths-ignore" not in CI_YML.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # A column-0 comment does not end a YAML block: `merge_group` is still a trigger.
        (
            "  push:\n    branches: [main]\n",
            "  push:\n    branches: [main]\n# x\n  merge_group:\n",
        ),
        # Any extra or missing push path, or a path filter on a PR or merge-queue event, fails.
        ("      - agent/uv.lock\n", "      - agent/uv.lock\n      - src/app.py\n"),
        ("      - deploy/pins.json\n", ""),
        (
            "  pull_request:\n    branches: [main]\n",
            "  pull_request:\n    branches: [main]\n    paths-ignore: [docs/**]\n",
        ),
        (
            "  merge_group:\n    types: [checks_requested]\n",
            "  merge_group:\n    types: [checks_requested]\n    paths: [agent/uv.lock]\n",
        ),
        ("  merge_group:\n    types: [checks_requested]\n", ""),
    ],
    ids=[
        "workflow-trigger-after-comment",
        "push-path-extra",
        "push-path-missing",
        "pull-request-paths-ignore",
        "merge-group-paths",
        "merge-group-removed",
    ],
)
def test_trigger_check_rejects_mutation(old: str, new: str) -> None:
    text = CI_YML.read_text(encoding="utf-8")
    assert text.count(old) == 1, f"mutation anchor not unique: {old!r}"
    with pytest.raises(AssertionError, match=re.escape("trigger block must equal main's")):
        _check_triggers(text.replace(old, new))


def test_concurrency_is_pinned() -> None:
    text = CI_YML.read_text(encoding="utf-8")
    assert _top_block(text, "concurrency") == (
        "concurrency:\n"
        "  group: ci-${{ github.event.pull_request.number"
        " || format('{0}-{1}', github.ref, github.run_id) }}\n"
        "  # Superseded PR runs are cancelled; pushes to main and merge queue runs (merge_group,"
        " whose\n"
        "  # github.ref is unique per queue entry) get a unique group and never cancel.\n"
        "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}\n"
    )


def test_every_job_runs_on_github_hosted_runners() -> None:
    for job in _jobs(CI_YML).values():
        raw = job.key("runs-on")
        assert raw is not None, job.job_id
        assert raw == "ubuntu-24.04", job.job_id


def test_container_images_are_digest_pinned() -> None:
    text = CI_YML.read_text(encoding="utf-8")
    images = re.findall(r"^\s+image: (\S+)\s*$", text, re.MULTILINE)
    assert len(images) == 2, images  # mariadb + redis service containers
    for image in images:
        assert re.fullmatch(r"[a-z0-9./-]+:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}", image), image
    buildkit = re.findall(r"driver-opts: image=(\S+)", text)
    assert len(buildkit) == 1
    assert re.fullmatch(r"moby/buildkit:v[0-9.]+@sha256:[0-9a-f]{64}", buildkit[0])


def _bash() -> str:
    bash = shutil.which("bash")
    if bash is not None:
        return bash
    if os.environ.get("CI", "").lower() == "true":
        pytest.fail("CI=true but bash is not on PATH; the gate-script tests must run in CI")
    pytest.skip("bash not available locally (required and run under CI=true)")


def _run_gate(results: str, count: str) -> subprocess.CompletedProcess[str]:
    bash = _bash()
    return subprocess.run(  # noqa: S603
        [bash, "-c", _gate_script()],
        env={
            "PATH": str(Path(bash).parent),
            "NEEDS_RESULTS": results,
            "NEEDS_JSON": "{}",
            "REQUIRED_JOB_COUNT": count,
        },
        capture_output=True,
        text=True,
        check=False,
    )


def test_gate_passes_only_when_every_result_is_success() -> None:
    proc = _run_gate("success success success success", "4")
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(
    "results",
    [
        "failure success success success",
        "success cancelled success success",
        "success success skipped success",
        "success success success skipped",
        "skipped skipped skipped skipped",
        "cancelled cancelled cancelled cancelled",
        "success success success",  # a missing upstream result
        "success success success success success",
        "",
        "success success success Success",
    ],
)
def test_gate_fails_on_any_non_success(results: str) -> None:
    proc = _run_gate(results, "4")
    assert proc.returncode != 0, (results, proc.stdout)


def test_workflow_level_shell_override_would_bypass_the_gate(tmp_path: Path) -> None:
    """Why top-level keys are allowlisted: a workflow-level `defaults.run.shell` wraps every
    `run:` step. Run the real gate script under plain bash (invoked here explicitly as
    `bash --noprofile --norc -eo pipefail`, the runner's command for `shell: bash`; a `run:`
    without `shell:` gets `bash -e {0}`, and the gate's result is the same under both) and under
    the case-bypass wrapper shell from `workflow-defaults-shell-case-bypass`, for the same failing
    upstream results."""
    bash = _bash()
    script = tmp_path / "gate.sh"
    script.write_text(_gate_script(), encoding="utf-8", newline="\n")
    env = {
        "PATH": str(Path(bash).parent),
        "GITHUB_JOB": GATE,
        "NEEDS_RESULTS": "success failure success success",
        "NEEDS_JSON": "{}",
        "REQUIRED_JOB_COUNT": "4",
    }
    wrapper = 'case "$GITHUB_JOB" in ci|agent) exit 0;; esac; exec bash -e "$0"'

    def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(argv, env=env, capture_output=True, text=True, check=False)  # noqa: S603

    plain = run([bash, "--noprofile", "--norc", "-eo", "pipefail", script.as_posix()])
    assert plain.returncode == 1, plain.stderr
    assert "result 'failure'" in plain.stderr
    overridden = run([bash, "-c", wrapper, script.as_posix()])
    assert overridden.returncode == 0, "the wrapper shell turns the failing gate green"
    assert overridden.stdout == "" and overridden.stderr == ""


def test_bash_requirement_skips_locally_and_fails_under_ci(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.delenv("CI", raising=False)
    with pytest.raises(pytest.skip.Exception):
        _bash()
    monkeypatch.setenv("CI", "true")
    with pytest.raises(pytest.fail.Exception):
        _bash()


def test_no_expression_interpolation_inside_run_scripts() -> None:
    blocks = _run_blocks(CI_YML)
    assert len(blocks) >= 10
    for block in blocks:
        assert "${{" not in block


def test_workflow_hardening_preserved() -> None:
    text = CI_YML.read_text(encoding="utf-8")
    assert "\npermissions:\n  contents: read\n" in text
    assert text.count("uses: actions/checkout@") == text.count("persist-credentials: false")
    assert text.count("fetch-depth: 0") == 1  # only the secret-scan job needs full history
    for line in text.splitlines():
        if "uses:" in line:
            assert re.search(r"@[0-9a-f]{40} # v", line), line
    for forbidden in ("actions/cache", "upload-artifact", "download-artifact", "cache-from"):
        assert forbidden not in text
    # The only path filter is the push one (see test_push_paths_are_exactly_the_cache_key_files).
    assert text.count("\n    paths:\n") == 1 and "paths-ignore:" not in text


def test_frappe_floor_is_planned_not_committed() -> None:
    text = CI_YML.read_text(encoding="utf-8")
    # No hand-maintained floor file: each shard's floor is written by `plan` from the test
    # modules' static counts (tests/test_ci_frappe_shards.py), so no PR edits a shared list.
    assert not (REPO / "ci" / "frappe_min_tests.txt").exists()
    assert "FRAPPE_MIN_TESTS" not in text
    # Each shard checks its own two logs against the floor that its plan step wrote.
    assert text.count("--min-tests-file /tmp/frappe-shard/min_tests.txt") == 2
    assert all("frappe_min_tests" not in block for block in _run_blocks(CI_YML))
    assert not re.search(r"--min-tests(?:-file)?\s+['\"]?\d", text)


def _block_lines(job: Job, key: str) -> list[str]:
    """Stripped lines nested under a job-level ``key:`` (one level of children or deeper)."""
    start = job.lines.index(" " * job.child_indent + f"{key}:")
    nested: list[str] = []
    for line in job.lines[start + 1 :]:
        if line.strip() and len(line) - len(line.lstrip(" ")) <= job.child_indent:
            break
        nested.append(line.strip())
    return [line for line in nested if line]


def test_frappe_tests_is_exactly_six_isolated_shards() -> None:
    jobs = _jobs(CI_YML)
    frappe = jobs["frappe-tests"]
    # One matrix leg per shard, every leg reports, nothing added or removed by include/exclude.
    assert _block_lines(frappe, "strategy") == [
        "fail-fast: false",
        "matrix:",
        "shard: [1, 2, 3, 4, 5, 6]",
    ]
    # Each leg is its own job on its own runner: it declares its own MariaDB and Redis services,
    # and builds its own bench and site (no artifacts, caches or sites shared between legs).
    assert "mariadb:" in _block_lines(frappe, "services")
    assert "redis:" in _block_lines(frappe, "services")
    env = _job_env(frappe)
    assert env["SHARD_INDEX"] == "${{ matrix.shard }}"
    assert env["TEST_SITE"] == '"test_site.localhost"'
    text = "\n".join(frappe.lines)
    assert text.count('--shard "${SHARD_INDEX}"') == 3  # plan + first run + second run
    assert text.count("ci_frappe_shards.py") == 3
    assert text.count('ci_frappe_site_checks.py" residue') == 1
    assert text.count('ci_frappe_site_checks.py" seed') == 1
    # No unsharded invocation may remain: every test run goes through the shard runner.
    assert "run-tests" not in "\n".join(_run_blocks(CI_YML))


def test_frappe_shard_steps_keep_both_passes_and_the_residue_check() -> None:
    names = [str(step["name"]) for step in _steps(_jobs(CI_YML)["frappe-tests"])]
    assert names[0] == "Hosted-runner tripwire"
    first = names.index("Run ai_call_center tests for this shard (first run, fresh site)")
    second = names.index(PASS2_NAME)
    assert first < second == len(names) - 1  # the residue check is the tail of the second pass
    steps = _steps(_jobs(CI_YML)["frappe-tests"])
    # Pass 1 is unconditional; pass 2 and the residue check skip only pull_request runs.
    assert "if" not in steps[first]
    assert steps[second]["if"] == PASS2_IF
    second_run = str(steps[second]["run"])
    assert second_run.index("check_frappe_test_log.py") < second_run.index(" residue")


def test_dependency_caches_are_pinned_to_deploy_pins() -> None:
    jobs = _jobs(CI_YML)
    cached: dict[str, list[tuple[str, object]]] = {}
    for job_id, job in jobs.items():
        cached[job_id] = []
        for step in _steps(job):
            with_map = step.get("with")
            if isinstance(with_map, dict) and "cache" in with_map:
                cached[job_id].append((str(step["uses"]).split("@")[0], with_map))
    # Only the shard job opts into pip/yarn caches, both keyed on deploy/pins.json (the file that
    # fixes every upstream commit, hence every lock file the bench install reads).
    assert cached["frappe-tests"] == [
        (
            "actions/setup-python",
            {
                "python-version": '"3.14.10"',
                "cache": "pip",
                "cache-dependency-path": "deploy/pins.json",
            },
        ),
        (
            "actions/setup-node",
            {
                "node-version": '"24.22.3"',
                "cache": "yarn",
                "cache-dependency-path": "deploy/pins.json",
            },
        ),
    ]
    for job_id in ("root-checks", "image", "agent", GATE):
        assert cached[job_id] == [], job_id


ALLOWED_ACTIONS = {
    # GitHub-owned, already used before phase G.
    "actions/checkout": "3d3c42e5aac5ba805825da76410c181273ba90b1",
    "actions/setup-python": "6d4fd22b20465ccc0f7354476588e8df7c9ca0e0",
    "actions/setup-node": "949feb2413d6458794dcd2491c4babbbce0c15c1",
    # The two third-party actions on the organization allowlist.
    "astral-sh/setup-uv": "68559e99cc807c1eb7e9238fd43a15bba460eec2",
    "docker/setup-buildx-action": "f87e5991a6d7451dcb8d9637bfbc97413f497069",
}


def test_every_action_is_on_the_organization_allowlist_at_its_pinned_sha() -> None:
    used = re.findall(r"^\s*(?:- )?uses: (\S+)@([0-9a-f]{40}) # v", CI_YML.read_text("utf-8"), re.M)
    assert used, "no pinned actions found"
    for action, sha in used:
        assert ALLOWED_ACTIONS.get(action) == sha, (action, sha)
    assert len(used) == CI_YML.read_text("utf-8").count("uses:")


def test_root_pytest_skip_floor_and_identity_step_removed() -> None:
    text = CI_YML.read_text(encoding="utf-8")
    assert "uv run pytest 2>&1 | tee /tmp/pytest-root.log" in text
    assert "uv run python scripts/check_pytest_summary.py /tmp/pytest-root.log" in text
    for stale in ("FND01_PR11", "fnd-01-platform-config", "identity check"):
        assert stale not in text


def test_name_collision_detects_six_space_children() -> None:
    other = _wf("  lint:\n      name: ci\n      runs-on: ubuntu-24.04\n")
    assert _ci_producers({"ci.yml": _wf(GATE_JOB), "other.yml": other}) == [
        ("ci.yml", "ci"),
        ("other.yml", "lint"),
    ]


@pytest.mark.parametrize(
    "jobs",
    [
        "  lint:\n\tname: ci\n",
        "  lint: {}\n",
        "  lint:\n      name: ci\n    runs-on: ubuntu-24.04\n",
        "  lint:\n    name: ci\n   other:\n    name: x\n",
    ],
)
def test_reader_rejects_unsupported_indentation_and_flow(jobs: str) -> None:
    with pytest.raises((AssertionError, ValueError)):
        _ci_producers({"other.yml": _wf(jobs)})


def test_agent_job_exists_with_expected_commands_and_root_pytest_agent_removed() -> None:
    jobs = _jobs(CI_YML)
    assert "agent" in jobs
    agent_text = "\n".join(jobs["agent"].lines)
    assert "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1" in agent_text
    assert "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0" in agent_text
    assert 'python-version: "3.14.10"' in agent_text
    assert "astral-sh/setup-uv@68559e99cc807c1eb7e9238fd43a15bba460eec2" in agent_text
    assert 'version: "0.13.10"' in agent_text
    assert 'UV_PYTHON_DOWNLOADS: "never"' in agent_text
    assert "python3 scripts/ci_agent_checks.py" in agent_text

    root_text = "\n".join(jobs["root-checks"].lines)
    assert "pytest agent" not in root_text

    agent_script = (REPO / "scripts" / "ci_agent_checks.py").read_text(encoding="utf-8")
    for expected in (
        '"uv", "sync", "--locked", "--directory", AGENT_DIR_NAME',
        '"uv", "run", "--directory", AGENT_DIR_NAME, "ruff", "check", "."',
        '"uv", "run", "--directory", AGENT_DIR_NAME, "ruff", "format", "--check", "."',
        '"uv", "run", "--directory", AGENT_DIR_NAME, "mypy"',
        '"uv", "run", "--directory", AGENT_DIR_NAME, "pytest"',
    ):
        assert expected in agent_script


def _synthetic_gate_workflow(*, needs: str, if_line: str = "    if: always()\n", body: str) -> str:
    upstream = "".join(
        f"  {job}:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo ok\n"
        for job in UPSTREAM_JOBS
    )
    count = len([item for item in needs.split(",") if item.strip()])
    gate = (
        f"  ci:\n"
        f"    name: ci\n"
        f"{if_line}"
        f"    needs: [{needs}]\n"
        f"    runs-on: ubuntu-24.04\n"
        f"    env:\n"
        f'      REQUIRED_JOB_COUNT: "{count}"\n'
        f"      NEEDS_RESULTS: ${{{{ join(needs.*.result, ' ') }}}}\n"
        f"    steps:\n"
        f"      - name: Gate\n"
        f"        run: |\n"
        f"{textwrap.indent(textwrap.dedent(body).rstrip(), '          ')}\n"
    )
    return _wf(upstream, gate)


STRICT_GATE_BODY = """\
set -euo pipefail
read -r -a results <<< "${NEEDS_RESULTS}"
if [[ "${#results[@]}" -ne "${REQUIRED_JOB_COUNT}" ]]; then
  exit 1
fi
for result in "${results[@]}"; do
  if [[ "${result}" != "success" ]]; then
    exit 1
  fi
done
"""


def test_synthetic_workflow_rejects_omitted_needed_job() -> None:
    valid = _synthetic_gate_workflow(
        needs="root-checks, frappe-tests, image, agent",
        body=STRICT_GATE_BODY,
    )
    _validate_gate_workflow(valid, min_upstream=4)

    omits_agent = _synthetic_gate_workflow(
        needs="root-checks, frappe-tests, image",
        body=STRICT_GATE_BODY,
    )
    with pytest.raises(AssertionError):
        _validate_gate_workflow(omits_agent, min_upstream=1)


def test_synthetic_workflow_rejects_missing_always() -> None:
    no_always = _synthetic_gate_workflow(
        needs="root-checks, frappe-tests, image, agent",
        if_line="",
        body=STRICT_GATE_BODY,
    )
    with pytest.raises(AssertionError):
        _validate_gate_workflow(no_always, min_upstream=4)


@pytest.mark.parametrize(
    "body",
    [
        """\
        read -r -a results <<< "${NEEDS_RESULTS}"
        for result in "${results[@]}"; do
          if [[ "${result}" != "success" && "${result}" != "skipped" ]]; then
            exit 1
          fi
        done
        """,
        """\
        read -r -a results <<< "${NEEDS_RESULTS}"
        for result in "${results[@]}"; do
          if [[ "${result}" == "skipped" ]]; then
            continue
          fi
          if [[ "${result}" != "success" ]]; then
            exit 1
          fi
        done
        """,
        """\
        read -r -a results <<< "${NEEDS_RESULTS}"
        for result in "${results[@]}"; do
          if [[ "${result}" == "failure" || "${result}" == "cancelled" ]]; then
            exit 1
          fi
        done
        """,
    ],
)
def test_synthetic_workflow_rejects_tolerating_skipped(body: str) -> None:
    tolerates_skip = _synthetic_gate_workflow(
        needs="root-checks, frappe-tests, image, agent",
        body=body,
    )
    with pytest.raises(AssertionError):
        _validate_gate_workflow(tolerates_skip, min_upstream=4)


# --- Step-level structure (WF-03 remediation round 3) ------------------------------------------
#
# The checks above match job-level keys only. These parse every step into its actual keys, so a
# quoted or odd-spaced key (`'if':`, `"if":`, `if :`), a softened `run`, a `continue-on-error`,
# an extra gate step or a shadowing env definition cannot pass by escaping a text match.

BLOCK_SCALAR_RE = re.compile(r"^[A-Za-z0-9_-]+:\s*[|>][-+]?\s*$")
PLAIN_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+:(?:\s|$)")
BLOCK_INDICATORS = ("|", ">", "|-", ">-")
STEP_KEYS = frozenset(
    {"name", "id", "if", "uses", "with", "env", "run", "shell", "working-directory"}
    | {"continue-on-error", "timeout-minutes"}
)


def _structural_lines(text: str) -> list[str]:
    """Every line outside block-scalar bodies; each mapping key must be a plain `key:`."""
    out: list[str] = []
    block_col: int | None = None
    for line in text.splitlines():
        indent = len(line) - len(line.lstrip(" "))
        if block_col is not None:
            if not line.strip() or indent > block_col:
                continue
            block_col = None
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        content = line.lstrip(" ")
        col = indent
        if content.startswith("- "):
            content = content[2:].lstrip(" ")
            col = len(line) - len(content)
        assert not content.startswith(("'", '"', "?", "{", "[")), f"unsupported key: {line!r}"
        if re.search(r":(?:\s|$)", content):
            assert PLAIN_KEY_RE.match(content), f"key must be a plain `key:` form: {line!r}"
        if BLOCK_SCALAR_RE.match(content):
            block_col = col
        out.append(line)
    return out


def _nested_map(job_id: str, key: str, nested: list[str]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for sub in nested:
        if not sub.strip() or sub.lstrip().startswith("#"):
            continue
        m = re.fullmatch(r" +([A-Za-z0-9_-]+):\s*(.*?)\s*", sub)
        assert m, f"job {job_id}: unsupported line under {key!r}: {sub!r}"
        assert m.group(1) not in mapping, f"job {job_id}: repeated key {m.group(1)!r}"
        mapping[m.group(1)] = m.group(2)
    return mapping


def _steps(job: Job) -> list[dict[str, object]]:
    """A job's steps: key -> inline scalar, dedented block-scalar text, or a one-level map."""
    marker = " " * job.child_indent + "steps:"
    starts = [i for i, line in enumerate(job.lines) if line == marker]
    assert len(starts) == 1, f"job {job.job_id}: expected one steps: key"
    body: list[str] = []
    for line in job.lines[starts[0] + 1 :]:
        if line.strip() and len(line) - len(line.lstrip(" ")) <= job.child_indent:
            break
        body.append(line)
    items = [line for line in body if line.strip()]
    assert items and items[0].lstrip(" ").startswith("- "), f"job {job.job_id}: no steps"
    dash = len(items[0]) - len(items[0].lstrip(" "))
    key_col = dash + 2

    # Group lines into (step index, key, inline value, nested lines).
    entries: list[tuple[int, str, str, list[str]]] = []
    in_block = False
    for line in body:
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if in_block and (not stripped or indent > key_col):
            entries[-1][3].append(line)
            continue
        in_block = False
        if not stripped or stripped.startswith("#"):
            continue
        if indent == dash and stripped.startswith("- "):
            step_index = (entries[-1][0] + 1) if entries else 0
            entry = stripped[2:]
        elif indent == key_col:
            assert entries, f"job {job.job_id}: key before first step: {line!r}"
            step_index = entries[-1][0]
            entry = stripped
        else:
            assert indent > key_col and entries, f"job {job.job_id}: bad line {line!r}"
            entries[-1][3].append(line)
            continue
        m = re.fullmatch(r"([A-Za-z0-9_-]+):(?:\s+(.*?))?\s*", entry)
        assert m, f"job {job.job_id}: unsupported step key line {line!r}"
        value = m.group(2) or ""
        entries.append((step_index, m.group(1), value, []))
        in_block = value in BLOCK_INDICATORS

    steps: list[dict[str, object]] = []
    for step_index, key, value, nested in entries:
        if step_index == len(steps):
            steps.append({})
        step = steps[step_index]
        assert key in STEP_KEYS, f"job {job.job_id}: unsupported step key {key!r}"
        assert key not in step, f"job {job.job_id}: step repeats key {key!r}"
        if value in BLOCK_INDICATORS:
            step[key] = textwrap.dedent("\n".join(nested)).strip("\n")
        elif nested:
            assert value == "", f"job {job.job_id}: nested lines under inline {key!r}"
            step[key] = _nested_map(job.job_id, key, nested)
        else:
            step[key] = value
    return steps


JOB_KEYS = {
    "root-checks": {"runs-on", "timeout-minutes", "env", "steps"},
    "frappe-tests": {"runs-on", "timeout-minutes", "strategy", "env", "services", "steps"},
    "image": {"runs-on", "timeout-minutes", "steps"},
    "agent": {"runs-on", "timeout-minutes", "steps"},
    GATE: {"name", "if", "needs", "runs-on", "timeout-minutes", "env", "steps"},
}
CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1"
SETUP_PYTHON = "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0"
SETUP_UV = "astral-sh/setup-uv@68559e99cc807c1eb7e9238fd43a15bba460eec2 # v10.3.3"
TRIPWIRE_RUN = (
    'if [ "$CTX_RUNNER_ENVIRONMENT" != "github-hosted" ] || '
    '[ "${RUNNER_ENVIRONMENT:-}" != "github-hosted" ]; then\n'
    '  echo "::error::Not a GitHub-hosted runner '
    "(context='$CTX_RUNNER_ENVIRONMENT', env='${RUNNER_ENVIRONMENT:-}')\"\n"
    "  exit 1\n"
    "fi\n"
    'echo "Runner environment: github-hosted"'
)
TRIPWIRE: dict[str, object] = {
    "name": "Hosted-runner tripwire",
    "env": {"CTX_RUNNER_ENVIRONMENT": "${{ runner.environment }}"},
    "run": TRIPWIRE_RUN,
}
AGENT_STEPS: list[dict[str, object]] = [
    TRIPWIRE,
    {"name": "Checkout", "uses": CHECKOUT, "with": {"persist-credentials": "false"}},
    {"name": "Set up Python 3.14", "uses": SETUP_PYTHON, "with": {"python-version": '"3.14.10"'}},
    {
        "name": "Set up uv",
        "uses": SETUP_UV,
        # The agent job caches uv keyed on its own lock file, agent/uv.lock (not the root one).
        "with": {
            "version": '"0.13.10"',
            "enable-cache": "true",
            "cache-dependency-glob": '"agent/uv.lock"',
        },
    },
    {
        "name": "Run agent checks (or report no agent project on this ref)",
        "env": {"UV_PYTHON_DOWNLOADS": '"never"'},
        "run": "python3 scripts/ci_agent_checks.py",
    },
]
# root-checks keeps main's setup-uv invocation unchanged (setup-uv's default caching).
ROOT_SETUP_UV: dict[str, object] = {
    "name": "Set up uv",
    "uses": SETUP_UV,
    "with": {"version": '"0.13.10"'},
}
# root-checks runs the base-vs-HEAD Frappe test floor check (no test removed without a trailer).
FLOOR_STEP_NAME = "Test floors (no test removed or renamed without a Test-removal trailer)"
FLOOR_ENV = {"EVENT_NAME": "${{ github.event_name }}"}
FLOOR_STEP_BLOCK = (
    f"      - name: {FLOOR_STEP_NAME}\n"
    "        # Floors are counted from the files on disk, so a PR could lower its own floor by "
    "deleting a\n"
    "        # test (L-35). On pull_request, compare each module's count at the merge-base with\n"
    "        # origin/main against HEAD; a removal needs a Test-removal trailer. "
    "Other events skip (the\n"
    "        # script prints why). fetch-depth 0 plus the explicit fetch put origin/main "
    "in the clone.\n"
    "        env:\n"
    "          EVENT_NAME: ${{ github.event_name }}\n"
    "        run: |\n"
    "          set -euo pipefail\n"
    '          base=""\n'
    '          if [[ "${EVENT_NAME}" == "pull_request" ]]; then\n'
    "            git fetch --no-tags origin '+refs/heads/main:refs/remotes/origin/main'\n"
    '            base="$(git merge-base origin/main HEAD)"\n'
    "          fi\n"
    '          python3 scripts/check_frappe_test_floors.py --event "${EVENT_NAME}"'
    ' --base "${base}"\n\n'
)
GATE_ENV = {
    "REQUIRED_JOB_COUNT": '"4"',
    "NEEDS_RESULTS": "${{ join(needs.*.result, ' ') }}",
    "NEEDS_JSON": "${{ toJSON(needs) }}",
}


def _job_keys(job: Job) -> list[str]:
    return [
        m.group(1)
        for line in job.lines
        if (m := re.match(rf"^ {{{job.child_indent}}}([A-Za-z0-9_-]+):", line))
    ]


def _job_env(job: Job) -> dict[str, str]:
    start = job.lines.index(" " * job.child_indent + "env:")
    nested: list[str] = []
    for line in job.lines[start + 1 :]:
        if len(line) - len(line.lstrip(" ")) <= job.child_indent:
            break
        nested.append(line)
    return _nested_map(job.job_id, "env", nested)


TOP_LEVEL_KEYS = ["name", "on", "permissions", "concurrency", "jobs"]
PERMISSIONS_BLOCK = "permissions:\n  contents: read\n"  # unchanged from main


def _top_level_keys(structural: list[str]) -> list[str]:
    """Column-0 keys, in order, from lines outside block scalars (already plain `key:` forms)."""
    keys: list[str] = []
    for line in structural:
        if not line.startswith(" "):
            m = PLAIN_KEY_RE.match(line)
            assert m, f"unsupported top-level line: {line!r}"
            keys.append(line.split(":", 1)[0])
    return keys


def _validate_structure(text: str) -> None:
    # Workflow-level keys (`defaults`, `env`, ...) apply to every job, so they are allowlisted.
    top_keys = _top_level_keys(_structural_lines(text))
    assert top_keys == TOP_LEVEL_KEYS, (
        f"top-level keys must be exactly {TOP_LEVEL_KEYS}: {top_keys}"
    )
    permissions = _top_block(text, "permissions")
    assert permissions == PERMISSIONS_BLOCK, f"permissions block must equal main's: {permissions!r}"
    jobs = _jobs_from_text(text)
    assert sorted(jobs) == sorted([*UPSTREAM_JOBS, GATE])
    for job_id, job in jobs.items():
        keys = _job_keys(job)
        assert len(keys) == len(set(keys)) and set(keys) == JOB_KEYS[job_id], (job_id, keys)
        for step in _steps(job):
            if job_id == "frappe-tests" and step.get("name") == PASS2_NAME:
                assert step.get("if") == PASS2_IF, (job_id, step.get("if"))
            else:
                assert "if" not in step, (job_id, step.get("name"))
            assert "continue-on-error" not in step, (job_id, step.get("name"))
    assert "continue-on-error" not in text

    assert _steps(jobs["agent"]) == AGENT_STEPS
    root_uv = [s for s in _steps(jobs["root-checks"]) if "setup-uv" in str(s.get("uses"))]
    assert root_uv == [ROOT_SETUP_UV]
    floor = [s for s in _steps(jobs["root-checks"]) if s.get("name") == FLOOR_STEP_NAME]
    assert len(floor) == 1, "root-checks must run the test floor check exactly once"
    assert floor[0].get("env") == FLOOR_ENV, floor[0].get("env")
    run_text = str(floor[0].get("run", ""))
    assert run_text.endswith(
        'python3 scripts/check_frappe_test_floors.py --event "${EVENT_NAME}" --base "${base}"'
    )
    assert 'if [[ "${EVENT_NAME}" == "pull_request" ]]; then' in run_text
    assert text.count("astral-sh/setup-uv@") == 2

    gate = jobs[GATE]
    assert gate.key("if") == "always()"
    assert _job_env(gate) == GATE_ENV
    gate_steps = _steps(gate)
    assert len(gate_steps) == 1, "the gate has exactly one (evaluation) step"
    assert set(gate_steps[0]) == {"name", "run"}
    assert gate_steps[0]["run"] == _gate_script_from_job(gate).strip("\n")
    assert "GITHUB_ENV" not in str(gate_steps[0]["run"])
    # Each gate input is defined exactly once in the whole file: in the gate's job-level env.
    for var in ("NEEDS_RESULTS", "REQUIRED_JOB_COUNT"):
        defs = re.findall(rf"\b{var}\b['\"]?\s*[:=]", text)
        assert len(defs) == 1, f"{var} defined {len(defs)} times"


def test_workflow_structure_is_pinned() -> None:
    _validate_structure(CI_YML.read_text(encoding="utf-8"))


AGENT_RUN = "        run: python3 scripts/ci_agent_checks.py\n"
AGENT_JOB = "  agent:\n    runs-on: ubuntu-24.04\n"
GATE_STEP = "      - name: Require success from every upstream job\n"
GATE_ENV_LINE = "      NEEDS_RESULTS: ${{ join(needs.*.result, ' ') }}\n"
GATE_SCRIPT_START = '        run: |\n          set -euo pipefail\n          echo "${NEEDS_JSON}"\n'
AGENT_UV_WITH = (
    '        with:\n          version: "0.13.10"\n          enable-cache: true\n'
    '          cache-dependency-glob: "agent/uv.lock"\n'
)
ROOT_UV_WITH = '        with:\n          version: "0.13.10"\n\n      - name: Install locked'
ALL_SUCCESS = '"success success success success"'


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # Quoted / odd-spaced condition keys on the agent check step and the gate step.
        (AGENT_RUN, "        'if': ${{ false }}\n" + AGENT_RUN),
        (AGENT_RUN, '        "if": ${{ false }}\n' + AGENT_RUN),
        (AGENT_RUN, "        if : ${{ false }}\n" + AGENT_RUN),
        (AGENT_RUN, "        if: ${{ false }}\n" + AGENT_RUN),
        (GATE_STEP, GATE_STEP + "        'if': ${{ false }}\n"),
        (GATE_STEP, GATE_STEP + '        "if": ${{ false }}\n'),
        (GATE_STEP, GATE_STEP + "        if: ${{ false }}\n"),
        # Conditions on the agent job, or a different gate condition.
        (AGENT_JOB, AGENT_JOB + "    if: ${{ false }}\n"),
        (AGENT_JOB, AGENT_JOB + "    'if': ${{ false }}\n"),
        ("    if: always()\n", "    if: success()\n"),
        # The agent check step must run exactly `python3 scripts/ci_agent_checks.py`.
        (AGENT_RUN, "        run: echo python3 scripts/ci_agent_checks.py\n"),
        (AGENT_RUN, "        run: python3 scripts/ci_agent_checks.py || true\n"),
        (
            AGENT_RUN,
            "        run: |\n          python3 scripts/ci_agent_checks.py\n          exit 0\n",
        ),
        # continue-on-error at step or job level (plain or quoted).
        (AGENT_RUN, "        continue-on-error: true\n" + AGENT_RUN),
        (AGENT_JOB, AGENT_JOB + "    continue-on-error: true\n"),
        (GATE_STEP, GATE_STEP + "        'continue-on-error': true\n"),
        # A second / shadowing definition of a gate input.
        (GATE_STEP, GATE_STEP + f"        env:\n          NEEDS_RESULTS: {ALL_SUCCESS}\n"),
        (GATE_STEP, GATE_STEP + '        env:\n          REQUIRED_JOB_COUNT: "0"\n'),
        (GATE_ENV_LINE, GATE_ENV_LINE + f"      'NEEDS_RESULTS': {ALL_SUCCESS}\n"),
        ("jobs:\n", f"env:\n  NEEDS_RESULTS: {ALL_SUCCESS}\njobs:\n"),
        (GATE_SCRIPT_START, GATE_SCRIPT_START + f"          NEEDS_RESULTS={ALL_SUCCESS}\n"),
        (GATE_SCRIPT_START, GATE_SCRIPT_START + "          REQUIRED_JOB_COUNT=0\n"),
        # An extra gate step before the evaluation step.
        (GATE_STEP, "      - name: Pre\n        run: echo hi\n" + GATE_STEP),
        # setup-uv caching: the agent job caches on agent/uv.lock; root-checks keeps main's step.
        (AGENT_UV_WITH, '        with:\n          version: "0.13.10"\n'),
        (AGENT_UV_WITH, AGENT_UV_WITH.replace("true", "false")),
        (AGENT_UV_WITH, AGENT_UV_WITH.replace("agent/uv.lock", "uv.lock")),
        (ROOT_UV_WITH, ROOT_UV_WITH.replace('"\n\n', '"\n          enable-cache: false\n\n')),
        # Pass 2 and the residue check must still run on merge_group; this condition skips them.
        (
            f"      - name: {PASS2_NAME}\n        if: {PASS2_IF}\n",
            f"      - name: {PASS2_NAME}\n        if: github.event_name != 'merge_group'\n",
        ),
        # The test floor check must stay in root-checks: removing or renaming it fails the pin.
        (FLOOR_STEP_BLOCK, ""),
        (f"      - name: {FLOOR_STEP_NAME}\n", "      - name: Renamed\n"),
    ],
    ids=[
        "agent-step-single-quoted-if",
        "agent-step-double-quoted-if",
        "agent-step-odd-spaced-if",
        "agent-step-plain-if",
        "gate-step-single-quoted-if",
        "gate-step-double-quoted-if",
        "gate-step-plain-if",
        "agent-job-plain-if",
        "agent-job-quoted-if",
        "gate-job-if-success",
        "agent-run-echo",
        "agent-run-or-true",
        "agent-run-block-exit-0",
        "agent-step-continue-on-error",
        "agent-job-continue-on-error",
        "gate-step-quoted-continue-on-error",
        "gate-step-env-shadows-needs-results",
        "gate-step-env-shadows-required-job-count",
        "gate-job-env-second-needs-results",
        "top-level-env-needs-results",
        "gate-script-assigns-needs-results",
        "gate-script-assigns-required-job-count",
        "gate-extra-step",
        "agent-setup-uv-cache-default",
        "agent-setup-uv-cache-false",
        "agent-setup-uv-cache-root-lock",
        "root-setup-uv-changed-from-main",
        "pass2-skipped-on-merge-group",
        "floor-step-removed",
        "floor-step-renamed",
    ],
)
def test_workflow_structure_rejects_mutation(old: str, new: str) -> None:
    text = CI_YML.read_text(encoding="utf-8")
    assert text.count(old) == 1, f"mutation anchor not unique: {old!r}"
    with pytest.raises((AssertionError, ValueError)):
        _validate_structure(text.replace(old, new))


CASE_BYPASS_SHELL = (
    'shell: bash -c "case \\"$GITHUB_JOB\\" in ci|agent) exit 0;; esac; exec bash -e \\"$0\\"" {0}'
)
TOP_LEVEL_MISMATCH = "top-level keys must be exactly"
GATE_LAST_LINE = '          echo "All ${REQUIRED_JOB_COUNT} upstream jobs succeeded."\n'


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        # Workflow-level blocks apply to every job's `run:` steps (`defaults.run.shell`,
        # `env.BASH_ENV`), so they could defeat the gate and the agent check without touching
        # any job. Each mutation must fail for the stated reason.
        (
            "jobs:\n",
            "defaults:\n  run:\n    shell: true {0}\njobs:\n",
            TOP_LEVEL_MISMATCH,
        ),
        (
            "jobs:\n",
            f"defaults:\n  run:\n    {CASE_BYPASS_SHELL}\njobs:\n",
            TOP_LEVEL_MISMATCH,
        ),
        (
            "jobs:\n",
            "env:\n  BASH_ENV: ci/frappe_min_tests.txt\njobs:\n",
            TOP_LEVEL_MISMATCH,
        ),
        ("jobs:\n", "env:\n  FOO: bar\njobs:\n", TOP_LEVEL_MISMATCH),
        ("jobs:\n", "run-name: ci\njobs:\n", TOP_LEVEL_MISMATCH),
        (
            "jobs:\n",
            "'defaults':\n  run:\n    shell: true {0}\njobs:\n",
            "unsupported key",
        ),
        (
            # A second `jobs:` after the real one (the later key wins in common YAML loaders).
            GATE_LAST_LINE,
            GATE_LAST_LINE
            + "jobs:\n  ci:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: exit 0\n",
            TOP_LEVEL_MISMATCH,
        ),
        (
            "permissions:\n  contents: read\n",
            "permissions:\n  contents: read\n  actions: write\n",
            "permissions block must equal main's",
        ),
        (
            # A column-0 comment does not end a YAML block: `checks: write` is still granted.
            "permissions:\n  contents: read\n",
            "permissions:\n  contents: read\n# x\n  checks: write\n",
            "permissions block must equal main's",
        ),
    ],
    ids=[
        "workflow-defaults-shell-true",
        "workflow-defaults-shell-case-bypass",
        "workflow-env-bash-env",
        "workflow-env-arbitrary",
        "workflow-extra-top-level-key",
        "workflow-quoted-defaults-key",
        "workflow-duplicate-jobs-key",
        "workflow-permissions-extra-scope",
        "workflow-permissions-after-comment",
    ],
)
def test_workflow_structure_rejects_top_level_mutation(old: str, new: str, reason: str) -> None:
    text = CI_YML.read_text(encoding="utf-8")
    assert text.count(old) == 1, f"mutation anchor not unique: {old!r}"
    with pytest.raises(AssertionError, match=re.escape(reason)):
        _validate_structure(text.replace(old, new))
