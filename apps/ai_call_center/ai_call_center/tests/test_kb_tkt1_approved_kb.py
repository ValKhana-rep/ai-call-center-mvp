"""KB-TKT chunk KB-1 proofs: current-approved-revision KB (OC-14, K1), approval-field protection,
outbound Helpdesk email off (K3) and the Customer <-> HD Customer sync interop (K2).

Expected values are literals from docs/12 "KB article approval (KB-TKT, OC-14)" (E-14), never the
production constants. ``TestApprovedRevision`` and ``TestApprovalProtection`` commit (every HTTP
request runs on its own DB connection, tests/support.py) and remove what they created: their own
``fnd02``-prefixed articles (raw delete + Version rows), the audit rows naming those articles, and
the users/audit rows tracked by ``Residue``. The seeded articles are only read. The setup and interop
classes run in-process and roll back.

AI role holders (``AI Receptionist``, ``AI Trusted Runtime``) never reach the approval guard or the
permission layer over HTTP: the central request gate (``boundary.decline_non_app_request``) answers every
native request of theirs with 403 ``PermissionError`` before dispatch (``_gate_declined`` asserts that and
the ``permission_denied`` row it leaves on ``HD Article``). What the gate replaced - the permission-layer
refusal with its recorded denial and the approver check for an AI role holder that also holds an approver
role - is proven by the two ``..._in_process`` tests of ``TestApprovalProtection``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import frappe
from frappe.defaults import clear_defaults_cache
from frappe.tests.utils import FrappeTestCase

from ai_call_center import kb_approval, kb_tkt_setup
from ai_call_center.boundary import AI_RECEPTIONIST, AI_TRUSTED_RUNTIME
from ai_call_center.tests.support import assert_native_mcp_refused, error_type, http, unique
from ai_call_center.tests.test_boundary import BoundaryTestCase

SEARCH = "/api/method/ai_call_center.api.kb.search_kb"
SET_VALUE = "/api/method/frappe.client.set_value"
MCP = "/api/v2/mcp"
ARTICLE = "HD Article"
# docs/12 "KB article approval": field names and audit vocabulary (literal copies).
APPROVE, REVOKE = "ai_kb_approve", "ai_kb_revoke"
HASH, BY, ON = "ai_kb_approved_hash", "ai_kb_approved_by", "ai_kb_approved_on"
APPROVED = "kb.article_approved"
REVOKED = "kb.article_approval_revoked"
INVALIDATED = "kb.article_approval_invalidated"
REFUSED = "kb_approval_refused"
FORGE = "approval_fields_write"
NOT_APPROVER = "approval_action_not_authorized"
SEEDED_PUBLISHED = ("Demo Clinic: Hours and Location", "Demo Clinic: Appointment Policy")
SEEDED_DRAFT = "Demo Clinic: Draft Seasonal Notice"


class KBTestCase(BoundaryTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.articles: list[str] = []
		self.addCleanup(self._remove_articles)
		self.ai = self.residue.user("ai", [AI_RECEPTIONIST])
		self.agent = self.residue.user("agent", ["Agent"])
		self.approver = self.residue.user("approver", ["Agent", "Agent Manager"])
		self.sysmgr = self.residue.user("sysmgr", ["System Manager"])

	def _remove_articles(self) -> None:
		frappe.db.rollback()
		names = tuple(self.articles) or ("",)
		frappe.db.sql(
			"DELETE FROM `tabAI Action Log` WHERE target_doctype = %s AND target_name IN %s", (ARTICLE, names)
		)
		frappe.db.sql("DELETE FROM `tabVersion` WHERE ref_doctype = %s AND docname IN %s", (ARTICLE, names))
		frappe.db.sql("DELETE FROM `tabHD Article` WHERE name IN %s OR title LIKE %s", (names, "fnd02-%"))
		frappe.db.commit()

	def article(self, *, status: str = "Published") -> tuple[str, str]:
		"""A committed test article (no approval); returns (name, unique marker in title and content)."""
		marker = unique("kb")
		doc = frappe.get_doc(
			{
				"doctype": ARTICLE,
				"title": marker,
				"content": f"<p>{marker} original text</p>",
				"status": status,
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.articles.append(doc.name)
		return doc.name, marker

	def set_values(self, principal: Any, name: str, values: dict[str, Any], label: str = "set") -> Any:
		corr = self.residue.correlation(label)
		data = {"doctype": ARTICLE, "name": name, "fieldname": json.dumps(values)}
		response = http("POST", SET_VALUE, headers={**principal.auth, **corr}, data=data)
		return response, corr["X-Correlation-ID"]

	def approve(self, name: str, principal: Any = None) -> str:
		response, corr = self.set_values(principal or self.approver, name, {APPROVE: 1}, "approve")
		self.assertEqual(response.status, 200, response.body)
		return corr

	def search(self, query: str, principal: Any = None) -> list[dict[str, Any]]:
		principal = principal or self.ai
		headers = dict(principal.auth)
		if principal is self.ai:
			# INTEGRATION (SEC-02b, S6): search_kb is session=AI_REQUIRED, so the AI principal presents
			# an AI Session; staff callers present none.
			if not hasattr(self, "_ai_session"):
				self._ai_session = self.residue.ai_session(self.ai)
			headers.update(self._ai_session)
		response = http("GET", SEARCH, headers=headers, query={"query": query})
		self.assertEqual(response.status, 200, response.body)
		return response.message["data"]["items"]

	@contextmanager
	def as_user(self, user: str) -> Iterator[None]:
		"""Run in-process as ``user`` (a committed principal) with a clean ``ai_protected_denial``; the denial a
		guard recorded is what ``boundary.after_request`` turns into the audit row of an HTTP request."""
		frappe.db.rollback()
		frappe.set_user(user)
		frappe.local.ai_protected_denial = None
		try:
			yield
		finally:
			frappe.set_user("Administrator")
			frappe.local.ai_protected_denial = None
			frappe.db.rollback()

	def take_denial(self) -> Any:
		recorded = getattr(frappe.local, "ai_protected_denial", None)
		frappe.local.ai_protected_denial = None
		return recorded

	def stored(self, name: str) -> Any:
		frappe.db.rollback()
		fields = ["title", "content", "status", APPROVE, REVOKE, HASH, BY, ON]
		return frappe.db.get_value(ARTICLE, name, fields, as_dict=True)

	def kb_rows(self, name: str, action: str) -> list[Any]:
		frappe.db.rollback()
		return frappe.get_all(
			"AI Action Log",
			filters={"target_doctype": ARTICLE, "target_name": name, "action": action},
			fields=["*"],
		)


class TestApprovedRevision(KBTestCase):
	"""OC-14 / K1 / E2E-01 / E2E-02: only the current approved revision of a published article."""

	def test_content_hash_definition_and_sql_twin(self) -> None:
		cases = (
			(
				"Hours & ☕ \U0001f600",
				"<p>Open 09:00</p>",
				"82bba79730c6cdfb815184e5e4b5e6129a97ef49143c840f29497ced8c8178ae",
			),
			("", "", "ba768b331fd86cec803be04e56ab2b3d4c0e98ef4ee4fcd4e72ad7cce61a1d1f"),
			("ab", "c", "744931702c0ccc8206b265f934aba523cea2d969112daa8f14bed36454c6b749"),
			("a", "bc", "fac4d75282e3de358e8a42f2e1166bfe879257cdfb0961daf46b42003058b1a8"),
		)
		for title, content, expected in cases:
			self.assertEqual(kb_approval.content_hash(title, content), expected)
			sql = frappe.db.sql(
				f"SELECT {kb_approval.SQL_CONTENT_HASH} FROM (SELECT %s AS `title`, %s AS `content`) AS t",
				(title, content),
			)[0][0]
			self.assertEqual(sql, expected, (title, content))
		self.assertEqual(kb_approval.content_hash(None, None), cases[1][2])

	def test_override_and_custom_fields_installed(self) -> None:
		# The map is shared with the booking guard (Appointment): pin the HD Article entry exactly.
		overrides = frappe.get_hooks("override_doctype_class", app_name="ai_call_center")
		self.assertEqual(overrides[ARTICLE], ["ai_call_center.kb_approval.AIApprovedHDArticle"])
		self.assertEqual(overrides["Appointment"], ["ai_call_center.booking_guard.GuardedAppointment"])
		# Exact map: a third controller override (or a swapped class) must fail, not pass by membership.
		self.assertEqual(
			overrides,
			{
				"Appointment": ["ai_call_center.booking_guard.GuardedAppointment"],
				"HD Article": ["ai_call_center.kb_approval.AIApprovedHDArticle"],
				"FCRM Settings": ["ai_call_center.upstream_guard.GuardedFCRMSettings"],
				"ERPNext CRM Settings": ["ai_call_center.upstream_guard.GuardedERPNextCRMSettings"],
			},
		)
		self.assertIsInstance(frappe.get_doc(ARTICLE, SEEDED_PUBLISHED[0]), kb_approval.AIApprovedHDArticle)
		meta = frappe.get_meta(ARTICLE)
		for fieldname in (HASH, BY, ON):
			self.assertEqual(meta.get_field(fieldname).read_only, 1, fieldname)
			self.assertEqual(meta.get_field(fieldname).no_copy, 1, fieldname)
		for fieldname in (APPROVE, REVOKE):
			self.assertEqual(meta.get_field(fieldname).fieldtype, "Check", fieldname)

	def test_seeded_published_articles_are_approved_once(self) -> None:
		for name in SEEDED_PUBLISHED:
			row = self.stored(name)
			self.assertEqual(row[HASH], kb_approval.content_hash(row.title, row.content), name)
			self.assertEqual(row[BY], "Administrator")
		self.assertFalse(self.stored(SEEDED_DRAFT)[HASH])
		self.assertEqual({item["title"] for item in self.search("Demo Clinic")}, set(SEEDED_PUBLISHED))
		# seed_approvals approves an untouched published article once, never one staff decided on.
		fresh, _ = self.article()
		decided, _ = self.article()
		draft, _ = self.article(status="Draft")
		self.approve(decided)
		response, _ = self.set_values(self.approver, decided, {REVOKE: 1}, "revoke")
		self.assertEqual(response.status, 200, response.body)
		frappe.db.rollback()
		self.assertEqual(kb_approval.seed_approvals([fresh, decided, draft]), [fresh])
		frappe.db.commit()
		self.assertEqual(kb_approval.seed_approvals([fresh, decided, draft]), [])
		self.assertIsNone(self.stored(decided)[HASH])

	def test_publish_edit_reapprove_read(self) -> None:
		"""OC-14: edited text is never returned before reapproval; afterwards the new text is."""
		name, marker = self.article()
		self.assertEqual(self.search(marker), [])  # published but never approved
		corr = self.approve(name)
		[item] = self.search(marker)
		self.assertEqual((item["article_id"], item["title"]), (name, marker))
		self.assertIn("original text", item["excerpt"])
		self.assertEqual([i["article_id"] for i in self.search(marker, self.agent)], [name])  # staff
		row = self.stored(name)
		self.assertEqual((row[APPROVE], row[BY]), (0, self.approver.user))  # action box never stored
		self.assertEqual(row[HASH], kb_approval.content_hash(row.title, row.content))
		[audit] = self.kb_rows(name, APPROVED)
		self.assertEqual((audit.actor, audit.correlation_id), (self.approver.user, corr))
		self.assertEqual(audit.outcome, "success")

		# The Helpdesk agent UI edit path (frappe.client.set_value with title + content).
		edited = {"title": f"{marker} v2", "content": f"<p>{marker} edited text</p>"}
		response, _ = self.set_values(self.agent, name, edited, "edit")
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(self.search(marker), [])  # neither the old nor the new text
		self.assertEqual(self.search(f"{marker} edited"), [])
		row = self.stored(name)
		self.assertEqual((row[HASH], row[BY], row[ON]), (None, None, None))
		[invalidated] = self.kb_rows(name, INVALIDATED)
		self.assertEqual((invalidated.actor, invalidated.reason), (self.agent.user, "content_changed"))

		self.approve(name)
		[item] = self.search(marker)
		self.assertEqual(item["title"], f"{marker} v2")
		self.assertIn("edited text", item["excerpt"])
		self.assertNotIn("original text", item["excerpt"])

	def test_unpublish_archive_and_revoke_remove_from_results(self) -> None:
		"""E2E-02: an approved article that is unpublished, archived or revoked is never returned."""
		name, marker = self.article()
		self.approve(name)
		self.assertEqual(len(self.search(marker)), 1)
		for status in ("Draft", "Archived"):
			response, _ = self.set_values(self.agent, name, {"status": status}, status)
			self.assertEqual(response.status, 200, response.body)
			self.assertEqual(self.search(marker), [], status)
			self.assertIsNone(self.stored(name)[HASH], status)
			# Approve is refused while not Published (validation error; nothing written).
			response, _ = self.set_values(self.approver, name, {APPROVE: 1}, "approve-unpublished")
			self.assertGreaterEqual(response.status, 400, response.body)
			self.assertIsNone(self.stored(name)[HASH])
			# Republishing does not restore the approval.
			response, _ = self.set_values(self.agent, name, {"status": "Published"}, "republish")
			self.assertEqual(response.status, 200, response.body)
			self.assertEqual(self.search(marker), [], status)
			self.approve(name)
			self.assertEqual(len(self.search(marker)), 1)
		reasons = sorted(row.reason for row in self.kb_rows(name, INVALIDATED))
		self.assertEqual(reasons, ["status_not_published", "status_not_published"])

		response, _ = self.set_values(self.approver, name, {REVOKE: 1}, "revoke")
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(self.search(marker), [])
		row = self.stored(name)
		self.assertEqual((row[HASH], row[REVOKE]), (None, 0))
		self.assertEqual(len(self.kb_rows(name, REVOKED)), 1)

	def test_raw_database_edits_are_never_returned(self) -> None:
		"""Controller-bypassing writes (E-11) change the text but not the approved hash."""
		name, marker = self.article()
		self.approve(name)
		frappe.db.rollback()
		frappe.db.set_value(ARTICLE, name, "content", f"<p>{marker} raw edit</p>", update_modified=False)
		frappe.db.commit()
		self.assertEqual(self.search(marker), [])
		original = {"content": f"<p>{marker} original text</p>", "title": f"{marker}!"}
		frappe.db.set_value(ARTICLE, name, original)
		frappe.db.commit()
		self.assertEqual(self.search(marker), [])

	def test_desk_form_approve_then_edit(self) -> None:
		"""The Desk approve action: the form's savedocs round-trip (approval fields posted unchanged)."""
		name, marker = self.article()

		def savedocs(changes: dict[str, Any]) -> Any:
			frappe.db.rollback()
			doc = frappe.get_doc(ARTICLE, name).as_dict()
			doc.update(changes)
			return http(
				"POST",
				"/api/method/frappe.desk.form.save.savedocs",
				headers={**self.sysmgr.auth, **self.residue.correlation("desk")},
				data={"doc": frappe.as_json(doc), "action": "Save"},
			)

		response = savedocs({APPROVE: 1})
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(self.stored(name)[BY], self.sysmgr.user)
		self.assertEqual(len(self.search(marker)), 1)
		response = savedocs({"title": f"{marker} renamed"})  # approval fields posted back unchanged
		self.assertEqual(response.status, 200, response.body)
		self.assertIsNone(self.stored(name)[HASH])
		self.assertEqual(self.search(marker), [])


