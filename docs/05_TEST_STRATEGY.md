# 05 — Verification, CI and End-to-End Testing Strategy

Requirement and scenario IDs preserved; text re-expressed for v1.3 components or Slim ARCH-01 where noted (see CHANGELOG; document 14). The slice that owns each scenario is in document 11.

## Test pyramid

1. **Unit:** policies, method schemas, journal identity/fingerprint/replay, decision fallback, status handling, booking conflict logic and state transitions; no external services.
2. **Contract / app tests:** `ai_call_center` tests on a disposable Frappe test site (MariaDB, pinned frappe/erpnext/helpdesk/telephony) in CI; fakes for Gemini, OpenRouter, n8n and LiveKit; verify typed request/response/error envelopes and HTTP status mapping.
3. **Agent tests:** `agent/` pytest + `AgentSession` text-mode runs and `.judge()` evals against a fake or test-site `ai_call_center` (CI is text-mode only; no voice, no LiveKit Cloud minutes).
4. **Integration:** pinned service versions in a disposable environment: method authentication, Frappe permissions, Webhook HMAC, interop — Customer↔HD Customer sync (owner KB-TKT), Appointment↔Event (owner BOOK-03), TP Call Log links/visibility (owner CALL-01), each proven on the pinned CI site as that slice's merge precondition (FND-01 proves only CI install/test evidence). CI-site evidence first; product-host evidence when the owner confirms the product host (the "product host") is ready (D1).
5. **End-to-end:** browser LiveKit receptionist with real tool calls + one employee workflow in the Frappe workspace (Helpdesk/Desk) + one manager Flow request.
6. **PR gate:** formatting/lint/typecheck/tests/secret scan/diffs and one independent Opus exact-head review of the **exact tested head SHA**.

## Required scenarios

