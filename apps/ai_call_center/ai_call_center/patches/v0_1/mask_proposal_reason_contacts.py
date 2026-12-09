"""LEAK-01: mask phone numbers and e-mail addresses already stored in ``AI Management Proposal.reason``.

Before the fix ``request_action`` stored the free-text reason verbatim, and hashed it unkeyed into
``action_hash`` and into the ``AI Operation.request_fingerprint`` of the request (a phone number can be brute
forced from such a SHA-256). New requests are masked at the source (``management.mask_reason``); this patch
scrubs rows written before that.

Which rows: proposals that can no longer be decided or executed, judged by the same code the real paths use:

* terminal ``executed`` / ``expired`` / ``rejected`` / ``revoked`` (every status the doctype has besides the two
  open ones), and
* an open row for which ``management.lapse_reason`` returns a result (the sweeper's own rule):
  ``proposed`` past ``expires_at`` (``approve_action`` refuses it, ``management.py`` ``proposal_expired``);
  ``approved`` past ``approval_expires_at`` whatever ``expires_at`` says (``execute_action`` checks only
  ``approval_expires_at``, ``approval_expired``), or whose approver lost authority or session
  (``approver_not_authorized`` / ``approval_revoked``). An ``approved`` row inside its approval window is still
  executable and changing its action hash would void the approval token bound to it, so it counts as live.

Concurrency: the patch scans NAMES only. Per row, inside its own savepoint, it locks the proposal
(``SELECT ... FOR UPDATE``, as ``approve``/``execute``/the sweeper do), re-reads it, takes the clock under the lock
and only then decides eligibility, so an approval that commits first is seen and an approval that waits on the lock
finds the new hash. The linked ``AI Operation`` is locked (``for_update``) before its fingerprint is compared and
replaced. Lock order is proposal then operation.

Per scrubbed proposal, in one savepoint (all of it rolls back together, including the audit row):

1. the ORIGINAL ``action_hash`` is verified against ``management._row_action_hash`` over the raw row as stored.
   * match: ``reason`` is replaced by ``management.mask_reason(reason)`` and ``action_hash`` is recomputed over the
     masked reason (the code path ``approve``/``execute`` use);
   * mismatch: the row already fails its integrity check. PII removal wins, so ``reason`` is still masked, but the
     stored ``action_hash`` is kept as it is: recomputing would paper over the tampering or corruption. The audit
     row carries ``result_code = hash_mismatch_preserved`` (outcome ``conflict``) instead of ``ok``, and
     ``remaining()`` keeps reporting the row until someone adjudicates it (after investigation: recompute the hash, or
     set it to a fixed void marker). No value is written either way;
2. the linked request operation (``AI Management Proposal.request_operation``, written in the same transaction as
   the proposal) gets ``request_fingerprint`` recomputed over the masked payload exactly as ``request_action``
   builds it, but ONLY if it currently equals the fingerprint of the RAW payload (a deterministic link); otherwise
   it is left alone and the audit row says ``operation: "unlinked"``. This also holds for a hash-mismatch row: the
   fingerprint is a brute-forceable hash of the reason, and removing it is the point of the patch;
3. one append-only ``AI Action Log`` row (``proposal_reason_masked``) records the proposal name and counts, never a
   value.

Writes use ``frappe.db.set_value(..., update_modified=False)``: no document save, so no ``Version`` row and no
controller event; the old reason is not copied anywhere. ``AI Management Proposal`` has ``track_changes = 0`` and has
never had it on, so no ``Version`` row of it exists; the patch still counts them per proposal into the audit
details (``version_rows``) so an unexpected one is visible to the owner. It does not delete any.

Not reachable: an ``AI Operation`` whose request failed before a proposal was stored and that is still on disk (a
committed non-proposal outcome, or a legacy row) has a fingerprint over the raw reason but no proposal to link; it
cannot be recomputed or found by this patch. (A normal failed request rolls its journal claim back, so ordinary
failures leave no such row.)

DEPLOY PROCEDURE (cutover):

1. BEFORE ``bench migrate``: quiesce proposal creation and require ZERO open proposals
   (``status in (proposed, approved)``): let the 10 minute proposal window and the 5 minute approval window close.
2. Run ``bench migrate`` (this patch runs once, post model sync).
3. AFTER migrate run the read-only check::

       bench --site <site> execute ai_call_center.patches.v0_1.mask_proposal_reason_contacts.remaining

   It prints and returns counts only. AFTER migrate ``live``, ``other``, ``hash_mismatch`` and ``unlinked`` must ALL
   be 0:

   * ``live``: open proposals whose reason would still change (not yet lapsed);
   * ``other``: lapsed rows the patch failed on or has not run on (e.g. a malformed ``args_json``);
   * ``hash_mismatch``: rows whose stored hash fails verification (preserved on purpose);
   * ``unlinked``: proposals whose linked request operation does not carry the fingerprint recomputed over the
     CURRENT stored row (the patch never overwrites such a fingerprint, so it is still the raw-reason hash, or the
     operation is gone). Includes rows the patch already scrubbed with ``operation: "unlinked"``.

   Any expected nonzero count must be adjudicated (investigated and the decision recorded) before sign-off. BEFORE
   migrate the same command must show ``open = 0`` (proposals in ``proposed``/``approved`` that have not lapsed).
4. Otherwise re-run ``... mask_proposal_reason_contacts.execute`` once the live rows have lapsed (<= 15 minutes), then
   ``remaining`` again. ``execute`` is idempotent.

Same-key retries: a client retry of a legacy request with the same idempotency key and raw reason gets
``409 request_mismatch`` while the journal still holds the raw fingerprint - for an expired row too, not only a live
one (the test shows the 409 before the scrub). After a successful scrub the fingerprint is rewritten and the retry
replays. A row left ``unlinked`` keeps producing the 409 until it is adjudicated.

Blank link: a proposal with an EMPTY ``request_operation`` (not produced by the API, which writes the link with the
proposal in one transaction; only a damaged historical row) is scrubbed and audited with ``operation: "unlinked"``
but is NOT counted by ``remaining().unlinked`` (there is no operation to compare). At cutover, adjudicate such rows
from their ``proposal_reason_masked`` audit rows (``details.operation == "unlinked"``). The patch deliberately does not make
``bench migrate`` fail; the completion check is ``remaining()``.

Idempotent: a row whose reason no longer changes under ``mask_reason`` is skipped, so a second run writes nothing.
"""

