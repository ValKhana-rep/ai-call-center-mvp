# Agent instructions

This repository follows the ValKhana development workflow. Load the
`valkhana-workflow` skill for roles, lifecycle and tooling. The rules
below are mandatory here even if that skill is unavailable.

## Project

Single-business, synthetic-data AI call-center MVP and ValKhana PR-workflow
pilot. The specification lives in `docs/` (from the v1.2 pack, imported by DOC-01).
Architecture v1.3 approved 2026-11-29; authorized: M1′
(ARCH-01, FND-01 prep without product hosting, WF-02, FND-02). Product hosting and hardware-dependent tests wait
for explicit owner confirmation that the product host (the "product host", owner-confirmed 2026-12-02 as the same machine) is ready. Never host the product on AWS VMs. Paid services stay
prohibited; the earlier D5 OpenRouter credit-purchase exception is superseded by the owner decision of 2026-12-02 (no paid billing, auto-recharge or credit purchase without new explicit owner approval); D4 uses the
LiveKit Cloud Build free tier.

- Synthetic data only. No real customer records, paid services or outbound messages.
- No unrelated ERP, accounting, payroll, inventory, multi-tenant infrastructure,
  production telephony or second employee workspace.

## Build and test

- Install: `uv sync --locked`
- Lint: `uv run ruff check . && uv run ruff format --check .`
- Typecheck: `uv run mypy`
- Test: `uv run pytest`
- Docs: `uv run python scripts/check_md_links.py`
- Required CI check: `ci` (`.github/workflows/ci.yml`). It runs on every PR to
  `main` with no path filter; Python steps run once `pyproject.toml` exists.

## Pull requests

- Every PR needs an independent reviewer A review and an independent
  reviewer B review of the exact current head SHA. The implementing model
  never reviews its own change. New commits require fresh reviews.
- No reviewer substitution, except the fallback reviewer fallback in the merge policy (only when reviewer B returns
  a usage-limit error). If a mandatory reviewer or gate is otherwise unavailable, keep the PR not-ready
  and report.
- Blocking findings must be resolved and required CI must pass.
- Never bypass branch protection or use admin merge.
- Changes under `.github/workflows/**` are pushed only through the owner-controlled
  credential/process and kept separate from feature PRs. Never elevate an agent
  token's workflow permission.

### Pre-PR checks and merge queue

- Pre-PR checks run on the ValKhana Main VM, never on the owner's laptop. Commit first:
  step c scans the committed HEAD.

  ```sh
  ~/prepr/prepr-check.sh <repo-dir> [base-ref]   # base-ref defaults to origin/main
  ```

- The steps mirror the CI `root-checks` job:
  - a) `ruff format --check`
  - b) `ruff check` (ruff pinned to the version in `uv.lock`)
  - c) gitleaks 8.30.1 over the PR range plus the HEAD tree, using the CI config
  - d) the root pytest suite, single worker, `umask 022`
- Result is PASS or FAIL. PARTIAL means everything passed except the Chrome-only node
  fake-room suite (`tests/test_harness_node_suite.py`), which is not run on Main;
  GitHub CI runs it.
- Memory limit on Main: at most 2 working agents at once, and single-worker tests.
- Frappe test shards and the image build run only on GitHub CI.
- The PR body needs a `## Validation` heading. Put the pre-PR script summary there and,
  for changes that deploy to the Hub, Hub Preview evidence (command output or
  screenshots). Preview first, then Demo.
- Merge queue: `main` uses a GitHub merge queue (squash). After the required review and
  green CI, add the PR with:

  ```sh
  gh-valkhana pr merge <N> --squash --match-head-commit <SHA>
  ```

  CI re-runs on the `merge_group` ref, so no manual rebase is needed. Never use `--admin`.
- No shared CI test-list edits: Frappe test modules and their test-count floors are
  discovered automatically (`scripts/ci_frappe_shards.py`). Timing hints in
  `ci/frappe_timing_hints.json` are optional; that file lands with PR #129.
- Test literals must never look like keys: gitleaks scans every commit in the PR range.

## Merge policy

Merge policy (owner decision 2026-12-02): **Full Send** for the approved MVP integration queue. A PR may
be merged autonomously (squash, `--match-head-commit <reviewed sha>`, through branch protection, never
admin override) only when:

- both required independent reviewers (reviewer A and reviewer B; fallback reviewer at medium only
  when reviewer B returns a usage-limit error) pass the exact current head;
- all mandatory deterministic CI checks pass;
- reviewer findings are reconciled;
- no unresolved owner decision remains;
- no new security limitation requires explicit acceptance;
- no unauthorized scope expansion;
- no additional expenditure;
- any new commit or re-sync has received the required exact-head reviews.

Failed mandatory reviews are never waived autonomously, and reviewers are never substituted to obtain a
favourable verdict.

**Full Stop** (the owner merges or decides) remains for: material changes to security or authorization
policy; acceptance of new material security limitations; architectural changes outside the approved MVP;
infrastructure or credential permission changes; additional financial commitments; destructive
operations outside existing authorization; final MVP acceptance.

Gate-test PRs on disposable branches are never merged.

## Public communication

- Never post outside this repository without explicit owner approval of
  the final text.
