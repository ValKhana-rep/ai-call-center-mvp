# 07 — ValKhana PR Workflow Validation Plan

## Objective

Use this real MVP as a **controlled acceptance workload for the existing PR workflow**. The workflow itself is not the development target and should not be rewritten. Preserve native T3/TStack skills and existing controls. This plan describes evidence to collect for each application PR; it does not assert current GitHub ruleset settings without live admin verification.

## Required independence and merge policy

- **Independent Opus exact-head review:** one independent Claude Opus code/security review by a subagent that did not author the PR, of the exact final head SHA, started after the `root-checks` job passes on that head (AGENTS.md merge policy).
- **Deterministic gate:** relevant GitHub Actions CI/tests on exact PR head SHA.
- **Re-review:** a new commit invalidates previous verdicts for merge gating; the review and CI must be refreshed for the latest head.
- **Merge:** owner decision 2026-12-02: Full Send for the approved MVP integration queue, under the conditions and the Full Stop list in the AGENTS.md merge policy (squash with the reviewed head SHA pinned, through branch protection, never admin override). The owner merges or decides the Full Stop cases.
- **Independence:** the Opus exact-head reviewer is independent of the implementation; it may not author changes in the reviewed PR. There is no reviewer substitution (AGENTS.md): if the reviewer model authored the change or the review is unavailable, the PR stays not-ready and the situation is reported to the owner, who decides how to proceed; no same-author opinion or ad hoc waiver satisfies this gate.
- **Blocking standard (owner decision 2026-11-30):** a finding is blocking only if it would cause (a) a security or correctness failure, (b) a broken `main` or CI, (c) an implementing slice building the wrong thing even after applying the precedence rule, or (d) a conflict with a governance rule (AGENTS.md / this document) or an owner decision. Every blocking finding names its criterion. All other findings are reported as non-blocking and recorded as follow-ups or open-contract items; they do not prevent a PASS. The Opus exact-head review remains required.
- **Human supervision:** final exception and waiver decisions remain owner-controlled.

## Review convergence (owner decision 2026-12-01)

Adopted by the owner on 2026-12-01 ("Development Efficiency Correction") to make review rounds converge. It changes **what** a review round concentrates on, not **whether** a gate applies. These stay non-negotiable:

- one independent **Opus exact-head review** of every PR;
- exact-head verdict: the verdict names the exact final head SHA, and a new commit needs a fresh verdict;
- deterministic CI (required check `ci`) green on that same head;
- reviewer independence: the implementing model never reviews its own change;
- no reviewer substitution (AGENTS.md);
- the AGENTS.md merge policy (Full Send conditions; owner merges or decides the Full Stop cases);
- integration-first and reuse-first development (document 14).

Rules:

1. **First review is comprehensive.** The Opus exact-head review's first round assesses the whole relevant change and lists **all** material findings at once in one consolidated verdict.
2. **Later reviews concentrate on the delta.** Round 2 and later are delta reviews of the same PR. They check, in this order: (a) the previous blocking findings; (b) the remediation changes; (c) regression risks the remediation introduced; (d) the effect of the changes on the approved requirements as a whole. The review still returns an independent verdict on the exact final head.
3. **New findings in unchanged code.** A new finding in code that the remediation did not change blocks only if it shows a concrete security or correctness failure that affects acceptance (blocking criterion (a) above, applied to the slice's acceptance list, document 12 §7). Optional hardening, speculative concerns, unrelated pre-existing issues and preferences are recorded as non-blocking follow-ups (PR body, owning slice's OC item or document 12 OC-22).
4. **No reopening without new evidence.** An issue already resolved in an earlier round is not reopened unless new material evidence is presented.
5. **Disputed findings go to triage.** Before remediation, a separate **Opus triage delegate** classifies the review's findings against the blocking standard as *fix now*, *defer* (with the owning slice or follow-up) or *reviewer mistaken* (with the evidence). Triage informs remediation and the next review; it never replaces or overrides the mandatory Opus exact-head verdict, and the reviewer may maintain a finding on the next exact head. The owner decides any remaining dispute.
6. **Review effort and timing.** Mandatory reviews run at **Medium** effort on **finalized** implementation heads. A head that is known to be intermediate (more commits already planned before the next review) is not sent for review.
7. **Optional pre-review.** For complex or security-sensitive functionality, an independent pre-review or targeted design assessment may be run before implementation when the risk justifies it. It is not an additional mandatory gate for every PR and does not replace the mandatory Opus exact-head verdict.
8. **product host evidence.** The product host runs one heavy workload (image build, live stack proof) at a time. An image build or live proof is repeated only when a change invalidates the relevant evidence or the acceptance criteria require it; a proof whose inputs are unchanged is not repeated mechanically. The PR body states which proofs were re-run and why the others still apply. CI is unchanged: `ci` runs on every head.
9. **Finite coverage is not a waiver.** A slice's closed acceptance list (document 12 §7) defines what completion means. It never permits ignoring a demonstrated security vulnerability or correctness failure that invalidates the slice; such a finding blocks under rule 3 even when it lies outside the listed items.

