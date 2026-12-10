"""Root-suite checks of the shipped Insights dashboard specification (no bench needed).

``apps/ai_call_center/ai_call_center/insights_specs.py`` is loaded by path, so this test does not
import the app package (which needs Frappe). The Frappe suite checks the same file against the
protected DocType list (``apps/ai_call_center/ai_call_center/tests/test_insights_security.py``).
"""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO / "apps" / "ai_call_center" / "ai_call_center" / "insights_specs.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("insights_specs", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


specs = _load()


def _base() -> dict:
    return copy.deepcopy(specs.load())


def _chart(spec: dict, cid: str) -> dict:
    for dash in spec["dashboards"]:
        for chart in dash["charts"]:
            if chart["id"] == cid:
                return chart
    raise KeyError(cid)


def test_shipped_specification_validates() -> None:
    assert specs.validate(specs.load()) == []


def test_shipped_specification_ships_the_three_priority_dashboards_first() -> None:
    dashboards = {d["name"]: d for d in specs.load()["dashboards"]}
    for name, priority in (
        ("AI Call Center Executive", 1),
        ("AI Call Center Helpdesk", 2),
        ("AI Call Center Decision Support", 3),
    ):
        assert dashboards[name]["priority"] == priority


def test_ai_action_log_is_never_a_source() -> None:
    assert "AI Action Log" not in specs.SOURCE_FIELDS
    spec = _base()
    _chart(spec, "exec-sessions-started")["source"] = "AI Action Log"
    assert any("not an allowed source" in m for m in specs.validate(spec))


def test_public_or_everyone_dashboard_is_refused() -> None:
    for level in ("Public", "Everyone"):
        spec = _base()
        spec["dashboards"][0]["visibility"] = level
        assert any("visibility must be 'Roles'" in m for m in specs.validate(spec))


def test_run_as_owner_is_refused_on_dashboard_and_chart() -> None:
    spec = _base()
    spec["dashboards"][0]["run_as_owner"] = True
    assert any("run_as_owner must be false" in m for m in specs.validate(spec))
    spec = _base()
    _chart(spec, "exec-sessions-started")["run_as_owner"] = True
    assert any("run_as_owner must be false" in m for m in specs.validate(spec))


def test_ai_session_chart_is_refused_for_the_operations_manager() -> None:
    spec = _base()
    _chart(spec, "exec-sessions-started")["roles"] = ["System Manager", "AI Operations Manager"]
    assert any("readable by ['System Manager'] only" in m for m in specs.validate(spec))


def test_token_and_identity_fields_are_refused() -> None:
    spec = _base()
    _chart(spec, "exec-sessions-started")["fields"] = ["name", "token_hash"]
    assert any("'token_hash' is not allowlisted" in m for m in specs.validate(spec))
    spec = _base()
    _chart(spec, "exec-bookings-committed")["fields"] = ["kind", "status", "principal_id"]
    assert any("'principal_id' is not allowlisted" in m for m in specs.validate(spec))


def test_a_chart_that_waits_on_data_is_not_shipped() -> None:
    spec = _base()
    _chart(spec, "exec-sessions-started")["status"] = "waits_I4"
    assert any("only status 'available' ships" in m for m in specs.validate(spec))


def test_native_sql_and_scripts_cannot_be_shipped() -> None:
    for key in ("native_sql", "script"):
        spec = _base()
        _chart(spec, "exec-sessions-started")[key] = True
        assert any("admin-only" in m for m in specs.validate(spec)), key


def test_unknown_source_field_and_filter_are_refused() -> None:
    spec = _base()
    _chart(spec, "exec-open-ticket-backlog")["fields"] = ["status_category", "description"]
    assert any("'description' is not allowlisted" in m for m in specs.validate(spec))
    spec = _base()
    _chart(spec, "exec-open-ticket-backlog")["filters"] = [{"field": "owner_email", "op": "="}]
    assert any("filter field 'owner_email'" in m for m in specs.validate(spec))


def test_duplicate_chart_ids_and_bad_grain_or_group_by_are_refused() -> None:
    spec = _base()
    spec["dashboards"][1]["charts"][0]["id"] = "exec-sessions-started"
    assert any("duplicate chart id" in m for m in specs.validate(spec))
    spec = _base()
    _chart(spec, "dss-bookings-per-week")["grain"] = "month"
    assert any("grain must be one of" in m for m in specs.validate(spec))
    spec = _base()
    _chart(spec, "hd-open-backlog-by-category")["group_by"] = "customer_name"
    assert any("group_by 'customer_name' is not allowlisted" in m for m in specs.validate(spec))


def test_dashboard_role_outside_management_roles_is_refused() -> None:
    spec = _base()
    spec["dashboards"][0]["roles"] = ["Guest"]
    assert any("roles must be a non-empty subset" in m for m in specs.validate(spec))


def test_load_rejects_non_json_and_non_object(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        specs.load(broken)
    listed = tmp_path / "list.json"
    listed.write_text(json.dumps([1, 2]), encoding="utf-8")
    with pytest.raises(ValueError):
        specs.load(listed)
