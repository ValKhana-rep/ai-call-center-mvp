"""I6b: upgrade hardening on a Frappe site (council D1 and D5). Needs a bench: CI shards or the staging stack, not run in
the I6b worktree.

* Approvals across the SID hash change (D1, Sol): the drain expires outstanding ``approved`` proposals and keeps
  ``proposed`` ones; a new approval binds to the stored form of the session and stays bound across logout, idle
  expiry and revocation (the SQL side of ``approval_drain.binding_matches``).
* QUERY document methods (D1): on a PROTECTED doctype a QUERY document method is refused exactly as the same POST is.
* Core Automation and Studio (D5): an enabled Automation Flow on an ACC doctype is disabled by the after-migrate guard;
  AI service roles get 403 on the Automation and Studio doctypes.

The pure policy and classification tests are in ``test_i6b_http_verbs``, ``test_i6b_approval_drain`` and
``test_i6b_automation_policy``.
"""

from __future__ import annotations

import frappe

from ai_call_center import management
from ai_call_center.automation_guard import disable_flows_on_acc_doctypes
from ai_call_center.boundary import AI_AUTOMATION, AI_RECEPTIONIST, PROTECTED_DOCTYPES
from ai_call_center.session_ids import stored_sid
from ai_call_center.tests.support import http, unique
from ai_call_center.tests.test_nod02c_management import ManagementTestCase

PROPOSAL = "AI Management Proposal"
PROTECTED_PATH = "/api/v2/document/AI Action Log/AAL-I6B-0001/method/get_rows/"
ACCEPT = {"Accept": "application/json"}


def _insert_session(sid: str, user: str, *, stale: bool = False) -> None:
	"""A ``tabSessions`` row as Frappe writes it, keyed on the stored form of ``sid`` (I6)."""
	frappe.db.sql(
		"INSERT INTO `tabSessions` (sid, user, sessiondata, lastupdate) "
		"VALUES (%s, %s, '{}', " + ("DATE_SUB(NOW(), INTERVAL 1 DAY)" if stale else "NOW()") + ")",
		(stored_sid(sid), user),
	)


class ApprovalDrainSiteTests(ManagementTestCase):
	def test_drain_expires_outstanding_approvals_and_keeps_proposals(self) -> None:
		approved = self.approved()
		proposed = self.proposed()
		drained = management.drain_outstanding_approvals()
		self.assertIn(approved["proposal"], drained)
		self.assertNotIn(proposed["proposal"], drained)
		self.assertEqual(frappe.db.get_value(PROPOSAL, approved["proposal"], "status"), "expired")
		self.assertEqual(frappe.db.get_value(PROPOSAL, proposed["proposal"], "status"), "proposed")

	def test_drain_is_idempotent(self) -> None:
		self.approved()
		management.drain_outstanding_approvals()
		self.assertEqual(management.drain_outstanding_approvals(), [])

	def test_drained_approval_writes_one_audit_row_per_proposal(self) -> None:
		s = self.approved()
		management.drain_outstanding_approvals()
		rows = frappe.db.get_all(
			"AI Action Log",
			filters={"action": "management.approval_drained", "target_name": s["proposal"]},
			pluck="name",
		)
		self.assertEqual(len(rows), 1)


class ApproverBindingSiteTests(ManagementTestCase):
	def setUp(self) -> None:
		super().setUp()
		# The binding check reads only the session row, not roles, so the approver needs none here.
		self.user = self.residue.user("i6b-approver", [], keys=False).user
		self.raw_sid = unique("i6b-sid")
		self.addCleanup(
			lambda: frappe.db.sql("DELETE FROM `tabSessions` WHERE sid = %s", (stored_sid(self.raw_sid),))
		)

	def test_new_binding_verifies_against_the_stored_session_row(self) -> None:
		_insert_session(self.raw_sid, self.user)
		bound = management.bind_session_hash(self.raw_sid)
		self.assertTrue(management.approver_session_alive(self.user, bound))

	def test_logout_breaks_the_binding(self) -> None:
		_insert_session(self.raw_sid, self.user)
		bound = management.bind_session_hash(self.raw_sid)
		frappe.db.sql(
			"DELETE FROM `tabSessions` WHERE sid = %s", (stored_sid(self.raw_sid),)
		)  # delete_session
		self.assertFalse(management.approver_session_alive(self.user, bound))

	def test_idle_expiry_breaks_the_binding(self) -> None:
		_insert_session(self.raw_sid, self.user, stale=True)
		bound = management.bind_session_hash(self.raw_sid)
		self.assertFalse(management.approver_session_alive(self.user, bound))

	def test_revocation_breaks_the_binding(self) -> None:
		_insert_session(self.raw_sid, self.user)
		bound = management.bind_session_hash(self.raw_sid)
		frappe.db.sql(
			"DELETE FROM `tabSessions` WHERE user = %s", (self.user,)
		)  # clear_sessions / revocation
		self.assertFalse(management.approver_session_alive(self.user, bound))


