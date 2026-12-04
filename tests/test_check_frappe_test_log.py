"""Tests for scripts/check_frappe_test_log.py (loaded by path; it is a standalone script)."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_frappe_test_log.py"
# Trimmed verbatim excerpt of /tmp/frappe-tests-1.log from CI run 46617655860 (frappe-tests job):
# the tee'd file has no timestamps; the per-test lines keep their ANSI colour codes; 14 of the
# 18 per-test lines are removed. Runs 46572884180 (main) and both re-runs have the same shape.
REAL_LOG = Path(__file__).resolve().parent / "fixtures" / "frappe_run_tests_46617655860.log"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_frappe_test_log", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cftl = _load()
SEP = "-" * 70
OK_LOG = f"....\n{SEP}\nRan 17 tests in 12.345s\n\nOK\n"


def _block(n: int, result: str = "OK") -> str:
    return f"\n{SEP}\nRan {n} test{'s' if n != 1 else ''} in 1.0s\n\n{result}\n"


def test_ok_log_passes() -> None:
    assert cftl.check(OK_LOG, 17) == (17, None)


def test_real_bench_log_shape_passes() -> None:
    log = REAL_LOG.read_text(encoding="utf-8")
    assert "\x1b[32m" in log  # the fixture keeps the real ANSI codes
    assert cftl.check(log, 18) == (18, None)
    assert cftl.check(log, 19)[1] is not None


def test_real_bench_log_with_crlf_passes() -> None:
    log = REAL_LOG.read_text(encoding="utf-8").replace("\n", "\r\n")
    assert cftl.check(log, 18) == (18, None)


def test_reviewer_case_stray_ok_cannot_stand_in_for_a_block_result() -> None:
    # B1: block 1 OK, an unrelated stray OK, block 2 with a qualified result. Counting OK
    # lines independently accepted this as 18.
    log = _block(17) + "OK\n" + _block(1, "OK (expected failures=1)")
    _, error = cftl.check(log, 18)
    assert error is not None
    assert "orphan" in error


def test_reviewer_case_qualified_result_fails_even_without_stray_ok() -> None:
    _, error = cftl.check(_block(17) + _block(1, "OK (expected failures=1)"), 18)
    assert error is not None
    assert "bare OK" in error


def test_reviewer_case_ok_then_truncated_final_block() -> None:
    # B1: an OK line followed by a final Ran block whose result line never arrived.
    _, error = cftl.check(f"OK\n{SEP}\nRan 18 tests in 1.0s\n", 18)
    assert error is not None
    _, error = cftl.check(f"{SEP}\nRan 18 tests in 1.0s\n\n", 18)
    assert error is not None
    assert "incomplete block" in error


@pytest.mark.parametrize(
    ("log", "reason"),
    [
        (_block(10), "at least 17"),
        ("", "no 'Ran N tests' total found"),
        ("OK\n", "orphan"),
        ("FAILED (errors=1)\n", "orphan"),
        (_block(9) + _block(7), "found 16"),
        (_block(9) + _block(9, "FAILED (errors=1)"), "bare OK"),
        (_block(9) + f"{SEP}\nRan 9 tests in 1.0s\n", "incomplete block"),
        (f"{SEP}\nRan 9 tests in 1.0s\n{SEP}\nRan 9 tests in 1.0s\n\nOK\n", "bare OK"),
        (_block(17, "OK (skipped=1)"), "skipped"),
        (_block(17, "OK (skipped=1, expected failures=1)"), "skipped"),
        (_block(17, "OK (unexpected successes=1)"), "bare OK"),
        ("test_x (m.T) ... skipped 'no gitleaks'\n" + _block(17), "skipped"),
        (_block(17, "FAILED (failures=1)"), "bare OK"),
        (_block(0), "ran 0 tests"),
        (_block(17) + _block(0), "ran 0 tests"),
        ("Ran 17 tests in 1.0s\n\nOK\n", "separator"),
        (_block(17) + "\nOK\n", "orphan"),
    ],
)
def test_bad_logs_fail(log: str, reason: str) -> None:
    _, error = cftl.check(log, 17)
    assert error is not None
    assert reason in error


def test_totals_from_several_groups_are_summed() -> None:
    log = "...\n" + _block(10) + "...\n" + _block(8)
    assert cftl.check(log, 18) == (18, None)
    assert cftl.check(log, 19)[1] is not None


def test_single_test_block_is_counted() -> None:
    assert cftl.check(_block(17) + _block(1), 18) == (18, None)


@pytest.mark.parametrize("floor", [0, -1])
def test_floor_below_one_fails_closed(floor: int) -> None:
    assert cftl.check(OK_LOG, floor)[1] is not None


def test_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = tmp_path / "tests.log"
    log.write_text(OK_LOG, encoding="utf-8")
    floor = tmp_path / "floor.txt"
    floor.write_text("17\n", encoding="utf-8")
    assert cftl.main([str(log), "--min-tests-file", str(floor)]) == 0
    assert "Verified Frappe tests ran: 17" in capsys.readouterr().out
    floor.write_text("18\n", encoding="utf-8")
    assert cftl.main([str(log), "--min-tests-file", str(floor)]) == 1


@pytest.mark.parametrize("contents", [None, "", "not an integer", "0", "-1"])
def test_cli_invalid_floor_file_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], contents: str | None
) -> None:
    log = tmp_path / "tests.log"
    log.write_text(OK_LOG, encoding="utf-8")
    floor = tmp_path / "floor.txt"
    if contents is not None:
        floor.write_text(contents, encoding="utf-8")
    assert cftl.main([str(log), "--min-tests-file", str(floor)]) == 1
    assert "invalid Frappe test floor file" in capsys.readouterr().err


@pytest.mark.parametrize(
    "tail",
    [
        SEP + "\nRan 0 tests in 0.",
        SEP,
        SEP + "\nRan 18 tests in",
        SEP + "\nnot a Ran line",
        "Ran 18 tests in 0.",
    ],
)
def test_truncated_or_invalid_result_block_fails(tail: str) -> None:
    assert cftl.check(_block(18) + tail, 18)[1] is not None


@pytest.mark.parametrize(
    "tail",
    [
        "Ran \n",  # reviewer reproduction: complete 18-test block, then a truncated "Ran "
        "Ran\n",
        "Ran\t\n",
        "  Ran  \n",
        "Ran \r\n",
        "Ran",
        "\tRan 18 tests in 1.0s\n",
        "Ran 18 tests\n",
    ],
)
def test_truncated_bare_ran_line_after_complete_block_fails(tail: str) -> None:
    total, error = cftl.check(_block(18) + tail, 18)
    assert total == 18  # the complete block was counted; the trailing line still fails
    assert error is not None
    assert "malformed Ran line" in error
