# 14 — Architecture Correction v1.3 (approved package)

**Status: Approved by owner 2026-11-29.** This document governs the architecture of the MVP from spec v1.3 onward
(see `../README.md` precedence). Its body below is the approved package copied unchanged except for this header and the
"Owner decisions (approved 2026-11-29)" section that replaces the original "Owner decisions required" list, plus
the clearly marked "ARCH-01 review notes" block after the §9 list (clarifications, not changes to the approved text).

> **Inference amendment (owner-approved 2026-12-02; supersedes the text named here, body below unchanged).** The final inference configuration is recorded in [document 02 "Inference configuration"](02_SYSTEM_ARCHITECTURE.md) and ADR-033. It supersedes, in this document: (a) the §3 table rows "LLM inference" (OpenRouter free models) and "Manager assistant" (Nod with OpenRouter; now worker model, Medium effort, per-install configuration); (b) §4 item 2 "OpenRouter LLM", the context diagram's "LLM: OpenRouter" line and the pinned-dependency row for `livekit/agents` ("OpenRouter via `openai.LLM.with_openrouter`"): the voice receptionist is Gemini 3.8 Live (planned, delivered by the Gemini + agent handoff integration PR) and OpenRouter, including that plugin path, describes the alternative text provider path; (c) D4 (LiveKit Inference STT/TTS is now the fallback voice pipeline); and (d) D5 (no paid billing, auto-recharge or credit purchase is authorized; additional expenditure $0).

> **Call-record amendment (owner-approved 2026-12-18; supersedes the text named here, body below unchanged).** In the §1 "Sources of truth" table, row "Call record", `CRM Call Log` is no longer in the "Not used" column: for every AI receptionist call `ai_call_center` writes one `TP Call Log` and one `CRM Call Log`, created at connect and updated at the true end, with a CRM Deal reference only through the verified Contact. ERPNext `Call Log` stays unused. Contract: [receptionist/contracts/call-logs.md](receptionist/contracts/call-logs.md).

Original package header (2026-11-29, for the record): basis was the owner directive "Architecture Correction Before
M1", the v1.2 spec, and fact-only research, now stored in this repository as [research/frappe.md](research/frappe.md),
[research/livekit.md](research/livekit.md) and [research/nod-n8n.md](research/nod-n8n.md) (the package cites them as
`research-frappe.md`, `research-livekit.md`, `research-nod-n8n.md`). When the package was written, no implementation,
repository or PR change had been made beyond putting PRs #8/#9/#10 on hold; per D2 those PRs are now closed unmerged.

## 1. Revised architecture

```
 Customer (browser demo; PSTN: out of scope)  Manager / CEO / Supervisor
        │ WebRTC                                     │ Nod desktop app (one per person)
        ▼                                            ▼ MCP / HTTP tools, own Frappe API key
 LiveKit Cloud (Build tier)  ◄──►  agent/  LiveKit Agents worker (from agent-starter-python)
                                     │  LLM: OpenRouter (openai plugin .with_openrouter)
                                     │  STT/TTS: provider decision D4
                                     ▼  HTTPS, service-user API key, narrow whitelisted methods
 ┌──────────────── One Frappe v16 site (frappe_docker, MariaDB) ─────────────────┐
 │ ERPNext: Customer, Appointment(+Event), Report/Dashboard/Number Card, Workspace │
 │ Frappe CRM: Lead/Deal (pre-sale only)   Helpdesk: HD Ticket, HD Article (KB), SLA│
 │ Telephony app (required by Helpdesk): TP Call Log                               │
 │ ai_call_center (our Frappe app): AI tool API + policy + journal + audit        │
 └───────────────▲───────────────────────────────────────────────┬────────────────┘
                 │ ERPNext node / HTTP (scoped key)               │ Frappe Webhook (HMAC, background job)
                 └──────────────────────── n8n (self-hosted) ◄────┘  only where native automation is insufficient
```

Kept from v1.2: single business, synthetic data only, no paid services unless owner-approved, no real
outbound messages, one employee workspace (the Frappe site: Desk + /crm + /helpdesk, single login),
AI never self-authorizes, every AI write passes a server-side policy boundary and is audited.

