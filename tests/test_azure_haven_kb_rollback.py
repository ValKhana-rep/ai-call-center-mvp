"""Azure Haven KB load rollback: restores what the loader's report recorded (in-memory backend).

Offline. No Frappe, no network, no credentials. The loader runs first (on the committed
dataset), then the rollback is planned and applied on the same site.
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


def _loaded(data: dict[str, Any]) -> tuple[load_kb.MemoryBackend, dict[str, Any]]:
    backend = load_kb.MemoryBackend()
    report = load_kb.run_load(backend, copy.deepcopy(data), dry_run=False)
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
    assert len(plan["created_to_draft"]) == 68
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
    assert len(azure) == 68
    assert all(backend.articles[n]["status"] == "Draft" for n in azure)
    assert len(result["created_to_draft"]) == 68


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
    report = load_kb.run_load(backend, copy.deepcopy(data), dry_run=False)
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
    report = load_kb.run_load(backend, copy.deepcopy(data), dry_run=True)
    with pytest.raises(load_kb.LoaderError, match="not an applied load"):
        rollback_kb.run_rollback(backend, report, dry_run=False)
    assert backend.writes == 0


def test_a_non_load_report_is_refused() -> None:
    with pytest.raises(load_kb.LoaderError, match="not a KB load report"):
        rollback_kb.check_source_report({"kind": "rollback", "mode": "apply"})


def test_a_report_without_a_journal_is_refused() -> None:
    source = {"kind": "load", "mode": "apply", "unpublished": [], "articles": {}}
    with pytest.raises(load_kb.LoaderError, match="no recovery journal"):
        rollback_kb.check_source_report(source)


def test_a_journal_entry_with_an_unknown_phase_is_refused() -> None:
    source = {"kind": "load", "mode": "apply", "journal": [{"seq": 1, "phase": "publish"}]}
    with pytest.raises(load_kb.LoaderError, match="unknown phase"):
        rollback_kb.check_source_report(source)


def test_a_complete_load_is_undone_phase_by_phase_in_reverse(data: dict[str, Any]) -> None:
    backend, report = _loaded(data)
    result = rollback_kb.run_rollback(backend, report, dry_run=True)
    assert [p["phase"] for p in result["undone_phases"]] == [
        e["phase"] for e in reversed(report["journal"])
    ]


def test_the_command_line_is_a_dry_run_by_default() -> None:
    args = rollback_kb.build_parser().parse_args(["--site", "example", "--report", "load.json"])
    assert args.apply is False


# --- the approval gate: an approval comes back only for the content it was given for ------


def test_the_load_report_records_the_prior_approval_of_each_unpublished_article(
    data: dict[str, Any],
) -> None:
    _, report = _loaded(data)
    entries = {u["name"]: u for u in report["unpublished"]}
    for name in CLINIC_PUBLISHED:
        assert entries[name]["prior_approval_matched"] is True
        assert entries[name]["prior_approved_hash"] == kb.content_hash(name, f"<p>{name}</p>")


def test_an_article_edited_after_the_load_is_not_re_approved(data: dict[str, Any]) -> None:
    backend, report = _loaded(data)
    backend.articles["Clinic: Hours and Location"]["content"] = "<p>edited after the load</p>"
    result = rollback_kb.run_rollback(backend, report, dry_run=False)
    assert not result.get("failed"), result["errors"]
    assert [c["name"] for c in result["content_changed"]] == ["Clinic: Hours and Location"]
    assert "changed since the load" in result["content_changed"][0]["reason"]
    row = backend.articles["Clinic: Hours and Location"]
    assert row["status"] == "Draft"
    assert not backend.approval_current(row)
    assert "Clinic: Hours and Location" not in backend.ai_visible()
    assert backend.articles["Clinic: Appointment Policy"]["status"] == "Published"
    assert "Clinic: Appointment Policy" in backend.ai_visible()


def test_an_approval_that_did_not_match_before_the_load_is_not_restored(
    data: dict[str, Any],
) -> None:
    backend = load_kb.MemoryBackend()
    backend.articles["Clinic: Hours and Location"]["approved_hash"] = "stale"
    report = load_kb.run_load(backend, copy.deepcopy(data), dry_run=False)
    assert not report.get("failed"), report["errors"]
    entry = next(u for u in report["unpublished"] if u["name"] == "Clinic: Hours and Location")
    assert entry["prior_approval_matched"] is False
    assert any("Clinic: Hours and Location" in w for w in report["warnings"])
    result = rollback_kb.run_rollback(backend, report, dry_run=False)
    assert [c["name"] for c in result["content_changed"]] == ["Clinic: Hours and Location"]
    assert "did not match" in result["content_changed"][0]["reason"]
    assert backend.articles["Clinic: Hours and Location"]["status"] == "Draft"
    assert "Clinic: Hours and Location" not in backend.ai_visible()


# --- the recovery journal: partial and failed loads -------------------------------------------


class ApprovalFails(load_kb.MemoryBackend):
    """Commits the categories and the publish phase, then refuses every approval."""

    def approve(self, name: str, approver: str, reason: str) -> dict[str, Any]:
        raise load_kb.LoaderError(f"approval refused for {name} (test)")


def test_the_report_is_checkpointed_after_every_phase_commit(data: dict[str, Any]) -> None:
    snapshots: list[list[dict[str, Any]]] = []
    report = load_kb.run_load(
        load_kb.MemoryBackend(),
        copy.deepcopy(data),
        dry_run=False,
        checkpoint=lambda r: snapshots.append(json.loads(json.dumps(r["journal"]))),
    )
    assert not report.get("failed"), report["errors"]
    phases = [e["phase"] for e in report["journal"]]
    assert phases == ["categories", "articles", "articles", "approvals", "unpublish"]
    assert [len(s) for s in snapshots] == [1, 2, 3, 4, 5]
    assert snapshots[-1] == json.loads(json.dumps(report["journal"]))


def test_run_writes_the_journal_file_after_the_load(tmp_path: Path) -> None:
    result = load_kb.run(apply=True, offline=True, report_dir=str(tmp_path))
    path = Path(result["report_file"])
    assert path.parent == tmp_path
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["journal"] == json.loads(json.dumps(result["journal"]))
    assert stored["report_file"] == str(path)
    assert not list(tmp_path.glob("*.tmp"))


def test_an_approval_failure_after_the_publish_phase_is_rolled_back(data: dict[str, Any]) -> None:
    backend = ApprovalFails()
    before_status = {n: r["status"] for n, r in backend.articles.items()}
    report = load_kb.run_load(backend, copy.deepcopy(data), dry_run=False)
    assert report["failed"] is True
    assert [e["phase"] for e in report["journal"]] == ["categories", "articles", "articles"]

    state_before_plan = copy.deepcopy(backend.articles)
    plan = rollback_kb.run_rollback(backend, report, dry_run=True)
    assert not plan.get("failed"), plan["errors"]
    assert backend.articles == state_before_plan

    result = rollback_kb.run_rollback(backend, report, dry_run=False)
    assert not result.get("failed"), result["errors"]
    assert [p["phase"] for p in result["undone_phases"]] == ["articles", "articles", "categories"]
    assert result["undone_phases"] == plan["undone_phases"]
    after_status = {n: r["status"] for n, r in backend.articles.items()}
    assert {n: after_status[n] for n in before_status} == before_status
    azure = [n for n in backend.articles if n.startswith("AH-KB-")]
    assert len(azure) == 68
    assert all(backend.articles[n]["status"] == "Draft" for n in azure)
    assert backend.ai_visible() == sorted(CLINIC_PUBLISHED)
    created_categories = [c["name"] for c in report["journal"][0]["created"]]
    assert created_categories
    assert result["categories_left_in_place"] == created_categories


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