class TestApprovalProtection(KBTestCase):
	"""K1 + docs/12 §6 E-03/E-05/E-06/E-10: nobody forges the approval fields; only approvers approve
	or revoke; every refusal writes nothing and leaves exactly one durable denial row."""

	def _refused(
		self,
		headers: dict[str, str],
		actor: str,
		method: str,
		path: str,
		*,
		status: int = 403,
		name: str | None = None,
		result_code: str = REFUSED,
		reason: str | None = None,
		**kwargs: Any,
	) -> None:
		corr = self.residue.correlation("kbdeny")
		response = http(method, path, headers={**headers, **corr}, **kwargs)
		self.assertEqual(response.status, status, (path, response.body))
		if path == MCP and status == 200:
			self.assertTrue(response.body["result"].get("isError"), response.body)  # tool error
		if path.endswith("bulk_update"):
			self.assertTrue(response.message["failed_docs"], response.body)  # swallowed refusal
		row = self.assertOneDenialRow(
			corr["X-Correlation-ID"],
			actor=actor,
			outcome="denied",
			result_code=result_code,
			target_doctype=ARTICLE,
		)
		if name:
			self.assertEqual(row.target_name, name, path)
		if reason:
			self.assertEqual(row.reason, reason, path)

	def _gate_declined(
		self,
		headers: dict[str, str],
		actor: str,
		method: str,
		path: str,
		*,
		name: str | None = None,
		**kwargs: Any,
	) -> Any:
		"""A native request of an AI role holder: declined by the central request gate
		(``boundary.decline_non_app_request``) before the permission layer or any ``kb_approval`` guard runs.
		Always HTTP 403 ``PermissionError`` (``bulk_update`` and the MCP transport included, which answer other
		callers 200) with no handler result in the body, and exactly one ``native_request`` /
		``permission_denied`` / ``native_permission_layer`` row on ``HD Article`` from ``after_request``
		(``HD Article`` is an audited DocType), naming ``name`` when the request carries one."""
		corr = self.residue.correlation("kbgate")
		response = http(method, path, headers={**headers, **corr}, **kwargs)
		where = (actor, method, path, response.body)
		self.assertEqual(response.status, 403, where)
		self.assertEqual(error_type(response.body), "PermissionError", where)
		self.assertNotIn("failed_docs", str(response.body), where)
		row = self.assertOneDenialRow(
			corr["X-Correlation-ID"],
			actor=actor,
			action="native_request",
			outcome="denied",
			result_code="permission_denied",
			reason="native_permission_layer",
			target_doctype=ARTICLE,
		)
		self.assertEqual(row.target_name or None, name, where)
		return response

	def _write_paths(self, name: str, values: dict[str, Any]) -> list[tuple[str, str, dict, int, Any]]:
		"""Every native write path in scope: (method, path, request kwargs, status, target name)."""
		frappe.db.rollback()
		doc = frappe.get_doc(ARTICLE, name).as_dict()
		doc.update(values)
		new_doc = {
			"doctype": ARTICLE,
			"title": unique("kbforge"),
			"content": "<p>x</p>",
			"status": "Published",
			**values,
		}
		bulk = [{"doctype": ARTICLE, "docname": name, **values}]
		return [
			("PUT", f"/api/resource/{ARTICLE}/{name}", {"json_body": values}, 403, name),
			("PATCH", f"/api/v2/document/{ARTICLE}/{name}", {"json_body": values}, 403, name),
			(
				"POST",
				SET_VALUE,
				{"data": {"doctype": ARTICLE, "name": name, "fieldname": json.dumps(values)}},
				403,
				name,
			),
			("POST", "/api/method/frappe.client.save", {"data": {"doc": frappe.as_json(doc)}}, 403, name),
			(
				"POST",
				"/api/method/frappe.desk.form.save.savedocs",
				{"data": {"doc": frappe.as_json(doc), "action": "Save"}},
				403,
				name,
			),
			("POST", f"/api/resource/{ARTICLE}", {"json_body": new_doc}, 403, None),
			(
				"POST",
				"/api/method/frappe.client.insert",
				{"data": {"doc": frappe.as_json(new_doc)}},
				403,
				None,
			),
			(
				"POST",
				"/api/method/frappe.client.bulk_update",
				{"data": {"docs": frappe.as_json(bulk)}},
				200,
				name,
			),
		]

	def _mcp_update(self, name: str, data: dict[str, Any]) -> dict[str, Any]:
		previous = frappe.db.get_single_value("System Settings", "enable_mcp")

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_single_value("System Settings", "enable_mcp", previous)
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.set_single_value("System Settings", "enable_mcp", 1)
		frappe.db.commit()
		return {
			"json_body": {
				"jsonrpc": "2.0",
				"id": 1,
				"method": "tools/call",
				"params": {
					"name": "update_document",
					"arguments": {"doctype": ARTICLE, "name": name, "data": data},
				},
			}
		}

	def test_nobody_can_forge_approval_fields(self) -> None:
		"""Agent, approver, System Manager and Administrator: every native write path is refused."""
		name, marker = self.article()
		frappe.db.rollback()
		current = frappe.get_doc(ARTICLE, name)
		forged = {
			HASH: kb_approval.content_hash(current.title, current.content),  # the realistic forgery
			BY: self.approver.user,
			ON: "2026-12-01 10:00:00",
		}
		principals = (
			(self.agent.auth, self.agent.user),
			(self.approver.auth, self.approver.user),
			(self.sysmgr.auth, self.sysmgr.user),
			(self.admin_auth(), "Administrator"),
		)
		for headers, actor in principals:
			for field in (HASH, BY, ON):  # any single approval field is refused
				method, path, kwargs, status, target = self._write_paths(name, {field: forged[field]})[0]
				self._refused(
					headers, actor, method, path, status=status, name=target, reason=FORGE, **kwargs
				)
			for method, path, kwargs, status, target in self._write_paths(name, forged):
				self._refused(
					headers, actor, method, path, status=status, name=target, reason=FORGE, **kwargs
				)
		# A desk agent reaches no native MCP tool (I3): the default-deny gate refuses the document tool before the write.
		mcp = self._mcp_update(name, {HASH: forged[HASH]})
		corr = self.residue.correlation("kbmcp")
		response = http("POST", MCP, headers={**self.agent.auth, "Accept": "application/json", **corr}, **mcp)
		assert_native_mcp_refused(self, response, corr["X-Correlation-ID"], self.agent.user)

		row = self.stored(name)
		self.assertEqual((row[HASH], row[BY], row[ON]), (None, None, None))
		self.assertEqual(self.search(marker), [])
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(ARTICLE, {"title": ["like", "fnd02-kbforge-%"]}), 0)

	def test_forged_clear_of_an_approval_is_refused(self) -> None:
		name, marker = self.article()
		self.approve(name)
		for headers, actor in ((self.agent.auth, self.agent.user), (self.admin_auth(), "Administrator")):
			for method, path, kwargs, status, target in self._write_paths(name, {HASH: ""})[:3]:
				self._refused(
					headers, actor, method, path, status=status, name=target, reason=FORGE, **kwargs
				)
		self.assertEqual(len(self.search(marker)), 1)  # the approval is intact

	def test_only_approvers_can_approve_or_revoke(self) -> None:
		"""A desk agent and Administrator are refused by the approval guard itself (``approval_action_not_authorized``).
		A holder of an AI role is not: even with ``System Manager`` it is declined over HTTP by the central
		request gate (403 ``PermissionError``, ``permission_denied`` row) before the guard runs, so the
		guard's own refusal of an AI role holder that also holds an approver role is proven in-process by
		``test_ai_role_holder_with_an_approver_role_is_refused_approve_and_revoke_in_process``."""
		name, marker = self.article()
		ai_staff = self.residue.user("aistaff", [AI_RECEPTIONIST, "System Manager"])  # an AI principal
		for headers, actor in (
			(self.agent.auth, self.agent.user),
			(self.admin_auth(), "Administrator"),
		):
			for action in (APPROVE, REVOKE):
				self._refused(
					headers,
					actor,
					"POST",
					SET_VALUE,
					name=name,
					reason=NOT_APPROVER,
					data={"doctype": ARTICLE, "name": name, "fieldname": action, "value": 1},
				)
		for action in (APPROVE, REVOKE):
			self._gate_declined(
				ai_staff.auth,
				ai_staff.user,
				"POST",
				SET_VALUE,
				name=name,
				data={"doctype": ARTICLE, "name": name, "fieldname": action, "value": 1},
			)
		self.assertIsNone(self.stored(name)[HASH])
		self.assertEqual(self.search(marker), [])
		self.approve(name, self.sysmgr)  # System Manager is an approver too
		self.assertEqual(len(self.search(marker)), 1)

	def test_ai_role_holder_with_an_approver_role_is_refused_approve_and_revoke_in_process(self) -> None:
		"""``kb_approval.check`` refuses approve and revoke by a holder of ``AI Receptionist`` or
		``AI Trusted Runtime`` even when it also holds an approver role (``System Manager`` / ``Agent Manager``):
		``KBApprovalDenied`` (``approval_action_not_authorized``, ``kb_approval_refused`` on the article) from the
		real controller, nothing written. Over HTTP such a caller never reaches this check (the request gate
		declines first, see ``test_only_approvers_can_approve_or_revoke``), so the guard is exercised in-process
		with ``ignore_permissions`` (the permission layer would otherwise not be the layer under test).
		``NOT_APPROVER`` for callers the gate does not decline stays covered over HTTP (agent, Administrator)."""
		name, marker = self.article()
		holders = (
			self.residue.user("aistaff", [AI_RECEPTIONIST, "System Manager"]),
			self.residue.user("rtstaff", [AI_TRUSTED_RUNTIME, "Agent Manager"], ai_with_desk_role=True),
		)
		expected = {
			"doctype": ARTICLE,
			"name": name,
			"result_code": REFUSED,
			"reason": NOT_APPROVER,
			"fields": None,
		}
		for holder in holders:
			self.assertTrue(kb_approval.APPROVER_ROLES & set(frappe.get_roles(holder.user)), holder.user)
			self.assertFalse(kb_approval.is_approver(holder.user), holder.user)
			for action in (APPROVE, REVOKE):
				with self.subTest((holder.user, action)), self.as_user(holder.user):
					article = frappe.get_doc(ARTICLE, name)
					article.set(action, 1)
					with self.assertRaises(kb_approval.KBApprovalDenied):
						article.save(ignore_permissions=True)
					self.assertEqual(self.take_denial(), expected)
		self.assertTrue(kb_approval.is_approver(self.sysmgr.user))  # the same check accepts an approver
		row = self.stored(name)
		self.assertEqual((row[HASH], row[BY], row[ON]), (None, None, None))
		self.assertEqual(self.search(marker), [])

	def test_ai_principal_native_writes_denied_and_audited(self) -> None:
		"""The AI principal holds no Helpdesk role: over HTTP every native write on HD Article (incl. the
		``bulk_update`` that answers staff 200 with the error in the body, and the MCP transport) is declined by
		the central request gate - HTTP 403 ``PermissionError`` for both AI roles, one ``permission_denied`` row
		naming the article - before the permission layer is consulted. The permission-layer refusal the gate
		replaced, including its recorded denial where ``bulk_update`` swallows the error, is proven in-process
		by ``test_ai_role_holders_native_writes_are_refused_by_the_permission_layer_in_process``."""
		name, marker = self.article()
		runtime = self.residue.user("runtime", [AI_TRUSTED_RUNTIME])
		forged = {HASH: "f" * 64, APPROVE: 1, "content": "<p>forged</p>"}
		mcp = self._mcp_update(name, forged)
		for who in (self.ai, runtime):
			for method, path, kwargs, _status, target in self._write_paths(name, forged):
				with self.subTest((who.user, method, path)):
					self._gate_declined(who.auth, who.user, method, path, name=target, **kwargs)
			with self.subTest((who.user, "MCP")):
				headers = {**who.auth, "Accept": "application/json"}
				self._gate_declined(headers, who.user, "POST", MCP, name=name, **mcp)
		row = self.stored(name)
		self.assertEqual((row[HASH], row.content), (None, f"<p>{marker} original text</p>"))
		self.assertEqual(self.search(marker), [])

	def test_ai_role_holders_native_writes_are_refused_by_the_permission_layer_in_process(self) -> None:
		"""The permission-layer refusals of ``HD Article`` writes by both AI roles, in-process: ``set_value`` (the
		``Document.save`` path every REST, v2, ``client.save`` and ``savedocs`` write ends in), an insert and
		``bulk_update`` (whose error is swallowed into a ``failed_docs`` entry) each raise or fail and leave the
		denial that ``AIApprovedHDArticle.check_permission`` records (``permission_denied`` /
		``native_permission_layer`` on the article); neither role may read or write the article natively. Nothing
		is written. Over HTTP the request gate answers first (``test_ai_principal_native_writes_denied_and_audited``)."""
		name, marker = self.article()
		runtime = self.residue.user("runtime", [AI_TRUSTED_RUNTIME])
		forged = {HASH: "f" * 64, APPROVE: 1, "content": "<p>forged</p>"}
		bulk = json.dumps([{"doctype": ARTICLE, "docname": name, **forged}])
		denied = {
			"doctype": ARTICLE,
			"name": name,
			"result_code": "permission_denied",
			"reason": "native_permission_layer",
			"fields": None,
		}
		for holder in (self.ai, runtime):
			with self.as_user(holder.user):
				with self.assertRaises(frappe.PermissionError):
					frappe.client.set_value(ARTICLE, name, json.dumps(forged))
				self.assertEqual(self.take_denial(), denied)
				failed = frappe.client.bulk_update(bulk)["failed_docs"]
				self.assertEqual(len(failed), 1)
				self.assertEqual(self.take_denial(), denied)
				new = frappe.get_doc(
					{
						"doctype": ARTICLE,
						"title": unique("kbforge"),
						"content": "<p>x</p>",
						"status": "Published",
					}
				)
				with self.assertRaises(frappe.PermissionError):
					new.insert()
				self.assertEqual(self.take_denial(), {**denied, "name": None})
				for ptype in ("read", "write"):
					self.assertFalse(frappe.has_permission(ARTICLE, ptype, doc=name, user=holder.user), ptype)
		row = self.stored(name)
		self.assertEqual((row[HASH], row.content), (None, f"<p>{marker} original text</p>"))
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(ARTICLE, {"title": ["like", "fnd02-kbforge-%"]}), 0)

	def test_ai_principal_has_no_native_read_of_articles(self) -> None:
		"""P3 (a): the AI principal holds no role with native read on HD Article, so a draft (or any
		article) is not readable through REST, v2 or ``frappe.client`` either; ``kb.search_kb`` is its only
		read path and returns the approved current revision only. Over HTTP both AI roles are declined by the
		central request gate (403 ``PermissionError``, one audit row on ``HD Article``, no article text in the
		body); the absence of a native read permission itself is asserted in-process in
		``test_ai_role_holders_native_writes_are_refused_by_the_permission_layer_in_process``."""
		draft, draft_marker = self.article(status="Draft")
		_unapproved, unapproved_marker = self.article()
		runtime = self.residue.user("runtime", [AI_TRUSTED_RUNTIME])
		for who in (self.ai, runtime):
			for method, path, kwargs, target in (
				("GET", f"/api/resource/{ARTICLE}/{draft}", {}, draft),
				("GET", f"/api/resource/{ARTICLE}", {"query": {"fields": '["name","content"]'}}, None),
				("GET", f"/api/v2/document/{ARTICLE}/{draft}", {}, draft),
				(
					"GET",
					"/api/method/frappe.client.get",
					{"query": {"doctype": ARTICLE, "name": draft}},
					draft,
				),
				("GET", "/api/method/frappe.client.get_list", {"query": {"doctype": ARTICLE}}, None),
			):
				with self.subTest((who.user, path)):
					response = self._gate_declined(who.auth, who.user, method, path, name=target, **kwargs)
					self.assertNotIn(draft_marker, str(response.body))  # no article text in the refusal
		self.assertEqual(self.search(draft_marker), [])
		self.assertEqual(self.search(unapproved_marker), [])


