"""The lane verdict (lane/verdict.py, lane/conftest.py): every lane test is covered, a test that did
not run fails by its name, and the same outcome gives the same bytes. The hermetic suite runs the
real hooks in a subprocess pytest on stand-in tests in a temporary directory: no network, and no
lane environment (the site and the credentials are never needed here)."""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from lane import verdict
from lane.test_ah04_lane import REQUIRED_CHECKS as AH04_REQUIRED
from lane.test_ah04_lane import Ledger

AGENT = Path(__file__).resolve().parents[1]
LANE = AGENT / "lane"
TABLE = verdict.scenarios()
BY_NAME = {sc.name: sc for sc in TABLE}
BY_TEST = {sc.test: sc for sc in TABLE}
AH04_IDS = (*AH04_REQUIRED, "call_log.end_replay")
ALL_TESTS = (verdict.AH04_TEST, *(sc.test for sc in TABLE))


def _ah04(ok: bool) -> dict[str, Any]:
    ledger = Ledger()
    for check in AH04_IDS:
        ledger.check(check, ok, "x", "y")
    return ledger.document()


def _passing() -> tuple[dict[str, Any], dict[str, bool]]:
    recorded: dict[str, Any] = {verdict.AH04_TEST: _ah04(True)}
    recorded.update({sc.test: dict.fromkeys(sc.expected, True) for sc in TABLE})
    return recorded, dict.fromkeys(ALL_TESTS, True)


def _build(
    recorded: dict[str, Any], passed: dict[str, bool], session_passed: bool = True
) -> dict[str, Any]:
    return verdict.build_document(TABLE, recorded, passed, session_passed=session_passed)


def _line(doc: dict[str, Any], name: str) -> dict[str, Any]:
    found: list[dict[str, Any]] = [
        c for c in doc["checks"] if c["id"].startswith(f"{name}.passed_")
    ]
    assert len(found) == 1
    return found[0]


def test_all_passing_is_pass_with_one_line_per_scenario_and_the_ah04_checks() -> None:
    doc = _build(*_passing())
    assert doc["verdict"] == "PASS"
    assert doc["first_failure"] is None
    assert [c["id"] for c in doc["checks"] if ".passed_" in c["id"]] == [
        "handoff.passed_14_of_14",
        "staff_left.passed_6_of_6",
        "stop.passed_10_of_10",
        "unanswered.passed_12_of_12",
    ]
    assert _line(doc, "handoff") == {
        "id": "handoff.passed_14_of_14",
        "ok": True,
        "expected": "14",
        "observed": "14",
    }
    assert len(doc["checks"]) == len(AH04_IDS) + 4
    assert {c["id"] for c in doc["checks"]} >= set(AH04_IDS)


@pytest.mark.parametrize(
    ("scenario", "check", "first"),
    [
        ("handoff", "grant.conflict_before_live", "handoff.grant.conflict_before_live"),
        ("stop", "stop.row", "stop.row"),
        ("staff_left", "staff_left.escalated", "staff_left.escalated"),
    ],
)
def test_one_failed_check_is_named_in_full_without_a_doubled_prefix(
    scenario: str, check: str, first: str
) -> None:
    recorded, passed = _passing()
    recorded[BY_NAME[scenario].test][check] = False
    doc = _build(recorded, passed)
    assert doc["verdict"] == "FAIL"
    assert doc["first_failure"] == first
    assert _line(doc, scenario)["ok"] is False
    assert _line(doc, scenario)["observed"] == str(len(BY_NAME[scenario].expected) - 1)


def test_a_missing_test_fails_by_its_name() -> None:
    recorded, passed = _passing()
    del recorded[BY_NAME["unanswered"].test]
    del passed[BY_NAME["unanswered"].test]
    doc = _build(recorded, passed)
    assert doc["first_failure"] == "unanswered.not_run"
    assert _line(doc, "unanswered") == {
        "id": "unanswered.passed_0_of_12",
        "ok": False,
        "expected": "12",
        "observed": "0",
    }


