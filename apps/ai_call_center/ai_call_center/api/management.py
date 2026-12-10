"""``management.*``: Nod management proposal -> Desk approval -> single execution (NOD-02c, docs/12 §2).

Thin boundary wrappers; the policy lives in :mod:`ai_call_center.management`. All three methods are
keyed POST methods (``Idempotency-Key``). C': ``request_action`` and ``execute_action`` are for the restricted
Nod requester ``AI Team Supervisor`` (own team); ``approve_action`` is for ``Agent Manager`` in a Desk session. ``Administrator`` is
refused by the boundary, the machine principals (``AI Automation``, ``AI Receptionist``, ``AI Trusted
Runtime``) by the boundary or, when they also hold the role, by :mod:`ai_call_center.management`.
"""

from __future__ import annotations

import json
from typing import Any

from ai_call_center import management
from ai_call_center.boundary import Field, InvalidRequest, Outcome, ai_method, text

ROLES = management.REQUESTER_ROLES  # C-prime: the own-team AI Team Supervisor (request, execute)
APPROVE_ROLES = (management.MANAGER_ROLE,)  # the approver: Agent Manager, Desk session only


def json_object(max_len: int) -> Field:
	"""A JSON object (sent as an object, or as a JSON string by form-encoded clients)."""

	def parse(value: Any) -> dict[str, Any]:
		if isinstance(value, str):
			if len(value) > max_len:
				raise InvalidRequest("field_length")
			try:
				value = json.loads(value)
			except ValueError:
				raise InvalidRequest("field_type") from None
		if not isinstance(value, dict):
			raise InvalidRequest("field_type")
		if len(json.dumps(value)) > max_len:
			raise InvalidRequest("field_length")
		return value

	return Field(parse, required=False, default={})


def boolean() -> Field:
	"""``true``/``false`` from JSON, or ``1``/``0``/``"true"``/``"false"`` from form-encoded Desk calls."""

	def parse(value: Any) -> bool:
		if isinstance(value, bool):
			return value
		if isinstance(value, int) and value in (0, 1):
			return bool(value)
		if isinstance(value, str) and value.lower() in ("1", "true", "0", "false"):
			return value.lower() in ("1", "true")
		raise InvalidRequest("field_type")

	return Field(parse, required=True)


@ai_method(
	roles=ROLES,
	methods=("POST",),
	fields={
		"action": text(1, 40),
		"target_id": text(1, 140),
		"args": json_object(2000),
		"reason": text(1, 500),
		"expected_version": text(1, 64),
	},
	keyed=True,
)
def request_action(
	action: str, target_id: str, args: dict[str, Any], reason: str, expected_version: str
) -> Outcome:
	"""Propose an allowlisted action (Nod, own API key); never mutates the target."""
	return management.request_action(
		action=action, target_id=target_id, args=args, reason=reason, expected_version=expected_version
	)


@ai_method(
	roles=APPROVE_ROLES,
	methods=("POST",),
	fields={"proposal_id": text(1, 140), "approve": boolean()},
	keyed=True,
)
def approve_action(proposal_id: str, approve: bool) -> Outcome:
	"""Decide a proposal in an interactive Desk login session only (API keys and OAuth refused)."""
	return management.approve_action(proposal_id=proposal_id, approve=approve)


@ai_method(
	roles=ROLES,
	methods=("POST",),
	fields={"proposal_id": text(1, 140), "approval_id": text(1, 128)},
	keyed=True,
)
def execute_action(proposal_id: str, approval_id: str) -> Outcome:
	"""Execute an approved proposal once, as the requesting human."""
	return management.execute_action(proposal_id=proposal_id, approval_id=approval_id)
