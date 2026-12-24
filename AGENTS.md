# Agent instructions

This repository follows the ValKhana development workflow. Load the
`valkhana-workflow` skill for roles, lifecycle and tooling. The rules
below are mandatory here even if that skill is unavailable.

## Project

Single-business, synthetic-data AI call-center MVP and ValKhana PR-workflow
pilot. The specification lives in `docs/` (from the v1.2 pack, imported by DOC-01).
Architecture v1.3 approved 2026-11-29. Preview, then Demo, run on the product host; the deployment rules
are in the project profile. Never host the product on AWS VMs. Paid services stay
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
- Retired terms and drive paths: `uv run python scripts/check_retired_terms.py`
- Frappe test isolation: `uv run --no-project --python 3.14.10 python scripts/check_frappe_test_isolation.py`
- Required CI check: `ci` (`.github/workflows/ci.yml`). It runs on every PR to
  `main` with no path filter. It runs the `root-checks`, `frappe-tests`, `image` and `agent` jobs,
  and the `ci` gate requires all of them.

## Project profile

The shared ValKhana rules read their project values from this table.

| Value | Setting |
|---|---|
| Fast check and required check | `root-checks` (fast), `ci` (required gate) |
| Pre-PR command | `~/prepr/prepr-check.sh <repo-dir> [base-ref]` |
| Where lint, tests and builds must not run | the owner's laptop, including node tests and one-line scripts |
| Code approved to run on the owner's laptop | none |
| Jobs in one PR run, runners available, PRs in CI at once | about 10 jobs per PR run, about 20 runners shared, 2 PRs in CI at once (3 when jobs start within about 5 minutes) |
| Security files (clearance needed) | names with auth, permission, secret, credential or role, plus guards, tokens, redaction and session code |
| Full Stop paths | `.github/`, `deploy/`, `AGENTS.md`, `CLAUDE.md`, `SECURITY.md`, and files with auth, permission, secret, credential or role in the name; each needs `FULL STOP OK #<n> at <full sha>` quoting the owner's approval |
| Sensitive areas (external review before merge) | customer data, booking writes, staff handoff, what the AI may do, public endpoints |
| Environments | Preview, then Demo, on the product host; some files there are made by hand and listed in the deployment runbook the coordinator keeps |
| Deployment mode | One window for the work already planned on 2026-12-22 (owner, 2026-12-22: "fullsend all remaining work"), in as many deployment rounds as that work needs. Later work needs Preview and Demo evidence per PR, unless the owner approves another window. |
| Who may dismiss code-scanning alerts | the owner only; agents never dismiss alerts |
| Spend rules | no paid service, credit or auto-recharge without explicit owner approval |
| Parked by the owner | live test calls and their keys, spending limits at the AI providers, data-protection registration, legal advice, telephony provider |

## Pull requests

- Merge needs ONE independent Opus exact-head review (PASS on the exact head SHA), green
  required `ci`, and no open owner decision. The implementing model never reviews its own
  change.
- External models (e.g. Sol, Gemini Hydrogen) give feedback only, after the work is done.
  They never replace the Opus review and never block a merge on their own. Two coordinator
  gates apply before review starts:
  - Sensitive areas (see the project profile): `SOL CLEAR #<n> at <full sha>` for the head. A new
    product-code head needs a new one. Only a serious finding that the coordinator has confirmed
    in the code holds the PR (`SOL HOLD`), until it is fixed on the head being merged. Docs-only,
    wording-only and test-only PRs are exempt. If the external model is unavailable, the PR goes
    on without its review and the report says so.
  - Security files: `SOL CLEAR #<n> at <full sha>` for the exact head, always, also when the
    external model is unavailable (the coordinator then reads the change itself).
  - A clearance never carries over to a new head.
- No reviewer substitution: a missing review is never a PASS. Keep the PR not-ready and report.
- Verdicts are PASS, FAIL, INCOMPLETE or STALE. A PASS never carries to a newer head;
  that is STALE and needs a fresh review.
- Blocking findings must be resolved and required CI must pass.
- Never bypass branch protection or use `--admin`.
- Changes under `.github/workflows/**` are pushed only through the owner-controlled
  credential/process and kept separate from feature PRs. Never elevate an agent
  token's workflow permission.
- Changelog: add `changelog.d/<branch-slug>.md` (see [changelog.d/README.md](changelog.d/README.md)); never edit CHANGELOG.md in a normal PR.
- A PR that changes `.github/workflows/acc-lane.yml` or `agent/lane/` updates
  `.claude/skills/verify-acc/` in the same PR.

### PR scope and review flow

- PR size: about 400 changed lines of product code, with one acceptance criterion per PR.
  Tests, documents, generated files and lockfiles do not count. A larger PR says why in one
  line of its text (owner decision 2026-12-23). The implementation brief carries its acceptance criteria
  and any accepted limitations (L-n).
- Start the exact-head review once the fast `root-checks` job passes on that head.
- Round 1 lists all findings at once. Round 2 and later are delta reviews (prior findings
  plus the interdiff from the last reviewed SHA), still with an exact-head verdict.
- A new blocker must name the requirement, scenario and impact. Deferred and polish items
  (POLISH-BACKLOG P-n/L-n) are not re-raised.
