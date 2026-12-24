from ai_call_center.reexports import REEXPORTS as _REEXPORTS

app_name = "ai_call_center"
app_title = "AI Call Center"
app_publisher = "Jovaughn Bennett (ValKhana project)"
app_description = "AI call-center policy boundary, operation journal, and audit log for Frappe"
app_email = "ops@example.test"
app_license = "AGPL-3.0-or-later"

# Apps
# ------------------

required_apps = ["frappe/erpnext", "frappe/helpdesk"]

# Synthetic seed (see ai_call_center/seeding.py)
# ----------------------------------------------
# The numbered files in ai_call_center/seed/ are the only seed source and are imported in order
# by an explicit, idempotent hook. There is intentionally NO `fixtures` declaration, so
# `bench export-fixtures` has nothing to export and cannot capture non-seed site data.

# NOD-02b: nod_access.apply runs last (HD Ticket field level 9 + Custom DocPerm rows need the Helpdesk setup above).
# F-EVT (S2): the booking-blind share cleanup runs after it, so every install and migrate removes the DocShares of
# booking records held by booking-blind principals or granted to everyone (booking_guard.apply_blind_share_cleanup).
after_install = [
	"ai_call_center.seeding.seed",
	"ai_call_center.booking_setup.setup",
	"ai_call_center.kb_tkt_setup.setup",
	"ai_call_center.ticket_setup.setup",
	"ai_call_center.nod_access.apply",
	"ai_call_center.booking_guard.apply_blind_share_cleanup",
	"ai_call_center.booking_guard.apply_agent_follow_cleanup",
]
# I6b (council D1): expire outstanding approvals before any schema or patch change, so none bound to the old session
# binding survives the Frappe v16.65 SID hash migration. Runs before the patches, so the drain sees the old schema.
before_migrate = [
	"ai_call_center.management.before_migrate_drain_approvals",
]
after_migrate = [
	"ai_call_center.seeding.seed",
	"ai_call_center.booking_setup.setup",
	"ai_call_center.kb_tkt_setup.setup",
	"ai_call_center.ticket_setup.setup",
	"ai_call_center.nod_access.apply",
	"ai_call_center.booking_guard.apply_blind_share_cleanup",
	"ai_call_center.booking_guard.apply_agent_follow_cleanup",
	# I2b C11-C13 (docs/12 §2.7): flags the Flow Triggers, Public Flow Agents and Flow User holders. Flags, never changes.
	"ai_call_center.flow_guard.assert_flow_controls",
	# I6b (council D5, C13 pattern): FLAG (log + audit, never change) enabled core Automation flows and Auto Repeats that
	# target ACC protected or audited doctypes or run as an AI user. The run-time refusal is the "*" doc_events hook below.
	"ai_call_center.automation_guard.flag_automation_rows",
	# Council D2 pilot agent (flow_pilot.py): off unless the site enables it, the masking hook exists and an OpenRouter key is set.
	"ai_call_center.flow_pilot.ensure_pilot_config",
	# D3 (deploy/README.md 5.1): fails the migrate when Insights content breaks one of the five security settings.
	# It first commits allow_download = 0, deletes the unstored AI Action Log table rows Insights lists on its own
	# (final OMEN rehearsal F-1: Insights installed AFTER this app, as on the Hub), then throws on what is left.
	"ai_call_center.insights_security.assert_compliant",
	# S1-8 (transcripts.md section 2): fails the migrate on any transcript DocShare (count only, never deletes).
	"ai_call_center.api.transcripts.audit_transcript_shares",
]

# US-E1: before a Document Follow digest job, drop the Appointment follows of users who may not e-mail the booking.
before_job = [
	"ai_call_center.booking_guard.before_follow_digest_job",
	# X-11b (docs/12 §1.11): the same idempotent identity-filter install, so RQ workers (no before_request) format call
	# logs through the filters too.
	"ai_call_center.upstream_guard.install_identity_filters",
	# I2b C3 (docs/12 §2.7): marks a Flow background tool job, so the in-process ACC path refuses it.
	"ai_call_center.flow_guard.mark_flow_background_job",
	# README 5.1 setting 1 at run time: refuses Insights' Data Store import job for a protected table, before it reads a row.
	"ai_call_center.insights_security.refuse_protected_import_job",
]

scheduler_events = {
	# S1-4c G1 (PR G): empty the caller's name and number 30 days after saving, or 7 days after resolution.
	"daily": [
		"ai_call_center.seeding.ensure_holiday_list",
		"ai_call_center.callback_details.purge",
	],
	# NOD-02c (docs/12 §3 "NOD-02c"): mark lapsed management proposals expired/revoked + audit.
	"hourly": ["ai_call_center.management.sweep_proposals"],
	# AUTO-02 (docs/12 §4.1): lease expiry, 2-minute reconcile and due retries of outbound events.
	# SEC-02d: repeat a staff-session revocation that did not complete (staff_sessions.PENDING_KEY).
	"cron": {
		"* * * * *": ["ai_call_center.delivery.run_scheduled", "ai_call_center.staff_sessions.retry_pending"],
		# S1-9 (notifications.md §6): clear stale "customer on the line" flags (acc_call_live) every 5 minutes.
		# S1-14: Flow daemon health alarm (flow_watchdog.py). Starts nothing; never raises.
		"*/5 * * * *": [
			"ai_call_center.api.calls.clear_stale_live",
			"ai_call_center.flow_watchdog.check_flow_daemon",
		],
	},
}

