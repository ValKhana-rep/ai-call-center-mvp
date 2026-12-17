# 09 — Architecture Decision Log

**The following design choices reflect the project's selected direction.** “Accepted for MVP specification” does not mean software is installed or a PR is merged. Changes require an explicit ADR update and scope assessment. v1.3 (2026-11-29, document 14) supersedes the v1.2 component choices; superseded ADRs are kept below as history and are **not** current guidance.

## v1.2 ADRs (status as of v1.3)

| ADR | Status | Decision (v1.2 wording, historical where superseded) | Why / consequence |
|---|---|---|---|
| ADR-001 | **Superseded by ADR-029 (v1.3)** | EspoCRM Community Edition was sole primary employee workspace and customer/case/KB source of truth | Replaced by one Frappe site with sources of truth per document 14 §1 |
| ADR-002 | **Amended by ADR-025 and ADR-030 (v1.3)** | Preserve existing uploaded receptionist voice plan | The receptionist is now the LiveKit agent built from agent-starter-python, running in Docker on the product host, with media and STT/TTS on LiveKit Cloud; the original plan stays as historical reference |
| ADR-003 | **Superseded by ADR-028 (v1.3)** | FastAPI controlled business logic, policy and transactions | Replaced by the `ai_call_center` Frappe app; Phase 0 FastAPI code retired (ADR-023) |
| ADR-004 | Accepted, amended (v1.3) | n8n handles asynchronous notifications/follow-ups | Only where native Frappe automation (Notification, Assignment Rule, Auto Repeat) is insufficient |
| ADR-005 | Accepted, amended by ADR-027 | Nod is personal manager/CEO/supervisor assistant | One desktop instance per manager with own Frappe key |
| ADR-006 | Accepted, amended by ADR-026 and ADR-033 | Hosted OpenRouter decision models, with deterministic baseline | **Amended by ADR-033 (2026-12-02): model routing advice disabled; deterministic routing only; no credit purchase authorized.** Originally: 10 credits purchased; free models up to 1,000 req/day |
| ADR-007 | Accepted for MVP | One fictional business and synthetic data | Realistic functional test without multi-tenant provisioning |
| ADR-008 | **Superseded by ADR-029 (v1.3)** | App-owned PostgreSQL was the authoritative booking store and held sessions, operations, audit and outbox | Booking → ERPNext `Appointment`; journal/audit → `ai_call_center` DocTypes; no separate database |
| ADR-009 | Accepted for MVP | Single employee UI and explicit sources of truth | Now realised by the Frappe site (ADR-029) |
| ADR-010 | Accepted for MVP | PR system is tested, not reimplemented | Keep independent reviewers, deterministic CI and native skills |
| ADR-011 | **Superseded by ADR-029 (v1.3)** | EspoCRM Meetings were a read-only projection of PostgreSQL bookings | No projection: Appointment and its Event commit together |
| ADR-012 | Accepted, carried | Read-only Nod manager tools first, then gated write actions | Reduce authorization risk during initial integration |

## Adopted specification clarifications (v1.1–v1.2, status as of v1.3)
- ADR-013 (accepted): synthetic identity/challenge and trusted confirmation/approval flows in doc 12; no production identity provider needed for pilot.
- ADR-014 (**superseded by ADR-028 (v1.3)**; rules carried): the v1.2 PostgreSQL operation journal + transactional outbox is replaced by `AI Operation` / `AI Action Log` / `AI Operation Event` DocTypes with Frappe background jobs/Webhooks. Carried rules (document 12 §3–§4): durable journal; local writes commit domain + operation + audit + event row atomically; outside-transaction writes commit `pending` intent first, then finalize status + audit + event row in ONE transaction; crash → reconciliation by immutable external reference; delivery only after commit.
- ADR-015 (**superseded by ADR-028 (v1.3)**): protected writes previously went through the gateway with EspoCRM UI/API restrictions; now enforced by Frappe permission levels + `ai_call_center` validation hooks.
- ADR-016 (accepted): repository readiness before first docs PR; both native modes observed, mandatory reviewers reserved for independent review. No change to deployed ValKhana.
- ADR-017 (accepted): preserve original voice plan verbatim; its future multibusiness/telephony proposals do not override current scope.
- ADR-018 (accepted): hosted decision selection based on measured baseline and safety gates; fallback remains when no free model qualifies.
- ADR-019 (**superseded by ADR-028 (v1.3)**): EspoCRM extension service credential + signed per-request actor assertion to FastAPI. Not needed: staff authenticate directly to the Frappe site and roles are derived server-side.
- ADR-020 (accepted, re-mapped): the receptionist (now REC-02) depends on the deterministic routing rules (now in KB-TKT), not on a hosted model; the model recommendation is optional (disabled in the approved configuration, ADR-033) and must not block the core customer path.
- ADR-021 (accepted, completed): Phase 0 walking skeleton (GATE-00 → DOC-01 → APP-01 → APP-02 + gate tests) with an owner checkpoint preceded the backlog; re-baselined from measured PR cycle time (document 06).

