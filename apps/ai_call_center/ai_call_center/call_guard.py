"""CALL-01 native write guard for Telephony ``TP Call Log`` (docs/12 §2.3).

``TP Call Log`` stays a native Telephony DocType: staff keep their native rights. The AI principals
(the receptionist ``AI Receptionist`` and the trusted runtime ``AI Trusted Runtime``) may write a call log
only through ``ai_call_center.api.calls.log_call``, which writes inside :func:`boundary.trusted_write`.
Every other AI write that reaches the controller is refused here, including
``telephony.api.create_call_log``, which inserts with ``ignore_permissions`` and so is not stopped by role
permissions.

Wired as ``doc_events`` (hooks.py) for ``before_validate`` (runs on insert and save, also with
``ignore_validate``), ``on_trash`` and ``before_rename``. The refusal is an HTTP 403 and is audited durably by
``boundary.after_request``. Raw ``frappe.db`` writes skip controllers: accepted residual risk (docs/12 §1.3).
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe.utils import cint

from ai_call_center.boundary import AI_RECEPTIONIST, ProtectedRecordError, record_denial
from ai_call_center.sessions import AI_TRUSTED_RUNTIME

CALL_LOG = "TP Call Log"
AI_CALL_ROLES = frozenset({AI_RECEPTIONIST, AI_TRUSTED_RUNTIME})
_OPERATIONS = {"on_trash": "delete", "before_rename": "rename"}


def guard_call_log_write(doc: Any, method: str | None = None, *args: Any, **kwargs: Any) -> None:
	if cint(frappe.flags.get("ai_trusted_write")) > 0:
		return  # ai_call_center.api.calls.log_call (boundary.trusted_write)
	user = frappe.session.user or "Guest"
	if user == "Administrator" or not (AI_CALL_ROLES & set(frappe.get_roles(user))):
		return  # native staff behaviour is unchanged
	operation = _OPERATIONS.get(method or "") or ("insert" if doc.is_new() else "update")
	record_denial(
		CALL_LOG, doc.get("name"), result_code="protected_record", reason=f"ai_call_log_{operation}"
	)
	raise ProtectedRecordError(
		"An AI principal writes TP Call Log only through ai_call_center.api.calls.log_call."
	)


CRM_CALL_LOG = "CRM Call Log"  # the CRM Call Log of the AI call (call-logs.md §5, S1-7); one per AI session


def guard_crm_call_log_write(doc: Any, method: str | None = None, *args: Any, **kwargs: Any) -> None:
	"""The same shape as :func:`guard_call_log_write` for the CRM Call Log of an AI call: AI principals write it
	only inside ``trusted_write()`` (``ai_call_center.api.call_logs``); audited as ``ai_crm_call_log_*``."""
	if cint(frappe.flags.get("ai_trusted_write")) > 0:
		return  # ai_call_center.api.call_logs (boundary.trusted_write)
	user = frappe.session.user or "Guest"
	if user == "Administrator" or not (AI_CALL_ROLES & set(frappe.get_roles(user))):
		return  # native staff behaviour is unchanged
	operation = _OPERATIONS.get(method or "") or ("insert" if doc.is_new() else "update")
	record_denial(
		CRM_CALL_LOG,
		doc.get("name"),
		result_code="protected_record",
		reason=f"ai_crm_call_log_{operation}",
	)
	raise ProtectedRecordError(
		"An AI principal writes CRM Call Log only through ai_call_center.api.call_logs."
	)
