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

from ai_call_center import management
from ai_call_center.automation_guard import (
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


class AutomationRunTimeRefusalSiteTests(ManagementTestCase):
	"""Run-time refusal (council C13 pattern): a write whose origin is a flow run or an Auto Repeat is refused on an ACC
	doctype or as an AI principal. Writes with no such origin, and automation writes on ordinary doctypes, are untouched."""

	def _refusals(self, doctype: str) -> list[dict]:
		return frappe.get_all(
			"AI Action Log",
			filters={"action": REFUSE_ACTION, "target_doctype": doctype},
			fields=["name", "reason", "result_code", "outcome"],
		)

	def _flow_run(self) -> None:
		frappe.flags.in_automation_run = True
		self.addCleanup(lambda: setattr(frappe.flags, "in_automation_run", False))

	def test_flow_run_write_to_an_audited_doctype_is_refused_with_an_audit_row(self) -> None:
		self._flow_run()
		before = len(self._refusals("Contact"))
		doc = frappe.get_doc({"doctype": "Contact", "first_name": unique("i6b-flow-contact")})
		with self.assertRaises(frappe.PermissionError):
			guard_automation_write(doc, "before_insert")
		rows = self._refusals("Contact")
		self.assertEqual(len(rows), before + 1)
		self.assertEqual(rows[-1]["outcome"], "denied")
		self.assertEqual(rows[-1]["reason"], "automation_flow:targets_acc_doctype")

	def test_flow_run_write_as_an_ai_principal_is_refused_on_any_doctype(self) -> None:
		self._flow_run()
		principal = self.residue.user("i6b-flow-ai", [AI_AUTOMATION])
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


class AutoRepeatSiteTests(ManagementTestCase):
	def setUp(self) -> None:
		super().setUp()
		if not frappe.db.exists("DocType", "Auto Repeat"):
			self.skipTest("Frappe v16.56.0 has no core Automation engine")

	def _repeat(self, reference: str) -> object:
		repeat = frappe.get_doc(
			{
				"doctype": "Auto Repeat",
				"reference_doctype": "ToDo",
				"reference_document": reference,
				"frequency": "Daily",
				"start_date": frappe.utils.add_days(frappe.utils.today(), -1),
			}
		).insert(ignore_permissions=True)
		self.addCleanup(
			lambda: frappe.delete_doc("Auto Repeat", repeat.name, force=True, ignore_permissions=True)
		)
		return repeat

	def _todo(self) -> str:
		todo = frappe.get_doc({"doctype": "ToDo", "description": unique("i6b-ar-src")}).insert(
			ignore_permissions=True
		)
		self.addCleanup(lambda: frappe.delete_doc("ToDo", todo.name, force=True, ignore_permissions=True))
		return todo.name

	def _copies(self, description: str) -> list[str]:
		return frappe.get_all("ToDo", filters={"description": description}, pluck="name")

	def test_auto_repeat_on_a_non_acc_doctype_is_unaffected(self) -> None:
		source = self._todo()
		description = frappe.db.get_value("ToDo", source, "description")
		repeat = self._repeat(source)
		refused_before = self._auto_repeat_refusals()
		flagged = flag_automation_rows()
		self.assertNotIn(f"Auto Repeat: {repeat.name}", flagged)
		repeat.create_documents()
		copies = self._copies(description)
		for name in copies:
			if name != source:
				self.addCleanup(frappe.delete_doc, "ToDo", name, force=True, ignore_permissions=True)
		self.assertEqual(len(copies), 2, copies)  # the source and its repeated copy
		self.assertEqual(frappe.db.get_value("Auto Repeat", repeat.name, "disabled"), 0)
		self.assertEqual(self._auto_repeat_refusals(), refused_before)

	def test_auto_repeat_owned_by_an_ai_principal_is_flagged_not_changed_and_its_write_is_refused(
		self,
	) -> None:
		source = self._todo()
		description = frappe.db.get_value("ToDo", source, "description")
		principal = self.residue.user("i6b-ar-ai", [AI_AUTOMATION])
		repeat = self._repeat(source)
		frappe.db.set_value("Auto Repeat", repeat.name, "owner", principal.user, update_modified=False)

		flagged = flag_automation_rows()
		self.assertIn(f"Auto Repeat: {repeat.name}", flagged)
		self.assertEqual(
			frappe.db.get_value("Auto Repeat", repeat.name, "disabled"), 0
		)  # migrate changes nothing

		# create_documents() itself stops earlier for an owner who cannot read the source, so the write guard is driven
		# with the marker make_new_document sets on the copy.
		copy = frappe.get_doc({"doctype": "ToDo", "description": description})
		copy.flags.updater_reference = {"doctype": "Auto Repeat", "docname": repeat.name}
		refused_before = self._auto_repeat_refusals()
		with self.assertRaises(frappe.PermissionError):
			guard_automation_write(copy, "before_insert")
		self.assertEqual(self._auto_repeat_refusals(), refused_before + 1)
		self.assertEqual(self._copies(description), [source])  # nothing was written

	def test_auto_repeat_copying_an_audited_doctype_is_refused(self) -> None:
		source = self._todo()
		repeat = self._repeat(source)
		doc = frappe.get_doc({"doctype": "Contact", "first_name": unique("i6b-ar-contact")})
		doc.flags.updater_reference = {"doctype": "Auto Repeat", "docname": repeat.name}
		with self.assertRaises(frappe.PermissionError):
			guard_automation_write(doc, "before_insert")

	def _auto_repeat_refusals(self) -> int:
		return len(
			frappe.get_all(
				"AI Action Log",
				filters={"action": REFUSE_ACTION, "reason": ["like", "auto_repeat:%"]},
				pluck="name",
			)
		)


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
		session = SimpleNamespace(user="i6b-cookie@example.test", data={"csrf_token": session_token})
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