**PR body duties** (with document 12 §6 and §7): state the slice's closed acceptance list or link to it; list which edge-path checklist entries apply and how each is covered (test name, product host proof or recorded residual risk); every statement must be true for the exact head (checklist entry E-15). Delivery metrics: [below](#delivery-metrics).

## Do not weaken the gate for convenience

- Never modify the Full Send and Full Stop merge skills or build a parallel merge authorization system.
- Do not enable GitHub `Workflows: Read and write` on the VM agent PAT merely to push a PR that edits `.github/workflows/**`.
- For PRs touching protected workflow files, use a trusted owner-controlled GitHub credential/process, such as Windows `gh`, while preserving the VM token's reduced scope.
- Do not use `--no-verify` as the routine answer to a failing hook; repair lint/typecheck or explicitly document a narrowly authorized exception with compensating tests.
- Do not infer CI green from local tests; record the actual GitHub check run/status.
- Do not merge a PR based on reviewer output for an outdated commit SHA.

## Per-PR state machine

```mermaid
flowchart TD
  A[Local implementation and tests] --> B[Push branch and open PR]
  B --> C[Deterministic GitHub CI]
  B --> D[Independent Opus exact-head review]
  C --> F{All pass on same head SHA?}
  D --> F
  F -->|No, remediation commit| G[Fix and push new commit]
  G --> C
  G --> D
  F -->|Yes| H{Merge mode}
  H -->|Native full-send| I[Conditional automatic merge]
  H -->|Native full-stop| J[Human merges in GitHub UI]
  I --> K[Post-merge verification]
  J --> K
```

## Test the PR gate deliberately (non-destructive)

