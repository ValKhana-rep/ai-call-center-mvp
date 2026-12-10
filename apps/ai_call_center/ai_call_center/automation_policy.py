"""Core Automation engine policy for ACC, as a pure function (I6b, council D5).

Frappe v16.65.0 ships a core Automation engine (``frappe/automation``: Automation Flow, Automation Event
Subscription, Automation Trigger Queue). An enabled Automation Flow runs its actions on a document event as
Administrator-like identities chosen by ``run_as`` (``frappe/automation/doctype/automation_flow/automation_flow.json``:
``Triggering User`` / ``Document Owner`` / ``Automation User``). It can therefore write ACC records outside the journal
and act as an AI principal. Studio (``frappe/studio``) is System-Manager-only and is not wired to ACC doctypes.

Auto Repeat (``frappe/automation/doctype/auto_repeat``) is the same class of surface: a scheduled job copies its
``reference_document`` and inserts the copy with ``ignore_permissions=True``, as its owner. So an enabled Auto Repeat
on an ACC doctype, or owned by an AI principal, is flagged too.

Policy, tightening only, and it never changes configuration (owner policy: existing configuration is preserved; the
council's C13 pattern is "flag on migrate, refuse at run time"):

* an ENABLED flow whose ``document_type`` is an ACC protected or audited doctype is FLAGGED;
* an ENABLED flow that runs as ``Automation User`` with an AI role holder as that user is FLAGGED;
* an ENABLED Auto Repeat whose ``reference_doctype`` is an ACC protected or audited doctype, or whose owner is an AI
  role holder, is FLAGGED.

At run time a write made by an Automation Flow run or an Auto Repeat is REFUSED when it targets an ACC protected or
audited doctype, or when the acting identity is an AI role holder (:func:`refusal_reason`).

Frappe-side application (the flagging and the run-time hook) lives in :mod:`ai_call_center.automation_guard`. This
module imports nothing from Frappe.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

RUN_AS_AUTOMATION_USER = "Automation User"
REASON_ACC_DOCTYPE = "targets_acc_doctype"
REASON_AI_PRINCIPAL = "runs_as_ai_principal"
ORIGIN_FLOW = "automation_flow"
ORIGIN_AUTO_REPEAT = "auto_repeat"


def refusal_reason(
	origin: str | None,
	doctype: str | None,
	guarded_doctypes: frozenset[str],
	*,
	actor_is_ai: bool,
) -> str | None:
	"""Why a write must be refused, or ``None``. ``origin`` is :data:`ORIGIN_FLOW` or :data:`ORIGIN_AUTO_REPEAT`, ``None``
	for every other write (never refused here). ``actor_is_ai`` is true when the identity the run acts as (the session
	user for a flow, the Auto Repeat owner for a repeat) holds an AI role. A write on a non-ACC doctype by a human
	identity is not refused."""
	if not origin:
		return None
	if doctype in guarded_doctypes:
		return REASON_ACC_DOCTYPE
	if actor_is_ai:
		return REASON_AI_PRINCIPAL
	return None


def flows_to_flag(
	flows: Iterable[Mapping[str, object]],
	guarded_doctypes: frozenset[str],
	ai_users: frozenset[str],
) -> list[tuple[str, str]]:
	"""``(flow name, reason)`` for every enabled flow the policy flags. Disabled flows are never listed."""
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


def auto_repeats_to_flag(
	repeats: Iterable[Mapping[str, object]],
	guarded_doctypes: frozenset[str],
	ai_users: frozenset[str],
) -> list[tuple[str, str]]:
	"""``(Auto Repeat name, reason)`` for every enabled Auto Repeat the policy flags. ``owner`` is the identity the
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
