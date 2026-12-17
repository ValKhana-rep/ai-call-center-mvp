# 01 — Product Requirements and User Journeys

## Scope and precedence

This document defines the **business functionality** of the MVP. The LiveKit receptionist handles live conversational interactions and converts requests into typed tool calls; the `ai_call_center` Frappe app validates and executes them against the Frappe site (document 14 §1 sources of truth). Single-business MVP with future tenant configuration deferred. Requirement and scenario IDs preserved; text re-expressed for v1.3 components or Slim ARCH-01 where noted (see CHANGELOG).

## Customer workflow

1. Customer initiates a session. The receptionist runtime opens a server-bound session in `ai_call_center` (business selected server-side), loads permitted instructions/tools, and greets the customer.
2. It identifies the requested action as question, appointment, account details or human assistance (fallback clarification if unclear).
3. It invokes only allowed `ai_call_center` methods. `ai_call_center` re-evaluates authorization, validates the transaction and reads/writes the Frappe DocTypes (Contact/Customer, HD Article, Appointment, HD Ticket, TP Call Log) as needed.
4. It speaks a verified response or offers alternatives; all outcomes are logged.
5. The session ends when the customer is satisfied, requests handoff, or safe fallback is required.

## Functional requirements

| ID | Priority | Requirement | Acceptance evidence |
|---|---|---|---|
| FR-01 | P0 | Start a customer session with server-selected business configuration | Client cannot alter active business via tool args |
| FR-02 | P0 | Route question / appointment / customer detail / human assistance | Each path reproducible in test conversation |
| FR-03 | P0 | Search only approved knowledge articles | Draft/unpublished articles never returned |
| FR-04 | P0 | Support anonymous general FAQ without identity exposure | No personal profile returned anonymously |
| FR-05 | P0 | Look up a customer after required verification | Wrong identity receives no customer history |
| FR-06 | P0 | Create support ticket attached to correct customer/session | Correct `HD Ticket` ID persisted |
| FR-07 | P0 | Present ticket summary, AI steps and status in the Frappe workspace | Employee sees one coherent ticket view |
| FR-08 | P0 | Assign/escalate ticket through authorized operation | Permission enforcement and audit evidence |
| FR-09 | P0 | Check available appointment slots from authoritative service | Actual available slots, no invented times |
| FR-10 | P0 | Book an appointment after confirmation | Persisted `Appointment` ID before speaking success |
| FR-11 | P0 | Reschedule/cancel authorized appointment | Both old/new state correct; failure leaves consistent data |
| FR-12 | P0 | Idempotently handle retried booking/ticket requests | Same idempotency key within the same `(principal_id, session_id, kind)` scope never duplicates an action |
| FR-13 | P0 | Handle unavailable Frappe site/booking/model with truthful failure | No false completion or missing audit record |
| FR-14 | P0 | Emit outcome and tool-call events | Correlation ID links session, action, Frappe document IDs |
| FR-15 | P1 | Send follow-up through n8n with reliable status | Success, retry or terminal failure visible |
| FR-16 | P1 | Optional model routing advice (disabled in the approved configuration, document 02) | Structured schema validated if ever enabled; fallback to rules |
| FR-17 | P1 | Sensitive actions obey deterministic policies | Model suggestion never overrides policy |
| FR-18 | P1 | Supervisor uses own Flow assistant to query assigned team queue | Return only authorized tickets |
| FR-19 | P1 | Manager/CEO uses Flow to request KPI report and explanation | Numbers trace to actual journal/Frappe data |
| FR-20 | P1 | Flow can propose an authorized action, with approval when required | Approval and actor recorded; denied changes not executed |
| FR-21 | P1 | Display operational MIS metrics in existing workspace or Flow | No mandatory separate employee reporting UI |
| FR-22 | P1 | Produce simple DSS recommendation using disclosed method | Inputs, assumptions and recommendation visible |
| FR-23 | P1 | Role-based access for employee, supervisor, manager and service | Negative permission tests pass |
| FR-24 | P1 | Use synthetic/demo-only customer data for initial release | No real contacts, carrier charges or sensitive calls |
| FR-25 | P1 | Keep the Frappe site as source of truth for customers/tickets | No competing master customer table (document 14 §1) |
| FR-26 | P1 | Provide reproducible seed/reset for test data | Reruns are deterministic and isolated |
| FR-27 | P1 | Every PR exercises mandated review/CI checks | Evidence attached to PR at final head SHA |
| FR-28 | P2 | Realtime human telephony transfer and Jamaican number | Excluded from MVP (no PSTN/SIP trunk) |
| FR-29 | P2 | Multi-business provisioning | Not enabled in initial demo |

