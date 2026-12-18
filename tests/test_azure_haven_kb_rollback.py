"""Azure Haven KB load rollback: restores what the loader's report recorded (in-memory backend).

Offline. No Frappe, no network, no credentials. The loader runs first (on the committed
dataset), then the rollback is planned and applied on the same site.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from azure_haven_kb import kb, load_kb, rollback_kb

CLINIC_PUBLISHED = ("Clinic: Hours and Location", "Clinic: Appointment Policy")


@pytest.fixture(scope="module")
def data() -> dict[str, Any]:
    return kb.load_dataset()


def _no_journal(report: dict[str, Any]) -> None:
    """A checkpoint that writes nothing: stands in for a report file in the in-memory tests."""


def _loaded(data: dict[str, Any]) -> tuple[load_kb.MemoryBackend, dict[str, Any]]:
    backend = load_kb.MemoryBackend()
    report = load_kb.run_load(backend, copy.deepcopy(data), dry_run=False, checkpoint=_no_journal)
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
    report = load_kb.run_load(backend, copy.deepcopy(data), dry_run=False, checkpoint=_no_journal)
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
    report = load_kb.run_load(backend, copy.deepcopy(data), dry_run=False, checkpoint=_no_journal)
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
    # the first snapshot is the initial journal state, written before the first change
    assert [len(s) for s in snapshots] == [0, 1, 2, 3, 4, 5]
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
    report = load_kb.run_load(backend, copy.deepcopy(data), dry_run=False, checkpoint=_no_journal)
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


# --- a staff republication after the load is never written by the rollback -------------------


def test_a_staff_republication_after_the_load_stays_published_and_approved(
    data: dict[str, Any],
) -> None:
    backend, report = _loaded(data)
    row = backend.articles["Clinic: Hours and Location"]
    row["content"] = "<p>rewritten by staff after the load</p>"
    row["status"] = "Published"
    row["approved_hash"] = backend.content_hash(row["title"], row["content"])
    row["approved_by"] = "staff.user"
    row["approved_on"] = "after the load"
    before = copy.deepcopy(row)
    audit_before = len(backend.audit)
    result = rollback_kb.run_rollback(backend, report, dry_run=False)
    assert not result.get("failed"), result["errors"]
    assert [c["name"] for c in result["content_changed"]] == ["Clinic: Hours and Location"]
    assert backend.articles["Clinic: Hours and Location"] == before
    assert backend.approval_current(before)
    assert "Clinic: Hours and Location" in backend.ai_visible()
    # no save of that article: no audit row for it, and no status or approval write
    new_audit = backend.audit[audit_before:]
    assert [a for a in new_audit if a["name"] == "Clinic: Hours and Location"] == []


# --- the approval the report lists as left in place is still current -------------------------


def _pre_published_article_loaded(
    data: dict[str, Any],
) -> tuple[load_kb.MemoryBackend, dict[str, Any]]:
    """AH-KB-001 was Published before the load: the load updates it and approves it, and it stays
    Published after the rollback (an update, not a creation)."""
    backend = load_kb.MemoryBackend(seed_legacy=False)
    backend.articles["AH-KB-001"] = {
        "name": "AH-KB-001",
        "title": "Old title",
        "content": "<p>old</p>",
        "status": "Published",
        "category": None,
        "approved_hash": None,
        "approved_by": None,
        "approved_on": None,
    }
    report = load_kb.run_load(backend, copy.deepcopy(data), dry_run=False, checkpoint=_no_journal)
    assert not report.get("failed"), report["errors"]
    assert "AH-KB-001" in [a["name"] for a in report["approved"]]
    return backend, report


def test_a_still_approved_article_is_listed_as_left_in_place(data: dict[str, Any]) -> None:
    backend, report = _pre_published_article_loaded(data)
    result = rollback_kb.run_rollback(backend, report, dry_run=False)
    assert result["approval_left_in_place"] == ["AH-KB-001"]
    assert result["approval_revoked_by_staff"] == []
    assert result["approval_invalidated_by_edit"] == []
    assert result["approval_replaced_by_staff"] == []


def test_an_approval_staff_revoked_after_the_load_is_not_reported_as_left_in_place(
    data: dict[str, Any],
) -> None:
    backend, report = _pre_published_article_loaded(data)
    row = backend.articles["AH-KB-001"]
    assert row["status"] == "Published"
    row["approved_hash"] = row["approved_by"] = row["approved_on"] = None
    backend.audit.append({"name": "AH-KB-001", "action": "revoked"})
    result = rollback_kb.run_rollback(backend, report, dry_run=False)
    assert not result.get("failed"), result["errors"]
    assert result["approval_left_in_place"] == []
    assert result["approval_revoked_by_staff"] == ["AH-KB-001"]
    assert backend.articles["AH-KB-001"]["status"] == "Published"
    assert "AH-KB-001" not in backend.ai_visible()


def test_a_content_edit_that_clears_the_approval_is_reported_as_invalidated_by_edit(
    data: dict[str, Any],
) -> None:
    backend, report = _pre_published_article_loaded(data)
    # the staff edit goes through the same path as the app: the approval is cleared, audited
    backend.update_article("AH-KB-001", {"content": "<p>staff edit after the load</p>"})
    assert backend.articles["AH-KB-001"]["approved_hash"] is None
    result = rollback_kb.run_rollback(backend, report, dry_run=False)
    assert not result.get("failed"), result["errors"]
    assert result["approval_invalidated_by_edit"] == ["AH-KB-001"]
    assert result["approval_left_in_place"] == []
    assert result["approval_replaced_by_staff"] == []
    assert result["approval_revoked_by_staff"] == []
    assert backend.articles["AH-KB-001"]["status"] == "Published"
    assert backend.articles["AH-KB-001"]["content"] == "<p>staff edit after the load</p>"
    assert "AH-KB-001" not in backend.ai_visible()


def test_a_staff_approval_of_the_edited_article_is_reported_as_replaced_by_staff(
    data: dict[str, Any],
) -> None:
    backend, report = _pre_published_article_loaded(data)
    backend.update_article("AH-KB-001", {"content": "<p>staff edit after the load</p>"})
    backend.approve("AH-KB-001", "staff.user", "approved_by_staff")
    row = backend.articles["AH-KB-001"]
    assert row["approved_by"] == "staff.user"
    assert backend.approval_current(row)
    result = rollback_kb.run_rollback(backend, report, dry_run=False)
    assert not result.get("failed"), result["errors"]
    assert result["approval_replaced_by_staff"] == ["AH-KB-001"]
    assert result["approval_left_in_place"] == []
    assert result["approval_invalidated_by_edit"] == []
    # the staff approval stands: rollback does not touch it
    assert backend.articles["AH-KB-001"]["approved_by"] == "staff.user"
    assert backend.approval_current(backend.articles["AH-KB-001"])
    assert "AH-KB-001" in backend.ai_visible()


# --- the loader's recovery journal: refused without one, stops when a write fails ----------


def test_apply_without_a_report_dir_refuses_before_any_write(data: dict[str, Any]) -> None:
    backend = load_kb.MemoryBackend()
    before = copy.deepcopy(backend.articles)
    with pytest.raises(load_kb.LoaderError, match="report_dir"):
        load_kb.run(apply=True, offline=True)
    with pytest.raises(load_kb.LoaderError, match="recovery journal"):
        load_kb.run_load(backend, copy.deepcopy(data), dry_run=False)
    assert backend.writes == 0
    assert backend.commits == 0
    assert backend.articles == before


def test_an_unwritable_journal_at_the_start_gives_no_writes(
    data: dict[str, Any], tmp_path: Path
) -> None:
    blocker = tmp_path / "journal-is-a-file"
    blocker.write_text("not a directory", encoding="utf-8")
    backend = load_kb.MemoryBackend()
    before = copy.deepcopy(backend.articles)
    with pytest.raises(load_kb.LoaderError, match="before the load"):
        load_kb.run_load(
            backend,
            copy.deepcopy(data),
            dry_run=False,
            checkpoint=load_kb.ReportJournal(str(blocker)),
        )
    assert backend.writes == 0
    assert backend.commits == 0
    assert backend.articles == before
    with pytest.raises(load_kb.LoaderError, match="before the load"):
        load_kb.run(apply=True, offline=True, report_dir=str(blocker))


def test_the_same_approver_revoking_and_reapproving_is_not_left_in_place(
    data: dict[str, Any],
) -> None:
    backend, report = _pre_published_article_loaded(data)
    row = backend.articles["AH-KB-001"]
    # the same approver (Administrator) revokes, then approves again; the text is not edited
    row["approved_hash"] = row["approved_by"] = row["approved_on"] = None
    backend.audit.append({"id": "LOG-revoke", "name": "AH-KB-001", "action": "revoked"})
    backend.approve("AH-KB-001", "Administrator", "reapproved_by_administrator")
    row = backend.articles["AH-KB-001"]
    assert row["approved_by"] == "Administrator"
    assert backend.approval_current(row)
    result = rollback_kb.run_rollback(backend, report, dry_run=False)
    assert not result.get("failed"), result["errors"]
    assert result["approval_left_in_place"] == []
    assert result["approval_replaced_by_staff"] == ["AH-KB-001"]


def test_an_old_format_approval_entry_is_reported_as_approval_other(
    data: dict[str, Any],
) -> None:
    backend, report = _pre_published_article_loaded(data)
    # a journal entry written before approved_hash and the approval event id were journaled
    for entry in report["journal"]:
        if entry["phase"] == "approvals":
            for approved in entry["approved"]:
                approved.pop("approved_hash", None)
                approved.pop("approval_event_id", None)
    result = rollback_kb.run_rollback(backend, report, dry_run=False)
    assert not result.get("failed"), result["errors"]
    assert result["approval_other"] == ["AH-KB-001"]
    assert result["approval_left_in_place"] == []


# --- FrappeBackend queries: frappe is faked, and a query returns only the fields it selected ---

APPROVED = "kb.article_approved"
REVOKED = "kb.article_approval_revoked"
INVALIDATED = "kb.article_approval_invalidated"
_FAKE_KA = SimpleNamespace(
    ACTIONS=(APPROVED, REVOKED, INVALIDATED),
    ACTION_APPROVED=APPROVED,
    ACTION_REVOKED=REVOKED,
    ACTION_INVALIDATED=INVALIDATED,
    APPROVED_HASH="ai_kb_approved_hash",
    APPROVED_BY="ai_kb_approved_by",
    APPROVED_ON="ai_kb_approved_on",
    content_hash=kb.content_hash,
)


class _Row(dict[str, Any]):  # a Frappe row: an unselected field reads as None
    def __getattr__(self, key: str) -> Any:
        return self.get(key)


def _matches(row: dict[str, Any], filters: dict[str, Any]) -> bool:
    for field, cond in filters.items():
        if isinstance(cond, list) and cond[0] == "in":
            if row.get(field) not in cond[1]:
                return False
        elif row.get(field) != cond:
            return False
    return True


class _FakeFrappe:
    """The read side FrappeBackend uses. Like Frappe, each result has only the selected fields."""

    def __init__(self, tables: dict[str, list[dict[str, Any]]]) -> None:
        self.tables = tables
        self.get_all_calls: list[dict[str, Any]] = []
        self.db = self

    def get_all(
        self,
        doctype: str,
        filters: dict[str, Any] | None = None,
        fields: list[str] | None = None,
        order_by: str | None = None,
        limit_page_length: int | None = None,
    ) -> list[_Row]:
        self.get_all_calls.append({"fields": list(fields or []), "order_by": order_by})
        rows = [r for r in self.tables.get(doctype, []) if _matches(r, filters or {})]
        for part in reversed((order_by or "").split(",")):  # stable sorts, least key first
            field, _, direction = part.strip().partition(" ")

            # the field is bound as a default argument, so the key does not capture the loop name
            def sort_key(r: dict[str, Any], f: str = field) -> Any:
                return r.get(f) or ""

            rows.sort(key=sort_key, reverse=direction == "desc")
        return [_Row({f: r.get(f) for f in fields or []}) for r in rows]

    def get_value(self, doctype: str, name: str, fields: list[str], as_dict: bool = False) -> _Row:
        row = next(r for r in self.tables[doctype] if r["name"] == name)
        return _Row({f: row.get(f) for f in fields})


def _frappe_backend(tables: dict[str, list[dict[str, Any]]]) -> load_kb.FrappeBackend:
    be = load_kb.FrappeBackend.__new__(load_kb.FrappeBackend)  # no bench: frappe is faked
    be.frappe = _FakeFrappe(tables)
    be.site = "test"
    be.readonly = True
    be.ka = _FAKE_KA
    return be


def test_frappe_approval_events_select_the_event_id_and_come_oldest_first() -> None:
    # LOG-0002 and LOG-0001 share a creation time, so only the name tiebreak orders them; the
    # table lists LOG-0002 first, so an insertion-order result would fail this test
    tables = {
        "AI Action Log": [
            {
                "name": "LOG-0002",
                "action": REVOKED,
                "reason": "revoked_by_authorized_staff",
                "creation": "2026-12-18 10:01:00",
                "target_doctype": load_kb.ARTICLE,
                "target_name": "AH-KB-001",
            },
            {
                "name": "LOG-0001",
                "action": APPROVED,
                "reason": "approved_by_administrator_kb_load",
                "creation": "2026-12-18 10:01:00",
                "target_doctype": load_kb.ARTICLE,
                "target_name": "AH-KB-001",
            },
            {
                "name": "LOG-0003",
                "action": APPROVED,
                "reason": "approved_by_authorized_staff",
                "creation": "2026-12-18 10:03:00",
                "target_doctype": load_kb.ARTICLE,
                "target_name": "AH-KB-001",
            },
            {
                "name": "LOG-0009",
                "action": APPROVED,
                "reason": "approved_by_authorized_staff",
                "creation": "2026-12-18 10:04:00",
                "target_doctype": load_kb.ARTICLE,
                "target_name": "AH-KB-002",
            },
        ]
    }
    be = _frappe_backend(tables)
    events = be.approval_events("AH-KB-001")
    assert [e["id"] for e in events] == ["LOG-0001", "LOG-0002", "LOG-0003"]
    assert [e["kind"] for e in events] == ["approved", "revoked", "approved"]
    call = be.frappe.get_all_calls[-1]
    assert "name" in call["fields"]
    assert call["order_by"] == "creation desc, name desc"


def test_frappe_loader_approval_is_left_in_place_by_its_event_id() -> None:
    title, content = "Azure Haven: check-in", "<p>Check-in is at 3 pm.</p>"
    approved_hash = kb.content_hash(title, content)
    tables = {
        load_kb.ARTICLE: [
            {
                "name": "AH-KB-001",
                "title": title,
                "content": content,
                "status": "Published",
                "ai_kb_approved_hash": approved_hash,
                "ai_kb_approved_by": "Administrator",
                "ai_kb_approved_on": "2026-12-18 10:01:00",
            },
        ],
        "AI Action Log": [
            {
                "name": "LOG-0001",
                "action": APPROVED,
                "reason": "approved_by_administrator_kb_load",
                "creation": "2026-12-18 10:01:00",
                "target_doctype": load_kb.ARTICLE,
                "target_name": "AH-KB-001",
            },
        ],
    }
    be = _frappe_backend(tables)
    approved = {
        "name": "AH-KB-001",
        "approver": "Administrator",
        "approved_hash": approved_hash,
        "approval_event_id": "LOG-0001",
    }
    outcome = rollback_kb._approval_outcome(
        be, "AH-KB-001", approved, {}, {"AH-KB-001": "Published"}, dry_run=False
    )
    assert outcome == "left"


def test_a_persistent_journal_failure_keeps_the_load_error_through_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_write = load_kb.write_report_file
    writes: list[Path] = []

    def first_write_only(report: dict[str, Any], path: Path) -> None:
        writes.append(path)
        if len(writes) > 1:
            raise OSError("disk full (test)")  # every write after the initial state fails
        real_write(report, path)

    monkeypatch.setattr(load_kb, "write_report_file", first_write_only)
    with pytest.raises(SystemExit) as info:
        load_kb.run(apply=True, offline=True, report_dir=str(tmp_path))
    message = str(info.value)
    assert "'categories' commit" in message
    assert "last journaled phase: none (initial state only)" in message
    assert "disk full (test)" in message
    assert "final journal write" not in message
    # the initial state, then the failed categories checkpoint; run() does not write again
    assert len(writes) == 2


def test_a_journal_write_failure_stops_the_load_at_once(data: dict[str, Any]) -> None:
    backend = load_kb.MemoryBackend()
    calls: list[int] = []

    def fails_on_the_third_write(report: dict[str, Any]) -> None:
        # 1: the initial state, 2: the categories commit, 3: the first article insert
        calls.append(len(report["journal"]))
        if len(calls) == 3:
            raise OSError("disk full (test)")

    report = load_kb.run_load(
        backend, copy.deepcopy(data), dry_run=False, checkpoint=fails_on_the_third_write
    )
    assert report["failed"] is True
    assert any("last journaled phase: categories" in e for e in report["errors"])
    assert [e["phase"] for e in report["journal"]] == ["categories", "articles"]
    assert report["approved"] == []
    assert backend.audit == []
    assert backend.articles["Clinic: Hours and Location"]["status"] == "Published"
    assert len([n for n in backend.articles if n.startswith("AH-KB-")]) == 1
