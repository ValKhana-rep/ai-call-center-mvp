"""Tests for the residue listing in scripts/ci_frappe_site_checks.py (``frappe`` is stubbed)."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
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

    def get_all(self, doctype: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append({"doctype": doctype, **kwargs})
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
    residue = dict.fromkeys(module.residue_offender_queries(), 1)
    module.print_residue_offenders(residue)
    out = capsys.readouterr().out
    assert "[test Contacts]" in out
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
