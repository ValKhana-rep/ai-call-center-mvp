# 03 — Data Model, Method Contracts and Tool Registry

**Status:** Proposed contract for implementation (v1.3). This document is the overview; document 12 is the field-level reference (exact fields, limits, timeouts, expiries) and governs contracts. Method names, DocTypes and payloads are specification targets, not deployed endpoints. FND-01 installs the pinned releases; each upstream DocType field or custom field is validated against the pinned release by the slice that first depends on it (document 12).

## System-of-record matrix

Per document 14 §1 (one owner per entity):

| Entity | Master / source of truth | Other systems retain | Not used (avoid duplicates) |
|---|---|---|---|
| Person | Frappe `Contact` (shared by all apps) | Session binding in `AI Session` | — |
| Customer organisation | ERPNext `Customer` | Helpdesk `HD Customer` (native sync) | `CRM Organization` except pre-sale |
| Lead / deal (pre-sale) | Frappe CRM `CRM Lead` / `CRM Deal` | CRM creates `Customer` on conversion | ERPNext `Lead`, `Opportunity` |
| Support ticket and assignee | Helpdesk `HD Ticket` | `ai_session`, `ai_operation` fields; journal/audit refs | ERPNext `Issue` |
| Knowledge article | Helpdesk `HD Article` (for the AI: only the current approved revision of a published article) | — | — |
| Staff users, roles, teams | Frappe `User`, `Role`, User Permissions; Helpdesk `HD Team` | — | — |
| Booking / availability | ERPNext `Appointment` (+ linked `Event`), Appointment Booking Settings, `AI Booking Resource` | `ai_operation` field | Any separate booking store |
| Call record | Telephony `TP Call Log` (written by `ai_call_center` per AI call); a `CRM Call Log` is written with it for every AI receptionist call (owner approval 2026-12-18; [receptionist/contracts/call-logs.md](receptionist/contracts/call-logs.md)) | Links to Contact / HD Ticket; the `CRM Call Log` references a CRM Deal only through the verified Contact | ERPNext `Call Log` |
| Customer interaction/session | `AI Session` | Session ref on HD Ticket | — |
| Operation, audit, approval, confirmation | `AI Operation`, `AI Action Log`, `AI Management Proposal`, `AI Confirmation`, `AI Handoff Grant` + Frappe Version log | — | — |
| Model recommendation | Recorded in `AI Action Log` (sanitized) | Optional sanitized ticket note | — |
| Automation job/delivery | `AI Operation Event` delivery state + n8n execution ID | Follow-up note on the ticket if useful | — |
| KPI facts and forecasts | Derived (Script Reports) from Frappe documents and the journal | Snapshots marked derived | — |
| WhatsApp message | Deferred (D3) | — | — |

## `ai_call_center` DocTypes (summary; document 12 §3 has every field)

```text
AI Settings (single)         business config, policy_version, n8n endpoint, secret references; child AI Booking Resource
AI Session                   channel, external_session_ref, state, verified_contact, verified_customer,
                             verification_expires_at, token_hash, service_user, policy_version, started_at, ended_at
AI Verification Challenge    session, contact_ref_hash, code_hash, expires_at, failed_attempts, consumed_at
AI Confirmation              token_hash, principal_id, session, action, target, slot_id, version, canonical_hash,
                             expires_at, confirmed_at, consumed_at
AI Handoff Grant             session, ticket, staff_user, token_hash, status, expires_at, participant, consumed_at (HANDOFF-01)
AI Management Proposal       principal_id, action, target, args, reason, expected_version, expiry, approval, consumed_at
AI Operation                 unique identity per (principal_id, session_id, kind, idempotency_key) (physical naming decided in FND-02);
                             request fingerprint, status, target, external_ref, result_redacted, attempt_count, last_error, correlation_id
  AI Operation Event (child) event_id UNIQUE, event_type, schema_version, payload_redacted, delivery_status,
                             attempts, attempt_id, lease_until, execution_id, next_retry_at, last_error, completion_at
AI Action Log                actor, actor_type, role, action, target, operation, approval, policy_version, reason,
                             allowed_diff, result_code, outcome, correlation_id, timestamp (insert-only)
```

