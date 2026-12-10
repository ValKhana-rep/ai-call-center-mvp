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

from types import SimpleNamespace
from unittest import mock

import frappe

from ai_call_center import automation_guard, boundary, management
from ai_call_center.automation_guard import (
	FLAG_ACTION,
	REFUSE_ACTION,
	flag_automation_rows,
	guard_automation_write,
)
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
		"VALUES (%s, %s, '{}', " + ("DATE_SUB(NOW(), INTERVAL 90 DAY)" if stale else "NOW()") + ")",
		(stored_sid(sid), user),
	)


def _remove_automation_audit(since: object) -> None:
	"""Audit rows of the automation guard (actor Administrator or an AI test user) written during a test."""
	frappe.db.rollback()
	frappe.db.sql(
		"DELETE FROM `tabAI Action Log` WHERE action IN %s AND creation >= %s",
		((FLAG_ACTION, REFUSE_ACTION), since),
	)
	frappe.db.commit()


class _AutomationAuditCase(ManagementTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.addCleanup(lambda: _remove_automation_audit(self.started))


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
		s = self.approved()
		# The web server committed the approval after this connection's snapshot began. The first run must still see it
		# (the drain commits before reading), so the second run proves idempotency instead of passing vacuously.
		self.assertIn(s["proposal"], management.drain_outstanding_approvals())
		self.assertEqual(management.drain_outstanding_approvals(), [])

	def test_drained_approval_writes_one_audit_row_per_proposal(self) -> None:
		s = self.approved()
		# The web server committed the approval after this connection's snapshot began, so a fresh snapshot is needed
		# to see it (a real before_migrate run starts in its own transaction).
		frappe.db.rollback()
		drained = management.drain_outstanding_approvals()
		self.assertIn(s["proposal"], drained)
		frappe.db.rollback()  # fresh snapshot: the drain committed in its own transactions
		rows = frappe.db.get_all(
			"AI Action Log",
			filters={"action": "management.approval_drained", "target_name": s["proposal"]},
			pluck="name",
		)
		self.assertEqual(len(rows), 1)

	def test_before_migrate_hook_keeps_uncommitted_pre_schema_writes(self) -> None:
		# Frappe runs before_migrate inside a transaction that already holds uncommitted inserts (sync_module_defs).
		# The hook must not roll them back: the marker stands in for such a row.
		s = self.approved()
		frappe.db.rollback()  # fresh snapshot, so the web-committed approval is visible
		marker = frappe.get_doc({"doctype": "ToDo", "description": unique("i6b-marker")})
		marker.insert(ignore_permissions=True)  # uncommitted
		self.addCleanup(self._remove_marker, marker.name)
		management.before_migrate_drain_approvals()
		frappe.db.rollback()  # whatever is still uncommitted is discarded now
		self.assertTrue(frappe.db.exists("ToDo", marker.name), "the drain discarded an uncommitted write")
		self.assertEqual(frappe.db.get_value(PROPOSAL, s["proposal"], "status"), "expired")
		rows = frappe.db.get_all(
			"AI Action Log",
			filters={"action": "management.approval_drained", "target_name": s["proposal"]},
			pluck="name",
		)
		self.assertEqual(len(rows), 1)

	def test_drain_after_manual_expiry_adds_no_rows(self) -> None:
		# Decision 13's manual expiry (#60) runs first; the drain backstop then finds nothing (OD-8 overlap).
		s = self.approved()
		frappe.db.rollback()
		previous = frappe.session.user
		frappe.set_user("Administrator")
		self.addCleanup(frappe.set_user, previous)
		result = management.expire_approved_before_migrate(confirm=True)
		self.assertIn(s["proposal"], result["expired"])
		self.assertEqual(management.drain_outstanding_approvals(), [])
		frappe.db.rollback()
		for action, expected in (("management.proposal_lapsed", 1), ("management.approval_drained", 0)):
			rows = frappe.db.get_all(
				"AI Action Log", filters={"action": action, "target_name": s["proposal"]}, pluck="name"
			)
			self.assertEqual(len(rows), expected, action)

	@staticmethod
	def _remove_marker(name: str) -> None:
		frappe.db.rollback()
		frappe.delete_doc("ToDo", name, ignore_permissions=True, force=True)
		frappe.db.commit()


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
		# A real protected record and a method that exists on every document (Document.add_comment, whitelisted):
		# Frappe resolves the method (404 "Method not found") before it checks permission, so a method the controller
		# lacks never reaches the refusal the POST is compared on. System Manager has read but not write on the log, so
		# the POST is a 403 (check_permission("write")) and the QUERY (mapped to "read" by Frappe) must be a 403 too.
		# log_action takes the correlation ID itself, not the header dict.
		seed_correlation = self.residue.correlation("seed")["X-Correlation-ID"]
		row = boundary.log_action(
			action="i6b.seed",
			result_code="ok",
			outcome="success",
			actor=admin_like.user,
			correlation_id=seed_correlation,
		)
		frappe.db.commit()
		path = f"/api/v2/document/AI Action Log/{row.name}/method/add_comment/"
		query = http("QUERY", path, headers={**admin_like.auth, **self.residue.correlation("q")})
		post = http("POST", path, headers={**admin_like.auth, **self.residue.correlation("p")}, json_body={})
		self.assertEqual(query.status, 403, query.body)
		self.assertEqual(query.status, post.status, post.body)


class AutomationGuardSiteTests(_AutomationAuditCase):
	def setUp(self) -> None:
		super().setUp()
		if not frappe.db.exists("DocType", "Automation Flow"):
			self.skipTest("Frappe v16.56.0 has no core Automation engine")

	def test_flow_on_an_acc_doctype_is_flagged_and_nothing_is_changed(self) -> None:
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
		reason_before = frappe.db.get_value("Automation Flow", flow.name, "disabled_reason")

		flagged = flag_automation_rows()

		self.assertIn(f"Automation Flow: {flow.name}", flagged)
		self.assertNotIn(f"Automation Flow: {keep.name}", flagged)
		# Owner policy: configuration is preserved. Both flows stay enabled and unchanged.
		self.assertEqual(frappe.db.get_value("Automation Flow", flow.name, "enabled"), 1)
		self.assertEqual(frappe.db.get_value("Automation Flow", flow.name, "disabled_reason"), reason_before)
		self.assertEqual(frappe.db.get_value("Automation Flow", keep.name, "enabled"), 1)
		audit = frappe.get_all(
			"AI Action Log",
			filters={"action": "automation.row_flagged", "target_name": flow.name},
			fields=["target_doctype", "result_code", "reason"],
		)
		self.assertEqual(len(audit), 1, audit)
		self.assertEqual(audit[0]["target_doctype"], "Automation Flow")
		self.assertEqual(audit[0]["result_code"], "flagged")
		self.assertFalse(
			frappe.get_all(
				"AI Action Log", filters={"action": "automation.row_flagged", "target_name": keep.name}
			)
		)


class AutomationRunTimeRefusalSiteTests(_AutomationAuditCase):
	"""Run-time refusal (council C13 pattern): a write whose origin is a flow run or an Auto Repeat is refused on an ACC
	doctype or as an AI principal. Writes with no such origin, and automation writes on ordinary doctypes, are untouched."""

	def _refusals(self, doctype: str) -> list[dict]:
		return frappe.get_all(
			"AI Action Log",
			filters={"action": REFUSE_ACTION, "target_doctype": doctype},
			fields=["name", "reason", "result_code", "outcome"],
		)

	def _flow_run(self) -> None:
		"""Mark the request as a flow run. Call it AFTER the fixtures: the marker applies to every write."""
		frappe.flags.in_automation_run = True
		self.addCleanup(lambda: setattr(frappe.flags, "in_automation_run", False))

	def test_flow_run_write_to_an_audited_doctype_is_refused_with_an_audit_row(self) -> None:
		before = len(self._refusals("Contact"))
		self._flow_run()
		doc = frappe.get_doc({"doctype": "Contact", "first_name": unique("i6b-flow-contact")})
		with self.assertRaises(frappe.PermissionError):
			guard_automation_write(doc, "before_insert")
		rows = self._refusals("Contact")
		self.assertEqual(len(rows), before + 1)
		self.assertEqual(rows[-1]["outcome"], "denied")
		self.assertEqual(rows[-1]["reason"], "automation_flow:targets_acc_doctype")

	def test_the_audit_row_write_of_the_app_is_not_refused_during_a_flow_run(self) -> None:
		self._flow_run()
		row = boundary.log_action(action="i6b.flow_audit", result_code="ok", outcome="success")
		self.assertTrue(row.name)
		self.addCleanup(
			lambda: frappe.db.sql("DELETE FROM `tabAI Action Log` WHERE action = %s", ("i6b.flow_audit",))
		)

	def test_flow_run_write_as_an_ai_principal_is_refused_on_any_doctype(self) -> None:
		principal = self.residue.user("i6b-flow-ai", [AI_AUTOMATION])
		self._flow_run()
		frappe.set_user(principal.user)
		self.addCleanup(frappe.set_user, "Administrator")
		doc = frappe.get_doc({"doctype": "ToDo", "description": unique("i6b-flow-todo")})
		with self.assertRaises(frappe.PermissionError):
			guard_automation_write(doc, "before_insert")

	def test_flow_run_write_by_a_human_on_an_ordinary_doctype_is_allowed(self) -> None:
		self._flow_run()
		doc = frappe.get_doc({"doctype": "ToDo", "description": unique("i6b-flow-ok")})
		guard_automation_write(doc, "before_insert")  # no raise

	def test_write_with_no_automation_origin_is_never_refused_here(self) -> None:
		doc = frappe.get_doc({"doctype": "Contact", "first_name": unique("i6b-plain-contact")})
		guard_automation_write(
			doc, "before_insert"
		)  # a plain write to an audited doctype: other guards decide

	def test_hook_is_registered_for_every_doctype(self) -> None:
		events = frappe.get_hooks("doc_events", app_name="ai_call_center")["*"]
		for event in ("before_insert", "validate", "on_trash"):
			self.assertIn("ai_call_center.automation_guard.guard_automation_write", events[event])


class AutoRepeatSiteTests(_AutomationAuditCase):
	"""The Auto Repeat origin marker (``doc.flags.updater_reference``, set by ``auto_repeat.make_new_document``) as the
	guard reads it. The repeat's owner is stubbed: an Auto Repeat row needs the reference doctype's ``auto_repeat``
	column, which stock ToDo lacks on Frappe v16.56.0."""

	def _copy(self, doctype: str, owner: str) -> tuple[object, object]:
		doc = frappe.get_doc({"doctype": doctype, "description": unique("i6b-ar")})
		doc.flags.updater_reference = {"doctype": "Auto Repeat", "docname": "AR-I6B"}
		return doc, mock.patch.object(automation_guard, "_auto_repeat_owner", return_value=owner)

	def _refusals(self) -> int:
		return len(
			frappe.get_all(
				"AI Action Log",
				filters={"action": REFUSE_ACTION, "reason": ["like", "auto_repeat:%"]},
				pluck="name",
			)
		)

	def test_auto_repeat_on_a_non_acc_doctype_with_a_human_owner_is_unaffected(self) -> None:
		doc, owner = self._copy("ToDo", "Administrator")
		before = self._refusals()
		with owner:
			guard_automation_write(doc, "before_insert")  # no raise
		self.assertEqual(self._refusals(), before)

	def test_auto_repeat_owned_by_an_ai_principal_is_refused_with_an_audit_row(self) -> None:
		principal = self.residue.user("i6b-ar-ai", [AI_AUTOMATION])
		doc, owner = self._copy("ToDo", principal.user)
		before = self._refusals()
		with owner, self.assertRaises(frappe.PermissionError):
			guard_automation_write(doc, "before_insert")
		self.assertEqual(self._refusals(), before + 1)

	def test_auto_repeat_copying_an_audited_doctype_is_refused(self) -> None:
		doc, owner = self._copy("Contact", "Administrator")
		with owner, self.assertRaises(frappe.PermissionError):
			guard_automation_write(doc, "before_insert")

	def test_auto_repeat_rows_are_flagged_not_changed(self) -> None:
		if not frappe.db.exists("DocType", "Auto Repeat"):
			self.skipTest("Frappe v16.56.0 has no core Automation engine")
		before = frappe.db.count("Auto Repeat", {"disabled": 1})
		flag_automation_rows()
		self.assertEqual(frappe.db.count("Auto Repeat", {"disabled": 1}), before)


class QueryCsrfSiteTests(ManagementTestCase):
	"""The cookie-session CSRF branch of ``boundary.refuse_query_doc_methods`` (the QUERY document method of v16.65)."""

	PATH = "/api/v2/document/ToDo/I6B-CSRF/method/get_title/"

	def _call(self, *, token: str | None, session_token: str = "good-csrf-token") -> None:
		from ai_call_center import boundary

		def header(name: str) -> str | None:
			if name == "Authorization":
				return None
			return token if name == boundary.CSRF_HEADER_NAME else None

		request = SimpleNamespace(method="QUERY", path=self.PATH, form={})
		# Shaped like the real session (a _dict with a cookie sid), so boundary._is_cookie_session takes the cookie path.
		session = frappe._dict(
			user="i6b-cookie@example.test",
			sid="i6b-cookie-sid-0123456789abcdef",
			data=frappe._dict(csrf_token=session_token),
		)
		with (
			mock.patch.object(frappe, "request", request, create=True),
			mock.patch.object(frappe, "session", session),
			mock.patch.object(frappe, "get_request_header", side_effect=header),
		):
			boundary.refuse_query_doc_methods(None)

	def test_cookie_session_without_the_csrf_token_is_refused(self) -> None:
		with self.assertRaises(frappe.PermissionError):
			self._call(token=None)

	def test_cookie_session_with_a_wrong_csrf_token_is_refused(self) -> None:
		with self.assertRaises(frappe.PermissionError):
			self._call(token="wrong")

	def test_non_ascii_csrf_header_is_refused_not_an_error(self) -> None:
		with self.assertRaises(frappe.PermissionError):
			self._call(token="tökén")

	def test_cookie_session_with_the_session_csrf_token_passes_the_check(self) -> None:
		self._call(token="good-csrf-token")  # no raise

	def test_http_query_doc_method_from_a_desk_cookie_without_csrf_is_403(self) -> None:
		_principal, desk = self.desk("i6b-csrf", ["System Manager"])
		cookie_only = {"Cookie": desk["Cookie"]}
		response = http("QUERY", self.PATH, headers={**cookie_only, **ACCEPT})
		self.assertEqual(response.status, 403, response.body)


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
