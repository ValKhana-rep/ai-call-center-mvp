"""Root-suite checks of owner decisions 3 and 4 (2026-12-10) for Insights; no bench needed.

* Decision 3: ordinary Insights users get no data download. Setting 6 of ``insights_security``
  (``Insights Settings.allow_download`` must be off; ``assert_compliant`` writes 0 on each migrate).
* Decision 4: an Insights role gives no AI-assistant or Flow access. Setting 7 of
  ``insights_security`` (no AI access role on an Insights role, no Insights grant on an AI or
  protected DocType).

Dashboards are deferred until the owner approves the MIS/DSS requirements, so nothing here depends
on a dashboard definition. ``insights_security`` is loaded by path, so the app package (which needs
Frappe) is not imported.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

REPO = Path(__file__).resolve().parents[1]
APP = REPO / "apps" / "ai_call_center" / "ai_call_center"


def _load(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, APP / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sec = _load("insights_security", "insights_security.py")

PROTECTED = frozenset({"AI Session", "AI Operation", "HD Ticket", "Appointment"})


def _snap(**kwargs: Any) -> Any:
    return sec.Snapshot(protected_tables=PROTECTED, **kwargs)


# Decision 3: setting 6 (download)


def test_compliant_snapshot_has_no_download_or_ai_violation() -> None:
    assert sec.violations(_snap()) == []


def test_setting_6_refuses_download_left_on() -> None:
    found = sec.violations(_snap(allow_download=True))
    assert len(found) == 1
    assert found[0].startswith("Setting 6")


def test_download_off_is_the_compliant_default() -> None:
    assert _snap().allow_download is False


# Decision 4: setting 7 (AI and Flow)


def test_ai_access_roles_are_never_insights_roles() -> None:
    for role in sec.INSIGHTS_ROLES:
        assert not sec.is_ai_access_role(role), role


def test_flow_and_ai_roles_are_ai_access_roles() -> None:
    for role in ("ACC Flow Pilot", "Flow User", "AI Trusted Runtime", "MCP Client"):
        assert sec.is_ai_access_role(role), role
    for role in ("System Manager", "Insights User", "Insights Admin", "Agent"):
        assert not sec.is_ai_access_role(role), role


def test_setting_7_refuses_an_insights_grant_on_an_ai_or_protected_doctype() -> None:
    for doctype in ("AI Session", "AI Operation", "HD Ticket", "Appointment"):
        found = sec.violations(_snap(insights_grants=(doctype,)))
        assert len(found) == 1, doctype
        assert found[0].startswith("Setting 7"), doctype


def test_setting_7_allows_an_insights_grant_on_insights_doctypes_only() -> None:
    grants = (
        "Insights Query v3",
        "Insights Chart v3",
        "Insights Dashboard v3",
        "Insights Workbook",
    )
    assert sec.violations(_snap(insights_grants=grants)) == []


# Final OMEN rehearsal F-1: the migrate after `install-app insights` on a site that already has
# ai_call_center. `assert_compliant` is run here over a stand-in `frappe` (the same fake as the
# bench test), so the order of the writes and commits is checked without a bench.


class _Boom(Exception):
    pass


class _FakeSite:
    def __init__(self, tables: list[Any], *, delete_works: bool = True) -> None:
        self.tables = tables
        self.delete_works = delete_works
        self.allow_download = True
        self.committed_download = True
        self.events: list[tuple[Any, ...]] = []

    def set_single_value(self, doctype: str, field: str, value: int) -> None:
        self.events.append(("set", doctype, field, value))
        self.allow_download = bool(value)

    def commit(self) -> None:
        self.events.append(("commit",))
        self.committed_download = self.allow_download

    def delete(self, doctype: str, filters: dict[str, Any]) -> None:
        names = set(filters["name"][1])
        self.events.append(("delete", doctype, tuple(sorted(names))))
        if self.delete_works:
            self.tables = [row for row in self.tables if row.name not in names]

    def install(self, monkeypatch: Any) -> None:
        import types

        def throw(message: str, exc: type = _Boom) -> None:
            raise exc(message)

        logger = types.SimpleNamespace(info=lambda *args, **kwargs: None)
        fake = types.SimpleNamespace(
            ValidationError=ValueError,
            PermissionError=PermissionError,
            throw=throw,
            logger=lambda name: logger,
            db=types.SimpleNamespace(
                set_single_value=self.set_single_value, commit=self.commit, delete=self.delete
            ),
        )
        monkeypatch.setitem(sys.modules, "frappe", fake)
        monkeypatch.setattr(sec, "insights_installed", lambda: True)
        monkeypatch.setattr(
            sec,
            "read_snapshot",
            lambda: _snap(tables=tuple(self.tables), allow_download=self.allow_download),
        )


def test_hub_order_the_action_log_listing_is_removed_after_download_is_committed(
    monkeypatch: Any,
) -> None:
    site = _FakeSite(
        [
            sec.TableRow("caf7403814", "tabAI Action Log", False),
            sec.TableRow("s2", "tabAI Session", False),
            sec.TableRow("s3", "tabItem", False),
        ]
    )
    site.install(monkeypatch)
    sec.assert_compliant()  # does not raise
    assert [row.name for row in site.tables] == ["s2", "s3"]
    assert site.allow_download is False and site.committed_download is False
    assert site.events == [
        ("set", "Insights Settings", "allow_download", 0),
        ("commit",),
        ("delete", "Insights Table v3", ("caf7403814",)),
        ("commit",),
    ]


def test_a_stored_action_log_copy_fails_closed_with_download_committed_off(
    monkeypatch: Any,
) -> None:
    site = _FakeSite([sec.TableRow("caf7403814", "tabAI Action Log", True)])
    site.install(monkeypatch)
    try:
        sec.assert_compliant()
    except ValueError as error:
        assert "Setting 2" in str(error) and "Setting 1" in str(error)
    else:
        raise AssertionError("a stored AI Action Log copy must fail the migrate")
    assert [row.name for row in site.tables] == ["caf7403814"]
    assert site.committed_download is False
    assert all(event[0] != "delete" for event in site.events)


def test_a_remediation_that_cannot_remove_the_listing_fails_closed(monkeypatch: Any) -> None:
    site = _FakeSite([sec.TableRow("caf7403814", "tabAI Action Log", False)], delete_works=False)
    site.install(monkeypatch)
    try:
        sec.assert_compliant()
    except ValueError as error:
        assert "Setting 2: Insights table caf7403814 reads AI Action Log" in str(error)
    else:
        raise AssertionError("a listing that could not be removed must fail the migrate")
    assert site.committed_download is False


def test_removable_action_log_tables_lists_only_unstored_action_log_rows() -> None:
    snapshot = _snap(
        tables=(
            sec.TableRow("a", "tabAI Action Log", False),
            sec.TableRow("b", "AI Action Log", False),
            sec.TableRow("c", "tabAI Action Log", True),
            sec.TableRow("d", "tabAI Session", False),
        )
    )
    assert sec.removable_action_log_tables(snapshot) == ("a", "b")


def test_a_document_write_of_an_action_log_table_row_is_refused(monkeypatch: Any) -> None:
    import types

    def throw(message: str, exc: type = _Boom) -> None:
        raise exc(message)

    monkeypatch.setitem(
        sys.modules, "frappe", types.SimpleNamespace(PermissionError=PermissionError, throw=throw)
    )
    for table in ("tabAI Action Log", "AI Action Log"):
        try:
            sec.refuse_action_log_table(types.SimpleNamespace(table=table), "validate")
        except PermissionError:
            continue
        raise AssertionError(table)
    for other in ("tabItem", "tabAI Session", "", None):
        sec.refuse_action_log_table(types.SimpleNamespace(table=other), "validate")