class QueryDocMethodSiteTests(ManagementTestCase):
	def test_query_doc_method_on_a_protected_doctype_is_refused_as_post_is(self) -> None:
		self.assertIn("AI Action Log", PROTECTED_DOCTYPES)
		admin_like = self.residue.user(
			"i6b-sysman", ["System Manager"]
		)  # token auth: no cookie CSRF involved
		query = http("QUERY", PROTECTED_PATH, headers={**admin_like.auth, **self.residue.correlation("q")})
		post = http(
			"POST", PROTECTED_PATH, headers={**admin_like.auth, **self.residue.correlation("p")}, json_body={}
		)
		self.assertEqual(query.status, 403, query.body)
		self.assertEqual(query.status, post.status)


class AutomationGuardSiteTests(ManagementTestCase):
	def setUp(self) -> None:
		super().setUp()
		if not frappe.db.exists("DocType", "Automation Flow"):
			self.skipTest("Frappe v16.56.0 has no core Automation engine")

	def test_enabled_flow_on_an_acc_doctype_is_disabled_and_a_plain_one_is_kept(self) -> None:
		flow = frappe.get_doc(
			{
				"doctype": "Automation Flow",
				"title": unique("i6b-flow"),
				"document_type": "HD Ticket",
				"trigger_type": "Doc Created",
				"enabled": 0,
				"run_as": "Triggering User",
			}
		).insert(ignore_permissions=True)
		keep = frappe.get_doc(
			{
				"doctype": "Automation Flow",
				"title": unique("i6b-plain"),
				"document_type": "ToDo",
				"trigger_type": "Doc Created",
				"enabled": 0,
				"run_as": "Triggering User",
			}
		).insert(ignore_permissions=True)
		self.addCleanup(
			lambda: frappe.delete_doc("Automation Flow", flow.name, force=True, ignore_permissions=True)
		)
		self.addCleanup(
			lambda: frappe.delete_doc("Automation Flow", keep.name, force=True, ignore_permissions=True)
		)
		frappe.db.set_value("Automation Flow", flow.name, "enabled", 1)
		frappe.db.set_value("Automation Flow", keep.name, "enabled", 1)

		disabled = disable_flows_on_acc_doctypes()

		self.assertIn(f"Automation Flow: {flow.name}", disabled)
		self.assertNotIn(f"Automation Flow: {keep.name}", disabled)
		self.assertEqual(frappe.db.get_value("Automation Flow", flow.name, "enabled"), 0)
		self.assertTrue(
			str(frappe.db.get_value("Automation Flow", flow.name, "disabled_reason")).startswith(
				"ai_call_center: "
			)
		)
		self.assertEqual(frappe.db.get_value("Automation Flow", keep.name, "enabled"), 1)


class StudioAndAutomationDeniedForAiTests(ManagementTestCase):
	def test_ai_service_roles_get_403_on_automation_and_studio_doctypes(self) -> None:
		# decline_non_app_request refuses every native resource route for AI roles, so none of these doctypes is
		# reachable: the core Automation engine and Studio are unused for ACC principals.
		for role in (AI_RECEPTIONIST, AI_AUTOMATION):
			principal = self.residue.user(f"i6b-ai-{role.split()[-1]}", [role])
			for path in (
				"/api/resource/Automation Flow",
				"/api/resource/Studio App",
				"/api/resource/Studio Page",
			):
				with self.subTest(role=role, path=path):
					response = http("GET", path, headers={**principal.auth, **ACCEPT})
					self.assertEqual(response.status, 403, (path, response.body))
