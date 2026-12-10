"""Guard for the core Automation engine (I6b, council D5, revised to the C13 pattern). Policy in
:mod:`ai_call_center.automation_policy`.

Existing configuration is preserved: nothing here edits an Automation Flow or an Auto Repeat.

1. ``after_migrate`` (:func:`flag_automation_rows`) FLAGS each enabled Automation Flow or Auto Repeat that targets an ACC
   protected or audited doctype, or runs as an AI role holder: one ``frappe.log_error`` and one ``AI Action Log`` row,
   names only. It changes nothing. Auto Repeat exists on v16.56.0 too, so its rows are flagged there; Automation Flow is new in v16.65.
2. Run time (:func:`guard_automation_write`, a ``doc_events`` ``"*"`` hook on ``before_insert``, ``validate`` and
   ``on_trash``) REFUSES a write whose origin is an Automation Flow run (``frappe.flags.in_automation_run``, set by
   ``frappe/automation_engine/runner.py``) or an Auto Repeat (``doc.flags.updater_reference`` names ``Auto Repeat``,
   set by ``auto_repeat.make_new_document``) when it targets an ACC protected or audited doctype, or when the acting
   identity is an AI role holder. The refusal writes an audit row. A write with no such origin returns at once, so an
   Auto Repeat on a non-ACC doctype owned by a human is unaffected.

Overlap with the existing guards: a PROTECTED doctype (``boundary.PROTECTED_DOCTYPES``) is already refused by
``boundary.guard_protected_write`` outside ``trusted_write()`` for every user, a flow or repeat included; this hook adds the
reason and the audit row. The NATIVE audited doctypes (Contact, Appointment, HD Article, HD Ticket) are not
trusted-write-only, so this hook is the only refusal for an automation write on them.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe.utils import cint

from ai_call_center import boundary
from ai_call_center.automation_policy import (
	ORIGIN_AUTO_REPEAT,
	ORIGIN_FLOW,
	auto_repeats_to_flag,
	flows_to_flag,
	refusal_reason,
)

FLOW_DOCTYPE = "Automation Flow"
AUTO_REPEAT_DOCTYPE = "Auto Repeat"
FLAG_ACTION = "automation.row_flagged"
REFUSE_ACTION = "automation.write_refused"


def _ai_users() -> frozenset[str]:
	rows = frappe.get_all(
		"Has Role",
		filters={"parenttype": "User", "role": ["in", list(boundary.AI_ROLES)]},
		pluck="parent",
	)
	return frozenset(str(user) for user in rows)


def _flag(doctype: str, name: str, reason: str) -> None:
	"""Names only: the row's DocType, name and the policy rule. No configuration values."""
	frappe.log_error(
		title="ai_call_center: automation row flagged",
		message=f"{doctype} {name}: {reason}. Not changed; its writes to ACC records are refused at run time.",
		reference_doctype=doctype,
		reference_name=name,
	)
	boundary.log_action(
		action=FLAG_ACTION,
		result_code="flagged",
		outcome="success",
		reason=reason,
		target_doctype=doctype,
		target_name=name,
	)


def _flag_flows(guarded: frozenset[str], ai_users: frozenset[str]) -> list[str]:
	if not frappe.db.exists("DocType", FLOW_DOCTYPE):
		return []
	flows = frappe.get_all(
		FLOW_DOCTYPE,
		fields=["name", "document_type", "enabled", "run_as", "automation_user"],
	)
	flagged: list[str] = []
	for name, reason in flows_to_flag(flows, guarded, ai_users):
		_flag(FLOW_DOCTYPE, name, reason)
		flagged.append(name)
	return flagged


def _flag_auto_repeats(guarded: frozenset[str], ai_users: frozenset[str]) -> list[str]:
	if not frappe.db.exists("DocType", AUTO_REPEAT_DOCTYPE):
		return []
	repeats = frappe.get_all(
		AUTO_REPEAT_DOCTYPE,
		fields=["name", "reference_doctype", "disabled", "owner"],
	)
	flagged: list[str] = []
	for name, reason in auto_repeats_to_flag(repeats, guarded, ai_users):
		_flag(AUTO_REPEAT_DOCTYPE, name, reason)
		flagged.append(name)
	return flagged


