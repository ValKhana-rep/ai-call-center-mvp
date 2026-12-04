"""KB-TKT site setup, run after the synthetic seed on ``after_install`` / ``after_migrate``.

Kept apart from :mod:`ai_call_center.seeding` (whose numbered JSON files are insert-if-missing
records) because these are field and Single-setting changes:

1. :func:`ensure_custom_fields` - the KB approval fields on ``HD Article`` (:mod:`kb_approval`).
2. :func:`ensure_outbound_email_off` - owner decision K3: Helpdesk's acknowledgement, feedback and
   reply-notification emails stay OFF on the pilot site. A pilot invariant (no outbound messages),
   so it is re-applied on every migrate, unlike the insert-if-missing seed.
3. :func:`ensure_customer_sync` - owner decision K2: Helpdesk's ERPNext integration
   (``ERPNext HD Settings.enabled``) is switched on ONCE, tracked by an app-owned site default key
   (:data:`CUSTOMER_SYNC_MARKER`, written after the first successful enable and sync, so an
   operator's later choice is never overwritten); the already seeded Customers are then linked with
   Helpdesk's own ``sync_all_customers``.
4. :func:`seed_article_approvals` - the Published seed articles (``seed/06_hd_article.json``) are
   approved for AI use once (:func:`kb_approval.seed_approvals`).
"""

from __future__ import annotations

import json

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from ai_call_center import kb_approval
from ai_call_center.seeding import SEED_DIR

ARTICLE_SEED = SEED_DIR / "06_hd_article.json"
HD_SETTINGS = "HD Settings"
ERPNEXT_HD_SETTINGS = "ERPNext HD Settings"
CUSTOMER_SYNC_MARKER = "ai_call_center_customer_sync_done"
# Helpdesk 16.1.0 HD Settings switches for emails sent to customers/agents (K3).
OUTBOUND_EMAIL_SWITCHES = (
	"send_acknowledgement_email",
	"enable_email_ticket_feedback",
	"enable_reply_email_to_agent",
	"enable_reply_email_via_agent",
)

CUSTOM_FIELDS = {
	kb_approval.DOCTYPE: [
		{
			"fieldname": "ai_kb_approval_section",
			"fieldtype": "Section Break",
			"label": "AI Knowledge Base Approval",
			"insert_after": "content",
		},
		{
			"fieldname": kb_approval.APPROVE,
			"fieldtype": "Check",
			"label": "Approve current version for AI",
			"description": "Approvers (System Manager, Agent Manager): tick and save to let the AI "
			"receptionist use exactly the current published title and content. Any later edit, "
			"unpublishing or archiving withdraws the approval.",
			"insert_after": "ai_kb_approval_section",
			"no_copy": 1,
			"default": "0",
		},
		{
			"fieldname": kb_approval.REVOKE,
			"fieldtype": "Check",
			"label": "Revoke AI approval",
			"insert_after": kb_approval.APPROVE,
			"no_copy": 1,
			"default": "0",
		},
		{
			"fieldname": "ai_kb_approval_column",
			"fieldtype": "Column Break",
			"insert_after": kb_approval.REVOKE,
		},
		{
			"fieldname": kb_approval.APPROVED_HASH,
			"fieldtype": "Data",
			"label": "Approved content hash",
			"insert_after": "ai_kb_approval_column",
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": kb_approval.APPROVED_BY,
			"fieldtype": "Link",
			"options": "User",
			"label": "Approved by",
			"insert_after": kb_approval.APPROVED_HASH,
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": kb_approval.APPROVED_ON,
			"fieldtype": "Datetime",
			"label": "Approved on",
			"insert_after": kb_approval.APPROVED_BY,
			"read_only": 1,
			"no_copy": 1,
		},
	]
}


def ensure_custom_fields() -> None:
	create_custom_fields(CUSTOM_FIELDS, ignore_validate=True, update=True)


def ensure_outbound_email_off() -> None:
	"""Store 0 for every switch (also for switches never saved, whose JSON default may be 1)."""
	frappe.db.set_single_value(
		HD_SETTINGS, dict.fromkeys(OUTBOUND_EMAIL_SWITCHES, 0), update_modified=False
	)


def ensure_customer_sync() -> bool:
	"""Enable the integration once; return whether it was enabled now."""
	if frappe.db.get_default(CUSTOMER_SYNC_MARKER):
		return False
	from helpdesk.integrations.erpnext.api import sync_all_customers

	settings = frappe.get_single(ERPNEXT_HD_SETTINGS)
	settings.enabled = 1
	settings.save(ignore_permissions=True)  # its before_save adds the Customer.hd_customer field
	saved = frappe.flags.mute_emails
	frappe.flags.mute_emails = True
	try:
		sync_all_customers()  # links the Customers seeded before the integration was enabled
	finally:
		frappe.flags.mute_emails = saved
	frappe.db.set_default(CUSTOMER_SYNC_MARKER, "1")
	return True


def seed_article_approvals() -> list[str]:
	records = json.loads(ARTICLE_SEED.read_text(encoding="utf-8"))
	return kb_approval.seed_approvals([r["name"] for r in records if r.get("status") == "Published"])


def setup() -> None:
	"""after_install / after_migrate, after ``seeding.seed``."""
	ensure_custom_fields()
	ensure_outbound_email_off()
	ensure_customer_sync()
	seed_article_approvals()
	frappe.db.commit()
