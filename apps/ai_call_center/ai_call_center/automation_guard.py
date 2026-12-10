"""After-migrate guard for the core Automation engine (I6b, council D5). Policy in :mod:`ai_call_center.automation_policy`.

Each enabled core Automation Flow and each enabled Auto Repeat that targets an ACC protected or audited doctype, or
runs as an AI role holder, is disabled, and one audit row is written. An Automation Flow also gets a
``disabled_reason`` naming the policy rule (Auto Repeat has no such field, so the reason lives in the audit row).
Frappe v16.56.0 has neither DocType in the pinned tree, so the guard does nothing there.

Runs on every migrate (``hooks.py`` ``after_migrate``), like the other idempotent ACC setup steps.
"""

from __future__ import annotations

import frappe

from ai_call_center import boundary
from ai_call_center.automation_policy import auto_repeats_to_disable, flows_to_disable

FLOW_DOCTYPE = "Automation Flow"
AUTO_REPEAT_DOCTYPE = "Auto Repeat"
DISABLED_REASON_PREFIX = "ai_call_center: "


def _ai_users() -> frozenset[str]:
	rows = frappe.get_all(
		"Has Role",
		filters={"parenttype": "User", "role": ["in", list(boundary.AI_ROLES)]},
		pluck="parent",
	)
	return frozenset(str(user) for user in rows)


def _audit(action: str, doctype: str, name: str, reason: str) -> None:
	boundary.log_action(
		action=action,
		result_code="disabled",
		outcome="success",
		reason=reason,
		target_doctype=doctype,
		target_name=name,
	)


def _disable_flows(guarded: frozenset[str], ai_users: frozenset[str]) -> list[str]:
	if not frappe.db.exists("DocType", FLOW_DOCTYPE):
		return []
	flows = frappe.get_all(
		FLOW_DOCTYPE,
		fields=["name", "document_type", "enabled", "run_as", "automation_user"],
	)
	disabled: list[str] = []
	for name, reason in flows_to_disable(flows, guarded, ai_users):
		frappe.db.set_value(
			FLOW_DOCTYPE,
			name,
			{"enabled": 0, "disabled_reason": f"{DISABLED_REASON_PREFIX}{reason}"},
			update_modified=False,
		)
		_audit("automation.flow_disabled", FLOW_DOCTYPE, name, reason)
		disabled.append(name)
	return disabled


def _disable_auto_repeats(guarded: frozenset[str], ai_users: frozenset[str]) -> list[str]:
	if not frappe.db.exists("DocType", AUTO_REPEAT_DOCTYPE):
		return []
	repeats = frappe.get_all(
		AUTO_REPEAT_DOCTYPE,
		fields=["name", "reference_doctype", "disabled", "owner"],
	)
	disabled: list[str] = []
	for name, reason in auto_repeats_to_disable(repeats, guarded, ai_users):
		frappe.db.set_value(AUTO_REPEAT_DOCTYPE, name, "disabled", 1, update_modified=False)
		_audit("automation.auto_repeat_disabled", AUTO_REPEAT_DOCTYPE, name, reason)
		disabled.append(name)
	return disabled


def disable_flows_on_acc_doctypes() -> list[str]:
	"""Disable every enabled Automation Flow and Auto Repeat the policy refuses. Returns the disabled names, sorted and
	prefixed by their DocType (``"Automation Flow: <name>"`` / ``"Auto Repeat: <name>"``)."""
	guarded = frozenset(boundary.AUDITED_DOCTYPES)
	ai_users = _ai_users()
	disabled = [f"{FLOW_DOCTYPE}: {name}" for name in _disable_flows(guarded, ai_users)]
	disabled += [f"{AUTO_REPEAT_DOCTYPE}: {name}" for name in _disable_auto_repeats(guarded, ai_users)]
	return sorted(disabled)
