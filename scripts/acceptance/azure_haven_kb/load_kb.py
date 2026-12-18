"""Azure Haven knowledge-base loader for Helpdesk (HD Article) on a Frappe site.

Reads ``articles.USD.json`` (71 articles, every price labelled ``US$<amount>``), checks the approved
digest (``approved_kb.sha256``, see ``kb.py``) and then, as Administrator through supported
APIs only:

  1. creates the "Azure Haven: <category>" HD Article Categories,
  2. creates or updates the resort articles as Published, keyed by the stable article id
     (the HD Article
     ``name`` IS the id, e.g. ``AH-KB-013``, as the app's own seed does with ``flags.in_import``),
  3. approves them for the AI receptionist (see APPROVAL below),
  4. unpublishes (status -> Draft, never deletes) every other HD Article that is
     Published, recording it
     by name in the report.

Articles listed in ``kb.HELD`` are not loaded (their open decisions are recorded there).

It is idempotent (a second run changes nothing) and has a read-only dry run. It never
touches protected AI
doctypes directly and never writes secrets; the report lists names only.

APPROVAL. ``ai_call_center.kb_approval`` lets only holders of ``System Manager``/``Agent Manager``
approve on the native save path and always refuses Administrator (``is_approver``). Two
modes, chosen
with ``--approver``:

  --approver Administrator   (default) the same three approval fields that
                             ``kb_approval.seed_approvals`` writes (hash from
                             ``kb_approval.content_hash``, approved_by "Administrator"),
                             plus one ``AI Action Log`` row written through ``boundary.log_action``
                             (action ``kb.article_approved``), because
                             ``seed_approvals`` writes none.
  --approver <user>          The native path: switch to that user, tick
                             ``ai_kb_approve`` and save; the
                             app enforces the policy and writes its own audit row. The user
                             must hold
                             System Manager or Agent Manager and must not be Administrator.

Live run (inside the bench, with this directory on PYTHONPATH; see README.md for the exact
command)::

    bench --site <SITE> execute azure_haven_kb.load_kb.run \
        --kwargs "{'apply': True, 'report_dir': '<DIR>'}"

Offline plan, no Frappe, against a simulated site with legacy clinic articles::

    python -m azure_haven_kb.load_kb --offline --dry-run
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from azure_haven_kb import kb

ARTICLE = "HD Article"
CATEGORY = "HD Article Category"
CATEGORY_PREFIX = "Azure Haven: "
ID_PREFIX = "AH-KB-"
PUBLISHED = "Published"
ADMIN = "Administrator"
REASON_LOAD = "approved_by_administrator_kb_load"
LEGACY_STATUSES = ("Draft", "Archived")
# the commit phases of run_load, in the order it commits them (rollback undoes them in reverse)
PHASES = ("categories", "articles", "approvals", "unpublish")


class LoaderError(Exception):
    """A precondition failed; nothing was written by the failing phase."""


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def select_articles(
    data: dict[str, Any], extra_holds: dict[str, str]
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Articles to load and the held ones (with their reasons), in dataset order."""
    holds = {**kb.HELD, **extra_holds}
    keep: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for a in data["articles"]:
        if a["id"] in holds:
            skipped.append({"id": a["id"], "reason": holds[a["id"]]})
        else:
            keep.append(a)
    return keep, skipped


def check_names(data: dict[str, Any]) -> None:
    """Refuse any article whose name (id) contains ':'.

    Helpdesk's search index keys documents as ``doctype:name`` and splits them on ':'
    (``search.py``), so a colon in a name breaks the lookup. HD Article and HD Article Category
    use ``autoname: hash``, so the Frappe name is not derived from the title. The title is only
    stored as the indexed ``subject`` field, so a colon in a title is accepted and kept unchanged
    (the approved digest covers it). Nothing is written when this raises. Only ids are listed."""
    bad = [a["id"] for a in data["articles"] if ":" in a["id"]]
    if bad:
        raise LoaderError(
            f"{len(bad)} article name(s) contain ':', which is not allowed "
            "(helpdesk search splits document ids on ':'); nothing was written. "
            f"Affected: {', '.join(bad)}"
        )