Idempotency is handled by `AI Operation`. Do not mirror `Contact`, `Customer`, `HD Ticket` or `Appointment`; reference their document names and read authoritative values. The business is server-controlled (`AI Settings`); exactly one business is active. Upstream DocTypes are extended only by fixture custom fields (no fork).

## Method conventions

- Methods live at `/api/method/ai_call_center.api.<module>.<method>`; GET for reads, POST for writes. A breaking contract change gets a new method name or version suffix.
- JSON UTF-8; unknown fields rejected; bounded string lengths (document 12 §2).
- Every covered `ai_call_center` method requires an authenticated, role-authorized principal; AI writes are audited in `AI Action Log`. Authentication and authorization failures and policy refusals on covered `ai_call_center` method requests are durably recorded in `AI Action Log` — including when the framework rejects the request before the method body runs — and the record survives rollback of the failed request and is independently readable. Requests rejected by the throttle are the single exception: they must be at least observable (per request or aggregated; form decided in FND-02). Only **keyed mutating** methods require an `Idempotency-Key` and create an `AI Operation` (reads create no `AI Operation`, and a read timeout creates none). `verify_customer` takes no idempotency key and creates no `AI Operation`; its challenge state is persisted, each attempt is audited in `AI Action Log` (subject to the throttle exception above), and it is governed by the verification abuse budget in document 04 / document 12 §1. For keyed mutating methods, replay is conditional: on every same-key request, current authorization (session still valid, actor still permitted) is re-checked before replay; replay is refused to an unauthenticated/unauthorized caller with no stored result. Operations of keyed mutating methods are uniquely identified per `(principal_id, session_id, kind, idempotency_key)` (`session_id` uses a fixed `"none"` sentinel when not session-bound; `principal_id` is the server-derived Frappe principal, OC-1). Authorized requests matching the logical request return the stored result (or pending status); a different request under the same identity is rejected as a conflict. The same logical request must be recognised regardless of which Frappe route alias is used. Credential-issuing methods never replay a raw credential (document 12 §3). Detailed request-fingerprint construction and replay mechanics are FND-02 deliverables (document 12 §1.1).
- `X-Correlation-ID` is propagated or server-generated and returned.
- Clients never supply business, role or (for customers) customer/contact ID; these come from the server session.

