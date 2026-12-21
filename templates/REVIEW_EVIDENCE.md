# PR Review and CI Evidence — [PR number/title]

- Branch/base:
- Head SHA:
- Test/run environment:
- Changed paths:
- Deployment state affected? yes/no, evidence:

## Deterministic checks

| Check | Command / CI URL | SHA | Result |
|---|---|---|---|
| Lint/format | | | |
| Typecheck | | | |
| Unit | | | |
| Integration | | | |
| Secrets/security | | | |

## Independent verdict (one row per review round)

| Provider / model | Review reference | Reviewed head SHA | Findings | Final verdict |
|---|---|---|---|---|
| Opus exact-head review | | | | |

## Reconciliation and merge

- Remediation commits, if any:
- Fresh check/review evidence after each commit:
- Merge mode: native full-send / native full-stop
- Owner approval or exception record:
- Merge SHA and post-merge result:

## Independence and gate verification
- Implementer identity and reviewed head SHA:
- Reviewer independence confirmed (the reviewer did not author reviewed changes):
- GATE-00 evidence / required check names:
- Requirement/test IDs and PASS/FAIL/NOT RUN:
- Stale or missing verdict/check handling:
- Gate scenario ID, expected/observed outcome and evidence (if applicable):
- Native mode actually observed; protected-base state unchanged for negative tests:

## Acceptance evidence (when applicable)

- Run classification: `PROVISIONAL` (separate table; provisional results are not counted toward final acceptance) / `FINAL` (single integrated `main` SHA + `agent` SHA; evidence tied to a superseded revision is void).
- Minimum `Evidence tier` per scenario: `product-host live-attended` (owner present) for E2E-39, E2E-11 (warm-transfer leg), E2E-12, E2E-40, OC-8, and the Flow scenarios (E2E-16, E2E-17, E2E-18, E2E-34 Flow part); `product-host scripted` or better for all others unless explicitly scoped by an authorized owner decision (**Amended 2026-12-03 (owner decision):** E2E-09 mid-booking write failure is accepted as `DETERMINISTIC CI` evidence from `CI-site` (recorded separately from the normal successful booking path, which runs `LIVE`). Original main rule: product-host evidence required unless explicitly scoped out by an authorized owner decision. A `CI-site` or `product-host scripted` result must never be recorded as live acceptance. PASS is recorded only when every element has passing evidence at the required tier; otherwise FAIL / NOT RUN (or UNSUPPORTED where the traceability register allows).
- Human handoff (OC-8 / E2E-11): passes only when, tied to the **same call**, **both** server records (`AI Handoff Grant` consumed once, HD Ticket `transferred`, `TP Call Log` linked on the ticket) **and** in-person owner attestation of two-way intelligible audio after AI silence are recorded; otherwise report as not completed.

| Scenario / Gate ID | Group | Evidence tier (`CI-site` / `product-host scripted` / `product-host live-attended`) | Revision (`main` SHA / `agent` SHA) | Date/time (`America/Jamaica` · UTC) | Result (`PASS`/`FAIL`/`NOT RUN`/`NOT APPLICABLE`/`UNSUPPORTED`) | Records / Logs / Usage | Reviewer |
|---|---|---|---|---|---|---|---|
|  |  |  |  |  |  |  |  |
