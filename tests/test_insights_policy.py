"""Root-suite checks of owner decisions 3 and 4 (2026-12-10) for Insights; no bench needed.

* Decision 3: ordinary dashboard users get no Insights data download. Setting 6 of
  ``insights_security`` (``Insights Settings.allow_download`` must be off) and the shipped
  specification (every dashboard ``downloads: none``, no chart may change it).
* Decision 4: an Insights role gives no AI-assistant or Flow access. Setting 7 of
  ``insights_security`` (no AI access role on an Insights role, no Insights grant on an AI or
  protected DocType) and the shipped specification (every dashboard ``ai_assistant: off``).

Both modules are loaded by path, so the app package (which needs Frappe) is not imported.
"""

from __future__ import annotations

import copy
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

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
specs = _load("insights_specs", "insights_specs.py")

PROTECTED = frozenset({"AI Session", "AI Operation", "HD Ticket", "Appointment"})


def _snap(**kwargs) -> sec.Snapshot:
    return sec.Snapshot(protected_tables=PROTECTED, **kwargs)


def _base() -> dict:
    return copy.deepcopy(specs.load())


# Decision 3: setting 6 (download)


def test_compliant_snapshot_has_no_download_or_ai_violation() -> None:
    assert sec.violations(_snap()) == []


def test_setting_6_refuses_download_left_on() -> None:
    found = sec.violations(_snap(allow_download=True))
    assert len(found) == 1
    assert found[0].startswith("Setting 6")


def test_download_off_is_the_compliant_default() -> None:
    assert _snap().allow_download is False


def test_every_dashboard_ships_downloads_none() -> None:
    for dash in specs.load()["dashboards"]:
        assert dash["downloads"] == "none", dash["name"]


def test_dashboard_with_downloads_enabled_is_refused() -> None:
    spec = _base()
    spec["dashboards"][0]["downloads"] = "csv"
    assert any("downloads must be 'none'" in m for m in specs.validate(spec))


def test_dashboard_without_downloads_field_is_refused() -> None:
    spec = _base()
    del spec["dashboards"][1]["downloads"]
    assert any("downloads must be 'none'" in m for m in specs.validate(spec))


def test_chart_cannot_switch_downloads_on() -> None:
    spec = _base()
    spec["dashboards"][0]["charts"][0]["downloads"] = "csv"
    assert any("cannot change downloads" in m for m in specs.validate(spec))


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


def test_every_dashboard_ships_ai_assistant_off() -> None:
    for dash in specs.load()["dashboards"]:
        assert dash["ai_assistant"] == "off", dash["name"]


def test_dashboard_with_ai_assistant_on_is_refused() -> None:
    spec = _base()
    spec["dashboards"][2]["ai_assistant"] = "on"
    assert any("ai_assistant must be 'off'" in m for m in specs.validate(spec))


def test_chart_cannot_switch_ai_assistant_on() -> None:
    spec = _base()
    spec["dashboards"][0]["charts"][0]["ai_assistant"] = "on"
    assert any("cannot change ai_assistant" in m for m in specs.validate(spec))