**Success envelope** (inside Frappe's `message` key): `{status: "committed" | "ok" | "pending" | "unknown", correlation_id, operation_id?, data}`. `committed` only after the authoritative write. A `pending`/`unknown` outcome is reported as not-yet-final (never as success) with an `operation_id` that can be polled via `operations.get_operation`.

**Error envelope:** `{status: "rejected" | "failed", code, correlation_id, retryable}`; errors use one stable envelope and never leak internals (no raw provider errors, stack traces, or framework default error pages). Unauthenticated, forbidden, missing or out-of-scope (indistinguishable; no existence leak), conflict, invalid-input, rate-limited, and unavailable outcomes are mapped explicitly; uncertain writes return `pending` or `unknown` rather than a failure implying no write. Per-status HTTP mapping and audit behaviour are FND-02 deliverables (document 12 §1.1).

An LLM or tool adapter must pass `pending`, `unknown`, `rejected` and `failed` through verbatim and never narrate them as success. Logs redact secrets and personal fields by default.

## Tool catalog (summary)

Document 12 §2 lists every method with exact fields. Key semantics:

| Tool (method) | Essential input | Must return | Authorization |
|---|---|---|---|
| `search_kb` | query | current approved revision excerpts of published articles with revision refs | The receptionist service user (any session state, including anonymous customers behind it) and authorized staff principals (not Flow: `search_kb` is not a Flow target); not `ai-automation`. Only the current approved revision of a published `HD Article` may be returned (revoking approval or changing the text invalidates earlier content; proof is a KB-TKT merge precondition, OC-14) |
| `verify_customer` / `complete_verification` | contact_ref / challenge_id + verification_token (the one-time code; key name matched by Frappe's native mask) | challenge / verified session | `verify_customer`: active customer session. `complete_verification`: requires the `AI Trusted Runtime` role; the receptionist (conversational model) credentials are refused; verification codes and attestation stay inside the trusted-runtime boundary and are never exposed to the conversational model (document 12 §1, §2) |
| `get_my_profile` | — (from verified session) | allowed fields, Contact/Customer IDs, version | Verified self |
| `update_profile_field` | field ∈ {display_name, contact_preference}, value, expected_version | new value, version | Verified self |
| `find_slots` | service_code, local_date, resource_id? | expiring slot offers + timezone | Any active session, anonymous included (availability only, no customer data) |
| `get_my_appointments` | date? (YYYY-MM-DD) | upcoming Open appointments (appointment_id, starts_at, service_code, version) + truncated | Verified self (customer derived only from verified session) |
| `propose_booking` | action, slot_id or appointment_id/version | confirmation_id, summary, expiry | Verified customer |
| `book` | slot_id, confirmation_id | appointment_id, times, version, calendar_event_id | Verified session + confirmed confirmation |
| `reschedule` / `cancel` | appointment_id, expected_version, confirmation_id, new_slot_id? / reason | new state, version | Owner / authorized staff; atomic |
| `create_ticket` | category, issue, summary | ticket_id, status, priority, version | Verified caller, unlinked anonymous |
| `escalate` | request_type, summary, existing_ticket_id? | ticket_id, handoff_status | Anonymous: new unlinked ticket only (no `existing_ticket_id`); existing or customer-linked tickets need current verification plus record authorization (expired verification is not enough; doc 12 OC-23); never claims live phone transfer |
| `assign_ticket` | assignee, team, reason, expected_version, approval_id? | new assignee, version | Routing policy or approved management proposal |
| `log_call` | direction, times, summary, ticket_id? | call_log_id (`TP Call Log`) | Requires the `AI Trusted Runtime` role; the receptionist (conversational model) credentials are refused (owner decision C-09); implemented by CALL-01 (docs/12 §2.3) |
| `get_operation` | operation_id | outcome and safe result | Original principal + current session, or authorized supervisor |
| `request_action` | enumerated action, target, reason, expected_version | proposal_id, expiry | Restricted manager/supervisor roles |

Staff do not call these methods for routine work: they act in the native Frappe UI (Helpdesk, Desk), subject to roles, permission levels and `ai_call_center` protected-field hooks. Confirmation, verification and approval *granting* (`confirm_booking_choice`, `complete_verification`, `approve_action`) are **never** model tools; their permitted callers follow document 12 §2: `confirm_booking_choice` — a trusted human UI/harness or a verified runtime customer turn; `complete_verification` — a principal holding the `AI Trusted Runtime` role only (the receptionist (conversational model) credentials are refused); `approve_action` — an authenticated human in Desk (login session) only, rejected for API-key calls.

## Example: appointment creation

```http
POST /api/method/ai_call_center.api.booking.book
Authorization: token <receptionist service-user api_key>:<api_secret>
X-AI-Session: <session credential held by the trusted agent runtime>
Idempotency-Key: demo-session-15-book-1
X-Correlation-ID: corr-demo-017

{"slot_id": "slot-2026-12-02-1400-consultation-room-1",
 "confirmation_id": "conf-demo-0091"}
```

The customer comes from the verified session, not the body. `conf-demo-0091` must have been confirmed through a permitted `confirm_booking_choice` caller (document 12 §2), be unexpired, unconsumed, and bound to this session, action and slot.

**Committed (illustrative response):**

```json
{
  "message": {
    "status": "committed",
    "correlation_id": "corr-demo-017",
    "operation_id": "op-demo-0330",
    "data": {
      "appointment_id": "APP-DEMO-1042",
      "customer_id": "demo-customer-014",
      "starts_at": "2026-12-02T14:00:00-05:00",
      "ends_at": "2026-12-02T14:30:00-05:00",
      "version": "2026-12-01 10:15:02.000000",
      "calendar_event_id": "EV-DEMO-0311"
    }
  }
}
```

The Appointment, its Event, the `AI Operation`, the `AI Action Log` row and the `appointment.booked` event row commit in one transaction.

**Conflict rejection:** `{"message": {"status":"rejected","code":"slot_no_longer_available","correlation_id":"corr-demo-017","retryable":false}}`. Must not be narrated as booked.

## Events / n8n payload contract

Event types: `ticket.created`, `ticket.updated`, `ticket.assigned`, `ticket.escalated`, `ticket.resolved`, `appointment.booked`, `appointment.changed`, `appointment.cancelled`, `customer.updated`, `interaction.completed`, `callback.requested`, `followup.requested`.

```json
{
  "event_id": "evt-demo-0045",
  "event_type": "ticket.created",
  "schema_version": 1,
  "operation_id": "op-demo-0331",
  "occurred_at": "2026-12-02T19:00:00Z",
  "correlation_id": "corr-demo-017",
  "entity_type": "HD Ticket",
  "entity_id": "1021",
  "metadata": {"priority": "High", "notification_required": true}
}
```

- For keyed mutating methods (business mutations), the domain write, `AI Operation` and `AI Action Log` commit atomically in one database transaction, together with exactly one new `AI Operation Event` row per event type for keyed mutating methods that emit a §4 event type (a committed operation of such a method without its event row must be impossible; the per-method list is document 12 OC-13). For writes whose authority lies outside that transaction, durable `pending` intent is committed first, and once the outcome is verified, operation status + audit + event row commit in ONE transaction; a crash before that is finalized by reconciliation (lookup by immutable external reference) in the same single transaction. Delivery to n8n happens only after commit (document 12 §3–§4).
- Delivery to n8n is authenticated (HMAC — Frappe Webhook `X-Frappe-Webhook-Signature` or the app's own signed after-commit background job); `event_id` is the dedupe key; consumers are idempotent.
- n8n acceptance is **not** delivery. n8n reports outcome via signed `automation.delivery_callback` (document 12 §4 for signature, skew, retry schedule and states). Unlike business mutations, `automation.delivery_callback` is delivery-state bookkeeping: it authenticates the `ai-automation` principal (plus HMAC), is deduplicated, audited, and atomically transitions the existing event's delivery state; it creates **no** new outbound event and starts no new delivery cycle.
- No raw transcript, payment data, credentials or full profile in any payload.

## Decision adapter

Routing/priority uses deterministic rules in `ai_call_center` (baseline). **Every AI ticket, escalation, transfer and callback goes to the HD Team Front Desk** (Council C1, 2026-12-18); the category is stored in the native `HD Ticket.ticket_type` and the safety flag as `ticket_type` Safety with priority Urgent; `Billing`, `Clinical Escalations` and `Privacy Review` are never routing targets ([receptionist/contracts/expected-records.md](receptionist/contracts/expected-records.md) §1). An optional model recommendation can be supplied behind the same interface, but it is **disabled** in the approved inference configuration (document 02 "Inference configuration", 2026-12-02); the rest of this section applies only if the owner enables it. Its request contains bounded, sanitized context and explicit candidate actions; its response must validate against an enumerated schema:

```json
{"intent": "billing_issue", "priority": "high", "recommended_action": "escalate_to_human",
 "requires_clarification": false, "explanation_short": "Repeat unresolved issue"}
```

Confidence fields are never sufficient for authorization. Record model/version/latency and rule outcome; on timeout (3 s), quota exhaustion or invalid schema, use the deterministic result. Adoption gate: document 12 §5.

## Restricted management assistant tools (Flow; formerly Nod)

Each Flow session runs under its owner's own Frappe login; Frappe permissions provide role scoping (D6). The table lists the management capabilities under their original Nod tool names. Flow reaches them only through its two tools, `run_report` (the three reports below) and `call_api` (`ticket_detail`, `ticket_context` and `request_action`), the complete set in `flow_guard.FLOW_TARGETS` (document 12 §2.7.1). Approval and execution happen in Desk; Flow cannot call `approve_action` or `execute_action`:

| Tool | Role | Backing call | Posture |
|---|---|---|---|
| `team_queue_summary` | `AI Team Supervisor` (own team only) / `AI Operations Manager` | Script Report `AI Team Queue` (HD Ticket read inside the sanctioned read, own-team filter) | Read only; the supervisor sees only the tickets of their own enabled HD Teams (NOD-02b) |
| `customer_service_kpis` | Supervisor/manager/CEO | Script Report `AI Operations KPIs` | Read only; scope by role |
| `ticket_detail` | `AI Team Supervisor` (own team only) / `AI Operations Manager` | `ai_call_center.api.management_read.ticket_detail`, HD Ticket read, field-sanitized (no `raised_by`, `contact`, `customer`) | Read only; a caller holding a protected-field role (`Agent`, `Agent Manager`, `System Manager`) is refused (NOD-02b) |
| `staffing_suggestion` | Manager/CEO | Script Report `AI Staffing Suggestion` | Read-only recommendation |
| `reassign_ticket` | `AI Team Supervisor` requests; `Agent Manager` approves in Desk | `management.request_action` (PR #24, merged) | **Proposal only**; executes after human approval in Desk by an `Agent Manager` |
| `request_callback` | `AI Team Supervisor` requests; `Agent Manager` approves in Desk | `management.request_action` (PR #24, merged) | **Proposal only**; same approval flow |
| `change_business_policy` | — | — | Not exposed in pilot |

**Flow role model C′ (owner decision 2026-12-03).** `AI Team Supervisor` is the Flow requester and reader, limited to its own team; `Agent Manager` approves in Desk only and is never used as a Flow account (a caller that holds a protected-field role is refused by the read tools). The read tools are NOD-02b (this document's reads, document 12 §2.4); the supervisor-requests / manager-approves flow depends on PR #24, where the NOD-02c requester changes land. A Flow-only supervisor never writes a ticket or an assignment natively (document 12 §2.4 (b)).

AI-originated mutations (including approval-bound actions) and customer-channel operations go only through `ai_call_center` methods. Read-only Flow tools (reports and record reads such as `ticket_detail`) run under the human's own Frappe login and permissions; whether a given read uses Frappe's native report/read API or a sanitizing read wrapper is decided and tested in NOD-02 (OC-18). No other native path is permitted to AI principals (document 12 §2). Never configure Flow with generic tools such as `run_sql`, `execute_shell`, `http_fetch_any_url` or generic `/api/resource` write access (`update_any_record`).

n8n may orchestrate approved Flow-initiated workflows, but the protected action is always authorized, executed and audited by `ai_call_center` under the initiating human's own identity and permissions (approval consumed there); n8n's automation identity never executes a protected write on its own authority.

## Contract test minimum

Every method: valid request, schema-invalid, unauthenticated, forbidden (re-checked before any idempotency replay; replay after session revocation is refused with no stored result), out-of-scope (indistinguishable from missing), dependency timeout, and — for keyed mutating methods (excluding `verify_customer`, which takes no idempotency key and is tested separately for persisted challenge state, audit and abuse-budget enforcement) — duplicate key with matching logical request → stored result (if still authorized), duplicate key with changed body, server-resolved target or parameter (e.g. slot/target) → conflict rejection, two sessions under the same principal using the same key and body (e.g. the receptionist service user calling the same keyed, session-bound method under two different sessions; `testonly.journal_probe` is the only such method on the SEC-02b branch, because `session.end_session` is unkeyed) create two independent operations without replaying each other, uncertain outcome, and crash between verified outcome and finalization → reconciliation produces exactly one committed operation + exactly one new event row for keyed mutating methods that emit a §4 event type (document 12 OC-13). Include redaction checks for logs and events, and verify no internal or framework default error leaks.
