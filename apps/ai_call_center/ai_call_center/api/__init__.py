"""Whitelisted ``ai_call_center`` methods. Every one is covered by the AI boundary (``boundary.ai_method``).

Published method list (docs/12 §2.1, OC-13): ``ping`` (health, unkeyed read), ``kb.search_kb``
(unkeyed read), ``operations.get_operation`` (unkeyed read, SEC-02g), ``testonly.journal_probe`` (keyed
test-only mutation, disabled in production), ``session.start_session`` (keyed) and
``session.end_session`` (unkeyed), both trusted-runtime only (SEC-02b), ``verification.verify_customer``
(unkeyed), ``verification.read_verification_token`` (unkeyed, trusted runtime only) and
``verification.complete_verification`` (keyed, trusted runtime only) (SEC-02e), and
``customer.get_my_profile`` (unkeyed read) and ``customer.update_profile_field`` (keyed) (SEC-02f), and
``calls.log_call`` (keyed, trusted runtime only, session-bound) (CALL-01), and
``handoff.request_grant`` (staff user, own credential), ``handoff.list_pending`` and ``handoff.validate``
(unkeyed, trusted runtime only) and ``handoff.complete`` (keyed, trusted runtime only) (HANDOFF-01).
``call_panel.issue_capability`` (staff user, own credential, POST) issues the one-use hold / resume /
return-to-AI capability for a transferred call (W8c, S1-6).
``calls.start_call_log`` (keyed) and ``calls.end_call_log`` (keyed), trusted runtime only (S1-7, call-logs.md).
"""

import frappe

from ai_call_center.boundary import AI_RECEPTIONIST, ai_method, current_request, log_action


@ai_method(roles=(AI_RECEPTIONIST,), methods=("GET",))
def ping() -> dict[str, str]:
	"""Health/auth check for the receptionist service user; records an AI Action Log entry."""
	req = current_request()
	log_action(
		action="ping",
		result_code="ok",
		outcome="success",
		role=req.role if req else "",
		reason="Health and role boundary check",
		correlation_id=req.correlation_id if req else None,
		details={"endpoint": "ai_call_center.api.ping"},
	)
	# GET requests are rolled back by Frappe unless flagged; the health audit row must persist.
	frappe.local.flags.commit = True
	return {"service": "ai_call_center"}
