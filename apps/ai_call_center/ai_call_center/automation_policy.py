"""Core Automation engine policy for ACC, as a pure function (I6b, council D5).

Frappe v16.65.0 ships a core Automation engine (``frappe/automation``: Automation Flow, Automation Event
Subscription, Automation Trigger Queue). An enabled Automation Flow runs its actions on a document event as
Administrator-like identities chosen by ``run_as`` (``frappe/automation/doctype/automation_flow/automation_flow.json``:
``Triggering User`` / ``Document Owner`` / ``Automation User``). It can therefore write ACC records outside the journal
and act as an AI principal. Studio (``frappe/studio``) is System-Manager-only and is not wired to ACC doctypes.

Auto Repeat (``frappe/automation/doctype/auto_repeat``) is the same class of surface: a scheduled job copies its
``reference_document`` and inserts the copy with ``ignore_permissions=True``, as its owner. So an enabled Auto Repeat
on an ACC doctype, or owned by an AI principal, is disabled too.

Policy, tightening only:

* an ENABLED flow whose ``document_type`` is an ACC protected or audited doctype is disabled;
* an ENABLED flow that runs as ``Automation User`` with an AI role holder as that user is disabled;
* an ENABLED Auto Repeat whose ``reference_doctype`` is an ACC protected or audited doctype, or whose owner is an AI
  role holder, is disabled.

Frappe-side application (the rows and the update) lives in :mod:`ai_call_center.automation_guard`. This module imports
nothing from Frappe.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

RUN_AS_AUTOMATION_USER = "Automation User"
REASON_ACC_DOCTYPE = "targets_acc_doctype"
REASON_AI_PRINCIPAL = "runs_as_ai_principal"


def flows_to_disable(
	flows: Iterable[Mapping[str, object]],
	guarded_doctypes: frozenset[str],
	ai_users: frozenset[str],
) -> list[tuple[str, str]]:
	"""``(flow name, reason)`` for every enabled flow the policy refuses. Disabled flows are never listed."""
	found: list[tuple[str, str]] = []
	for flow in flows:
		if not flow.get("enabled"):
			continue
		name = str(flow.get("name") or "")
		if not name:
			continue
		if flow.get("document_type") in guarded_doctypes:
			found.append((name, REASON_ACC_DOCTYPE))
		elif flow.get("run_as") == RUN_AS_AUTOMATION_USER and flow.get("automation_user") in ai_users:
			found.append((name, REASON_AI_PRINCIPAL))
	return found


def auto_repeats_to_disable(
	repeats: Iterable[Mapping[str, object]],
	guarded_doctypes: frozenset[str],
	ai_users: frozenset[str],
) -> list[tuple[str, str]]:
	"""``(Auto Repeat name, reason)`` for every enabled Auto Repeat the policy refuses. ``owner`` is the identity the
	scheduled job runs as. Disabled repeats are never listed."""
	found: list[tuple[str, str]] = []
	for repeat in repeats:
		if repeat.get("disabled"):
			continue
		name = str(repeat.get("name") or "")
		if not name:
			continue
		if repeat.get("reference_doctype") in guarded_doctypes:
			found.append((name, REASON_ACC_DOCTYPE))
		elif repeat.get("owner") in ai_users:
			found.append((name, REASON_AI_PRINCIPAL))
	return found