- Record each verdict as one PR comment: `PASS|FAIL <sha> round N — <one-line reason>`.
  No secrets, IPs, hostnames or private paths.
- Before a PR is queued, it has the comment `PASS <full sha> round N` for its exact head.
- Merge queue: BEHIND is never a reason to rebase. Rebase only on DIRTY/conflict.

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
  - e) `uv run mypy` (same as the CI `root-checks` Typecheck step)
  - f) `uv run python scripts/check_md_links.py` (same as the CI `root-checks` step "Markdown relative-link check")
  - g) agent `ruff check` and `ruff format --check`, with the agent's own config
  - h) agent `mypy` and `pytest`, single worker
- Result is PASS or FAIL. PARTIAL means everything passed except the Chrome-only node
  fake-room suite (`tests/test_harness_node_suite.py`), which is not run on Main;
  GitHub CI runs it.
- Memory limit on Main: at most 3 working agents at once, back to 2 after any out-of-memory
  kill; at most 2 pre-PR checks at once, with single-worker tests.
- By default nothing runs on the owner's laptop, one-line scripts included. If a project's design
  needs its own code to run there, the coordinator asks the owner once for that project. The owner
  approves or rejects it. An approval is recorded in the project profile and covers only what the
  owner approved.
- Frappe test shards and the image build run only on GitHub CI.
- The PR body needs a `## Validation` heading. Put the pre-PR script summary there and,
  for changes that deploy to the Hub, Hub Preview evidence (command output or
  screenshots). Preview first, then Demo. Exception, only for work covered by a window in the
  project profile: nothing merged deploys before the window, the PR says what was not run live,
  and the window's Preview and Demo evidence covers the frozen commit.
- Merge queue: `main` uses a GitHub merge queue (squash). After the required review and
  green CI, add the PR with:

  ```sh
  gh-valkhana pr merge <N> --squash --match-head-commit <SHA>
  ```

  CI re-runs on the `merge_group` ref, so no manual rebase is needed. Never use `--admin`.
  The queue check timeout is 110 minutes.
- No shared CI test-list edits: Frappe test modules and their test-count floors are
  discovered automatically (`scripts/ci_frappe_shards.py`). Timing hints in
  `ci/frappe_timing_hints.json` are optional.
- Test literals must never look like keys: gitleaks scans every commit in the PR range.

## Merge policy

Merge policy (owner decision 2026-12-02): **Full Send** for the approved MVP integration queue. A PR may
be merged autonomously (squash, `--match-head-commit <reviewed sha>`, through branch protection, never
admin override) only when:

- the Opus exact-head review is PASS on the current head;
- required `ci` is green;
- review findings are resolved or logged;
- no unresolved owner decision remains;
- any `SOL CLEAR` or `FULL STOP OK` that the project profile requires exists for this exact head;
- no new security limitation requires explicit acceptance;
- no unauthorized scope expansion;
- no additional expenditure;
- any new commit or re-sync has a fresh exact-head review.

Failed mandatory reviews are never waived autonomously, and reviewers are never substituted to obtain a
favourable verdict.

**Full Stop** (the owner merges or decides) remains for: material changes to security or authorization
policy; acceptance of new material security limitations; architectural changes outside the approved MVP;
infrastructure or credential permission changes; additional financial commitments; destructive
operations outside existing authorization; final MVP acceptance. For the Full Stop paths in the project
profile, a `FULL STOP OK` that quotes the owner's approval records that decision.

Gate-test PRs on disposable branches are never merged.

## Public communication

- Never post outside this repository without explicit owner approval of
  the final text.

## Enforced rules

Rules a script or CI step enforces, not only documents. Each new check adds one row.

| Rule | Enforced by | Since PR |
|---|---|---|
| Docs name the review as one independent Opus exact-head review and use repo-relative paths; no retired review terms or local drive paths | `scripts/check_retired_terms.py` (`root-checks`) | #138 |
| Test asserts compare parsed fields, not a substring of `json.dumps` (DET001); no regex over source-file text in tests (DET002) | `scripts/check_test_determinism.py` (root-checks) | #139 |
| Frappe test classes that write cache keys or call the rate-limited Flow gate clean up or set their budget in the same class or a base class | `scripts/check_frappe_test_isolation.py` (`root-checks`) | #140 |
| On `pull_request` (enforced there only), from the merge-base with `origin/main` to HEAD: no test module's count may drop, no module may disappear, and no test identity (module, class, method) may be removed, renamed or moved, for the Frappe app's test modules and for the agent's `test_*.py` modules under `agent/tests` and `agent/lane` (named `agent.tests.test_x`), unless a commit in the PR has a `Test-removal: <module>: <reason>` trailer for that module (for a move, the old module) | `root-checks` step "Test floors" running `scripts/check_frappe_test_floors.py --event` | #141; identities #162; agent modules in this PR |

- Make operations idempotent: a rerun of a check, script or publish reaches the same state.
- Encode lessons in structure: a repeated mistake becomes a check, type or test whose message
  names the fix, not only a note.

Principles adapted from pstack principles (Lauren Tan), see valkhana-skills third-party notices.
