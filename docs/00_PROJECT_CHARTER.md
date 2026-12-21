# 00 — Project Charter and Scope

## Project statement

Build a **functional single-business AI call-center MVP** with an AI receptionist as the customer channel and one Frappe v16 site (ERPNext + Frappe CRM + Helpdesk + Telephony) as the sole employee business application and system of record. The receptionist is a LiveKit Agents worker (LiveKit Cloud media; Gemini 3.8 Live as the approved voice model, planned; see document 02 "Inference configuration") whose business tools call only the whitelisted methods of our Frappe app `ai_call_center`, which enforces policy, journals operations and audits every AI write. n8n runs follow-ups only where native Frappe automation is insufficient, OpenRouter is retained as an alternative text provider, and Flow is a role-scoped personal manager/CEO/supervisor assistant. Architecture and sources of truth are governed by document 14. The project's implementation will be used to exercise the current ValKhana PR workflow with real changes.

## Desired outcomes

- Customers: get correct answers from approved business knowledge, book/reschedule/cancel appointments, check or update authorized customer details, and request a human response.
- Employees: work in **one Frappe workspace** (Desk, `/helpdesk`, `/crm`, single login) with customer profile, prior activity, active tickets, appointments and AI handoff summaries.
- Supervisors/managers/CEO: interact through **Flow** to query MIS/DSS results and perform actions within individual permissions.
- Operations: retain reliable transaction status, actionable ticket histories, event logs, notification delivery state and auditable decisions.
- Development: deliver small, independently reviewed PRs and demonstrate CI, reviewer independence, fresh re-review after revisions and permitted merge modes.

## MVP actors and surfaces

| Actor | Interface | Privileges (summary) |
|---|---|---|
| Simulated customer | Browser WebRTC demo of the LiveKit receptionist | Anonymous: published FAQs, free-slot availability (no customer data) and an unlinked assistance ticket; everything touching their own account (profile, booking proposals and changes, linked tickets) requires verification (document 12 §1) |
| Support employee | Frappe site (Helpdesk agent UI, Desk) | Own/assigned customer tickets and authorized appointments |
| Supervisor | Flow, with the Frappe site when detailed review is necessary | Team queues, assignment, permitted escalation/approval |
| Manager/CEO | Own Flow assistant login (Frappe site) | Aggregated reports and approved administrative commands |
| System administrator | Frappe System Manager (restricted use) | Configure apps, roles and connectors; not routine customer support |
| Background automation | n8n with a scoped Frappe API user; Frappe background jobs | Explicitly scoped notifications and delivery-status callbacks |
| AI receptionist | `ai_call_center` service user (minimal roles) | Only the `ai_call_center` whitelisted methods |

## In scope

1. CRM: customer identity, profile, history and support tickets via ERPNext `Customer` + Frappe `Contact` and Helpdesk `HD Ticket`.
2. Knowledge: approved (published) Helpdesk `HD Article` records; `ai_call_center` retrieval for the receptionist.
3. Booking: a safe authoritative booking transaction on ERPNext `Appointment` (+ linked `Event`) through `ai_call_center`, with conflict guarantee and confirmation.
4. Support: create/assign/update tickets, escalation, callback request and summarization handoff; call records in Telephony `TP Call Log`.
5. Decisions: deterministic routing rules; optional model routing advice is disabled in the approved inference configuration (document 02 "Inference configuration", 2026-12-02).
6. Automations: n8n follow-up/notification workflow (from Frappe Webhooks) with durable delivery status and retries; simulated delivery only.
7. Management: Flow connects with each manager's own Frappe credential to a narrow tool allowlist — read-only reports first, then gated write actions.
8. MIS/DSS: useful operational KPI views (native Frappe reports/dashboards) and a simple, explicitly explained rule/forecast recommendation.
9. Security: role-based access, synthetic data, audit trail, credentials isolation and testable failures.
10. PR workflow: docs-only, code, tests, and dependency change PRs, each under the independent Opus exact-head review and CI.

## Out of scope for the MVP

- Live Jamaican numbers, telephony carrier purchases, PSTN/SIP trunks, paid realtime voice beyond the approved LiveKit Cloud Build tier, and production voice migration.
- WhatsApp messaging (deferred, D3) and any real outbound message.
- Multi-tenant SaaS provisioning and cross-company billing. One test business is active.
- ERP/accounting, payroll, inventory, procurement, manufacturing, general project management — even though ERPNext ships such modules, they are not configured or used.
- A second CRM, a second helpdesk employee interface, a separate reporting portal, and a generic agent-builder UI.
- Refund/payment execution and real payment credentials.
- Fully autonomous unrestricted manager actions and broad database access by LLM/MCP tools.
- Forks of upstream projects (ADR-031).
- Altering ValKhana/T3 native PR skills or CI authorization architecture as part of application development.

## Demo organization

Use a **fictional service business** (e.g., "Harbour Service Centre") with two employees, one supervisor and one manager. Use fictional customers, services, knowledge articles, appointments and tickets. No real callers, personal data or external outbound messaging during initial tests.

## Success metrics (provisional acceptance targets, not observed performance)

| Measure | Target/criterion |
|---|---|
| Functional demonstration | All four end-to-end customer paths plus manager path pass |
| Booking correctness | No double bookings for concurrent requests in controlled tests |
| False confirmation | 0 confirmations following failed writes in negative tests |
| Authorization | 0 successful unauthorized reads/writes in supplied attack scenarios |
| Follow-up delivery | Successful delivery or accurately recorded retry/failure; never silent success |
| Data quality | Every ticket/appointment linked to correct known customer and session |
| PR gate | CI and the independent Opus exact-head review pass on final head SHA before eligible merge |

## Key risks

- Upstream Frappe app behaviour (Helpdesk↔ERPNext Customer sync with CRM installed, Appointment↔Event and double-booking behaviour, TP Call Log links/visibility) may differ from the research: FND-01 proves CI install/migrate/fixture/skeleton-test evidence only, while each cross-app interoperability outcome is proven on the pinned CI site by the owning slice that first depends on it (KB-TKT, BOOK-03, CALL-01 respectively; product-host reruns deferred under D1).
- Frappe v16 requires Python 3.14; image build and CI must be proven (WF-02, FND-01).
- OpenRouter free endpoints, quotas, tool support and model names can change: use configurable provider settings and deterministic fallback.
- Nod (retired 2026-12-10) was a research preview without native role scoping; scoping relies on each manager's own Frappe permissions (D6, ADR-027).
- The product host (owner's product host, operationally the "product host", D1) is not yet ready; its capacity is measured when the owner confirms it, and the product is never hosted on AWS VMs.

## Definition of done

All requirements marked P0/P1 in `01_PRODUCT_REQUIREMENTS.md` have tests/evidence; no unreviewed business data access or authorization gap; core demo works with synthetic data; architecture and deployment instructions match observed implementation; PR governance is followed. "Specified" is never synonymous with "built" or "tested".

## v1.1 acceptance clarification
Both native merge modes must be observed on eligible, non-critical PRs. A blocked gate is a successful negative test only when the expected denial is evidenced; it does not authorize merge. All P0 and P1 requirements remain in scope, including actual receptionist tool integration, n8n, Flow, MIS and DSS. No P1 requirement may be silently dropped to meet a deadline. See documents 11–14 for traceability, implementation decisions and the v1.3 architecture.
