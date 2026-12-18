"""Azure Haven KB load rollback: restores what the loader's report recorded (in-memory backend).

Offline. No Frappe, no network, no credentials. The loader runs first (on a colon-free copy of the
dataset, see ``test_azure_haven_kb.py``), then the rollback is planned and applied on the same site.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from azure_haven_kb import kb, load_kb, rollback_kb

CLINIC_PUBLISHED = ("Clinic: Hours and Location", "Clinic: Appointment Policy")


@pytest.fixture(scope="module")
def data() -> dict[str, Any]:
    return kb.load_dataset()


def _colonless(data: dict[str, Any]) -> dict[str, Any]:
    changed = copy.deepcopy(data)
    for article in changed["articles"]:
        article["title"] = article["title"].replace(":", " -")
    return changed


def _loaded(data: dict[str, Any]) -> tuple[load_kb.MemoryBackend, dict[str, Any]]:
    backend = load_kb.MemoryBackend()
    report = load_kb.run_load(backend, _colonless(data), dry_run=False)
    assert not report.get("failed"), report["errors"]
    return backend, report


def test_dry_run_plans_the_restore_and_writes_nothing(data: dict[str, Any]) -> None:
    backend, report = _loaded(data)
    before = copy.deepcopy(backend.articles)
    writes = backend.writes
    plan = rollback_kb.run_rollback(backend, report, dry_run=True)
    assert not plan.get("failed"), plan["errors"]
    assert plan["mode"] == "dry-run"
    assert backend.writes == writes
    assert backend.articles == before
    assert {r["name"] for r in plan["restored_status"]} == set(CLINIC_PUBLISHED)
    assert len(plan["created_to_draft"]) == 66
    assert sorted(a["name"] for a in plan["approval_restored"]) == sorted(CLINIC_PUBLISHED)


def test_apply_puts_the_clinic_articles_back_published_and_approved(data: dict[str, Any]) -> None:
    backend, report = _loaded(data)
    result = rollback_kb.run_rollback(backend, report, dry_run=False)
    assert not result.get("failed"), result["errors"]
    for name in CLINIC_PUBLISHED:
        row = backend.articles[name]
        assert row["status"] == "Published"
        assert backend.approval_current(row)
        assert row["approved_by"] == "Administrator"
    assert backend.ai_visible() == sorted(CLINIC_PUBLISHED)
    assert result["verification"]["ai_visible"] == sorted(CLINIC_PUBLISHED)


def test_apply_moves_the_loaded_articles_to_draft_and_deletes_nothing(data: dict[str, Any]) -> None:
    backend, report = _loaded(data)
    names_before = set(backend.articles)
    result = rollback_kb.run_rollback(backend, report, dry_run=False)
    assert set(backend.articles) == names_before
    azure = [n for n in backend.articles if n.startswith("AH-KB-")]
    assert len(azure) == 66
    assert all(backend.articles[n]["status"] == "Draft" for n in azure)
    assert len(result["created_to_draft"]) == 66


def test_second_apply_changes_nothing(data: dict[str, Any]) -> None:
    backend, report = _loaded(data)
    rollback_kb.run_rollback(backend, report, dry_run=False)
    writes = backend.writes
    again = rollback_kb.run_rollback(backend, report, dry_run=False)
    assert not again.get("failed"), again["errors"]
    assert backend.writes == writes
    assert again["restored_status"] == []
    assert again["created_to_draft"] == []
    assert again["approval_restored"] == []
    assert sorted(again["approval_already_current"]) == sorted(CLINIC_PUBLISHED)


def test_an_article_changed_since_the_load_is_left_alone(data: dict[str, Any]) -> None:
    backend, report = _loaded(data)
    backend.articles["Clinic: Appointment Policy"]["status"] = "Archived"
    result = rollback_kb.run_rollback(backend, report, dry_run=False)
    assert [s["name"] for s in result["skipped_changed"]] == ["Clinic: Appointment Policy"]
    assert backend.articles["Clinic: Appointment Policy"]["status"] == "Archived"
    assert backend.articles["Clinic: Hours and Location"]["status"] == "Published"


def test_the_principal_is_named_in_the_report(data: dict[str, Any]) -> None:
    backend, report = _loaded(data)
    result = rollback_kb.run_rollback(backend, report, dry_run=True)
    assert result["principal"] == "Administrator"
    assert result["source_report"] == report["run_id"]


def test_a_report_read_back_from_json_gives_the_same_plan(data: dict[str, Any]) -> None:
    backend, report = _loaded(data)
    stored = json.loads(json.dumps(report, ensure_ascii=False))
    plan = rollback_kb.run_rollback(backend, stored, dry_run=True)
    assert {r["name"] for r in plan["restored_status"]} == set(CLINIC_PUBLISHED)


def test_a_title_or_content_change_is_reported_not_reverted(data: dict[str, Any]) -> None:
    backend = load_kb.MemoryBackend(seed_legacy=False)
    backend.articles["AH-KB-001"] = {
        "name": "AH-KB-001",
        "title": "Old title",
        "content": "<p>old</p>",
        "status": "Draft",
        "category": None,
        "approved_hash": None,
        "approved_by": None,
        "approved_on": None,
    }
    report = load_kb.run_load(backend, _colonless(data), dry_run=False)
    updated = {u["name"]: u for u in report["articles"]["updated"]}
    assert updated["AH-KB-001"]["previous_status"] == "Draft"
    result = rollback_kb.run_rollback(backend, report, dry_run=False)
    assert backend.articles["AH-KB-001"]["status"] == "Draft"
    assert backend.articles["AH-KB-001"]["title"] != "Old title"
    warnings = " ".join(result["warnings"])
    assert "NOT reverted" in warnings
    assert "AH-KB-001" in warnings


def test_a_dry_run_load_report_is_refused(data: dict[str, Any]) -> None:
    backend = load_kb.MemoryBackend()
    report = load_kb.run_load(backend, _colonless(data), dry_run=True)
    with pytest.raises(load_kb.LoaderError, match="not an applied load"):
        rollback_kb.run_rollback(backend, report, dry_run=False)
    assert backend.writes == 0


def test_a_non_load_report_is_refused() -> None:
    with pytest.raises(load_kb.LoaderError, match="not a KB load report"):
        rollback_kb.check_source_report({"kind": "rollback", "mode": "apply"})


def test_a_failed_load_report_is_refused() -> None:
    source = {"kind": "load", "mode": "apply", "failed": True, "unpublished": [], "articles": {}}
    with pytest.raises(load_kb.LoaderError, match="failed part-way"):
        rollback_kb.check_source_report(source)


def test_the_rollback_module_has_no_delete_call() -> None:
    text = Path(rollback_kb.__file__).read_text(encoding="utf-8")
    assert ".delete(" not in text
    assert "delete_doc" not in text
    assert "delete_" not in text


def test_run_needs_a_report() -> None:
    with pytest.raises(load_kb.LoaderError, match="--report is required"):
        rollback_kb.run(report="")


def test_cli_apply_and_dry_run_are_exclusive() -> None:
    code = rollback_kb.main(["--site", "example", "--report", "load.json", "--apply", "--dry-run"])
    assert code == 2


def test_cli_needs_a_site_and_a_report() -> None:
    with pytest.raises(SystemExit):
        rollback_kb.main(["--site", "example"])
