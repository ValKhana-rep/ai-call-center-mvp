# Azure Haven knowledge base (US dollars)

Reviewed copy of the Azure Haven helpdesk knowledge base, used by the AI receptionist through
`ai_call_center` (`kb.search_kb`). All facts are fictional and synthetic.

Owner rulings in force (2026-12-17): prices are **US dollars** (`US$`, never converted, shown exactly as
the website shows them); the boardroom capacity is **20**; the voice agent is the Azure Haven AI
receptionist, which is an AI assistant and has no persona name.

## Files

| File | Purpose |
|---|---|
| `articles.USD.json` | The 71 articles. Every price is `US$<amount>`. `usd_transform` records each change made to the source DRAFT. |
| `price_snapshot.json` | Committed copy of the website price table (`content/site-data.mjs`, commit `f41c4b8` of the website repository). The tests read this file, never the website repository. |
| `approved_kb.sha256` | Digest of the articles the loader publishes (see below). |
| `kb.py` | Pure Python checks: dataset rules, price parity, boardroom and clinic rules, the digest. No Frappe import. |
| `load_kb.py` | Frappe loader (HD Article and category, approval, unpublish of everything else) with an in-memory backend for offline plans. |
| `rollback_kb.py` | Restores the statuses and approvals recorded in a load report (dry run by default). |
| `__init__.py` | Package marker. |

Tests: `tests/test_azure_haven_kb.py` (runs offline in the repository suite).

## Held articles

`kb.HELD` lists the articles the loader does not publish, with the open decision that holds each one:

- AH-KB-005: placeholder phone number +1 (876) 000-0000 (WI-12). Stays held; it is mutually exclusive with
  AH-KB-070, so only AH-KB-070 answers the phone question.
- AH-KB-067: how the agent describes the website chat (Wren). Owner decision open.
- AH-KB-068: synthetic cancellation rule for non-stay items. Owner decision D-03 open.

AH-KB-069 (currency) is loaded: the owner's USD ruling resolves its hold.
AH-KB-070 (front desk number +1 (876) 555-0100, synthetic; D-02) and AH-KB-071 (emergency and safety on
property) are loaded: the owner approved both on 2026-12-18 (owner ruling 2026-12-18, emergency number),
recorded as `publish_hold_resolution` in the dataset. The paired safety-routing change (D-05) is code and
is not covered by this approval.

Result: 68 articles are loaded and approved. The agent answers the front desk number from AH-KB-070 and
the emergency steps from AH-KB-071.

## Checks

```
cd scripts/acceptance
python -m azure_haven_kb.kb --verify    # dataset rules, price parity, boardroom 20, digest; exit 0 = pass
python -m azure_haven_kb.kb --digest    # digest of the currently loaded articles
```

The digest covers each loaded article as `id<TAB>sha256(len(title):title+content)`, sorted by id, joined
with newlines and hashed again. The same content hash as `ai_call_center.kb_approval.content_hash`.
`load_kb.run` refuses to run when the dataset does not match `approved_kb.sha256`.

To change approved text: the owner approves the change, edit `articles.USD.json`, then rerun `--digest`
and replace the first line of `approved_kb.sha256`. The tests fail until both agree.

## Loading (Hub step, not run here)

The live reload is a later Hub step. Run a dry run first, then the apply, with the placeholders filled
in by the operator. Do not run these from this repository checkout.

```
cd <BENCH_SITES_DIR>
PYTHONPATH=<RELEASE_TREE>/scripts/acceptance bench --site <SITE> execute azure_haven_kb.load_kb.run --kwargs "{'apply': False, 'report_dir': '<REPORT_DIR>'}"
PYTHONPATH=<RELEASE_TREE>/scripts/acceptance bench --site <SITE> execute azure_haven_kb.load_kb.run --kwargs "{'apply': True, 'report_dir': '<REPORT_DIR>'}"
```

The report lists names and counts only. It records the previous status of every article it unpublishes,
and for each article that had an approval, the approved content hash (`prior_approved_hash`) and whether
it matched the pre-load title and content (`prior_approval_matched`); a mismatch is also a warning.

The report is a recovery journal. A live load (`apply`) requires `report_dir`; without it the load refuses
before any write. The loader writes the initial journal state (empty `journal`, temp file, flush, fsync,
replace) before the first change; if that write fails, nothing is written. Each phase the loader commits
(`categories`, `articles`, `approvals`, `unpublish`; the articles phase commits twice only when at least one
article is inserted) appends one entry to `journal`, and the report file is rewritten the same way right
after each commit. If a journal write fails after a commit, the load stops at once: no later phase runs,
and the error names the last journaled phase. A load that fails part-way therefore leaves a report that
lists exactly the journaled phases. A crash in the instant between a commit and its journal write leaves
that one step unrecorded; check the site before rolling back an interrupted load.

## Rollback

`rollback_kb.py` undoes an applied load from its `kb-load-*.json` report. The report may be complete,
partial or failed: only the phases in its `journal` are undone, in reverse order (`unpublish`, `approvals`,
`articles`, `categories`). A report without a journal (written before journaling existed) is refused.

- `unpublish`: each article goes back to its previous status. An article that was Published and approved
  by Administrator before the load gets the approval back only when its current title and content still
  hash to the recorded `prior_approved_hash` and that hash matched at load time. Otherwise the article is
  not written at all: its status and approval stay as they are (a staff republication keeps its
  approval), and it is listed under `content_changed` with the reason.
- `articles`: each article the load created goes to Draft; each updated article goes back to its previous
  status. Title, content and category changes are reported, not reverted.
- `categories`: the categories stay (listed under `categories_left_in_place`).
- `approvals`: the load's approvals have no revoke path here. For each Published article the CURRENT
  approval record decides, not the status. It is `approval_left_in_place` only when it is still the loader's
  own approval (same approver and hash, still valid, and the latest approval event is the one the load
  journaled). A journal entry without the hash or event id goes to `approval_other`. Otherwise the latest
  approval audit row says why:
  `approval_invalidated_by_edit` (a content edit cleared it), `approval_revoked_by_staff`, or
  `approval_replaced_by_staff` (a staff approval stands now). Anything else is `approval_other`.

Nothing is deleted. An article whose status changed since the load is left alone (`skipped_changed`), and
an approval that staff revoked after the load is not re-approved. Administrator is the named principal.
Dry run is the default; `--apply` writes and commits each undone phase; a second apply changes nothing.

```
cd scripts/acceptance
python -m azure_haven_kb.rollback_kb --site <SITE> --report <LOAD_REPORT>            # plan
python -m azure_haven_kb.rollback_kb --site <SITE> --report <LOAD_REPORT> --apply    # write
```

## Names and titles

Only `:` in an article name (its id, such as `AH-KB-013`) is refused. The loader refuses the whole
dataset while an id contains one, and writes nothing. Helpdesk's search index keys each document as
`HD Article:<name>` and splits on `:` (`search.py`), and HD Article autonames by hash, so the id is
what must be colon-free. Titles may contain `:` (the committed titles do, in 55 articles); the title is
kept unchanged in the indexed `subject` field and covered by the approved digest.

## Not covered here

- The approved-content hash is computed on the dataset text. The Frappe-side hash is computed on the
  sanitized stored text (`approval_current`), so a sanitizer change would show up as a re-approval.
- Preflight wiring: `python -m azure_haven_kb.kb --verify` is the check preflight can call.
