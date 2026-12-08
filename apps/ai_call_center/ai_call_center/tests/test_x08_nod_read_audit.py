"""X-08: one AI Action Log ``success`` row per successful Nod read (``nod_read_audit``), and the requested ticket id on a
``ticket_detail`` not_found (HD Ticket name format only, else the ``malformed`` marker).

Real HTTP through Frappe's WSGI application over MCP (the Nod gate), as the allowlist tests do. The base class is
imported as a module so its own tests are not collected a second time here.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import frappe

from ai_call_center import boundary, nod_read_audit
from ai_call_center.ai_call_center.report.ai_team_queue import ai_team_queue
from ai_call_center.tests import test_nod_mcp_allowlist as base
from ai_call_center.tests.support import unique

QUERY_REPORT = base.QUERY_REPORT
TICKET_DETAIL = base.TICKET_DETAIL
MALFORMED = nod_read_audit.MALFORMED


def _details(row: Any) -> dict[str, Any]:
	return json.loads(row.details)


class _Raw:
	"""A response stand-in: only ``get_data`` (the body the MCP transport built), as ``report_summary`` reads it."""

	def __init__(self, text: str) -> None:
		self._text = text

	def get_data(self, as_text: bool = False) -> str:
		return self._text


def _payload_body(payload: Any) -> str:
	return json.dumps({"result": {"structuredContent": {"result": payload}}})


class TestNodReadAudit(base.NodMcpCase):
	def _success_rows(self, corr: str) -> list[Any]:
		rows = self.residue.audit_by_correlation(corr)
		self.assertTrue(all(r.outcome == "success" and r.reason == "nod_read" for r in rows), rows)
		return rows

	def _one_success_row(self, corr: str) -> Any:
		rows = self._success_rows(corr)
		self.assertEqual(len(rows), 1, rows)
		self.assertFalse(
			[r for r in self.residue.audit_by_correlation(corr) if r.action == "mcp_tool_refused"]
		)
		return rows[0]

	def test_queue_success_row_names_the_returned_tickets_and_count(self) -> None:
		supervisor = self.manager("x08-queue")
		first = self.ticket()
		second = self.ticket()
		subject_marker = unique("x08-secret-subject")
		frappe.db.set_value("HD Ticket", first, "subject", subject_marker)
		frappe.db.commit()
		response, corr = self.report(supervisor, "AI Team Queue", {"status_category": "Open"})
		self.assertEqual(response.status, 200, response.body)
		self.assertFalse(response.body["result"].get("isError"), response.body)
		row = self._one_success_row(corr)
		details = _details(row)
		self.assertEqual(row.action, QUERY_REPORT)
		self.assertEqual(row.actor, supervisor.user)
		self.assertEqual(
			(details["read"], details["report"], details["row_count"]),
			("report", "AI Team Queue", 2),
			details,
		)
		self.assertEqual(sorted(details["ticket_ids"]), sorted([first, second]))
		self.assertFalse(details["ticket_ids_truncated"])
		self.assertNotIn(subject_marker, row.details)  # never a field value
		# The row is taken from the payload the response carried: the same count and the same ids.
		payload_rows = response.body["result"]["structuredContent"]["result"]["result"]
		self.assertEqual(len(payload_rows), details["row_count"])
		self.assertEqual(sorted(r["ticket"] for r in payload_rows), sorted(details["ticket_ids"]))

	def test_report_row_comes_from_the_payload_frappe_returns(self) -> None:
		"""Frappe may serve a prepared result without running the report, so the count is read from the final payload
		(here the report's execute is replaced by one that returns different rows than the queue would build)."""
		supervisor = self.manager("x08-payload")
		first, second = self.ticket(), self.ticket()
		served = [{"ticket": first, "team": "t", "priority": "High"}, {"ticket": second, "team": "t", "priority": "Low"}]
		with patch.object(ai_team_queue, "execute", return_value=([], served, "")):
			response, corr = self.report(supervisor, "AI Team Queue", {"status_category": "Open"})
		self.assertEqual(response.status, 200, response.body)
		self.assertFalse(response.body["result"].get("isError"), response.body)
		details = _details(self._one_success_row(corr))
		self.assertEqual(details["row_count"], 2, details)
		self.assertEqual(sorted(details["ticket_ids"]), sorted([first, second]))

	def test_report_summary_reads_the_final_payload_rows(self) -> None:
		rows = [{"ticket": "0001"}, {"ticket": "0002"}]
		queue = nod_read_audit.report_summary(_Raw(_payload_body({"result": rows})), "AI Team Queue")
		self.assertEqual(queue, {"row_count": 2, "ticket_ids": ["0001", "0002"]})
		kpis = nod_read_audit.report_summary(_Raw(_payload_body({"result": rows})), "AI Operations KPIs")
		self.assertEqual(kpis, {"row_count": 2, "ticket_ids": None})  # an MIS report records no ids
		empty = nod_read_audit.report_summary(_Raw(_payload_body({"result": []})), "AI Team Queue")
		self.assertEqual(empty, {"row_count": 0, "ticket_ids": []})

	def test_a_payload_without_rows_is_recorded_as_unknown_not_a_count(self) -> None:
		unknown = {"row_count": nod_read_audit.UNKNOWN, "ticket_ids": None}
		for text in (_payload_body({"message": "cached"}), _payload_body("not a dict"), "not json", ""):
			with self.subTest(text=text[:30]):
				self.assertEqual(nod_read_audit.report_summary(_Raw(text), "AI Team Queue"), unknown)
		# A queue row without its ticket id: the count is exact but no ids are guessed.
		no_ids = nod_read_audit.report_summary(_Raw(_payload_body({"result": [{"team": "t"}]})), "AI Team Queue")
		self.assertEqual(no_ids, {"row_count": 1, "ticket_ids": None})

	def test_ticket_detail_success_row_names_the_one_ticket(self) -> None:
		supervisor = self.manager("x08-detail")
		ticket = self.ticket()
		subject_marker = unique("x08-detail-subject")
		frappe.db.set_value("HD Ticket", ticket, "subject", subject_marker)
		frappe.db.commit()
		response, corr = self.mcp(
			self.bearer(supervisor), base.call_method(TICKET_DETAIL, {"ticket_id": ticket})
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertFalse(response.body["result"].get("isError"), response.body)
		self.assertEqual(response.body["result"]["structuredContent"]["result"]["data"]["ticket_id"], ticket)
		row = self._one_success_row(corr)
		details = _details(row)
		self.assertEqual((row.action, row.actor), (TICKET_DETAIL, supervisor.user))
		self.assertEqual((details["row_count"], details["ticket_ids"]), (1, [ticket]), details)
		self.assertFalse(details["ticket_ids_truncated"])
		self.assertNotIn(subject_marker, row.details)

	def test_mis_report_success_row_has_a_row_count_and_no_ids(self) -> None:
		manager = self.residue.user("x08-kpi", [base.MANAGER], keys=False)
		response, corr = self.report(manager, "AI Operations KPIs", {"from_date": "2026-12-01"})
		self.assertEqual(response.status, 200, response.body)
		self.assertFalse(response.body["result"].get("isError"), response.body)
		details = _details(self._one_success_row(corr))
		self.assertEqual(details["report"], "AI Operations KPIs")
		self.assertIsInstance(details["row_count"], int)
		self.assertNotIn("ticket_ids", details)
		self.assertNotIn("ticket_ids_truncated", details)

	def test_ticket_ids_are_capped_and_flagged_as_truncated(self) -> None:
		supervisor = self.manager("x08-cap")
		tickets = {self.ticket(), self.ticket()}
		with patch.object(nod_read_audit, "MAX_TICKET_IDS", 1):
			response, corr = self.report(supervisor, "AI Team Queue", {"status_category": "Open"})
		self.assertEqual(response.status, 200, response.body)
		details = _details(self._one_success_row(corr))
		self.assertEqual(details["row_count"], 2, details)  # the exact count, not the cap
		self.assertEqual(len(details["ticket_ids"]), 1)
		self.assertTrue(set(details["ticket_ids"]) <= tickets)
		self.assertTrue(details["ticket_ids_truncated"])

	def test_not_found_records_a_requested_id_in_the_ticket_format(self) -> None:
		supervisor = self.manager("x08-nf")
		missing = next(
			f"{n:04d}" for n in range(9000, 10000) if not frappe.db.exists("HD Ticket", f"{n:04d}")
		)
		response, corr = self.mcp(
			self.bearer(supervisor), base.call_method(TICKET_DETAIL, {"ticket_id": missing})
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.body["result"]["content"][0]["text"], "not_found")
		rows = self.residue.audit_by_correlation(corr)
		self.assertEqual([(r.action, r.result_code) for r in rows], [(TICKET_DETAIL, "not_found")])
		self.assertEqual(_details(rows[0])["requested_ticket"], missing)

	def test_not_found_records_the_marker_for_anything_but_a_ticket_name(self) -> None:
		supervisor = self.manager("x08-malformed")
		headers = self.bearer(supervisor)
		for raw in ("082 555 1234", "0825551234", "0025' OR 1=1 --", "x" * 140):
			with self.subTest(raw=raw[:20]):
				response, corr = self.mcp(headers, base.call_method(TICKET_DETAIL, {"ticket_id": raw}))
				self.assertEqual(response.body["result"]["content"][0]["text"], "not_found")
				rows = self.residue.audit_by_correlation(corr)
				self.assertEqual(len(rows), 1, rows)
				self.assertEqual(_details(rows[0])["requested_ticket"], MALFORMED)
				self.assertNotIn(raw, rows[0].details)

	def test_requested_ticket_accepts_only_the_ticket_name_format(self) -> None:
		for name in ("0025", "10000", "123456"):  # autoname ".####" grows past 9999
			self.assertEqual(nod_read_audit.requested_ticket(name), name)
		for raw in ("25", "1234567", "0025 ", "+27821234567", None, 25, "0025\n"):
			self.assertEqual(nod_read_audit.requested_ticket(raw), MALFORMED, raw)

	def test_audit_failure_never_changes_the_response(self) -> None:
		supervisor = self.manager("x08-auditfail")
		ticket = self.ticket()
		with patch.object(boundary, "log_action", side_effect=RuntimeError("audit store down")):
			response, corr = self.mcp(
				self.bearer(supervisor), base.call_method(TICKET_DETAIL, {"ticket_id": ticket})
			)
		self.assertEqual(response.status, 200, response.body)
		self.assertFalse(response.body["result"].get("isError"), response.body)
		self.assertEqual(response.body["result"]["structuredContent"]["result"]["data"]["ticket_id"], ticket)
		self.assertEqual(self.residue.audit_by_correlation(corr), [])

	def test_a_non_read_success_writes_no_read_row(self) -> None:
		principal = self.manager("x08-ping")
		response, corr = self.mcp(self.bearer(principal), base.rpc("ping"))
		self.assertEqual(response.status, 200, response.body)
		self.no_rows(corr)