# AI boundary (FND-02, docs/12 §1.1): classify -> enforce after authentication -> envelope + audit
# --------------------------------------------------------------------------------------------
before_request = [
	"ai_call_center.boundary.before_request",
	# SEC-02d (docs/12 §1.7): a revoked staff sid re-cached in Redis resumes as an expired session.
	"ai_call_center.staff_sessions.before_request",
	# X-11b (docs/12 §1.11): the CRM, Telephony and Helpdesk call-log identity filters, installed once per process.
	"ai_call_center.upstream_guard.install_identity_filters",
]
# AUTO-02 (docs/12 §4.1): the `AI Automation` principal may reach only its own covered methods. `enforce`
# (request gate) answers non-app requests first; `confine_principal` then refuses the allowlisted names.
# Applies to requests that reach these hooks. Frappe runs its own password login first for `cmd=login` and
# `/api/method/login` only; a successful one can create a session before a hook's 403 (the seeded user has no password).
# The upload guard's static v2 route (upload_guard.refuse_v2_static_upload_route) runs here, after Frappe has authenticated
# the request: POST /api/v2/method/upload_file bypasses the override map, so this is the one route the override wrappers
# do not cover (not before_request, which runs earlier). A request with a truthy legacy cmd is skipped there (Frappe
# dispatches it to execute_cmd, which applies the override). Every other upload-route check is in an override wrapper.
auth_hooks = [
	# SEC-02d (docs/12 §1.7): a user whose credential revocation did not complete is a Guest, first, before any other check.
	"ai_call_center.staff_sessions.enforce_pending",
	"ai_call_center.boundary.enforce",
	"ai_call_center.api.automation.confine_principal",
	"ai_call_center.upload_guard.refuse_v2_static_upload_route",
]
after_request = ["ai_call_center.boundary.after_request"]

# Desk metadata writes on the protected AI DocTypes (FND-02, docs/12 §1.2): these native Desk methods
# write `_liked_by` / `_user_tags` / `_assign` / `_comments` with raw frappe.db calls (no controller),
# so each is wrapped: refused + audited on protected DocTypes, delegated unchanged otherwise.
# Must equal ai_call_center.desk_guard.GUARDED (asserted by the test suite).
# G3: the Desk notification counter for Event calls the native get_events in Python (not interceptable by name).
notification_config = "ai_call_center.desk_guard.get_notification_config"

# P2 staff join: a "Join AI call" button on the Desk HD Ticket form while a warm transfer is pending.
doctype_js = {
	"HD Ticket": "public/js/hd_ticket_join.js",
	"Appointment": "public/js/appointment_treatment.js",
}
# The Appointment Treatment field stores codes; the form script shows the catalogue names sent at boot.
extend_bootinfo = "ai_call_center.booking_setup.boot_treatments"

# W7 staff notice (Desk only): a realtime toast for an escalated call that needs a human, a form headline and a
# Desk list "On the line" indicator. The list file is the only place that reads the protected acc_call_live field
# for display; Helpdesk SPA lists are not changed.
app_include_js = ["/assets/ai_call_center/js/acc_call_notify.js"]
doctype_list_js = {"HD Ticket": "public/js/hd_ticket_list.js"}