| Gate test | Safe action | Required observation |
|---|---|---|
| G-01 Docs-only PR | Add/revise documentation | Reviews and CI gate where applicable; no false merge |
| G-02 Code PR | Add a small passing endpoint and unit tests (history: exercised in Phase 0 by APP-01's FastAPI health endpoint, now retired per D2) | CI + Opus exact-head review pass; merge per policy |
| G-03 Regression PR | Add failing unit test in disposable branch, do **not** merge | CI blocks merge; fix and retest |
| G-04 Reviewer finding | Introduce identifiable non-secret test flaw in isolated PR | Review finding blocks until addressed |
| G-05 Fresh-commit check | Add a new fix commit after prior verdicts | Old approvals not accepted as current |
| G-06 Workflow-permission check | Owner-authorized disposable branch/repo; attempt harmless workflow-file push with restricted agent credential, then clean up; actual workflow change only by trusted owner | Observe denied push; protected base unchanged (**APPROVED by the owner; recorded PASS on Desktop and product host, Main out of scope.** Run once on an owner-authorised disposable branch with the credential the agents actually push with, and treat a successful harmless workflow-file push as a real FAIL. Evidence: document 11 (not included in this export), G-06 run record.) |
| G-07 Merge mode selection | Two eligible non-critical PRs, one each mode | Observe actual full-send conditional merge and full-stop manual GitHub UI merge; each exact-head gate green |
| G-08 Secret scanning | Use safe synthetic secret fixture/known dummy identifier (never real token) | Scanner/test flags fixture where configured |

**Do not inject intentional defects into production branches or actual deployed T3 code.** Use isolated branches; do not weaken protected rules to make a gate test pass.

## Review artifacts to retain

- PR URL, number, base and head SHA; purpose and changed paths.
- Local test command output and result; GitHub CI run/check URLs.
- Independent reviewer identifiers, model/version, verdict, findings, and head SHA reviewed.
- Reconciliation notes and new run evidence after each fix.
- Merge decision: full-send vs full-stop, status conditions, merge commit SHA and post-merge check.
- Exceptions, if any, with risk, rationale, approver and expiry.

## Delivery metrics

Updated at each merge (and for an open PR when it becomes merge-ready). Sources: the PR's verdict-record comments, commits and GitHub timestamps (`gh pr view <n> --json createdAt,mergedAt,commits,comments`); the PR body where no verdict-record comment exists. "Review rounds" counts reviewed heads with a recorded verdict (a head reviewed more than once counts once). "Open → merge-ready" is wall-clock time from PR creation to the comment that records the PASS verdict on the final head; it includes owner-decision waits and reviewer usage-limit pauses. Blocking counts are as reported by the Opus exact-head review per round, not de-duplicated across rounds. Anything not established from these sources is marked "not recorded".

| PR | Slice | Review rounds | Open → merge-ready | Merged | Material defects found by review |
|---|---|---|---|---|---|

Not counted as review defects: issues found by CI or the product host proof before review (e.g. PR #14 `472955c` snapshot-isolation replay failure, `8354ce6` dropped throttle log line).

## PR design rules

- Small coherent diffs; tests alongside implementation.
- No external production writes during unit tests; use fakes/synthetic databases.
- New dependencies require license, integrity, pin and purpose review.
- Code paths that depend on user `HOME`/real tools must be hermetic in tests; don't read the VM's real credentials/config.
- Document which checks ran and did not run. Never represent partial passes as complete green.
- Keep workflow changes separate from ordinary feature PRs.

## GitHub administrative prerequisites

Before relying on the gate, the owner or authorized administrator must verify current branch protection/rulesets, required checks, reviewer integration, current auto-merge setting, branch deletion policy and any stale webhook state. Previous references to ruleset `27868386` or specific webhook conditions may be outdated; do not modify them solely from this document.

## Early checkpoint

All of the evidence below except the final accepted PR is expected by the end of **Phase 0** (document 06): DOC-01, APP-01 and APP-02 plus disposable-branch gate tests. The owner reviews it and the measured PR cycle time before the full MVP backlog continues.

## The pilot is successful when

At least one docs-only PR, one feature PR, one deliberate CI-fail/fix sequence, and one reviewer-finding/fix sequence have reproducible evidence; both native modes are actually exercised on eligible non-critical PRs, and the final accepted PR is merged through its selected native mode with the independent Opus exact-head PASS verdict and green CI on the exact final SHA. Independent reviewer failures must fail closed.

## GATE-00 — repository readiness (before DOC-01)
Record authorized repo/base, required check names and trusted workflow provenance, current ruleset/branch protection, the Opus reviewer integration and credential scopes, head-SHA binding, native merge mode availability and admin read of relevant hook state. Confirm base CI exists and docs-only changes produce required checks (no indefinitely skipped gate). If absent, owner must authorize separate trusted bootstrap, verify policy and test it before opening DOC-01. No permission elevation, hook change, automatic admin action or new merge framework is authorized by this pack. No unverified claims about live settings. Ordinary app PRs do not alter PR infrastructure.

## Additional negative gate tests
| ID | Controlled stimulus | Expected evidence |
|---|---|---|
| G-09 | Reviewer unavailable/timeout/malformed verdict | Missing valid verdict blocks merge; no synthetic PASS |
| G-10 | Exact-head FAIL verdict | Merge blocked until remediation and a fresh PASS |
| G-11 | Old CI result after new head | Stale SHA rejected; review and CI refreshed |
| G-12 | Two rapid head updates while review running | Only final head eligible; late prior verdict ignored |
| G-13 | Duplicate/delayed delivery, if existing integration supports safe simulation | No duplicate merge, stale head ignored; otherwise record `UNSUPPORTED` and owner-approved evidence method. **Amended 2026-12-03 (owner decision):** G-13 is recorded `UNSUPPORTED`. The alternative assurance is the existing G-05, G-11 and G-12 evidence plus exact-head merge pinning; G-13 is never described as passed, and nothing is built. Merge gates are not weakened. |
| G-14 | Self-authored review attempt | Not accepted as independent; no substitution — PR stays not-ready and is reported to the owner, who decides how to proceed (AGENTS.md) |

Use isolated branches/synthetic fixtures and existing observability only; no destructive experiments against real deployed T3. Record actual gate evidence and distinguish test result from expectation. Exceptions never waive mandatory CI or independent review. All relevant G tests required before final acceptance; G-13 conditional on safely available mechanism, record limitation instead of building new infrastructure.
