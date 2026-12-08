"""X-08: one AI Action Log row per successful Nod read, so a Nod answer can be tied to the tickets it was built from.

A successful read of the Nod surface writes exactly one ``success`` row through the boundary's own
``_commit_audit`` (its own transaction, the same failure handling as a refusal): the actor, the read (the
``ticket_detail`` method, or an allowlisted MIS report), the correlation id, the exact row count the read returned and,
for ``ticket_detail`` and the team queue only, the ticket ids the response actually carried (at most
:data:`MAX_TICKET_IDS`, with a ``ticket_ids_truncated`` flag). Never a field value, a subject, a customer identity or any
free text: the aggregate MIS reports record their row count only.

A ``ticket_detail`` not_found also records the requested ticket id, but only when it has the HD Ticket name format
(:func:`requested_ticket`); anything else (a phone number, an injected string) is recorded as the fixed
:data:`MALFORMED` marker, never the raw input. The audit never changes what the caller receives: a failure to write
it is logged (type and frames only) and the response is sent as it was built.
"""

from __future__ import annotations

import re
from typing import Any

import frappe

from ai_call_center import boundary

TICKET_DETAIL = "ai_call_center.api.management_read.ticket_detail"
QUERY_REPORT = "frappe.desk.query_report.run"
MAX_TICKET_IDS = 50
# HD Ticket names on this site are zero-padded numbers (0025, 0028, 0033 in the Hub reports): exactly four digits.
# Widen only after the site's naming is confirmed otherwise. A ten-digit phone number never matches.
TICKET_NAME_RE = re.compile(r"[0-9]{4}")
MALFORMED = "malformed"
SUCCESS_REASON = "nod_read"
LOGGER = "ai_call_center.boundary"


def requested_ticket(raw: object) -> str:
	"""The ticket id a not_found names in the audit row: the id itself only in HD Ticket name format, else the marker."""
	if isinstance(raw, str) and TICKET_NAME_RE.fullmatch(raw):
		return raw
	return MALFORMED


def note_requested_ticket(raw: object) -> None:
	"""Called by ``ticket_detail`` before its not_found: the boundary's not_found row names the requested ticket."""
	req = boundary.current_request()
	if req is not None:
		req.extra["requested_ticket"] = requested_ticket(raw)


def note_read(*, row_count: int, ticket_ids: list[str] | None = None) -> None:
	"""Called by a read just before it returns: what the response carries (an exact count; ids only where recorded)."""
	req = boundary.current_request()
	if req is not None:
		req.read_audit = {
			"row_count": int(row_count),
			"ticket_ids": list(ticket_ids) if ticket_ids is not None else None,
		}


def _kind(req: boundary.AIRequest) -> str | None:
	"""``ticket_detail`` (any route, its method ran) or an allowlisted MIS report run over the Nod MCP gate."""
	if req.method == TICKET_DETAIL and req.spec is not None:
		return "ticket_detail"
	from ai_call_center import nod_mcp

	if req.route == "mcp" and req.authorized and req.method == QUERY_REPORT:
		if req.extra.get("report") in nod_mcp.REPORT_FILTERS:
			return "report"
	return None


def audit_success(req: boundary.AIRequest) -> None:
	"""Write the success row for a read the boundary served (2xx, no error). Never raises."""
	try:
		kind = _kind(req)
		if kind is None:
			return
		summary = req.read_audit or {}
		details: dict[str, Any] = {"route": req.route, "read": kind, "row_count": summary.get("row_count")}
		if req.extra.get("tool") is not None:
			details["tool"] = req.extra["tool"]
		if kind == "report":
			details["report"] = req.extra.get("report")
		ids = summary.get("ticket_ids")
		if ids is not None:
			details["ticket_ids"] = list(ids[:MAX_TICKET_IDS])
			details["ticket_ids_truncated"] = len(ids) > MAX_TICKET_IDS
		action = str(req.extra.get("target") or boundary.method_label(req.method))[:140]

		def write() -> None:
			boundary.log_action(
				action=action,
				actor=req.principal or "Guest",
				role=req.role,
				result_code="ok",
				outcome="success",
				reason=SUCCESS_REASON,
				correlation_id=req.correlation_id,
				details=details,
			)

		boundary._commit_audit(write)
	except Exception as exc:
		# Type + frames only (E2E-21); the response is already built and is not changed by an audit failure.
		frappe.logger(LOGGER).error(f"nod read audit failed\n{boundary.sanitized_traceback(exc)}")
