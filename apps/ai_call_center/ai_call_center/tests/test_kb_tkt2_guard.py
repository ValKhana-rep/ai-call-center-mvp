"""KB-TKT native protection of HD Ticket and its assignment path (OC-7, OC-10, E2E-35 ticket part, E-03-E-06,
E-10), over Frappe's real WSGI application: every refused native write leaves no mutation and exactly one
durable ``AI Action Log`` row, read back on a separate connection; Helpdesk staff keep their native
writes. Committing tests: ``TicketResidue`` and the FND-02 ``Residue`` remove everything again.

AI role holders (``AI Receptionist``, ``AI Trusted Runtime``) never reach the guards below over HTTP any
more: the central request gate (``boundary.decline_non_app_request``, SEC request gate) answers every
native request of theirs with 403 ``PermissionError`` before dispatch, so the classes using
:meth:`GuardTestCase.declined_by_gate` assert that outcome and the audit row the gate path writes
(``permission_denied`` / ``native_permission_layer`` on an audited DocType, or on the audited record a ``ToDo`` /
``Comment`` names; no row for an unreferenced one). The guard behaviour itself - ``HD Ticket`` / ``ToDo`` /
``Comment`` hooks, the ``ticket_validate`` family, ``protected_assignment``, the ``desk_guard`` assign wrappers and
``get_first_ticket`` - is proven by :class:`TestAIRoleGuardsInProcess`, which calls it in-process as each AI
role (the guards stay the second layer for jobs, in-process code and any future route the gate misses).
Everything the gate does not decline (staff, Administrator, role-less non-staff users) is still tested over
HTTP in the classes below.
"""

import json
import re
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import frappe

from ai_call_center import boundary, desk_guard, ticket_guard, ticket_rules, ticket_setup
from ai_call_center.boundary import AI_RECEPTIONIST, ProtectedRecordError
from ai_call_center.tests.kb_tkt2_support import TicketResidue, email_queue_count
from ai_call_center.tests.support import assert_native_mcp_refused, error_type, http, unique
from ai_call_center.tests.test_boundary import BoundaryTestCase

TICKET = "HD Ticket"
ASSIGN = "/api/method/frappe.desk.form.assign_to."
# ``/?cmd=`` requests are not forced to JSON by the boundary: Frappe would render its HTML 403 page (not rendered on
# a site built with ``--skip-assets``), so these requests ask for JSON explicitly.
ACCEPT_JSON = {"Accept": "application/json"}


def denial(doctype: str, name, result_code: str, reason: str) -> dict:
	"""The value ``boundary.record_denial`` leaves in ``frappe.local.ai_protected_denial`` (in-process proofs)."""
	return {"doctype": doctype, "name": name, "result_code": result_code, "reason": reason, "fields": None}


