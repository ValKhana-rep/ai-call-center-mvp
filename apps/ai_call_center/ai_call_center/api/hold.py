"""``hold.issue_capability`` (W8c, S1-6): a staff user's one-use hold, resume, return-to-AI or hang-up
capability.

The staff member who completed the handoff of a ticket (its latest consumed ``AI Handoff Grant``) asks for
a short-lived signed token for one action on that live call. The gates copy ``handoff.request_grant``: the
staff role and fresh user state, the native ticket write permission, the ``transferred`` state, the grant
binding and the session being active. Every "not yours or not live" case is one identical 404; the audit
reason differs, the response never does. The token is signed with the key from the file named in site
config and is never stored, audited, logged or echoed except in this response. One-use is enforced by the
worker (``receptionist.hold_capability``), not here.
"""

from __future__ import annotations

from typing import Any

import frappe

from ai_call_center import handoff, hold_capability, hold_capability_contract as contract, sessions
from ai_call_center.boundary import (
    Forbidden,
    InvalidRequest,
    NotFound,
    PolicyRefused,
    ai_method,
    current_request,
    integer,
    log_action,
    text,
)

TICKET = "HD Ticket"
GRANT = "AI Handoff Grant"
AI_SESSION = "AI Session"
TRANSFERRED = "transferred"
CONSUMED = "consumed"
EPOCH_MAX = 2**31 - 1
MAX_ACTION_LENGTH = 20


def _not_found(reason: str) -> NotFound:
    """One 404 for every refusal after the staff gate: the reason is audited, never returned."""
    return NotFound(reason)


@ai_method(
    roles=handoff.STAFF_ROLES,
    methods=("POST",),
    fields={
        "ticket_id": text(1, 140),
        "action": text(1, MAX_ACTION_LENGTH),
        "expected_epoch": integer(1, EPOCH_MAX, 0),
    },
)
def issue_capability(ticket_id: str, action: str, expected_epoch: int) -> dict[str, Any]:
    """Issue a one-use capability for ``action`` (``hold``, ``resume``, ``return_to_ai`` or ``hang_up``)
    on the live call behind ``ticket_id``, bound to the staff member, the room (also the call key), the
    admitted identity, the consumed grant and the epoch the staff panel acted on."""
    req = current_request()
    user = frappe.session.user
    # Order (hold-capability.md section 2, then the rollback flag): the staff gate and the permission
    # gate come first, so an unauthorised caller learns nothing from the action or epoch checks.
    if handoff.staff_refusal(user, fresh=True):
        raise Forbidden(handoff.STAFF_NOT_AUTHORIZED)
    if not handoff.ticket_permitted(user, ticket_id):
        raise _not_found("ticket_not_visible")
    if action not in contract.ACTIONS:
        raise InvalidRequest("action_invalid")
    if expected_epoch < 1:
        raise InvalidRequest("epoch_invalid")
    if not hold_capability.hold_recovery_enabled():
        raise PolicyRefused("hold_disabled")
    if frappe.db.get_value(TICKET, ticket_id, "ai_handoff_status") != TRANSFERRED:
        raise _not_found("not_transferred")
    grants = frappe.get_all(
        GRANT,
        filters={"ticket": ticket_id, "status": CONSUMED},
        fields=["name", "session", "staff_user", "participant"],
        order_by="consumed_at desc, name desc",
        limit=1,
    )
    if not grants or grants[0].staff_user != user or not grants[0].participant:
        raise _not_found("grant_not_owned")
    grant = grants[0]
    # The room name is the call's LiveKit room (contract tokens.md section 1), carried by the session's
    # external_session_ref. Only a value in the contract form is ever signed; anything else is refused.
    room = frappe.db.get_value(AI_SESSION, grant.session, "external_session_ref")
    if not contract.is_room_name(room):
        raise _not_found("room_missing")
    # Active check and activity touch in one locked read: a long staff segment must not idle-expire the AI
    # Session the capability is bound to.
    if not sessions.touch_active_session(grant.session):
        raise _not_found("session_not_active")
    key = hold_capability.signing_key()  # fails closed: InternalError("hold_key_unavailable")
    now = hold_capability.clock()
    ttl = hold_capability.ttl_seconds()
    claims = hold_capability.build_claims(
        user=user,
        ticket=ticket_id,
        session=grant.session,
        call_key=str(room),
        room=str(room),
        identity=grant.participant,
        claim_gen=grant.name,
        action=action,
        epoch=expected_epoch,
        now=now,
        ttl=ttl,
    )
    token = hold_capability.sign(claims, key)
    expires_at = hold_capability.expires_at_iso(claims["exp"])
    log_action(
        action=req.method if req else "",
        role=req.role if req else "",
        result_code="ok",
        outcome="success",
        reason="hold_capability_issued",
        target_doctype=TICKET,
        target_name=ticket_id,
        correlation_id=req.correlation_id if req else None,
        # Names, identifiers and times only: never the token.
        allowed_diff={
            "action": [None, action],
            "jti": [None, claims["jti"]],
            "gen": [None, grant.name],
            "expires_at": [None, expires_at],
        },
    )
    return {
        "capability": token,
        "action": action,
        "expires_at": expires_at,
        "ticket_id": ticket_id,
    }
