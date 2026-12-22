# ai_call_center

Frappe v16 companion app providing the AI call-center policy boundary, idempotent operation journal (`AI Operation`), append-only audit log (`AI Action Log`), and synthetic seed data for the Demo Clinic MVP.

## License

This app is licensed under **GNU AGPL-3.0-or-later** (`AGPL-3.0-or-later`, see `license.txt`) — **approved by owner 2026-11-30** (recorded in [`docs/10`](../../docs/10_UPSTREAM_AND_LICENSE_REGISTER.md)).

Reasoning:
- `erpnext` is licensed under **GPL-3.0**.
- `crm`, `helpdesk`, and `telephony` are licensed under **AGPL-3.0**.
- `ai_call_center` declares `required_apps = ["frappe/erpnext", "frappe/helpdesk"]` and runs as a network-accessible server app on the same Frappe site. Under GPLv3 §13, GPL-3.0 and AGPL-3.0-or-later are compatible when combined, and AGPL-3.0-or-later satisfies the network-interaction terms of Helpdesk/CRM/Telephony while remaining compatible with ERPNext.

## Audit Log and Operation Journal

- `AI Action Log` is append-only: edits, deletes and renames are refused. It holds **no Link fields**: `reference_doctype` / `reference_name` and `operation` are read-only `Data` snapshots taken at insert, so renaming a referenced document can never rewrite audit rows.
- `AI Operation` identity fields (`principal`, `session_id`, `kind`, `idempotency_key`, `identity_key`) are immutable after insert, `identity_key` is unique, and the document refuses rename (`before_rename`), so log rows keep pointing at a valid operation.

## Synthetic Seed

The numbered files in `ai_call_center/seed/` are the **only** seed source. `ai_call_center.seeding.seed` applies them in filename order on `after_install` and `after_migrate`: insert-if-missing; existing records are never modified or recreated; the generated Holiday List window is refreshed. The Single `Appointment Booking Settings` is populated only while it has no agents configured, and never overwritten afterwards; the protected Single `AI Settings` is populated only while its `business` is empty (inside `boundary.trusted_write()`), and never overwritten afterwards. Its per-site `pepper_secret` (not in the seed file) is handled independently of `business`: a pepper already stored is always kept, and only a missing one is generated (inside `boundary.trusted_write()`, also on an otherwise configured site, where nothing else changes). There is intentionally **no** `fixtures` hook and no `fixtures/` directory, so `bench export-fixtures` cannot capture or overwrite non-seed site data.

| File | Content |
|---|---|
| `01_role.json` | Roles `AI Receptionist`, `AI Trusted Runtime` (no Desk access), `AI Operations Manager` (MIS-02, Desk access) and `AI Test Inbox` (BL-01, Desk access, people only; assigned to no seeded user) |
| `02_user.json` | 4 synthetic System Users @`example.test`, no passwords, `send_welcome_email = 0`: `reception.staff`, `clinic.manager` and `agent.one` with role `Sales User`, and `mis.mgr` with `AI Operations Manager` only (the MIS read-check principal; split from `clinic.manager` on 2026-12-08, which keeps `Sales User` only). Also `ai-receptionist@example.test` (role `AI Receptionist` only) and `ai-trusted-runtime@example.test` (role `AI Trusted Runtime` only), both Website Users seeded without API keys. Fresh sites only: an existing user is never modified. |
| `03_appointment_booking_settings.json` | Mon–Fri 09:00–17:00, 30-min slots, 14 days advance, one agent (`agent.one@example.test`) → capacity 1 per slot |
| `04_customer.json` | 3 synthetic Demo Clinic customers |
| `05_contact.json` | 4 synthetic contacts (`example.test` emails, `555-01xx` numbers) linked to the customers |
| `06_hd_article.json` | 3 knowledge-base articles (2 Published, 1 Draft) |
| `07_ai_settings.json` | `AI Settings`: business `Demo Clinic`, policy version, session/verification/challenge windows and limits (document 12 §1, §3) |

The `Demo Clinic Holidays` Holiday List is generated, not a static file: `ensure_holiday_list` keeps it covering **1 Jan of the current year → 31 Dec of the next year** (site clock). It runs before the files on install/migrate and **daily** from the scheduler, so ERPNext's booking-settings check (`from_date <= today <= to_date`) never expires on a running site.

## Management reports (MIS-02)

Native Frappe records in the `AI Call Center` module, synced by `bench migrate` (no custom UI): Script Reports `AI Operations KPIs` and `AI Staffing Suggestion` (roles `System Manager`, `AI Operations Manager`), three Number Cards, two Report-type Dashboard Charts and the `AI Operations` dashboard. Both reports are read-only, read every source with the caller's permissions (`ai_call_center/mis.py`), and report a missing or unreadable source as null with a reason. Definitions, the closed acceptance list and OC-19 are in [document 12 §3](../../docs/12_IMPLEMENTATION_CONTRACT_DETAILS.md).

## Management read tools (NOD-02b; the Nod client is retired)

Script Report `AI Team Queue` (management tool `team_queue_summary`; roles `AI Team Supervisor`, `AI Operations Manager`) and the covered read `ai_call_center.api.management_read.ticket_detail`. `ai_call_center/nod_access.py` (run after the seed on install and migrate) creates the role `AI Team Supervisor`, moves `HD Ticket.raised_by`/`contact`/`customer` to permission level 9 (Property Setters, level-9 Custom DocPerm rows for every role that reads level 7) and locks native HD Ticket reads of Nod-only supervisors to the two tools. Contract and closed acceptance list: [document 12 §2.2](../../docs/12_IMPLEMENTATION_CONTRACT_DETAILS.md).

## Tests

Frappe tests in `ai_call_center/tests/test_api.py` and `ai_call_center/tests/test_mis.py` run in WF-02 CI on a fresh pinned site and then a second time on the same site. In-process tests patch `Database.commit` and roll back; the single HTTP test commits and cleans up everything it committed (see the module docstring).