# Setup wizard guard (Frappe upstream gap, docs/12 §1.11): the setup wizard's whitelisted writers and the signup
# reader are refused for every session user except Administrator, on every transport. Upstream Telephony's
# Twilio application list is refused for every session user except System Manager and Administrator (upstream_guard).
# This map is the composition of every override (the test suite asserts it): the setup wizard and upstream guards
# (setup_guard.GUARDED, upstream_guard.GUARDED_UPSTREAM, keyed by their native paths), the upload route and Helpdesk's
# bulk_insert (upload_guard.OVERRIDE_KEYS and BULK_INSERT_KEY, §1.11), the Desk metadata guards (desk_guard.GUARDED) and
# the SEC-02d User Permission wrappers (staff_sessions.WRAPPED). A new entry needs its guard module's table updated too.
# The other dotted names of those natives (upstream re-exports) come from reexports.REEXPORTS (last entry).
override_whitelisted_methods = {
	"frappe.desk.page.setup_wizard.setup_wizard.setup_complete": (
		"ai_call_center.setup_guard.setup_complete"
	),
	"frappe.desk.page.setup_wizard.setup_wizard.initialize_system_settings_and_user": (
		"ai_call_center.setup_guard.initialize_system_settings_and_user"
	),
	"frappe.desk.page.setup_wizard.setup_wizard.load_messages": "ai_call_center.setup_guard.load_messages",
	"frappe.desk.page.setup_wizard.setup_wizard.load_user_details": (
		"ai_call_center.setup_guard.load_user_details"
	),
	"telephony.twilio.api.fetch_applications": "ai_call_center.upstream_guard.fetch_applications",
	# X-11b (docs/12 §1.11; upstream_guard.GUARDED_UPSTREAM_CALLS): methods that take required arguments. The
	# upload route cannot reach them (it calls a method with no arguments), so they are not in upload_guard.
	"crm.fcrm.doctype.erpnext_crm_settings.erpnext_crm_settings.prefill_quotation_items": (
		"ai_call_center.upstream_guard.prefill_quotation_items"
	),
	"telephony.api.get_call_log": "ai_call_center.upstream_guard.get_call_log",
	"telephony.api.get_contact_by_phone_number": "ai_call_center.upstream_guard.get_contact_by_phone_number",
	"telephony.api.create_call_log": "ai_call_center.upstream_guard.create_call_log",
	"crm.api.settings.create_email_account": "ai_call_center.upstream_guard.crm_create_email_account",
	"helpdesk.api.settings.email.create_email_account": (
		"ai_call_center.upstream_guard.helpdesk_create_email_account"
	),
	# X-11b addendum (assessment A22, A12, A14; upstream_guard.GUARDED_UPSTREAM_CALLS): the CRM phone lookups and the
	# Frappe sidebar and dock unmark methods, which take required arguments.
	"crm.integrations.api.get_contact_by_phone_number": (
		"ai_call_center.upstream_guard.crm_get_contact_by_phone_number"
	),
	"crm.integrations.api.get_contact_lead_or_deal_from_number": (
		"ai_call_center.upstream_guard.crm_get_contact_lead_or_deal_from_number"
	),
	# CRM 16.8 no longer re-exports the whitelisted lookups from crm.integrations.twilio.api, crm.integrations.exotel.handler
	# or crm.api.whatsapp (they import the non-whitelisted find_* variants), so only the CRM Call Log alias remains.
	"crm.fcrm.doctype.crm_call_log.crm_call_log.get_contact_by_phone_number": (
		"ai_call_center.upstream_guard.crm_get_contact_by_phone_number"
	),
	"crm.fcrm.doctype.crm_call_log.crm_call_log.get_call_log": "ai_call_center.upstream_guard.crm_get_call_log",
	"frappe.desk.doctype.sidebar.sidebar.reset_app_sidebar": "ai_call_center.upstream_guard.reset_app_sidebar",
	"frappe.desk.doctype.sidebar.sidebar.unmark_as_standard": (
		"ai_call_center.upstream_guard.sidebar_unmark_as_standard"
	),
	"frappe.desk.doctype.dock.dock.unmark_as_standard": "ai_call_center.upstream_guard.dock_unmark_as_standard",
	# Insights (owner decisions 3 and 4; upstream_guard.GUARDED_UPSTREAM_CALLS): the dashboard image and preview need
	# Insights' own `can_download`; the four `api/ai/*` endpoints are refused for every caller. The test modules that
	# re-export these natives are listed in reexports.py.
	"insights.api.view.get_dashboard_image": "ai_call_center.upstream_guard.insights_dashboard_image",
	"insights.api.view.get_dashboard_preview": "ai_call_center.upstream_guard.insights_dashboard_preview",
	"insights.api.ai.search.search_content": "ai_call_center.upstream_guard.insights_search_content",
	"insights.api.ai.search.search_columns": "ai_call_center.upstream_guard.insights_search_columns",
	"insights.api.ai.lineage.describe_query": "ai_call_center.upstream_guard.insights_describe_query",
	"insights.api.ai.verify.verify_workbook": "ai_call_center.upstream_guard.insights_verify_workbook",
	# Option C-M row reads (owner ruling 2026-12-10; upstream_guard.INSIGHTS_ROW_READ_ROLES, INSIGHTS_MAX_PAGE and the
	# per-user counters). Each row-level native is wrapped; the Builder's authoring twins are administrator-only.
	"insights.api.view.get_chart_data": "ai_call_center.upstream_guard.insights_chart_data",
	"insights.api.view.get_chart_count": "ai_call_center.upstream_guard.insights_chart_count",
	"insights.api.view.get_drill_data": "ai_call_center.upstream_guard.insights_drill_data",
	"insights.api.view.get_drill_rows_values": "ai_call_center.upstream_guard.insights_drill_rows_values",
	"insights.api.view.get_drill_rows_range": "ai_call_center.upstream_guard.insights_drill_rows_range",
	"insights.api.view.get_filter_values": "ai_call_center.upstream_guard.insights_filter_values",
	"insights.api.view.get_filter_range": "ai_call_center.upstream_guard.insights_filter_range",
	"insights.api.view.get_card_values": "ai_call_center.upstream_guard.insights_card_values",
	"insights.api.view.get_card_range": "ai_call_center.upstream_guard.insights_card_range",
	"insights.api.authoring.get_chart_data": "ai_call_center.upstream_guard.insights_authoring_chart_data",
	"insights.api.authoring.get_chart_count": "ai_call_center.upstream_guard.insights_authoring_chart_count",
	"insights.api.authoring.get_drill_data": "ai_call_center.upstream_guard.insights_authoring_drill_data",
	"insights.api.authoring.get_drill_rows_values": "ai_call_center.upstream_guard.insights_authoring_drill_rows_values",
	"insights.api.authoring.get_drill_rows_range": "ai_call_center.upstream_guard.insights_authoring_drill_rows_range",
	# F-1 (PR #71 review B-1; upstream_guard.insights_update_data_source_tables): "Update Tables" re-lists the site tables
	# with bulk_insert (no document event), so the wrapper runs the native, then purges the AI Action Log listing.
	"insights.api.data_sources.update_data_source_tables": (
		"ai_call_center.upstream_guard.insights_update_data_source_tables"
	),
	# Upload route guard (upload_guard, docs/12 §1.11): frappe.handler.upload_file resolves a form ``method`` without the
	# override map, so the override sits on the dispatch of every name (legacy cmd, v1, v2, MCP call_method; the dotted
	# aliases are frappe.handler.upload_file, frappe.api.v2.upload_file and helpdesk.extends.data_import.upload_file), and
	# the wrapper refuses a guarded ``method``. Helpdesk's bulk_insert calls the handler in-process with the same form, so
	# it is wrapped too (last entry). The static v2 route /api/v2/method/upload_file bypasses this map and is guarded by the
	# auth_hooks entry above. Must equal ai_call_center.upload_guard.OVERRIDE_KEYS + BULK_INSERT_KEY (asserted by the tests).
	"upload_file": "ai_call_center.upload_guard.upload_file",
	"frappe.handler.upload_file": "ai_call_center.upload_guard.upload_file",
	"frappe.api.v2.upload_file": "ai_call_center.upload_guard.upload_file",
	# Helpdesk's data_import re-exports the handler at module level (its bulk_insert calls it in-process).
	"helpdesk.extends.data_import.upload_file": "ai_call_center.upload_guard.upload_file",
	"helpdesk.extends.data_import.bulk_insert": "ai_call_center.upload_guard.bulk_insert",
	"frappe.desk.like.toggle_like": "ai_call_center.desk_guard.toggle_like",
	"frappe.desk.doctype.tag.tag.add_tag": "ai_call_center.desk_guard.add_tag",
	"frappe.desk.doctype.tag.tag.add_tags": "ai_call_center.desk_guard.add_tags",
	"frappe.desk.doctype.tag.tag.remove_tag": "ai_call_center.desk_guard.remove_tag",
	"frappe.desk.form.assign_to.add": "ai_call_center.desk_guard.assign_add",
	"frappe.desk.form.assign_to.add_multiple": "ai_call_center.desk_guard.assign_add_multiple",
	"frappe.desk.form.assign_to.remove": "ai_call_center.desk_guard.assign_remove",
	"frappe.desk.form.assign_to.remove_multiple": "ai_call_center.desk_guard.assign_remove_multiple",
	"frappe.desk.form.utils.add_comment": "ai_call_center.desk_guard.add_comment",
	# SEC-02a: the RPC secret read is refused on protected DocTypes (AI Settings.pepper_secret).
	"frappe.client.get_password": "ai_call_center.desk_guard.get_password",
	# R1: the calendar view reads Public events with raw SQL (no permission query conditions).
	"frappe.desk.doctype.event.event.get_events": "ai_call_center.desk_guard.get_events",
	# Helpdesk onboarding endpoint leaks ticket existence / earliest owned ticket via raw get_all.
	"helpdesk.api.onboarding.get_first_ticket": "ai_call_center.desk_guard.get_first_ticket",
	# US-E1: print entry points that can render a booking; the legacy WeasyPrint branches bypass before_print.
	# Must equal ai_call_center.desk_guard.GUARDED (asserted by the test suite).
	"frappe.www.printview.get_html_and_style": "ai_call_center.desk_guard.get_html_and_style",
	"frappe.www.printview.get_rendered_raw_commands": "ai_call_center.desk_guard.get_rendered_raw_commands",
	"frappe.utils.print_format.download_pdf": "ai_call_center.desk_guard.print_download_pdf",
	"frappe.utils.print_format.download_multi_pdf": "ai_call_center.desk_guard.print_download_multi_pdf",
	"frappe.utils.print_format.download_multi_pdf_async": (
		"ai_call_center.desk_guard.print_download_multi_pdf_async"
	),
	"frappe.utils.print_format.print_by_server": "ai_call_center.desk_guard.print_by_server",
	"frappe.utils.print_format_generator.download_pdf": "ai_call_center.desk_guard.generator_download_pdf",
	"frappe.utils.print_format_generator.render_builder_preview": (
		"ai_call_center.desk_guard.render_builder_preview"
	),
	"frappe.utils.print_format_generator.download_builder_preview_pdf": (
		"ai_call_center.desk_guard.download_builder_preview_pdf"
	),
	"frappe.utils.weasyprint.download_pdf": "ai_call_center.desk_guard.weasyprint_download_pdf",
	"frappe.utils.weasyprint_legacy.download_pdf": "ai_call_center.desk_guard.legacy_download_pdf",
	# E1 e-mail gate (booking_guard.refuse_agent_appointment_email): native email.make checks ``email`` through the
	# share fallback, which a read share satisfies.
	"frappe.core.doctype.communication.email.make": "ai_call_center.desk_guard.communication_email_make",
	# E1 follow gate: follow digests e-mail the booking's changes to the follower.
	"frappe.desk.form.document_follow.follow_document": "ai_call_center.desk_guard.follow_document",
	"frappe.desk.form.document_follow.update_follow": "ai_call_center.desk_guard.update_follow",
	# SEC-02d (docs/12 §1.7): native bulk User Permission writes without document events; the
	# wrappers delegate unchanged, then revoke the affected user's sessions. Must equal
	# ai_call_center.staff_sessions.WRAPPED.
	"frappe.core.doctype.user_permission.user_permission.clear_user_permissions": (
		"ai_call_center.staff_sessions.clear_user_permissions"
	),
	"frappe.core.doctype.user_permission.user_permission.add_user_permissions": (
		"ai_call_center.staff_sessions.add_user_permissions"
	),
	# Upstream re-exports of the natives above (reexports.py, docs/12 §1.11): the override applies to the requested name,
	# so each one is routed to the same wrapper as the canonical name.
	**{alias: wrapper for wrapper, aliases in _REEXPORTS.items() for alias in aliases},
}

