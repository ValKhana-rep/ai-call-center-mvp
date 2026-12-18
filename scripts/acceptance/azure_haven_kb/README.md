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

- AH-KB-005: placeholder phone number, mutually exclusive with AH-KB-070.
- AH-KB-067: how the agent describes the website chat (Wren). Owner decision open.
- AH-KB-068: synthetic cancellation rule for non-stay items. Owner decision D-03 open.
- AH-KB-070: fictional front-desk number. Owner decision D-02 open.
- AH-KB-071: synthetic safety steps. Owner approval and the safety-routing change (D-05) open.

AH-KB-069 (currency) is loaded: the owner's USD ruling resolves its hold.

Result: 66 articles are loaded and approved. Until D-02 is decided the agent has no phone answer, so it
offers a ticket or the website.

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

The report lists names and counts only. It records the previous status of every article it unpublishes.

## Rollback

`rollback_kb.py` undoes an applied load from the `kb-load-*.json` report. It restores the previous status
of every article the load unpublished or updated, puts the articles it created back to Draft, and approves
again (as Administrator) the Published articles that were approved before. It never deletes. It refuses a
dry-run or failed report, leaves an article alone when its status changed since the load, and names
Administrator as its principal. Title and content changes made by the load are reported, not reverted.
Dry run is the default; `--apply` writes; a second apply changes nothing.

```
cd scripts/acceptance
python -m azure_haven_kb.rollback_kb --site <SITE> --report <LOAD_REPORT>            # plan
python -m azure_haven_kb.rollback_kb --site <SITE> --report <LOAD_REPORT> --apply    # write
```

## Names and titles

Article names and titles must not contain `:` (Helpdesk search splits ids on `:`). The loader refuses
the whole dataset while any name or title has one. The committed titles still use `Topic: detail` in 55
articles, so the live load is blocked until the owner approves retitled text (a change to the approved
digest, not made here).

## Not covered here

- The approved-content hash is computed on the dataset text. The Frappe-side hash is computed on the
  sanitized stored text (`approval_current`), so a sanitizer change would show up as a re-approval.
- Preflight wiring: `python -m azure_haven_kb.kb --verify` is the check preflight can call.
