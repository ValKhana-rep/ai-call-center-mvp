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
	),
	"ai_call_center.desk_guard.assign_remove": (
		"crm.fcrm.doctype.crm_task.crm_task.unassign",
		"crm.fcrm.doctype.crm_deal.test_crm_deal.assign_remove",
		"crm.fcrm.doctype.crm_lead.test_crm_lead.assign_remove",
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
	"ai_call_center.staff_sessions.add_user_permissions": (
		"erpnext.controllers.tests.test_queries.add_user_permissions",
		"frappe.core.doctype.user_permission.test_user_permission.add_user_permissions",
	),
	"ai_call_center.staff_sessions.clear_user_permissions": (
		"frappe.tests.test_permissions.clear_user_permissions",
	),
}