class GuardTestCase(BoundaryTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.tickets = TicketResidue(self.residue)
		self.addCleanup(self.tickets.cleanup)
		self.emails_before = email_queue_count()

	def tearDown(self) -> None:
		self.assertEqual(email_queue_count(), self.emails_before)
		super().tearDown()

	def denied(self, headers, method, path, *, status=403, **kwargs):
		corr = self.residue.correlation("guard")
		response = http(method, path, headers={**headers, **corr}, **kwargs)
		self.assertEqual(response.status, status, (method, path, response.body))
		return corr["X-Correlation-ID"]

	def declined_by_gate(self, who, method, path, *, audited: bool, headers=None, **kwargs):
		"""A native HTTP request of an AI role holder: declined by the central request gate before any handler
		or guard runs. Always HTTP 403 with ``PermissionError`` (also where staff would get HTTP 200, e.g.
		``frappe.client.bulk_update``) and no handler result in the body. Audit: ``audited`` targets (an audited
		DocType named by the request) leave exactly one ``native_request`` / ``permission_denied`` /
		``native_permission_layer`` row from ``after_request``; so does a ``ToDo`` / ``Comment`` request that
		names an audited record (the row names that record, ``boundary._referenced_target``). Any other target (an
		unreferenced ``ToDo`` / ``Comment``, ``insert_many``, non-DocType methods) leaves none. Returns
		``(response, row or None)``. ``headers`` are merged into the request headers: a ``/?cmd=`` request needs
		``Accept: application/json`` (the boundary forces a JSON response only for its own methods, and Frappe
		renders its HTML 403 page otherwise, which cannot be rendered on a site built with ``--skip-assets``)."""
		corr = self.residue.correlation("gate")
		response = http(method, path, headers={**who.auth, **corr, **(headers or {})}, **kwargs)
		where = (who.user, method, path, response.body)
		self.assertEqual(response.status, 403, where)
		self.assertEqual(error_type(response.body), "PermissionError", where)
		if isinstance(response.body, dict):
			self.assertEqual(set(response.body) & {"data", "message"}, set(), where)
		self.assertNotIn("failed_docs", str(response.body), where)
		if not audited:
			self.assertEqual(self.residue.audit_by_correlation(corr["X-Correlation-ID"]), [], where)
			return response, None
		row = self.assertOneDenialRow(
			corr["X-Correlation-ID"],
			actor=who.user,
			action="native_request",
			outcome="denied",
			result_code="permission_denied",
			reason="native_permission_layer",
			target_doctype=TICKET,
		)
		return response, row

	def snapshot(self, ticket: str):
		return self.tickets.ticket_row(ticket), self.tickets.open_todos(ticket)


class TestSetup(GuardTestCase):
	def test_ticket_types_exist_have_no_priority_and_a_rerun_changes_nothing(self) -> None:
		ticket_types = ("Booking", "Complaint", "Privacy", "Safety")
		for ticket_type in ticket_types:
			self.assertTrue(frappe.db.exists("HD Ticket Type", ticket_type), ticket_type)
			self.assertFalse(frappe.db.get_value("HD Ticket Type", ticket_type, "priority"), ticket_type)
		before = frappe.get_all("HD Ticket Type", fields=["name", "modified"], order_by="name")
		ticket_setup.ensure_ticket_types()
		after = frappe.get_all("HD Ticket Type", fields=["name", "modified"], order_by="name")
		self.assertEqual(after, before)

	def test_custom_fields_teams_and_hooks(self) -> None:
		meta = frappe.get_meta("HD Ticket")
		for fieldname in ticket_setup.AI_TICKET_FIELDS:
			field = meta.get_field(fieldname)
			self.assertIsNotNone(field, fieldname)
			# S1-9 adds Check and Datetime protected fields as well: protected means read-only and never copied.
			self.assertEqual((field.read_only, field.no_copy), (1, 1))
		for team in ticket_rules.TEAMS:
			self.assertTrue(frappe.db.exists("HD Team", team), team)
		# BOOK-03 registers its AI-blind guard on ToDo as well, so the hook lists hold more than the ticket
		# guards. Pin each ticket guard by membership in its DocType's list (never "the key exists"): losing
		# any one of them must still fail here.
		hooks = {
			name: frappe.get_hooks(name, app_name="ai_call_center")
			for name in ("has_permission", "permission_query_conditions")
		}
		ticket_guards = {
			"has_permission": {
				"HD Ticket": "ai_call_center.ticket_guard.ticket_has_permission",
				"ToDo": "ai_call_center.ticket_guard.todo_has_permission",
				"Comment": "ai_call_center.ticket_guard.comment_has_permission",
			},
			"permission_query_conditions": {
				"HD Ticket": "ai_call_center.ticket_guard.ticket_permission_query_conditions",
				"ToDo": "ai_call_center.ticket_guard.todo_permission_query_conditions",
				"Comment": "ai_call_center.ticket_guard.comment_permission_query_conditions",
			},
		}
		for hook, handlers in ticket_guards.items():
			for doctype, handler in handlers.items():
				self.assertIn(handler, hooks[hook].get(doctype, []), (hook, doctype))
		# The AI-blind guard of the booking records shares the ToDo hooks with the ticket guard: neither
		# may displace the other.
		self.assertIn("ai_call_center.booking_guard.ai_blind_has_permission", hooks["has_permission"]["ToDo"])
		self.assertIn(
			"ai_call_center.booking_guard.ai_blind_query_conditions",
			hooks["permission_query_conditions"]["ToDo"],
		)
		# Exact coverage of the merged map (Frappe's append_hook over hooks.py: every value becomes an ordered
		# handler list): an extra handler or a dropped guard on any DocType must fail here, not pass by membership.
		self.assertEqual(
			hooks["has_permission"],
			{
				"HD Ticket": [
					"ai_call_center.ticket_guard.ticket_has_permission",
					"ai_call_center.nod_access.ticket_has_permission",  # NOD-02b (deny-only)
				],
				"Comment": ["ai_call_center.ticket_guard.comment_has_permission"],
				"Appointment": ["ai_call_center.booking_guard.appointment_has_permission"],
				"Event": [
					"ai_call_center.booking_guard.ai_blind_has_permission",
					"ai_call_center.event_guard.event_has_permission",  # L-21 (deny-only)
				],
				"Event Participants": [
					"ai_call_center.booking_guard.ai_blind_has_permission",
					"ai_call_center.event_guard.event_participant_has_permission",  # L-21 (deny-only)
				],
				"ToDo": [
					"ai_call_center.ticket_guard.todo_has_permission",
					"ai_call_center.booking_guard.ai_blind_has_permission",
				],
				"Communication": ["ai_call_center.booking_guard.ai_blind_has_permission"],
				"Communication Link": ["ai_call_center.booking_guard.ai_blind_has_permission"],
				"AI Management Proposal": ["ai_call_center.management.proposal_has_permission"],
				# FLOW-PARITY T16 (deny-only): a pilot agent's session and run are readable by their owner alone.
				"Flow Session": ["ai_call_center.flow_guard.pilot_session_has_permission"],
				"Flow Run": ["ai_call_center.flow_guard.pilot_session_has_permission"],
				# S1-8 (W9, owner ruling T2): deny first; read through the form only.
				"AI Call Transcript": ["ai_call_center.api.transcripts.transcript_has_permission"],
			},
		)
		self.assertEqual(
			hooks["permission_query_conditions"],
			{
				"HD Ticket": [
					"ai_call_center.ticket_guard.ticket_permission_query_conditions",
					"ai_call_center.nod_access.ticket_query_conditions",  # NOD-02b (deny-only)
				],
				"Comment": ["ai_call_center.ticket_guard.comment_permission_query_conditions"],
				"Appointment": ["ai_call_center.booking_guard.ai_blind_query_conditions"],
				"Event": [
					"ai_call_center.booking_guard.ai_blind_query_conditions",
					"ai_call_center.event_guard.event_query_conditions",  # L-21 (deny-only)
				],
				"Event Participants": [
					"ai_call_center.booking_guard.ai_blind_query_conditions",
					"ai_call_center.event_guard.event_participant_query_conditions",  # L-21 (deny-only)
				],
				"ToDo": [
					"ai_call_center.ticket_guard.todo_permission_query_conditions",
					"ai_call_center.booking_guard.ai_blind_query_conditions",
				],
				"Communication": ["ai_call_center.booking_guard.ai_blind_query_conditions"],
				"Communication Link": ["ai_call_center.booking_guard.ai_blind_query_conditions"],
				"AI Management Proposal": ["ai_call_center.management.proposal_permission_query_conditions"],
				# FLOW-PARITY T16 (deny-only, ANDed with Frappe's own conditions).
				"Flow Session": ["ai_call_center.flow_guard.pilot_session_query_conditions"],
				"Flow Run": ["ai_call_center.flow_guard.pilot_session_query_conditions"],
				"AI Call Transcript": ["ai_call_center.api.transcripts.transcript_query_conditions"],
			},
		)
		doc_events = frappe.get_hooks("doc_events", app_name="ai_call_center")
		self.assertLessEqual({"HD Ticket", "ToDo", "Email Queue"}, set(doc_events))
		# Registered by handler string: the backstop must be among the (possibly merged) handlers.
		self.assertIn(
			"ai_call_center.ticket_guard.refuse_outbound_during_ai_write",
			doc_events["Email Queue"]["before_insert"],
		)
		self.assertIn("HD Ticket", boundary.AUDITED_DOCTYPES)
		self.assertNotIn("HD Ticket", boundary.PROTECTED_DOCTYPES)  # Desk metadata stays native for staff


class TestAIPrincipalNativePaths(GuardTestCase):
	def test_every_native_ticket_and_assignment_path_is_denied_and_audited(self) -> None:
		"""OC-10/OC-7/E2E-35: an AI role holder reaches HD Ticket only through the ticket tools. Over HTTP every
		native path is declined by the central request gate (HTTP 403 ``PermissionError``, for both roles,
		``bulk_update`` included, which answers staff 200): the gate runs before the permission layer and
		before ``ticket_guard`` / ``desk_guard``, so these requests never reach them. An audited target
		(``HD Ticket``) leaves exactly one ``permission_denied`` / ``native_permission_layer`` row naming the
		ticket. ``POST /api/resource/ToDo`` names ``ToDo``, which is not audited, but its body names the ticket it
		references, so the row names the ticket too (``boundary._referenced_target``; see
		``test_todo_and_comment_denials_name_the_referenced_ticket``). The ``protected_assignment`` refusal it
		replaced is proven in-process by ``TestAIRoleGuardsInProcess.test_todo_and_comment_guards_refuse_ai_role_holders``."""
		roles = (
			self.residue.user("ai", [AI_RECEPTIONIST]),
			self.residue.user("trusted", [boundary.AI_TRUSTED_RUNTIME]),
		)
		agent = self.tickets.agent()
		ticket = self.tickets.ticket()
		before = self.snapshot(ticket)
		current = frappe.get_doc("HD Ticket", ticket).as_dict()
		path = f"/api/resource/HD Ticket/{ticket}"
		forged = {"priority": "Urgent", "agent_group": "Billing"}
		cases = (  # (method, url, request kwargs, whether the target is an audited DocType)
			("GET", path, {}, True),
			("PUT", path, {"json_body": forged}, True),
			("PUT", f"/api/v2/document/HD Ticket/{ticket}", {"json_body": forged}, True),
			("DELETE", path, {}, True),
			(
				"POST",
				"/api/method/frappe.client.set_value",
				{
					"data": {
						"doctype": "HD Ticket",
						"name": ticket,
						"fieldname": "priority",
						"value": "Urgent",
					}
				},
				True,
			),
			(
				"POST",
				"/api/method/frappe.client.bulk_update",
				{"data": {"docs": frappe.as_json([{"doctype": "HD Ticket", "docname": ticket, **forged}])}},
				True,  # HTTP 403 here; staff get 200 with the failure inside the body (E-05)
			),
			(
				"POST",
				"/api/method/frappe.desk.form.save.savedocs",
				{"data": {"doc": frappe.as_json({**current, **forged}), "action": "Save"}},
				True,
			),
			(
				"POST",
				f"{ASSIGN}add",
				{"data": {"doctype": "HD Ticket", "name": ticket, "assign_to": frappe.as_json([agent.user])}},
				True,
			),
			(
				"POST",
				"/api/resource/ToDo",
				{
					"json_body": {
						"reference_type": "HD Ticket",
						"reference_name": ticket,
						"allocated_to": agent.user,
						"description": "forged assignment",
					}
				},
				True,  # ToDo is not audited, but it names the ticket it references: the row names the ticket
			),
		)
		for who in roles:
			for method, url, kwargs, audited in cases:
				with self.subTest((who.user, method, url)):
					_response, row = self.declined_by_gate(who, method, url, audited=audited, **kwargs)
					if audited:
						self.assertEqual(row.target_name, ticket)
		self.assertEqual(self.snapshot(ticket), before)

	def test_todo_and_comment_denials_name_the_referenced_ticket(self) -> None:
		"""OC-10 / E2E-35 (ticket part), both AI roles: a ``ToDo`` or ``Comment`` request naming an audited record
		leaves exactly one ``permission_denied`` row naming that record. A create reads the reference from the
		request body; GET, PUT and DELETE by name read it from the stored row. A request that names no audited
		record (a ``ToDo`` list read, a ``ToDo`` without a reference, a reference to a DocType that is not audited)
		leaves no row (documented limitation). Every refusal leaves the ticket and its assignment unchanged."""
		agent = self.tickets.agent()
		ticket = self.tickets.ticket()
		assigned = http(
			"POST",
			f"{ASSIGN}add",
			headers=agent.auth,
			data={"doctype": "HD Ticket", "name": ticket, "assign_to": frappe.as_json([agent.user])},
		)
		self.assertEqual(assigned.status, 200, assigned.body)
		todo = self.tickets.open_todos(ticket)[0].name
		before = self.snapshot(ticket)
		comment = {
			"reference_doctype": TICKET,
			"reference_name": ticket,
			"comment_type": "Comment",
			"content": unique("forged"),
		}
		cases = (  # (method, url, request kwargs, the audited record the request names or None)
			("GET", f"/api/resource/ToDo/{todo}", {}, ticket),
			("PUT", f"/api/resource/ToDo/{todo}", {"json_body": {"description": "forged"}}, ticket),
			("DELETE", f"/api/resource/ToDo/{todo}", {}, ticket),
			("POST", "/api/resource/Comment", {"json_body": comment}, ticket),
			("GET", "/api/resource/ToDo", {}, None),
			(
				"POST",
				"/api/resource/ToDo",
				{"json_body": {"description": "forged", "allocated_to": agent.user}},
				None,
			),
			(
				"POST",
				"/api/resource/ToDo",
				{
					"json_body": {
						"reference_type": "User",
						"reference_name": "Administrator",
						"allocated_to": agent.user,
						"description": "forged",
					}
				},
				None,
			),
			(
				"POST",
				"/api/resource/Comment",
				{
					"json_body": {
						"reference_doctype": "ToDo",
						"reference_name": todo,
						"comment_type": "Comment",
					}
				},
				None,
			),
		)
		for who in (
			self.residue.user("ai", [AI_RECEPTIONIST]),
			self.residue.user("trusted", [boundary.AI_TRUSTED_RUNTIME]),
		):
			for method, url, kwargs, target in cases:
				with self.subTest((who.user, method, url, target)):
					_response, row = self.declined_by_gate(
						who, method, url, audited=target is not None, **kwargs
					)
					if target is not None:
						self.assertEqual(row.target_name, target)
		self.assertEqual(self.snapshot(ticket), before)

	def test_desk_comment_box_add_comment_names_its_form_reference(self) -> None:
		"""OC-10 / E2E-35 (ticket part), both AI roles: the Desk comment box calls
		``frappe.desk.form.utils.add_comment`` with ``reference_doctype`` / ``reference_name`` form args, over
		``/api/method/`` or the legacy ``/?cmd=`` field. A refusal of an audited reference leaves exactly one row naming
		that record; an unaudited reference leaves none, and the outer ``doctype`` / ``name`` args never attribute it."""
		agent = self.tickets.agent()
		ticket = self.tickets.ticket()
		before = self.snapshot(ticket)
		add = "frappe.desk.form.utils.add_comment"
		form = {
			"reference_doctype": TICKET,
			"reference_name": ticket,
			"content": unique("forged"),
			"comment_email": agent.user,
			"comment_by": agent.user,
		}
		cases = (  # (path, form data, extra headers, the audited record the request names or None)
			(f"/api/method/{add}", form, None, ticket),
			("/?cmd=" + add, form, ACCEPT_JSON, ticket),
			(
				f"/api/method/{add}",
				{
					**form,
					"reference_doctype": "User",
					"reference_name": "Administrator",
					"doctype": TICKET,
					"name": ticket,
				},
				None,
				None,
			),
			(
				"/?cmd=" + add,
				{
					**form,
					"reference_doctype": "User",
					"reference_name": "Administrator",
					"doctype": TICKET,
					"name": ticket,
				},
				ACCEPT_JSON,
				None,
			),
		)
		for who in (
			self.residue.user("ai", [AI_RECEPTIONIST]),
			self.residue.user("trusted", [boundary.AI_TRUSTED_RUNTIME]),
		):
			for path, data, headers, target in cases:
				with self.subTest((who.user, path, data.get("reference_doctype"), target)):
					_response, row = self.declined_by_gate(
						who, "POST", path, audited=target is not None, data=data, headers=headers
					)
					if target is not None:
						self.assertEqual(row.target_doctype, TICKET)
						self.assertEqual(row.target_name, target)
		self.assertEqual(self.snapshot(ticket), before)

	def test_todo_and_comment_creates_name_the_effective_reference(self) -> None:
		"""OC-10 / E2E-35 (ticket part), both AI roles: a create is attributed to the reference of the document
		Frappe would actually insert (v16.56.0), whichever request shape carries it. v1 ``POST /api/resource``
		takes ``data`` (a JSON string or a dict) before the top-level fields, so with conflicting references the
		effective one is named and an unparseable ``data`` falls back to the top-level fields; v2
		``POST /api/v2/document`` takes the top-level fields only (``data`` is not unwrapped);
		``frappe.client.insert``, ``frappe.client.save`` and ``savedocs`` take ``doc`` (an unused outer
		``doctype`` is ignored; the legacy ``cmd`` form dispatches first); a save of a new document is attributed
		to its submitted reference (see ``test_saves_of_an_existing_row_name_the_stored_reference`` for existing
		rows). ``insert_many`` (``docs``) is a documented limitation: declined with no row. Every refusal leaves
		the tickets unchanged."""
		agent = self.tickets.agent()
		ticket = self.tickets.ticket()
		other = self.tickets.ticket()
		before = (self.snapshot(ticket), self.snapshot(other))

		def todo(target: str, doctype: str = TICKET) -> dict:
			return {
				"reference_type": doctype,
				"reference_name": target,
				"allocated_to": agent.user,
				"description": "forged",
			}

		def comment(target: str) -> dict:
			return {
				"reference_doctype": TICKET,
				"reference_name": target,
				"comment_type": "Comment",
				"content": unique("forged"),
			}

		insert = "/api/method/frappe.client.insert"
		savedocs = "/api/method/frappe.desk.form.save.savedocs"
		client_save = "/api/method/frappe.client.save"
		cases = (  # (method, url, request kwargs, the audited record the effective document names or None)
			# v1: ``data`` as a JSON string (form field), a JSON string in a JSON body, a dict in a JSON body
			("POST", "/api/resource/ToDo", {"data": {"data": json.dumps(todo(ticket))}}, ticket),
			("POST", "/api/resource/ToDo", {"json_body": {"data": json.dumps(todo(ticket))}}, ticket),
			("POST", "/api/resource/ToDo", {"json_body": {"data": todo(ticket)}}, ticket),
			("POST", "/api/resource/Comment", {"json_body": {"data": comment(ticket)}}, ticket),
			# v1: ``data`` wins over conflicting top-level fields; an unparseable ``data`` does not
			("POST", "/api/resource/ToDo", {"json_body": {**todo(ticket), "data": todo(other)}}, other),
			(
				"POST",
				"/api/resource/ToDo",
				{"json_body": {**todo(ticket), "data": json.dumps(todo(other))}},
				other,
			),
			("POST", "/api/resource/ToDo", {"json_body": {**todo(ticket), "data": "not json"}}, ticket),
			(  # the effective document names a record that is not audited: no row, whatever the top level says
				"POST",
				"/api/resource/ToDo",
				{"json_body": {**todo(ticket), "data": todo("Administrator", "User")}},
				None,
			),
			# frappe.client.insert: ``doc`` as a dict or a JSON string
			(
				"POST",
				insert,
				{"json_body": {"doc": {"doctype": "ToDo", **todo(ticket)}}},
				ticket,
			),
			("POST", insert, {"data": {"doc": json.dumps({"doctype": "ToDo", **todo(ticket)})}}, ticket),
			(
				"POST",
				insert,
				{"data": {"doc": json.dumps({"doctype": "Comment", **comment(ticket)})}},
				ticket,
			),
			# savedocs: ``doc`` is a JSON string
			(
				"POST",
				savedocs,
				{
					"data": {
						"doc": json.dumps(
							{"doctype": "ToDo", "name": "new-todo-1", "__islocal": 1, **todo(ticket)}
						),
						"action": "Save",
					}
				},
				ticket,
			),
			# an unused outer ``doctype`` (Frappe filters it) does not hide the ``doc`` it inserts
			(
				"POST",
				insert,
				{"data": {"doctype": "User", "doc": json.dumps({"doctype": "ToDo", **todo(ticket)})}},
				ticket,
			),
			(
				"POST",
				insert,
				{"json_body": {"doctype": "User", "doc": {"doctype": "Comment", **comment(ticket)}}},
				ticket,
			),
			# the legacy ``cmd`` dispatch (before URL routing), also over another path and with a decoy
			(
				"POST",
				"/?cmd=frappe.client.insert",
				{"data": {"doc": json.dumps({"doctype": "ToDo", **todo(ticket)})}, "headers": ACCEPT_JSON},
				ticket,
			),
			(
				"POST",
				"/api/method/frappe.ping?cmd=frappe.client.insert",
				{"data": {"doctype": "User", "doc": json.dumps({"doctype": "Comment", **comment(ticket)})}},
				ticket,
			),
			(
				"POST",
				"/?cmd=frappe.client.insert_many",
				{
					"data": {"docs": json.dumps([{"doctype": "ToDo", **todo(ticket)}])},
					"headers": ACCEPT_JSON,
				},
				None,
			),
			# frappe.client.save and savedocs of a NEW document (no name, a placeholder, an unknown name) insert it
			(
				"POST",
				client_save,
				{"data": {"doc": json.dumps({"doctype": "ToDo", **todo(ticket)})}},
				ticket,
			),
			(
				"POST",
				client_save,
				{
					"json_body": {
						"doc": {
							"doctype": "Comment",
							"name": "new-comment-1",
							"__islocal": 1,
							**comment(ticket),
						}
					}
				},
				ticket,
			),
			(
				"POST",
				"/?cmd=frappe.client.save",
				{"data": {"doc": json.dumps({"doctype": "ToDo", **todo(ticket)})}, "headers": ACCEPT_JSON},
				ticket,
			),
			(
				"POST",
				savedocs,
				{"data": {"doc": json.dumps({"doctype": "Comment", **comment(ticket)}), "action": "Save"}},
				ticket,
			),
			(  # Known limitation (heuristic): a NAMED save without ``__islocal`` whose row is missing follows
				# Frappe's update path (and fails there); the attribution still reads the submitted reference.
				"POST",
				savedocs,
				{
					"data": {
						"doc": json.dumps(
							{"doctype": "ToDo", "name": unique("no-such-todo"), **todo(ticket)}
						),
						"action": "Save",
					}
				},
				ticket,
			),
			# v2: the body is the document, on ``/document/<doctype>`` only (``/doctype/...`` creates nothing)
			("POST", "/api/v2/document/ToDo", {"json_body": todo(ticket)}, ticket),
			("POST", "/api/v2/document/Comment", {"json_body": comment(ticket)}, ticket),
			# both create rules are ``strict_slashes=False``: one trailing slash is the same create
			("POST", "/api/resource/ToDo/", {"json_body": todo(ticket)}, ticket),
			("POST", "/api/v1/resource/Comment/", {"json_body": {"data": comment(ticket)}}, ticket),
			("POST", "/api/v2/document/ToDo/", {"json_body": todo(ticket)}, ticket),
			("POST", "/api/v2/document/Comment/", {"json_body": comment(ticket)}, ticket),
			("POST", "/api/v2/document/ToDo", {"json_body": {"data": todo(ticket)}}, None),
			("POST", "/api/v2/doctype/ToDo", {"json_body": todo(ticket)}, None),
			# insert_many: a list of documents, documented limitation (no row, no error)
			(
				"POST",
				"/api/method/frappe.client.insert_many",
				{"json_body": {"docs": [{"doctype": "ToDo", **todo(ticket)}]}},
				None,
			),
			(
				"POST",
				"/api/method/frappe.client.insert_many",
				{"data": {"docs": json.dumps([{"doctype": "ToDo", **todo(ticket)}])}},
				None,
			),
		)
		for who in (
			self.residue.user("ai", [AI_RECEPTIONIST]),
			self.residue.user("trusted", [boundary.AI_TRUSTED_RUNTIME]),
		):
			for method, url, kwargs, target in cases:
				with self.subTest((who.user, method, url, target, str(kwargs)[:120])):
					_response, row = self.declined_by_gate(
						who, method, url, audited=target is not None, **kwargs
					)
					if target is not None:
						self.assertEqual(row.target_name, target)
		self.assertEqual((self.snapshot(ticket), self.snapshot(other)), before)

	def test_recognized_document_requests_ignore_an_outer_decoy_target(self) -> None:
		"""OC-10 / E2E-35, both AI roles: ``frappe.client.insert`` / ``save`` / ``savedocs`` and the REST creates read
		only their own document and Frappe ignores every other argument. When that document is a ToDo/Comment with no
		audited reference (none at all, or an unaudited one such as a ``User``), the request names nothing: an outer
		``doctype=HD Ticket`` + ``name=<real ticket>`` must not attribute it (a decoy that would write a row naming a
		ticket the request never touched). The refusal itself is unchanged (HTTP 403 ``PermissionError``)."""
		agent = self.tickets.agent()
		ticket = self.tickets.ticket()
		before = self.snapshot(ticket)
		decoy = {"doctype": TICKET, "name": ticket}
		bare = {"doctype": "ToDo", "allocated_to": agent.user, "description": "forged"}
		unaudited = {**bare, "reference_type": "User", "reference_name": "Administrator"}
		comment = {
			"doctype": "Comment",
			"reference_doctype": "User",
			"reference_name": "Administrator",
			"comment_type": "Comment",
			"content": unique("forged"),
		}
		cases = []  # (url, form fields, extra headers)
		for doc in (bare, unaudited, comment):
			for url, extra in (
				("/api/method/frappe.client.insert", {}),
				("/api/method/frappe.client.save", {}),
				("/api/method/frappe.desk.form.save.savedocs", {"action": "Save"}),
			):
				cases.append((url, {**decoy, **extra, "doc": json.dumps(doc)}, None))
			cases.append(
				("/?cmd=frappe.client.insert", {**decoy, "doc": json.dumps(doc)}, ACCEPT_JSON),
			)
			cases.append(
				(
					"/?cmd=frappe.desk.form.save.savedocs",
					{**decoy, "action": "Save", "doc": json.dumps(doc)},
					ACCEPT_JSON,
				),
			)
		for who in (
			self.residue.user("ai", [AI_RECEPTIONIST]),
			self.residue.user("trusted", [boundary.AI_TRUSTED_RUNTIME]),
		):
			for url, data, headers in cases:
				with self.subTest((who.user, url, data["doc"][:60])):
					self.declined_by_gate(who, "POST", url, audited=False, data=data, headers=headers)
			# REST creates (trailing slash included): the body is the document, whatever else it carries
			for url in ("/api/resource/ToDo", "/api/resource/ToDo/", "/api/v2/document/ToDo/"):
				with self.subTest((who.user, url)):
					self.declined_by_gate(
						who, "POST", url, audited=False, json_body={**unaudited, "name": ticket}
					)
			with self.subTest(
				(who.user, "control: the same decoy with a real reference is attributed to it")
			):
				_response, row = self.declined_by_gate(
					who,
					"POST",
					"/api/method/frappe.client.insert",
					audited=True,
					data={
						**decoy,
						"doc": json.dumps({**bare, "reference_type": TICKET, "reference_name": ticket}),
					},
				)
				self.assertEqual(row.target_name, ticket)
		self.assertEqual(self.snapshot(ticket), before)

	def test_saves_of_an_existing_row_name_the_stored_reference(self) -> None:
		"""OC-10 / E2E-35 (ticket part), both AI roles: ``frappe.client.save`` and ``savedocs`` (also by the legacy
		``cmd`` form) of an EXISTING ToDo name the ticket STORED on that row, whatever reference the submitted
		``doc`` claims; the refusal leaves the row and both tickets unchanged."""
		agent = self.tickets.agent()
		ticket = self.tickets.ticket()
		other = self.tickets.ticket()
		assigned = http(
			"POST",
			f"{ASSIGN}add",
			headers=agent.auth,
			data={"doctype": "HD Ticket", "name": ticket, "assign_to": frappe.as_json([agent.user])},
		)
		self.assertEqual(assigned.status, 200, assigned.body)
		todo = self.tickets.open_todos(ticket)[0].name
		before = (self.snapshot(ticket), self.snapshot(other))
		stored = frappe.db.get_value("ToDo", todo, ["reference_type", "reference_name"])
		doc = json.dumps(
			{
				"doctype": "ToDo",
				"name": todo,
				"reference_type": TICKET,
				"reference_name": other,
				"allocated_to": agent.user,
				"description": "forged",
			}
		)
		roles = (
			self.residue.user("ai", [AI_RECEPTIONIST]),
			self.residue.user("trusted", [boundary.AI_TRUSTED_RUNTIME]),
		)
		for url, data, headers in (
			("/api/method/frappe.client.save", {"doc": doc}, None),
			("/api/method/frappe.desk.form.save.savedocs", {"doc": doc, "action": "Save"}, None),
			("/?cmd=frappe.client.save", {"doc": doc}, ACCEPT_JSON),
			("/?cmd=frappe.desk.form.save.savedocs", {"doc": doc, "action": "Save"}, ACCEPT_JSON),
		):
			for who in roles:
				with self.subTest((who.user, url)):
					_response, row = self.declined_by_gate(
						who, "POST", url, audited=True, data=data, headers=headers
					)
					self.assertEqual(row.target_name, ticket)
		self.assertEqual(frappe.db.get_value("ToDo", todo, ["reference_type", "reference_name"]), stored)
		self.assertEqual((self.snapshot(ticket), self.snapshot(other)), before)

	def test_unauthenticated_requests_add_no_reference_lookup_and_no_row(self) -> None:
		"""A Guest request is unaudited by design (F1/E2E-35 scope: unauthenticated requests): the reference
		attribution adds no ``ToDo`` / ``Comment`` reference lookup and no audit row for it, while the same
		requests of an AI role holder still do the lookup and leave the ticket row (the control: the spy sees a
		lookup there)."""
		agent = self.tickets.agent()
		ticket = self.tickets.ticket()
		assigned = http(
			"POST",
			f"{ASSIGN}add",
			headers=agent.auth,
			data={"doctype": "HD Ticket", "name": ticket, "assign_to": frappe.as_json([agent.user])},
		)
		self.assertEqual(assigned.status, 200, assigned.body)
		todo = self.tickets.open_todos(ticket)[0].name
		lookups = [list(fields) for fields in boundary.REFERENCE_FIELDS.values()]
		seen: list[tuple] = []
		original = type(frappe.local.db).get_value

		def spy(db, *args, **kwargs):
			if len(args) > 2 and args[2] in lookups:
				seen.append(args[:2])
			return original(db, *args, **kwargs)

		requests = (
			("GET", f"/api/resource/ToDo/{todo}", {}),
			("PUT", f"/api/resource/ToDo/{todo}", {"json_body": {"description": "forged"}}),
			("DELETE", f"/api/resource/ToDo/{todo}", {}),
			("GET", "/api/method/frappe.client.get", {"query": {"doctype": "ToDo", "name": todo}}),
			(
				"POST",
				"/api/resource/ToDo",
				{"json_body": {"reference_type": TICKET, "reference_name": ticket, "description": "forged"}},
			),
		)
		with patch.object(type(frappe.local.db), "get_value", spy):
			ai = self.residue.user("ai", [AI_RECEPTIONIST])
			self.declined_by_gate(ai, "GET", f"/api/resource/ToDo/{todo}", audited=True)
			self.assertEqual(seen, [("ToDo", todo)])
			seen.clear()
			for method, url, kwargs in requests:
				corr = self.residue.correlation("guest")
				response = http(method, url, headers=corr, **kwargs)
				self.assertIn(response.status, (401, 403), (method, url, response.body))
				self.assertEqual(
					self.residue.audit_by_correlation(corr["X-Correlation-ID"]), [], (method, url)
				)
			self.assertEqual(seen, [])
		self.assertEqual(
			frappe.get_all("AI Action Log", filters={"actor": "Guest", "target_name": ticket}, pluck="name"),
			[],
		)

	def test_assign_to_add_empty_and_nonempty_refused_for_both_ai_roles(self) -> None:
		"""Both AI roles, an empty and a non-empty ``assign_to``: declined by the request gate (403, one
		``permission_denied`` row naming the ticket, no assignee in the body); staff keep the native call.
		``desk_guard.assign_add`` itself (the up-front refusal that closes the empty-``assign_to`` read of the
		current assignment) is proven in-process by ``test_assign_wrappers_refuse_both_ai_roles_before_delegating``."""
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		trusted = self.residue.user("trusted", [boundary.AI_TRUSTED_RUNTIME])
		agent = self.tickets.agent()
		ticket = self.tickets.ticket()
		assigned = http(
			"POST",
			"/api/method/frappe.desk.form.assign_to.add",
			headers=agent.auth,
			data={"doctype": "HD Ticket", "name": ticket, "assign_to": frappe.as_json([agent.user])},
		)
		self.assertEqual(assigned.status, 200, assigned.body)

		for principal in (ai, trusted):
			for assign_to in ("[]", frappe.as_json([agent.user])):
				resp, row = self.declined_by_gate(
					principal,
					"POST",
					f"{ASSIGN}add",
					audited=True,
					data={"doctype": "HD Ticket", "name": ticket, "assign_to": assign_to},
				)
				self.assertNotIn(agent.user, str(resp.body))
				self.assertEqual(row.target_name, ticket)

		agent_empty = http(
			"POST",
			"/api/method/frappe.desk.form.assign_to.add",
			headers=agent.auth,
			data={"doctype": "HD Ticket", "name": ticket, "assign_to": "[]"},
		)
		self.assertEqual(agent_empty.status, 200, agent_empty.body)
		self.assertIn(agent.user, str(agent_empty.message))

	def test_assign_remove_multiple_refusal_does_not_reveal_assignment_state(self) -> None:
		"""``remove_multiple`` skips an unassigned ticket without a permission check (200) but refuses an
		assigned one (403); both AI roles must get the same answer for both, so no assignment oracle remains.
		Over HTTP the request gate answers first (403, identical row for an assigned and an unassigned
		ticket). The row names the ticket DocType but no document: the generic native-target parser reads
		``name``/``dn``, not ``names``, so ``target_name`` is empty here (the wrapper's own first-name
		parsing is exercised in-process by ``test_assign_wrappers_refuse_both_ai_roles_before_delegating``,
		which also repeats the no-oracle comparison on the wrapper itself)."""
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		trusted = self.residue.user("trusted", [boundary.AI_TRUSTED_RUNTIME])
		agent = self.tickets.agent()
		unassigned = self.tickets.ticket()
		assigned = self.tickets.ticket()
		added = http(
			"POST",
			"/api/method/frappe.desk.form.assign_to.add",
			headers=agent.auth,
			data={"doctype": "HD Ticket", "name": assigned, "assign_to": frappe.as_json([agent.user])},
		)
		self.assertEqual(added.status, 200, added.body)

		for principal in (ai, trusted):
			outcomes = []
			for ticket in (unassigned, assigned):
				resp, row = self.declined_by_gate(
					principal,
					"POST",
					f"{ASSIGN}remove_multiple",
					audited=True,
					data={"doctype": "HD Ticket", "names": frappe.as_json([ticket])},
				)
				self.assertNotIn(agent.user, str(resp.body))
				self.assertFalse(row.target_name, row)  # ``names`` is not a key the gate path parses
				outcomes.append((resp.status, row.result_code, row.reason, row.target_name))
			self.assertEqual(outcomes[0], outcomes[1], principal.user)
		self.assertEqual([t.allocated_to for t in self.tickets.open_todos(assigned)], [agent.user])
		self.assertEqual(self.tickets.open_todos(unassigned), [])

	def test_every_assign_wrapper_refuses_both_ai_roles_before_delegating(self) -> None:
		"""All four ``assign_to`` entry points, both AI roles: declined by the request gate (HTTP 403, one
		``permission_denied`` row, nothing assigned or removed). The gate path names the ticket from the
		request's own form keys: ``name`` for ``add`` / ``remove`` (exactly the ticket), the raw JSON ``name``
		string for ``add_multiple`` (it contains the ticket, it is not the parsed first name) and nothing for
		``remove_multiple`` (it sends ``names``). The wrappers' own refusal and first-name parsing are
		proven in-process by ``test_assign_wrappers_refuse_both_ai_roles_before_delegating``."""
		agent = self.tickets.agent()
		ticket = self.tickets.ticket()
		added = http(
			"POST",
			"/api/method/frappe.desk.form.assign_to.add",
			headers=agent.auth,
			data={"doctype": "HD Ticket", "name": ticket, "assign_to": frappe.as_json([agent.user])},
		)
		self.assertEqual(added.status, 200, added.body)
		calls = {
			"add": {"doctype": "HD Ticket", "name": ticket, "assign_to": frappe.as_json([agent.user])},
			"add_multiple": {
				"doctype": "HD Ticket",
				"name": frappe.as_json([ticket]),
				"assign_to": frappe.as_json([agent.user]),
			},
			"remove": {"doctype": "HD Ticket", "name": ticket, "assign_to": agent.user},
			"remove_multiple": {"doctype": "HD Ticket", "names": frappe.as_json([ticket])},
		}
		for role in (AI_RECEPTIONIST, boundary.AI_TRUSTED_RUNTIME):
			principal = self.residue.user("ai", [role])
			for method, data in calls.items():
				with self.subTest((principal.user, method)):
					resp, row = self.declined_by_gate(
						principal, "POST", f"{ASSIGN}{method}", audited=True, data=data
					)
					self.assertNotIn(agent.user, str(resp.body))
					if method in ("add", "remove"):
						self.assertEqual(row.target_name, ticket)
					elif method == "add_multiple":
						# The raw JSON string of the request, not the parsed first name (a parse-before-audit
						# regression would record the bare ticket name and fail here).
						self.assertEqual(row.target_name, data["name"])
					else:
						# remove_multiple sends ``names``: the gate path finds no ``name`` form key, and
						# ``_audit_native_denial`` records ``(name or "")[:140] or None`` -> None.
						self.assertIsNone(row.target_name, row)
		self.assertEqual([t.allocated_to for t in self.tickets.open_todos(ticket)], [agent.user])

	def test_onboarding_get_first_ticket_refused_for_both_ai_roles(self) -> None:
		"""Both AI roles are declined by the request gate (403, no ``HD Ticket`` named, so no audit row, the
		ticket name is not echoed); staff keep the native call. ``desk_guard.get_first_ticket`` itself (the
		wrapper that refuses both roles) is proven in-process by ``test_get_first_ticket_wrapper_refuses_both_ai_roles``."""
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		trusted = self.residue.user("trusted", [boundary.AI_TRUSTED_RUNTIME])
		agent = self.tickets.agent()
		ticket = self.tickets.ticket()

		for principal in (ai, trusted):
			self.declined_by_gate(
				principal, "GET", "/api/method/helpdesk.api.onboarding.get_first_ticket", audited=False
			)
			with_ticket, _row = self.declined_by_gate(
				principal,
				"GET",
				"/api/method/helpdesk.api.onboarding.get_first_ticket",
				audited=False,
				query={"ticket": ticket},
			)
			self.assertIsNone(
				re.search(rf"(?<![0-9A-Za-z]){re.escape(ticket)}(?![0-9A-Za-z])", str(with_ticket.body)),
				with_ticket.body,
			)

		agent_without = http(
			"GET", "/api/method/helpdesk.api.onboarding.get_first_ticket", headers=agent.auth
		)
		self.assertEqual(agent_without.status, 200, agent_without.body)
		agent_with = http(
			"GET",
			"/api/method/helpdesk.api.onboarding.get_first_ticket",
			headers=agent.auth,
			query={"ticket": ticket},
		)
		self.assertEqual(agent_with.status, 200, agent_with.body)
		self.assertEqual(agent_with.message, ticket)

	def assert_ticket_list_hidden(self, response, ticket: str, subject: str, label: str) -> None:
		"""A native list path reveals nothing to an AI role holder: HTTP 403 ``PermissionError`` from the
		central request gate (no handler runs) with no ticket data in the body. Since the gate answers first, the
		HTTP 200-with-empty-payload outcome of ``ticket_permission_query_conditions`` (``1=0``) is no longer
		reachable by an AI role over HTTP and is not accepted here; the hook is proven in-process by
		``TestAIRoleGuardsInProcess.test_ticket_permission_hooks_deny_both_ai_roles``."""
		where = (label, response.status, response.body)
		self.assertEqual(response.status, 403, where)
		self.assertIsInstance(response.body, dict, where)
		self.assertEqual(error_type(response.body), "PermissionError", where)
		self.assertNotIn("data", response.body, where)
		self.assertNotIn("message", response.body, where)
		text = str(response.body)
		# Ticket names are numeric: match a whole token so a hex request id cannot collide by chance.
		self.assertIsNone(re.search(rf"(?<![0-9A-Za-z]){re.escape(ticket)}(?![0-9A-Za-z])", text), where)
		self.assertNotIn(subject, text, where)

	def test_hd_ticket_list_paths_return_no_rows_for_both_ai_roles(self) -> None:
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		trusted = self.residue.user("trusted", [boundary.AI_TRUSTED_RUNTIME])
		agent = self.tickets.agent()
		ticket = self.tickets.ticket()
		subject = frappe.db.get_value("HD Ticket", ticket, "subject")
		self.assertTrue(subject)
		frappe.db.set_value("HD Ticket", ticket, "owner", ai.user, update_modified=False)
		frappe.db.commit()

		for principal in (ai, trusted):
			rest = http(
				"GET",
				"/api/resource/HD Ticket",
				headers=principal.auth,
				query={"fields": '["name","subject"]'},
			)
			self.assert_ticket_list_hidden(rest, ticket, subject, f"{principal.user} REST list")

			get_list = http(
				"GET",
				"/api/method/frappe.client.get_list",
				headers=principal.auth,
				query={"doctype": "HD Ticket", "fields": '["name","subject"]'},
			)
			self.assert_ticket_list_hidden(get_list, ticket, subject, f"{principal.user} get_list")

			get_count = http(
				"GET",
				"/api/method/frappe.client.get_count",
				headers=principal.auth,
				query={"doctype": "HD Ticket"},
			)
			self.assert_ticket_list_hidden(get_count, ticket, subject, f"{principal.user} get_count")

			report = http(
				"POST",
				"/api/method/frappe.desk.reportview.get",
				headers=principal.auth,
				data={"doctype": "HD Ticket", "fields": '["name","subject"]'},
			)
			self.assert_ticket_list_hidden(report, ticket, subject, f"{principal.user} reportview")

		agent_rest = http(
			"GET",
			"/api/resource/HD Ticket",
			headers=agent.auth,
			query={"fields": '["name","subject"]', "filters": frappe.as_json([["name", "=", ticket]])},
		)
		self.assertEqual(agent_rest.status, 200, agent_rest.body)
		self.assertEqual([r["name"] for r in agent_rest.body["data"]], [ticket])

		agent_count = http(
			"GET",
			"/api/method/frappe.client.get_count",
			headers=agent.auth,
			query={"doctype": "HD Ticket", "filters": frappe.as_json([["name", "=", ticket]])},
		)
		self.assertEqual(agent_count.status, 200, agent_count.body)
		self.assertEqual(agent_count.message, 1)


class TestAIFields(GuardTestCase):
	def test_ai_fields_are_refused_for_staff_and_administrator_on_every_path(self) -> None:
		"""E-06/E-10: a change to an AI field is refused (not silently reset) and audited, Administrator
		included; REST and the bulk client API (HTTP 200). A desk agent's MCP document tool is refused earlier by the
		default-deny native MCP gate (I3, not the field guard), see the last check."""
		agent = self.tickets.agent()
		ticket = self.tickets.ticket()
		before = self.snapshot(ticket)
		admin = self.admin_auth()
		previous = frappe.db.get_single_value("System Settings", "enable_mcp")

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_single_value("System Settings", "enable_mcp", previous)
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.set_single_value("System Settings", "enable_mcp", 1)
		frappe.db.commit()
		path = f"/api/resource/HD Ticket/{ticket}"
		bulk = frappe.as_json([{"doctype": "HD Ticket", "docname": ticket, "ai_handoff_status": "forged"}])
		mcp = {
			"jsonrpc": "2.0",
			"id": 1,
			"method": "tools/call",
			"params": {
				"name": "update_document",
				"arguments": {
					"doctype": "HD Ticket",
					"name": ticket,
					"data": {"ai_last_operation": "forged"},
				},
			},
		}
		cases = (
			(agent.auth, agent.user, "PUT", path, {"json_body": {"ai_operation": "forged"}}, 403),
			(admin, "Administrator", "PUT", path, {"json_body": {"ai_session": "forged"}}, 403),
			(
				agent.auth,
				agent.user,
				"POST",
				"/api/method/frappe.client.bulk_update",
				{"data": {"docs": bulk}},
				200,
			),
		)
		for headers, actor, method, url, kwargs, status in cases:
			correlation_id = self.denied(headers, method, url, status=status, **kwargs)
			row = self.assertOneDenialRow(
				correlation_id,
				actor=actor,
				result_code="protected_field",
				target_doctype="HD Ticket",
				target_name=ticket,
			)
			self.assertTrue(row.reason.startswith("protected_field_update:ai_"), row.reason)
			self.assertNotIn("forged", row.reason)  # field names only, never values
		# I3: the desk agent's MCP document tool never reaches the field guard (default-deny gate, one refusal row).
		corr = self.residue.correlation("guard-mcp")
		response = http(
			"POST", "/api/v2/mcp", headers={**agent.auth, "Accept": "application/json", **corr}, json_body=mcp
		)
		assert_native_mcp_refused(self, response, corr["X-Correlation-ID"], agent.user)
		self.assertEqual(self.snapshot(ticket), before)


class TestStaffNativeBehaviour(GuardTestCase):
	def test_agents_keep_their_native_priority_and_assignment_writes(self) -> None:
		agent = self.tickets.agent()
		ticket = self.tickets.ticket()
		corr = self.residue.correlation("staff")
		response = http(
			"PUT",
			f"/api/resource/HD Ticket/{ticket}",
			headers={**agent.auth, **corr},
			json_body={"priority": "High"},
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(self.tickets.ticket_row(ticket).priority, "High")
		# Self-assignment (Frappe sends no notification for it) and its removal, natively.
		add = {"doctype": "HD Ticket", "name": ticket, "assign_to": frappe.as_json([agent.user])}
		response = http(
			"POST", "/api/method/frappe.desk.form.assign_to.add", headers={**agent.auth, **corr}, data=add
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual([t.allocated_to for t in self.tickets.open_todos(ticket)], [agent.user])
		remove = {"doctype": "HD Ticket", "name": ticket, "assign_to": agent.user}
		response = http(
			"POST",
			"/api/method/frappe.desk.form.assign_to.remove",
			headers={**agent.auth, **corr},
			data=remove,
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(self.tickets.open_todos(ticket), [])
		self.assertEqual(self.residue.audit_by_correlation(corr["X-Correlation-ID"]), [])


class TestNonStaffAssignment(GuardTestCase):
	def test_non_staff_assignment_writes_are_refused_and_audited(self) -> None:
		"""OC-7: ToDo is writable by the automatic All role; a non-staff ToDo on a ticket is refused."""
		agent = self.tickets.agent()
		ticket = self.tickets.ticket()
		before = self.snapshot(ticket)
		for roles in ([], ["Sales User"]):
			user = self.residue.user("nonstaff", roles)
			correlation_id = self.denied(
				user.auth,
				"POST",
				"/api/resource/ToDo",
				json_body={
					"reference_type": "HD Ticket",
					"reference_name": ticket,
					"allocated_to": agent.user,
				},
			)
			self.assertOneDenialRow(
				correlation_id,
				actor=user.user,
				result_code="protected_assignment",
				reason="protected_assignment_insert",
				target_name=ticket,
			)
			# The native assign endpoint: refused by the permission layer (no read on the ticket), audited.
			correlation_id = self.denied(
				user.auth,
				"POST",
				"/api/method/frappe.desk.form.assign_to.add",
				data={"doctype": "HD Ticket", "name": ticket, "assign_to": frappe.as_json([agent.user])},
			)
			self.assertOneDenialRow(
				correlation_id, actor=user.user, target_doctype="HD Ticket", target_name=ticket
			)
		self.assertEqual(self.snapshot(ticket), before)

	def test_assignment_rule_insert_is_allowed_for_non_staff_only_as_the_rule_would_make_it(self) -> None:
		"""Native portal auto-assignment is preserved: the rule's own ToDo insert (no direct write request)."""
		agent = self.tickets.agent()
		team = self.tickets.team([agent.user])
		rule = frappe.db.get_value("HD Team", team, "assignment_rule")
		ticket = self.tickets.ticket()
		customer = self.residue.user("portal", [])

		def todo(**extra):
			return frappe.get_doc(
				{
					"doctype": "ToDo",
					"reference_type": "HD Ticket",
					"reference_name": ticket,
					"allocated_to": agent.user,
					"description": unique("rule"),
					**extra,
				}
			)

		frappe.set_user(customer.user)
		try:
			todo(assignment_rule=rule).insert(ignore_permissions=True)  # what do_assignment inserts
			with self.assertRaises(ProtectedRecordError):  # a second open assignment is not the rule's
				todo(assignment_rule=rule).insert(ignore_permissions=True)
			with self.assertRaises(ProtectedRecordError):  # no rule at all
				todo().insert(ignore_permissions=True)
		finally:
			frappe.set_user("Administrator")
			frappe.local.ai_protected_denial = None
			frappe.db.rollback()


class TestReferencedTargetInProcess(GuardTestCase):
	"""``boundary._referenced_target`` called in-process with hand-made requests: malformed or non-dict values
	name nothing and never raise (``after_request`` would lose the refusal envelope on an exception), a Guest
	session names nothing and does no lookup, and the reference is read only for ``ToDo`` / ``Comment`` and only
	when the referenced DocType is audited."""

	def target(self, doctype, name, path, *, form=None, raw=b"", method="POST", resolve=False):
		request = SimpleNamespace(method=method, path=path, get_data=lambda *args, **kwargs: raw)
		saved_form = frappe.local.form_dict
		frappe.local.form_dict = frappe._dict(form or {})
		try:
			if resolve:
				return boundary._resolve_reference(doctype, name, request)
			return boundary._referenced_target(doctype, name, request)
		finally:
			frappe.local.form_dict = saved_form

	def setUp(self) -> None:
		super().setUp()
		frappe.set_user("Administrator")
		self.addCleanup(frappe.set_user, "Administrator")

	def test_well_formed_creates_name_the_effective_reference(self) -> None:
		ref = {"reference_type": TICKET, "reference_name": "T-1"}
		self.assertEqual(self.target("ToDo", None, "/api/resource/ToDo", form=ref), (TICKET, "T-1"))
		self.assertEqual(
			self.target("ToDo", None, "/api/resource/ToDo", form={"data": json.dumps(ref)}), (TICKET, "T-1")
		)
		self.assertEqual(
			self.target("ToDo", None, "/api/resource/ToDo", raw=json.dumps(ref).encode()), (TICKET, "T-1")
		)
		self.assertEqual(self.target("ToDo", None, "/api/v1/resource/ToDo", form=ref), (TICKET, "T-1"))
		comment = {"reference_doctype": TICKET, "reference_name": "T-2"}
		self.assertEqual(self.target("Comment", None, "/api/resource/Comment", form=comment), (TICKET, "T-2"))

	def test_add_comment_names_its_form_reference_on_either_route(self) -> None:
		"""``frappe.desk.form.utils.add_comment`` is recognized from its form args on ``/api/method/`` and on the
		legacy ``cmd`` field. An unaudited reference is recognized with no record (no fallback to the outer
		``doctype`` / ``name``), a Guest session is not resolved at all."""
		add = "frappe.desk.form.utils.add_comment"
		ref = {"reference_doctype": TICKET, "reference_name": "T-1", "content": "x"}
		outer = {"doctype": TICKET, "name": "T-9"}
		for case, path, form, expected in (
			("api/method", f"/api/method/{add}", ref, ((TICKET, "T-1"), True)),
			("legacy cmd", "/", {"cmd": add, **ref}, ((TICKET, "T-1"), True)),
			(
				"unaudited reference, outer decoy",
				f"/api/method/{add}",
				{**outer, "reference_doctype": "User", "reference_name": "Administrator"},
				(None, True),
			),
			(
				"unaudited reference, legacy cmd, outer decoy",
				"/",
				{**outer, "cmd": add, "reference_doctype": "User", "reference_name": "Administrator"},
				(None, True),
			),
			("no reference", f"/api/method/{add}", {"content": "x"}, (None, True)),
			(
				"reference name not a string",
				f"/api/method/{add}",
				{**ref, "reference_name": ["T-1"]},
				(None, True),
			),
		):
			with self.subTest(case):
				self.assertEqual(self.target("Comment", None, path, form=form, resolve=True), expected)
		frappe.set_user("Guest")
		self.assertEqual(
			self.target("Comment", None, f"/api/method/{add}", form=ref, resolve=True), (None, False)
		)

	def test_malformed_or_unreferenced_input_names_nothing(self) -> None:
		ref = {"reference_type": TICKET, "reference_name": "T-1"}
		insert = "/api/method/frappe.client.insert"
		for case, args, kwargs in (
			("data is a list", ("ToDo", None, "/api/resource/ToDo"), {"form": {"data": [ref]}}),
			("data is a number", ("ToDo", None, "/api/resource/ToDo"), {"form": {"data": 5}}),
			("data is a JSON list", ("ToDo", None, "/api/resource/ToDo"), {"form": {"data": "[1, 2]"}}),
			("raw body is a JSON list", ("ToDo", None, "/api/resource/ToDo"), {"raw": b"[1]"}),
			(
				"name is not a string",
				("ToDo", None, "/api/resource/ToDo"),
				{"form": {**ref, "reference_name": 7}},
			),
			(
				"name is a list",
				("ToDo", None, "/api/resource/ToDo"),
				{"form": {**ref, "reference_name": ["T-1"]}},
			),
			("name is empty", ("ToDo", None, "/api/resource/ToDo"), {"form": {**ref, "reference_name": ""}}),
			(
				"type is a list",
				("ToDo", None, "/api/resource/ToDo"),
				{"form": {**ref, "reference_type": [TICKET]}},
			),
			(
				"type is not audited",
				("ToDo", None, "/api/resource/ToDo"),
				{"form": {**ref, "reference_type": "User"}},
			),
			("no reference", ("ToDo", None, "/api/resource/ToDo"), {"form": {"description": "x"}}),
			("doc is not JSON", ("ToDo", None, insert), {"form": {"doc": "not json"}}),
			("doc is a list", ("ToDo", None, insert), {"form": {"doc": [{"doctype": "ToDo", **ref}]}}),
			(
				"doc is a JSON list",
				("ToDo", None, insert),
				{"form": {"doc": json.dumps([{"doctype": "ToDo"}])}},
			),
			("doc is another DocType", ("ToDo", None, insert), {"form": {"doc": {"doctype": "Note", **ref}}}),
			("doc is missing", ("ToDo", None, insert), {"form": {}}),
			(
				"insert_many docs",
				("ToDo", None, "/api/method/frappe.client.insert_many"),
				{"form": {"docs": [ref]}},
			),
			("list read", ("ToDo", None, "/api/resource/ToDo"), {"form": ref, "method": "GET"}),
			("not ToDo or Comment", ("Note", None, "/api/resource/Note"), {"form": ref}),
			("no DocType", (None, None, "/api/resource/ToDo"), {"form": ref}),
		):
			with self.subTest(case):
				self.assertIsNone(self.target(*args, **kwargs))

	def test_rpc_documents_are_read_from_doc_under_the_effective_method(self) -> None:
		"""``frappe.client.insert`` / ``frappe.client.save`` / ``savedocs`` name the reference of their own ``doc``
		whatever other arguments ride along (Frappe filters unused ones), and the legacy ``cmd`` field decides the
		method before the URL does (``frappe/app.py``)."""
		ref = {"reference_type": TICKET, "reference_name": "T-1"}
		todo = {"doctype": "ToDo", **ref}
		insert = "/api/method/frappe.client.insert"
		save = "/api/method/frappe.client.save"
		savedocs = "/api/method/frappe.desk.form.save.savedocs"
		expected = (TICKET, "T-1")
		for case, args, form in (
			("outer doctype decoy", ("User", None, insert), {"doctype": "User", "doc": todo}),
			(
				"outer doctype and name decoy",
				("User", "x", insert),
				{"doctype": "User", "name": "x", "doc": todo},
			),
			("decoy, JSON string doc", ("User", None, insert), {"doctype": "User", "doc": json.dumps(todo)}),
			("legacy cmd on /", ("User", None, "/"), {"cmd": "frappe.client.insert", "doc": todo}),
			(
				"legacy cmd, decoy",
				("User", None, "/"),
				{"cmd": "frappe.client.insert", "doctype": "User", "doc": todo},
			),
			(
				"legacy cmd over another path",
				("ToDo", None, "/api/method/frappe.ping"),
				{"cmd": "frappe.client.insert", "doc": todo},
			),
			("legacy cmd save", ("User", None, "/"), {"cmd": "frappe.client.save", "doc": todo}),
			(
				"legacy cmd savedocs",
				("User", None, "/"),
				{"cmd": "frappe.desk.form.save.savedocs", "doc": todo},
			),
			("client.save, no name", ("User", None, save), {"doctype": "User", "doc": todo}),
			("client.save, placeholder name", ("User", None, save), {"doc": {**todo, "name": "new-todo-1"}}),
			("savedocs, no name", ("User", None, savedocs), {"doc": todo, "action": "Save"}),
			("savedocs, placeholder name", ("User", None, savedocs), {"doc": {**todo, "name": "new-todo-1"}}),
			("v1 versioned path", ("ToDo", None, "/api/v1/method/frappe.client.insert"), {"doc": todo}),
		):
			with self.subTest(case):
				self.assertEqual(self.target(*args, form=form), expected)
		for case, args, form in (
			("cmd wins over an insert path", ("ToDo", None, insert), {"cmd": "frappe.ping", "doc": todo}),
			("cmd is not a string", ("ToDo", None, insert), {"cmd": ["frappe.client.insert"], "doc": todo}),
			("insert_many by cmd", ("ToDo", None, "/"), {"cmd": "frappe.client.insert_many", "docs": [todo]}),
			("no doc, outer target only", ("ToDo", "TODO-1", insert), {"doctype": "ToDo", "name": "TODO-1"}),
			(
				"doc is another DocType, outer ToDo",
				("ToDo", None, insert),
				{"doctype": "ToDo", "doc": {"doctype": "User", **ref}},
			),
		):
			with self.subTest(case):
				with patch.object(type(frappe.local.db), "get_value") as get_value:
					self.assertIsNone(self.target(*args, form=form))
				get_value.assert_not_called()

	def test_recognized_requests_without_an_audited_reference_are_flagged(self) -> None:
		"""``_resolve_reference`` flags a request whose effective ToDo/Comment document was resolved: with no audited
		reference it names nothing AND the caller must not fall back to the outer ``doctype``/``name`` (a decoy). A
		shape it does not handle (malformed ``doc``, another DocType, a read by name, a Guest) is not flagged, so the
		caller's existing fallback is unchanged."""
		ref = {"reference_type": TICKET, "reference_name": "T-1"}
		unaudited = {"reference_type": "User", "reference_name": "Administrator"}
		insert = "/api/method/frappe.client.insert"
		save = "/api/method/frappe.client.save"
		savedocs = "/api/method/frappe.desk.form.save.savedocs"
		decoy = {"doctype": TICKET, "name": "T-DECOY"}
		for case, args, form in (
			("insert, no reference", (TICKET, "T-DECOY", insert), {**decoy, "doc": {"doctype": "ToDo"}}),
			(
				"insert, unaudited reference",
				(TICKET, "T-DECOY", insert),
				{**decoy, "doc": {"doctype": "ToDo", **unaudited}},
			),
			(
				"save, unaudited reference",
				(TICKET, "T-DECOY", save),
				{**decoy, "doc": json.dumps({"doctype": "ToDo", **unaudited})},
			),
			(
				"savedocs, Comment, unaudited reference",
				(TICKET, "T-DECOY", savedocs),
				{**decoy, "doc": {"doctype": "Comment", "reference_doctype": "User", "reference_name": "x"}},
			),
			(
				"legacy cmd",
				(TICKET, "T-DECOY", "/"),
				{**decoy, "cmd": "frappe.client.insert", "doc": {"doctype": "ToDo", **unaudited}},
			),
			("v1 create, no reference", ("ToDo", None, "/api/resource/ToDo"), {"description": "x"}),
			("v1 create, trailing slash", ("ToDo", None, "/api/resource/ToDo/"), unaudited),
			("v2 create, trailing slash", ("ToDo", None, "/api/v2/document/ToDo/"), unaudited),
		):
			with self.subTest(case):
				self.assertEqual(self.target(*args, form=form, resolve=True), (None, True))
		for case, args, form, method in (
			("doc is not JSON", (TICKET, "T-DECOY", insert), {**decoy, "doc": "not json"}, "POST"),
			(
				"doc is another DocType",
				(TICKET, "T-DECOY", insert),
				{**decoy, "doc": {"doctype": "Note", **unaudited}},
				"POST",
			),
			("insert_many", (TICKET, "T-DECOY", "/"), {**decoy, "cmd": "frappe.client.insert_many"}, "POST"),
			("data is a list", ("ToDo", None, "/api/resource/ToDo"), {"data": [ref]}, "POST"),
			("list read", ("ToDo", None, "/api/resource/ToDo"), ref, "GET"),
			("by name, no stored row", ("ToDo", "TODO-1", "/api/resource/ToDo/TODO-1"), {}, "GET"),
			("not ToDo or Comment", ("Note", None, "/api/resource/Note"), ref, "POST"),
		):
			with self.subTest(case):
				self.assertEqual(self.target(*args, form=form, method=method, resolve=True), (None, False))
		with self.subTest("an audited reference is returned and flagged"):
			self.assertEqual(
				self.target(
					TICKET, "T-DECOY", insert, form={**decoy, "doc": {"doctype": "ToDo", **ref}}, resolve=True
				),
				((TICKET, "T-1"), True),
			)
		with self.subTest("a Guest is not flagged"):
			frappe.set_user("Guest")
			self.assertEqual(
				self.target("ToDo", None, "/api/resource/ToDo", form=ref, resolve=True), (None, False)
			)

	def test_saves_name_the_stored_reference_of_an_existing_row(self) -> None:
		"""``frappe.client.save`` / ``savedocs`` naming an existing row use its STORED reference, never the
		submitted one; a new or unknown document uses the submitted reference; ``insert`` never looks a row up."""
		submitted = {"doctype": "ToDo", "reference_type": TICKET, "reference_name": "T-SUBMITTED"}
		save = "/api/method/frappe.client.save"
		savedocs = "/api/method/frappe.desk.form.save.savedocs"
		fields = list(boundary.REFERENCE_FIELDS["ToDo"])
		for path in (save, savedocs, "/"):
			form = {"doc": {**submitted, "name": "TODO-1"}}
			if path == "/":
				form["cmd"] = "frappe.client.save"
			with self.subTest(path, stored=True):
				with patch.object(
					type(frappe.local.db), "get_value", return_value=(TICKET, "T-STORED")
				) as get_value:
					self.assertEqual(self.target("ToDo", None, path, form=form), (TICKET, "T-STORED"))
				get_value.assert_called_once_with("ToDo", "TODO-1", fields)
			with self.subTest(path, stored_but_not_audited=True):
				with patch.object(type(frappe.local.db), "get_value", return_value=("User", "Administrator")):
					self.assertIsNone(self.target("ToDo", None, path, form=form))
			with self.subTest(path, unknown_name=True):
				with patch.object(type(frappe.local.db), "get_value", return_value=None):
					self.assertEqual(self.target("ToDo", None, path, form=form), (TICKET, "T-SUBMITTED"))
		with self.subTest("insert ignores a name"):
			with patch.object(type(frappe.local.db), "get_value") as get_value:
				form = {"doc": {**submitted, "name": "TODO-1"}}
				result = self.target("ToDo", None, "/api/method/frappe.client.insert", form=form)
			self.assertEqual(result, (TICKET, "T-SUBMITTED"))
			get_value.assert_not_called()

	def test_only_the_exact_rest_create_routes_attribute_a_create(self) -> None:
		ref = {"reference_type": TICKET, "reference_name": "T-1"}
		for path in (
			"/api/resource/ToDo",
			"/api/v1/resource/ToDo",
			"/api/v2/document/ToDo",
			# both create rules are registered with ``strict_slashes=False`` (v16.56.0): one trailing slash is a create
			"/api/resource/ToDo/",
			"/api/v1/resource/ToDo/",
			"/api/v2/document/ToDo/",
		):
			with self.subTest(path):
				self.assertEqual(self.target("ToDo", None, path, form=ref), (TICKET, "T-1"))
		for path in (
			"/api/v2/doctype/ToDo",  # Frappe registers no create on it
			"/api/v2/doctype/ToDo/",
			"/api/v2/document/ToDo/x/y",
			"/api/resource/ToDo/x/y",
			"/api/v3/resource/ToDo",
		):
			with self.subTest(path):
				self.assertIsNone(self.target("ToDo", None, path, form=ref))
		with self.subTest("cmd dispatches before the REST route"):
			self.assertIsNone(
				self.target("ToDo", None, "/api/resource/ToDo", form={**ref, "cmd": "frappe.ping"})
			)

	def test_guest_session_names_nothing_and_does_no_lookup(self) -> None:
		ref = {"reference_type": TICKET, "reference_name": "T-1"}
		frappe.set_user("Guest")
		with patch.object(type(frappe.local.db), "get_value") as get_value:
			self.assertIsNone(self.target("ToDo", None, "/api/resource/ToDo", form=ref))
			self.assertIsNone(self.target("ToDo", "TODO-1", "/api/resource/ToDo/TODO-1", method="GET"))
			self.assertIsNone(self.target("Comment", "abc", "/api/resource/Comment/abc", method="DELETE"))
		get_value.assert_not_called()


class TestAIRoleGuardsInProcess(GuardTestCase):
	"""The ticket / assignment guards for AI role holders, called in-process as each AI role.

	Over HTTP an AI role holder is declined by the central request gate before any of this runs (see the module
	docstring), so none of these refusals can be reached by an AI role holder through a route any more; they
	stay the second layer for everything the gate does not see (background jobs, in-process code, a future
	route). Each test switches the session user to a committed AI principal, calls the guard or the real
	controller, and reads the denial the guard recorded in ``frappe.local.ai_protected_denial`` - the value
	``boundary.after_request`` turns into the durable audit row of an HTTP request (``denial()``). Nothing is
	committed here beyond the fixtures; every call that must refuse is also checked to have written nothing.
	"""

	def roles(self):
		return (
			self.residue.user("ai", [AI_RECEPTIONIST]),
			self.residue.user("trusted", [boundary.AI_TRUSTED_RUNTIME]),
		)

	@contextmanager
	def as_user(self, user: str):
		frappe.db.rollback()
		frappe.set_user(user)
		frappe.local.ai_protected_denial = None
		try:
			yield
		finally:
			frappe.set_user("Administrator")
			frappe.local.ai_protected_denial = None
			frappe.db.rollback()

	def take_denial(self):
		recorded = getattr(frappe.local, "ai_protected_denial", None)
		frappe.local.ai_protected_denial = None
		return recorded

	def test_ticket_permission_hooks_deny_both_ai_roles(self) -> None:
		"""``ticket_has_permission`` denies every permission type to both AI roles and records the denial
		(``permission_denied`` / ``native_permission_layer`` on the ticket) - also for ``bulk_update``, whose
		HTTP 200 swallows the error - and ``ticket_permission_query_conditions`` returns ``1=0`` (the list,
		count and report paths that used to answer an empty 200). Inside the ticket tools' own write both
		step aside; staff and Administrator are unaffected."""
		agent = self.tickets.agent()
		ticket = self.tickets.ticket()
		before = self.snapshot(ticket)
		denied = denial(TICKET, ticket, "permission_denied", "native_permission_layer")
		bulk = frappe.as_json([{"doctype": TICKET, "docname": ticket, "priority": "Urgent"}])
		for principal in self.roles():
			with self.as_user(principal.user):
				for ptype in ("read", "write", "create", "delete", "submit"):
					self.assertFalse(ticket_guard.ticket_has_permission(ticket, ptype, principal.user), ptype)
					self.assertEqual(self.take_denial(), denied, ptype)
				loaded = frappe.get_doc(TICKET, ticket)  # a loaded document, as Frappe passes it
				self.assertFalse(ticket_guard.ticket_has_permission(loaded, "read", principal.user))
				self.assertEqual(self.take_denial(), denied)
				self.assertEqual(
					ticket_guard.ticket_permission_query_conditions(principal.user, TICKET), "1=0"
				)
				with self.assertRaises(frappe.PermissionError):
					frappe.client.set_value(TICKET, ticket, "priority", "Urgent")
				self.assertEqual(self.take_denial(), denied)
				failed = frappe.client.bulk_update(bulk)["failed_docs"]  # the HTTP-200 path of E-05
				self.assertEqual(len(failed), 1)
				self.assertEqual(self.take_denial(), denied)
				with ticket_guard.ai_ticket_write():  # the tools' own write: not refused, not recorded
					self.assertTrue(ticket_guard.ticket_has_permission(ticket, "write", principal.user))
					self.assertIsNone(ticket_guard.ticket_permission_query_conditions(principal.user, TICKET))
				self.assertIsNone(self.take_denial())
		for user in (agent.user, "Administrator"):
			self.assertTrue(ticket_guard.ticket_has_permission(ticket, "read", user), user)
			self.assertIsNone(ticket_guard.ticket_permission_query_conditions(user, TICKET), user)
		self.assertIsNone(self.take_denial())
		self.assertEqual(self.snapshot(ticket), before)

	def test_ticket_controller_hooks_refuse_ai_role_holders(self) -> None:
		"""``ticket_validate`` / ``ticket_on_trash`` / ``ticket_before_rename`` refuse writes by both AI roles
		that arrive with ``ignore_permissions`` (insert, update, delete, rename: ``protected_record``,
		``ai_principal_ticket_<operation>``), are registered as ``HD Ticket`` doc events, and step aside inside
		the ticket tools' write (rename never does: the tools do not rename)."""
		events = frappe.get_hooks("doc_events", app_name="ai_call_center")[TICKET]
		for event, handler in (
			("validate", "ai_call_center.ticket_guard.ticket_validate"),
			("on_trash", "ai_call_center.ticket_guard.ticket_on_trash"),
			("before_rename", "ai_call_center.ticket_guard.ticket_before_rename"),
		):
			self.assertIn(handler, events[event], event)
		ticket = self.tickets.ticket()
		before = self.snapshot(ticket)
		for principal in self.roles():
			with self.as_user(principal.user):
				new = frappe.get_doc({"doctype": TICKET, "subject": unique("ticket")})
				new.set("name", None)
				new.set("__islocal", 1)
				existing = frappe.get_doc(TICKET, ticket)
				for hook, doc, reason, name in (
					(ticket_guard.ticket_validate, new, "ai_principal_ticket_insert", None),
					(ticket_guard.ticket_validate, existing, "ai_principal_ticket_update", ticket),
					(ticket_guard.ticket_on_trash, existing, "ai_principal_ticket_delete", ticket),
					(ticket_guard.ticket_before_rename, existing, "ai_principal_ticket_rename", ticket),
				):
					with self.subTest((principal.user, reason)):
						with self.assertRaises(ProtectedRecordError):
							hook(doc)
						self.assertEqual(self.take_denial(), denial(TICKET, name, "protected_record", reason))
				with ticket_guard.ai_ticket_write():
					ticket_guard.ticket_validate(existing)
					ticket_guard.ticket_on_trash(existing)
				self.assertIsNone(self.take_denial())
				with ticket_guard.ai_ticket_write():  # rename never steps aside: the tools do not rename
					with self.assertRaises(ProtectedRecordError):
						ticket_guard.ticket_before_rename(existing)
				self.assertEqual(
					self.take_denial(),
					denial(TICKET, ticket, "protected_record", "ai_principal_ticket_rename"),
				)
		self.assertEqual(self.snapshot(ticket), before)

	def test_todo_and_comment_guards_refuse_ai_role_holders(self) -> None:
		"""OC-7 / P3, both AI roles. A ``ToDo`` insert referencing a ticket is refused by the real controller
		(``protected_assignment_insert``, the refusal of ``POST /api/resource/ToDo`` before the request gate);
		update and delete are refused by the same guard (``protected_assignment_update`` / ``_delete``) and
		step aside inside ``ai_assignment_write`` (the ``assign_ticket`` tool). Read-type access to ``ToDo`` and
		``Comment`` is denied (recorded against the referenced ticket only when one is named), write types are
		left to the validate guards, and the list conditions are ``1=0``; staff are unaffected."""
		agent = self.tickets.agent()
		ticket = self.tickets.ticket()
		before = self.snapshot(ticket)

		def todo(is_new: bool = True):
			doc = frappe.get_doc(
				{
					"doctype": "ToDo",
					"reference_type": TICKET,
					"reference_name": ticket,
					"allocated_to": agent.user,
					"description": unique("ai-assign"),
				}
			)
			doc.set("__islocal", 1 if is_new else 0)
			return doc

		read_denied = denial(TICKET, ticket, "permission_denied", "native_permission_layer")
		todo_ref = frappe._dict(reference_type=TICKET, reference_name=ticket)
		other_todo = frappe._dict(reference_type="User", reference_name="Administrator")
		comment_ref = frappe._dict(reference_doctype=TICKET, reference_name=ticket)
		for principal in self.roles():
			with self.as_user(principal.user):
				with self.assertRaises(ProtectedRecordError):
					todo().insert(ignore_permissions=True)  # the controller's validate hook
				self.assertEqual(
					self.take_denial(),
					denial(TICKET, ticket, "protected_assignment", "protected_assignment_insert"),
				)
				for hook, doc, operation in (
					(ticket_guard.todo_validate, todo(False), "update"),
					(ticket_guard.todo_on_trash, todo(False), "delete"),
				):
					with self.assertRaises(ProtectedRecordError):
						hook(doc)
					self.assertEqual(
						self.take_denial(),
						denial(TICKET, ticket, "protected_assignment", f"protected_assignment_{operation}"),
					)
				with ticket_guard.ai_assignment_write():  # assign_ticket's own write
					ticket_guard.todo_validate(todo())
					ticket_guard.todo_on_trash(todo(False))
				self.assertIsNone(self.take_denial())

				self.assertFalse(ticket_guard.todo_has_permission(todo_ref, "read", principal.user))
				self.assertEqual(self.take_denial(), read_denied)
				self.assertFalse(ticket_guard.todo_has_permission(other_todo, "read", principal.user))
				self.assertIsNone(self.take_denial())  # no ticket named: nothing to record
				self.assertTrue(ticket_guard.todo_has_permission(todo_ref, "write", principal.user))
				self.assertEqual(ticket_guard.todo_permission_query_conditions(principal.user), "1=0")
				self.assertFalse(ticket_guard.comment_has_permission(comment_ref, "read", principal.user))
				self.assertEqual(self.take_denial(), read_denied)
				self.assertTrue(ticket_guard.comment_has_permission(comment_ref, "write", principal.user))
				self.assertEqual(ticket_guard.comment_permission_query_conditions(principal.user), "1=0")
				self.assertIsNone(self.take_denial())
		for user in (agent.user, "Administrator"):
			self.assertTrue(ticket_guard.todo_has_permission(todo_ref, "read", user), user)
			self.assertIsNone(ticket_guard.todo_permission_query_conditions(user), user)
			self.assertTrue(ticket_guard.comment_has_permission(comment_ref, "read", user), user)
			self.assertIsNone(ticket_guard.comment_permission_query_conditions(user), user)
		self.assertEqual(self.snapshot(ticket), before)

	def test_assign_wrappers_refuse_both_ai_roles_before_delegating(self) -> None:
		"""All four ``desk_guard`` assign wrappers refuse both AI roles before delegating (``ProtectedRecordError``,
		one recorded ``permission_denied`` / ``native_permission_layer`` denial on the ticket), whether the ticket is
		assigned or not and with an empty ``assign_to`` (``assign_to.add`` would return the current assignment),
		so ``remove_multiple`` offers no assignment oracle. ``add_multiple`` and ``remove_multiple`` record the
		FIRST name of their parsed list as the target (the wrapper's own parsing, which the gate path does not
		use). Nothing is assigned or removed. Staff delegation is tested over HTTP in
		``TestStaffNativeBehaviour``."""
		agent = self.tickets.agent()
		unassigned, assigned = self.tickets.ticket(), self.tickets.ticket()
		added = http(
			"POST",
			f"{ASSIGN}add",
			headers=agent.auth,
			data={"doctype": TICKET, "name": assigned, "assign_to": frappe.as_json([agent.user])},
		)
		self.assertEqual(added.status, 200, added.body)
		listed = frappe.as_json([agent.user])

		def calls(name: str):
			return (
				(
					"add",
					lambda: desk_guard.assign_add(
						args={"doctype": TICKET, "name": name, "assign_to": listed}
					),
				),
				(
					"add, empty assign_to",
					lambda: desk_guard.assign_add(args={"doctype": TICKET, "name": name, "assign_to": "[]"}),
				),
				(
					"add_multiple",
					lambda: desk_guard.assign_add_multiple(
						args={"doctype": TICKET, "name": frappe.as_json([name, "other"]), "assign_to": listed}
					),
				),
				("remove", lambda: desk_guard.assign_remove(doctype=TICKET, name=name, assign_to=agent.user)),
				(
					"remove_multiple",
					lambda: desk_guard.assign_remove_multiple(
						doctype=TICKET, names=frappe.as_json([name, "other"])
					),
				),
			)

		for principal in self.roles():
			for name in (unassigned, assigned):
				for label, call in calls(name):
					with self.subTest((principal.user, label, name)), self.as_user(principal.user):
						with self.assertRaises(ProtectedRecordError) as raised:
							call()
						self.assertEqual(
							self.take_denial(),
							denial(TICKET, name, "permission_denied", "native_permission_layer"),
						)
						self.assertNotIn(agent.user, str(raised.exception))
		self.assertEqual([t.allocated_to for t in self.tickets.open_todos(assigned)], [agent.user])
		self.assertEqual(self.tickets.open_todos(unassigned), [])

	def test_get_first_ticket_wrapper_refuses_both_ai_roles(self) -> None:
		"""``desk_guard.get_first_ticket`` refuses both AI roles (``PermissionError``) with and without a ticket
		argument; it records nothing (the onboarding method names no audited DocType)."""
		ticket = self.tickets.ticket()
		for principal in self.roles():
			with self.as_user(principal.user):
				for kwargs in ({}, {"ticket": ticket}):
					with self.subTest((principal.user, kwargs)), self.assertRaises(frappe.PermissionError):
						desk_guard.get_first_ticket(**kwargs)
				self.assertIsNone(self.take_denial())
