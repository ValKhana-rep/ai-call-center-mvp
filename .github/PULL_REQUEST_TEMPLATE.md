## Purpose and scope

- Related issue/slice ID:
- What this PR changes:
- What is explicitly **out of scope**:
- Does it alter any deployed service, VM setting, GitHub hook/ruleset or workflow file? If yes, state authorization:

## Contract and security impact

- Affected API/event/entity contracts:
- Source-of-truth impact (CRM/booking/outbox):
- New tool capabilities or permission changes:
- Secrets, sensitive data, or external data egress changes:
- Idempotency/failure behavior:

## Evidence

- Final head SHA:
- Local validation commands + results:
- GitHub CI required checks + result URLs:
- Independent Claude reviewer A review: verdict / SHA / link:
- Independent reviewer B review: verdict / SHA / link:
- Findings remediated and retested (re-review after new commit):
- Screenshots/demonstration (only if UI affected):

## Checklist

- [ ] Single coherent PR; no unrelated features or workflow drift
- [ ] Existing native T3/TStack skills unchanged
- [ ] Fakes/synthetic data for unit tests; no host HOME credential leakage
- [ ] Format/lint/typecheck/test + required integration checks pass
- [ ] Permission, negative-path and retry tests included when applicable
- [ ] API/docs/ADR changed where behavior changed
- [ ] No new secrets or unauthorized workflow-file permissions
- [ ] Both independent reviews and CI address exact final head SHA
- [ ] Merge option follows current native full-send/full-stop policy

## v1.1 traceability and gate readiness
- Requirement/test IDs (document 11):
- Dependency slices and upstream pin/license evidence:
- GATE-00 evidence reference:
- Author/implementer identity; neither mandatory reviewer authored changes:
- Protected action / direct CRM bypass / uncertain outcome tests (if affected):
- [ ] All required checks and valid independent verdicts on exact final SHA; stale/missing/malformed verdict blocks merge
- [ ] No unapproved scope deviation; current acceptance evidence status recorded