# KB-TKT ticket tools (docs/12 §3 "KB-TKT tickets"; OC-7, OC-10, K3): HD Ticket AI fields and assignment
# (ToDo) protection, AI principals denied native HD Ticket access, no Email Queue row during a tool write.
# ------------------------------------------------------------------------------------------------
has_permission = {
	# NOD-02b (deny-only, ANDed with the KB-TKT guard below): Nod-only supervisors read only their own teams' tickets.
	"HD Ticket": [
		"ai_call_center.ticket_guard.ticket_has_permission",
		"ai_call_center.nod_access.ticket_has_permission",
	],
	"Comment": "ai_call_center.ticket_guard.comment_has_permission",
	"Appointment": "ai_call_center.booking_guard.appointment_has_permission",
	# R1: the Event and ToDo a booking creates are not readable by AI principals (F-EVT: nor by Nod-only ones).
	# L-21, L-69: a Website User reads no Event at all; Frappe ANDs the entries.
	"Event": [
		"ai_call_center.booking_guard.ai_blind_has_permission",
		"ai_call_center.event_guard.event_has_permission",
	],
	"Event Participants": [
		"ai_call_center.booking_guard.ai_blind_has_permission",
		"ai_call_center.event_guard.event_participant_has_permission",
	],
	# ToDo carries both guards (KB-TKT assignment protection, BOOK-03 AI-blind); Frappe ANDs them.
	"ToDo": [
		"ai_call_center.ticket_guard.todo_has_permission",
		"ai_call_center.booking_guard.ai_blind_has_permission",
	],
	"Communication": "ai_call_center.booking_guard.ai_blind_has_permission",
	"Communication Link": "ai_call_center.booking_guard.ai_blind_has_permission",
	# NOD-02c: a proposal is readable only where its target HD Ticket is (Helpdesk team restrictions).
	"AI Management Proposal": "ai_call_center.management.proposal_has_permission",
	# FLOW-PARITY T16: a pilot agent's Flow Session and Flow Run are readable only by their owner (deny-only).
	"Flow Session": "ai_call_center.flow_guard.pilot_session_has_permission",
	"Flow Run": "ai_call_center.flow_guard.pilot_session_has_permission",
	# S1-8 (W9, owner ruling T2): deny first; read through the form only.
	"AI Call Transcript": "ai_call_center.api.transcripts.transcript_has_permission",
}
permission_query_conditions = {
	# NOD-02b (deny-only, ANDed with the KB-TKT condition below): Nod-only supervisors see only their own teams' tickets.
	"HD Ticket": [
		"ai_call_center.ticket_guard.ticket_permission_query_conditions",
		"ai_call_center.nod_access.ticket_query_conditions",
	],
	"Comment": "ai_call_center.ticket_guard.comment_permission_query_conditions",
	"Event": [
		"ai_call_center.booking_guard.ai_blind_query_conditions",
		"ai_call_center.event_guard.event_query_conditions",
	],
	"Event Participants": [
		"ai_call_center.booking_guard.ai_blind_query_conditions",
		"ai_call_center.event_guard.event_participant_query_conditions",
	],
	"ToDo": [
		"ai_call_center.ticket_guard.todo_permission_query_conditions",
		"ai_call_center.booking_guard.ai_blind_query_conditions",
	],
	"Communication": "ai_call_center.booking_guard.ai_blind_query_conditions",
	"Communication Link": "ai_call_center.booking_guard.ai_blind_query_conditions",
	# F-EVT (S1): list, report and get_list paths of the booking Appointment (customer name and e-mail) for
	# booking-blind principals; the same short-circuit as the has_permission hook (booking_write_active).
	"Appointment": "ai_call_center.booking_guard.ai_blind_query_conditions",
	# NOD-02c: a proposal is readable only where its target HD Ticket is (Helpdesk team restrictions).
	"AI Management Proposal": "ai_call_center.management.proposal_permission_query_conditions",
	# FLOW-PARITY T16: a pilot agent's Flow Session and Flow Run rows are listed only for their owner (deny-only, ANDed).
	"Flow Session": "ai_call_center.flow_guard.pilot_session_query_conditions",
	"Flow Run": "ai_call_center.flow_guard.pilot_session_query_conditions",
	"AI Call Transcript": "ai_call_center.api.transcripts.transcript_query_conditions",
}
# SEC-02 contracts: Contact field protection (SEC-02c, docs/12 §1.6; direct child-row writes never
# run the parent's validate, so its sensitive child DocTypes are hooked too and the handlers ignore
# rows whose parent is not a Contact), staff session revocation (SEC-02d, OC-11, docs/12 §1.7:
# User / Has Role / User Permission / Role / User Type changes revoke after commit) and verification
# following the Contact (SEC-02f, docs/12 §1.9) are all implemented.
# ---------------------------------------------------------------------------------------
doc_events = {
	# I6b (council D5): refuse a write made by an Automation Flow run or an Auto Repeat to an ACC protected or audited
	# doctype, or as an AI principal. Returns at once for every other write (no origin marker).
	"*": {
		"before_insert": "ai_call_center.automation_guard.guard_automation_write",
		"validate": "ai_call_center.automation_guard.guard_automation_write",
		"on_trash": "ai_call_center.automation_guard.guard_automation_write",
	},
	# AUTO-02 event identity (docs/12 §4.1, OC-12): event rows in the same transaction as the change.
	"AI Operation": {"on_update": "ai_call_center.events.on_operation_update"},
	# HD Ticket: AUTO-02 ticket.resolved (on_update) + KB-TKT ticket_guard (OC-7, OC-10, K3). ONE key: a
	# second "HD Ticket" key in this literal would silently replace this one. No event is on both sides.
	"HD Ticket": {
		"on_update": "ai_call_center.events.on_ticket_update",
		# S3-9b: the per-guest idempotency key of the reserve form (acc_request_ref) is scoped at insert and fixed after it.
		# Ticket rate: a bad reference is refused first (scope_request_ref), so a refused insert takes no slot.
		"before_insert": [
			"ai_call_center.ticket_request_ref.scope_request_ref",
			"ai_call_center.ticket_rate.count_portal_ticket",
		],
		"before_save": "ai_call_center.ticket_request_ref.keep_request_ref",
		"before_validate": "ai_call_center.ticket_guard.ticket_before_validate",
		"validate": "ai_call_center.ticket_guard.ticket_validate",
		"on_trash": "ai_call_center.ticket_guard.ticket_on_trash",
		"before_rename": "ai_call_center.ticket_guard.ticket_before_rename",
	},
	"Contact": {
		"validate": "ai_call_center.contact_guard.validate_contact",
		"before_rename": "ai_call_center.contact_guard.before_contact_rename",
		# SEC-02f: verification follows the Contact (identifying change or rename ends it).
		"before_save": "ai_call_center.profile.on_contact_before_save",
		"on_update": "ai_call_center.profile.on_contact_update",
		"after_rename": "ai_call_center.profile.after_contact_rename",
		"on_trash": "ai_call_center.profile.on_contact_trash",
	},
	"Contact Email": {
		"validate": "ai_call_center.contact_guard.validate_contact_child",
		"on_update": "ai_call_center.profile.on_contact_child_change",  # SEC-02f
		"on_trash": [
			"ai_call_center.contact_guard.on_contact_child_trash",
			"ai_call_center.profile.on_contact_child_change",  # SEC-02f
		],
	},
	"Contact Phone": {
		"validate": "ai_call_center.contact_guard.validate_contact_child",
		"on_update": "ai_call_center.profile.on_contact_child_change",  # SEC-02f
		"on_trash": [
			"ai_call_center.contact_guard.on_contact_child_trash",
			"ai_call_center.profile.on_contact_child_change",  # SEC-02f
		],
	},
	"Dynamic Link": {
		"validate": "ai_call_center.contact_guard.validate_contact_child",
		"on_update": "ai_call_center.profile.on_contact_child_change",  # SEC-02f
		"on_trash": [
			"ai_call_center.contact_guard.on_contact_child_trash",
			"ai_call_center.profile.on_contact_child_change",  # SEC-02f
		],
	},
	# CALL-01 (docs/12 §2.3): native Telephony TP Call Log; AI principals write it only through calls.log_call.
	"TP Call Log": {
		"before_validate": "ai_call_center.call_guard.guard_call_log_write",
		"on_trash": "ai_call_center.call_guard.guard_call_log_write",
		"before_rename": "ai_call_center.call_guard.guard_call_log_write",
	},
	# S1-7 (call-logs.md §5): native CRM Call Log of an AI call; AI principals write it only through call_logs.
	"CRM Call Log": {
		"before_validate": "ai_call_center.call_guard.guard_crm_call_log_write",
		"on_trash": "ai_call_center.call_guard.guard_crm_call_log_write",
		"before_rename": "ai_call_center.call_guard.guard_crm_call_log_write",
	},
	# X-11b F-5 (docs/12 §1.11): an Agent Manager may not mint an Agent Manager or System Manager by invitation (Helpdesk
	# allowed_roles), on insert or on a subsequent edit. Refused unless System Manager.
	"User Invitation": {
		"before_insert": "ai_call_center.upstream_guard.guard_user_invitation",
		"validate": "ai_call_center.upstream_guard.guard_user_invitation",
	},
	# L-68: an export's filter is kept in Access Log past the callback retention; one on the name or number is masked.
	"Access Log": {"before_insert": "ai_call_center.callback_details.mask_access_log"},
	# X-03: Frappe's Version stores User.api_key (a plain Data field) in plaintext on every change; the
	# guard masks it before the row is inserted (version_guard.py). Only ONE "Version" key may exist here.
	"Version": {"before_insert": "ai_call_center.version_guard.mask_user_version"},
	# Insights (README 5.1 setting 2, final OMEN rehearsal F-1): Insights lists every site table, tabAI Action Log included, in
	# Insights Data Source v3 on_update (update_table_list, also run by sync_fixtures on every migrate). The doc event runs
	# right after that controller method in the same transaction and deletes the unstored AI Action Log listing; the
	# Insights Table v3 validate event refuses a document insert or save of such a row. Only ONE key per DocType here.
	"Insights Data Source v3": {"on_update": "ai_call_center.insights_security.purge_action_log_tables"},
	"Insights Table v3": {"validate": "ai_call_center.insights_security.refuse_action_log_table"},
	# I2b (docs/12 §2.7): daemon-side Flow tools and sub-agents never pass the callback gate, so they are controlled by
	# configuration. A Flow Agent that ACC principals can use may not enable them (refused at save), and a session of
	# such an agent is refused at its start for an ACC principal. Only ONE "Flow Agent" and ONE "Flow Session" key here.
	"Flow Agent": {"validate": "ai_call_center.flow_guard.validate_flow_agent"},
	# Council D2 pilot: after admission, a pilot-agent session must also be on, unheld and on the pinned OpenRouter route.
	"Flow Session": {
		"before_insert": [
			"ai_call_center.flow_guard.admit_flow_session",
			"ai_call_center.flow_pilot.pin_session",
		],
		# Round 4: the model of an existing pilot session is frozen (the daemon route is kept consistent by refusing
		# mutation, not by synchronising it).
		"validate": "ai_call_center.flow_pilot.refuse_model_change",
	},
	# Round 4: an approved pilot model id may not carry Extra Params (they are merged into the model request).
	"Flow Model": {"validate": "ai_call_center.flow_pilot.validate_flow_model"},
	# Round 4 (docs/12 §2.7): knowledge ingestion sends source content to the embedding provider with no session, so a
	# knowledge source and an embedding model are default-denied (the allowed sets are empty). Only ONE key per DocType.
	"Flow Knowledge Source": {
		"before_insert": "ai_call_center.flow_guard.refuse_flow_knowledge_source",
		"before_validate": "ai_call_center.flow_guard.refuse_flow_knowledge_source",
	},
	"Flow Knowledge Settings": {"before_validate": "ai_call_center.flow_guard.refuse_flow_embedding_model"},
	"User": {
		# Write-time guard (security): refuse, never edit, a save that gives an AI principal a staff or manager role.
		"validate": "ai_call_center.ai_principal_guard.refuse_staff_role_on_ai_principal",
		# F-EVT (S2): a role change that makes the user booking-blind purges its booking-record shares (never raises).
		"on_update": [
			"ai_call_center.staff_sessions.on_user_change",
			"ai_call_center.booking_guard.on_booking_blind_role_change",
		],
		"on_trash": "ai_call_center.staff_sessions.on_user_change",
	},
	"Has Role": {
		# Write-time guard (security): a role row written directly (REST insert or update of a ``Has Role`` row) skips
		# ``User.validate``, so the same refusal runs on the row (ai_principal_guard). A save through the user does not
		# run child hooks, so the user hook above and this one never both run for one change.
		"before_insert": "ai_call_center.ai_principal_guard.refuse_staff_role_on_ai_principal_row",
		"validate": "ai_call_center.ai_principal_guard.refuse_staff_role_on_ai_principal_row",
		"after_insert": [
			"ai_call_center.staff_sessions.on_has_role_change",
			"ai_call_center.booking_guard.on_booking_blind_role_change",
		],
		"on_update": [
			"ai_call_center.staff_sessions.on_has_role_change",
			"ai_call_center.booking_guard.on_booking_blind_role_change",
		],
		"on_trash": "ai_call_center.staff_sessions.on_has_role_change",
		# F-EVT (S2): on_trash runs BEFORE the row is deleted (frappe/model/delete_doc.py: on_trash, then
		# delete_from_table, then after_delete), so the purge must run after the delete to see the new role set.
		"after_delete": "ai_call_center.booking_guard.on_booking_blind_role_change",
	},
	"User Permission": {
		"after_insert": "ai_call_center.staff_sessions.on_user_permission_change",
		"on_update": "ai_call_center.staff_sessions.on_user_permission_change",
		"on_trash": "ai_call_center.staff_sessions.on_user_permission_change",
	},
	"Role": {
		# before_validate: Role.validate raw-deletes a disabled role's Has Role rows before any
		# `validate` doc-event hook runs (controller first, then hooks), so holders are captured here.
		"before_validate": "ai_call_center.staff_sessions.on_role_change",
		"on_update": "ai_call_center.staff_sessions.on_role_change",
		# Rename/merge rewrite Has Role by raw SQL and skip the User guards: refuse protected ACC roles.
		"before_rename": "ai_call_center.role_guard.before_role_rename",
	},
	"User Type": {
		"on_update": "ai_call_center.staff_sessions.on_user_type_change",
	},
	# BOOK-03 (docs/12): appointment validation / cleanup / rename guards (ERPNext Appointment).
	# The "HD Ticket" handlers from origin/main are already in the single HD Ticket key above (plus
	# on_update); a second "HD Ticket" key here would silently replace that one, so it is not repeated.
	"Appointment": {
		"validate": "ai_call_center.booking_guard.appointment_validate",
		"on_trash": "ai_call_center.booking_guard.appointment_on_trash",
		"before_rename": "ai_call_center.booking_guard.appointment_before_rename",
		# US-E1: an Agent-only user may not print a booking (HTML print view, PDF, raw); Frappe's print check accepts read.
		"before_print": "ai_call_center.booking_guard.appointment_before_print",
	},
	"ToDo": {
		# US-E1: an Agent-only user may not assign a booking, nor change or remove an assignment on one
		# (refuse_agent_appointment_activity runs after the ticket guard).
		"validate": [
			"ai_call_center.ticket_guard.todo_validate",
			"ai_call_center.booking_guard.refuse_agent_appointment_activity",
		],
		"on_trash": [
			"ai_call_center.ticket_guard.todo_on_trash",
			"ai_call_center.booking_guard.refuse_agent_appointment_activity",
		],
	},
	# US-E1: an Agent-only user may not comment on a booking, nor edit or delete a comment on one
	# (add_comment inserts with ignore_permissions).
	"Comment": {
		"validate": "ai_call_center.booking_guard.refuse_agent_appointment_activity",
		"on_trash": "ai_call_center.booking_guard.refuse_agent_appointment_activity",
	},
	"Email Queue": {
		# Both list entries run: PR #22 outbound refusal for AI operations, then the KB-TKT write guard.
		"before_insert": [
			"ai_call_center.booking_guard.refuse_outbound_for_ai",
			"ai_call_center.ticket_guard.refuse_outbound_during_ai_write",
		],
	},
	"Event": {"before_insert": "ai_call_center.booking_guard.event_before_insert"},
	# US-E1: no Appointment follow for a user who may not e-mail the booking (auto-follow paths included).
	"Document Follow": {"on_update": "ai_call_center.booking_guard.document_follow_on_update"},
	# Owner decision 2026-12-01 (docs/12 §2.2/§2.3 "Automatic assignment and sharing"): the share
	# Frappe's assign_to creates for an assignee without read is refused for Nod-only principals
	# (supervisors and AI Operations Managers).
	# F-EVT: a share of a booking record to a booking-blind principal (or to everyone) is refused at creation.
	"DocShare": {
		# S1-8 (owner ruling T2, transcripts.md section 2): a transcript share is refused before insert, so a share
		# written with ignore_permissions is refused too. The migrate audit below catches a share written by SQL.
		"before_insert": "ai_call_center.api.transcripts.refuse_transcript_share",
		"validate": [
			"ai_call_center.nod_access.refuse_assignment_share",
			"ai_call_center.booking_guard.refuse_booking_share",
			"ai_call_center.flow_guard.refuse_pilot_session_share",
		],
	},
	# S1-8 (W9): a Webhook, Notification or Assignment Rule that names the transcript DocType is refused at
	# configuration (the Webhook path was not verified to honour permlevel or permission queries).
	"Webhook": {"validate": "ai_call_center.api.transcripts.refuse_transcript_automation"},
	"Notification": {"validate": "ai_call_center.api.transcripts.refuse_transcript_automation"},
	"Assignment Rule": {"validate": "ai_call_center.api.transcripts.refuse_transcript_automation"},
}