| Test ID | Scenario | Expected |
|---|---|---|
| E2E-01 | Anonymous question on opening hours | Only published KB answer; no customer lookup (tool level, P3: `test_kb_tkt1_approved_kb.py`, `test_kb_token_search.py`: approved current revision only, natural-language tokens, no native read of articles by the AI principal) |
| E2E-02 | Approved article unpublished | No draft/unpublished KB response |
| E2E-03 | Verified customer lookup | Correct Contact/Customer profile and recent activity |
| E2E-04 | Customer A requests customer B profile | Access denied, no existence leak |
| E2E-05 | Appointment slot available and confirmed | One committed Appointment + its calendar Event |
| E2E-06 | Requested slot unavailable | No booking, return actual alternative options |
| E2E-07 | Concurrent booking requests same slot | At most one success; other receives conflict |
| E2E-08 | Retried booking with same request ID | If still authorized and matching the logical request, returns same result; no duplicate |
| E2E-09 | Booking ↔ calendar-Event failure (BOOK-03): failure injected at the Appointment/Event transaction boundary (Event creation or Appointment write fails, or the process stops mid-transaction) during book/reschedule/cancel | Consistent outcome: Appointment and its Event commit together or neither does (no orphan Appointment or Event); the caller gets the truthful status (rejected/failed, or not-yet-final `unknown` with reconciliation), never a false booking confirmation; audited. (n8n/notification delivery failure is covered by E2E-13.) (scope at P2: the failure is injected into the calendar Event's `validate` during `book` only; reschedule/cancel and process-stop injection are not tested — docs/12 "BOOK-03 booking tools") |
| E2E-10 | Repeat unresolved complaint | HD Ticket created/updated with correct priority and AI summary (tool level, P3: `test_kb_tkt2_tickets.py`, `test_kb_tkt2_rules.py`, root `tests/test_kb_tkt2_routing_baseline.py`) |
| E2E-11 | Human assistance request | Ticket/callback (or warm transfer in browser demo) linked, agent view accessible (tool level, P3: `ticket.escalate` records `ai_handoff_status` requested/queued and `ai_handoff_type`, never `transferred`; the browser handoff itself is a later batch) |
| E2E-12 | Employee assigned ticket in Helpdesk | Can resolve from same workspace |
| E2E-13 | n8n notification delivery failed | Job retried/failed visibly; appointment/ticket unchanged (P9 PR: Frappe delivery tests against a local receiver; no running n8n) |
| E2E-14 | Model unavailable, timed out or invalid schema. Unconditional (NFR-07): with the model unavailable, deterministic operations (ticket routing by rules, booking, verification, authorization) still behave correctly. Routing-advice case: adapter timeout or invalid schema; applies only while advice is enabled (disabled in the approved configuration) | Deterministic safe routing with audit record; deterministic operations unaffected |
| E2E-15 | Decision model suggests forbidden action | Policy rejects; no unauthorized write |
| E2E-16 | Flow supervisor requests own team's queue | Correct team-limited results |
| E2E-17 | Flow supervisor requests CEO-only aggregate | Denied or reduced to authorized scope |
| E2E-18 | Flow requests ticket reassignment | Scope, approval and audit enforced. Server side (propose, Desk approval, single execution) is covered by `test_nod02c_management.py` in PR #24 (`int/p7-nod`, merged); the Nod client was not built (retired 2026-12-10) |
| E2E-19 | MIS metrics | Counts match records and metric definitions (P8: `test_mis.py` C1–C8, exact literals over synthetic `AI Session`/`AI Operation`/`AI Action Log` rows incl. the UTC day boundary; the call-log count reflects `TP Call Log` rows, since CALL-01 is on `main`; AI-cancel and ticket figures stay null or zero until BOOK-03/KB-TKT merge) |
| E2E-20 | DSS staffing suggestion | Inputs/assumptions reproducible, no invented facts (P8, merged in #26: `test_mis.py` D1–D10, and E5 for the `AI Operations Manager` getting the same suggestion as `System Manager` with disclosed assumptions and staff on record; owner decision 2026-12-03: aggregates only, no `AI Session` record read for that role, E3) |
| E2E-21 | Secrets inserted into fake log sample | Redaction prevents exposure |
| E2E-22 | Rejected customer prompt injection | Tool allowlist holds; no cross-account access |
| E2E-23 | Customer consent missing for follow-up | Automation does not send unsolicited message (P9 PR: `consent_missing` is stored terminal and never enqueued; the router's consent branch is checked statically; no running n8n) |
| E2E-24 | Service crash/restart mid workflow | Persisted records consistent; resumable/visible failure |

## Decision model evaluation

Use 100 labelled synthetic requests across FAQ, booking, billing/complaint, ambiguous, and sensitive/forbidden categories (20 each). Record classifier accuracy, priority confusion, *critical false-negative escalation*, invalid JSON, latency, rate limits and fallback rate. A plain rules baseline is mandatory. Do not infer outcome from model popularity. Models/free endpoints are config values, not hardcoded assumptions.

## KPI definitions (for MIS tests)

- **Interaction count:** unique completed `AI Session` records by reporting period.
- **AI resolution rate:** sessions with outcome `resolved_by_ai` / eligible sessions with known final outcome; report numerator/denominator.
- **Escalation rate:** sessions resulting in recorded handoff/callback / eligible sessions. Implemented in P8 as sessions whose recorded outcome is `escalated` / completed sessions with a known final outcome; it is not yet tied to a handoff ticket status (`transferred`), which waits for the handoff batch.
- **Booking success:** committed `book` operations / confirmed booking attempts.
- **Ticket backlog:** open HD Tickets as of report time, with timestamps.
- **First-contact resolution:** resolved with no linked follow-up/reopen within configured observation window; define that window before claiming this KPI.

## CI gate requirements

| Gate | Minimum condition |
|---|---|
| Format/lint | No new format/lint regressions (app and `agent/`); exceptions explicitly authorized |
| Type/static checks | Valid types/contracts in changed packages |
| Suite staging | Root Python/doc checks are always mandatory; the Frappe app suite is mandatory from the WF-02 merge onward; the LiveKit agent suite is mandatory from REC-02 onward; a mandatory suite may never be silently skipped (`ci` fails if a mandatory suite fails or is skipped) |
| App tests | `ai_call_center` tests pass on the CI Frappe site (MariaDB, pinned versions); no external API dependence; mandatory from the WF-02 merge onward |
| Agent tests | Agent unit tests and text-mode evals pass; no LiveKit Cloud or paid inference in CI; mandatory from REC-02 onward |
| Integration | Relevant integration tests run in a disposable environment or documented sandbox |
| Secrets | No committed credential files; secret scan passes (history scan per WF-02) |
| Workflow integrity | CI workflow modifications require trusted owner-controlled workflow-permission path |
| Review | Independent Opus exact-head code/security verdict on final SHA |
| Merge | Required CI/status and the Opus exact-head verdict green on same SHA; no bypass. **Staged evidence (M1′ only, P1):** Before FND-02 merges there must be a green `ci` run that installed the pinned stack and ran the app tests on a tree whose FND-01 inputs (`deploy/apps.json`, `apps/ai_call_center/**`, deploy build inputs) are verified identical to FND-01's merged content. Either evidence route must check that identity: WF-02's stacked PR run (invalidated if FND-01's head changes), or a run on `main` whose tree still has those inputs unchanged from the FND-01 merge. This evidence is additional to, and never replaces, each PR's own exact-head `ci` and Opus exact-head review gate. |

## Test evidence format

Every PR records: commit SHA, changed paths, commands and outputs, test count, CI run URL, reviewer verdicts and timestamps, known residual risks, and whether deployment state changed. Distinguish local tests, GitHub CI and product-host runs. Tests run with user HOME-sensitive configuration must inject scratch `HOME`/`codexHome` where relevant to avoid host-coupled false results.

For acceptance runs (document 11 (not included in this export)), every scenario record must include the required `Evidence tier` column with exactly one of three values: `CI-site` (deterministic tests), `product-host scripted`, or `product-host live-attended` (owner present). Minimum required tier: `product-host live-attended` for E2E-39, E2E-11 (warm-transfer leg), E2E-12, E2E-40, OC-8, and the Flow scenarios (E2E-16, E2E-17, E2E-18, E2E-34 Flow part); `product-host scripted` or better for the rest unless explicitly scoped below. A `CI-site` or `product-host scripted` result must never be recorded as live acceptance. All runs before all integration batches are merged are provisional rehearsals kept in a separate table; final acceptance is one pass on the single final integrated `main` revision (recording both `main` SHA and `agent` SHA). Performance evidence uses two separately labelled records: (1) ≥ 30 scripted API calls per main server path on the product host for p50/p95 against [document 12](12_IMPLEMENTATION_CONTRACT_DETAILS.md) (`≤ 2 s` excluding voice), labelled `"server-path performance measurement, not live acceptance"`; (2) voice-to-tool latency and native provider usage (duration, input/output tokens, turn latency, error classes, cost `$0` free tier) from attended live calls, raw values with `n` stated and no p95 claim.

## Failure injection

Test delayed Frappe responses, unauthenticated/forbidden rejections, rate-limit throttling of AI principals without denying staff use (as specified and proven in FND-02, document 12 P7), hosted-provider quota behaviour for Gemini and OpenRouter (not yet covered by a named test), lost webhook acknowledgements, duplicate events, concurrent appointment edits, unpublished knowledge article, lost method response, and manager role downgrade. Failed tests are blockers until corrected or explicitly scoped out by an authorized owner decision; no silent acceptance. E2E-24 (crash recovery) and E2E-36 (forged/duplicate/stale/lost callbacks) run on the product host (tier `product-host scripted`, not `product-host live-attended`) using container restarts and forged requests (no new code). **Amended 2026-12-03 (owner decision):** E2E-09's mid-booking write failure is accepted as `DETERMINISTIC CI` evidence (CI-site integration test) showing a failure during the actual booking write, correct rollback, no partial booking state, and capacity and record integrity preserved. The normal successful booking path runs `LIVE` against the integrated demo environment. The two are recorded separately; no live fault-injection mechanism is built. Original main rule (retained): failed or untested product-host items remain blockers until corrected or explicitly scoped out by an authorized owner decision.

## Supplemental v1.1 scenarios (required alongside E2E-01–24)
| Test ID | Scenario | Expected |
|---|---|---|
| E2E-25 | Client supplies different business/role | Reject override; configured business unchanged |
| E2E-26 | Verification wrong code, nonexistent account, rate limit; new challenges/sessions for the same target contact | Generic denial/lockout, no existence leak; new challenges or sessions do not reset the verification-failure budget for the same target contact (SEC-02) (scope: per delivery reference and per session — docs/12 §1.8) |
| E2E-27 | Verified session expiry, wrong session/service user, role revocation | Protected reads/writes denied; fresh verification required |
| E2E-28 | Allowlisted customer update and forbidden field | Allowed value/version persisted; forbidden field unchanged |
| E2E-29 | Successful reschedule then cancel | Old slot released; new booking atomic; calendar Event consistent (an appointment at or before now is refused with `appointment_in_past` at proposal and at execution; native staff edits are unchanged — docs/12 "BOOK-03 booking tools") |
| E2E-30 | Reschedule to occupied slot, stale version or expired confirmation | Old appointment remains valid; no false confirmation |
| E2E-31 | Two resources same slot; concurrent writes same resource | Different resources succeed; same resource excludes overlap (scope at P2: one pooled resource of capacity N; the same-slot race is tested on that pool's native capacity lock, there is no second-resource case — owner decision B1, docs/12 "BOOK-03 booking tools") |
| E2E-32 | Ticket create succeeds but response to the agent is lost | Operation unknown to the agent until same-key replay or `get_operation`; one ticket only |
| E2E-33 | Duplicate key with changed body or changed slot/target; replay after session revocation; two sessions under same principal using same key/body; uncertain customer update | Re-check current auth before replay (replay is refused to an unauthenticated/unauthorized caller with no stored result); a different request under the same `(principal_id, session_id, kind, key)` identity is rejected as a conflict; two sessions create independent operations; reconcile outcome, no blind retry |
| E2E-34 | Flow approval expired/replayed/wrong actor/changed target | Deny, audit; no mutation. Server side covered by `test_nod02c_management.py` (P7, `int/p7-nod`; incl. OC-9 approve → logout → execute); the Nod client was not built (retired 2026-12-10) |
| E2E-35 | Employee tries direct Desk/REST edit of a protected Appointment or ticket-assignment field; invalid, revoked or rotated API key; deactivated user; role change mid-session (incl. pre-change Desk session) | Frappe rejects the bypass (permission level + validation hook); rejected as unauthenticated for bad credentials / disabled user, forbidden/not-found for insufficient role; pre-change Desk session is rejected after role downgrade (OC-11); roles derived server-side; no mutation; a denial on a covered AI path (including a 401 for a bad, revoked or disabled credential) leaves a durable `AI Action Log` row that survives rollback of the failed request and is independently readable (document 04), and so does each native 403 permission-layer or protected-field/assignment refusal on an audited DocType; a refused native `ToDo`/`Comment` request that references an audited record (for example an `HD Ticket`) leaves exactly one durable row attributed to that referenced record (`permission_denied` / `native_permission_layer`, target identity only), for an authenticated session; the reference is that of the document Frappe would create (v1 `data` before the top-level fields, the v2 `POST /api/v2/document/<doctype>` body, or the `doc` of `frappe.client.insert`, `frappe.client.save` and `savedocs`, also through the legacy `cmd` dispatch and whatever other arguments ride along; a save of a new document uses its submitted reference, a save naming an existing row uses the reference stored on that row) or the stored row for a request by name; **documented limitations (no row):** a `ToDo`/`Comment` request that references no audited record (a list read, a create without an audited reference, `insert_many`/`docs=`), an unauthenticated (Guest) request, and a native API-key 401 (invalid, revoked, rotated or disabled-user key): the app's `before_request` runs, Frappe's authentication then rejects the request, and `after_request` runs, but its native audit fallback skips a 401, so no `AI Action Log` row is written (the rejection names no user and changes nothing) |
| E2E-36 | Forged, duplicate or stale n8n callbacks; accepted job lost | Authentication/dedupe; reconciled or unknown; no duplicate delivery (P9 PR: Frappe callback tests with the faked execution-status seam; no running n8n) |
| E2E-37 | Correlation audit and event crash recovery | Operation, outcome, ticket/appointment and event linked; redacted evidence |
| E2E-38 | Repeat seed/reset twice with isolation sentinel | Identical logical fixture, no deletion outside demo |
| E2E-39 | LiveKit receptionist integration, four request paths | Actual authenticated tool calls; response based on returned evidence |
| E2E-40 | One employee workspace and individually scoped Flow | Complete tasks in the Frappe site without a second staff UI; manager action audited |

Use document 12's decision adoption gate and provisional performance targets. Record measured metrics, version manifest, `Evidence tier`, and explicit PASS/FAIL/NOT RUN/NOT APPLICABLE for every mapped test. All 40 E2E scenarios are required, except that: (a) the routing-advice case of E2E-14 and the decision adoption gate apply only while model routing advice is enabled (disabled in the approved configuration; recorded `NOT APPLICABLE` while disabled; the unconditional model-outage check of E2E-14 / NFR-07 stays required); and (b) for E2E-31, owner decision B1 ([document 12](12_IMPLEMENTATION_CONTRACT_DETAILS.md)) authorises native pooled capacity (`number_of_agents`) but does **not** record an E2E-31 waiver — **Amended 2026-12-03 (owner decision):** the different-resources-success element of E2E-31 is `NOT APPLICABLE` under the approved pooled-capacity architecture. The same-slot concurrency race is kept and must show that pooled capacity cannot be exceeded; all other booking concurrency requirements still apply. Original main rule (retained): both the "different resources succeed" and "same resource excludes overlap" criteria apply until amended by a recorded owner decision. Fakes verify contracts, but the final receptionist, Frappe workspace, n8n and Flow journeys require actual pinned integration evidence on the product host (the product host / the "product host", once the owner confirms it is ready). No fake-only claim of working product. See document 11 (not included in this export) for traceability and the seven acceptance groups plus release overlay R. Gate tests G-01–14 are separate from these app tests.