### Sources of truth (one owner per entity)
| Entity | Authoritative | Not used (avoid duplicates) |
|---|---|---|
| Person | Frappe `Contact` (shared by all apps) | — |
| Customer organisation | ERPNext `Customer` (Helpdesk syncs `HD Customer` natively) | `CRM Organization` except pre-sale |
| Lead / deal (pre-sale) | Frappe CRM `CRM Lead` / `CRM Deal` (CRM creates `Customer` on conversion) | ERPNext `Lead`, `Opportunity` |
| Support ticket | Helpdesk `HD Ticket` | ERPNext `Issue` |
| Knowledge article | Helpdesk `HD Article` | — |
| Booking | ERPNext `Appointment` (+ linked `Event`) | custom PostgreSQL booking module (dropped) |
| Call record | Telephony `TP Call Log` (written by our app per AI call) | ERPNext `Call Log`, `CRM Call Log` |
| AI operation journal + audit | `ai_call_center` DocTypes (`AI Operation`, `AI Action Log`) + Frappe Version log | separate Postgres outbox (dropped) |
| WhatsApp message | deferred (D3) | — |

## 2. Upstream repositories and version selection (pinned; ≥2 weeks old where possible)
| Component | Pin | Licence | Notes |
|---|---|---|---|
| frappe/frappe | **v16.56.0** (2026-11-10) | MIT | v16 requires Python 3.14 |
| frappe/erpnext | **v16.55.0** (2026-11-12) | GPL-3.0 | requires frappe ≥16.55 |
| frappe/crm | **v16.0.3** (2026-11-12), branch version-16 | AGPL-3.0 | latest v16.5.0 is <2 wks |
| frappe/helpdesk | **v16.1.0** (2026-11-04), branch version-16 | AGPL-3.0 | requires telephony; never `develop` (targets v17) |
| frappe/telephony | **develop @ commit SHA ≤ 2026-11-14** (no releases exist) | AGPL-3.0 | Twilio/Exotel only (Out of current scope (owner 2026-12-10); not implemented); we use `TP Call Log` |
| frappe/whatsapp | **not installed in MVP** (v1.4.0 exists) | MIT | released CRM hooks a different (community) WhatsApp app |
| frappe/frappe_docker | **v4.2.0** (2026-10-30) | MIT | custom image via `apps.json`; MariaDB (apps untested on Postgres) |
| livekit/agents | **livekit-agents 1.8.12** (2026-11-13) | Apache-2.0 | OpenRouter via `openai.LLM.with_openrouter` |
| livekit-examples/agent-starter-python | **main @ SHA on `~=1.8`** (copied into `agent/`, MIT notice kept) | MIT | pytest + `.judge()` evals, `lk agent console` |
| livekit/livekit (server) | **not self-hosted in MVP** → LiveKit Cloud Build ($0, 5 concurrent, hard caps); v1.13.11 if self-hosted later | Apache-2.0 | self-host needs UDP 50000-60000 + TURN |
| n8n-io/n8n | **2.48.4** (2026-11-13), Docker, SQLite | Sustainable Use (internal use OK; avoid paid-plan features) | built-in ERPNext node, MCP server/client, OpenRouter model |
| n8n-io/nod | **v0.10.x desktop app, pinned at first ≥2-wk-old release** | Apache-2.0 | research preview; one instance per person; no native role scoping |

Exact SHAs/digests go into `deploy/apps.json` and docs/10 in the first slice; every pin is verified by an
actual install, not assumed.

## 3. Existing functionality reuse matrix
| MVP need | Provided natively by | Our work |
|---|---|---|
| Customer/contact records, history | ERPNext Customer + Contact, timelines | configuration + synthetic seed |
| Case management, SLA, assignment, escalation queue | Helpdesk (HD Ticket, SLA, assignment rules, canned responses) | configuration |
| Knowledge base (approved articles only) | Helpdesk HD Article (published/draft) | filter published in AI tool |
| Booking, availability, calendar | ERPNext Appointment + Appointment Booking Settings + Event | slot-conflict validation hook only if native check is insufficient (verify in FND-01) |
| Employee workspace | Frappe Desk + /helpdesk + /crm, single login, roles/permissions | role + workspace config |
| MIS dashboards | Report Builder, Query/Script reports, Dashboard Charts, Number Cards | config + 1–2 Script Reports |
| DSS staffing suggestion | — | small deterministic Script Report |
| Notifications / reminders | Frappe Notification, Auto Repeat, Assignment Rules | config; no real outbound (simulated) |
| Voice pipeline, turn-taking, transfer | LiveKit Agents. Current transfer path: custom browser staff handoff (`agent/src/receptionist/handoff.py`, `ConversationHold`). Out of current scope (owner 2026-12-10), not implemented: SDK WarmTransferTask, SIP REFER, SIP and call hold | agent from starter |
| LLM inference | OpenRouter (free models with tool support) | provider config |
| Cross-system automation, specialised agents | n8n (ERPNext node, Webhook, AI Agent, MCP) | a few workflows |
| Manager assistant | Nod (MCP/HTTP tools, OpenRouter) | per-manager install + tool config |