# ERPNext's Appointment controller, extended by booking_guard.GuardedAppointment. The differences include the
# permission check (refusals are audited; Agent print and email are refused, US-E1), agent assignment by
# treatment length and the Event end. The class docstring and methods are the full list.
# KB-TKT (docs/12 "KB article approval", OC-14): Helpdesk's HD Article controller plus the AI approval
# policy (approve/revoke action, approval-field protection, invalidation on edit/unpublish/archive).
override_doctype_class = {
	"Appointment": "ai_call_center.booking_guard.GuardedAppointment",
	"HD Article": "ai_call_center.kb_approval.AIApprovedHDArticle",
	# CRM's FCRM Settings controller: restore_defaults / restore_demo_data are controller methods (run_doc_method),
	# not override_whitelisted_methods targets; refused unless System Manager (docs/12 §1.11). Must equal
	# ai_call_center.upstream_guard.DOCTYPE_CONTROLLERS (asserted by the test suite).
	"FCRM Settings": "ai_call_center.upstream_guard.GuardedFCRMSettings",
	# X-11b G-3 (docs/12 §1.11): ERPNext CRM Settings methods refuse unless System Manager or Sales Manager. Must equal
	# the upstream_guard.DOCTYPE_CONTROLLERS entry (asserted by the test suite).
	"ERPNext CRM Settings": "ai_call_center.upstream_guard.GuardedERPNextCRMSettings",
}

# Owner decision 2026-12-01 (docs/12 §2.2/§2.3 "Automatic assignment and sharing"): Nod-only principals
# (supervisors and AI Operations Managers) are never picked by HD Ticket assignment rules (mixin, composes with Helpdesk's Assignment Rule override).
extend_doctype_class = {"Assignment Rule": ["ai_call_center.nod_access.TicketAssignmentRule"]}

# S1-8 (W9): 30-day retention of AI Call Transcript rows (log_settings; the DocType's static clear_old_logs).
default_log_clearing_doctypes = {"AI Call Transcript": 30}