## v1.3 ADRs (approved by owner 2026-11-29; document 14)

| ADR | Status | Decision | Why / consequence |
|---|---|---|---|
| ADR-022 (D1) | Accepted | Product host = the product host, prepared later; deployment and hardware-dependent tests deferred until the owner confirms it is ready; **never host the product on AWS VMs** | development host is T3 development (agent memory cap); Aux too small; CI-based install/migrate evidence proceeds meanwhile; capacity measured, not assumed. **Amended 2026-12-02:** the product host is the product host, which is the "product host" (an Linux product host with Docker at the private site; not AWS, not the T3 development VM); owner-confirmed 2026-12-02 that product host and product host are the same machine. Never AWS. |
| ADR-023 (D2) | Accepted | Retire `src/gateway` (APP-01/02 FastAPI code kept in history; removal only by an owner-approved PR); PRs #8, #9, #10 closed unmerged | Frappe + `ai_call_center` provide API, auth and roles; validated rules carried into ARCH-01/WF-02; reusable patterns (sanitized settings, correlation IDs, constant-time checks, hermetic tests) move to `agent/` |
| ADR-024 (D3) | Accepted | WhatsApp deferred; frappe/whatsapp not installed | No outbound messages in MVP; released CRM hooks a different WhatsApp app |
| ADR-025 (D4) | Accepted | Voice STT/TTS = LiveKit Inference on LiveKit Cloud (Build tier) | $0 tier with hard caps; CI uses text-mode evals only; **amended by ADR-033 (2026-12-02):** the primary voice model is Gemini 3.8 Live (planned), LiveKit Inference STT/TTS is the fallback |
| ADR-026 (D5) | Accepted | OpenRouter for LLM inference, 10 credits purchased by the owner | Raises free-model limit to 1,000 requests/day; data stays synthetic; tool support verified per model. **Amended 2026-12-01 (owner decision X5):** purchase deferred until paid inference is actually required; free hosted inference used where suitable; the minimum necessary credit requirement is presented to the owner before purchase; **amended by ADR-033 (2026-12-02):** no paid billing, auto-recharge or credit purchase is authorized; OpenRouter is retained as an alternative text provider |
| ADR-027 (D6) | Accepted | Nod accepted as research preview; one desktop instance per manager, each with that manager's own Frappe API key and a narrow tool allowlist | Nod has no native multi-user/role scoping; Frappe permissions scope each key. **Accepted residual risk:** a manager's key can do whatever that manager's roles permit through Frappe's API (approval granting excepted: Desk login session only, document 12 §2); mitigated by minimal roles, server-side protected fields, approval-bound writes and audit |
| ADR-028 | Accepted | `ai_call_center` Frappe app is the AI policy boundary: dedicated service user with minimal roles, narrow whitelisted methods, `AI Operation` journal (identity, fingerprint, conditional replay), `AI Action Log` audit, verification/confirmation DocTypes, rate limits, protected-field hooks; staff actions stay native Frappe actions | Roles alone cannot express per-session customer scope, confirmation and idempotency; supersedes ADR-003, ADR-014, ADR-015, ADR-019 |
| ADR-029 | Accepted | Sources of truth per document 14 §1 (Contact, Customer, CRM Lead/Deal pre-sale only, HD Ticket, HD Article, Appointment+Event, TP Call Log, AI journal/audit) on one Frappe v16 site with MariaDB | One owner per entity, no duplicate masters; supersedes ADR-001, ADR-008, ADR-011 |
| ADR-030 | Accepted | LiveKit Cloud (Build tier) for media; LiveKit server not self-hosted in the MVP; agent built from agent-starter-python | Avoids UDP/TURN self-hosting; self-host v1.13.x only by a later ADR |
| ADR-031 | Accepted | No forks: upstream projects are used at pinned versions; extensions only via our apps, fixtures and configuration; an upstream defect that blocks the MVP gets a minimal documented override, and an upstream report only with owner approval | Keeps upgrades and licences tractable |
| ADR-032 | Accepted (residual risk) | Frappe API keys do not expire natively; this deviates from the v1.2 rule that machine credentials expire within 60 minutes and is accepted for the synthetic-data pilot only. Compensating controls: per-environment, per-user keys; rotation every 30 days during the pilot and immediately on exposure, role change, deactivation or device loss; least-privilege roles; revocation tested (E2E-35) | Native Frappe auth without a custom token service; revisit before any real data is used — Frappe OAuth bearer tokens with expiry are an optional upgrade for Nod (documents 04, 12 §1) |
| ADR-033 | Accepted (owner, 2026-12-02) | Final inference configuration: Gemini 3.8 Live voice receptionist (no worker model in the voice loop; alternative model id `gemini-3.1-flash-live-preview`; fallback LiveKit Inference) with native blocking tool mode (`AGENT_VOICE_TOOL_BEHAVIOR`, default `blocking`); worker model (Medium effort, per-install configuration) for Nod; deterministic ticket routing with worker model routing advice disabled; OpenRouter retained as alternative text provider; summaries, KB retrieval, authorization, MIS/DSS and n8n unchanged | Full table and constraints in document 02 "Inference configuration". Gemini voice, blocking tool mode and the agent side of the human-join handoff are merged on `main` via #30 (`7208b84`); the server-side `handoff.*` methods are not on `main`. No paid billing, auto-recharge or credit purchase (additional expenditure $0); free-tier Gemini content may be used by Google to improve products, so synthetic speech only; never hosted on AWS. Nod's own safety check is not relied on (`docs/research/nod-n8n.md` "Model guidance"; document 04), so worker model is the assistant model, not a security control. Amends ADR-006, ADR-025, ADR-026; D5 purchase superseded |