class TestKBTKTSiteSetup(FrappeTestCase):
	"""K2/K3 seed state (in-process, rolled back)."""

	def setUp(self) -> None:
		frappe.set_user("Administrator")
		commit_patch = patch.object(type(frappe.local.db), "commit", lambda *a, **k: None)
		commit_patch.start()
		self.addCleanup(commit_patch.stop)

	def tearDown(self) -> None:
		frappe.db.rollback()
		clear_defaults_cache("__default")

	def test_helpdesk_outbound_emails_are_off(self) -> None:
		switches = (
			"send_acknowledgement_email",
			"enable_email_ticket_feedback",
			"enable_reply_email_to_agent",
			"enable_reply_email_via_agent",
		)
		self.assertEqual(kb_tkt_setup.OUTBOUND_EMAIL_SWITCHES, switches)
		for switch in switches:
			self.assertEqual(frappe.db.get_single_value("HD Settings", switch), 0, switch)
		frappe.db.set_single_value("HD Settings", "send_acknowledgement_email", 1)
		kb_tkt_setup.ensure_outbound_email_off()  # what every migrate runs
		self.assertEqual(frappe.db.get_single_value("HD Settings", "send_acknowledgement_email"), 0)

	def test_customer_sync_enabled_once_by_seed(self) -> None:
		# (i) Fresh install: enabled, marker set, and seeded Customers linked.
		self.assertEqual(frappe.db.get_single_value("ERPNext HD Settings", "enabled"), 1)
		self.assertEqual(frappe.db.get_default("ai_call_center_customer_sync_done"), "1")
		self.assertTrue(frappe.get_meta("Customer").has_field("hd_customer"))
		for customer in ("Demo Clinic - Patient A", "Demo Clinic - Patient B", "Demo Clinic - Patient C"):
			hd_customer = frappe.db.get_value("Customer", customer, "hd_customer")
			self.assertTrue(hd_customer, customer)
			self.assertEqual(frappe.db.get_value("HD Customer", hd_customer, "erpnext_customer"), customer)

		# (iii) Setup is idempotent.
		hd_count_before = frappe.db.count("HD Customer")
		self.assertFalse(kb_tkt_setup.ensure_customer_sync())
		kb_tkt_setup.setup()
		self.assertEqual(frappe.db.get_single_value("ERPNext HD Settings", "enabled"), 1)
		self.assertEqual(frappe.db.count("HD Customer"), hd_count_before)

		# (ii) Operator disables -> re-running setup/migrate leaves it disabled.
		frappe.db.set_single_value("ERPNext HD Settings", "enabled", 0)
		self.assertFalse(kb_tkt_setup.ensure_customer_sync())
		kb_tkt_setup.setup()
		self.assertEqual(frappe.db.get_single_value("ERPNext HD Settings", "enabled"), 0)

	def test_customer_sync_runs_when_marker_absent(self) -> None:
		# Pre-first-setup state: Helpdesk's init_singles already saved ERPNext HD Settings (enabled=0).
		frappe.db.set_single_value("ERPNext HD Settings", "enabled", 0)
		frappe.db.set_default("ai_call_center_customer_sync_done", None)
		unlinked = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": unique("UnlinkedCustomer"),
				"customer_type": "Individual",
			}
		)
		unlinked.flags.ignore_links = True
		unlinked.insert(ignore_permissions=True)
		self.assertFalse(frappe.db.get_value("Customer", unlinked.name, "hd_customer"))

		self.assertTrue(kb_tkt_setup.ensure_customer_sync())
		self.assertEqual(frappe.db.get_single_value("ERPNext HD Settings", "enabled"), 1)
		self.assertEqual(frappe.db.get_default("ai_call_center_customer_sync_done"), "1")
		hd_name = frappe.db.get_value("Customer", unlinked.name, "hd_customer")
		self.assertTrue(hd_name)
		self.assertEqual(frappe.db.get_value("HD Customer", hd_name, "erpnext_customer"), unlinked.name)

		# Idempotent on subsequent run.
		self.assertFalse(kb_tkt_setup.ensure_customer_sync())


