"""Idempotent ``AI Operation`` journal and replay library (FND-02, docs/12 §3 "FND-02 journal mechanics").

Keyed mutating methods call :func:`run_keyed`. Local writes (every MVP domain write) happen in the
request transaction: claim -> domain write -> :func:`finalize` (operation + events + AI Action Log),
with no intermediate commit; Frappe commits once after the method returns (POST). Writes whose
authority lies outside that transaction use :func:`claim_external` (durable ``pending`` intent with an
immutable ``external_ref``), :func:`finalize_external` and :func:`reconcile`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

import frappe
from frappe.utils import now_datetime

from ai_call_center import boundary
from ai_call_center.boundary import (
	Conflict,
	InProgress,
	InvalidRequest,
	OperationFailed,
	Outcome,
	trusted_write,
)

IDEMPOTENCY_HEADER = "Idempotency-Key"
NO_SESSION = "none"
FINGERPRINT_VERSION = "v1"
TERMINAL_STATUSES = frozenset({"committed", "failed"})
EVENT_SCHEMA_VERSION = 1


def _checkpoint(name: str) -> None:
	"""Failure-injection / concurrency seam: a no-op in production, patched by tests only."""


@dataclass
class DomainResult:
	data: dict[str, Any]
	target_doctype: str | None = None
	target_name: str | None = None
	allowed_diff: dict[str, Any] | None = None


def request_fingerprint(kind: str, target: tuple[str, str] | None, payload: dict[str, Any]) -> str:
	"""Logical-request fingerprint: route alias, transport fields and credentials are excluded."""
	canonical = json.dumps(
		{"kind": kind, "target": list(target) if target else None, "request": payload},
		sort_keys=True,
		separators=(",", ":"),
		ensure_ascii=False,
		default=str,
	)
	return f"{FINGERPRINT_VERSION}:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def identity_key(principal_id: str, session_id: str, kind: str, idempotency_key: str) -> str:
	payload = json.dumps(
		[principal_id, session_id or NO_SESSION, kind, idempotency_key], separators=(",", ":")
	)
	return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_idempotency_key(key: Any) -> str:
	"""The one key rule (HTTP header and the Nod MCP ``call_method`` argument): 1-128 printable ASCII."""
	if not isinstance(key, str) or not 1 <= len(key) <= 128 or not key.isascii() or not key.isprintable():
		raise InvalidRequest("idempotency_key_invalid")
	return key


def idempotency_key_from_request() -> str:
	"""The request's idempotency key. Over HTTP: the ``Idempotency-Key`` header. On the Nod MCP route
	(council 2026-12-07): the key the boundary's gate validated from the ``call_method`` arguments; the
	JSON-RPC ``id`` is never used, and a conflicting header is refused. On the Flow route (T8,
	FLOW-PARITY §1.2): the key ``flow_guard.gate`` validated from the callback's inner arguments, with the same rules, so the
	journal identity stays route-independent."""
	request = getattr(frappe.local, "request", None)
	header = frappe.get_request_header(IDEMPOTENCY_HEADER) if request else None
	req = boundary.current_request()
	if req is not None and req.route in ("mcp", "flow"):
		if not req.idempotency_key:
			raise InvalidRequest("idempotency_key_required")
		if header and header != req.idempotency_key:
			raise InvalidRequest("idempotency_key_conflict")
		return validate_idempotency_key(req.idempotency_key)
	if not header:
		raise InvalidRequest("idempotency_key_required")
	return validate_idempotency_key(header)


def _stored_result(raw: Any) -> dict[str, Any]:
	if not raw:
		return {}
	return json.loads(raw) if isinstance(raw, str) else dict(raw)


def _replay(
	ident: str,
	fingerprint: str,
	recheck: Callable[[], None] | None,
) -> Outcome:
	"""Same-identity request: re-check authorization FIRST, then request identity, then replay."""
	rows = frappe.db.sql(
		"""SELECT name, status, request_fingerprint, result_redacted, last_error
		FROM `tabAI Operation` WHERE identity_key = %s LOCK IN SHARE MODE""",
		(ident,),
		as_dict=True,
	)
	if not rows:
		raise InProgress("winner_not_visible")
	row = rows[0]
	boundary.recheck_authorization()  # principal still enabled and permitted (fresh reads)
	if recheck is not None:
		recheck()  # e.g. AI Session still valid / record still in scope (SEC-02 onward)
	if row.request_fingerprint != fingerprint:
		raise Conflict("request_mismatch")
	if row.status == "committed":
		return Outcome("committed", _stored_result(row.result_redacted), row.name)
	if row.status == "failed":
		raise OperationFailed(row.last_error or "operation_failed")
	return Outcome(row.status, {}, row.name, http_status=202)  # pending | unknown


def _chain(*checks: Callable[[], None] | None) -> Callable[[], None] | None:
	present = [check for check in checks if check is not None]
	if not present:
		return None

	def run_all() -> None:
		for check in present:
			check()

	return run_all


def run_keyed(
	*,
	kind: str,
	payload: dict[str, Any],
	execute: Callable[[Any], DomainResult],
	target: tuple[str, str] | None = None,
	events: Iterable[str] = (),
	session_id: str = NO_SESSION,
	recheck: Callable[[], None] | None = None,
	idempotency_key: str | None = None,
) -> Outcome:
	"""Run one keyed mutating request exactly once per (principal, session, kind, key).

	Must be called before the method performs any write: the claim is the transaction's first write.
	"""
	key = idempotency_key or idempotency_key_from_request()
	req = boundary.current_request()
	if session_id == NO_SESSION and req is not None and req.session_id:
		# SEC-02b: the AI Session the boundary bound to this request is part of the identity, and its
		# validity (not ended/expired, same credential, same principal) is re-checked on every replay.
		session_id = req.session_id
		recheck = _chain(req.session_recheck, recheck)
	principal = frappe.session.user
	fingerprint = request_fingerprint(kind, target, payload)
	ident = identity_key(principal, session_id, kind, key)
	op = frappe.get_doc(
		{
			"doctype": "AI Operation",
			"session_id": session_id or NO_SESSION,
			"kind": kind,
			"idempotency_key": key,
			"request_fingerprint": fingerprint,
			"status": "pending",
			"target_doctype": target[0] if target else None,
			"target_name": target[1] if target else None,
			"attempt_count": 1,
			"correlation_id": req.correlation_id if req else None,
		}
	)
	op.flags.ignore_links = True  # target is the requested snapshot; existence is the method's concern
	_checkpoint("before_claim")
	try:
		# Claim on the unique identity_key. A concurrent winner's uncommitted claim makes this INSERT
		# wait on InnoDB's unique-index lock until the winner commits (-> duplicate) or rolls back.
		with trusted_write():
			op.insert(ignore_permissions=True)
	except frappe.UniqueValidationError:
		frappe.clear_messages()  # Frappe's "must be unique" msgprint must not reach the response
		# The claim is the method's first write, so nothing is lost by starting a fresh transaction:
		# its new snapshot sees the winner's committed row and any authorization change committed
		# while this request waited (also required under MariaDB innodb_snapshot_isolation=ON,
		# where a locking read of a row committed after the old snapshot fails with error 1020).
		frappe.db.rollback()
		return _replay(ident, fingerprint, recheck)
	except frappe.QueryTimeoutError, frappe.QueryDeadlockError:
		raise InProgress("claim_lock_timeout") from None
	_checkpoint("claimed")
	result = execute(op)
	_checkpoint("domain_written")
	finalize(op, status="committed", result=result, events=events)
	return Outcome("committed", result.data, op.name)


def finalize(
	op: Any,
	*,
	status: str,
	result: DomainResult,
	events: Iterable[str] = (),
	last_error: str | None = None,
	actor: str | None = None,
	reconciled: bool = False,
) -> None:
	"""Write operation status + exactly one event row per type + the AI Action Log row (no commit)."""
	req = boundary.current_request()
	correlation_id = op.correlation_id or (req.correlation_id if req else None)
	op.status = status
	op.result_redacted = json.dumps(result.data, sort_keys=True, default=str)
	op.last_error = last_error
	if result.target_doctype:
		op.target_doctype, op.target_name = result.target_doctype, result.target_name
	for event_type in events:
		op.append(
			"events",
			{
				# Deterministic and unique: a second row of the same type for this operation is impossible.
				"event_id": hashlib.sha256(f"{op.name}\x00{event_type}".encode()).hexdigest(),
				"event_type": event_type,
				"schema_version": EVENT_SCHEMA_VERSION,
				"occurred_at": now_datetime(),
				"correlation_id": correlation_id,
				"entity_type": op.target_doctype,
				"entity_id": op.target_name,
				"metadata": json.dumps({"kind": op.kind}),
				"delivery_status": "pending",
			},
		)
	_checkpoint("before_operation_save")
	with trusted_write():
		op.save(ignore_permissions=True)
	_checkpoint("before_action_log")
	boundary.log_action(
		action=boundary.method_label(req.method) if req and not reconciled else op.kind,
		actor=actor or op.principal_id,
		role=req.role if req and not reconciled else "",
		result_code=status,
		outcome="success" if status == "committed" else "failed",
		reason="reconciled" if reconciled else "",
		target_doctype=op.target_doctype,
		target_name=op.target_name,
		operation=op.name,
		allowed_diff=result.allowed_diff,
		correlation_id=correlation_id,
	)
	_checkpoint("finalized")


# --- writes whose authority lies outside the request transaction --------------------------------


def claim_external(
	*,
	kind: str,
	payload: dict[str, Any],
	external_ref: str,
	idempotency_key: str,
	target: tuple[str, str] | None = None,
	session_id: str = NO_SESSION,
) -> Any:
	"""Commit durable intent (status ``pending`` + immutable ``external_ref``) BEFORE the outside write."""
	req = boundary.current_request()
	op = frappe.get_doc(
		{
			"doctype": "AI Operation",
			"session_id": session_id or NO_SESSION,
			"kind": kind,
			"idempotency_key": idempotency_key,
			"request_fingerprint": request_fingerprint(kind, target, payload),
			"status": "pending",
			"external_ref": external_ref,
			"target_doctype": target[0] if target else None,
			"target_name": target[1] if target else None,
			"attempt_count": 1,
			"correlation_id": req.correlation_id if req else None,
		}
	)
	op.flags.ignore_links = True
	with trusted_write():
		op.insert(ignore_permissions=True)
	frappe.db.commit()
	return op


def finalize_external(
	name: str,
	*,
	status: str,
	result: DomainResult,
	events: Iterable[str] = (),
	last_error: str | None = None,
	reconciled: bool = False,
) -> Any:
	"""Finalize a pending external operation in ONE transaction; idempotent if already terminal."""
	frappe.db.sql("SELECT name FROM `tabAI Operation` WHERE name = %s FOR UPDATE", (name,))
	op = frappe.get_doc("AI Operation", name)
	if op.status in TERMINAL_STATUSES:
		return op
	finalize(op, status=status, result=result, events=events, last_error=last_error, reconciled=reconciled)
	return op


def reconcile(
	kind: str,
	verify: Callable[[str], tuple[str, DomainResult] | None],
	*,
	events: Iterable[str] = (),
) -> list[str]:
	"""Resolve every pending/unknown ``kind`` operation by looking up its ``external_ref``.

	``verify(external_ref)`` returns ``(status, DomainResult)`` when the external outcome is proven,
	or ``None`` when it is inconclusive (the operation is then marked ``unknown``, never repeated).
	``verify`` must only read. Each resolution commits operation status + event rows + AI Action Log
	in one transaction. A request may finalize the same operation concurrently: every transition here
	is conditional on the CURRENT row (never the snapshot ``verify`` ran in), so a terminal status
	is never regressed.
	"""
	resolved: list[str] = []
	names = frappe.get_all(
		"AI Operation",
		filters={"kind": kind, "status": ["in", ["pending", "unknown"]], "external_ref": ["is", "set"]},
		pluck="name",
		order_by="creation asc",
	)
	for name in names:
		frappe.db.rollback()  # fresh snapshot per operation
		external_ref = frappe.db.get_value("AI Operation", name, "external_ref")
		verified = verify(external_ref)
		_checkpoint("reconcile_verified")
		# Fresh transaction before the transition: its first statement reads the current committed
		# row, not verify's snapshot (also required under MariaDB innodb_snapshot_isolation=ON, where
		# a locking read/UPDATE of a row committed after the snapshot fails with error 1020).
		frappe.db.rollback()
		if verified is None:
			# Conditional transition: an operation finalized meanwhile (committed/failed) is untouched.
			frappe.db.sql(
				"""UPDATE `tabAI Operation` SET status = 'unknown'
				WHERE name = %s AND status IN ('pending', 'unknown')""",
				(name,),
			)
		else:
			status, result = verified
			# Locks the current row first and returns unchanged if it is already terminal.
			finalize_external(name, status=status, result=result, events=events, reconciled=True)
			resolved.append(name)
		frappe.db.commit()
	return resolved