def test_a_test_that_recorded_nothing_is_not_run_and_never_a_pass() -> None:
    recorded, passed = _passing()
    # A deselected test has no record and no outcome; a crash before its first check has an
    # empty record and a failed outcome. Both are not run, so both fail by their name.
    del recorded[BY_NAME["staff_left"].test]
    del passed[BY_NAME["staff_left"].test]
    recorded[BY_NAME["stop"].test] = {}
    passed[BY_NAME["stop"].test] = False
    doc = _build(recorded, passed)
    assert doc["first_failure"] == "staff_left.not_run"
    assert _line(doc, "staff_left")["observed"] == "0"
    assert _line(doc, "stop")["ok"] is False
    assert _line(doc, "stop")["observed"] == "0"
    recorded[BY_NAME["staff_left"].test] = {}
    assert _build(recorded, passed)["first_failure"] == "staff_left.not_run"


def test_every_check_passed_but_the_test_did_not_pass_fails_as_test_failed() -> None:
    # A skipped test that had recorded every check, or a teardown that raised after them.
    recorded, passed = _passing()
    passed[BY_NAME["stop"].test] = False
    doc = _build(recorded, passed)
    assert doc["first_failure"] == "stop.test_failed"
    assert _line(doc, "stop")["ok"] is False
    assert _line(doc, "stop")["observed"] == "10"


def test_a_check_missing_from_a_passing_test_is_named_and_counted() -> None:
    recorded, passed = _passing()
    del recorded[BY_NAME["staff_left"].test]["staff_left.status_cleared"]
    doc = _build(recorded, passed)
    assert doc["first_failure"] == "staff_left.status_cleared"
    assert _line(doc, "staff_left") == {
        "id": "staff_left.passed_5_of_6",
        "ok": False,
        "expected": "6",
        "observed": "5",
    }


def test_every_test_passing_but_the_session_failing_is_lane_session_failed() -> None:
    doc = _build(*_passing(), session_passed=False)
    assert doc["verdict"] == "FAIL"
    assert doc["first_failure"] == "lane.session_failed"


def test_the_ah04_failure_comes_first_and_the_scenarios_follow_in_their_fixed_order() -> None:
    recorded, passed = _passing()
    recorded[verdict.AH04_TEST] = _ah04(False)
    recorded[BY_NAME["stop"].test]["stop.row"] = False
    assert _build(recorded, passed)["first_failure"] == AH04_IDS[0]
    recorded[verdict.AH04_TEST] = _ah04(True)
    recorded[BY_NAME["stop"].test]["stop.row"] = False
    del recorded[BY_NAME["handoff"].test]
    assert _build(recorded, passed)["first_failure"] == "handoff.not_run"


def test_the_order_of_recording_does_not_change_the_bytes() -> None:
    recorded, passed = _passing()
    recorded[BY_NAME["unanswered"].test]["mark.committed"] = False
    forward = verdict.render(_build(recorded, passed))
    backward = verdict.render(
        _build(dict(reversed(list(recorded.items()))), dict(reversed(list(passed.items()))))
    )
    assert forward == backward
    assert json.loads(forward)["first_failure"] == "unanswered.mark.committed"


def test_the_checks_string_stays_under_the_workflow_cut_of_1000_for_the_longest_list() -> None:
    # The workflow joins the checks as id=ok with ';' and cuts at 1000 characters.
    fail_all = {verdict.AH04_TEST: _ah04(False)}
    fail_all.update({sc.test: dict.fromkeys(sc.expected, False) for sc in TABLE})
    for recorded in (_passing()[0], fail_all):
        passed = dict.fromkeys(ALL_TESTS, False)
        doc = _build(recorded, passed)
        ids = [c["id"] for c in doc["checks"]]
        text = ";".join(f"{c['id']}={str(c['ok']).lower()}" for c in doc["checks"])
        assert len(text) < 1000
        assert all(re.fullmatch(r"[A-Za-z0-9._:-]+", check_id) for check_id in ids)
        assert len(ids) == len(set(ids)) == len(AH04_IDS) + len(TABLE)