class TestCustomerHDCustomerSyncInterop(FrappeTestCase):
	"""KB-TKT interop precondition (the backlog): Customer <-> HD Customer sync with CRM installed, on the
	pinned site (ERPNext 16.55.0, Helpdesk 16.1.0, CRM 16.0.3). In-process, rolled back."""

	def setUp(self) -> None:
		frappe.set_user("Administrator")
		commit_patch = patch.object(type(frappe.local.db), "commit", lambda *a, **k: None)
		commit_patch.start()
		self.addCleanup(commit_patch.stop)

	def tearDown(self) -> None:
		frappe.db.rollback()

	def test_customer_hd_customer_sync_with_crm_installed(self) -> None:
		self.assertTrue({"erpnext", "helpdesk", "crm"} <= set(frappe.get_installed_apps()))
		self.assertEqual(frappe.db.get_single_value("ERPNext HD Settings", "enabled"), 1)
		for customer in ("Demo Clinic - Patient A", "Demo Clinic - Patient B", "Demo Clinic - Patient C"):
			hd_customer = frappe.db.get_value("Customer", customer, "hd_customer")
			self.assertTrue(hd_customer, customer)  # seeded before the integration: linked by the seed
			self.assertEqual(frappe.db.get_value("HD Customer", hd_customer, "erpnext_customer"), customer)

		# ERPNext -> Helpdesk on insert and on update.
		customer = frappe.get_doc(
			{"doctype": "Customer", "customer_name": unique("Customer"), "customer_type": "Individual"}
		)
		customer.flags.ignore_links = True
		customer.insert(ignore_permissions=True)
		hd_name = frappe.db.get_value("HD Customer", {"erpnext_customer": customer.name}, "name")
		self.assertTrue(hd_name)
		self.assertEqual(frappe.db.get_value("Customer", customer.name, "hd_customer"), hd_name)
		self.assertEqual(frappe.db.get_value("HD Customer", hd_name, "customer_type"), "Individual")
		customer.reload()
		customer.customer_type = "Company"
		customer.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("HD Customer", hd_name, "customer_type"), "Company")

		# Helpdesk -> ERPNext on insert.
		hd = frappe.get_doc({"doctype": "HD Customer", "customer_name": unique("HDCustomer")})
		hd.insert(ignore_permissions=True)
		erp_name = frappe.db.get_value("HD Customer", hd.name, "erpnext_customer")
		self.assertTrue(erp_name)
		self.assertEqual(frappe.db.get_value("Customer", erp_name, "hd_customer"), hd.name)

		# Deleting the ERPNext Customer removes its linked HD Customer.
		frappe.delete_doc("Customer", customer.name, ignore_permissions=True, force=True)
		self.assertFalse(frappe.db.exists("HD Customer", hd_name))
