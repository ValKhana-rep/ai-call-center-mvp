"""Behaviour tests for the base-vs-HEAD test floor check (scripts/check_frappe_test_floors.py).

A PR may not lower any test module's count, may not drop a module, and may not remove, rename or
move a test identity (module, class, method), unless a commit in the PR carries a
``Test-removal: <module>: <reason>`` trailer for that module. The counter and the identity scan are
the shard planner's own discovery, so these tests use the same rules as CI.
"""

import importlib.util
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SCRIPT = SCRIPTS / "check_frappe_test_floors.py"


def _load() -> ModuleType:
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("check_frappe_test_floors", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_frappe_test_floors"] = module
    spec.loader.exec_module(module)
    return module


check = _load()
shards = sys.modules["ci_frappe_shards"]
MOD = "ai_call_center.tests.test_example"
OTHER = "ai_call_center.tests.test_other"


def test_uses_the_planner_counter_not_a_copy() -> None:
    assert check.shards is shards
    assert check.shards.count_test_methods is shards.count_test_methods


def test_counter_is_the_planner_rule_for_a_fixture() -> None:
    source = (
        "class TestA(FrappeTestCase):\n"
        "    def test_one(self):\n"
        "        pass\n"
        "    async def test_two(self):\n"
        "        pass\n"
        "    def helper(self):\n"
        "        pass\n"
    )
    assert shards.count_test_methods(source) == 2


def test_decrease_fails() -> None:
    problems = check.floor_violations({MOD: 3}, {MOD: 2}, {})
    assert problems == [f"{MOD}: 3 tests at the base, 2 at HEAD"]


def test_removed_module_fails() -> None:
    problems = check.floor_violations({MOD: 3, OTHER: 1}, {OTHER: 1}, {})
    assert problems == [f"{MOD}: module is gone (it had 3 tests at the base)"]


@pytest.mark.parametrize(
    ("base", "head"),
    [({MOD: 3}, {MOD: 4}), ({MOD: 3}, {MOD: 3}), ({MOD: 3}, {MOD: 3, OTHER: 2})],
    ids=["increase", "equal", "new-module"],
)
def test_increase_equal_and_new_module_pass(base: dict[str, int], head: dict[str, int]) -> None:
    assert check.floor_violations(base, head, {}) == []


def test_empty_base_passes() -> None:
    assert check.floor_violations({}, {MOD: 1}, {}) == []


def test_trailer_waives_the_named_decrease() -> None:
    waivers = check.removal_waivers(f"Drop a stale test\n\nTest-removal: {MOD}: superseded by X\n")
    assert waivers == {MOD: "superseded by X"}
    assert check.floor_violations({MOD: 3}, {MOD: 2}, waivers) == []


def test_trailer_waives_the_named_removal() -> None:
    waivers = check.removal_waivers(f"Test-removal: {MOD}: module renamed\n")
    assert check.floor_violations({MOD: 3, OTHER: 1}, {OTHER: 1}, waivers) == []


def test_trailer_waives_only_its_own_module() -> None:
    waivers = check.removal_waivers(f"Test-removal: {MOD}: reason here\n")
    problems = check.floor_violations({MOD: 3, OTHER: 2}, {MOD: 2, OTHER: 1}, waivers)
    assert problems == [f"{OTHER}: 2 tests at the base, 1 at HEAD"]


@pytest.mark.parametrize(
    "message",
    [
        f"Test-removal: {MOD}:\n",
        f"Test-removal: {MOD}:   \n",
        f"Test-removal: {MOD}\n",
        f"  Test-removal: {MOD}: indented is not a trailer\n",
        f"Note: Test-removal: {MOD}: reason\n",
    ],
    ids=["no-reason", "blank-reason", "no-colon", "indented", "mid-line"],
)
def test_malformed_trailer_does_not_waive(message: str) -> None:
    waivers = check.removal_waivers(message)
    assert waivers == {}
    assert check.floor_violations({MOD: 3}, {MOD: 2}, waivers) == [
        f"{MOD}: 3 tests at the base, 2 at HEAD"
    ]


def test_trailer_must_be_its_own_line_and_is_read_from_all_messages() -> None:
    messages = "first commit\n\nno trailer here\n\nsecond\n\nTest-removal: " + OTHER + ": why\n"
    assert check.removal_waivers(messages) == {OTHER: "why"}


@pytest.mark.parametrize("event", ["merge_group", "push", "workflow_dispatch"])
def test_other_events_skip_with_a_clear_line(
    event: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # No git access is needed on a skipped event, so an empty base must not be read at all.
    assert check.main(["--event", event, "--base", ""]) == 0
    assert capsys.readouterr().out == (
        f"Test floors: enforced on pull_request only (event={event}), skipped\n"
    )


def test_pull_request_requires_a_valid_base(capsys: pytest.CaptureFixture[str]) -> None:
    assert check.main(["--event", "pull_request", "--base", ""]) == 1
    assert "--base must be a 40-hex commit SHA" in capsys.readouterr().err


# --- test identities -------------------------------------------------------------------------
# Identity = (module, class, method). Counts alone miss a swap, a rename and a move; these cases
# build real temporary git repos (base commit, then a PR commit) and run the whole check.

GIT_ARGS = (
    "-c",
    "user.name=floor-test",
    "-c",
    "user.email=floor-test@example.invalid",
    "-c",
    "commit.gpgsign=false",
)
TEST_CLASS = "TestExample"


def _git(repo: Path, *args: str) -> str:
    git_path = shutil.which("git")
    assert git_path is not None, "git must be on PATH to run these tests"
    result = subprocess.run(  # noqa: S603 - argv list, no shell
        [git_path, "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    # The check's git() calls run in the current directory, so point it at the fixture repo.
    monkeypatch.chdir(path)
    return path


def _module(*methods: str, cls: str = TEST_CLASS) -> str:
    lines = [f"class {cls}(FrappeTestCase):"]
    for name in methods:
        lines += [f"    def {name}(self):", "        pass", ""]
    return "\n".join(lines) + "\n"


def _commit(repo: Path, modules: dict[str, str], message: str) -> str:
    """Write the given module sources, commit them with ``message``, return the new HEAD sha."""
    app = repo / check.APP_REL
    for module, text in modules.items():
        path = check.shards.module_path(module, app)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    message_file = repo.parent / "commit-message.txt"
    message_file.write_text(message, encoding="utf-8")
    _git(repo, *GIT_ARGS, "commit", "-q", "--allow-empty", "-F", str(message_file))
    return _git(repo, "rev-parse", "HEAD")


def _check(base: str, capsys: pytest.CaptureFixture[str], *, passes: bool) -> str:
    code = check.main(["--event", "pull_request", "--base", base, "--head", "HEAD"])
    out = capsys.readouterr().out
    assert code == (0 if passes else 1), out
    return out


def _move(repo: Path, message: str) -> str:
    """Base: test_a in MOD. PR: test_a moved to OTHER (MOD keeps an empty module). Returns base."""
    base = _commit(repo, {MOD: _module("test_a"), OTHER: _module("test_z")}, "base")
    _commit(repo, {MOD: "VALUE = 1\n", OTHER: _module("test_z", "test_a")}, message)
    return base


def test_same_module_swap_fails_though_the_count_is_unchanged(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _commit(repo, {MOD: _module("test_a")}, "base")
    _commit(repo, {MOD: _module("test_b")}, "swap test_a for test_b")
    # The count-only rule would have passed this (one test before, one after). Shown, not assumed:
    assert check.floor_violations(check.counts_at(base), check.counts_at("HEAD"), {}) == []
    out = _check(base, capsys, passes=False)
    assert f"{MOD}::{TEST_CLASS}.test_a: defined at the base, missing at HEAD" in out


def test_rename_fails(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = _commit(repo, {MOD: _module("test_a")}, "base")
    _commit(repo, {MOD: _module("test_a_renamed")}, "rename test_a")
    out = _check(base, capsys, passes=False)
    assert f"{MOD}::{TEST_CLASS}.test_a: defined at the base, missing at HEAD" in out


def test_add_only_passes(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = _commit(repo, {MOD: _module("test_a")}, "base")
    _commit(repo, {MOD: _module("test_a", "test_b")}, "add test_b")
    _check(base, capsys, passes=True)


def test_move_between_modules_fails_without_a_trailer(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _move(repo, "move test_a to OTHER")
    out = _check(base, capsys, passes=False)
    assert (
        f"{MOD}::{TEST_CLASS}.test_a: defined at the base, missing at HEAD"
        f" (now in {OTHER}: a move is a removal from {MOD})"
    ) in out


def test_move_passes_with_the_old_module_trailer(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _move(repo, f"move test_a to OTHER\n\nTest-removal: {MOD}: moved to OTHER\n")
    _check(base, capsys, passes=True)


def test_move_with_a_trailer_naming_only_the_new_module_still_fails(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _move(repo, f"move test_a to OTHER\n\nTest-removal: {OTHER}: wrong module\n")
    out = _check(base, capsys, passes=False)
    assert f"{MOD}::{TEST_CLASS}.test_a" in out


def test_inherited_methods_do_not_create_or_lose_identities(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_src = "\n".join(
        [
            "class Base(FrappeTestCase):",
            "    def test_inherited(self):",
            "        pass",
            "",
            "",
            "class Child(Base):",
            "    def test_own(self):",
            "        pass",
            "",
        ]
    )
    # Child re-parents to Other (so it no longer inherits test_inherited) and Grand adds a
    # subclass that defines nothing. Base still defines test_inherited, so nothing is lost.
    head_src = "\n".join(
        [
            "class Base(FrappeTestCase):",
            "    def test_inherited(self):",
            "        pass",
            "",
            "",
            "class Other(FrappeTestCase):",
            "    pass",
            "",
            "",
            "class Child(Other):",
            "    def test_own(self):",
            "        pass",
            "",
            "",
            "class Grand(Child):",
            "    pass",
            "",
        ]
    )
    assert check.method_identities(base_src) == Counter(
        {("Base", "test_inherited"): 1, ("Child", "test_own"): 1}
    )
    base = _commit(repo, {MOD: base_src}, "base")
    _commit(repo, {MOD: head_src}, "re-parent Child and add an empty subclass")
    _check(base, capsys, passes=True)


def test_parametrised_and_subtest_changes_do_not_fail(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_src = "\n".join(
        [
            "class TestCases(FrappeTestCase):",
            "    def test_cases(self):",
            "        for value in (1, 2, 3):",
            "            with self.subTest(value=value):",
            "                pass",
            "",
            "    @pytest.mark.parametrize('value', [1, 2, 3])",
            "    def test_pytest(self, value):",
            "        pass",
            "",
        ]
    )
    head_src = "\n".join(
        [
            "class TestCases(FrappeTestCase):",
            "    def test_cases(self):",
            "        for value in (1, 2):",
            "            with self.subTest(case=value):",
            "                pass",
            "",
            "    @pytest.mark.parametrize('value', [1, 2, 3, 4], ids=['a', 'b', 'c', 'd'])",
            "    def test_pytest(self, value):",
            "        pass",
            "",
        ]
    )
    assert check.method_identities(base_src) == Counter(
        {("TestCases", "test_cases"): 1, ("TestCases", "test_pytest"): 1}
    )
    base = _commit(repo, {MOD: base_src}, "base")
    _commit(repo, {MOD: head_src}, "change parameters and subtest labels")
    _check(base, capsys, passes=True)


def test_identities_agree_with_the_planner_count() -> None:
    source = "\n".join(
        [
            "class A(FrappeTestCase):",
            "    def test_one(self):",
            "        def test_nested(self):",
            "            pass",
            "    async def test_two(self):",
            "        pass",
            "",
            "",
            "def test_module_level():",
            "    pass",
            "",
            "",
            "class B(A):",
            "    def helper(self):",
            "        pass",
            "    def test_three(self):",
            "        text = '''",
            "    def test_in_string(self):",
            "'''",
            "",
        ]
    )
    identities = check.method_identities(source)
    # Same discovery as the planner: nested and in-string defs count, module-level defs do not.
    assert sum(identities.values()) == shards.count_test_methods(source) == 5
    assert identities == Counter(
        {
            ("A", "test_one"): 1,
            ("A", "test_nested"): 1,
            ("A", "test_two"): 1,
            ("B", "test_three"): 1,
            ("B", "test_in_string"): 1,
        }
    )


def test_dedented_string_line_does_not_end_the_enclosing_class(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_src = _module("test_a", "test_b")
    # A column-0 SQL line inside a class-level string, between test_a and test_b. The string adds
    # no test, so the tests are the same; only the text above test_b changes.
    head_src = "\n".join(
        [
            f"class {TEST_CLASS}(FrappeTestCase):",
            "    def test_a(self):",
            "        pass",
            "",
            '    QUERY = """',
            "SELECT 1",
            '"""',
            "    def test_b(self):",
            "        pass",
            "",
        ]
    )
    assert check.method_identities(head_src) == Counter(
        {(TEST_CLASS, "test_a"): 1, (TEST_CLASS, "test_b"): 1}
    )
    base = _commit(repo, {MOD: base_src}, "base")
    _commit(repo, {MOD: head_src}, "add a dedented string line above test_b")
    _check(base, capsys, passes=True)


def test_identity_waiver_multiplicity_and_move_note() -> None:
    key = (MOD, TEST_CLASS, "test_a")
    assert check.identity_violations({key: 1}, {}, {MOD: "reason"}) == []
    assert check.identity_violations({key: 1}, {(MOD, TEST_CLASS, "test_b"): 1}, {}) == [
        f"{MOD}::{TEST_CLASS}.test_a: defined at the base, missing at HEAD"
    ]
    assert check.identity_violations({key: 3}, {key: 1}, {}) == [
        f"{MOD}::{TEST_CLASS}.test_a: defined at the base, missing at HEAD x2"
    ]
    assert check.identity_violations({}, {key: 1}, {}) == []
    assert check.identity_violations({key: 1}, {(OTHER, TEST_CLASS, "test_a"): 1}, {}) == [
        f"{MOD}::{TEST_CLASS}.test_a: defined at the base, missing at HEAD"
        f" (now in {OTHER}: a move is a removal from {MOD})"
    ]