def test_the_ah04_ids_are_the_constant_list_of_25_required_checks_plus_end_replay() -> None:
    assert len(set(AH04_REQUIRED)) == 25
    assert len(AH04_IDS) == 26
    tree = ast.parse((LANE / "test_ah04_lane.py").read_text(encoding="utf-8"))
    recorded: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"check", "fail"}
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            recorded.add(node.args[0].value)
        if isinstance(node, ast.For) and isinstance(node.iter, ast.Tuple):
            for elt in node.iter.elts:
                if isinstance(elt, ast.Tuple) and isinstance(elt.elts[0], ast.Constant):
                    recorded.add(str(elt.elts[0].value))
    # env and scenario are the fallback checks of a run that stopped early, not AH-04 checks.
    assert recorded - {"env", "scenario"} == set(AH04_IDS)


def test_every_lane_test_function_is_the_ah04_test_or_one_of_the_four_scenarios() -> None:
    found: set[str] = set()
    for path in LANE.glob("test_*.py"):
        body = ast.parse(path.read_text(encoding="utf-8")).body
        found |= {
            node.name
            for node in body
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and node.name.startswith("test_")
        }
    assert found == set(ALL_TESTS)


def test_the_scenarios_are_the_four_in_their_fixed_order_with_their_own_lists() -> None:
    assert [sc.name for sc in TABLE] == ["handoff", "unanswered", "staff_left", "stop"]
    assert [len(sc.expected) for sc in TABLE] == [14, 12, 6, 10]


# --- the real hooks, in a subprocess pytest on stand-in tests ----------------------------------

START_FAIL = verdict.render(verdict.build_document((), {}, {}, session_passed=False))


def _stand_in_source(test: str, mode: str) -> str:
    """One stand-in test with the real name. 'pass' records every expected check (AH-04 through
    the real Ledger); 'false:<check>' records one check False; 'teardown' passes, then raises in
    its teardown."""
    header = "import pytest\nfrom lane.test_ah04_lane import Ledger, REQUIRED_CHECKS\n"
    if test == verdict.AH04_TEST:
        return header + (
            f"def {test}(lane_record):\n"
            "    ledger = Ledger()\n"
            "    for check in (*REQUIRED_CHECKS, 'call_log.end_replay'):\n"
            "        ledger.check(check, True, 'x', 'y')\n"
            "    lane_record(ledger.document)\n"
        )
    results = dict.fromkeys(BY_TEST[test].expected, True)
    if mode.startswith("false:"):
        results[mode.split(":", 1)[1]] = False
    fixture = ""
    params = "lane_record"
    if mode == "teardown":
        fixture = "@pytest.fixture\ndef boom():\n    yield\n    raise RuntimeError('boom')\n\n\n"
        params += ", boom"
    return header + "\n\n" + fixture + f"def {test}({params}):\n    lane_record({results!r})\n"


PROBE = """import os
from pathlib import Path


def test_probe_reads_the_verdict_file_mid_session() -> None:
    text = Path(os.environ["ACC_LANE_VERDICT_PATH"]).read_text(encoding="utf-8")
    Path({seen!r}).write_text(text, encoding="utf-8")
"""


