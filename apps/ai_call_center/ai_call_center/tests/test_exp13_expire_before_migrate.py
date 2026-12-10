"""Owner decision 13: expire approved-but-unexecuted proposals before a migration, keeping the audit trail.

``management.expire_approved_before_migrate`` is an operator action (``bench execute``, Administrator): a dry run
by default, with ``confirm=True`` it moves each ``approved`` proposal to ``expired`` and audits it. Committing
tests (the function commits per proposal); every row they create is removed in cleanup.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import frappe
from frappe.utils import now_datetime

from ai_call_center import boundary, management
from ai_call_center.tests.support import http, unique
from ai_call_center.tests.test_boundary import BoundaryTestCase

PROPOSAL = "AI Management Proposal"
FUNCTION = "ai_call_center.management.expire_approved_before_migrate"
ACTION = "management.proposal_lapsed"
REASON = "expired_before_migrate"


class TestExpireApprovedBeforeMigrate(BoundaryTestCase):
	def setUp(self) -> None:
		self.names: dict[str, str] = {}
		self.addCleanup(self._cleanup)  # registered first, so it runs last
		super().setUp()
		self.principal = unique("exp13")
		later = now_datetime() + timedelta(minutes=5)
		for label, status, consumed in (
			("approved_1", "approved", False),
			("approved_2", "approved", False),
			("approved_consumed", "approved", True),
			("executed", "executed", True),
			("rejected", "rejected", False),
			("proposed", "proposed", False),
			("revoked", "revoked", False),
			("expired", "expired", False),
		):
			doc = frappe.get_doc(
				{
					"doctype": PROPOSAL,
					"principal_id": self.principal,
					"action": "request_callback",
					"status": status,
					"target_doctype": "HD Ticket",
					"target_name": unique(label),
					"reason": "exp13 fixture",
					"expires_at": later,
					"approved_by": "approver@example.test" if status in ("approved", "executed") else None,
					"approval_expires_at": later if status == "approved" else None,
					"consumed_at": now_datetime() if consumed else None,
				}
			)
			with boundary.trusted_write():
				doc.insert(ignore_permissions=True)
			self.names[label] = str(doc.name)
		frappe.db.commit()

	def _cleanup(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		names = tuple(self.names.values()) or ("",)
		frappe.db.sql(
			"DELETE FROM `tabAI Action Log` WHERE target_doctype = %s AND target_name IN %s",
			(PROPOSAL, names),
		)
		frappe.db.sql("DELETE FROM `tabAI Management Proposal` WHERE name IN %s", (names,))
		frappe.db.commit()

	def snapshot(self, *labels: str) -> dict[str, Any]:
		frappe.db.rollback()  # fresh snapshot: the function commits in its own transactions
		return {
			label: frappe.db.get_value(
				PROPOSAL,
				self.names[label],
				["status", "modified", "consumed_at", "approved_by"],
				as_dict=True,
			)
			for label in (labels or tuple(self.names))
		}

	def audit_rows(self, *labels: str) -> list[Any]:
		frappe.db.rollback()
		return frappe.get_all(
			"AI Action Log",
			filters={
				"target_doctype": PROPOSAL,
				"target_name": ["in", [self.names[label] for label in (labels or tuple(self.names))]],
			},
			fields=["target_name", "action", "actor", "result_code", "outcome", "reason", "details"],
		)

	def test_dry_run_lists_and_changes_nothing(self) -> None:
		before = self.snapshot()
		for kwargs in ({}, {"confirm": False}, {"confirm": "yes"}, {"confirm": 1}):
			result = management.expire_approved_before_migrate(**kwargs)
			self.assertTrue(result["dry_run"], kwargs)
			self.assertEqual(result["expired"], [])
			self.assertIn(self.names["approved_1"], result["approved"])
			self.assertIn(self.names["approved_2"], result["approved"])
			for label in ("approved_consumed", "executed", "rejected", "proposed", "revoked", "expired"):
				self.assertNotIn(self.names[label], result["approved"], label)
		self.assertEqual(self.snapshot(), before)
		self.assertEqual(self.audit_rows(), [])

	def test_confirm_expires_only_approved_unexecuted_proposals(self) -> None:
		others = ("approved_consumed", "executed", "rejected", "proposed", "revoked", "expired")
		before = self.snapshot(*others)
		result = management.expire_approved_before_migrate(confirm=True)
		self.assertFalse(result["dry_run"])
		self.assertEqual(result["failed"], [])
		self.assertLessEqual({self.names["approved_1"], self.names["approved_2"]}, set(result["expired"]))
		self.assertEqual(self.snapshot("approved_1", "approved_2")["approved_1"].status, "expired")
		self.assertEqual(self.snapshot("approved_2")["approved_2"].status, "expired")
		self.assertEqual(self.snapshot(*others), before)  # status, modified, consumed_at untouched
		self.assertEqual(
			frappe.db.count(PROPOSAL, {"name": ["in", list(self.names.values())]}), len(self.names)
		)
		for label in others:
			self.assertNotIn(self.names[label], result["expired"], label)

	def test_each_expired_proposal_gets_one_audit_row(self) -> None:
		management.expire_approved_before_migrate(confirm=True)
		rows = self.audit_rows()
		self.assertEqual(
			sorted(row.target_name for row in rows),
			sorted([self.names["approved_1"], self.names["approved_2"]]),
		)
		for row in rows:
			self.assertEqual((row.action, row.actor), (ACTION, "Administrator"))
			self.assertEqual((row.result_code, row.outcome, row.reason), ("expired", "success", REASON))
			details = json.loads(row.details)
			self.assertEqual(
				details, {"requested_by": self.principal, "approved_by": "approver@example.test"}
			)
			self.assertNotIn("exp13 fixture", row.details)  # the proposal's free-text reason is never copied

	def test_second_confirm_run_changes_nothing(self) -> None:
		management.expire_approved_before_migrate(confirm=True)
		after_first = self.snapshot()
		rows = self.audit_rows()
		result = management.expire_approved_before_migrate(confirm=True)
		self.assertNotIn(self.names["approved_1"], result["expired"])
		self.assertNotIn(self.names["approved_2"], result["expired"])
		self.assertEqual(self.snapshot(), after_first)
		self.assertEqual(len(self.audit_rows()), len(rows))

	def test_only_administrator_may_run_it(self) -> None:
		before = self.snapshot()
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			management.expire_approved_before_migrate(confirm=True)
		frappe.set_user("Administrator")
		self.assertEqual(self.snapshot(), before)

	def test_not_reachable_over_http(self) -> None:
		with self.assertRaises(frappe.PermissionError):
			frappe.is_whitelisted(management.expire_approved_before_migrate)
		self.assertNotIn(FUNCTION, frappe.whitelisted)
		self.assertNotIn(FUNCTION, str(frappe.get_hooks(app_name="ai_call_center")))
		before = self.snapshot()
		admin = self.admin_auth()
		corr = self.residue.correlation("exp13-http")
		for verb in ("POST", "GET"):
			response = http(
				verb,
				f"/api/method/{FUNCTION}",
				headers={**admin, **corr},
				json_body={"confirm": True} if verb == "POST" else None,
				query={"confirm": "true"} if verb == "GET" else None,
			)
			self.assertIn(response.status, (400, 401, 403, 404), (verb, response.body))
		self.assertEqual(self.snapshot(), before)
		self.assertEqual(self.audit_rows(), [])
