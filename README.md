# AI Call Center MVP — PR Workflow Pilot

**Status:** v1.3 specification (architecture correction approved by owner 2026-11-29). M1′ progress: ARCH-01 (PR #13), FND-01 (PR #11) and WF-02 (PR #12) merged; FND-02 (AI boundary, service user, `AI Operation` journal; PR #14) merged; product hosting deferred (D1). See document 06 (not included in this export).<br>
**Date:** 2026-11-29<br>
**Architecture (v1.3):** one Frappe v16 site (ERPNext + Frappe CRM + Helpdesk + Telephony) is the single employee workspace and system of record; our Frappe app `ai_call_center` is the AI policy boundary (whitelisted methods, journal, audit); the customer channel is a LiveKit Agents worker built from `agent-starter-python`, running in Docker on the product host (the product host / the "product host", after D1 confirmation) with the approved inference configuration (Gemini 3.8 Live voice receptionist, planned; OpenRouter retained as alternative text provider; see [document 02](docs/02_SYSTEM_ARCHITECTURE.md) "Inference configuration"), while LiveKit Cloud (Build tier) provides media and the fallback LiveKit Inference STT/TTS (D4); n8n is used only where native Frappe automation is insufficient; managers, CEOs and supervisors use the Flow management assistant inside the same Frappe site (the Nod client was retired on 2026-12-10). See [document 14](docs/14_ARCHITECTURE_CORRECTION_v1.3.md) and ADR-022–ADR-033 in [document 09](docs/09_ARCHITECTURE_DECISIONS.md).

## Purpose

This repository-ready documentation pack defines a **single-business AI receptionist + CRM + support operations demo**. The implementation is also an intentionally staged real-world workload for testing the existing ValKhana GitHub PR workflow: deterministic CI, one independent Opus exact-head review, fresh reviews after code changes, and conditional full-send or manual full-stop merge behavior.

Nothing in this pack certifies that a particular CLI, model endpoint, Frappe app, LiveKit/n8n release or deployment is currently installed or operational. Every pin in document 10 is "pinned, pending verification" until an actual install records evidence.

## Owner decisions (approved 2026-11-29)

| ID | Decision |
|---|---|
| D1 | Product host = the product host, prepared later. Deployment follows AGENTS.md: Preview, then Demo, on the product host. Never host the product on AWS VMs. **Amended 2026-12-02:** the product host is the product host, which is the "product host" (an Linux product host with Docker at the private site; not AWS, not the T3 development VM); owner-confirmed 2026-12-02 that product host and product host are the same machine. Never AWS. |
| D2 | Retire `src/gateway` (Phase 0 code kept in history); PRs #8, #9, #10 closed unmerged. |
| D3 | WhatsApp deferred. |
| D4 | Voice: Gemini 3.8 Live is the approved primary voice model (planned, delivered by the Gemini + agent handoff integration PR); LiveKit Inference STT/TTS (LiveKit Cloud Build tier) is the fallback. Amended 2026-12-02; see document 02 "Inference configuration". |
| D5 | OpenRouter retained as alternative text provider. **Amended 2026-12-02:** no paid billing, auto-recharge or credit purchase is authorized (additional expenditure $0); this supersedes the credit purchase and its deferral (owner decision X5, 2026-12-01). |
| D6 | Nod accepted as research preview; retired 2026-12-10 and replaced by the Flow management assistant. |

## Document index

| File | Use |
|---|---|
| `docs/00_PROJECT_CHARTER.md` | Product goal, scope, actors, outcomes, boundaries |
| `docs/01_PRODUCT_REQUIREMENTS.md` | Testable functional/nonfunctional requirements and user journeys |
| `docs/02_SYSTEM_ARCHITECTURE.md` | Components, responsibilities, diagrams, interactions, failure behavior |
| `docs/03_DATA_AND_API_CONTRACTS.md` | Sources of truth, DocTypes, `ai_call_center` methods, events, error semantics |
| `docs/04_SECURITY_AND_PRIVACY.md` | Permissions, threat model, test-data policy, secrets and audit controls |
| `docs/05_TEST_STRATEGY.md` | Unit/contract/integration/e2e tests; required regression and failure cases |
| `docs/07_PR_WORKFLOW_AND_RELEASE_GATES.md` | Existing ValKhana PR workflow acceptance criteria and reviewer independence |
| `docs/08_DEMO_RUNBOOK.md` | Seed-data demonstration, expected outcomes and evidence collection |
| `docs/09_ARCHITECTURE_DECISIONS.md` | ADRs (v1.2 ADRs superseded where marked; v1.3 ADR-022–ADR-032) |
| `docs/10_UPSTREAM_AND_LICENSE_REGISTER.md` | v1.3 pin table, licences, due-diligence checklist |
| `docs/12_IMPLEMENTATION_CONTRACT_DETAILS.md` | Normative field-level contracts: identity, methods, DocTypes, journal, events |
| `docs/13_EMPLOYEE_AND_MANAGEMENT_EXPERIENCE.md` | Frappe employee workspace, Flow management assistant tools, MIS and DSS acceptance |
| `docs/14_ARCHITECTURE_CORRECTION_v1.3.md` | **Approved v1.3 architecture package** (governs architecture) |
| `docs/15_HARDENING_CHECKLIST.md` | Operator checklist for the synthetic pilot site |
| `docs/research/frappe.md` | Fact-only research: Frappe/ERPNext/CRM/Helpdesk/Telephony/WhatsApp (2026-11-28) |
| `docs/research/livekit.md` | Fact-only research: LiveKit server, Agents, starter, Inference, SIP (2026-11-28) |
| `docs/research/nod-n8n.md` | Fact-only research: Nod, n8n, OpenRouter, Frappe-native automation (2026-11-28) |
| `.github/PULL_REQUEST_TEMPLATE.md` | PR description, tests, risks, reviews, change provenance |
| `templates/ISSUE_TEMPLATE.md` | Issue/story template with acceptance criteria |
| `templates/REVIEW_EVIDENCE.md` | Reviewer/CI evidence for local PR records |
| the reference notes (not included in this export) | Authoritative editable Mermaid architecture and flow (v1.3) |
| the reference notes (not included in this export) | Historical (v1.2) summary of the uploaded voice-plan boundary; its backend wording is superseded by document 14 |
| the reference notes (not included in this export) | Complete original uploaded source, retained verbatim; current MVP scope takes precedence |
| `CHANGELOG.md` | Revision record and verification status; pending entries in `changelog.d/` |

## Document precedence and ambiguity resolution

1. **Document 14 governs architecture** (components, sources of truth, hosting, roadmap). **Document 12 governs field-level contracts** (method fields, DocType fields, journal and event semantics). Documents 00–11 and 13 must agree with both; any conflict is a documentation defect — document 14 wins for architecture and document 12 for contracts until it is fixed. A summary statement in any other document that is narrower or broader than documents 12 or 14 is a non-blocking documentation defect: documents 12/14 apply, the mismatch is logged under the documentation-drift open-contract item in document 12 and corrected by the next slice that touches the affected text.
2. **This MVP** uses one simulated business and synthetic users/customers. The old receptionist plan contemplates eventual multi-business and live telephony; those are future capabilities, not MVP requirements.
3. **Customer-facing voice** is the LiveKit agent in `agent/` (from `agent-starter-python`; worker in Docker on the product host, media and STT/TTS on LiveKit Cloud). Its business tools call only `ai_call_center` whitelisted methods. Live PSTN/SIP telephony stays out of MVP scope. Outbound calling and call hold are also out of current scope (owner 2026-12-10); not implemented.
4. **One workspace:** employees use the Frappe site (Desk, `/helpdesk`, `/crm`, single login); managers/CEOs/supervisors use the Flow assistant in the same site. n8n and other services do not create extra employee-facing workspaces.
5. **No invention of production status:** external dependencies and exact release compatibility are verified by actual install before being marked verified.
6. **Existing PR infrastructure stays authoritative:** do not alter the Full Send and Full Stop merge skills for this project.

## Start here

1. Read `docs/14_ARCHITECTURE_CORRECTION_v1.3.md`, then `docs/00_PROJECT_CHARTER.md`, `docs/01_PRODUCT_REQUIREMENTS.md` and `docs/09_ARCHITECTURE_DECISIONS.md`.
2. Phase 0 (GATE-00 → DOC-01 → APP-01 → APP-02 + gate tests) is complete; its record stays in the implementation backlog (not included in this export).
3. Milestone **M1′ = ARCH-01 → FND-01 → WF-02 → FND-02** (document 06). Work and hosting are governed by AGENTS.md (Preview, then Demo, on the product host), not by this list.
4. Then execute the rest of the v1.3 roadmap in dependency order, **one reviewable slice per PR**.
5. Enforce `docs/07_PR_WORKFLOW_AND_RELEASE_GATES.md` for every PR.
6. Run the complete demo in `docs/08_DEMO_RUNBOOK.md` only when all prerequisite features pass.

## Exit criteria

An approved demo user can converse with the LiveKit receptionist, retrieve approved knowledge, book/change/cancel a simulated appointment, create and escalate support tickets, see correct activity in the single Frappe workspace, observe an n8n follow-up, and ask the Flow assistant for role-scoped managerial reports/actions. Invalid actions fail safely. CI and the independent Opus exact-head review pass on the exact head SHA before merge.

## Implementation baseline v1.3
Documents 00–13 are aligned with document 14 as of v1.3. The PNG is a historical concept illustration; use the reference notes (not included in this export) for security boundaries and directed data flow. All test results, upstream pins, and live gate settings remain **unverified** until evidence is recorded. A missing dependency or incompatible upstream version blocks the affected slice, not grounds for silently expanding scope.

## Licence

This repository is **mixed-licence and source-available. It is not entirely open source.**

- `apps/ai_call_center/` (the Frappe app), the image recipe `deploy/compose/Containerfile.ai-call-center` with the build inputs of that image (`acc-main-entrypoint.sh`, which is `AGPL-3.0-or-later AND MIT`, `.dockerignore`, `nginx-acc-logging.conf`, `nginx-acc-limits.conf`, `acc-nginx-entrypoint.sh`, `build-image.sh`, `check-image-offline.sh`, `lib/pins.py`, `pins.json`, `requirements-bench.txt`), the Compose overlay and environment template that configure the app stack (`deploy/compose/compose.noproxy-local.yaml`, `deploy/compose/.env.example`), and the tests that import or execute them or the app are licensed under **GNU AGPL-3.0-or-later** (`LICENSES/AGPL-3.0-or-later.txt`).
- Independently developed owner components (the voice agent, n8n exports, other deploy scripts and configuration, CI scripts, other tests, documentation and root files) are licensed under the **PolyForm Noncommercial License 1.0.0** (`LICENSES/PolyForm-Noncommercial-1.0.0.txt`). PolyForm Noncommercial permits noncommercial use only.
- Third-party files keep their own MIT and Apache-2.0 licences. See [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
- Per-file licences are declared in [`REUSE.toml`](REUSE.toml). The root licence statement is [`LICENSE.md`](LICENSE.md).

**Commercial licences.** The copyright holder reserves the right to grant separate commercial licences for independently owned PolyForm components. Use of those components for commercial purposes requires such a licence. The AGPL parts are not covered by this reservation. Commercial licence contact: Contact the repository owner via GitHub.

Copyright (c) 2026 Jovaughn Bennett (ValKhana project).

This ownership claim does not extend to third-party software, upstream Frappe products, ERPNext or independently owned third-party contributions. Preserve all applicable upstream copyright notices and licensing obligations.

Developed with AI assistance under the direction of the copyright holder. Copyright is claimed to the extent it subsists.

Upstream software (Frappe Framework, ERPNext, Helpdesk, Frappe CRM, Telephony and others) is fetched at pinned commits and is included only in the image built from this repository's recipe. This repository provides the recipe to build that image and does not publish the image. Anyone who distributes an image built from it must meet the source obligations of the AGPL, GPL and LGPL components it contains. See [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
