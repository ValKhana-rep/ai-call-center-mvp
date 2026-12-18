"""Roll back an applied KB load: restore the statuses and approvals recorded in the loader's report.

Reads the ``kb-load-*.json`` report that ``load_kb.py --apply`` wrote and, as Administrator (the
principal, named in the rollback report), does only this:

  1. each article the load unpublished goes back to its previous status (any of the three),
  2. each article the load updated goes back to its previous status (``previous_status``),
  3. each article the load created goes to Draft (it had no earlier state),
  4. an unpublished article that was Published and approved by Administrator before the load is
     approved again by Administrator (one audit row, written by the same path the loader uses).

Rules:

- Nothing is deleted. Articles and categories stay; the backend interface has no delete call.
- An article whose status is no longer the one the load set (changed since) is left alone and
  listed under ``skipped_changed``.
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
import json
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from azure_haven_kb import load_kb as lk
from azure_haven_kb.load_kb import ADMIN, PUBLISHED, LoaderError

DRAFT = "Draft"
REASON_ROLLBACK = "approved_by_administrator_kb_rollback"


def check_source_report(source: Any) -> None:
    """Refuse anything that is not the report of an applied, successful load."""
    if not isinstance(source, dict) or source.get("kind") != "load":
        raise LoaderError("source is not a KB load report (kind must be 'load')")
    if source.get("mode") != "apply":
        raise LoaderError("source is not an applied load (mode must be 'apply')")
    if source.get("failed"):
        raise LoaderError(
            "source load failed part-way; roll it back by hand from its report"
        )
    if "unpublished" not in source or not isinstance(source.get("articles"), dict):
        raise LoaderError("source load report is missing the 'unpublished' or 'articles' lists")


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
        "restored_status": [],
        "already_current": [],
        "skipped_changed": [],
        "created_to_draft": [],
        "approval_restored": [],
        "approval_already_current": [],
        "approval_skipped": [],
        "warnings": [],
        "errors": [],
    }
    be.readonly = dry_run
    try:
        info = be.preflight(ADMIN)
        report["site"] = info.get("site")
        report["warnings"] += info.get("warnings", [])
        rows = {r["name"]: r for r in be.list_articles()}
        updated = source["articles"].get("updated", [])
        created = source["articles"].get("created", [])

        # 1-2. statuses back to what they were before the load (expected = what the load set)
        restores: list[tuple[str, str, str]] = [
            (u["name"], u["new_status"], u["previous_status"]) for u in source["unpublished"]
        ]
        for u in updated:
            if "previous_status" not in u:
                report["warnings"].append(f"{u['name']}: no previous_status; not restored")
                continue
            restores.append((u["name"], PUBLISHED, u["previous_status"]))
        for name, expected, target in restores:
            row = rows.get(name)
            if row is None:
                report["warnings"].append(f"{name}: no longer exists; nothing restored")
            elif row["status"] == target:
                report["already_current"].append(name)
            elif row["status"] == expected:
                report["restored_status"].append({"name": name, "from": expected, "to": target})
                if not dry_run:
                    be.set_status(name, target)
            else:
                report["skipped_changed"].append(
                    {"name": name, "status_now": row["status"], "load_set": expected}
                )

        # 3. articles the load created: Draft (never deleted)
        for name in created:
            row = rows.get(name)
            if row is None:
                report["warnings"].append(f"{name}: no longer exists; nothing changed")
            elif row["status"] == PUBLISHED:
                report["created_to_draft"].append(name)
                if not dry_run:
                    be.set_status(name, DRAFT)
            else:
                report["already_current"].append(name)
        if not dry_run:
            be.commit()

        # 4. approvals of articles that were Published and approved by Administrator before the load
        changed = {r["name"] for r in report["restored_status"]}
        status_after = {name: row["status"] for name, row in rows.items()}
        for r in report["restored_status"]:
            status_after[r["name"]] = r["to"]
        for name in report["created_to_draft"]:
            status_after[name] = DRAFT
        for u in source["unpublished"]:
            name = u["name"]
            was_approved = bool(u.get("previous_approved"))
            if name not in rows or u["previous_status"] != PUBLISHED or not was_approved:
                continue
            if status_after.get(name) != PUBLISHED:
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
            if dry_run:
                current = name not in changed and be.approval_current(rows[name])
            else:
                current = be.approval_current(be.get_article(name))
            if current:
                report["approval_already_current"].append(name)
                continue
            if dry_run:
                entry = {"name": name, "approved_by": ADMIN, "planned": True}
                report["approval_restored"].append(entry)
            else:
                done = be.approve(name, ADMIN, REASON_ROLLBACK)
                report["approval_restored"].append({"name": name, "approved_by": ADMIN, **done})
        if not dry_run:
            be.commit()

        reverted = sorted(u["name"] for u in updated if set(u.get("fields", [])) - {"status"})
        if reverted:
            report["warnings"].append(
                "title, content or category changes made by the load are NOT reverted for: "
                + ", ".join(reverted)
            )
        if dry_run:
            report["verification"] = {"note": "dry run: nothing written"}
        else:
            visible = be.ai_visible()
            report["verification"] = {"ai_visible_count": len(visible), "ai_visible": visible}
    except Exception as exc:  # noqa: BLE001 - report it, roll back the open phase, mark failed
        report["errors"].append(f"{type(exc).__name__}: {exc}")
        try:
            be.rollback()
        except Exception:  # noqa: BLE001
            pass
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

    Dry run unless ``apply=True`` (and not ``dry_run=True``). Refuses a non-applied source."""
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
