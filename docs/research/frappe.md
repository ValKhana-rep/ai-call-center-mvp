# Frappe stack research: facts only (as of 2026-11-28)

Method: read-only GitHub API calls (`gh api`, `gh release list`), raw file reads, and WebFetch of docs.frappe.io. Nothing was installed or posted.
`GH/<repo>@<ref>/<path>` means `https://github.com/frappe/<repo>/blob/<ref>/<path>`. Release dates come from `https://github.com/frappe/<repo>/releases`.
"≥2wk" means published on or before 2026-11-14.

## 1. Frappe and ERPNext stable lines

| Repo | Branches | Latest stable (any age) | Latest ≥2wk | Notes |
|---|---|---|---|---|
| frappe | `version-16`, `version-15`, `develop` (default) | v16.61.0 (2026-11-24), v15.128.0 (2026-11-24) | **v16.56.0 (2026-11-10)**, v15.126.1 (2026-11-10) | v16 `requires-python >=3.14,<3.15`; v15 `>=3.11,<3.15` (GH/frappe@version-16/pyproject.toml, @version-15) |
| erpnext | `version-16`, `version-15`, `develop` | v16.61.0 (2026-11-25), v15.127.0 (2026-11-25) | **v16.55.0 (2026-11-12)**, v15.124.5 (2026-11-04) | v16.55.0 requires `frappe >=16.55.0,<17`; v16.61.0 requires `frappe >=16.60.0,<17` (GH/erpnext@<tag>/pyproject.toml) |

- The "Latest" badge on GitHub points to v16.x for both repos, so v16 is the current major line. v15 is still patched in parallel.
- A ≥2wk-consistent pair is frappe v16.56.0 + erpnext v16.55.0, since ERPNext requires frappe ≥16.55.0.
- frappe_docker `pwd.yml` pins `frappe/erpnext:v16.61.0` (GH/frappe_docker@main/pwd.yml).

## 2. App compatibility matrix

| App | Branches | Frappe range per branch (`[tool.bench.frappe-dependencies]`) | Latest release | Latest ≥2wk | v16-compatible? |
|---|---|---|---|---|---|
| crm | `version-16`, `version-15`, `main` (legacy v1.x), `develop` | v16: `>=16.0.0,<17.0.0`; v15: `>=15.0.0,<16.0.0`; develop: `>=16.0.0-dev,<=17.0.0-dev` | v16.5.0 (2026-11-26), v15.1.0 (2026-11-26) | v16.0.3 (2026-11-12) | Yes |
| helpdesk | `version-16`, `version-15`, `main` (legacy v1.x, last v1.32.0 2026-11-03), `develop` | v16: `frappe >=16.0.0,<17.0.0` + `telephony >=0.0.1,<1.0.0`; v15: `frappe >=15.123.1,<16`; develop: `frappe >=17.0.0-dev,<18` | v16.2.2 (2026-11-25), v15.2.1 (2026-11-25) | v16.1.0 (2026-11-04) | Yes. `required_apps = ["frappe/telephony"]` |
| telephony | `develop` only. No `version-16` branch (404). | develop: `frappe >=14.101.0,<=17.0.0-dev` | **No releases and no tags** | n/a | Yes by declared range (develop branch only) |
| whatsapp | `main`, `develop`. No version-N branch. | main/v1.4.0: `>=16.0.0-dev,<18.0.0`; v1.0.0: `<=17.0.0-dev` | v1.4.0 (2026-11-25) | v1.2.0 (2026-10-21) | Frappe v16 only (not v15). `requires-python >=3.14` |

Sources: GH/<app>@<branch-or-tag>/pyproject.toml; GH/helpdesk@version-16/helpdesk/hooks.py L10; `gh api repos/frappe/telephony/tags` returns an empty list.