def _run_lane(
    root: Path,
    modes: dict[str, str],
    dest: Path,
    *,
    order: list[str] | None = None,
    probe: str | None = None,
    options: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Writes one stand-in file per test (a 'missing' test writes none), then runs pytest with the
    real lane conftest. The verdict goes to ``dest``; ``order`` is the run order of the files."""
    names = list(modes)
    for index, test in enumerate(names):
        if modes[test] != "missing":
            (root / f"test_stand_{index}.py").write_text(
                _stand_in_source(test, modes[test]), encoding="utf-8"
            )
    files = [f"test_stand_{names.index(test)}.py" for test in order or names]
    files = [f for f in files if (root / f).exists()]
    if probe is not None:
        (root / "test_probe.py").write_text(probe, encoding="utf-8")
        files.insert(0, "test_probe.py")
    ini = root / "pytest.ini"
    ini.write_text("[pytest]\n", encoding="utf-8")
    env = {k: val for k, val in os.environ.items() if not k.startswith("ACC_LANE_")}
    env["PYTHONPATH"] = os.pathsep.join([str(AGENT / "src"), str(AGENT)])
    env["ACC_LANE_VERDICT_PATH"] = str(dest)
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "lane.conftest",
        "-p",
        "no:cacheprovider",
        "-c",
        str(ini),
        "--rootdir",
        str(root),
        "-q",
        *(options or []),
        *files,
    ]
    # The interpreter running this suite, a fixed argv and no shell.
    return subprocess.run(  # noqa: S603
        command, cwd=root, env=env, capture_output=True, text=True, timeout=600, check=False
    )


def test_the_real_hooks_pass_all_five_tests_and_give_the_same_bytes_in_either_run_order(
    tmp_path: Path,
) -> None:
    modes = dict.fromkeys(ALL_TESTS, "pass")
    results = {}
    for name in ("forward", "backward"):
        root = tmp_path / name
        root.mkdir()
        order = list(modes) if name == "forward" else list(reversed(modes))
        results[name] = _run_lane(root, modes, root / "v.json", order=order)
        assert results[name].returncode == 0, results[name].stdout + results[name].stderr
    forward = (tmp_path / "forward" / "v.json").read_bytes()
    assert forward == (tmp_path / "backward" / "v.json").read_bytes()
    doc = json.loads(forward)
    assert doc["verdict"] == "PASS"
    assert doc["first_failure"] is None
    assert len(doc["checks"]) == len(AH04_IDS) + len(TABLE)


def test_the_real_hooks_replace_a_stale_pass_at_start_and_name_each_failure_in_order(
    tmp_path: Path,
) -> None:
    dest = tmp_path / "v.json"
    dest.write_text(verdict.render(_build(*_passing())), encoding="utf-8")  # an earlier PASS
    seen = tmp_path / "seen.json"
    modes = dict.fromkeys(ALL_TESTS, "pass")
    modes[BY_NAME["unanswered"].test] = "missing"
    modes[BY_NAME["staff_left"].test] = "false:staff_left.status_cleared"
    modes[BY_NAME["stop"].test] = "teardown"
    result = _run_lane(tmp_path, modes, dest, probe=PROBE.format(seen=str(seen)))
    assert result.returncode == 1, result.stdout + result.stderr
    assert seen.read_text(encoding="utf-8") == START_FAIL
    doc = json.loads(dest.read_text(encoding="utf-8"))
    assert doc["verdict"] == "FAIL"
    # unanswered is missing and comes before staff_left and stop in the fixed order.
    assert doc["first_failure"] == "unanswered.not_run"
    assert _line(doc, "handoff")["ok"] is True
    assert _line(doc, "unanswered")["ok"] is False
    assert _line(doc, "staff_left") == {
        "id": "staff_left.passed_5_of_6",
        "ok": False,
        "expected": "6",
        "observed": "5",
    }
    assert _line(doc, "stop")["ok"] is False
    assert all(c["ok"] for c in doc["checks"] if c["id"] in AH04_IDS)


def test_a_deselected_test_is_not_run_and_fails_the_verdict(tmp_path: Path) -> None:
    dest = tmp_path / "v.json"
    modes = dict.fromkeys(ALL_TESTS, "pass")
    result = _run_lane(tmp_path, modes, dest, options=["-k", "not stop"])
    assert result.returncode == 0, result.stdout + result.stderr
    doc = json.loads(dest.read_text(encoding="utf-8"))
    assert doc["verdict"] == "FAIL"
    assert doc["first_failure"] == "stop.not_run"
    assert _line(doc, "stop")["observed"] == "0"


def test_a_failure_outside_the_five_tests_fails_the_verdict(tmp_path: Path) -> None:
    dest = tmp_path / "v.json"
    extra = "def test_another() -> None:\n    raise AssertionError('synthetic')\n"
    result = _run_lane(tmp_path, dict.fromkeys(ALL_TESTS, "pass"), dest, probe=extra)
    assert result.returncode == 1, result.stdout + result.stderr
    doc = json.loads(dest.read_text(encoding="utf-8"))
    assert doc["verdict"] == "FAIL"
    assert doc["first_failure"] == "lane.session_failed"