def prior_approval(row: dict[str, Any]) -> dict[str, Any]:
    """The approval an article had before the load, checked against its pre-load content.

    ``prior_approved_hash`` is the approved content hash as stored (the same ``content_hash`` as
    ``kb.py``). ``prior_approval_matched`` says that hash is the hash of the pre-load title and
    content, which is what the approval covered. Rollback restores an approval only when both
    hold and the article's content still hashes to ``prior_approved_hash``."""
    stored = row.get("approved_hash") or None
    matched = bool(stored) and stored == kb.content_hash(row.get("title"), row.get("content"))
    return {"prior_approved_hash": stored, "prior_approval_matched": matched}


def note_prior(report: dict[str, Any], name: str, prior: dict[str, Any]) -> None:
    """Warn at load time when an approval did not match the content it was stored for."""
    if prior["prior_approved_hash"] and not prior["prior_approval_matched"]:
        report["warnings"].append(
            f"{name}: its approval before the load did not match its pre-load content; "
            "rollback will not restore that approval"
        )


def run_load(
    be: Any,
    data: dict[str, Any],
    *,
    dry_run: bool,
    approver: str = ADMIN,
    extra_holds: dict[str, str] | None = None,
    legacy_status: str = "Draft",
    checkpoint: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Apply (or with dry_run only plan) the load on backend ``be``. Returns the report.

    Each commit appends one entry to ``report["journal"]`` (what that commit made durable), and
    ``checkpoint(report)`` is called right after it, so a report written then lists exactly the
    committed phases. A live run (not dry_run) needs a ``checkpoint``: it is called once before the
    first change (the initial journal state, empty); if that write fails nothing is written. If a
    later checkpoint write fails the load stops at once and the error names the last journaled
    phase. A dry run commits nothing and writes no journal."""
    if not dry_run and checkpoint is None:
        raise LoaderError("apply needs a recovery journal (report_dir); nothing was written")
    check_names(data)
    wanted, skipped = select_articles(data, extra_holds or {})
    ours = {a["id"] for a in data["articles"]}
    wanted_ids = {a["id"] for a in wanted}
    report: dict[str, Any] = {
        "run_id": uuid.uuid4().hex[:12],
        "kind": "load",
        "mode": "dry-run" if dry_run else "apply",
        "started": now_iso(),
        "approver": approver,
        "legacy_status": legacy_status,
        "currency": data.get("currency"),
        "approved_digest": kb.approved_digest(wanted),
        "dataset": {
            "articles_in_file": len(data["articles"]),
            "articles_selected": len(wanted),
            "held": skipped,
        },
        "categories": {"created": [], "existing": []},
        "articles": {"created": [], "updated": [], "unchanged": []},
        "approved": [],
        "approval_skipped": [],
        "approval_already_current": [],
        "unpublished": [],
        "already_not_published": [],
        "warnings": [],
        "errors": [],
        "journal": [],
    }
    if not dry_run and checkpoint is not None:
        # the initial journal state is durable before the first change; a failure writes nothing
        try:
            checkpoint(report)
        except Exception as exc:  # any write failure stops the load
            raise LoaderError(
                "recovery journal could not be written before the load "
                f"({type(exc).__name__}: {exc}); nothing was written"
            ) from exc
    be.readonly = dry_run
    # created and updated articles of the articles phase, not yet committed
    pending: dict[str, list[Any]] = {"created": [], "updated": []}

    def commit(phase: str, **items: Any) -> None:
        """Commit one phase step (not in a dry run) and journal what it made durable."""
        if dry_run:
            return
        be.commit()
        last = report["journal"][-1]["phase"] if report["journal"] else "none (initial state only)"
        report["journal"].append(
            {"seq": len(report["journal"]) + 1, "phase": phase, "committed_at": now_iso(), **items}
        )
        if checkpoint is not None:
            try:
                checkpoint(report)
            except Exception as exc:  # stop: no later phase may run unjournaled
                # run() reads this flag and does not write the journal again
                report["journal_error"] = {"phase": phase, "last_journaled_phase": last}
                raise LoaderError(
                    f"recovery journal write failed after the '{phase}' commit "
                    f"({type(exc).__name__}: {exc}); last journaled phase: {last}; "
                    "the load stopped and no later phase ran; check the site before rolling back"
                ) from exc

    def commit_articles() -> None:
        commit("articles", created=list(pending["created"]), updated=list(pending["updated"]))
        pending["created"].clear()
        pending["updated"].clear()

    try:
        info = be.preflight(approver)
        report["site"] = info.get("site")
        report["warnings"] += info.get("warnings", [])

        existing = {r["name"]: r for r in be.list_articles()}
        report["existing_articles_before"] = sorted(existing)

        # 1. categories
        labels = sorted({a["category"] for a in wanted})
        catname: dict[str, str] = {}
        cat_created: list[dict[str, str]] = []
        for label in labels:
            full = CATEGORY_PREFIX + label
            found = be.find_category(full)
            if found:
                report["categories"]["existing"].append(full)
                catname[label] = found
            else:
                report["categories"]["created"].append(full)
                catname[label] = full if dry_run else be.create_category(full)
                cat_created.append({"label": full, "name": catname[label]})
        commit("categories", created=cat_created)

        # 2. articles
        for a in wanted:
            name = a["id"]
            row = existing.get(name)
            fields = {
                "title": a["title"],
                "content": a["body"],
                "category": catname[a["category"]],
                "status": PUBLISHED,
            }
            if row is None:
                report["articles"]["created"].append(name)
                if not dry_run:
                    be.create_article(name, fields)
                    pending["created"].append(name)
                    if len(report["articles"]["created"]) == 1:
                        # the first insert is proven (name kept) before the rest
                        commit_articles()
                continue
            diff = [
                f
                for f in ("title", "content", "category", "status")
                if not be.same_value(f, row.get(f), fields[f])
            ]
            if diff:
                # previous_status lets rollback_kb.py restore the status (not title or content)
                prior = prior_approval(row)
                note_prior(report, name, prior)
                entry = {
                    "name": name,
                    "fields": diff,
                    "previous_status": row["status"],
                    **prior,
                }
                report["articles"]["updated"].append(entry)
                if not dry_run:
                    be.update_article(name, {f: fields[f] for f in diff})
                    pending["updated"].append(entry)
            else:
                report["articles"]["unchanged"].append(name)
        commit_articles()

        # 3. approvals
        touched = set(report["articles"]["created"]) | {
            u["name"] for u in report["articles"]["updated"]
        }
        approved_now: list[dict[str, str]] = []
        for a in wanted:
            name = a["id"]
            if dry_run:
                row = existing.get(name)
                current = bool(row) and name not in touched and be.approval_current(row)
            else:
                row = be.get_article(name)
                current = be.approval_current(row)
            if current:
                report["approval_already_current"].append(name)
                continue
            if approver == ADMIN and not dry_run and be.was_revoked(name):
                report["approval_skipped"].append(
                    {"name": name, "reason": "revoked by staff earlier; not re-approved"}
                )
                continue
            if dry_run:
                report["approved"].append({"name": name, "approver": approver, "planned": True})
            else:
                result = be.approve(name, approver, REASON_LOAD)
                report["approved"].append({"name": name, "approver": approver, **result})
                # the hash the loader approved: rollback identifies the loader's approval by it
                # the loader's own approval event: rollback matches the latest event against it
                approved_now.append(
                    {
                        "name": name,
                        "approver": approver,
                        "approved_hash": result["approved_hash"],
                        "approval_event_id": result["audit_row"],
                    }
                )
        commit("approvals", approved=approved_now)

        # 4. unpublish everything else (reversible; names recorded)
        unpublished_now: list[dict[str, Any]] = []
        for name, row in sorted(existing.items()):
            if name in wanted_ids:
                continue
            if row["status"] != PUBLISHED:
                report["already_not_published"].append({"name": name, "status": row["status"]})
                continue
            entry = {
                "name": name,
                "previous_status": row["status"],
                "previous_approved": bool(row.get("approved_hash")),
                "previous_approved_by": row.get("approved_by"),
                **prior_approval(row),
                "new_status": legacy_status,
                "reason": "held resort article" if name in ours else "not an Azure Haven article",
            }
            note_prior(report, name, entry)
            report["unpublished"].append(entry)
            if not dry_run:
                be.set_status(name, legacy_status)
                unpublished_now.append(entry)
        commit("unpublish", unpublished=unpublished_now)

        # 5. verification: what the receptionist's search can now see
        report["verification"] = verify(be, sorted(wanted_ids), dry_run)
    except Exception as exc:  # report, roll back the open phase, return failed
        report["errors"].append(f"{type(exc).__name__}: {exc}")
        with contextlib.suppress(Exception):
            be.rollback()
        report["finished"] = now_iso()
        report["failed"] = True
        return report
    report["finished"] = now_iso()
    report["counts"] = {
        "categories_created": len(report["categories"]["created"]),
        "articles_created": len(report["articles"]["created"]),
        "articles_updated": len(report["articles"]["updated"]),
        "articles_unchanged": len(report["articles"]["unchanged"]),
        "approved": len(report["approved"]),
        "unpublished": len(report["unpublished"]),
    }
    return report


def verify(be: Any, wanted_ids: list[str], dry_run: bool) -> dict[str, Any]:
    """Names the AI search predicate returns (Published AND approved hash current)."""
    if dry_run:
        return {
            "note": "dry run: nothing written, so nothing to verify; "
            "planned approvals are in 'approved'"
        }
    visible = be.ai_visible()
    return {
        "ai_visible_count": len(visible),
        "ai_visible_not_azure_haven": sorted(n for n in visible if not n.startswith(ID_PREFIX)),
        "azure_haven_selected_but_not_visible": sorted(set(wanted_ids) - set(visible)),
        "search_probe": be.search_probe(),
    }


# --------------------------------------------------------------------------------------------------
# Frappe backend (imported only when running inside a bench)


class FrappeBackend:
    def __init__(self, site: str) -> None:
        import frappe  # type: ignore[import-not-found]

        self.frappe = frappe
        self.site = site
        self.readonly = True
        if getattr(frappe.local, "site", None):
            if site and frappe.local.site != site:
                raise LoaderError(f"connected to site {frappe.local.site!r}, expected {site!r}")
        elif site:
            frappe.init(site=site)
            frappe.connect()
        else:
            raise LoaderError("no site: pass site= or run under bench --site")
        frappe.set_user(ADMIN)
        from ai_call_center import kb_approval  # type: ignore[import-not-found]

        self.ka = kb_approval

    def _w(self) -> None:
        if self.readonly:
            raise AssertionError("write attempted in read-only (dry-run) mode")

    def preflight(self, approver: str) -> dict[str, Any]:
        f, ka = self.frappe, self.ka
        warnings: list[str] = []
        if f.session.user != ADMIN:
            raise LoaderError("must run as Administrator")
        for fieldname in (ka.APPROVED_HASH, ka.APPROVED_BY, ka.APPROVED_ON, ka.APPROVE, ka.REVOKE):
            if not f.get_meta(ARTICLE).has_field(fieldname):
                raise LoaderError(
                    f"HD Article has no field {fieldname}: "
                    "the KB approval custom fields are missing"
                )
        if not f.get_meta(ARTICLE).has_field("category"):
            raise LoaderError("HD Article has no 'category' field")
        if not f.get_meta(CATEGORY).has_field("category_name"):
            raise LoaderError("HD Article Category has no 'category_name' field")
        layout = {"Section Break", "Column Break", "Tab Break", "HTML", "Button"}
        for dt, given in (
            (CATEGORY, {"category_name"}),
            (ARTICLE, {"title", "content", "status", "category"}),
        ):
            extra = [
                d.fieldname
                for d in f.get_meta(dt).fields
                if (
                    d.reqd
                    and d.fieldname not in given
                    and d.fieldtype not in layout
                    and not d.default
                )
            ]
            if extra:
                warnings.append(
                    f"{dt} has other mandatory field(s) without a default: {extra} "
                    "(insert may fail)"
                )
        if approver != ADMIN:
            if not f.db.exists("User", approver) or not f.db.get_value("User", approver, "enabled"):
                raise LoaderError(f"approver {approver!r} does not exist or is disabled")
            if not ka.is_approver(approver):
                raise LoaderError(
                    f"{approver!r} is not an authorized KB approver "
                    "(needs System Manager or Agent Manager; "
                    "Administrator and AI principals are always refused)"
                )
        return {"site": f.local.site, "warnings": warnings}

    def _fields(self) -> list[str]:
        ka = self.ka
        return [
            "name",
            "title",
            "content",
            "status",
            "category",
            ka.APPROVED_HASH,
            ka.APPROVED_BY,
            ka.APPROVED_ON,
        ]

    def _norm(self, r: Any) -> dict[str, Any]:
        ka = self.ka
        d = dict(r)
        d["approved_hash"] = d.get(ka.APPROVED_HASH)
        d["approved_by"] = d.get(ka.APPROVED_BY)
        d["approved_on"] = d.get(ka.APPROVED_ON)
        return d

    def list_articles(self) -> list[dict[str, Any]]:
        rows = self.frappe.get_all(ARTICLE, fields=self._fields(), limit_page_length=0)
        return [self._norm(r) for r in rows]

    def get_article(self, name: str) -> dict[str, Any]:
        return self._norm(self.frappe.db.get_value(ARTICLE, name, self._fields(), as_dict=True))

    def find_category(self, label: str) -> Any:
        return self.frappe.db.get_value(CATEGORY, {"category_name": label}, "name")

    def same_value(self, field: str, stored: Any, wanted: Any) -> bool:
        if (stored or "") == wanted:
            return True
        # Text Editor content is sanitized on save; compare the sanitized form
        if field in ("title", "content"):
            try:
                from frappe.utils.html_utils import sanitize_html  # type: ignore[import-not-found]

                return bool((stored or "") == sanitize_html(wanted))
            except Exception:
                return False
        return False

    def approval_current(self, row: dict[str, Any]) -> bool:
        return bool(
            row
            and row.get("status") == PUBLISHED
            and row.get("approved_hash")
            and row["approved_hash"] == self.ka.content_hash(row.get("title"), row.get("content"))
        )

    def was_revoked(self, name: str) -> bool:
        return bool(
            self.frappe.db.exists(
                "AI Action Log",
                {"target_doctype": ARTICLE, "target_name": name, "action": self.ka.ACTION_REVOKED},
            )
        )

    def ai_visible(self) -> list[str]:
        rows = self.frappe.db.sql(
            # only constant doctype and field names are interpolated here
            f"SELECT `name` FROM `tab{ARTICLE}` "  # noqa: S608
            f"WHERE `status` = %s AND `{self.ka.APPROVED_HASH}` = {self.ka.SQL_CONTENT_HASH}",
            (PUBLISHED,),
        )
        return sorted(r[0] for r in rows)

    def search_probe(self) -> dict[str, Any]:
        try:
            from ai_call_center.api.kb import search_articles  # type: ignore[import-not-found]

            return {
                q: len(search_articles(q, 100, 0))
                for q in ("Azure Haven", "check-in", "spa", "boardroom")
            }
        except Exception as exc:  # a probe failure must not hide the load result
            return {"error": f"{type(exc).__name__}: {exc}"}

    def commit(self) -> None:
        self._w()
        self.frappe.db.commit()

    def rollback(self) -> None:
        self.frappe.db.rollback()

    def create_category(self, label: str) -> str:
        self._w()
        doc = self.frappe.get_doc({"doctype": CATEGORY, "category_name": label}).insert(
            ignore_permissions=True
        )
        return str(doc.name)

    def create_article(self, name: str, fields: dict[str, Any]) -> None:
        self._w()
        f = self.frappe
        saved = f.flags.in_import, f.flags.mute_emails
        # in_import keeps the committed name (as seeding.py does)
        f.flags.in_import = f.flags.mute_emails = True
        try:
            doc = f.get_doc({"doctype": ARTICLE, "name": name, **fields}).insert(
                ignore_permissions=True
            )
        finally:
            f.flags.in_import, f.flags.mute_emails = saved
        if doc.name != name:
            raise LoaderError(
                f"HD Article naming ignored the explicit name {name!r} (got {doc.name!r}); aborting"
            )

    def update_article(self, name: str, fields: dict[str, Any]) -> None:
        self._w()
        doc = self.frappe.get_doc(ARTICLE, name)
        doc.update(fields)
        # a changed title or content clears the approval and the app logs why
        doc.save(ignore_permissions=True)

    def set_status(self, name: str, status: str) -> None:
        self.update_article(name, {"status": status})

    def approve(self, name: str, approver: str, reason: str) -> dict[str, Any]:
        self._w()
        if approver == ADMIN:
            return self._approve_admin(name, reason)
        return self._approve_native(name, approver)

    def _approve_native(self, name: str, user: str) -> dict[str, Any]:
        f, ka = self.frappe, self.ka
        f.set_user(user)
        try:
            doc = f.get_doc(ARTICLE, name)
            doc.set(ka.APPROVE, 1)
            doc.save()  # native path: permissions enforced; the app writes its own audit row
        finally:
            f.set_user(ADMIN)
        row = self.get_article(name)
        if not self.approval_current(row):
            raise LoaderError(f"native approval of {name} did not take effect")
        return {
            "mode": "native",
            "audit_row": self._audit_name(name, ka.ACTION_APPROVED),
            "approved_hash": row["approved_hash"],
        }

    def _approve_admin(self, name: str, reason: str) -> dict[str, Any]:
        f, ka = self.frappe, self.ka
        row = f.db.get_value(
            ARTICLE, name, ["status", "title", "content", ka.APPROVED_HASH], as_dict=True
        )
        if not row or row.status != PUBLISHED:
            raise LoaderError(f"{name}: only a Published article can be approved")
        new_hash = ka.content_hash(row.title, row.content)
        # the same write as kb_approval.seed_approvals
        # (approval fields only, modified stamp untouched)
        f.db.set_value(
            ARTICLE,
            name,
            {
                ka.APPROVED_HASH: new_hash,
                ka.APPROVED_BY: ADMIN,
                ka.APPROVED_ON: f.utils.now_datetime(),
            },
            update_modified=False,
        )
        from ai_call_center import boundary

        log = boundary.log_action(
            action=ka.ACTION_APPROVED,
            result_code="ok",
            outcome="success",
            reason=reason,
            target_doctype=ARTICLE,
            target_name=name,
            allowed_diff={ka.APPROVED_HASH: [row.get(ka.APPROVED_HASH), new_hash]},
            details={"status": PUBLISHED, "loader": "azure_haven_kb_load", "approved_by": ADMIN},
        )
        return {
            "mode": "administrator",
            "audit_row": getattr(log, "name", None),
            "approved_hash": new_hash,
        }

    def approval_events(self, name: str) -> list[dict[str, Any]]:
        """The KB approval audit rows of one article, oldest first, as rollback reads them."""
        ka = self.ka
        rows = self.frappe.get_all(
            "AI Action Log",
            filters={
                "target_doctype": ARTICLE,
                "target_name": name,
                "action": ["in", list(ka.ACTIONS)],
            },
            # Frappe returns only the selected fields: "name" (the event id) must be selected too
            fields=["name", "action", "reason"],
            # newest first with name as the tiebreak, so the latest event is deterministic
            order_by="creation desc, name desc",
            limit_page_length=0,
        )
        kinds = {
            ka.ACTION_APPROVED: "approved",
            ka.ACTION_REVOKED: "revoked",
            ka.ACTION_INVALIDATED: "invalidated",
        }
        events = [{"id": r.name, "kind": kinds[r.action], "reason": r.reason or ""} for r in rows]
        return list(reversed(events))  # oldest first, as MemoryBackend returns them

    def _audit_name(self, name: str, action: str) -> Any:
        return self.frappe.db.get_value(
            "AI Action Log",
            {"target_doctype": ARTICLE, "target_name": name, "action": action},
            "name",
            order_by="creation desc",
        )


# --------------------------------------------------------------------------------------------------
# In-memory backend: the offline plan and the unit tests (same interface as FrappeBackend)


class MemoryBackend:
    """Simulates the parts of Helpdesk and kb_approval the loader uses.

    It is not a Frappe emulation.
    """

    def __init__(self, seed_legacy: bool = True) -> None:
        self.readonly = True
        self.articles: dict[str, dict[str, Any]] = {}
        self.categories: dict[str, str] = {}
        self.audit: list[dict[str, Any]] = []
        self.commits = 0
        self.writes = 0
        if seed_legacy:
            seeds = (
                ("Clinic: Hours and Location", PUBLISHED),
                ("Clinic: Appointment Policy", PUBLISHED),
                ("Clinic: Draft Seasonal Notice", "Draft"),
            )
            for n, status in seeds:
                self.articles[n] = {
                    "name": n,
                    "title": n,
                    "content": f"<p>{n}</p>",
                    "status": status,
                    "category": None,
                    "approved_hash": None,
                    "approved_by": None,
                    "approved_on": None,
                }
                if status == PUBLISHED:
                    self._set_hash(n, ADMIN)

    @staticmethod
    def content_hash(title: str | None, content: str | None) -> str:
        return kb.content_hash(title, content)

    def _set_hash(self, name: str, by: str) -> None:
        r = self.articles[name]
        r["approved_hash"] = self.content_hash(r["title"], r["content"])
        r["approved_by"] = by
        r["approved_on"] = "now"

    def _w(self) -> None:
        if self.readonly:
            raise AssertionError("write attempted in read-only (dry-run) mode")
        self.writes += 1

    def preflight(self, approver: str) -> dict[str, Any]:
        if approver != ADMIN:
            raise LoaderError(f"approver {approver!r} is not used by the offline simulation")
        return {
            "site": "memory",
            "warnings": ["offline simulation (no Frappe): planned against a legacy clinic seed"],
        }

    def list_articles(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.articles.values()]

    def get_article(self, name: str) -> dict[str, Any]:
        return dict(self.articles[name])

    def find_category(self, label: str) -> Any:
        return self.categories.get(label)

    def same_value(self, field: str, stored: Any, wanted: Any) -> bool:
        return bool((stored or "") == wanted)

    def approval_current(self, row: dict[str, Any]) -> bool:
        return bool(
            row
            and row["status"] == PUBLISHED
            and row["approved_hash"]
            and row["approved_hash"] == self.content_hash(row["title"], row["content"])
        )

    def was_revoked(self, name: str) -> bool:
        return any(a["action"] == "revoked" and a["name"] == name for a in self.audit)

    def ai_visible(self) -> list[str]:
        return sorted(n for n, r in self.articles.items() if self.approval_current(r))

    def search_probe(self) -> dict[str, Any]:
        return {"Azure Haven": sum(1 for n in self.ai_visible() if n.startswith(ID_PREFIX))}

    def commit(self) -> None:
        if self.readonly:
            raise AssertionError("commit attempted in read-only (dry-run) mode")
        self.commits += 1  # a commit of nothing is not a data write

    def rollback(self) -> None:
        pass

    def create_category(self, label: str) -> str:
        self._w()
        self.categories[label] = label
        return label

    def create_article(self, name: str, fields: dict[str, Any]) -> None:
        self._w()
        self.articles[name] = {
            "name": name,
            **fields,
            "approved_hash": None,
            "approved_by": None,
            "approved_on": None,
        }

    def update_article(self, name: str, fields: dict[str, Any]) -> None:
        self._w()
        r = self.articles[name]
        content_changed = any(r[k] != v for k, v in fields.items() if k in ("title", "content"))
        status_changed = fields.get("status", PUBLISHED) != PUBLISHED
        changed = content_changed or status_changed
        r.update(fields)
        if changed and r["approved_hash"]:
            r["approved_hash"] = r["approved_by"] = r["approved_on"] = None
            # the same reasons kb_approval.apply gives: an edit first, then a status change
            reason = "content_changed" if content_changed else "status_not_published"
            self._append_audit({"name": name, "action": "invalidated", "reason": reason})

    def set_status(self, name: str, status: str) -> None:
        self.update_article(name, {"status": status})

    def approve(self, name: str, approver: str, reason: str) -> dict[str, Any]:
        self._w()
        r = self.articles[name]
        if r["status"] != PUBLISHED:
            raise LoaderError(f"{name}: only a Published article can be approved")
        self._set_hash(name, approver)
        event = self._append_audit(
            {"name": name, "action": "approved", "reason": reason, "by": approver}
        )
        return {
            "mode": "administrator",
            "audit_row": event,
            "approved_hash": r["approved_hash"],
        }

    def _append_audit(self, entry: dict[str, Any]) -> str:
        """Append one audit row with its event id; rollback matches the loader's approval by it."""
        entry["id"] = f"LOG-{len(self.audit) + 1}"
        self.audit.append(entry)
        return str(entry["id"])

    def approval_events(self, name: str) -> list[dict[str, Any]]:
        """The approval audit rows of one article, oldest first (same kinds as FrappeBackend)."""
        return [
            {"id": a.get("id"), "kind": a["action"], "reason": a.get("reason", "")}
            for a in self.audit
            if a["name"] == name
        ]


# --------------------------------------------------------------------------------------------------
# CLI and entry points


def write_report_file(report: dict[str, Any], path: Path) -> None:
    """Write the report atomically: temp file, flush, fsync, then replace the old one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(report, indent=1, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class ReportJournal:
    """The load report file: one path, rewritten after every phase commit (``checkpoint``)."""

    def __init__(self, report_dir: str | None) -> None:
        self.report_dir = report_dir
        self._path: Path | None = None

    def path_for(self, report: dict[str, Any]) -> Path | None:
        if not self.report_dir:
            return None
        if self._path is None:
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            self._path = Path(self.report_dir) / f"kb-load-{stamp}-{report['run_id']}.json"
        return self._path

    def __call__(self, report: dict[str, Any]) -> None:
        path = self.path_for(report)
        if path is None:
            # a checkpoint without a file would silently journal nothing
            raise LoaderError("no report_dir: the recovery journal cannot be written")
        write_report_file(report, path)


def parse_extra_holds(text: str) -> dict[str, str]:
    holds: dict[str, str] = {}
    for item in filter(None, (part.strip() for part in text.split(","))):
        if not re.fullmatch(r"AH-KB-\d{3}", item):
            raise LoaderError(f"not an article id: {item!r}")
        holds[item] = "held by --exclude"
    return holds


def run(
    apply: bool = False,
    dry_run: bool = False,
    data: str = str(kb.DATASET),
    site: str = "",
    approver: str = ADMIN,
    exclude: str = "",
    legacy_status: str = "Draft",
    report_dir: str | None = None,
    offline: bool = False,
) -> dict[str, Any]:
    """Entry point for ``bench execute azure_haven_kb.load_kb.run`` and for main().

    Without ``apply=True`` (or with ``dry_run=True``) nothing is written. A live run requires
    ``report_dir`` (the recovery journal) and refuses before any write without it. Refuses to run
    when the dataset does not match the committed approved digest."""
    if legacy_status not in LEGACY_STATUSES:
        raise LoaderError(f"legacy_status must be one of {LEGACY_STATUSES}")
    live = bool(apply) and not dry_run
    if live and not report_dir:
        raise LoaderError(
            "apply needs report_dir: the recovery journal is written there; nothing was written"
        )
    dataset = kb.load_dataset(Path(data))
    try:
        kb.verify_digest(dataset)
    except kb.DatasetError as exc:
        raise LoaderError(str(exc)) from exc
    be: Any = MemoryBackend() if offline else FrappeBackend(site)
    journal = ReportJournal(report_dir)
    report = run_load(
        be,
        dataset,
        dry_run=not live,
        approver=approver,
        extra_holds=parse_extra_holds(exclude),
        legacy_status=legacy_status,
        checkpoint=journal,
    )
    path = journal.path_for(report)
    report["report_file"] = str(path) if path is not None else None
    # the final state. Not written when a checkpoint already failed: the journal is known to be
    # failing, and a second write would raise and hide the recorded load error.
    if path is not None and "journal_error" not in report:
        try:
            journal(report)
        except Exception as exc:
            if not report.get("failed"):
                raise LoaderError(
                    f"final journal write failed ({type(exc).__name__}: {exc})"
                ) from exc
            report["errors"].append(f"final journal write also failed: {type(exc).__name__}: {exc}")
    print(json.dumps(report, indent=1, ensure_ascii=False))
    if report.get("failed"):
        raise SystemExit(f"LOAD FAILED: {report['errors']}")
    return report


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="azure_haven_kb.load_kb",
        description=__doc__.split("\n")[0] if __doc__ else "",
    )
    p.add_argument("--data", default=str(kb.DATASET))
    p.add_argument("--site", default="", help="Frappe site name (required unless --offline)")
    p.add_argument("--dry-run", action="store_true", help="read-only plan (the default)")
    p.add_argument("--apply", action="store_true", help="write the changes")
    p.add_argument(
        "--offline",
        action="store_true",
        help="no Frappe: plan against a simulated legacy clinic site",
    )
    p.add_argument(
        "--approver",
        default=ADMIN,
        help="Administrator (default) or a KB approver user (native path)",
    )
    p.add_argument("--exclude", default="", help="comma list of extra article ids to hold back")
    p.add_argument("--legacy-status", default="Draft", choices=list(LEGACY_STATUSES))
    p.add_argument("--report-dir", default=None, help="write the JSON report into this directory")
    return p


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    if a.apply and a.dry_run:
        print("--apply and --dry-run are mutually exclusive", file=sys.stderr)
        return 2
    if not a.offline and not a.site:
        print("--site is required unless --offline is given", file=sys.stderr)
        return 2
    try:
        run(
            apply=a.apply,
            dry_run=a.dry_run or not a.apply,
            data=a.data,
            site=a.site,
            approver=a.approver,
            exclude=a.exclude,
            legacy_status=a.legacy_status,
            report_dir=a.report_dir,
            offline=a.offline,
        )
    except (LoaderError, kb.DatasetError, SystemExit) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