**Incompatibility flags**
1. **CRM vs frappe/whatsapp.** Released CRM (version-16 and version-15 branches, including tag v16.5.0) hooks `doc_events` on doctype **"WhatsApp Message"** (GH/crm@version-16/crm/hooks.py ~L283).
   - The CRM v16 README names the community app **shridarpatil/frappe_whatsapp** for this (GH/crm@version-16/README.md L79).
   - frappe/whatsapp's doctypes are named **"WA Message", "WA Account", …** (GH/whatsapp@main/whatsapp/whatsapp/doctype/).
   - Only CRM **develop** hooks "WA Message". It has `crm/patches/v1_0/migrate_from_frappe_whatsapp.py`, which maps "WhatsApp Message" to the new doctypes, and its README says "needs the optional [WhatsApp](https://github.com/frappe/whatsapp) app" (GH/crm@develop/README.md L81).
   - ⇒ **No released CRM integrates with frappe/whatsapp.**
   - The CRM branch `fix/require-whatsapp-1.3.0` notes that the CRM frontend needs whatsapp ≥1.3.0 (`gh api repos/frappe/crm/branches/fix/require-whatsapp-1.3.0`).
2. **Helpdesk + WhatsApp.** Only an unreleased branch exists: `feat/whatsapp-integration` (https://github.com/frappe/helpdesk/branches). Released Helpdesk v16 has no WhatsApp hooks or doctypes.
3. **Helpdesk develop targets Frappe v17** (`>=17.0.0-dev`). Use `version-16`, not develop or main, with a v16 bench.
4. **telephony has no versioned releases.** Helpdesk pins only `>=0.0.1,<1.0.0`, so builds take the moving `develop` branch.
5. **Python 3.14 is required** by frappe v16 and by whatsapp (all tags).
6. **The CRM README compatibility table on version-16 is stale.** It still says "main – v1.x … v15.x & v16.x" (GH/crm@version-16/README.md L88-93), while the actual branches are version-15 and version-16.

## 3. Licenses (license file in each repo; SPDX as detected by GitHub)

| Repo | File | License text header | SPDX (GitHub detection) |
|---|---|---|---|
| frappe | LICENSE | "The MIT License" | MIT |
| erpnext | license.txt | GNU GPL Version 3, 29 June 2007 | GPL-3.0 (-only vs -or-later UNVERIFIED) |
| crm | LICENSE | GNU AGPL Version 3 | AGPL-3.0 (-only/-or-later UNVERIFIED) |
| helpdesk | LICENSE | GNU AGPL Version 3 | AGPL-3.0 (UNVERIFIED variant) |
| telephony | license.txt | GNU AGPL Version 3 | AGPL-3.0 (UNVERIFIED variant) |
| whatsapp | license.txt | "MIT License Copyright (c) [year] [fullname]" (template placeholder left in) | MIT |
| frappe_docker | LICENSE | — | MIT |
| (insights, ref only) | — | — | AGPL-3.0 |

Source: `gh api repos/frappe/<repo>/license`.

## 4. Data model / sources of truth

| Concept | Frappe core | ERPNext v16 | Frappe CRM v16 | Helpdesk v16 | telephony / whatsapp |
|---|---|---|---|---|---|
| Customer / org | — | `Customer` (selling) | `CRM Organization` | `HD Customer` (has `erpnext_customer` link field) | — |
| Contact | `Contact`, `Address` (frappe/contacts) | uses `Contact` | uses `Contact` (via child table `CRM Contacts.contact`, plus `CRM Deal.contact`) | `HD Ticket.contact` → `Contact`; `HD Customer.primary_contact` → `Contact` | `WA Profile` (whatsapp) |
| Lead | — | `Lead`, `Prospect` | `CRM Lead` | — | — |
| Deal / opportunity | — | `Opportunity` | `CRM Deal` (links `CRM Lead`, `CRM Organization`, `Contact`) | — | — |
| Quote | — | `Quotation` | via ERPNext integration | — | — |
| Support ticket | — | `Issue` (support) | — | `HD Ticket` | — |
| Appointment | `Event` (desk) | `Appointment` (crm module) | `CRM Task` only (no appointment doctype) | none | — |
| Call log | — | `Call Log` (+ `Incoming Call Settings`, `Voice Call Settings`, `Telephony Call Type`) | `CRM Call Log` (own; medium Manual/Twilio/Exotel) | via telephony `TP Call Log` | `TP Call Log` |
| WhatsApp message | — | — | hooks "WhatsApp Message" (community app); develop: "WA Message" | none released | `WA Message`, `WA Log`, `WA Template`, `WA Account`, `WA Settings`, `WA Flow`… |
| Comms | `Communication` | — | — | — | — |

Sources: GH/erpnext@version-16 tree (`erpnext/selling/doctype/customer`, `crm/doctype/lead|opportunity|prospect|appointment`, `support/doctype/issue`, `telephony/doctype/call_log`); GH/crm@version-16/crm/fcrm/doctype/; GH/helpdesk@version-16/helpdesk/helpdesk/doctype/; field lists from each doctype JSON.

**CRM → ERPNext integration** (single doctype `ERPNext CRM Settings`, GH/crm@version-16/crm/fcrm/doctype/erpnext_crm_settings/):
- Fields: `enabled`, `is_erpnext_in_different_site`, `erpnext_site_url`, `api_key`, `api_secret`, `erpnext_company`, `sync_products`, `sync_issues`, `create_customer_on_status_change`, `deal_status`.
- Creates an ERPNext **Customer** from a CRM Deal (`create_customer_from_deal`):
  - when the deal reaches the configured `deal_status` (hook `CRM Deal.on_update`), or
  - from `Sales Order.before_validate` (`create_customer_on_sales_order`).
  - It needs an Organization or a primary Contact. The Customer gets a custom field `crm_deal`.
- **Quotation:** `get_quotation_url` prefills a Quotation with `quotation_to: "Prospect"`; `create_prospect_in_remote_site` creates the Prospect. Quotation events notify the deal. Adds custom fields to Item, Quotation and Customer.
- Product sync: `Item.crm_product_code` ↔ `CRM Product`.
- Works on the same site or a remote site (via the API key/secret).

**Helpdesk ↔ ERPNext** (single doctype `ERPNext HD Settings` with field `enabled`; GH/helpdesk@version-16/helpdesk/hooks.py L138-157 and helpdesk/integrations/erpnext/):
- `Customer` after_insert/on_update/rename/on_trash keeps a linked **HD Customer** (`erpnext_customer`) in step, created and deleted together.
- `User Permission` and `DocShare` are mirrored "bidirectional HD↔ERP" (mirror_sync.py header comment).
- No Lead/Opportunity linkage.

**Duplication risk (facts)**
- The org entity exists three times: `Customer` (ERPNext), `CRM Organization` (CRM) and `HD Customer` (Helpdesk). Only Customer↔HD Customer is auto-synced. CRM Organization reaches Customer only on deal status or a Sales Order.
- Lead/deal exists twice: ERPNext `Lead`/`Opportunity`/`Prospect` and CRM `CRM Lead`/`CRM Deal`. No automatic sync was found other than Deal→Customer/Prospect.
- Call logs can exist three times: ERPNext `Call Log`, CRM `CRM Call Log`, telephony `TP Call Log`. CRM v16 carries its own Twilio/Exotel settings doctypes (`CRM Twilio Settings`, `CRM Exotel Settings`) and does not list telephony in required_apps (GH/crm@version-16/crm/hooks.py L16, `# required_apps = []`).
- Tickets exist twice: ERPNext `Issue` and `HD Ticket`.
- `Contact` (Frappe core) is the shared record across ERPNext, CRM and Helpdesk.

## 5. Booking / appointments (ERPNext v16)

- **`Appointment`** fields: `customer_name`, `customer_phone_number`, `customer_email`, `customer_skype`, `customer_details`, `scheduled_time`, `status` (Open/Unverified/Closed), `calendar_event` → `Event`, `appointment_with` (DocType) + `party` (Dynamic Link), `created_through_portal`, `email_verified`, `verification_token`.
  - Source: GH/erpnext@version-16/erpnext/crm/doctype/appointment/appointment.json
- **Controller logic** (appointment.py): it validates the schedule, backdating, the advance-booking window, holidays, slot timing / slot grid and slot availability.
  - On insert it auto-assigns an agent and **creates a calendar `Event`** (`link_auto_assign_and_create_calendar_event`), and reassigns if the agent is busy. It syncs and closes the Event when status changes.
  - It links the appointment to an existing Customer/Lead by email, or **creates a Lead** (`create_lead_and_link`).
  - It sends confirmation and verification emails.
- **`Appointment Booking Settings`** (single): `enable_scheduling`, `availability_of_slots` (child `Appointment Booking Slots`: `day_of_week`, `from_time`, `to_time`), `appointment_duration`, `number_of_agents`, `agent_list` (Assignment Rule User), `holiday_list`, `advance_booking_days`, `email_reminders`, `enable_appointment_portal`, `success_redirect_url`, `verification_link_expiry_duration`, `action_for_expired_unverified_appointments`.
- **Public booking page:** `erpnext/www/book_appointment/` (index.html/js/py + `verify/`). It is listed in website routes as `{"title": "Appointment Booking", "route": "/book_appointment"}` (GH/erpnext@version-16/erpnext/hooks.py L338).
- **Scheduler:** `appointment.handle_expired_unverified_appointments` (hooks.py ~L527).
- **CRM and Helpdesk:** neither has an appointment/booking doctype in the v16 doctype lists. CRM has `CRM Task` and holiday/service-day doctypes for SLA. Helpdesk has none.

## 6. frappe/telephony

- **What it is:** "Telephony for Frappe apps. Adds Exotel & Twilio integration in any Frappe app." (GH/telephony@develop/README.md)
- **Providers:** **Twilio** and **Exotel** only. The code tree has `telephony/twilio/*` and `telephony/exotel/handler.py`, with no other provider directories. Python dependency `twilio==8.5.0`.
- **Doctypes** (`telephony/ftelephony/doctype/`): `TP Call Log`, `TP Twilio Settings`, `TP Exotel Settings`, `TP Telephony Agent`, `TP Telephony Phone`, `TP SMS Log`, `TP OTP`, `TP OTP Settings`.
  - `TP Call Log` fields: `id`, `from`, `to`, `type` (Incoming/Outgoing), `status` (Initiated…No Answer), `duration`, `start_time`, `end_time`, `recording_url`, `receiver`/`caller` (User), `medium`, `telephony_medium` (Manual/Twilio/Exotel), `links` (child table linking to any doc).
- **Inbound endpoints:** guest-whitelisted, provider-specific only.
  - `exotel/handler.handle_request`
  - `twilio/api.voice`, `twilio_incoming_call_handler`, `update_recording_info`, `update_call_status_info`
  - `twilio/sms.*`, `email_otp.*`
- **No generic SIP, webhook-ingest, LiveKit or other provider support was found.** GitHub code search for "livekit" or "sip" returned nothing in telephony, crm or helpdesk (search index coverage UNVERIFIED; the tree listing supports this).
  - A generic path does exist: create `TP Call Log` (or `CRM Call Log`) through the standard REST `/api/resource` (§8). Manual medium = "Manual".
- **Integration:** Helpdesk v16 requires it (`required_apps`) and ships `TwilioCallUI.vue` and `ExotelCallUI.vue`, plus patch `add_telephony_app.py`. The README says webhook setup lives in the consumer app's docs (https://docs.frappe.io/helpdesk/twilio, https://docs.frappe.io/helpdesk/exotel). CRM v16 does not use this app; it has its own built-in Twilio/Exotel and `CRM Call Log`.

## 7. frappe/whatsapp (v1.4.0)

- **Provider:** "Official WhatsApp integration for Frappe apps, built on **Meta's WhatsApp Business Cloud API**." (GH/whatsapp@main/README.md)
- **Doctypes:** `WA Account`, `WA Account Append`, `WA Settings`, `WA Message`, `WA Message Interactive Button`, `WA Message List Item`, `WA Profile`, `WA Template`, `WA Template Button`, `WA Template Variable`, `WA Flow`, `WA Language`, `WA Log`.
- **Features** (README):
  - Inbound via a Meta webhook. Each message becomes a `WA Message`; each new sender becomes a `WA Profile`.
  - Send text, media, reactions, interactive buttons/lists and templates, with Sent/Delivered/Read status.
  - Template management with Meta approval and daily sync.
  - A WhatsApp channel in Frappe Notification.
  - WhatsApp Flows.
  - A whitelisted client API plus a Vue component lib (`@whatsapp/ui`) for host apps.
  - `WA Log`, which records every webhook, API call and send.
- **Requirements** (README "Set up the Meta side"):
  - A Meta developer app of type **Business** with the WhatsApp product.
  - App ID, WhatsApp Business Account ID and Phone Number ID.
  - A permanent token from a Business Settings **System User** with `whatsapp_business_messaging` and `whatsapp_business_management` permissions.
  - Meta pricing / paid status: **UNVERIFIED (not stated in repo)**.
- **Integration:** CRM develop only (see §2 flag 1). Helpdesk: unreleased branch only.

## 8. APIs, auth and permissions

- **Auth** (https://docs.frappe.io/framework/user/en/api/rest):
  - Per-user API key/secret: User → Settings → API Access → Generate Keys. The secret is shown once.
  - Header: `Authorization: token api_key:api_secret`.
  - Also session login (`POST /api/method/login`) and OAuth Bearer.
  - Requests run **as that user, with that user's roles checked**. The docs suggest a separate API user.
- **REST:**
  - `/api/resource/:doctype`: GET list with `fields`, `filters`, `or_filters`, `order_by`, `limit_start`, `limit_page_length` (default 20); POST create.
  - `/api/resource/:doctype/:name`: GET / PUT / DELETE.
  - `/api/method/<dotted.path>`: whitelisted methods only. Use GET for reads and POST for writes (auto-commit).
  - `/api/method/upload_file`: multipart upload.
  - A `/api/v2` endpoint: UNVERIFIED (not on that page).
- **Permissions:**
  - Role permissions grant access per doctype.
  - **User Permissions** (`Allow` doctype + `For Value`, optional `Apply To All Document Types` / `Applicable For`) restrict a user to specific linked records.
  - "Apply strict permissions" in System Settings governs users without User Permissions (https://docs.frappe.io/erpnext/user/manual/en/user-permissions).
  - Doctypes `Role` and `User Permission` exist in GH/frappe@version-16/frappe/core/doctype/.
- **Webhooks** (Webhook doctype, GH/frappe@version-16/frappe/integrations/doctype/webhook/webhook.json; https://docs.frappe.io/framework/user/en/guides/integration/webhooks):
  - Fields: `webhook_doctype`, `webhook_docevent` (after_insert/on_update/on_submit/on_cancel/on_trash/on_update_after_submit/on_change/workflow…), `condition`, `request_url`, `is_dynamic_url`, `request_method` (POST/PUT/DELETE), `request_structure` (Form URL-Encoded/JSON), `webhook_json` (Jinja), `webhook_headers`, `enable_security` + `webhook_secret`, `timeout`, `background_jobs_queue`.
  - Signing: header `X-Frappe-Webhook-Signature`, base64 HMAC-SHA256.
  - Requests are sent via `enqueue_webhook` (background job; webhook.py L151).
  - Webhook request log on success.
- **Server Scripts** (server_script.json):
  - `script_type`: DocType Event / Scheduler Event / Permission Query / API / Workflow Task.
  - API scripts are exposed at `/api/method/<api_method>`, with `allow_guest` and rate-limit fields.
  - **Disabled by default since v15**: enable with `bench set-config -g server_script_enabled true` (https://docs.frappe.io/framework/user/en/desk/scripting/server-script).

## 9. frappe_docker (latest v4.3.0, 2026-11-20; ≥2wk: v4.2.0, 2026-10-30)

- **Custom image** (GH/frappe_docker@main/docs/02-setup/02-build-setup.md):
  - `apps.json` is a list of `{"url", "branch"}`.
  - The doc example uses erpnext `version-16`, hrms `version-16` and helpdesk **`main`**. Note that helpdesk `main` is the legacy v1.x line; `version-16` exists.
  - `apps.json` is passed as a BuildKit **secret** (`--secret=id=apps_json,src=apps.json`, never `--build-arg`).
  - Images: `images/layered/Containerfile` or `images/custom/Containerfile`. `FRAPPE_BRANCH` defaults to `version-16`. `DEBIAN_BASE` defaults to trixie (bookworm for v15).
  - Needs Docker BuildKit/Buildx or Podman/Buildah.
- **Compose:**
  - `compose.yaml` is the production base; `pwd.yml` is a disposable single-file demo.
  - Overrides: mariadb, mariadb-shared, mariadb-secrets, **postgres**, redis, noproxy (:8080), proxy (Traefik :80), traefik(-ssl), nginxproxy(-ssl), https, custom-domain(-ssl), multi-bench(-ssl), bind-mount-{sites,db-data,redis-queue}, backup-cron, migrator (GH/frappe_docker@main/docs/02-setup/05-overrides.md).
  - `pwd.yml` services: backend, configurator, create-site, db (`mariadb:11.8`), frontend, queue-long, queue-short, redis-queue, redis-cache (`redis:6.2-alpine`), scheduler, websocket.
- **MariaDB vs PostgreSQL:**
  - frappe_docker offers `compose.postgres.yaml`.
  - ERPNext v16 has `server-tests-postgres.yml`, but it runs only on PRs labelled `postgres`. `server-tests-mariadb.yml` runs on schedule (GH/erpnext@version-16/.github/workflows/).
  - CRM and Helpdesk v16 CI use only `mariadb:10.6`. whatsapp and telephony CI use only `mariadb:11.8`.
  - ⇒ Postgres support for CRM/Helpdesk/telephony/whatsapp: **UNVERIFIED (not CI-tested)**.
- **RAM/CPU minimums:** **none found** in the frappe_docker docs, README or troubleshooting pages, nor on the ERPNext docs page checked. UNVERIFIED.

## 10. Native reporting (frappe v16, no extra app)

- `Report` types: Report Builder / Query Report / Script Report / Custom Report (GH/frappe@version-16/frappe/core/doctype/report/report.json).
- `Dashboard Chart`: chart_type Count/Sum/Average/Group By/Custom/Report; type Line/Bar/Percentage/Pie/Donut/Heatmap; timespans and intervals (dashboard_chart.json).
- `Number Card`: function Count/Sum/Average/Min/Max; type Document Type/Report/Custom (number_card.json).
- `Dashboard`, `Kanban Board` and Workspaces exist in frappe/desk.
- CRM v16 has its own `CRM Dashboard` (layout/user/private) and `CRM Insights Dashboard` doctypes. The CRM README table / tree also lists `crm_insights_dashboard`.
- **Frappe Insights** is a separate app (frappe/insights, AGPL-3.0, v3.51.0 2026-11-26) and is not native (https://docs.frappe.io/erpnext/user/manual/en/dashboard).