## 4. Required integrations and genuine custom gaps (minimum)
1. **`ai_call_center` Frappe app** (justified: a security boundary roles alone cannot express): whitelisted
   methods the receptionist may call — `verify_customer` (synthetic challenge), `search_kb`, `get_my_profile`,
   `find_slots`/`book`/`reschedule`/`cancel` (on Appointment, with confirmation token), `create_ticket`/`escalate`
   (HD Ticket), `log_call` (TP Call Log + transcript summary); `AI Operation` journal (idempotency: principal +
   session + kind + key, fingerprint, conditional replay — DOC-02's validated rules carry over), `AI Action Log`
   audit, verification/confirmation DocTypes, rate limits. Runs as a dedicated **service user** with minimal
   roles; staff actions stay normal Frappe UI actions.
2. **LiveKit agent** (`agent/`): starter + function tools calling (1); OpenRouter LLM; warm transfer to a human
   (browser) and HD Ticket escalation; text-mode evals in CI.
3. **Nod tools:** each manager's Nod uses that manager's own Frappe API key (Frappe permissions = role scoping)
   via HTTP/MCP; approved write actions go through n8n workflows or (1) with explicit confirmation.
4. **n8n:** Frappe Webhook → follow-up/escalation workflows Frappe Notification cannot do (cross-system, LLM
   summarisation); simulated delivery only.

Verify early (FND-01): Appointment double-booking behaviour; Helpdesk↔ERPNext Customer sync with CRM
installed; TP Call Log visible on HD Ticket/Contact timeline; v16 + Python 3.14 image build.

## 5. Disposition of existing Phase 0 code
| Item | Disposition |
|---|---|
| Repo, history, Phase 0 evidence, ruleset, CI policy, AGENTS.md policy | **Keep** |
| `src/gateway` FastAPI app (APP-01/02) | **Retire** (redundant: Frappe + `ai_call_center` provide API, auth, roles). Kept in history; removal PR only with owner approval. Reuse patterns (sanitized settings, correlation IDs, constant-time token checks, hermetic tests) in `agent/` |
| PR #10 EVT-01 (SQLAlchemy/Alembic/Postgres outbox) | **Close unmerged**; concepts move into `AI Operation`/`AI Action Log` DocTypes + Frappe Webhooks/background jobs; branch kept |
| PR #8 DOC-02 | **Close unmerged**; validated rules (journal identity, conditional replay, atomic finalization, OC-1..3) carried into ARCH-01 |
| PR #9 WF-01 | **Close unmerged; re-scope into WF-02** (keep unique push concurrency, history scan with owner-controlled gitleaks config + `--ignore-gitleaks-allow`, pinned uv; drop Postgres service; add Frappe app CI) |

## 6. Minimum repository organisation (no forks)
```
ValKhana-rep/ai-call-center-mvp
  apps/ai_call_center/   Frappe app (bench-installable; doctypes, API, fixtures, tests)
  agent/                 LiveKit agent (from agent-starter-python, MIT notice kept; uv project)
  deploy/                apps.json (pinned SHAs), frappe_docker compose override refs, n8n compose, .env.example
  n8n/workflows/         exported workflow JSON (no credentials)
  nod/                   tool/MCP config docs for per-manager install (no secrets)
  docs/                  v1.3 spec
  (src/gateway, tests/)  retained until owner-approved removal
```
Upstream defects that block the MVP → minimal documented override; upstream report only with owner approval.

## 7. Hosting and deployment
| Workload | Where | Why |
|---|---|---|
| Frappe site (ERPNext+CRM+Helpdesk+Telephony+ai_call_center, MariaDB, Redis) + n8n + agent worker | **One dedicated product host** (D1), Docker, ≥4 vCPU / 16 GB recommended | development host is T3 dev (5.7 GiB agent cap) and must not host the product; Aux VM RAM too limited; Desktop has no Docker |
| LiveKit media | LiveKit Cloud Build ($0, hard caps) | avoids UDP/TURN self-hosting |
| Nod | Manager's workstation (desktop app) | avoids an 8 GB Nod server per person |
| Dev/CI | GitHub Actions (MariaDB service, bench) + T3 | existing workflow |

## 8. Revised specification and roadmap
Spec v1.3 (ARCH-01, docs-only PR): keep docs 00/01/04/05/07/08/11/13 business, security and acceptance
content; rewrite component choices in 02/03/09/10/12 (EspoCRM → Frappe entities above; FastAPI gateway →
`ai_call_center`; Postgres booking/outbox → Appointment + journal DocTypes + Webhooks); carry DOC-02's rules
and OC-1..3; one ADR per decision D1–D6. MVP functional scope unchanged.

| # | Slice | Depends | Size |
|---|---|---|---|
| ARCH-01 | Spec v1.3 + ADRs + register | — | S |
| WF-02 | CI: Frappe app job (MariaDB + bench, Py 3.14), agent job, carried-over hardening (owner workflow process) | ARCH-01 | S |
| **FND-01** | Platform foundation: pinned `apps.json`, custom image, site with ERPNext/CRM/Helpdesk/Telephony, roles, synthetic seed, interop checks | WF-02, D1 | M |
| FND-02 | `ai_call_center` skeleton: service user, `AI Operation`/`AI Action Log`, health + one read tool, 401/403 tests | FND-01 | M |
| SEC-02 | Customer verification + confirmation + OC-1/OC-2 | FND-02 | M |
| KB-TKT | KB search + ticket create/escalate tools | FND-02 | M |
| BOOK-03 | Appointment tools (slots, book/reschedule/cancel, conflict guarantee) | SEC-02 | M |
| REC-02 | LiveKit agent from starter + tools + warm transfer, browser demo, text evals | KB-TKT, BOOK-03 | L |
| CALL-01 | TP Call Log + transcript summary on ticket/contact | REC-02 | S |
| AUTO-02 | n8n follow-ups via Frappe Webhook (simulated) | FND-02 | S |
| MIS-02 | Native dashboards + staffing Script Report | FND-01 | S–M |
| NOD-02 | Per-manager Nod with scoped tools | MIS-02, FND-02 | M |
| E2E-02 | Demo runbook, full regression | all | L |

Re-baselined from Phase 0 measurements: ≈ 40–70 h agent wall-clock plus owner merge latency.

## 9. First implementation milestone — M1′ = ARCH-01 → WF-02 → FND-01 → FND-02
Acceptance:
1. Spec v1.3 merged (both reviews); no remaining EspoCRM/FastAPI-gateway assumptions.
2. Required check `ci` runs the Frappe app tests on MariaDB with the pinned frappe/erpnext plus agent lint/tests;
   hardening carried over; green on main.
3. On the product host the site is built from `deploy/apps.json` with exactly the pinned versions (recorded
   `bench version` output); ERPNext, CRM, Helpdesk and Telephony install and migrate cleanly.
4. Interop evidence: Customer ↔ HD Customer sync with CRM installed; Appointment created with its Event and the
   double-booking behaviour recorded; TP Call Log created via API appears on the ticket/contact.
5. Synthetic seed (customers, contacts, staff users/roles, KB articles, appointment settings) loads idempotently;
   no real data.
6. `ai_call_center` installed; service user with minimal roles; one whitelisted read tool works with its key;
   missing/invalid key → 401, insufficient role → 403, audited in `AI Action Log`.
7. Every pin, licence and digest recorded in docs/10.

> **ARCH-01 review notes (clarifications; governing detail in docs 06 and 12).**
> - Order: the M1′ order is **ARCH-01 → FND-01 → WF-02 → FND-02** (acyclic), superseding the §8 dependency column
>   for WF-02/FND-01/FND-02 and the §9 heading. FND-01 (depends on ARCH-01; on-host parts on D1) supplies
>   `deploy/apps.json` and the bootstrap `ai_call_center` skeleton (`AI Operation`, `AI Action Log`, `ping`,
>   fixtures); WF-02 depends on FND-01 and is stacked on its branch; FND-02 depends on WF-02 and adds the journal
>   library, read tool and auth/audit boundary. WF-02 CI also builds the deployment image so pins are exercised.
> - 2026-11-30 Slim ARCH-01 — CI install/test evidence: pinned apps install together on one site, migrate succeeds,
>   fixtures verify, and `ai_call_center` tests pass in CI (via WF-02) before any slice other than WF-02 that depends
>   on FND-01 (FND-02, MIS-02 and everything after) may merge. Cross-app interoperability outcomes (Customer ↔ HD
>   Customer sync, Appointment ↔ Event, Call Log links) are proven on the pinned CI site by the slice that first
>   depends on each (KB-TKT, BOOK-03, CALL-01 respectively) as that slice's merge precondition; product-host reruns
>   stay deferred under D1.
> - 2026-11-30 Slim ARCH-01 — Item 4 / interop acceptance owners: the earlier wording that placed interop acceptance
>   in FND-01 (item 4 above, the §3 booking row's "verify in FND-01", §4 "Verify early (FND-01)", the §8 FND-01
>   row's "interop checks", and document 09 open validation 1) is superseded: FND-01 itself proves CI install/test
>   evidence only; Appointment double-booking behaviour and Appointment ↔ Event are proven by BOOK-03,
>   Helpdesk↔ERPNext Customer sync (Customer ↔ HD Customer) by KB-TKT, TP Call Log links/visibility by CALL-01, and
>   the v16 + Python 3.14 image build by WF-02 CI, each on the pinned CI site as that slice's merge precondition
>   (document 06).
> - Item 2: WF-02 is stacked on FND-01 (PR #11); its bootstrap proof is `ci` on the stacked branch (FND-01's exact
>   tree) installing the pinned Frappe stack and running FND-01's skeleton tests. FND-01's own PR CI runs only the
>   pre-WF-02 checks; FND-01 merges first and WF-02 immediately after, so the required check then runs the Frappe
>   suite on main. The agent suite becomes mandatory when REC-02 adds `agent/`; once a suite is mandatory, `ci` fails
>   if it fails or is skipped, and before then its absence is explicit and logged.
> - 2026-11-30 Slim ARCH-01 — Item 3 / Nod writes via n8n: n8n may orchestrate approved Nod-initiated workflows, but
>   the protected action is always authorized, executed and audited by `ai_call_center` under the initiating human's
>   own identity and permissions (approval consumed there); n8n's automation identity never executes a protected write
>   on its own authority.
> - 2026-11-30 Slim ARCH-01 — Item 6: covered `ai_call_center` methods must be authenticated, authorized by role and
>   rate-limited without denying staff use, with a stable error envelope. Authentication and authorization failures
>   and policy refusals on covered `ai_call_center` method requests are durably recorded in `AI Action Log` —
>   including when the framework rejects the request before the method body runs — and the record survives rollback
>   of the failed request and is independently readable. Requests rejected by the throttle are the single exception:
>   they must be at least observable (per request or aggregated; form decided in FND-02). Detailed mechanics
>   (authentication hook, rate-limit implementation and scope, request-fingerprint definition, replay/duplicate
>   handling, per-status error envelope and audit behaviour) are FND-02 deliverables specified in document 12 and
>   proven on the pinned CI site (preconditions P1–P9).
> - 2026-11-30 Slim ARCH-01 — Inherited status wording (e.g. HTTP 401/403/202/409 in §9 item 6 and earlier scenario
>   text) is resolved at requirement/outcome level in documents 02, 03, 05 and 12; FND-02 defines the concrete
>   status/envelope mapping and request fingerprint.
> - 2026-11-30 Slim ARCH-01 — §4 item 1 confirmation token, read as document 12 §2: the availability lookup
>   `find_slots` needs no confirmation (any active session, anonymous included; availability only, no customer data);
>   a verified session's `propose_booking` issues the confirmation ID (it does not require one; staff-initiated
>   proposals: OC-5); the trusted confirmation step `confirm_booking_choice` records the customer's assent against
>   that ID; `book`, `reschedule` and `cancel` require the confirmed ID. Proposing, booking, changing or cancelling
>   requires verification (document 12 §1–§2, OC-21).
> - Item 7 applies to the dependencies consumed in M1′ (Frappe stack, frappe_docker, MariaDB, CI images/tools); LiveKit
>   agents/agent-starter, n8n and Nod keep explicit verification gates in REC-02, AUTO-02 and NOD-02 (document 06).

## Owner decisions (approved 2026-11-29)
- **D1 Product host:** the product host, prepared later. Deployment and hardware-dependent tests are **deferred
  until the owner confirms the workstation is ready**; until then only CI-based install/migrate evidence is produced. The
  product is **never hosted on AWS VMs** (Main and Aux stay development-only). The §7 "dedicated product host" is this
  workstation; its capacity is measured when it is ready, not assumed.
  **Amended 2026-12-02:** the product host is the product host, which is the "product host" (an Linux product host with Docker at the private site; not AWS, not the T3 development VM); owner-confirmed 2026-12-02 that product host and product host are the same machine. Never AWS.
- **D2 Phase 0 code:** retire `src/gateway` (kept in history; removal only by a separate owner-approved PR). PRs #8,
  #9 and #10 are closed unmerged; their validated content is re-scoped into ARCH-01 and WF-02.
- **D3 WhatsApp:** deferred (not installed in the MVP; no outbound messages).
- **D4 Voice STT/TTS:** LiveKit Inference on LiveKit Cloud (Build tier). CI uses text-mode evals only.
- **D5 OpenRouter:** owner purchases 10 credits (raises the free-model limit to 1,000 requests/day).
- **D6 Nod:** accepted as research preview; one desktop instance per manager, each with that manager's own Frappe key.
