"""LEAK-01: mask phone numbers and e-mail addresses already stored in ``AI Management Proposal.reason``.

Before the fix ``request_action`` stored the free-text reason verbatim, and hashed it unkeyed into
``action_hash`` and into the ``AI Operation.request_fingerprint`` of the request (a phone number can be brute
forced from such a SHA-256). New requests are masked at the source (``management.mask_reason``); this patch
scrubs rows written before that.

Which rows: proposals that can no longer be decided or executed (owner decision 2026-12-09):

* terminal ``executed`` / ``expired`` / ``rejected`` / ``revoked`` (every status the doctype has besides the two
  open ones), and
* ``proposed`` past ``expires_at``, or ``approved`` past BOTH ``expires_at`` and ``approval_expires_at``.
  An ``approved`` row inside its 5 minute approval window is still executable, and changing its action hash
  would void the approval token bound to it, so it counts as live.

Live (unexpired) ``proposed``/``approved`` rows are left untouched and counted in the log line; run
``bench migrate`` again once they have lapsed (the patch is registered once, so re-run it by hand:
``bench --site <site> execute ai_call_center.patches.v0_1.mask_proposal_reason_contacts.execute``).

Per scrubbed proposal, in one transaction:

1. ``reason`` is replaced by ``management.mask_reason(reason)``;
2. ``action_hash`` is recomputed with ``management._row_action_hash`` (the code path ``approve``/``execute`` use) over
   the masked reason;
3. the linked request operation (``AI Management Proposal.request_operation``, written in the same transaction as
   the proposal) gets ``request_fingerprint`` recomputed over the masked payload exactly as ``request_action``
   builds it. It is replaced only if it currently equals the fingerprint of the RAW payload (a deterministic link);
   otherwise it is left alone and the audit row says ``operation: "unlinked"``;
4. one append-only ``AI Action Log`` row (``proposal_reason_masked``) records the proposal name and counts, never a
   value.

Writes use ``frappe.db.set_value(..., update_modified=False)``: no document save, so no ``Version`` row and no
controller event; the old reason is not copied anywhere. ``AI Management Proposal`` has ``track_changes = 0`` and has
never had it on, so no ``Version`` row of it exists; the patch still counts them per proposal into the audit
details (``version_rows``) so an unexpected one is visible to the owner. It does not delete any.

Not reachable: an ``AI Operation`` of a request that FAILED before a proposal was stored has a fingerprint over the
raw reason but no stored payload and no proposal to link; it cannot be recomputed or found by this patch.

Idempotent: a row whose reason no longer changes under ``mask_reason`` is skipped, so a second run writes nothing.
"""

import json

import frappe
from frappe.utils import get_datetime, now_datetime

from ai_call_center import boundary, call_redaction, journal, management

PROPOSAL = management.PROPOSAL
OPERATION = "AI Operation"
AUDIT_ACTION = "proposal_reason_masked"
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
	"approval_expires_at",
	"request_operation",
]


def _lapsed(row, now) -> bool:
	"""True if the row can no longer be approved or executed."""
	if row.status not in OPEN_STATUSES:
		return True  # terminal: executed, expired, rejected, revoked
	if row.expires_at and now < get_datetime(row.expires_at):
		return False  # a missing expiry counts as lapsed, as ``management.lapse_reason`` does
	if row.status == "approved":
		# approved: still executable until the approval window closes (the sweeper treats a missing one as lapsed)
		return not row.approval_expires_at or now >= get_datetime(row.approval_expires_at)
	return True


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


SAVEPOINT = "leak01_mask_row"


def _scrub(row, now) -> str:
	"""Scrub one proposal. Returns "unchanged", "live" or "scrubbed"."""
	masked = management.mask_reason(row.reason)
	if masked == row.reason:
		return "unchanged"
	if not _lapsed(row, now):
		return "live"

	raw_fingerprint = _request_fingerprint(row, row.reason)
	operation = "unlinked"
	if row.request_operation:
		current = frappe.db.get_value(OPERATION, row.request_operation, "request_fingerprint")
		if current == raw_fingerprint:
			operation = "replaced"
	new_row = frappe._dict(row, reason=masked)
	values = {"reason": masked, "action_hash": management._row_action_hash(new_row)}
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
		result_code="ok",
		outcome="success",
		actor="Administrator",
		reason="legacy_contact_scrub",
		target_doctype=PROPOSAL,
		target_name=row.name,
		operation=row.request_operation if operation == "replaced" else None,
		details={
			"redactions": call_redaction.redact_contact(row.reason)[1],
			"status": row.status,
			"operation": operation,
			"version_rows": frappe.db.count("Version", {"ref_doctype": PROPOSAL, "docname": row.name}),
		},
	)
	return "scrubbed"


def execute() -> None:
	now = now_datetime()
	counts = {"scrubbed": 0, "live": 0, "unchanged": 0, "failed": 0}
	rows = frappe.get_all(PROPOSAL, fields=FIELDS, filters={"reason": ["is", "set"]}, order_by="creation asc")
	for row in rows:
		# Per-row isolation (Hydrogen LEAK-01 impl review #2): one malformed row (e.g. invalid args_json) is
		# rolled back to the savepoint and counted, and never aborts ``bench migrate``. The error log names the
		# proposal and the exception class only - never the reason or any other value.
		frappe.db.savepoint(SAVEPOINT)
		try:
			counts[_scrub(row, now)] += 1
		except Exception as exc:
			frappe.db.rollback(save_point=SAVEPOINT)
			counts["failed"] += 1
			frappe.log_error(
				title="LEAK-01 mask_proposal_reason_contacts: row skipped",
				message=f"proposal {row.name}: {type(exc).__name__}",
				reference_doctype=PROPOSAL,
				reference_name=row.name,
			)
	# Counts only (never a value) so a deploy log shows what was left for a later run.
	print(
		"mask_proposal_reason_contacts: "
		f"scrubbed={counts['scrubbed']} live_left_untouched={counts['live']} failed={counts['failed']}"
	)
