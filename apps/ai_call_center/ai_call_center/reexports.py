"""Upstream re-exports of the natives that ACC overrides (docs/12 §1.11). Data only: no imports.

Frappe applies ``override_whitelisted_methods`` to the REQUESTED name. A module of an installed app that imports a
whitelisted native (``from frappe.desk.form.assign_to import add as assign``) publishes it under a second dotted name
that ``/api/method``, ``cmd`` and MCP ``call_method`` dispatch with no override. Every such name is listed here under
the wrapper of its native, and hooks.py adds each one to the override map. Upstream test modules are listed too: they
ship with the apps, so their names resolve on a live site.

The list is for the pinned app versions (deploy/pins.json). The static scan in tests/test_upload_guard.py compares it
with the installed apps' source, so a pin bump that adds or removes a re-export fails CI.
"""

# wrapper (the canonical name's override target) -> the other dotted names of its native
REEXPORTS: dict[str, tuple[str, ...]] = {
	"ai_call_center.desk_guard.assign_add": (
		"crm.fcrm.doctype.crm_task.crm_task.assign",
		"frappe.automation.doctype.auto_repeat.auto_repeat.assign_to",
		"helpdesk.helpdesk.doctype.hd_ticket.hd_ticket.assign",
		"helpdesk.setup.welcome_ticket.add_assign",
		"crm.fcrm.doctype.crm_deal.test_crm_deal.assign_add",
		"crm.fcrm.doctype.crm_lead.test_crm_lead.assign_add",
		"erpnext.support.report.issue_analytics.test_issue_analytics.add_assignment",
		"frappe.desk.doctype.notification_log.test_notification_log.assign_task",
		"frappe.desk.form.test_assign.add",
		"frappe.email.doctype.document_follow.test_document_follow.add",
		"crm.tests.test_brief.assign",
		"crm.tests.test_digest.assign",
		"crm.tests.test_home.assign",
		"crm.tests.test_home_widgets.assign",
		"crm.tests.test_reply_alerts.assign",
	),
	"ai_call_center.desk_guard.assign_remove": (
		"crm.fcrm.doctype.crm_task.crm_task.unassign",
		"crm.fcrm.doctype.crm_deal.test_crm_deal.assign_remove",
		"crm.fcrm.doctype.crm_lead.test_crm_lead.assign_remove",
		"crm.tests.test_home_widgets.unassign",
	),
	"ai_call_center.desk_guard.add_comment": (
		"crm.api.comment.frappe_add_comment",
		"frappe.core.doctype.file.test_file.add_comment",
		"frappe.desk.form.test_form.add_comment",
		"frappe.email.doctype.document_follow.test_document_follow.add_comment",
		"helpdesk.helpdesk.doctype.hd_ticket.test_hd_ticket.desk_add_comment",
	),
	"ai_call_center.desk_guard.add_tag": (
		"helpdesk.api.tags.add_tag",
		"erpnext.erpnext_integrations.doctype.plaid_settings.plaid_settings.add_tag",
		"frappe.desk.doctype.tag.test_tag.add_tag",
		"helpdesk.tests.api.test_tags.add_tag",
	),
	"ai_call_center.desk_guard.remove_tag": ("helpdesk.api.tags.remove_tag",),
	"ai_call_center.desk_guard.toggle_like": (
		"frappe.email.doctype.document_follow.test_document_follow.toggle_like",
	),
	"ai_call_center.desk_guard.get_events": ("frappe.desk.doctype.event.test_event.get_events",),
	"ai_call_center.desk_guard.communication_email_make": (
		"erpnext.buying.doctype.request_for_quotation.request_for_quotation.make",
		"erpnext.crm.doctype.email_campaign.email_campaign.make",
		"frappe.automation.doctype.auto_repeat.auto_repeat.make",
		"crm.tests.test_email.make",
		"frappe.core.doctype.communication.test_communication.make",
		"frappe.core.doctype.communication.test_scheduled_email.make",
		"frappe.email.doctype.email_account.test_email_account.make",
		"frappe.tests.test_email.make",
	),
	"ai_call_center.desk_guard.print_download_pdf": (
		"erpnext.buying.doctype.request_for_quotation.request_for_quotation.download_pdf",
		"erpnext.setup.doctype.territory.test_territory.download_pdf",
	),
	"ai_call_center.desk_guard.get_html_and_style": (
		"erpnext.tests.test_zform_loads.get_html_and_style",
		"frappe.tests.test_printview.get_html_and_style",
	),
	"ai_call_center.desk_guard.print_download_multi_pdf": (
		"frappe.tests.test_bulk_pdf_limits.download_multi_pdf",
	),
	"ai_call_center.desk_guard.print_download_multi_pdf_async": (
		"frappe.tests.test_bulk_pdf_limits.download_multi_pdf_async",
	),
	"ai_call_center.staff_sessions.add_user_permissions": (
		"erpnext.controllers.tests.test_queries.add_user_permissions",
		"frappe.core.doctype.user_permission.test_user_permission.add_user_permissions",
	),
	"ai_call_center.staff_sessions.clear_user_permissions": (
		"frappe.tests.test_permissions.clear_user_permissions",
	),
	# Insights test modules (Insights 3.51.2, deploy/pins.json) that import the guarded natives of
	# upstream_guard.GUARDED_UPSTREAM_CALLS. They ship with the app, so their names resolve on a site where Insights is
	# installed. The static scan in tests/test_upload_guard.py checks them for apps installed on the site only.
	"ai_call_center.upstream_guard.insights_dashboard_image": (
		"insights.tests.test_dashboard_image.get_dashboard_image",
	),
	"ai_call_center.upstream_guard.insights_dashboard_preview": (
		"insights.tests.test_dashboard_preview.get_dashboard_preview",
	),
	"ai_call_center.upstream_guard.insights_search_content": (
		"insights.tests.test_agent_search.search_content",
	),
	"ai_call_center.upstream_guard.insights_search_columns": (
		"insights.tests.test_agent_search.search_columns",
	),
	"ai_call_center.upstream_guard.insights_describe_query": (
		"insights.tests.test_agent_lineage.describe_query",
	),
	"ai_call_center.upstream_guard.insights_verify_workbook": (
		"insights.tests.test_agent_verify.verify_workbook",
	),
	# Option C-M: module-level imports of the row natives in Insights' test modules (the imported name is the alias).
	"ai_call_center.upstream_guard.insights_chart_data": (
		"insights.tests.test_authoring_api.get_view_data",
		"insights.tests.test_card_filter_values.get_chart_data",
		"insights.tests.test_dashboard_image.get_chart_data",
		"insights.tests.test_drill_api.get_chart_data",
		"insights.tests.test_not_permitted.get_chart_data",
		"insights.tests.test_number_card_comparison_rows.get_chart_data",
		"insights.tests.test_run_as_owner.get_chart_data",
		"insights.tests.test_standard_read_rules.get_chart_data",
	),
	"ai_call_center.upstream_guard.insights_drill_data": (
		"insights.tests.test_drill_api.get_drill_data",
		"insights.tests.test_number_card_comparison_rows.get_drill_data",
	),
	"ai_call_center.upstream_guard.insights_drill_rows_values": (
		"insights.tests.test_drill_api.get_drill_rows_values",
	),
	"ai_call_center.upstream_guard.insights_drill_rows_range": (
		"insights.tests.test_drill_api.get_drill_rows_range",
	),
	"ai_call_center.upstream_guard.insights_card_values": (
		"insights.tests.test_card_filter_values.get_card_values",
	),
	"ai_call_center.upstream_guard.insights_card_range": (
		"insights.tests.test_card_filter_values.get_card_range",
	),
	"ai_call_center.upstream_guard.insights_authoring_chart_data": (
		"insights.tests.test_authoring_api.get_authoring_data",
		"insights.tests.test_drill_api.get_authoring_chart_data",
		"insights.tests.test_number_card_comparison_rows.get_authoring_chart_data",
	),
	"ai_call_center.upstream_guard.insights_authoring_chart_count": (
		"insights.tests.test_authoring_api.get_authoring_count",
	),
	"ai_call_center.upstream_guard.insights_authoring_drill_data": (
		"insights.tests.test_authoring_api.get_authoring_drill",
		"insights.tests.test_drill_api.get_authoring_drill_data",
	),
	"ai_call_center.upstream_guard.insights_authoring_drill_rows_values": (
		"insights.tests.test_authoring_api.get_authoring_drill_rows_values",
		"insights.tests.test_drill_api.get_authoring_drill_rows_values",
	),
	"ai_call_center.upstream_guard.insights_authoring_drill_rows_range": (
		"insights.tests.test_drill_api.get_authoring_drill_rows_range",
	),
}
