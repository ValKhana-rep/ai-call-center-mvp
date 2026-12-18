"""Roll back an applied KB load: undo the phases the loader committed, as its journal records them.

Reads the ``kb-load-*.json`` report that ``load_kb.py --apply`` wrote. The report may be complete,
partial or failed: its ``journal`` lists every phase the loader committed, and only those phases are
undone, in reverse order. As Administrator (the principal, named in the rollback report):

  1. ``unpublish``: each article the load unpublished goes back to its previous status,
  2. ``unpublish``: an article that was Published and approved by Administrator before the load gets
     that approval back only when its CURRENT title and content still hash to the approved hash
     recorded before the load, and that hash matched the pre-load content. Otherwise the article is
     not written at all (its status and approval stay as they are) and is listed under
     ``content_changed``,
  3. ``articles``: each article the load created goes to Draft (it had no earlier state),
  4. ``articles``: each article the load updated goes back to its previous status,
  5. ``categories``: the categories stay (listed under ``categories_left_in_place``),
  6. ``approvals``: the approvals the load gave have no revoke path here. For each article still
     Published afterwards, the CURRENT approval record decides (not the status): it is the loader's
     approval only when it is still valid, carries the approver and hash the load recorded, and the
     latest approval event is the one the load journaled; then the article is listed under
     ``approval_left_in_place``. A journal entry without the hash or event id goes to
     ``approval_other``. Otherwise the latest approval
     audit row says why: ``approval_invalidated_by_edit`` (a content edit cleared it),
     ``approval_revoked_by_staff``, or ``approval_replaced_by_staff`` (a staff approval now stands
     in its place). Anything else is listed under ``approval_other``.

Rules:

- Nothing is deleted. Articles and categories stay; the backend interface has no delete call.
- An article whose status is no longer the one the load set (changed since) is left alone and
  listed under ``skipped_changed``.
- The no-write rule applies when rollback evaluates a prior Administrator approval (step 2) only:
  an article whose current title or content no longer matches the approved hash recorded before
  the load is not written at all.
- Title, content and category changes made by the load are NOT reverted; they are a warning.
- An approval that staff revoked after the load is not re-approved.
- Dry run is the default. ``--apply`` writes. A second apply changes nothing.

Run (inside the bench, with this directory on PYTHONPATH; see README.md for the exact command)::

    bench --site <SITE> execute azure_haven_kb.rollback_kb.run \\
        --kwargs "{'report': '<LOAD_REPORT>'}"            # dry run
    bench --site <SITE> execute azure_haven_kb.rollback_kb.run \\
        --kwargs "{'report': '<LOAD_REPORT>', 'apply': True}"

Command line (same flags)::

    python -m azure_haven_kb.rollback_kb --site <SITE> --report <LOAD_REPORT> [--apply]
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from azure_haven_kb import kb
from azure_haven_kb import load_kb as lk
from azure_haven_kb.load_kb import ADMIN, PUBLISHED, LoaderError

DRAFT = "Draft"
REASON_ROLLBACK = "approved_by_administrator_kb_rollback"


def check_source_report(source: Any) -> None:
    """Refuse anything that is not a load report from an applied run, or has no journal.

    A failed or partial report is accepted: its journal holds exactly the phases that were
    committed, and only those are undone."""
    if not isinstance(source, dict) or source.get("kind") != "load":
        raise LoaderError("source is not a KB load report (kind must be 'load')")
    if source.get("mode") != "apply":
        raise LoaderError("source is not an applied load (mode must be 'apply')")
    journal = source.get("journal")
    if not isinstance(journal, list):
        raise LoaderError(
            "source load report has no recovery journal (written before journaling existed); "
            "roll it back by hand"
        )
    for entry in journal:
        if not isinstance(entry, dict) or entry.get("phase") not in lk.PHASES:
            raise LoaderError("source load report has a journal entry with an unknown phase")


def _restore_status(
    be: Any,
    name: str,
    expected: str,
    target: str,
    rows: dict[str, dict[str, Any]],
    status_after: dict[str, str],
    report: dict[str, Any],
    *,
    dry_run: bool,
) -> None:
    """Move ``name`` from ``expected`` to ``target``, unless its status changed since the load."""
    if name not in rows:
        report["warnings"].append(f"{name}: no longer exists; nothing restored")
        return
    now = status_after[name]
    if now == target:
        report["already_current"].append(name)
    elif now == expected:
        report["restored_status"].append({"name": name, "from": expected, "to": target})
        status_after[name] = target
        if not dry_run:
            be.set_status(name, target)
    else:
        report["skipped_changed"].append({"name": name, "status_now": now, "load_set": expected})


def _approval_outcome(
    be: Any,
    name: str,
    approved: dict[str, Any],
    rows: dict[str, dict[str, Any]],
    status_after: dict[str, str],
    *,
    dry_run: bool,
) -> str:
    """Classify the approval of a Published article after this rollback.

    ``left``: the current record is the loader's own approval (same approver and hash, still
    valid, and the latest approval event ID must match the journaled one). ``replaced``: a
    different approval stands now. Without a current approval, the latest
    audit row decides: ``revoked`` (staff revoked it), ``invalidated_by_edit`` (a content edit
    cleared it), or ``other``. A dry run plans the status; approvals are read as they are."""
    if approved.get("approved_hash") is None or approved.get("approval_event_id") is None:
        # a journal entry without the hash or the event id cannot attribute the approval
        return "other"
    row = {**rows[name], "status": status_after[name]} if dry_run else be.get_article(name)
    events = be.approval_events(name)
    last = events[-1] if events else {}
    if row.get("approved_hash"):
        # the loader's approval only if it is the latest approval event (a revoke and a
        # reapproval make a newer event, even with the same approver and hash) and still valid
        is_loader = (
            row.get("approved_hash") == approved["approved_hash"]
            and row.get("approved_by") == approved["approver"]
            and last.get("id") == approved["approval_event_id"]
        )
        if is_loader and be.approval_current(row):
            return "left"
        if not is_loader:
            return "replaced"
        return "other"
    if last.get("kind") == "revoked":
        return "revoked"
    if last.get("kind") == "invalidated" and last.get("reason") == "content_changed":
        return "invalidated_by_edit"
    return "other"


# the report key of each outcome of _approval_outcome
OUTCOME_KEYS = {
    "left": "approval_left_in_place",
    "replaced": "approval_replaced_by_staff",
    "revoked": "approval_revoked_by_staff",
    "invalidated_by_edit": "approval_invalidated_by_edit",
    "other": "approval_other",
}


def _approval_gate(
    be: Any, u: dict[str, Any], rows: dict[str, dict[str, Any]], *, dry_run: bool
) -> str | None:
    """None when the approval from before the load may come back; otherwise why it may not."""
    stored = u.get("prior_approved_hash")
    if not stored or not u.get("prior_approval_matched"):
        return "the approval did not match the article's content at load time"
    current = rows[u["name"]] if dry_run else be.get_article(u["name"])
    if kb.content_hash(current.get("title"), current.get("content")) != stored:
        return "the title or content changed since the load"
    return None


def _restore_approval(
    be: Any,
    name: str,
    rows: dict[str, dict[str, Any]],
    report: dict[str, Any],
    *,
    dry_run: bool,
) -> None:
    # in a dry run, rows still show the pre-rollback status, so a restored status is not current
    current = be.approval_current(rows[name] if dry_run else be.get_article(name))
    if current:
        report["approval_already_current"].append(name)
    elif dry_run:
        report["approval_restored"].append({"name": name, "approved_by": ADMIN, "planned": True})
    else:
        done = be.approve(name, ADMIN, REASON_ROLLBACK)
        report["approval_restored"].append({"name": name, "approved_by": ADMIN, **done})


def _undo_unpublish(
    be: Any,
    items: list[dict[str, Any]],
    rows: dict[str, dict[str, Any]],
    status_after: dict[str, str],
    report: dict[str, Any],
    *,
    dry_run: bool,
) -> None:
    for u in items:
        name = u["name"]
        if name not in rows:
            report["warnings"].append(f"{name}: no longer exists; nothing restored")
            continue
        target = u["previous_status"]
        approved_before = target == PUBLISHED and bool(u.get("previous_approved"))
        if approved_before and u.get("previous_approved_by") == ADMIN:
            reason = _approval_gate(be, u, rows, dry_run=dry_run)
            if reason is not None:
                # not restored and not written: a staff republication keeps its status and approval
                report["content_changed"].append({"name": name, "reason": reason})
                continue
        _restore_status(
            be, name, u["new_status"], target, rows, status_after, report, dry_run=dry_run
        )
        if not approved_before or status_after[name] != PUBLISHED:
            continue
        if u.get("previous_approved_by") != ADMIN:
            by = u.get("previous_approved_by")
            report["approval_skipped"].append(
                {"name": name, "reason": f"approved before the load by {by!r}; not restored"}
            )
            continue
        if be.was_revoked(name):
            report["approval_skipped"].append(
                {"name": name, "reason": "revoked by staff since the load; not re-approved"}
            )
            continue
        _restore_approval(be, name, rows, report, dry_run=dry_run)


def _undo_articles(
    be: Any,
    entry: dict[str, Any],
    rows: dict[str, dict[str, Any]],
    status_after: dict[str, str],
    report: dict[str, Any],
    *,
    dry_run: bool,
) -> None:
    for name in entry.get("created", []):
        if name not in rows:
            report["warnings"].append(f"{name}: no longer exists; nothing changed")
        elif status_after[name] == PUBLISHED:
            report["created_to_draft"].append(name)
            status_after[name] = DRAFT
            if not dry_run:
                be.set_status(name, DRAFT)
        else:
            report["already_current"].append(name)
    for u in entry.get("updated", []):
        if "previous_status" not in u:
            report["warnings"].append(f"{u['name']}: no previous_status; not restored")
            continue
        _restore_status(
            be,
            u["name"],
            PUBLISHED,
            u["previous_status"],
            rows,
            status_after,
            report,
            dry_run=dry_run,
        )


def _undo(
    be: Any,
    entry: dict[str, Any],
    rows: dict[str, dict[str, Any]],
    status_after: dict[str, str],
    report: dict[str, Any],
    *,
    dry_run: bool,
) -> None:
    """Undo one committed journal entry. Approvals have no inverse here: see the final check."""
    phase = entry["phase"]
    if phase == "unpublish":
        _undo_unpublish(
            be, entry.get("unpublished", []), rows, status_after, report, dry_run=dry_run
        )
    elif phase == "articles":
        _undo_articles(be, entry, rows, status_after, report, dry_run=dry_run)
    elif phase == "categories":
        report["categories_left_in_place"].extend(c["name"] for c in entry.get("created", []))


def run_rollback(be: Any, source: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    """Plan (dry_run) or apply the rollback of ``source`` on backend ``be``. Returns the report."""
    check_source_report(source)
    report: dict[str, Any] = {
        "run_id": uuid.uuid4().hex[:12],
        "kind": "rollback",
        "mode": "dry-run" if dry_run else "apply",
        "started": lk.now_iso(),
        "principal": ADMIN,
        "source_report": source.get("run_id"),
        "source_failed": bool(source.get("failed")),
        "undone_phases": [],
        "restored_status": [],
        "already_current": [],
        "skipped_changed": [],
        "created_to_draft": [],
        "content_changed": [],
        "approval_restored": [],
        "approval_already_current": [],
        "approval_skipped": [],
        "approval_left_in_place": [],
        "approval_replaced_by_staff": [],
        "approval_revoked_by_staff": [],
        "approval_invalidated_by_edit": [],
        "approval_other": [],
        "categories_left_in_place": [],
        "warnings": [],
        "errors": [],
    }
    be.readonly = dry_run
    try:
        info = be.preflight(ADMIN)
        report["site"] = info.get("site")
        report["warnings"] += info.get("warnings", [])
        rows = {r["name"]: r for r in be.list_articles()}
        status_after = {name: row["status"] for name, row in rows.items()}
        for entry in reversed(source["journal"]):
            _undo(be, entry, rows, status_after, report, dry_run=dry_run)
            if not dry_run:
                be.commit()
            report["undone_phases"].append({"seq": entry.get("seq"), "phase": entry["phase"]})

        approved = {
            a["name"]: a
            for entry in source["journal"]
            if entry["phase"] == "approvals"
            for a in entry.get("approved", [])
        }
        for name in sorted(approved):
            if status_after.get(name) != PUBLISHED:
                continue
            outcome = _approval_outcome(
                be, name, approved[name], rows, status_after, dry_run=dry_run
            )
            report[OUTCOME_KEYS[outcome]].append(name)
        left = report["approval_left_in_place"]
        if left:
            report["warnings"].append(
                "approval given by the load is still in place for Published articles "
                "(no revoke path here): " + ", ".join(left)
            )
        updated = sorted(
            {
                u["name"]
                for entry in source["journal"]
                if entry["phase"] == "articles"
                for u in entry.get("updated", [])
                if set(u.get("fields", [])) - {"status"}
            }
        )
        if updated:
            report["warnings"].append(
                "title, content or category changes made by the load are NOT reverted for: "
                + ", ".join(updated)
            )
        if dry_run:
            report["verification"] = {"note": "dry run: nothing written"}
        else:
            visible = be.ai_visible()
            report["verification"] = {"ai_visible_count": len(visible), "ai_visible": visible}
    except Exception as exc:  # report it, roll back the open step, mark failed
        report["errors"].append(f"{type(exc).__name__}: {exc}")
        with contextlib.suppress(Exception):
            be.rollback()
        report["failed"] = True
    report["finished"] = lk.now_iso()
    return report


def write_report(report: dict[str, Any], report_dir: str | None) -> str | None:
    if not report_dir:
        return None
    d = Path(report_dir)
    d.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    p = d / f"kb-rollback-{stamp}-{report['run_id']}.json"
    p.write_text(json.dumps(report, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return str(p)


def run(
    report: str = "",
    apply: bool = False,
    dry_run: bool = False,
    site: str = "",
    report_dir: str | None = None,
) -> dict[str, Any]:
    """Entry point for ``bench execute azure_haven_kb.rollback_kb.run`` and for main().

    Dry run unless ``apply=True`` (and not ``dry_run=True``). Refuses a source without a journal."""
    if not report:
        raise LoaderError("--report is required: the kb-load-*.json written by load_kb --apply")
    source = json.loads(Path(report).read_text(encoding="utf-8"))
    check_source_report(source)
    live = bool(apply) and not dry_run
    be = lk.FrappeBackend(site)
    result = run_rollback(be, source, dry_run=not live)
    result["report_file"] = write_report(result, report_dir)
    print(json.dumps(result, indent=1, ensure_ascii=False))
    if result.get("failed"):
        raise SystemExit(f"ROLLBACK FAILED: {result['errors']}")
    return result


def build_parser() -> argparse.ArgumentParser:
    desc = __doc__.split("\n")[0] if __doc__ else ""
    p = argparse.ArgumentParser(prog="azure_haven_kb.rollback_kb", description=desc)
    p.add_argument("--report", required=True, help="the kb-load-*.json written by load_kb --apply")
    p.add_argument("--site", default="", help="Frappe site name (required)")
    p.add_argument("--dry-run", action="store_true", help="read-only plan (the default)")
    p.add_argument("--apply", action="store_true", help="write the changes")
    p.add_argument("--report-dir", default=None, help="write the JSON rollback report here")
    return p


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    if a.apply and a.dry_run:
        print("--apply and --dry-run are mutually exclusive", file=sys.stderr)
        return 2
    if not a.site:
        print("--site is required", file=sys.stderr)
        return 2
    try:
        run(
            report=a.report,
            apply=a.apply,
            dry_run=a.dry_run or not a.apply,
            site=a.site,
            report_dir=a.report_dir,
        )
    except (LoaderError, OSError, ValueError, SystemExit) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
