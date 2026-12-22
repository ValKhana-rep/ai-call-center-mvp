# 02 — System Architecture and Integration Boundaries

## Context

Architecture v1.3 is governed by [document 14](14_ARCHITECTURE_CORRECTION_v1.3.md). One Frappe v16 site (ERPNext, Frappe CRM, Helpdesk, Telephony and our app `ai_call_center`, MariaDB) is the system of record and the single employee workspace. The customer channel is a LiveKit Agents worker (`agent/`, from `agent-starter-python`) that runs in Docker on the product host (the owner's workstation, after D1 confirmation); LiveKit Cloud (Build tier) provides the media room and, as the fallback voice pipeline, LiveKit Inference STT/TTS (D4); the primary voice model is the approved Gemini 3.8 Live configuration (see "Inference configuration"; planned, delivered by the Gemini + agent handoff integration PR). The original receptionist plan is retained in `../the reference notes` as historical context; its multi-business and live-telephony proposals are not MVP scope.

The authoritative, editable diagram for security boundaries and directed data flow is `../the reference notes`. (concept diagram: not included in this export) is a historical concept illustration only.

## Components and responsibilities

| Component | Owns | Does not own |
|---|---|---|
| LiveKit agent (`agent/`) | Customer dialogue, WebRTC audio session, turn-taking, warm transfer to a human (browser), function tools that call `ai_call_center` | Business policy, record writes outside `ai_call_center`, confirmation attestation, credentials beyond its service-user key and the per-session credentials it holds (document 12 §1) |
| LiveKit Cloud (Build tier) | Media transport (WebRTC SFU); LiveKit Inference STT/TTS as the fallback voice pipeline (D4) | Business data |
| Gemini 3.8 Live (planned primary voice model) | Voice receptionist conversation (see "Inference configuration") | Authorization, record modification |
| OpenRouter | Alternative text provider (retained); not used for routing advice | Authorization, record modification |
| `ai_call_center` (Frappe app) | Whitelisted AI methods (document 12 §2), policy checks, session/verification/confirmation records, `AI Operation` journal, `AI Action Log` audit, rate limits, protected-field enforcement hooks, event emission for n8n | Staff UI (native Frappe UI is used), generic record CRUD for the AI |
| ERPNext | `Customer` (organisation), `Appointment` (+ `Event`), Appointment Booking Settings, reports/dashboards/number cards, workspaces | Tickets, knowledge, pre-sale leads |
| Frappe core | `Contact` (shared person record), users, roles, permissions, User Permissions, Webhooks, background jobs, Notification, Version log | — |
| Frappe CRM | `CRM Lead` / `CRM Deal` (pre-sale only), `/crm` UI | Post-sale customer master, tickets |
| Helpdesk | `HD Ticket`, `HD Article` (knowledge), SLA, assignment rules, teams, `/helpdesk` agent UI; syncs `HD Customer` from `Customer` | Customer master, bookings |
| Telephony | `TP Call Log` (written by `ai_call_center` per AI call) | Provider telephony (Twilio/Exotel unused) |
| n8n (self-hosted) | Cross-system follow-ups and LLM summarisation that Frappe Notification cannot do; simulated delivery; delivery status callbacks | Synchronous transaction success/failure, authorization |
| Flow management assistant (the Nod client, one per manager, was retired 2026-12-10) | Management assistant inside the Frappe site, scoped by the human's own Frappe login and a narrow tool allowlist | A shared service account, unrestricted record mutation |
| MIS/DSS (native reports + Script Reports) | Business KPIs and transparent staffing recommendation | Source of truth for transaction status |

### Inference configuration (owner-approved 2026-12-02)

This table is the single statement of the approved inference configuration and replaces the earlier "OpenRouter LLM for the agent" and "worker model routing advice" wording elsewhere. The **Status** column is what is true at `main` (`1d9674d`; merged since `c7f2cd1`: #22 BOOK-03 `e3b1380`, #27 KB-TKT `f4a8d7c`, #25 AUTO-02 / n8n `1d9674d`, #19 voice receptionist, #20 SEC-02 remainder, #30 Gemini voice + agent handoff, #33 auth-hook gate, #26 MIS/DSS, #34 CALL-01 `105be1e`, #29 `reset_demo` repair `3f6276a`): the configuration is approved, but several rows are still not merged functionality. Branch names are on `origin`.

| Responsibility | Model or implementation | Status at `main` |
|---|---|---|
| Voice receptionist | Gemini 3.8 Live (complete conversational intelligence; no worker model in the voice loop). Alternative model id `gemini-3.1-flash-live-preview`. Fallback: LiveKit Inference | **On `main`** (`agent/`: PR #19 `aa232fa`, PR #30 `7208b84`). PR #19 added the agent worker with a pipeline LLM provider chosen by `AGENT_LLM_PROVIDER` (`livekit-inference`, the default, or `openrouter`; `agent/src/receptionist/config.py`, `llm_provider.py`); it contained no Gemini code. **Implemented in P6 and merged via #30:** Gemini 3.8 Live via `google.realtime.RealtimeModel` and the `AGENT_VOICE_PROVIDER` selection (`gemini-live` default, `livekit-inference` with the text path above); verified by hermetic tests and one provisional live demo call on an earlier revision (synthetic speech); nothing at `ddd0420` has been run live |
| Voice tool execution | Native blocking tool mode (`AGENT_VOICE_TOOL_BEHAVIOR`, default `blocking`): the receptionist must not announce a successful booking, cancellation, rescheduling, ticket creation or other consequential operation before the authoritative tool result arrives. No custom per-tool scheduling | **Implemented in P6, on `main` via #30**: `AGENT_VOICE_TOOL_BEHAVIOR` is passed to the plugin explicitly (the plugin default for `3.8` models is non-blocking) |
| Handoff announcement | On Gemini the fixed scripted handoff line may be omitted; no hybrid TTS | **Agent side implemented in P6, on `main` via #30** (no spoken line during the human-join hold); the server side (`handoff.*`, HANDOFF-01) is on `main` via PR #37 (`895d2b7`); live verification is still pending (one provisional demo call on an earlier revision) |
| Nod management assistant (retired 2026-12-10; replaced by the Flow management assistant, document 12 §2.7.1) | worker model, Medium effort, remote-mode configuration | **Retired 2026-12-10.** The Nod client configuration (`nod/README.md`, Nod v0.9.8 pin) is no longer installed; the NOD-02b read tools (PR #32) and the NOD-02c management tools (PR #24) are merged. Nod's own safety check is not relied on (`docs/research/nod-n8n.md` "Model guidance"; document 04) |
| Ticket routing | Deterministic rules | **On `main` via PR #27 (`f4a8d7c`):** `ticket_rules.py`, ticket tools and the routing baseline (`tests/test_kb_tkt2_routing_baseline.py`) |
| Optional worker model routing advice | Disabled | Nothing on `main`; the advisory adapter and the worker model provider (disabled by default) are on branches `kb-tkt-3-routing-advice` and `inf-02a-routing-advice-haiku`. Not enabled by this configuration |
| Alternative text provider | OpenRouter (retained) | **Partly on `main`:** since PR #19 the receptionist's pipeline LLM is built with `openai.LLM.with_openrouter` when `AGENT_LLM_PROVIDER=openrouter` (the pre-Gemini voice path); the routing-advice adapter on `kb-tkt-3-routing-advice` and `inf-02a-routing-advice-haiku` (`decision_adapter.py`) can call OpenRouter and is disabled by default (`AdapterConfig(enabled=False)`; both branches not merged) |
| Call summaries | Existing deterministic implementation | **On `main`** (CALL-01, PR #34, merged as `105be1e`): `calls.log_call` writes the redacted call summary (`call_redaction.py`, `api/calls.py`). Source branch `feat/call-01-call-log` |
| KB retrieval | Existing deterministic implementation | **On `main`:** `kb.search_kb` over published `HD Article` rows (FND-02, PR #14; active `AI Session` required for the receptionist, SEC-02b, PR #18). The current-approved-revision filter is on `main` via #27 (`f4a8d7c`) |
| Authorization | Existing deterministic implementation | **On `main`:** AI boundary, service user and journal (PR #14), session core and boundary binding (PR #18); verification, staff-session revocation, contact protection and profile tools (SEC-02c–g, merged as `a4edcb0`, PR #20); the auth-hook gate that declines non-app requests from the AI service roles (`80e45a7`, PR #33) |
| MIS/DSS | Existing reproducible calculations | **On `main` (merged via #26).** Native Script Reports, Number Cards, charts and dashboard (no model inference) are on `main`: live figures from `AI Session`, `AI Operation`, `AI Action Log`, `Appointment`, `HD Ticket` and `TP Call Log` (CALL-01, `105be1e`); the AI-cancel split and ticket/booking operation counts were null or zero until BOOK-03 and KB-TKT merged (both now on `main`, #22 and #27; the live figures are not yet re-verified). Source branch `mis-02-dashboards` |
| n8n | Existing approved workflows | **On `main` via #25 (`1d9674d`):** the pinned compose file `deploy/compose/compose.n8n.yaml`, the two workflow exports in `n8n/workflows/`, and the event delivery and signed callback (AUTO-02). Proven against Frappe fixtures and static checks only, never against a running n8n (live proof pending on the product host); the integration PR was assembled from branches `auto-02-bc-event-delivery`, `auto-02-d-callback` and `auto-02-e-n8n` |

Constraints recorded with this configuration:

- **No paid billing.** No paid billing, auto-recharge or credit purchase is authorized; additional expenditure is $0. This supersedes the D5 credit purchase and its deferral (owner decision X5, 2026-12-01).
- **Synthetic speech only.** Free-tier Gemini content may be used by Google to improve its products, so it is sent synthetic speech and text only, per this owner constraint (document 04).
- **Hosting.** The product is never hosted on AWS (D1).

### Sources of truth

Per document 14 §1: person → `Contact`; customer organisation → ERPNext `Customer` (Helpdesk `HD Customer` synced natively); pre-sale lead/deal → `CRM Lead`/`CRM Deal`; support ticket → `HD Ticket`; knowledge → `HD Article`; booking → ERPNext `Appointment` (+ `Event`); call record → `TP Call Log` (plus a `CRM Call Log` for each AI receptionist call, below); AI operation journal and audit → `AI Operation` / `AI Action Log` + Frappe Version log; WhatsApp → deferred (D3). ERPNext `Lead`/`Opportunity`/`Issue`/`Call Log` and `CRM Organization` (except pre-sale) are not used, to avoid duplicates. `CRM Call Log` is written together with the `TP Call Log` for every AI receptionist call, with the same protections, one row per logical call and a CRM Deal reference only through the verified Contact (owner approval 2026-12-18; contract [receptionist/contracts/call-logs.md](receptionist/contracts/call-logs.md)).

## Context architecture

```mermaid
flowchart TB
    Customer[Simulated customer - browser WebRTC] <--> LK[LiveKit Cloud: media; Inference STT/TTS fallback]
    LK <--> Agent[LiveKit agent worker - agent/]
    Agent <--> GL[Gemini 3.8 Live - planned primary voice model]
    Agent -->|HTTPS, service-user API key + session credential| ACC[ai_call_center whitelisted methods]
    subgraph Site[One Frappe v16 site - MariaDB]
        ACC --> Policy[Policy, journal AI Operation, audit AI Action Log]
        Policy --> Docs[(Contact, Customer, Appointment+Event, HD Ticket, HD Article, TP Call Log)]
        Desk[Desk + /helpdesk + /crm]
        Docs --> Desk
        Reports[Native reports, dashboards, Script Reports]
        Docs --> Reports
        Policy --> Reports
    end
    Employee[Support employee / supervisor] <--> Desk
    Manager[Manager / CEO / Supervisor] <--> Flow[Flow assistant - own Frappe login]
    Flow -->|Narrow tool allowlist| ACC
    Flow -->|Read-only report/record reads, own login| Reports
    Policy -->|Event after commit, HMAC, background job| N8N[n8n]
    Docs -->|Frappe Webhook, HMAC, background job| N8N
    N8N -->|Signed status callback| ACC
    N8N --> Notify[Simulated follow-ups / callbacks]
```

## Detailed caller operation

```mermaid
flowchart TD
    Start[Start customer session] --> Config[ai_call_center binds session to configured business]
    Config --> Greet[Receptionist greets caller]
    Greet --> Intent{Request type?}
    Intent -->|Question| KB[search_kb: current approved revision of published HD Article only]
    Intent -->|Appointment| Slots[find_slots on Appointment settings]
    Slots --> Available{Slot available?}
    Available -->|Yes| Propose[propose_booking: verified session only; confirmation proposal]
    Propose --> Confirm[Trusted runtime records explicit customer agreement]
    Confirm --> Book[book: authorized, idempotent Appointment transaction]
    Available -->|No| Alternatives[Offer actual alternative slots]
    Intent -->|Customer detail| Verify[verify_customer + field-level permission]
    Verify --> Profile[get_my_profile or allowlisted update]
    Intent -->|Human help| Ticket[create_ticket / escalate on HD Ticket]
    KB --> Reply[Respond with verified result]
    Book --> Reply
    Alternatives --> Reply
    Profile --> Reply
    Ticket --> Handoff[Warm transfer in browser demo or simulated callback]
    Handoff --> Log[calls.start_call_log at connect, calls.end_call_log: TP Call Log + summary]
    Reply --> Log
    Log --> Finish[End session]
```

## Operational dataflow principles

1. **One source of truth** per entity (document 14 §1). No AI-owned copy of customers, tickets or bookings.
2. **The AI writes only through `ai_call_center` whitelisted methods**, never through generic `/api/resource` CRUD and never through the database. Every AI-originated mutation and every customer-channel operation goes through whitelisted `ai_call_center` methods; a human's own Nod instance may additionally perform read-only access (reports and record reads such as `ticket_detail`) under that human's own API key and Frappe permissions, through Frappe's native report/read API or a sanitizing read wrapper as decided and tested in NOD-02 (OC-18); no other native path is permitted to AI principals (document 12 §2). The service user holds no role that grants generic write access to business DocTypes.
3. **Explicit state transitions:** the receptionist may ask to act; policy decides; `ai_call_center` applies the operation; only a returned `committed` result authorizes a spoken confirmation. `pending` and `unknown` are reported as such.
4. **Atomic local writes:** Appointment, HD Ticket, Contact and TP Call Log are DocTypes in the same site database, so each keyed mutating `ai_call_center` method writes the domain change, its `AI Operation` row, its `AI Action Log` row and (for methods that emit an event type, document 12 OC-13) its event row in **one database transaction** (no intermediate commit). `verify_customer` takes no idempotency key and creates no `AI Operation` (its challenge state is persisted, each attempt is audited in `AI Action Log` subject to the throttle-observability exception in document 04, and it is governed by the verification abuse budget). `automation.delivery_callback` atomically transitions the existing event's delivery state without creating a new outbound event. Writes whose authority lies outside that transaction follow the durable-intent and atomic-finalization rule in document 12 §3.
5. **Same policy boundary for all AI-originated mutations:** receptionist tools and Nod write actions use `ai_call_center` methods. Staff actions in the Frappe UI stay normal Frappe actions governed by roles, permission levels and `ai_call_center` validation hooks on protected fields.
6. **Do not duplicate UIs:** employees and managers both work in the Frappe site (Flow is the management assistant). The n8n editor is administrative, not an employee surface.
7. **Asynchronous automations** start from committed events (Frappe Webhooks / after-commit background jobs); retries must not recreate business transactions. n8n acceptance is not delivery.
8. **Schema/version compatibility** is tested against the exact pinned Frappe apps, LiveKit, n8n and Nod releases (document 10).

## Staff identity

Employees, supervisors and managers authenticate to the Frappe site only (session login for the UI; per-user API key for Nod). Frappe resolves roles and User Permissions server-side on every request; there is no separate signing key or actor assertion (v1.2 ADR-019 is superseded by ADR-028). Protected fields (appointment time/state, ticket assignment/escalation, sensitive contact fields) are enforced server-side by permission levels plus `ai_call_center` `validate` hooks that reject direct writes by roles not entitled to them, through Desk and REST alike (document 04).

## Nominal interaction sequence

```mermaid
sequenceDiagram
    participant C as Caller
    participant R as LiveKit agent
    participant T as Trusted runtime / confirmation UI
    participant A as ai_call_center
    participant D as Frappe DB (Appointment, AI Operation, AI Action Log)
    participant N as n8n
    C->>R: Book service at 14:00
    R->>A: find_slots(service, date)
    A->>D: read Appointment Booking Settings + booked Appointments
    D-->>A: eligible slots
    A-->>R: actual available options
    R->>A: propose_booking(slot_id)
    A-->>R: confirmation_id, summary
    R->>C: Confirm 14:00?
    C->>T: Explicit yes (trusted channel)
    T->>A: confirm_booking_choice(confirmation_id)
    R->>A: book(slot_id, confirmation_id, Idempotency-Key)
    A->>A: verify session, permission, journal identity, confirmation
    A->>D: lock resource, write Appointment + Event + AI Operation + AI Action Log + event row (one transaction)
    D-->>A: appointment id / committed
    A-->>R: status committed
    R-->>C: booking confirmation
    D-->>N: appointment.booked (after-commit background job, HMAC)
    N-->>A: signed delivery callback
```

## Human handoff

A spoken request for assistance creates or updates an `HD Ticket` with session reference, customer association (only if verified), sanitized description, decision recommendation, actual policy outcome, actions attempted and handoff summary; the call is recorded as a `TP Call Log` linked to the ticket/contact. In the browser demo the agent may warm-transfer to a human in a browser session; otherwise the MVP **simulates** callback status and never claims a live phone transfer. Employees resolve tickets in Helpdesk, not a second helpdesk.

## Failure behavior and compensation

| Failure | Required behavior |
|---|---|
| Frappe site unavailable during lookup | Tell caller of temporary inability; agent logs locally (redacted); offer callback where appropriate |
| Agent's call to a keyed mutating `ai_call_center` method times out or response lost | Treat outcome as `unknown`; retry only with the same `Idempotency-Key` (conditional replay returns the stored result) or poll `get_operation`; never blind-repeat with a new key |
| Agent's read call (e.g. `search_kb`, `find_slots`) times out | No operation exists (reads create no `AI Operation`); the read may simply be retried, or the caller is told the information is temporarily unavailable |
| Booking rejected (conflict, stale version, expired confirmation) | Offer returned alternatives; existing appointment untouched; never confirm |
| Downstream delivery (n8n/notification) fails after a committed booking | Appointment stays committed; event delivery state shows retry/failure; visible to staff; never delete the appointment |
| Decision model unavailable or invalid output | Deterministic baseline; no policy bypass |
| n8n unavailable | Event rows retain delivery state until retry or terminal failure; appointment/ticket unchanged |
| Flow assistant unavailable | Managers lose conversational assistant; Frappe workspace unaffected |
| LiveKit Cloud quota exhausted or unavailable | Voice session cannot start or ends. A write already in flight may still commit in Frappe while the voice session drops: its outcome is `unknown` to the agent until a same-key replay or an authorized reconciliation (`get_operation`) verifies it. The caller is told an action is done only after a verified commit; text-mode tests unaffected |
| Invalid/expired/revoked API key or session | Rejected as unauthenticated (stable error envelope); no mutation; audited |
| Duplicate customer request | On every same-key request, current authorization (session still valid, actor still permitted) is re-checked before replay (unauthorized callers are denied with no stored result); within `(principal_id, session_id, kind, key)` (`"none"` sentinel when not session-bound), an authorized matching logical request returns the stored result (or pending status), and an authorized mismatch is rejected as a conflict (mechanics in FND-02 / doc 12) |

## Environment architecture

- **Development and CI:** GitHub Actions with a MariaDB service and bench running the `ai_call_center` tests against the pinned frappe/erpnext (WF-02); agent lint/tests and text-mode evals; synthetic data only. Jobs run on GitHub-hosted runners.
- **Product host (D1):** the product host (the "product host", an Linux product host with Docker at the private site; owner-confirmed 2026-12-02) running the Frappe site (frappe_docker), n8n and the agent worker in Docker. Prepared later; deployment and hardware-dependent tests are **deferred until the owner confirms it is ready**. The product is never hosted on AWS VMs (Main/Aux are development-only).
- **LiveKit media:** LiveKit Cloud Build tier (no self-hosted SFU/TURN).
- **Nod (retired 2026-12-10):** no client remains; the management assistant is Flow, inside the Frappe site.
- **Secrets:** environment-specific secret store / restricted config (service-user API keys, LiveKit, Gemini and OpenRouter keys, webhook and callback HMAC secrets), never code, repo, model prompt or log.
- **Future production:** independently evaluate telephony, privacy compliance, monitored deployment and inference quotas. Not part of the pilot.

## Interfaces

The complete method registry is in document 12 §2. These are specification targets, not deployed methods.