import json

import frappe

from ai_call_center import boundary, call_redaction, journal, management

PROPOSAL = management.PROPOSAL
OPERATION = "AI Operation"
AUDIT_ACTION = "proposal_reason_masked"
RESULT_OK = "ok"
RESULT_HASH_MISMATCH = "hash_mismatch_preserved"
OPEN_STATUSES = management.OPEN_STATUSES  # ("proposed", "approved")
FIELDS = [
	"name",
	"principal_id",
	"action",
	"status",
	"target_doctype",
	"target_name",
	"args_json",
	"reason",
	"expected_version",
	"assignment_fingerprint",
	"action_hash",
	"expires_at",
	"approved_by",
	"approval_expires_at",
	"approver_session_hash",
	"request_operation",
]
SAVEPOINT = "leak01_mask_row"
ERROR_METHOD = "ai_call_center: LEAK-01 mask_proposal_reason_contacts row skipped"


def _lapsed(row, now) -> bool:
	"""True if the row can no longer be approved or executed (the sweeper's rule, ``management.lapse_reason``)."""
	if row.status not in OPEN_STATUSES:
		return True  # terminal: executed, expired, rejected, revoked
	return management.lapse_reason(row, now) is not None


def _request_fingerprint(row, reason: str) -> str:
	"""The journal fingerprint ``management.request_action`` computes for this row with ``reason``."""
	payload = {
		"action": row.action,
		"target_id": row.target_name,
		"args": json.loads(row.args_json or "{}"),
		"reason": reason,
		"expected_version": row.expected_version,
	}
	return journal.request_fingerprint(management.KIND_REQUEST, (management.TICKET, row.target_name), payload)


def _hash_intact(row) -> bool:
	"""Does the stored ``action_hash`` verify over the row as stored? (Raises on a malformed ``args_json``.)"""
	return management._same(management._row_action_hash(row), row.action_hash)


def _lock_row(name: str):
	"""The proposal, locked (``FOR UPDATE``) and freshly read; ``None`` if it is gone."""
	rows = frappe.db.sql(
		f"SELECT {', '.join(FIELDS)} FROM `tabAI Management Proposal` WHERE name = %s FOR UPDATE",
		(name,),
		as_dict=True,
	)
	return rows[0] if rows else None


def _scrub(name: str) -> str:
	"""Scrub one proposal under its row lock. Returns "unchanged", "live", "scrubbed" or "mismatch"."""
	row = _lock_row(name)
	if row is None or not row.reason:
		return "unchanged"
	masked = management.mask_reason(row.reason)
	if masked == row.reason:
		return "unchanged"
	if not _lapsed(row, management._now()):  # the clock is read under the lock
		return "live"

	intact = _hash_intact(row)  # over the ORIGINAL row, before anything is recomputed
	raw_fingerprint = _request_fingerprint(row, row.reason)
	operation = "unlinked"
	if row.request_operation:
		current = frappe.db.get_value(
			OPERATION, row.request_operation, "request_fingerprint", for_update=True
		)
		if current == raw_fingerprint:
			operation = "replaced"
	values = {"reason": masked}
	if intact:
		values["action_hash"] = management._row_action_hash(frappe._dict(row, reason=masked))
	# a mismatching row keeps its stored hash, so the integrity failure stays visible
	frappe.db.set_value(PROPOSAL, row.name, values, update_modified=False)
	if operation == "replaced":
		frappe.db.set_value(
			OPERATION,
			row.request_operation,
			"request_fingerprint",
			_request_fingerprint(row, masked),
			update_modified=False,
		)
	boundary.log_action(
		action=AUDIT_ACTION,
		result_code=RESULT_OK if intact else RESULT_HASH_MISMATCH,
		outcome="success" if intact else "conflict",
		actor="Administrator",
		reason="legacy_contact_scrub",
		target_doctype=PROPOSAL,
		target_name=row.name,
		operation=row.request_operation if operation == "replaced" else None,
		details={
			"redactions": call_redaction.redact_contact(row.reason)[1],
			"status": row.status,
			"operation": operation,
			"hash": "recomputed" if intact else "mismatch_preserved",
			"version_rows": frappe.db.count("Version", {"ref_doctype": PROPOSAL, "docname": row.name}),
		},
	)
	return "scrubbed" if intact else "mismatch"


