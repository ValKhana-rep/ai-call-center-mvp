"""Tests for the residue listing in scripts/ci_frappe_site_checks.py (``frappe`` is stubbed)."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ci_frappe_site_checks.py"
FORBIDDEN = ("details", "reason", "allowed_diff", "email", "phone", "message", "payload", "body")


class FakeFrappe(ModuleType):
    """Records get_all calls and returns canned rows."""

    def __init__(self) -> None:
        super().__init__("frappe")
        self.calls: list[dict[str, Any]] = []
        self.rows: list[dict[str, Any]] = []
        self.sql_calls: list[tuple[str, Any]] = []
        self.sql_rows: list[Any] = []
        self.queued: list[bytes] = []
        self.fail_doctypes: set[str] = set()
        self.db = SimpleNamespace(sql=self._sql)
        self.cache = SimpleNamespace(lrange=lambda *_a: self.queued)

    def _sql(self, query: str, params: Any = None, **_kwargs: Any) -> list[Any]:
        self.sql_calls.append((query, params))
        return self.sql_rows

    def get_all(self, doctype: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append({"doctype": doctype, **kwargs})
        if doctype in self.fail_doctypes:
            raise RuntimeError("synthetic failure")
        return self.rows[: kwargs["limit_page_length"]]


def _load(monkeypatch: pytest.MonkeyPatch) -> tuple[ModuleType, FakeFrappe]:
    fake = FakeFrappe()
    utils = ModuleType("frappe.utils")
    utils.getdate = lambda value: value  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "frappe", fake)
    monkeypatch.setitem(sys.modules, "frappe.utils", utils)
    spec = importlib.util.spec_from_file_location("ci_frappe_site_checks", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, fake


def test_action_log_lists_only_allow_listed_fields(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    fake.rows = [
        {
            "name": f"AIAL-{i}",
            "creation": "2026-01-01 00:00:00",
            "actor": "synthetic@example.test",
            "action": "read",
            "target_doctype": "HD Ticket",
            "target_name": "1",
            "correlation_id": "corr-1",
            "outcome": "success",
            "details": "SECRET-DETAIL",
        }
        for i in range(40)
    ]
    module.print_residue_offenders({"AI Action Log (any)": 40, "test Notes": 0})
    out = capsys.readouterr().out
    assert "count=40, listing 25 (cap 25)" in out
    assert out.count("  [AI Action Log (any)]") == 25
    assert "SECRET-DETAIL" not in out
    assert len(fake.calls) == 1
    assert fake.calls[0]["fields"] == list(module.ACTION_LOG_FIELDS)
    assert fake.calls[0]["limit_page_length"] == 25
    assert not set(FORBIDDEN) & set(fake.calls[0]["fields"])


def test_other_categories_select_name_and_creation_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    fake.rows = [{"name": "n1", "creation": "c1"}]
    fake.sql_rows = [{"name": "APMT-BOOK03 1"}]
    residue = dict.fromkeys(module.residue_offender_queries(), 1)
    module.print_residue_offenders(residue)
    out = capsys.readouterr().out
    assert "[test Contacts]" in out
    assert "[BOOK03 naming counters" in out  # listed through raw SQL, not get_all
    assert all(call["doctype"] != "Series" for call in fake.calls)
    for call in fake.calls:
        if call["doctype"] == "AI Action Log":
            continue
        assert call["fields"] in (["name", "creation"], ["name"])


def test_zero_residue_prints_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    module.print_residue_offenders({"AI Action Log (any)": 0})
    assert capsys.readouterr().out == ""
    assert fake.calls == []


SENSITIVE = (
    "patient.name@example.org",
    "someone.else@example.test",
    "AI-SESSION-secret-id-123",
    "corr-secret-7f3a",
    "user-secret@example.test",
)


def test_action_log_identifiers_are_opaque_labels(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    fake.rows = [
        {
            "name": "AIAL-1",
            "creation": "2026-01-01 00:00:00",
            "actor": SENSITIVE[0],
            "action": "verification.invalidate",
            "target_doctype": "AI Session",
            "target_name": SENSITIVE[2],
            "correlation_id": SENSITIVE[3],
            "outcome": "success",
        },
        {
            "name": "AIAL-2",
            "creation": "2026-01-01 00:00:01",
            "actor": SENSITIVE[1],
            "action": "read",
            "target_doctype": "AI Session",
            "target_name": SENSITIVE[2],
            "correlation_id": None,
            "outcome": "success",
        },
        {
            "name": "AIAL-3",
            "creation": "2026-01-01 00:00:02",
            "actor": "Administrator",
            "action": "read",
            "target_doctype": "HD Ticket",
            "target_name": "7",
            "correlation_id": SENSITIVE[3],
            "outcome": "denied",
        },
        {"name": "AIAL-4", "creation": "c", "actor": "Guest", "target_name": None},
    ]
    module.print_residue_offenders({"AI Action Log (any)": 4})
    out = capsys.readouterr().out
    for value in SENSITIVE:
        assert value not in out
    assert "actor='actor#1'" in out
    assert "actor='actor#2'" in out
    assert "actor='Administrator'" in out
    assert "actor='Guest'" in out
    # first-seen numbering, and the same value keeps its label
    assert out.count("target_name='target_name#1'") == 2
    assert "target_name='target_name#2'" in out  # the HD Ticket target "7"
    assert out.count("correlation_id='correlation_id#1'") == 2
    assert "correlation_id=None" in out
    assert "action='verification.invalidate'" in out
    assert "target_doctype='AI Session'" in out
    assert "outcome='denied'" in out


def test_user_and_contact_names_are_opaque_labels(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    fake.rows = [{"name": SENSITIVE[4], "creation": "c1"}]
    module.print_residue_offenders({"test Users": 1, "test Contacts": 1})
    out = capsys.readouterr().out
    assert SENSITIVE[4] not in out
    assert "name='name#1'" in out


def test_one_failing_category_does_not_suppress_the_others(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    fake.rows = [{"name": "n1", "creation": "c1"}]
    fake.fail_doctypes = {"Note"}
    module.print_residue_offenders({"test Notes": 1, "test HD Teams": 1})
    out = capsys.readouterr().out
    assert "test Notes: count=1, listing failed: RuntimeError" in out
    assert "synthetic failure" not in out
    assert "[test HD Teams]" in out


def test_error_log_diagnostics_print_no_message_text_or_raw_entries(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, fake = _load(monkeypatch)
    traceback = (
        'Traceback (most recent call last):\n  File "x.py", line 1, in f\n'
        f"pymysql.err.OperationalError: (1020, 'Record changed for {SENSITIVE[0]}')\n"
    )
    fake.sql_rows = [
        ("2026-01-01 00:00:00", "ai_call_center.api.book", traceback),
        ("2026-01-01 00:00:01", "m2", f"free text mentioning {SENSITIVE[1]}"),
    ]
    fake.queued = [
        f'{{"error": "{SENSITIVE[1]}", "name": "{SENSITIVE[2]}"}}'.encode(),
        SENSITIVE[3].encode(),
        b'["list"]',
    ]
    module.print_error_log_offenders()
    out = capsys.readouterr().out
    for value in SENSITIVE:
        assert value not in out
    assert "Record changed" not in out
    assert "free text" not in out
    assert "method='ai_call_center.api.book' exception=pymysql.err.OperationalError" in out
    assert "method='m2' exception=unknown" in out
    assert "3 entr(y/ies) still queued in Redis" in out
    assert "'json-object': 1" in out
    assert "'non-json': 1" in out
    assert "'json-other': 1" in out
    assert "content not shown" in out
