"""Approval session binding and the pre-migrate drain, as pure functions (I6b, council D1, Sol).

An approval is bound to the approver's Desk session by ``session_hash`` of the session's STORED sid. Frappe v16.65.0
stores ``sha256(raw sid)`` (``frappe/sessions.py:30, 286``, ``patches/v16_0/hash_session_ids.py``); v16.56.0 stores the
raw sid. A binding written before the hash migration is therefore not the binding of any row after it, so it can
never verify again. The drain moves every outstanding ``approved`` proposal to ``expired`` before ``migrate`` runs,
so no approval is still usable across the change (fail closed: the proposal must be proposed again).

This module imports nothing from Frappe. ``ai_call_center.management`` supplies the database rows, the HMAC
function and the audited transition.
"""

from __future__ import annotations

import hmac
from collections.abc import Callable, Iterable, Mapping

APPROVED_STATUS = "approved"
EXPIRED_STATUS = "expired"
DRAIN_REASON = "approval_expired_for_session_hash_migration"


def drainable_approvals(rows: Iterable[Mapping[str, str | None]]) -> list[str]:
	"""Names of the proposals whose outstanding approval must be expired. Only ``approved`` rows carry an approval;
	``proposed`` rows carry none and are left alone."""
	return [str(row["name"]) for row in rows if row.get("status") == APPROVED_STATUS and row.get("name")]


def binding_matches(
	bound_hash: str | None,
	stored_sids: Iterable[str],
	hash_fn: Callable[[str], str],
) -> bool:
	"""True when ``bound_hash`` equals ``hash_fn`` of one of the live session rows' stored sids. Fails closed on a
	missing binding or no live row. The comparison is constant-time."""
	if not bound_hash:
		return False
	return any(hmac.compare_digest(hash_fn(stored), bound_hash) for stored in stored_sids)