def _log_failure(name: str, exc: BaseException) -> None:
	"""One ``Error Log`` row with allow-listed fields only (the ``boundary._log_diagnostic`` pattern): the proposal
	id and the exception class, nothing else. Not ``frappe.log_error``: it gathers request context into
	``metadata`` and can forward the active exception to telemetry. Reference fields and ``trace_id`` stay empty."""
	kind = type(exc).__name__
	try:
		frappe.get_doc(
			{
				"doctype": "Error Log",
				"method": ERROR_METHOD,
				"error": f"proposal {name}: {kind}",
				"metadata": frappe.as_json({"type": "patch", "proposal": name, "exception_type": kind}),
			}
		).insert(ignore_permissions=True)
	except Exception as log_exc:  # the diagnostic must never abort the migrate
		frappe.logger("ai_call_center.patch").error(
			f"mask_proposal_reason_contacts: log failed {type(log_exc).__name__}"
		)


def execute() -> None:
	counts = {"scrubbed": 0, "mismatch": 0, "live": 0, "unchanged": 0, "failed": 0}
	names = frappe.get_all(PROPOSAL, filters={"reason": ["is", "set"]}, pluck="name", order_by="creation asc")
	for name in names:
		# Per-row isolation: one malformed row (e.g. invalid args_json) or a failing audit write is rolled back to
		# the savepoint (reason, hash, fingerprint and audit row together) and counted; it never aborts
		# ``bench migrate``. The error log names the proposal and the exception class only.
		frappe.db.savepoint(SAVEPOINT)
		try:
			counts[_scrub(name)] += 1
		except Exception as exc:
			frappe.db.rollback(save_point=SAVEPOINT)
			counts["failed"] += 1
			_log_failure(name, exc)
	# Counts only (never a value) so a deploy log shows what was left for a later run.
	print(
		"mask_proposal_reason_contacts: "
		f"scrubbed={counts['scrubbed']} hash_mismatch_preserved={counts['mismatch']} "
		f"live_left_untouched={counts['live']} failed={counts['failed']}"
	)


def _linked(row) -> bool:
	"""Does the linked request operation carry the fingerprint recomputed over the row AS STORED NOW?
	Rows without a link, a missing operation or an unreadable ``args_json`` are not linked."""
	if not row.request_operation:
		return False
	try:
		current = frappe.db.get_value(OPERATION, row.request_operation, "request_fingerprint")
		return bool(current) and current == _request_fingerprint(row, row.reason or "")
	except Exception:
		return False


def remaining() -> dict[str, int]:
	"""Read-only check (writes nothing, locks nothing). Returns and prints COUNTS only:

	* ``open``: proposals in ``proposed``/``approved`` that have not lapsed (must be 0 BEFORE migrate);
	* ``live``: open proposals whose reason would still change under ``mask_reason`` (not yet lapsed);
	* ``other``: lapsed or terminal proposals whose reason would still change (the patch failed on them or has not
	  run), including a row whose ``args_json`` cannot be read;
	* ``hash_mismatch``: proposals whose stored ``action_hash`` does not verify (a preserved integrity failure; a row
	  whose hash cannot be computed counts here too);
	* ``unlinked``: proposals whose linked ``request_operation`` fingerprint is not the one recomputed over the
	  CURRENT stored row (including rows already scrubbed with ``operation: "unlinked"``, whose raw-reason
	  fingerprint was deliberately left alone).

	After migrate ``live``, ``other``, ``hash_mismatch`` and ``unlinked`` must be 0 or adjudicated.
	Run ``bench --site <site> execute ai_call_center.patches.v0_1.mask_proposal_reason_contacts.remaining``."""
	now = management._now()
	result = {"open": 0, "live": 0, "other": 0, "hash_mismatch": 0, "unlinked": 0}
	for row in frappe.get_all(PROPOSAL, fields=FIELDS):
		if row.status in OPEN_STATUSES and not _lapsed(row, now):
			result["open"] += 1
		if not row.reason:
			continue  # nothing to leak, nothing to scrub (the patch selects reasons that are set)
		if management.mask_reason(row.reason) != row.reason:
			result["live" if not _lapsed(row, now) else "other"] += 1
		try:
			intact = _hash_intact(row)
		except Exception:
			intact = False
		result["hash_mismatch"] += not intact
		if row.request_operation and not _linked(row):
			result["unlinked"] += 1
	print(
		"mask_proposal_reason_contacts remaining: "
		f"open={result['open']} live={result['live']} other={result['other']} "
		f"hash_mismatch={result['hash_mismatch']} unlinked={result['unlinked']}"
	)
	return result