def flag_automation_rows() -> list[str]:
	"""Flag (log and audit, never change) every enabled Automation Flow and Auto Repeat the policy names. Returns the
	flagged names, sorted and prefixed by their DocType (``"Automation Flow: <name>"`` / ``"Auto Repeat: <name>"``)."""
	guarded = frozenset(boundary.AUDITED_DOCTYPES)
	ai_users = _ai_users()
	flagged = [f"{FLOW_DOCTYPE}: {name}" for name in _flag_flows(guarded, ai_users)]
	flagged += [f"{AUTO_REPEAT_DOCTYPE}: {name}" for name in _flag_auto_repeats(guarded, ai_users)]
	return sorted(flagged)


def _auto_repeat_name(doc: Any) -> str | None:
	"""The Auto Repeat that is creating ``doc``, from the marker ``make_new_document`` sets, else ``None``."""
	reference = doc.flags.get("updater_reference")
	if isinstance(reference, dict) and reference.get("doctype") == AUTO_REPEAT_DOCTYPE:
		return str(reference.get("docname") or "") or None
	return None


def _auto_repeat_owner(name: str) -> str | None:
	owner = frappe.db.get_value(AUTO_REPEAT_DOCTYPE, name, "owner")
	return str(owner) if owner else None


def _origin(doc: Any) -> tuple[str | None, bool]:
	"""``(origin, actor_is_ai)`` of a write. Flow: the session user is the acting identity (``run_as`` is applied with
	``frappe.set_user``). Auto Repeat: the owner of the repeat (it inserts with ``ignore_permissions``, as the owner)."""
	if frappe.flags.get("in_automation_run"):
		return ORIGIN_FLOW, boundary.is_ai_role_holder(frappe.session.user)
	repeat = _auto_repeat_name(doc)
	if repeat:
		owner = _auto_repeat_owner(repeat)
		return ORIGIN_AUTO_REPEAT, boundary.is_ai_role_holder(owner) if owner else False
	return None, False


def _audit_refusal(doc: Any, origin: str, reason: str) -> None:
	"""One audit row (names only). It is in the current transaction, which the refusal rolls back, so it is re-written
	after a full rollback (a savepoint rollback keeps no hook, which is why the logger line is also written)."""
	fields = {
		"action": REFUSE_ACTION,
		"result_code": "automation_refused",
		"outcome": "denied",
		"reason": f"{origin}:{reason}",
		"target_doctype": doc.doctype,
		"target_name": doc.get("name") if isinstance(doc.get("name"), str) else None,
	}
	frappe.logger("ai_call_center.automation_guard").warning(
		f"automation write refused: origin={origin} doctype={doc.doctype} reason={reason}"
	)
	boundary.record_denial(doc.doctype, doc.get("name"), result_code="automation_refused", reason=reason)

	def _write() -> None:
		boundary.log_action(**fields)
		frappe.db.commit()

	def _after_rollback() -> None:
		try:
			_write()
		except Exception:
			frappe.db.rollback()

	try:
		boundary.log_action(**fields)
		frappe.db.after_rollback.add(_after_rollback)
	except Exception:
		frappe.logger("ai_call_center.automation_guard").error("automation refusal audit row failed")


def guard_automation_write(doc: Any, method: str | None = None) -> None:
	"""``doc_events`` ``"*"`` hook (``before_insert``, ``validate``, ``on_trash``): refuse a write made by an Automation
	Flow run or an Auto Repeat to an ACC doctype, or as an AI principal. Returns at once for every other write."""
	if cint(frappe.flags.get("ai_trusted_write")) > 0:
		return  # the app's own journal and audit writes (boundary.trusted_write), including this guard's audit row
	origin, actor_is_ai = _origin(doc)
	if origin is None:
		return
	reason = refusal_reason(
		origin, doc.doctype, frozenset(boundary.AUDITED_DOCTYPES), actor_is_ai=actor_is_ai
	)
	if reason is None:
		return
	_audit_refusal(doc, origin, reason)
	raise frappe.PermissionError(f"Automation writes to {doc.doctype} are not permitted ({reason}).")