## User stories

**US-C1 — Approved answer:** As a caller, I ask for service hours and receive a correct answer grounded in an approved article; unavailable information is stated as unknown.

**US-C2 — Appointment:** As a verified caller, I ask to book Thursday at 2 p.m.; I receive only verified available slots and a confirmation only after the booking succeeds.

**US-C3 — Account details:** As a verified caller, I view/update an allowed contact field; unauthorized or sensitive fields are rejected.

**US-C4 — Escalation:** As a caller with repeated unresolved issues, I am offered a human escalation/callback; Helpdesk receives a ticket with a concise handoff summary.

**US-E1 — Employee:** As an agent, I open one Helpdesk ticket and see customer context, related appointments, conversation summary, priority, owner, and authorized actions.

**US-S1 — Supervisor/Flow:** As a supervisor, I ask Flow for unresolved high-priority tickets in my team and reassign one if my role permits it.

**US-M1 — CEO/Flow:** As a manager/CEO, I ask for weekly interactions, resolution rate, escalation trend and a simple staffing recommendation, with source traceability.

## Nonfunctional requirements

| ID | Category | Requirement |
|---|---|---|
| NFR-01 | Security | API/MCP operations use authenticated actor/service identity; authorize per record/action |
| NFR-02 | Privacy | No credentials or raw sensitive personal content in prompts, logs or test fixtures |
| NFR-03 | Reliability | Idempotent writes, explicit timeouts, retry strategy for non-transactional notifications |
| NFR-04 | Traceability | Correlation IDs and redacted audit events for important actions |
| NFR-05 | Maintainability | Method/DocType schemas versioned; CI tests and change log accompany behavior changes |
| NFR-06 | UX | One primary employee workspace: the Frappe site; Flow is a separate managerial assistant |
| NFR-07 | Model resilience | Model outages do not block deterministic safety-critical business operations |
| NFR-08 | Performance | Measure voice-to-tool latency during pilot; apply the provisional targets in document 12 and record actual results |
| NFR-09 | Environment | Run with synthetic local/demo data; product host per D1, capacity measured when ready |
| NFR-10 | Extensibility | No voice-model-specific business logic in customer/scheduling contracts |

## Explicit exclusions

Do not introduce full accounting, purchasing, inventory, HR/payroll, public carrier integration, customer-configurable workflow SaaS, or a second helpdesk UI into MVP PRs. ERPNext modules outside the sources of truth in document 14 §1 stay unconfigured. Open a documented scope-change decision before adding any such feature.

## v1.1 clarifications (v1.3 wording)
- FR-05: use the synthetic verification flow and expiry in document 12. No production identity or SMS service is assumed.
- FR-07/08/11/17/23: native Frappe editing may not bypass controlled booking, assignment, escalation, or sensitive changes. Use the role, permission-level and field restrictions in documents 04, 12 and 13.
- FR-12/14: every keyed mutating `ai_call_center` method (business mutation) has an `AI Operation` journal entry, durable outcome, and reconciliation path, including uncertain outcomes; `verify_customer` challenge state is persisted and audited without an `AI Operation` (document 12 §1.1). Native staff actions in the Frappe UI are not `ai_call_center` methods and create no `AI Operation`; they are governed by roles, permission levels and protected-field hooks (document 04).
- FR-20: only the predefined management action registry is exposed; scoped, single-use approval is required for reassignment in this pilot.
- FR-27: readiness precedes DOC-01; both native merge modes are exercised; no same-author review counts.
- All FR/NFR and user-story links to delivery and acceptance evidence appear in document 11.