## Open validations, not grounds for feature drift

1. FND-01: Appointment double-booking behaviour; Helpdesk↔ERPNext Customer sync with CRM installed; TP Call Log visible on HD Ticket/Contact timeline; Frappe v16 + Python 3.14 image build; native Appointment emails/Lead creation neutralized. **Amended 2026-11-30 (Slim ARCH-01):** FND-01 proves only CI install/test evidence (pinned apps install together, migrate, fixtures verify, app tests pass) while WF-02 verifies the Frappe v16 + Python 3.14 image build in CI; cross-app interoperability is proven on the pinned CI site as merge preconditions of the owning slices — Customer ↔ HD Customer sync by KB-TKT, Appointment ↔ Event (and double-booking/native email neutralization) by BOOK-03, and TP Call Log links/visibility by CALL-01 (product-host reruns deferred under D1).
2. Nod release pinned at the first ≥2-week-old v0.10.x; per-person instance with own key verified (NOD-02).
3. (Alternative text provider only, ADR-033) OpenRouter free models with tool support chosen by benchmark at test time, not by unverified name.
4. n8n Community Edition use stays internal; no client-facing workflow-builder access; no paid-plan features.
5. Product-host capacity measured once the owner confirms the product host (the "product host") is ready.

## Explicit revisit triggers

- **API-key lifetime (ADR-032):** before any real data is used — re-decide credential expiry (e.g. Frappe OAuth bearer tokens with expiry for Nod).
- **Another CRM/helpdesk or second workspace:** only if a documented critical workflow cannot reasonably be supported on the Frappe site.
- **WhatsApp (D3):** when a released Frappe CRM integrates frappe/whatsapp and the owner approves outbound messaging.
- **Self-hosted LiveKit:** only if LiveKit Cloud Build limits block the demo.
- **Extra RAG framework:** only after published-article search fails accuracy/scale tests.
- **Additional dashboards/BI tooling beyond Frappe Insights:** only if native reports and Insights cannot meet actual MIS/DSS needs. Frappe Insights itself is a required app (owner decision 2026-12-10); see deploy/README.md §5.
- **Multi-business and telephony:** only in separately authorized future phase, after demo acceptance.
