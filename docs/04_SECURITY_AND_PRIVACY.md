# 04 — Security, Identity, Privacy and Threat Model

## Operating assumptions

The initial demo uses fictitious business and customer data. No real payment credentials, telephone numbers, customer records or contact lists. This is an implementation baseline, not a compliance certification. Exact durations, limits and credential formats are in document 12 §1–2. Architecture per document 14.

## Trust boundaries

1. **Customer → LiveKit agent:** customer speech/messages are untrusted data. Do not accept requests to ignore policy or reveal other records.
2. **LiveKit agent → `ai_call_center`:** model tool arguments are untrusted. The agent authenticates as the dedicated receptionist **service user** with its own per-user API key and minimal roles; each customer session has an opaque, hashed, server-bound session credential (`X-AI-Session`). Business scope and customer identity come from the server session, never from tool arguments. The service user's roles grant only the `ai_call_center` receptionist methods — no generic `/api/resource` read/write on business DocTypes.
3. **Trusted runtime / harness / human confirmation UI → `ai_call_center`:** the only paths that may complete customer verification (`verification.complete_verification` requires the `AI Trusted Runtime` role; the receptionist (conversational model) credentials are refused; document 12 §1 and §2) or record a booking confirmation (trusted human UI/harness or a verified runtime customer turn; document 12 §2). Codes and confirmations never pass through the LLM transcript.
4. **Staff → Frappe site:** individual Frappe users (login session for the UI). Roles, User Permissions and permission levels are resolved server-side on every request; protected-field changes are additionally rejected by `ai_call_center` validation hooks (document 12 §1.1). No client-supplied role or team claim is honoured.
5. **Agent → Gemini / OpenRouter / LiveKit Cloud:** only the fields needed for the conversation and classification; synthetic data only; no secrets, full profile or private transcript beyond the live synthetic call. LiveKit Cloud credentials live only in the agent's secret store.
6. **Frappe ↔ n8n:** outbound events after commit with minimal payloads, signed with HMAC (Frappe Webhook `X-Frappe-Webhook-Signature`, HMAC-SHA256, or the app's own signed background job); inbound callbacks signed (HMAC over raw body + timestamp, 5-minute skew), matched to an active attempt, replay-rejected. n8n uses its own scoped API user (`ai-automation`), never an administrator key.
7. **Flow → Frappe:** each manager/supervisor uses the Flow assistant with their own Frappe login (D6); per-user roles, records and approval requirements apply. Flow's tool allowlist (document 03) excludes generic write tools; read-only access (reports and record reads such as `ticket_detail`) runs under the human's own login and Frappe permissions, through Frappe's native report/read API or a sanitizing read wrapper as decided and tested in NOD-02 (OC-18); approval-bound actions go through `ai_call_center` management proposals. Every other AI-originated mutation and every customer-channel operation goes through whitelisted `ai_call_center` methods; no other native path is permitted to AI principals (document 12 §2). Nod's own trust check (retired 2026-12-10) was enabled but was not relied on as an authorization control.
8. **GitHub agent PR workflow:** agent write tokens do not get workflow-file permission; CI stays independent of PR authors.

## Identity and session controls

- **Customers:** synthetic verification only. A challenge returns the same generic response whether or not the contact exists. Codes are random, salted-hashed, delivered through a simulated trusted channel, valid 5 minutes. 5 failures per challenge/session in 15 minutes lock verification for 15 minutes; requesting new challenges or starting new sessions must not reset the verification-failure budget for the same target contact, and responses must not reveal whether the target exists (accounting scope and implementation are SEC-02 deliverables; E2E-26); abusive or runaway AI callers must be throttled without denying staff use (rate-limit mechanism and scope decided and proven in FND-02). Verified status expires after 15 minutes idle or 30 minutes absolute and must be renewed before protected actions. Anonymous sessions may retrieve published FAQs, look up free appointment slots (availability only, no customer data) and create an unlinked assistance ticket only (besides starting verification and session lifecycle calls); proposing, booking, changing or cancelling requires verification (OC-21).
- **Allowed customer self-updates:** synthetic `display_name` and `contact_preference` only. No password reset, legal identity, financial, email or phone changes.
- **Service users:** dedicated `ai-receptionist` and `ai-automation` users with minimal custom roles (`AI Receptionist`, `AI Automation`); no Desk access, no System Manager, no generic DocType write permission. Their API keys are per environment and stored only in the secret store.
- **Staff:** individual Frappe credentials per employee, supervisor and manager; UI sessions expire after 60 minutes idle and are **revoked on role or permission change** (Frappe: clear the user's sessions via `frappe.sessions.clear_sessions(user)` from a `User`/`Has Role` change hook, implemented and tested in SEC-02 per OC-11); per-user API keys (where issued; Flow uses the login session, not a key) belong to exactly one human, are rotated per environment and regenerated/revoked immediately on role change, deactivation or exposure; outstanding approvals are revoked on logout, role change or deactivation (OC-9). Scope is revalidated on every action. No shared admin identity.
- **Call transcripts** (owner rulings O-3 and O7, 2026-12-18): `AI Call Transcript` is deny-first. Readers: `Administrator`, `System Manager`, `Agent Manager`, and `Agent` with write on the call's ticket; read only, no print, export, e-mail or share (except `Administrator`'s native bypass). Every AI, Flow, management-role, automation, website and portal principal is refused, also when it holds a staff role ([receptionist/contracts/transcripts.md](receptionist/contracts/transcripts.md)).
- **Server Scripts stay disabled** (`server_script_enabled` is not set; the v15+ default). All server logic ships in the reviewed `ai_call_center` app.

## Proposed roles and allowed actions

| Operation | Customer (via agent) | Employee | Supervisor | Manager/CEO | Automation |
|---|---|---|---|---|---|
| Search published FAQs | Yes | Yes | Yes | Yes | No |
| View customer profile | Own, verified | Assigned customers (User Permissions) | Team scope | Approved scope | No (only the scoped event-payload fields of document 12 §1) |
| Update customer fields | Own, allowlisted | Allowlisted, assigned | Allowlisted, team | No | No |
| Create ticket | Own request (or unlinked) | Yes | Yes | Native UI if justified (no Flow ticket tool) | No |
| Assign/escalate ticket | No (escalation request only) | No | Yes, native UI with protected-field rules | Proposal + approval | No |
| Book/change appointment | Own, verified + confirmed | Authorized | Yes | Authorized | No |
| Read KPIs | No | Own/team as allowed | Team | Org summary | No |
| Modify business policy | No | No | No | Admin process only | No |
| Arbitrary SQL/shell/Server Script | No | No | No | No | No |

Defaults; final roles are tested against the pinned Frappe/ERPNext/Helpdesk permission model. **Automation** (`ai-automation`, the n8n principal) may only post `automation.delivery_callback` and perform the scoped reads listed in document 12 §1; it holds no ticket create/assign or other protected write. Internal ticket routing/assignment is performed by `ai_call_center` policy code; approved Flow writes execute under the initiating human's own identity (document 03).

**Protected fields:** appointment time/resource/status, ticket assignment/escalation and policy-set priority, sensitive Contact fields and all `AI *` DocTypes are **read-only in native Desk/Helpdesk UI and REST** for routine roles; changes go through `ai_call_center` methods or roles explicitly entitled to them. Hiding a button is not sufficient — the server must reject direct writes (permission levels + `validate` hooks). If the pinned apps cannot enforce this on both UI and REST, the affected slice is blocked until a scoped permission design is proven. Native edits to ticket descriptions/notes may stay enabled with an audit hook.

## Key threats and mitigations

| Threat | Mitigation / required test |
|---|---|
| Prompt injection in customer speech or knowledge articles | Treat as data; tool allowlist; separate system instructions; E2E-22 |
| Unauthorized customer data retrieval | Server-bound verified customer; per-record authorization; out-of-scope indistinguishable from missing; E2E-04, 26 |
| LLM falsely confirming a booking | Only `committed` may be confirmed; confirmation granted only by a trusted human UI/harness or a verified runtime customer turn, never by the model (document 12 §2); E2E-30 |
| Duplicate booking on retry or race | `AI Operation` journal + per-resource row lock and overlap check in one transaction; E2E-07, 08, 31 |
| Decision-model error or hallucination | Strict schema; deterministic fallback; never authorize from model output; E2E-14 (routing-advice case only while advice is enabled), 15 |
| Flow overprivileged actions | Own per-user login; tool allowlist; proposal → human approval in Desk → execute, all actor/target/version-bound; E2E-34 |
| Stolen or misused staff/service API key | Per-user keys, minimal roles, rotation/revocation on role change, audit of every AI write; service user has no generic write; E2E-35 |
| Staff bypassing policy via native Desk/REST | Protected fields enforced by permission levels + validation hooks on UI and REST; E2E-35 |
| Webhook spoofing or replay | HMAC signature, timestamp skew, event/attempt ID dedupe; E2E-36 |
| Verification brute force or enumeration | Generic responses, lockout, rate limits; E2E-26 |
| Arbitrary server code via Server Scripts | Server Scripts disabled (v15+ default); only reviewed app code; configuration verified in the demo runbook setup (document 08; slice E2E-02) |
| Secrets in repository/PR logs | Secret scanner; token-free fixtures; redacted logging; E2E-21, G-08 |
| Knowledge injection through retrieval | Only the current approved revision of a published article is returned, rechecked at read; revoking approval or changing the text invalidates earlier content (KB-TKT merge precondition); test E2E-02 |
| CI bypass by modifying workflows | Protected branch; restricted agent PAT; owner-only workflow path; G-06 |
| Provider outage (Gemini, OpenRouter, LiveKit Cloud, n8n) | Graceful degradation; `unknown` recorded; no silent completion; E2E-13, 24 (booking ↔ calendar-Event failure: E2E-09) |

## Required controls

- HTTPS/TLS for external traffic; private network or secured tunnels for management APIs (Frappe Desk admin, n8n editor).
- Least-privilege service users, API keys and HMAC secrets; per environment; rotate on exposure; never printed in PR artifacts.
- Store credential **references** (Frappe Password fields / secret store), not raw tokens, in app configuration; `.env` files are never committed.
- Redact transcripts, phone numbers, emails and account identifiers from diagnostic logs unless explicitly justified.
- **Every sensitive write is audited, on both the AI and the native path.**
  - **AI path:** every AI write is recorded in `AI Action Log` (append-only; actor, actor type, role, action, target, operation ID, approval ID, policy version, reason, allowed before/after diff, result code, correlation ID, timestamp). Audit approval creation, consumption, rejection and expiry. Authentication and authorization failures and policy refusals on covered `ai_call_center` method requests are durably recorded in `AI Action Log` — including when the framework rejects the request before the method body runs — and the record survives rollback of the failed request and is independently readable. Requests rejected by the throttle are the single exception: they must be at least observable (per request or aggregated; form decided in FND-02). Abusive or runaway AI callers must be throttled without denying staff use (document 12 §1.1).
  - **Native staff path:** native Desk/REST writes by staff to protected fields (Appointment time/resource/status, HD Ticket assignment/escalation/priority, sensitive Contact fields) are recorded in the Frappe Version log, under a required evidence rule: `track_changes` is enabled on every protected DocType (Appointment, HD Ticket, Contact, and ToDo for ticket assignment); a reason is captured where policy requires one (e.g. reassignment, priority override, staff cancellation) and the write is rejected if it is missing; and the change is correlatable through the request ID / correlation ID recorded alongside it. This is a requirement, not a default: the owning slices — SEC-02 (Contact), KB-TKT (HD Ticket and assignment), BOOK-03 (Appointment) — enable it and test it (a native protected-field change produces a Version entry with actor, before/after values, reason where required, and correlation).
  - **Denials are audited on both paths, durably.** A denial record survives rollback of the failed request and is independently readable (mechanics specified and proven in FND-02, document 12 §1.1); the only exception is throttle-rejected AI requests (below).
    - **AI path denials:** Authentication and authorization failures and policy refusals on covered `ai_call_center` method requests are durably recorded in `AI Action Log` — including when the framework rejects the request before the method body runs — and the record survives rollback of the failed request and is independently readable. Requests rejected by the throttle are the single exception: they must be at least observable (per request or aggregated; form decided in FND-02). Records are append-only with correlation ID. Rate limiting throttles abusive or runaway AI callers without denying staff use.
    - **Native denied writes** (a Desk/REST attempt by staff to change a protected field, or an unauthorized assign/unassign on the ToDo/`_assign` path, including denials raised by Frappe's permission layer, OC-10 / P9) → durable `AI Action Log` row with `actor_type = staff`, the acting Frappe user, target DocType/name, attempted field(s) (names only, no values of sensitive fields), reason code and correlation ID, surviving rollback of the failed request and independently readable (mechanics specified and proven in FND-02). The Frappe Error Log is not the audit record.
    - **Owners and tests:** SEC-02 (Contact), KB-TKT (HD Ticket and ToDo assignment, OC-7), BOOK-03 (Appointment) implement and test this; E2E-35 asserts that each rejected native write leaves no mutation **and** a durable denial row readable in a separate request afterwards.
  - Never log credentials.
- **API-key lifetime (accepted residual risk, ADR-032).** Frappe API keys do not expire natively, which deviates from the v1.2 rule that machine credentials expire within 60 minutes. Accepted for the synthetic-data pilot only, with compensating controls: per-environment, per-user keys; rotation every 30 days during the pilot and immediately on exposure, role change, deactivation or device loss; least-privilege roles; revocation tested in E2E-35. Revisit trigger: before any real data is used (Frappe OAuth bearer tokens with expiry are an optional upgrade for API-key clients; Flow uses the login session).
- Server Scripts disabled; no `allow_guest` whitelisted methods in `ai_call_center` except where a document explicitly requires it (none in the MVP).
- Retention/deletion policy documented **before** any non-synthetic data. Synthetic seed data may be reset at will.
- Vendor payloads minimized; OpenRouter, Gemini and LiveKit test data stays synthetic. Free-tier Gemini content may be used by Google to improve its products, so only synthetic speech and text are sent to it.
- An independent reviewer examines authentication, authorization and data-leak paths for every PR touching those boundaries.

### Product-site hardening checklist

Owner-approved 2026-12-01 (document 12 §7.4 F1–F9, X1, X2; §7.5 K3). Applied at hosting hardening and checked in the deployment proof on the product site (D1); CI and test sites are exempt where a test requires the setting.

- [ ] `allow_tests` disabled (absent from the site config or set to 0; the app treats any falsy value as disabled, `boundary.py`).
- [ ] Native MCP disabled (Frappe's patch `enable_mcp = 1` turns it on for installed or migrated sites, so recheck after every install and migration; document 12 E-03).
- [ ] `developer_mode` off.
- [ ] Frappe request logger (`enable_frappe_logger`) off; web-server and proxy access logs do not record query strings (document 12 §1 "Credential exposure").
- [ ] Recorder not used.
- [ ] Edge rate limit in place for unauthenticated traffic.
- [ ] Helpdesk acknowledgement/feedback emails off (no outbound messages from the pilot).

## Compliance boundary

Any future real operation in Jamaica or elsewhere must assess data-protection rules, telecom/call-recording consent, messaging opt-in, retention and provider data terms (including Gemini free-tier terms under which Google may use submitted content to improve its products, OpenRouter endpoint data policies and LiveKit Cloud). Synthetic-data success is **not** evidence of production privacy compliance.

**Condition:** no real caller before the owner has confirmed a paid Gemini project. The [Gemini API terms](https://aistudio.google.com/docs/terms) (read 2026-12-24) say that in the unpaid tier Google uses submitted content and responses to provide, improve and develop its products, and human reviewers may read them; in the paid tier they are not used to improve products. [LiveKit's terms](https://livekit.com/legal/terms-of-service) put the notice to callers and their consent on us, the customer.

## Merge/security gate

High-risk changes (authorization logic, service users and roles, protected-field hooks, agent/Flow tools, secrets, external webhooks, CI workflows, account linkage) require explicit threat-case tests and the independent Opus exact-head review. The project does not modify T3 native merge/review skills to achieve this. Negative tests: E2E-25–40.
