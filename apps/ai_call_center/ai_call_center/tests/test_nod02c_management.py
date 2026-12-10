"""NOD-02c management proposal -> Desk approval -> single execution (docs/12 §3 "NOD-02c").

Committing tests over Frappe's real WSGI application (tests/support.py): the requester calls with their
own API key (Nod), the approver with a real logged-in Desk session (``sid`` cookie + the session's CSRF
token, bound to the session exactly as loading ``/desk`` does). Everything a test commits is removed
in cleanup; the CI residue check counts ``AI Management Proposal`` rows too.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import frappe
from frappe.core.doctype.user.user import generate_keys
from frappe.installer import update_site_config
from frappe.utils import get_bench_path, now_datetime

from ai_call_center import boundary, management, nod_access, staff_sessions
from ai_call_center.api import management as management_api  # registers the methods
from ai_call_center.session_ids import stored_sid
from ai_call_center.tests.support import (
	PUBLISHED_METHODS,
	Principal,
	bind_csrf_token,
	events_for,
	http,
	operations_for,
	start_http,
	unique,
)
from ai_call_center.tests.test_boundary import BoundaryTestCase
from ai_call_center.tests.test_nod02b_read_tools import QuietResidue

PROPOSAL = "AI Management Proposal"
TICKET = "HD Ticket"
MANAGER = "Agent Manager"
SUPERVISOR = nod_access.SUPERVISOR_ROLE  # C-prime requester: the own-team Nod-only supervisor
AUTOMATION = "AI Automation"
PATH = "/api/method/ai_call_center.api.management."
REQUEST = "ai_call_center.api.management.request_action"
APPROVE = "ai_call_center.api.management.approve_action"
EXECUTE = "ai_call_center.api.management.execute_action"


def _reset_outgoing_account() -> None:
	"""`EmailAccount.find_outgoing` memoizes a dummy account in `frappe.local`; never leave one behind."""
	frappe.local.outgoing_email_account = {}


class ManagementTestCase(BoundaryTestCase):
	def setUp(self) -> None:
		# Registered first, so it runs last (after Residue.cleanup has deleted the test users).
		self.addCleanup(self._remove_unowned_rows)
		super().setUp()
		# I2b / D2: execute_action refuses every caller while the site-wide execute policy is off. These tests prove the
		# execution paths work with the policy on; the refusal with it off is in tests/test_flow_guard.py.
		self.configure_execute_switch(1)
		# Fixture users get no assignment e-mail (CI builds no assets; see test_nod02b_read_tools.QuietResidue).
		self.residue = QuietResidue()
		self.addCleanup(self.residue.cleanup)
		self.addCleanup(_reset_outgoing_account)
		nod_access.apply()  # what after_install / after_migrate run (idempotent)
		self.tickets: list[str] = []
		self.agents: list[str] = []
		self.teams: list[str] = []
		self.proposals: set[str] = set()
		self.created_roles: list[str] = []
		self.started = now_datetime()
		self.started_epoch = time.time()
		self.addCleanup(self._cleanup)

	def configure_execute_switch(self, value: Any) -> None:
		"""Site config for the site-wide execute policy (``management.EXECUTE_POLICY_FLAG``), restored after the test."""
		key = management.EXECUTE_POLICY_FLAG
		absent = object()
		persisted = frappe.get_site_config().get(key, absent)  # snapshot: a reused site may carry an explicit value
		in_memory = frappe.local.conf.get(key, absent)
		update_site_config(key, value)
		frappe.local.conf[key] = value

		def restore() -> None:
			update_site_config(key, "None" if persisted is absent else persisted)  # "None" removes the key
			if in_memory is absent:
				frappe.local.conf.pop(key, None)
			else:
				frappe.local.conf[key] = in_memory

		self.addCleanup(restore)

	# --- cleanup ----------------------------------------------------------------------------------

	def _cleanup(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		users = tuple(self.residue.users) or ("",)
		self.proposals.update(frappe.get_all(PROPOSAL, filters={"principal_id": ["in", users]}, pluck="name"))
		frappe.db.delete("Notification Log", {"for_user": ["in", users]})  # complete: no mail job, no residue
		if self.proposals:
			frappe.db.sql(
				"DELETE FROM `tabAI Management Proposal` WHERE name IN %s", (tuple(self.proposals),)
			)
		for ticket in self.tickets:
			todos = frappe.get_all("ToDo", {"reference_type": TICKET, "reference_name": ticket}, pluck="name")
			for todo in todos:
				frappe.db.delete("Version", {"ref_doctype": "ToDo", "docname": todo})
				frappe.db.delete("ToDo", {"name": todo})
			for doctype, filters in (
				("Comment", {"reference_doctype": TICKET, "reference_name": ticket}),
				("Communication", {"reference_doctype": TICKET, "reference_name": ticket}),
				("Version", {"ref_doctype": TICKET, "docname": ticket}),
				("Notification Log", {"document_type": TICKET, "document_name": ticket}),
				("DocShare", {"share_doctype": TICKET, "share_name": ticket}),
			):
				frappe.db.delete(doctype, filters)
			frappe.db.delete(TICKET, {"name": ticket})
		frappe.db.commit()
		for team in self.teams:
			if frappe.db.exists("HD Team", team):
				frappe.delete_doc("HD Team", team, ignore_permissions=True, force=True)  # also its rule
		for agent in self.agents:
			if frappe.db.exists("HD Agent", agent):
				frappe.delete_doc("HD Agent", agent, ignore_permissions=True, force=True)
		frappe.db.delete("Activity Log", {"user": ["in", users]})
		frappe.db.commit()

	def _remove_unowned_rows(self) -> None:
		"""Audit rows whose actor is not a test user and that carry no test correlation ID: SEC-02d
		revocations and sweep transitions (Administrator)."""
		frappe.db.rollback()
		users = tuple(self.residue.users) or ("",)
		frappe.db.sql(
			"DELETE FROM `tabAI Action Log` WHERE action = %s AND target_name IN %s",
			(staff_sessions.ACTION, users),
		)
		if self.proposals:
			frappe.db.sql(
				"DELETE FROM `tabAI Action Log` WHERE target_doctype = %s AND target_name IN %s",
				(PROPOSAL, tuple(self.proposals)),
			)
		for role in self.created_roles:
			frappe.db.delete("Has Role", {"role": role})
			frappe.db.delete("Role", {"name": role})
		frappe.db.commit()

	# --- fixtures -----------------------------------------------------------------------------------

	def manager(self, label: str, roles: list[str] | None = None, *, team: str | None = None) -> Principal:
		"""A Nod principal with an API key. Default: the C-prime requester, an own-team ``AI Team Supervisor`` in the
		test's default team (``team`` overrides the team and is the only team it joins)."""
		principal = self.residue.user(label, roles or [SUPERVISOR])
		self.add_to_team(team or self.default_team(), principal.user)
		return principal

	def default_team(self) -> str:
		if not getattr(self, "_default_team", None):
			self._default_team = self.team()
		return self._default_team

	def desk(self, label: str, roles: list[str] | None = None) -> tuple[Principal, dict[str, str]]:
		"""A user with an API key and a real logged-in Desk session; returns (principal, Desk headers)."""
		password = frappe.generate_hash(length=24)
		principal = self.residue.user(label, roles or [MANAGER], password=password)
		login = http("POST", "/api/method/login", data={"usr": principal.user, "pwd": password})
		self.assertEqual(login.status, 200, login.body)
		sid = login.cookies["sid"]
		# What loading /desk does (frappe.sessions.get_csrf_token, sessions.py:202-206).
		token = frappe.generate_hash()
		bind_csrf_token(sid, token)
		return principal, {"Cookie": f"sid={sid}", "X-Frappe-CSRF-Token": token}

	def ensure_role(self, role: str) -> None:
		"""``AI Automation`` is seeded by AUTO-02; until then the tests create it (and remove it again)."""
		if not frappe.db.exists("Role", role):
			frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 0}).insert(
				ignore_permissions=True
			)
			frappe.db.commit()
			self.created_roles.append(role)

	def agent(self, label: str = "assignee", *, team: str | None = None) -> str:
		"""An eligible assignee: role ``Agent``, an active ``HD Agent`` record and a member of ``team`` (default:
		the test's default team, which ``ticket()`` also uses). ``management._assignee_eligible`` requires
		membership of the ticket's team whenever the ticket has one, and C-prime tickets always do (the
		requester's own-team scope needs an ``agent_group``)."""
		principal = self.residue.user(label, ["Agent"], keys=False)
		frappe.get_doc(
			{"doctype": "HD Agent", "user": principal.user, "agent_name": label, "is_active": 1}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.agents.append(principal.user)
		self.add_to_team(team or self.default_team(), principal.user)
		return principal.user

	def team(self) -> str:
		"""An HD Team with one synthetic member: `HD Team.users` is mandatory in Helpdesk and the team's
		Assignment Rule needs a member. The member is a residue-tracked test user (no keys)."""
		name = unique("team")
		member = self.residue.user("member", ["Agent"], keys=False).user
		frappe.get_doc({"doctype": "HD Team", "team_name": name, "users": [{"user": member}]}).insert(
			ignore_permissions=True
		)
		frappe.db.commit()
		self.teams.append(name)
		return name

	def ticket(self, team: str | None = None) -> str:
		"""A native ticket by Administrator without description/requester: no acknowledgement e-mail. In the
		test's default team unless ``team`` is given (the requester's own-team scope needs an agent group)."""
		frappe.set_user("Administrator")
		doc = frappe.get_doc(
			{
				"doctype": TICKET,
				"subject": unique("ticket"),
				"via_customer_portal": 1,
				"priority": "Medium",
				"agent_group": team or self.default_team(),
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.tickets.append(str(doc.name))
		return str(doc.name)

	def restrict_tickets_by_team(self) -> None:
		"""Helpdesk team restrictions on (restored in cleanup), as docs/15 asks of a production site."""
		frappe.db.rollback()
		fields = ("restrict_tickets_by_agent_group", "do_not_restrict_tickets_without_an_agent_group")
		original = {field: frappe.db.get_single_value("HD Settings", field) for field in fields}

		def restore() -> None:
			frappe.db.rollback()
			for field, value in original.items():
				frappe.db.set_single_value("HD Settings", field, value)
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.set_single_value("HD Settings", "restrict_tickets_by_agent_group", 1)
		frappe.db.set_single_value("HD Settings", "do_not_restrict_tickets_without_an_agent_group", 0)
		frappe.db.commit()

	def add_to_team(self, team: str, user: str) -> None:
		"""A raw ``HD Team Member`` row (Helpdesk reads membership from it; no Team hooks involved)."""
		frappe.db.rollback()
		# No explicit name: HD Team Member is ``autoincrement`` (frappe/model/naming.py), so the database
		# assigns it; a hash name fails on the integer column ("Incorrect integer value").
		member = frappe.get_doc(
			{
				"doctype": "HD Team Member",
				"parent": team,
				"parenttype": "HD Team",
				"parentfield": "users",
				"user": user,
				"idx": 99,
			}
		)
		member.insert(ignore_permissions=True)
		frappe.db.commit()

	def remove_from_team(self, team: str, user: str) -> None:
		frappe.db.rollback()
		frappe.db.delete("HD Team Member", {"parent": team, "parenttype": "HD Team", "user": user})
		frappe.db.commit()

	def drop_manager_role(self, user: str) -> None:
		"""SEC-02d also revokes the user's sessions and API key after commit."""
		frappe.db.rollback()  # fresh snapshot: the locking User read in save() must see the latest row
		doc = frappe.get_doc("User", user)
		doc.set("roles", [{"role": "Agent"}])
		doc.save(ignore_permissions=True)
		frappe.db.commit()

	def grant_role_without_revocation(self, user: str, role: str) -> None:
		"""A ``Has Role`` row written by raw SQL, as a database-level edit (bench console / SQL) would: no document
		event, so SEC-02d does not revoke the user's Desk session (a native grant does, and then the session
		answers 401 ``session_expired`` instead of the refusal under test) and the cached role set stays as it was.
		This is the residual path ``management.refuse_machine_principal`` and ``require_roles_now`` defend
		against; the user's cleanup removes the row with the user."""
		frappe.db.rollback()
		now = now_datetime()
		frappe.db.sql(
			"INSERT INTO `tabHas Role` (name, creation, modified, modified_by, owner, docstatus, idx, role, "
			"parent, parentfield, parenttype) VALUES (%s, %s, %s, 'Administrator', 'Administrator', 0, 99, %s, "
			"%s, 'roles', 'User')",
			(frappe.generate_hash(length=10), now, now, role, user),
		)
		frappe.db.commit()

	def hd_agent_record(self, principal: Principal) -> None:
		"""An active ``HD Agent`` record for a Nod-only supervisor: Helpdesk adds the ``Agent`` role on insert and it is
		removed again, so the user stays restricted (as ``test_nod02b_read_tools.make_agent``). SEC-02d clears the
		user's API key after the commit; new credentials are issued so its requests authenticate."""
		frappe.db.rollback()
		user = principal.user
		frappe.get_doc({"doctype": "HD Agent", "user": user, "agent_name": user, "is_active": 1}).insert(
			ignore_permissions=True
		)
		self.agents.append(user)
		frappe.get_doc("User", user).remove_roles("Agent")
		frappe.db.commit()  # SEC-02d revocation runs in this commit's after-commit hook
		frappe.db.rollback()  # fresh snapshot: read what the hook committed
		secret = {"doctype": "User", "name": user, "fieldname": "api_secret"}
		revoked = not (frappe.db.get_value("User", user, "api_key") and frappe.db.exists("__Auth", secret))
		if principal.api_key and revoked:
			principal.api_secret = generate_keys(user)["api_secret"]
			principal.api_key = frappe.db.get_value("User", user, "api_key")
			frappe.db.commit()

	def native_assign(self, ticket: str, user: str) -> None:
		"""A native assignment by staff (a ``ToDo`` insert, as Frappe's assign does): rewrites ``HD Ticket._assign``
		without bumping the ticket's ``modified``."""
		frappe.db.rollback()
		frappe.set_user("Administrator")
		frappe.get_doc(
			{
				"doctype": "ToDo",
				"allocated_to": user,
				"reference_type": TICKET,
				"reference_name": ticket,
				"assigned_by": "Administrator",
				"description": "native assignment",
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()

	def native_unassign(self, ticket: str) -> None:
		"""A native unassignment by staff: every open ``ToDo`` of the ticket is cancelled."""
		frappe.db.rollback()
		frappe.set_user("Administrator")
		names = frappe.get_all(
			"ToDo",
			filters={"reference_type": TICKET, "reference_name": ticket, "status": "Open"},
			pluck="name",
		)
		self.assertTrue(names)  # the team's Assignment Rule assigned the ticket when it was inserted
		for name in names:
			todo = frappe.get_doc("ToDo", name)
			todo.status = "Cancelled"
			todo.save(ignore_permissions=True)
		frappe.db.commit()

	# --- calls ----------------------------------------------------------------------------------------

	def call(self, method: str, headers: dict[str, str], body: dict[str, Any], *, key: str | None = None):
		headers = {"Idempotency-Key": key or unique("key"), **headers}
		return http("POST", f"{PATH}{method}", headers=headers, json_body=body)

	def request(self, principal: Principal, ticket: str, *, action="reassign_ticket", args=None, **kw):
		corr = kw.pop("corr", None) or self.residue.correlation("req")
		body = {
			"action": action,
			"target_id": ticket,
			"args": {} if args is None else args,
			"reason": kw.pop("reason", "Synthetic workload balancing"),
			"expected_version": kw.pop("expected", None) or self.version(ticket),
		}
		response = self.call("request_action", {**principal.auth, **corr}, body, key=kw.pop("key", None))
		if response.status == 200:
			self.proposals.add(response.message["data"]["proposal_id"])
		return response

	def approve(self, headers: dict[str, str], proposal: str, *, approve=True, key=None, corr=None):
		corr = corr or self.residue.correlation("approve")
		body = {"proposal_id": proposal, "approve": approve}
		return self.call("approve_action", {**headers, **corr}, body, key=key)

	def execute(self, principal: Principal, proposal: str, approval_id: str, *, key=None, corr=None):
		corr = corr or self.residue.correlation("exec")
		body = {"proposal_id": proposal, "approval_id": approval_id}
		return self.call("execute_action", {**principal.auth, **corr}, body, key=key)

	# --- reads ----------------------------------------------------------------------------------------

	def version(self, ticket: str) -> str:
		frappe.db.rollback()
		return str(frappe.db.get_value(TICKET, ticket, "modified"))

	def todos(self, ticket: str) -> list[str]:
		frappe.db.rollback()
		return frappe.get_all(
			"ToDo",
			filters={"reference_type": TICKET, "reference_name": ticket, "status": "Open"},
			pluck="allocated_to",
		)

	def proposal(self, name: str) -> Any:
		frappe.db.rollback()
		return frappe.db.get_value(PROPOSAL, name, "*", as_dict=True)

	def snapshot(self, ticket: str, proposal: str | None = None) -> tuple:
		"""Everything a refused call must leave unchanged (target, assignments, outbound, proposal)."""
		row = self.proposal(proposal) if proposal else None
		frappe.db.rollback()
		return (
			self.version(ticket),
			sorted(self.todos(ticket)),
			frappe.db.get_value(TICKET, ticket, "_assign"),
			frappe.db.count("Email Queue"),
			frappe.db.count("ToDo", {"reference_type": TICKET, "reference_name": ticket}),
			{k: row[k] for k in ("status", "approved_by", "consumed_at", "execute_operation")}
			if row
			else None,
		)

	def assertDenied(self, response, status: int, code: str, corr: dict[str, str], **row) -> Any:
		"""Envelope + exactly one durable denial row (read back on a fresh snapshot). A 401 must never stand in
		for a 403 denial: the principal's own request must have authenticated."""
		if status != 401:
			self.assertNotEqual(response.status, 401, response.body)
		self.assertError(response, status, code)
		return self.assertOneDenialRow(corr["X-Correlation-ID"], result_code=code, **row)

	# --- scenarios ------------------------------------------------------------------------------------

	def proposed(self, **kw) -> dict[str, Any]:
		requester = self.manager("requester")
		approver, desk = self.desk("approver")
		assignee = kw.pop("assignee", None) or self.agent()
		ticket = kw.pop("ticket", None) or self.ticket()
		response = self.request(requester, ticket, args={"assignee": assignee}, **kw)
		self.assertEqual(response.status, 200, response.body)
		return {
			"requester": requester,
			"approver": approver,
			"desk": desk,
			"assignee": assignee,
			"ticket": ticket,
			"proposal": response.message["data"]["proposal_id"],
			"request": response,
		}

	def approved(self, **kw) -> dict[str, Any]:
		s = self.proposed(**kw)
		response = self.approve(s["desk"], s["proposal"])
		self.assertEqual(response.status, 200, response.body)
		s["approval_id"] = response.message["data"]["approval_id"]
		s["approve"] = response
		return s


class TestHappyPath(ManagementTestCase):
	def test_e2e18_propose_approve_execute_reassigns_once_and_audits_both_humans(self) -> None:
		previous = self.agent("previous")
		ticket = self.ticket()
		frappe.get_doc(  # an existing native assignment (by Administrator) that the action replaces
			{
				"doctype": "ToDo",
				"allocated_to": previous,
				"reference_type": TICKET,
				"reference_name": ticket,
				"assigned_by": "Administrator",
				"description": "pre-existing",
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		# The ticket is in a team, so the team's Assignment Rule assigned it (to the team's member) when it was
		# inserted; the previous assignee is added to that.
		assigned = sorted(self.todos(ticket))
		self.assertIn(previous, assigned)
		self.assertEqual(len(assigned), 2, assigned)
		s = self.proposed(ticket=ticket)
		data = s["request"].message["data"]
		self.assertEqual(set(data), {"proposal_id", "status", "summary", "expires_at"})
		self.assertEqual(data["status"], "proposed")
		self.assertEqual(sorted(self.todos(ticket)), assigned)  # request_action never mutates the target
		emails = frappe.db.count("Email Queue")
		notifications = frappe.db.count("Notification Log", {"document_name": ticket})  # baseline after setup

		approve = self.approve(s["desk"], s["proposal"])
		self.assertEqual(approve.status, 200, approve.body)
		approval = approve.message["data"]
		self.assertEqual(set(approval), {"proposal_id", "status", "expires_at", "approval_id"})
		row = self.proposal(s["proposal"])
		self.assertEqual((row.status, row.approved_by), ("approved", s["approver"].user))
		self.assertTrue(row.approver_session_hash.startswith("v1:"))
		self.assertTrue(row.approval_token_hash.startswith("v1:"))
		window = (row.approval_expires_at - row.approved_at).total_seconds()
		self.assertAlmostEqual(window, management.APPROVAL_TTL_MINUTES * 60, delta=1)

		before = self.version(ticket)
		response = self.execute(s["requester"], s["proposal"], approval["approval_id"])
		self.assertEqual(response.status, 200, response.body)
		result = response.message
		self.assertEqual(result["status"], "committed")
		self.assertEqual(result["data"]["assignee"], s["assignee"])
		self.assertEqual(self.todos(ticket), [s["assignee"]])
		frappe.db.rollback()
		self.assertEqual(json.loads(frappe.db.get_value(TICKET, ticket, "_assign")), [s["assignee"]])
		self.assertNotEqual(self.version(ticket), before)  # the reassignment is a new version
		self.assertEqual(result["data"]["version"], self.version(ticket))
		self.assertEqual(frappe.db.count("Email Queue"), emails)  # no outbound message queued
		# Setup's native assignments (the rule's, the pre-existing ToDo) already notified for this ticket; executing
		# the action adds none, and nothing is ever sent to the new assignee.
		self.assertEqual(frappe.db.count("Notification Log", {"document_name": ticket}), notifications)
		self.assertEqual(frappe.db.count("Notification Log", {"for_user": s["assignee"]}), 0)
		row = self.proposal(s["proposal"])
		self.assertEqual(row.status, "executed")
		self.assertTrue(row.consumed_at)

		# Audit: request by the requester, decision by the approver, execution + consumption naming both.
		log = frappe.get_doc("AI Action Log", result["data"]["action_log_id"])
		self.assertEqual(
			(log.actor, log.action, log.approval),
			(s["requester"].user, "management.approval_consumed", s["proposal"]),
		)
		details = json.loads(log.details)
		self.assertEqual(
			(details["requested_by"], details["approved_by"]), (s["requester"].user, s["approver"].user)
		)
		frappe.db.rollback()
		rows = frappe.get_all(
			"AI Action Log",
			filters={"actor": ["in", [s["requester"].user, s["approver"].user]]},
			fields=["actor", "action", "outcome"],
		)
		self.assertEqual(
			sorted((r.actor, r.action, r.outcome) for r in rows),
			sorted(
				[
					(s["requester"].user, REQUEST, "success"),
					(s["approver"].user, APPROVE, "success"),
					(s["requester"].user, EXECUTE, "success"),
					(s["requester"].user, "management.approval_consumed", "success"),
				]
			),
		)

	def test_oc13_operations_kinds_and_event_rows(self) -> None:
		s = self.approved()
		self.assertEqual(self.execute(s["requester"], s["proposal"], s["approval_id"]).status, 200)
		for user, method in (
			(s["requester"].user, REQUEST),
			(s["approver"].user, APPROVE),
			(s["requester"].user, EXECUTE),
		):
			published = PUBLISHED_METHODS[method]
			ops = [op for op in operations_for(user) if op.kind == published["kind"]]
			self.assertEqual(len(ops), 1, (method, ops))
			self.assertEqual(ops[0].status, "committed")
			expected = published["events"]
			if isinstance(expected, dict):
				expected = expected["reassign_ticket"]
			self.assertEqual(tuple(e.event_type for e in events_for(ops[0].name)), expected, method)

	def test_request_callback_emits_callback_requested_and_changes_no_record(self) -> None:
		requester = self.manager("requester")
		_approver, desk = self.desk("approver")
		ticket = self.ticket()
		response = self.request(requester, ticket, action="request_callback")
		self.assertEqual(response.status, 200, response.body)
		proposal = response.message["data"]["proposal_id"]
		approval = self.approve(desk, proposal).message["data"]["approval_id"]
		before = self.snapshot(ticket)
		response = self.execute(requester, proposal, approval)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(self.snapshot(ticket), before)  # no record changed, nothing queued
		(op,) = [op for op in operations_for(requester.user) if op.kind == management.KIND_EXECUTE]
		self.assertEqual(
			[(e.event_type, e.entity_type, e.entity_id) for e in events_for(op.name)],
			[("callback.requested", TICKET, ticket)],
		)
		self.assertEqual(PUBLISHED_METHODS[EXECUTE]["events"]["request_callback"], ("callback.requested",))

	def test_reject_decision_is_final_and_unexecutable(self) -> None:
		s = self.proposed()
		response = self.approve(s["desk"], s["proposal"], approve=False)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.message["data"], {"proposal_id": s["proposal"], "status": "rejected"})
		self.assertEqual(self.proposal(s["proposal"]).status, "rejected")
		before = self.snapshot(s["ticket"], s["proposal"])
		corr = self.residue.correlation("rejected")
		response = self.execute(s["requester"], s["proposal"], "apv_guess", corr=corr)
		self.assertDenied(response, 404, "not_found", corr, reason="proposal_not_found")
		self.assertEqual(self.snapshot(s["ticket"], s["proposal"]), before)


class TestApprovalAuthentication(ManagementTestCase):
	def test_approve_with_api_key_or_mixed_credentials_is_rejected(self) -> None:
		s = self.proposed()
		before = self.snapshot(s["ticket"], s["proposal"])
		corr = self.residue.correlation("apikey")
		response = self.approve(s["approver"].auth, s["proposal"], corr=corr)
		self.assertDenied(
			response, 403, "forbidden", corr, actor=s["approver"].user, reason="interactive_session_required"
		)
		corr = self.residue.correlation("mixed")  # the Desk session plus an Authorization header
		response = self.approve({**s["desk"], **s["approver"].auth}, s["proposal"], corr=corr)
		self.assertDenied(response, 403, "forbidden", corr, reason="interactive_session_required")
		self.assertEqual(self.snapshot(s["ticket"], s["proposal"]), before)

	def test_approve_without_or_with_wrong_csrf_token_is_rejected(self) -> None:
		s = self.proposed()
		before = self.snapshot(s["ticket"], s["proposal"])
		cookie = {"Cookie": s["desk"]["Cookie"]}
		for label, headers in (("nocsrf", cookie), ("badcsrf", {**cookie, "X-Frappe-CSRF-Token": "wrong"})):
			corr = self.residue.correlation(label)
			# Frappe rejects in init_request (CSRFTokenError); the boundary audits it (E-01/E-02).
			response = self.approve(headers, s["proposal"], corr=corr)
			self.assertDenied(response, 401, "unauthenticated", corr, reason="credential_rejected")
		self.assertEqual(self.snapshot(s["ticket"], s["proposal"]), before)

	def test_self_approval_is_rejected(self) -> None:
		"""C-prime: the requester is a supervisor with a Desk session. It holds no approver role, so it cannot decide
		its own proposal (role_missing); the approver must be another Agent Manager (self_approval_forbidden)."""
		requester, desk = self.desk("self", [SUPERVISOR])
		self.add_to_team(self.default_team(), requester.user)  # own team: it may request on the ticket
		ticket = self.ticket()
		response = self.request(requester, ticket, args={"assignee": self.agent()})
		self.assertEqual(response.status, 200, response.body)  # control: the same principal may request
		proposal = response.message["data"]["proposal_id"]
		corr = self.residue.correlation("self")
		response = self.approve(desk, proposal, corr=corr)
		self.assertDenied(response, 403, "forbidden", corr, actor=requester.user, reason="role_missing")
		self.assertEqual(self.proposal(proposal).status, "proposed")
		_approver, approver_desk = self.desk("approver")
		self.assertEqual(
			self.approve(approver_desk, proposal).status, 200
		)  # control: another approver may decide

	def test_approver_without_authority_is_rejected(self) -> None:
		s = self.proposed()
		agent, agent_desk = self.desk("agentonly", ["Agent"])
		corr = self.residue.correlation("noauth")
		response = self.approve(agent_desk, s["proposal"], corr=corr)
		self.assertDenied(response, 403, "forbidden", corr, actor=agent.user, reason="role_missing")
		bot, bot_desk = self.desk("botmgr", [MANAGER])  # Desk login first: login is refused for AI Automation
		self.ensure_role(AUTOMATION)
		self.grant_role_without_revocation(bot.user, AUTOMATION)
		frappe.db.rollback()
		self.assertEqual(
			frappe.db.count("Sessions", {"user": bot.user}), 1
		)  # control: the Desk session is live
		corr = self.residue.correlation("botmgr")
		response = self.approve(bot_desk, s["proposal"], corr=corr)
		self.assertDenied(
			response, 403, "forbidden", corr, actor=bot.user, reason="machine_principal_refused"
		)
		self.assertEqual(self.proposal(s["proposal"]).status, "proposed")

	def test_approval_replay_returns_no_approval_id(self) -> None:
		s = self.proposed()
		key = unique("key")
		first = self.approve(s["desk"], s["proposal"], key=key)
		self.assertIn("approval_id", first.message["data"])
		replay = self.approve(s["desk"], s["proposal"], key=key)
		self.assertEqual(replay.status, 200, replay.body)
		self.assertEqual(replay.message["operation_id"], first.message["operation_id"])
		self.assertNotIn("approval_id", replay.message["data"])  # credential-issuing replay rule (§3)
		corr = self.residue.correlation("again")  # a second decision under a new key is refused
		response = self.approve(s["desk"], s["proposal"], corr=corr)
		self.assertDenied(response, 403, "policy_refused", corr, reason="proposal_not_pending")


class TestExecutionRefusals(ManagementTestCase):
	"""E2E-34: expired, replayed, wrong actor, changed target/version -> denied, audited, no mutation."""

	def test_expired_proposal_cannot_be_approved(self) -> None:
		s = self.proposed()
		corr = self.residue.correlation("pexp")
		later = now_datetime() + timedelta(minutes=management.PROPOSAL_TTL_MINUTES + 1)
		with patch("ai_call_center.management._now", return_value=later):
			response = self.approve(s["desk"], s["proposal"], corr=corr)
		self.assertDenied(response, 403, "policy_refused", corr, reason="proposal_expired")
		self.assertEqual(self.proposal(s["proposal"]).status, "proposed")

	def test_expired_approval_cannot_be_executed(self) -> None:
		s = self.approved()
		before = self.snapshot(s["ticket"], s["proposal"])
		corr = self.residue.correlation("aexp")
		later = now_datetime() + timedelta(minutes=management.APPROVAL_TTL_MINUTES + 1)
		with patch("ai_call_center.management._now", return_value=later):
			response = self.execute(s["requester"], s["proposal"], s["approval_id"], corr=corr)
		self.assertDenied(response, 403, "policy_refused", corr, reason="approval_expired")
		self.assertEqual(self.snapshot(s["ticket"], s["proposal"]), before)

	def test_replayed_execute_returns_stored_result_without_second_mutation(self) -> None:
		s = self.approved()
		key = unique("key")
		first = self.execute(s["requester"], s["proposal"], s["approval_id"], key=key)
		self.assertEqual(first.status, 200, first.body)
		after = self.snapshot(s["ticket"], s["proposal"])
		replay = self.execute(s["requester"], s["proposal"], s["approval_id"], key=key)
		self.assertEqual(replay.status, 200, replay.body)
		self.assertEqual(replay.message["operation_id"], first.message["operation_id"])
		self.assertEqual(replay.message["data"], first.message["data"])
		corr = self.residue.correlation("newkey")
		response = self.execute(s["requester"], s["proposal"], s["approval_id"], corr=corr)
		self.assertDenied(response, 403, "policy_refused", corr, reason="approval_consumed")
		self.assertEqual(self.snapshot(s["ticket"], s["proposal"]), after)
		executed = [o for o in operations_for(s["requester"].user) if o.kind == management.KIND_EXECUTE]
		self.assertEqual(len(executed), 1)

	def test_wrong_requester_is_indistinguishable_from_not_found(self) -> None:
		s = self.approved()
		other = self.manager("other")
		before = self.snapshot(s["ticket"], s["proposal"])
		cases = (
			("other", other, s["proposal"], s["approval_id"]),  # another manager, the real approval ID
			("wrongid", s["requester"], s["proposal"], "apv_" + "x" * 43),  # the requester, wrong ID
			("missing", s["requester"], unique("nope"), s["approval_id"]),  # no such proposal
		)
		messages = []
		for label, principal, proposal, approval in cases:
			corr = self.residue.correlation(label)
			response = self.execute(principal, proposal, approval, corr=corr)
			row = self.assertDenied(
				response, 404, "not_found", corr, actor=principal.user, reason="proposal_not_found"
			)
			self.assertIsNone(row.target_name)
			messages.append({k: v for k, v in response.message.items() if k != "correlation_id"})
		self.assertEqual(messages[0], messages[1])
		self.assertEqual(messages[1], messages[2])
		self.assertEqual(self.snapshot(s["ticket"], s["proposal"]), before)

	def test_changed_version_between_approve_and_execute_is_rejected(self) -> None:
		s = self.approved()
		doc = frappe.get_doc(TICKET, s["ticket"])
		doc.subject = unique("edited")  # a native staff edit after the approval
		doc.save(ignore_permissions=True)
		frappe.db.commit()
		before = self.snapshot(s["ticket"], s["proposal"])
		corr = self.residue.correlation("version")
		response = self.execute(s["requester"], s["proposal"], s["approval_id"], corr=corr)
		self.assertDenied(response, 409, "version_conflict", corr, reason="version_mismatch")
		self.assertEqual(self.snapshot(s["ticket"], s["proposal"]), before)

	def test_native_assignment_added_after_approval_is_not_overwritten(self) -> None:
		"""Frappe's native assign rewrites ``ToDo``/``_assign`` without bumping ``modified``: the stale approval must
		still be refused (assignment fingerprint) and must not cancel the newer assignment."""
		s = self.approved()
		newer = self.agent("newer")
		version = self.version(s["ticket"])
		self.native_assign(s["ticket"], newer)
		self.assertEqual(self.version(s["ticket"]), version)  # premise: the version check alone cannot see it
		self.assertIn(newer, self.todos(s["ticket"]))
		before = self.snapshot(s["ticket"], s["proposal"])
		corr = self.residue.correlation("native-add")
		response = self.execute(s["requester"], s["proposal"], s["approval_id"], corr=corr)
		self.assertDenied(
			response, 409, "version_conflict", corr, actor=s["requester"].user, reason="version_mismatch"
		)
		self.assertEqual(self.snapshot(s["ticket"], s["proposal"]), before)
		self.assertIn(newer, self.todos(s["ticket"]))
		self.assertNotIn(s["assignee"], self.todos(s["ticket"]))
		self.assertEqual(self.proposal(s["proposal"]).status, "approved")  # nothing was consumed

	def test_native_unassignment_after_approval_is_not_overwritten(self) -> None:
		s = self.approved()
		version = self.version(s["ticket"])
		self.native_unassign(s["ticket"])
		self.assertEqual(self.version(s["ticket"]), version)
		self.assertEqual(self.todos(s["ticket"]), [])
		before = self.snapshot(s["ticket"], s["proposal"])
		corr = self.residue.correlation("native-cancel")
		response = self.execute(s["requester"], s["proposal"], s["approval_id"], corr=corr)
		self.assertDenied(
			response, 409, "version_conflict", corr, actor=s["requester"].user, reason="version_mismatch"
		)
		self.assertEqual(self.snapshot(s["ticket"], s["proposal"]), before)
		self.assertEqual(self.todos(s["ticket"]), [])
		self.assertEqual(self.proposal(s["proposal"]).status, "approved")

	def test_native_assignment_between_request_and_approval_is_refused(self) -> None:
		s = self.proposed()
		newer = self.agent("newer")
		version = self.version(s["ticket"])
		self.native_assign(s["ticket"], newer)
		self.assertEqual(self.version(s["ticket"]), version)
		before = self.snapshot(s["ticket"], s["proposal"])
		corr = self.residue.correlation("native-add-approve")
		response = self.approve(s["desk"], s["proposal"], corr=corr)
		self.assertDenied(
			response, 409, "version_conflict", corr, actor=s["approver"].user, reason="version_mismatch"
		)
		self.assertNotIn("approval_id", json.dumps(response.message, default=str))
		self.assertEqual(self.snapshot(s["ticket"], s["proposal"]), before)
		self.assertEqual(self.proposal(s["proposal"]).status, "proposed")

	def test_changed_target_between_approve_and_execute_is_rejected(self) -> None:
		"""The proposal row is write-protected; a raw database edit (the residual path, docs/12 §1.3 item 3)
		is still caught: an edited bound field no longer matches the action hash, and a re-computed action
		hash no longer matches the keyed approval binding."""
		s = self.approved()
		other = self.ticket()
		before = (self.snapshot(s["ticket"]), self.snapshot(other))
		frappe.db.sql(
			"UPDATE `tabAI Management Proposal` SET target_name = %s WHERE name = %s", (other, s["proposal"])
		)
		frappe.db.commit()
		corr = self.residue.correlation("target")
		response = self.execute(s["requester"], s["proposal"], s["approval_id"], corr=corr)
		self.assertDenied(response, 403, "policy_refused", corr, reason="action_hash_mismatch")
		row = self.proposal(s["proposal"])
		rehashed = management.action_hash(
			principal_id=row.principal_id,
			action=row.action,
			target_doctype=row.target_doctype,
			target_name=other,
			args=json.loads(row.args_json),
			reason=row.reason,
			expected_version=row.expected_version,
			assignment_fingerprint=row.assignment_fingerprint,
		)
		frappe.db.sql(
			"UPDATE `tabAI Management Proposal` SET action_hash = %s WHERE name = %s",
			(rehashed, s["proposal"]),
		)
		frappe.db.commit()
		corr = self.residue.correlation("rehashed")
		response = self.execute(s["requester"], s["proposal"], s["approval_id"], corr=corr)
		self.assertDenied(response, 404, "not_found", corr, reason="proposal_not_found")
		self.assertEqual((self.snapshot(s["ticket"]), self.snapshot(other)), before)

	def test_request_refusals_never_touch_the_target(self) -> None:
		requester = self.manager("requester")
		assignee = self.agent()
		ticket = self.ticket()
		before = self.snapshot(ticket)
		version = self.version(ticket)
		cases = (
			(
				"stale",
				ticket,
				{"expected": "2001-01-01 00:00:00"},
				409,
				"version_conflict",
				"version_mismatch",
			),
			("missing", unique("noticket"), {"expected": version}, 404, "not_found", "target_not_found"),
			(
				"badargs",
				ticket,
				{"args": {"assignee": assignee, "x": "y"}},
				400,
				"invalid_request",
				"invalid_args",
			),
			("action", ticket, {"action": "delete_ticket"}, 400, "invalid_request", "unknown_action"),
			(
				"ineligible",
				ticket,
				{"args": {"assignee": requester.user}},
				403,
				"policy_refused",
				"assignee_not_eligible",
			),
		)
		for label, target, kw, status, code, reason in cases:
			corr = self.residue.correlation(label)
			kw = {"args": {"assignee": assignee}, **kw}
			response = self.request(requester, target, corr=corr, **kw)
			self.assertDenied(response, status, code, corr, actor=requester.user, reason=reason)
		self.assertEqual(self.snapshot(ticket), before)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(PROPOSAL, {"principal_id": requester.user}), 0)

	def test_assignee_outside_the_tickets_team_is_refused(self) -> None:
		team = self.team()
		ticket = self.ticket(team=team)
		requester = self.manager("requester", team=team)  # the requester's own team is the ticket's team
		insider = self.agent("insider", team=team)
		control = self.request(requester, ticket, args={"assignee": insider})
		self.assertEqual(
			control.status, 200, control.body
		)  # control: a member of the ticket's team is eligible
		corr = self.residue.correlation("team")
		response = self.request(requester, ticket, args={"assignee": self.agent("outsider")}, corr=corr)
		self.assertDenied(response, 403, "policy_refused", corr, reason="assignee_not_eligible")


class TestOC9ApprovalRevocation(ManagementTestCase):
	"""OC-9: the approval is bound to the approver's Desk session; any end of it revokes the approval."""

	def assertRevoked(self, s: dict[str, Any], reason: str) -> None:
		before = self.snapshot(s["ticket"], s["proposal"])
		corr = self.residue.correlation("revoked")
		response = self.execute(s["requester"], s["proposal"], s["approval_id"], corr=corr)
		self.assertDenied(response, 403, "policy_refused", corr, actor=s["requester"].user, reason=reason)
		self.assertEqual(self.snapshot(s["ticket"], s["proposal"]), before)

	def test_approve_logout_execute_is_denied(self) -> None:
		s = self.approved()
		logout = http("POST", "/api/method/logout", headers=s["desk"])
		self.assertEqual(logout.status, 200, logout.body)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Sessions", {"user": s["approver"].user}), 0)
		self.assertRevoked(s, "approval_revoked")

	def test_a_raw_sid_approval_from_before_the_hash_migration_is_denied_and_a_new_one_binds(self) -> None:
		"""I6 migration: Frappe 16.65's ``hash_session_ids`` patch rewrites the stored sid of a LIVE Desk session. An
		approval bound to the raw sid before that (``session_hash(raw)``) no longer matches the stored form: execution
		is denied (``approval_revoked``), the approval is not consumed and the target is unchanged. There is no
		dual-accept. A fresh approval of the same session binds the stored form and executes. Only meaningful where the
		stored form differs from the raw one (16.65), so it is skipped on 16.56."""
		if stored_sid("probe-sid") == "probe-sid":
			self.skipTest("this Frappe stores the raw sid, so there is no migration to a hashed form")
		old = self.approved()
		raw_sid = old["desk"]["Cookie"].removeprefix("sid=")
		self.assertEqual(
			frappe.db.count("Sessions", {"user": old["approver"].user}), 1
		)  # the Desk session is live
		self.assertEqual(
			self.proposal(old["proposal"]).approver_session_hash, management.bind_session_hash(raw_sid)
		)
		legacy = management.session_hash(raw_sid)  # what 16.56 bound before the patch
		self.assertNotEqual(legacy, management.bind_session_hash(raw_sid))
		frappe.db.set_value(PROPOSAL, old["proposal"], "approver_session_hash", legacy)
		frappe.db.commit()
		self.assertRevoked(old, "approval_revoked")
		self.assertIsNone(self.proposal(old["proposal"]).consumed_at)
		self.assertEqual(self.proposal(old["proposal"]).status, "approved")

		new = (
			self.approved()
		)  # the same kind of flow after the migration: a fresh session binds the stored form
		response = self.execute(new["requester"], new["proposal"], new["approval_id"])
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(self.todos(new["ticket"]), [new["assignee"]])

	def test_approve_idle_expired_session_execute_is_denied(self) -> None:
		s = self.approved()
		frappe.db.delete("Sessions", {"user": s["approver"].user})  # what idle expiry's delete_session does
		frappe.db.commit()
		self.assertRevoked(s, "approval_revoked")

	def test_session_past_the_idle_window_but_not_yet_swept_is_denied(self) -> None:
		s = self.approved()
		frappe.db.sql(
			"UPDATE `tabSessions` SET lastupdate = %s WHERE user = %s",
			(now_datetime() - timedelta(days=30), s["approver"].user),
		)
		frappe.db.commit()
		self.assertRevoked(s, "approval_revoked")

	def test_approver_role_removed_revokes_the_approval(self) -> None:
		s = self.approved()
		user = frappe.get_doc("User", s["approver"].user)
		user.set("roles", [{"role": "Agent"}])
		user.save(ignore_permissions=True)
		frappe.db.commit()  # SEC-02d revokes the approver's sessions after commit
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Sessions", {"user": s["approver"].user}), 0)
		self.assertRevoked(s, "approver_not_authorized")

	def approved_while_on_team(self) -> dict[str, Any]:
		"""An approval whose approver holds its native write on the ticket only through team membership (Helpdesk's
		team restriction on): the approval succeeds, then the membership is removed with the Desk session left
		live (a raw delete, no SEC-02d revocation)."""
		self.restrict_tickets_by_team()
		s = self.proposed()
		team = self.default_team()
		self.add_to_team(team, s["approver"].user)
		response = self.approve(s["desk"], s["proposal"])
		self.assertEqual(response.status, 200, response.body)  # control: with native write the decision works
		s["approval_id"] = response.message["data"]["approval_id"]
		self.remove_from_team(team, s["approver"].user)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Sessions", {"user": s["approver"].user}), 1)  # the session is live
		s["team"] = team
		return s

	def test_approver_losing_native_write_on_the_ticket_cannot_have_it_executed(self) -> None:
		s = self.approved_while_on_team()
		self.assertRevoked(s, "approver_not_authorized")
		self.add_to_team(s["team"], s["approver"].user)  # control: write restored, the same approval executes
		response = self.execute(s["requester"], s["proposal"], s["approval_id"])
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(self.todos(s["ticket"]), [s["assignee"]])

	def test_sweep_revokes_an_approval_whose_approver_lost_native_write(self) -> None:
		s = self.approved_while_on_team()
		self.assertIn(s["proposal"], management.sweep_proposals())
		self.assertEqual(self.proposal(s["proposal"]).status, "revoked")
		frappe.db.rollback()
		rows = frappe.get_all(
			"AI Action Log",
			filters={
				"action": "management.proposal_lapsed",
				"target_doctype": PROPOSAL,
				"target_name": s["proposal"],
			},
			fields=["result_code", "reason"],
		)
		self.assertEqual([(r.result_code, r.reason) for r in rows], [("revoked", "approver_not_authorized")])

	def test_requester_role_removed_cannot_execute(self) -> None:
		s = self.approved()
		frappe.db.rollback()  # fresh snapshot: the locking User read in save() must see the latest row
		user = frappe.get_doc("User", s["requester"].user)
		user.set("roles", [{"role": "Agent"}])
		user.save(ignore_permissions=True)
		frappe.db.commit()  # SEC-02d also revokes the requester's API key
		before = self.snapshot(s["ticket"], s["proposal"])
		corr = self.residue.correlation("reqrole")
		response = self.execute(s["requester"], s["proposal"], s["approval_id"], corr=corr)
		self.assertIn(response.status, (401, 403), response.body)
		self.assertEqual(len(self.residue.audit_by_correlation(corr["X-Correlation-ID"])), 1)
		self.assertEqual(self.snapshot(s["ticket"], s["proposal"]), before)

	def test_sweep_marks_lapsed_proposals_and_audits(self) -> None:
		revoked = self.approved()
		frappe.db.delete("Sessions", {"user": revoked["approver"].user})
		frappe.db.commit()
		pending = self.proposed()
		self.assertIn(revoked["proposal"], management.sweep_proposals())
		self.assertEqual(self.proposal(revoked["proposal"]).status, "revoked")
		self.assertEqual(self.proposal(pending["proposal"]).status, "proposed")
		later = now_datetime() + timedelta(minutes=management.PROPOSAL_TTL_MINUTES + 1)
		with patch("ai_call_center.management._now", return_value=later):
			self.assertIn(pending["proposal"], management.sweep_proposals())
		self.assertEqual(self.proposal(pending["proposal"]).status, "expired")
		frappe.db.rollback()
		rows = frappe.get_all(
			"AI Action Log",
			filters={
				"action": "management.proposal_lapsed",
				"target_doctype": PROPOSAL,
				"target_name": ["in", [revoked["proposal"], pending["proposal"]]],
			},
			fields=["target_name", "result_code", "reason"],
		)
		self.assertEqual(
			{(r.target_name, r.result_code, r.reason) for r in rows},
			{
				(revoked["proposal"], "revoked", "approval_revoked"),
				(pending["proposal"], "expired", "proposal_expired"),
			},
		)


class TestOC17AndAdministrator(ManagementTestCase):
	def test_automation_and_receptionist_principals_are_refused(self) -> None:
		"""OC-17: ``ai-automation`` (and the receptionist) never request or execute; nothing is consumed."""
		s = self.approved()
		self.ensure_role(AUTOMATION)
		before = self.snapshot(s["ticket"], s["proposal"])
		cases = (
			("automation", self.manager("automation", [AUTOMATION]), "role_missing"),
			("receptionist", self.manager("receptionist", [boundary.AI_RECEPTIONIST]), "role_missing"),
			("automgr", self.manager("automgr", [SUPERVISOR, AUTOMATION]), "machine_principal_refused"),
		)
		for label, principal, reason in cases:
			corr = self.residue.correlation(f"exec-{label}")
			response = self.execute(principal, s["proposal"], s["approval_id"], corr=corr)
			self.assertDenied(response, 403, "forbidden", corr, actor=principal.user, reason=reason)
			corr = self.residue.correlation(f"req-{label}")
			response = self.request(principal, s["ticket"], args={"assignee": s["assignee"]}, corr=corr)
			self.assertDenied(response, 403, "forbidden", corr, actor=principal.user, reason=reason)
		self.assertEqual(self.snapshot(s["ticket"], s["proposal"]), before)
		# The approval is still usable by its own requester afterwards (nothing was consumed).
		self.assertEqual(self.execute(s["requester"], s["proposal"], s["approval_id"]).status, 200)

	def test_administrator_cannot_call_or_forge_through_native_paths(self) -> None:
		s = self.proposed()
		admin = self.admin_auth()
		before = self.snapshot(s["ticket"], s["proposal"])
		corr = self.residue.correlation("admin-exec")
		body = {"proposal_id": s["proposal"], "approval_id": "apv_x"}
		response = self.call("execute_action", {**admin, **corr}, body)
		self.assertDenied(
			response, 403, "forbidden", corr, actor="Administrator", reason="administrator_not_ai_principal"
		)
		forged = {"status": "approved", "approved_by": "Administrator", "approval_token_hash": "v1:forged"}
		new = {
			**forged,
			"principal_id": s["requester"].user,
			"action": "reassign_ticket",
			"target_doctype": TICKET,
			"target_name": s["ticket"],
		}
		set_value = {"doctype": PROPOSAL, "name": s["proposal"], "fieldname": "status", "value": "approved"}
		native = (
			("put", "PUT", f"/api/resource/{PROPOSAL}/{s['proposal']}", forged),
			("v2", "PATCH", f"/api/v2/document/{PROPOSAL}/{s['proposal']}", forged),
			("insert", "POST", f"/api/resource/{PROPOSAL}", new),
			("setvalue", "POST", "/api/method/frappe.client.set_value", set_value),
			("delete", "DELETE", f"/api/resource/{PROPOSAL}/{s['proposal']}", None),
		)
		frappe.db.rollback()
		count = frappe.db.count(PROPOSAL)
		for label, verb, path, payload in native:
			corr = self.residue.correlation(f"forge-{label}")
			response = http(verb, path, headers={**admin, **corr}, json_body=payload)
			self.assertEqual(response.status, 403, (label, response.body))
			row = self.assertOneDenialRow(
				corr["X-Correlation-ID"], actor="Administrator", result_code="protected_record"
			)
			self.assertEqual(row.target_doctype, PROPOSAL)
			self.assertTrue(row.reason.startswith("protected_record_"), row.reason)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(PROPOSAL), count)
		self.assertEqual(self.snapshot(s["ticket"], s["proposal"]), before)
		self.assertIn(PROPOSAL, boundary.PROTECTED_DOCTYPES)


class TestConcurrencyAndSecrets(ManagementTestCase):
	def test_concurrent_double_execute_exactly_one(self) -> None:
		s = self.approved()

		def hold(name: str) -> None:
			if name == "execute_locked":
				time.sleep(1.5)  # the lock holder keeps the proposal locked while the other request waits

		corrs = [self.residue.correlation(f"race{i}") for i in range(2)]
		body = {"proposal_id": s["proposal"], "approval_id": s["approval_id"]}
		with patch("ai_call_center.management._checkpoint", side_effect=hold):
			runs = [
				start_http(
					"POST",
					f"{PATH}execute_action",
					headers={**s["requester"].auth, **corr, "Idempotency-Key": unique("key")},
					json_body=body,
				)
				for corr in corrs
			]
			for thread, _box in runs:
				thread.join(120)
		responses = [box["response"] for _thread, box in runs]
		statuses = sorted(r.status for r in responses)
		self.assertEqual(statuses[0], 200, [r.body for r in responses])
		self.assertIn(statuses[1], (403, 409), [r.body for r in responses])
		self.assertEqual(self.todos(s["ticket"]), [s["assignee"]])
		executed = [o for o in operations_for(s["requester"].user) if o.kind == management.KIND_EXECUTE]
		self.assertEqual([o.status for o in executed], ["committed"])
		loser = next(r for r in responses if r.status != 200)
		rows = self.residue.audit_by_correlation(loser.message["correlation_id"])
		self.assertEqual(len(rows), 1, rows)  # the loser's one durable denial/conflict row
		self.assertEqual(rows[0].outcome, "denied" if loser.status == 403 else "conflict")

	def test_marker_secrets_never_reach_audit_error_log_or_logs(self) -> None:
		s = self.approved()
		sid = s["desk"]["Cookie"].removeprefix("sid=")
		markers = {
			"sid": sid,
			"csrf": s["desk"]["X-Frappe-CSRF-Token"],
			"approval_id": s["approval_id"],
			"requester_key": s["requester"].api_key,
			"requester_secret": s["requester"].api_secret,
			"approver_key": s["approver"].api_key,
			"approver_secret": s["approver"].api_secret,
		}
		# Refusals and a forced unexpected failure on the real paths, each carrying the secrets.
		self.approve(s["approver"].auth, s["proposal"])
		self.execute(s["requester"], s["proposal"], s["approval_id"] + "x")
		boom = RuntimeError(f"forced {s['approval_id']} {sid}")
		with patch("ai_call_center.management._perform", side_effect=boom):
			failed = self.execute(s["requester"], s["proposal"], s["approval_id"])
		self.assertError(failed, 500, "internal_error")
		response = self.execute(s["requester"], s["proposal"], s["approval_id"])
		self.assertEqual(response.status, 200, response.body)  # the failure rolled back; still executable

		frappe.db.rollback()
		users = [s["requester"].user, s["approver"].user]
		haystacks = {
			"AI Action Log": frappe.get_all("AI Action Log", filters={"actor": ["in", users]}, fields=["*"]),
			"AI Operation": frappe.get_all(
				"AI Operation", filters={"principal_id": ["in", users]}, fields=["*"]
			),
			PROPOSAL: frappe.get_all(PROPOSAL, filters={"name": s["proposal"]}, fields=["*"]),
			"Error Log": frappe.get_all(
				"Error Log", filters={"creation": [">=", self.started]}, fields=["*"]
			),
		}
		self.assertTrue(haystacks["Error Log"])  # the forced failure left its sanitized diagnostic
		for source, rows in haystacks.items():
			text = json.dumps(rows, default=str)
			for name, marker in markers.items():
				self.assertNotIn(marker, text, (source, name))
		for path in self._log_files():
			with open(path, "rb") as handle:
				handle.seek(max(0, os.path.getsize(path) - 5_000_000))
				text = handle.read().decode("utf-8", "replace")
			for name, marker in markers.items():
				self.assertNotIn(marker, text, (path, name))

	def _log_files(self) -> list[str]:
		files = []
		for directory in (os.path.join(get_bench_path(), "logs"), frappe.get_site_path("logs")):
			if not os.path.isdir(directory):
				continue
			for name in os.listdir(directory):
				path = os.path.join(directory, name)
				if name.endswith(".log") and os.path.getmtime(path) >= self.started_epoch - 60:
					files.append(path)
		return files


class TestProposalReadScope(ManagementTestCase):
	"""A proposal is readable only where its target ticket is: Helpdesk's team restrictions apply to Desk
	and the API through the ``has_permission`` and ``permission_query_conditions`` hooks."""

	def scoped(self) -> tuple[str, str, str]:
		"""(team, ticket, proposal): team restrictions on; the requester is a member of the ticket's team."""
		self.restrict_tickets_by_team()
		team = self.team()
		requester = self.manager("requester")
		self.add_to_team(team, requester.user)
		ticket = self.ticket(team)
		response = self.request(requester, ticket, action="request_callback")
		self.assertEqual(response.status, 200, response.body)
		return team, ticket, response.message["data"]["proposal_id"]

	def reads(self, user: str, proposal: str) -> tuple[bool, list[str]]:
		"""(``get_doc`` + read check passes, names ``get_list`` returns) as ``user``."""
		frappe.db.rollback()
		frappe.set_user(user)
		try:
			try:
				frappe.get_doc(PROPOSAL, proposal).check_permission("read")
				readable = True
			except frappe.PermissionError:
				readable = False
			names = frappe.get_list(PROPOSAL, filters={"name": proposal}, pluck="name")
		finally:
			frappe.set_user("Administrator")
		return readable, names

	def test_manager_outside_the_tickets_team_cannot_read_the_proposal(self) -> None:
		_team, _ticket, proposal = self.scoped()
		outsider = self.manager("outsider", [MANAGER])  # native reader: only team restrictions keep it out
		self.assertEqual(self.reads(outsider.user, proposal), (False, []))

	def test_manager_on_the_team_and_system_manager_can_read_the_proposal(self) -> None:
		team, _ticket, proposal = self.scoped()
		member = self.manager("member", [MANAGER], team=team)
		self.assertEqual(self.reads(member.user, proposal), (True, [proposal]))
		system = self.residue.user("sysmgr", ["System Manager"], keys=False)  # unchanged by ticket scoping
		self.assertEqual(self.reads(system.user, proposal), (True, [proposal]))

	# --- native User Permissions (docs/12 default (ix): the list follows frappe.get_list("HD Ticket")) -------

	def restrict_to_ticket(self, user: str, ticket: str) -> None:
		"""A native ``User Permission`` limiting ``user`` to one ``HD Ticket`` (removed in cleanup)."""
		frappe.db.rollback()
		frappe.set_user("Administrator")
		doc = frappe.get_doc(
			{"doctype": "User Permission", "user": user, "allow": TICKET, "for_value": ticket}
		)
		doc.insert(ignore_permissions=True)
		frappe.db.commit()

		def remove() -> None:
			frappe.db.rollback()
			frappe.db.delete("User Permission", {"user": user})
			frappe.db.commit()

		self.addCleanup(remove)

	def listed(self, user: str, proposals: list[str]) -> list[str]:
		"""Names ``get_list`` returns as ``user`` among ``proposals``."""
		frappe.db.rollback()
		frappe.set_user(user)
		try:
			return sorted(frappe.get_list(PROPOSAL, filters={"name": ["in", proposals]}, pluck="name"))
		finally:
			frappe.set_user("Administrator")

	def two_proposals(self) -> tuple[str, str, str, str]:
		"""(ticket A, ticket B, proposal A, proposal B), requested by an unrestricted manager."""
		requester = self.manager("requester")
		tickets, proposals = [], []
		for _ in range(2):
			ticket = self.ticket()
			response = self.request(requester, ticket, action="request_callback")
			self.assertEqual(response.status, 200, response.body)
			tickets.append(ticket)
			proposals.append(response.message["data"]["proposal_id"])
		return tickets[0], tickets[1], proposals[0], proposals[1]

	def test_manager_limited_by_a_user_permission_lists_only_that_tickets_proposal(self) -> None:
		ticket_a, ticket_b, proposal_a, proposal_b = self.two_proposals()
		limited = self.manager("limited", [MANAGER])
		self.assertEqual(
			self.listed(limited.user, [proposal_a, proposal_b]), sorted([proposal_a, proposal_b])
		)
		self.restrict_to_ticket(limited.user, ticket_a)
		self.assertEqual(self.listed(limited.user, [proposal_a, proposal_b]), [proposal_a])
		self.assertEqual(self.reads(limited.user, proposal_a), (True, [proposal_a]))
		self.assertEqual(self.reads(limited.user, proposal_b), (False, []))  # get_doc refused, not listed
		self.assertEqual(  # the list scope is exactly the ticket scope of frappe.get_list("HD Ticket")
			sorted(
				frappe.get_list(
					TICKET, filters={"name": ["in", [ticket_a, ticket_b]]}, pluck="name", user=limited.user
				)
			),
			[ticket_a],
		)
		unrestricted = self.manager("unrestricted", [MANAGER])
		self.assertEqual(
			self.listed(unrestricted.user, [proposal_a, proposal_b]), sorted([proposal_a, proposal_b])
		)

	def test_a_user_who_can_list_no_ticket_gets_no_proposals(self) -> None:
		_ticket_a, _ticket_b, proposal_a, proposal_b = self.two_proposals()
		# No role permission on HD Ticket at all: the condition fails closed (never the whole table).
		self.ensure_role("Nod Test No Tickets")
		nobody = self.residue.user("nobody", ["Nod Test No Tickets"], keys=False)
		frappe.db.rollback()
		self.assertEqual(management.proposal_permission_query_conditions(nobody.user, PROPOSAL), "1=0")
		rows = frappe.db.sql(
			f"SELECT name FROM `tabAI Management Proposal` WHERE name IN %s AND "
			f"{management.proposal_permission_query_conditions(nobody.user, PROPOSAL)}",
			((proposal_a, proposal_b),),
		)
		self.assertEqual(rows, ())
		# A manager whose only readable ticket is another one sees neither proposal.
		other = self.ticket()
		limited = self.manager("limited", [MANAGER])
		self.restrict_to_ticket(limited.user, other)
		self.assertEqual(self.listed(limited.user, [proposal_a, proposal_b]), [])
		self.assertEqual(self.reads(limited.user, proposal_a), (False, []))


class TestReplayRechecksTicketScope(ManagementTestCase):
	"""docs/12 §3: the target ticket's scope is checked on every replay, not only on the first path."""

	def test_replays_are_refused_once_team_access_is_revoked(self) -> None:
		self.restrict_tickets_by_team()
		team = self.team()
		requester = self.manager("requester")
		approver, desk = self.desk("approver")
		for principal in (requester, approver):
			self.add_to_team(team, principal.user)
		ticket = self.ticket(team)
		keys = {name: unique(name) for name in ("request", "approve", "execute")}
		requested = self.request(requester, ticket, action="request_callback", key=keys["request"])
		self.assertEqual(requested.status, 200, requested.body)
		proposal = requested.message["data"]["proposal_id"]
		approved = self.approve(desk, proposal, key=keys["approve"])
		self.assertEqual(approved.status, 200, approved.body)
		executed = self.execute(
			requester, proposal, approved.message["data"]["approval_id"], key=keys["execute"]
		)
		self.assertEqual(executed.status, 200, executed.body)
		stored = executed.message["data"]["action_log_id"]
		for principal in (requester, approver):
			self.remove_from_team(team, principal.user)
		replays = {
			"request": lambda corr: self.request(
				requester, ticket, action="request_callback", key=keys["request"], corr=corr
			),
			"approve": lambda corr: self.approve(desk, proposal, key=keys["approve"], corr=corr),
			"execute": lambda corr: self.execute(
				requester, proposal, approved.message["data"]["approval_id"], key=keys["execute"], corr=corr
			),
		}
		actors = {"request": requester, "approve": approver, "execute": requester}
		for label, replay in replays.items():
			corr = self.residue.correlation(f"replay-{label}")
			response = replay(corr)
			self.assertDenied(
				response, 404, "not_found", corr, actor=actors[label].user, reason="target_not_found"
			)
			self.assertNotIn(stored, json.dumps(response.message, default=str))  # no stored result returned


class TestRoleRecheckUnderLock(ManagementTestCase):
	"""A role removed while a request waited for its locks is caught inside the mutation transaction."""

	def run_with_role_removed(
		self, path: str, headers: dict[str, str], body: dict[str, Any], seam: str, user: str
	):
		reached, proceed = threading.Event(), threading.Event()

		def hold(name: str) -> None:
			if name == seam:
				reached.set()  # locks are held; authorization already passed
				proceed.wait(60)

		with patch("ai_call_center.management._checkpoint", side_effect=hold):
			thread, box = start_http(
				"POST", f"{PATH}{path}", headers={**headers, "Idempotency-Key": unique("key")}, json_body=body
			)
			try:
				self.assertTrue(reached.wait(60), "the request never reached the locked section")
				self.drop_manager_role(user)
			finally:
				proceed.set()
			thread.join(120)
		return box["response"]

	def test_requester_role_removed_during_the_lock_wait_cannot_execute(self) -> None:
		s = self.approved()
		before = self.snapshot(s["ticket"], s["proposal"])
		corr = self.residue.correlation("lockexec")
		response = self.run_with_role_removed(
			"execute_action",
			{**s["requester"].auth, **corr},
			{"proposal_id": s["proposal"], "approval_id": s["approval_id"]},
			"execute_locked",
			s["requester"].user,
		)
		self.assertDenied(response, 403, "forbidden", corr, actor=s["requester"].user, reason="role_missing")
		self.assertEqual(self.snapshot(s["ticket"], s["proposal"]), before)
		self.assertEqual(self.proposal(s["proposal"]).status, "approved")  # nothing was consumed

	def test_approver_role_removed_during_the_lock_wait_cannot_approve(self) -> None:
		s = self.proposed()
		corr = self.residue.correlation("lockapprove")
		response = self.run_with_role_removed(
			"approve_action",
			{**s["desk"], **corr},
			{"proposal_id": s["proposal"], "approve": True},
			"approve_locked",
			s["approver"].user,
		)
		# 403 when the locking role read sees the removal; 409 under MariaDB innodb_snapshot_isolation=ON
		# (error 1020: the role rows changed after the transaction's snapshot). Either way: no approval.
		self.assertIn(response.status, (403, 409), response.body)
		self.assertNotIn("approval_id", json.dumps(response.message, default=str))
		self.assertEqual(len(self.residue.audit_by_correlation(corr["X-Correlation-ID"])), 1)
		row = self.proposal(s["proposal"])
		self.assertEqual((row.status, row.approved_by), ("proposed", None))


class TestNarrowRequesterC2(ManagementTestCase):
	"""C-prime (owner decision 2026-12-03): the requester is a Nod-only ``AI Team Supervisor`` limited to its own
	teams; the approver is an ``Agent Manager`` in a Desk session with native write on the ticket. Each denial
	is preceded by a control with the same principal (or the same decision) that succeeds, so no test can
	pass on an authentication failure alone."""

	def test_agent_manager_as_requester_is_refused(self) -> None:
		ticket = self.ticket()
		assignee = self.agent()
		control = self.request(self.manager("sup"), ticket, args={"assignee": assignee})
		self.assertEqual(control.status, 200, control.body)  # control: the supervisor may request
		manager = self.manager("am", [MANAGER])
		corr = self.residue.correlation("am-req")
		response = self.request(manager, ticket, args={"assignee": assignee}, corr=corr)
		self.assertDenied(response, 403, "forbidden", corr, actor=manager.user, reason="role_missing")
		self.assertEqual(self.proposal(control.message["data"]["proposal_id"]).status, "proposed")

	def test_supervisor_who_also_holds_agent_manager_is_refused_as_requester(self) -> None:
		ticket = self.ticket()
		assignee = self.agent()
		control = self.request(self.manager("sup"), ticket, args={"assignee": assignee})
		self.assertEqual(control.status, 200, control.body)
		both = self.manager("both", [SUPERVISOR, MANAGER])
		corr = self.residue.correlation("both-req")
		response = self.request(both, ticket, args={"assignee": assignee}, corr=corr)
		self.assertDenied(
			response,
			403,
			"forbidden",
			corr,
			actor=both.user,
			reason="requester_holds_approver_role",
		)
		self.assertEqual(frappe.db.count(PROPOSAL, {"principal_id": both.user}), 0)

	def test_supervisor_with_an_agent_role_is_not_a_restricted_requester(self) -> None:
		ticket = self.ticket()
		assignee = self.agent()
		supervisor = self.manager("sup")
		control = self.request(supervisor, ticket, args={"assignee": assignee})
		self.assertEqual(control.status, 200, control.body)
		widened = self.manager("widened", [SUPERVISOR, "Agent"])  # an Agent reads the protected fields
		corr = self.residue.correlation("widened-req")
		response = self.request(widened, ticket, args={"assignee": assignee}, corr=corr)
		self.assertDenied(
			response, 403, "forbidden", corr, actor=widened.user, reason="requester_not_restricted"
		)

	def test_out_of_team_supervisor_gets_not_found_without_disclosure(self) -> None:
		supervisor = self.manager("sup")  # member of the default team only
		assignee = self.agent()
		in_team = self.ticket()
		control = self.request(supervisor, in_team, args={"assignee": assignee})
		self.assertEqual(control.status, 200, control.body)  # control: same principal, own team
		outside = self.ticket(team=self.team())
		missing = unique("noticket")
		messages = []
		for label, target in (("outside", outside), ("missing", missing)):
			corr = self.residue.correlation(f"oot-{label}")
			response = self.request(
				supervisor,
				target,
				args={"assignee": assignee},
				expected="2001-01-01 00:00:00",
				corr=corr,
			)
			self.assertDenied(
				response, 404, "not_found", corr, actor=supervisor.user, reason="target_not_found"
			)
			messages.append({k: v for k, v in response.message.items() if k != "correlation_id"})
		self.assertEqual(messages[0], messages[1])  # out of scope and missing look identical
		self.assertEqual(frappe.db.count(PROPOSAL, {"target_name": outside}), 0)

	def test_supervisor_cannot_approve(self) -> None:
		s = self.proposed()
		supervisor, supervisor_desk = self.desk("sup-approve", [SUPERVISOR])
		corr = self.residue.correlation("sup-approve")
		response = self.approve(supervisor_desk, s["proposal"], corr=corr)
		self.assertDenied(response, 403, "forbidden", corr, actor=supervisor.user, reason="role_missing")
		self.assertEqual(self.proposal(s["proposal"]).status, "proposed")
		self.assertEqual(self.approve(s["desk"], s["proposal"]).status, 200)  # control: the real approver

	def test_approver_without_native_write_on_the_ticket_cannot_approve(self) -> None:
		self.restrict_tickets_by_team()
		s = self.proposed()
		approver, desk = self.desk("outside-approver")  # Agent Manager, outside the ticket's team
		corr = self.residue.correlation("no-write")
		response = self.approve(desk, s["proposal"], corr=corr)
		self.assertDenied(
			response, 403, "forbidden", corr, actor=approver.user, reason="approver_not_authorized"
		)
		self.assertEqual(self.proposal(s["proposal"]).status, "proposed")
		self.add_to_team(self.default_team(), approver.user)  # control: with write, the same decision works
		self.assertEqual(self.approve(desk, s["proposal"]).status, 200)

	def test_requester_and_restricted_nod_principals_are_not_eligible_assignees(self) -> None:
		ticket = self.ticket()
		requester = self.manager("requester")
		peer = self.manager("peer")  # a second own-team supervisor
		control = self.request(requester, ticket, args={"assignee": self.agent()})
		self.assertEqual(control.status, 200, control.body)  # control: an ordinary eligible agent is accepted
		for principal in (
			requester,
			peer,
		):  # active HD Agent record, team member, no Agent role: eligible but for
			self.hd_agent_record(principal)  # the requester/Nod-principal rule
		frappe.db.rollback()
		self.assertTrue(nod_access.is_restricted_nod_principal(peer.user))
		for label, assignee in (("self", requester), ("peer", peer)):
			corr = self.residue.correlation(f"elig-{label}")
			response = self.request(requester, ticket, args={"assignee": assignee.user}, corr=corr)
			self.assertDenied(
				response, 403, "policy_refused", corr, actor=requester.user, reason="assignee_not_eligible"
			)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(PROPOSAL, {"principal_id": requester.user}), 1)  # only the control

	def test_nod_operations_manager_with_leftover_hd_agent_is_not_an_eligible_assignee(self) -> None:
		"""R29: an ``AI Operations Manager`` with no protected-level role is Nod-only, not Helpdesk staff, even
		with a leftover active ``HD Agent`` record and team membership. ``reassign_ticket`` refuses it at the
		request (and again at execution, the same check); an ordinary agent of the team is accepted."""
		ticket = self.ticket()
		requester = self.manager("requester")
		ops = self.manager("ops", [nod_access.MANAGER_ROLE])
		agent = self.agent()
		self.hd_agent_record(ops)  # removes the Agent role Helpdesk adds on HD Agent insert
		frappe.db.rollback()
		frappe.clear_cache(user=ops.user)
		self.assertTrue(nod_access.is_nod_only_principal(ops.user))
		self.assertFalse(nod_access.is_restricted_nod_principal(ops.user))  # not a supervisor
		corr = self.residue.correlation("elig-ops")
		response = self.request(requester, ticket, args={"assignee": ops.user}, corr=corr)
		self.assertDenied(
			response, 403, "policy_refused", corr, actor=requester.user, reason="assignee_not_eligible"
		)
		control = self.request(requester, ticket, args={"assignee": agent})
		self.assertEqual(control.status, 200, control.body)  # control: an ordinary eligible agent is accepted

	def test_disabled_requester_is_refused(self) -> None:
		ticket = self.ticket()
		assignee = self.agent()
		requester = self.manager("disabled")
		control = self.request(requester, ticket, args={"assignee": assignee})
		self.assertEqual(control.status, 200, control.body)  # control: enabled, the request is accepted
		frappe.db.rollback()  # fresh snapshot: the control call's request updated the requester's User row
		frappe.db.set_value("User", requester.user, "enabled", 0)
		frappe.db.commit()
		corr = self.residue.correlation("disabled")
		response = self.request(requester, ticket, args={"assignee": assignee}, corr=corr)
		self.assertError(response, 401, "unauthenticated")  # the boundary refuses a disabled user first
		self.assertEqual(frappe.db.count(PROPOSAL, {"principal_id": requester.user}), 1)
		frappe.db.rollback()
		with self.assertRaises(boundary.Forbidden):  # the requester check itself refuses a disabled user
			management.require_requester_now(requester.user)


class TestDetailThenRequestWithoutHdAgent(ManagementTestCase):
	"""X-07 chain (AI Council 2026-12-08): a supervisor with NO HD Agent record (the A-10 provisioning) reads a
	ticket with ``ticket_detail`` and then proposes an action on it with ``request_action``. The own-team ticket
	is read and proposed; a foreign-team ticket is refused by both (404), and no proposal is written for it."""

	DETAIL = "/api/method/ai_call_center.api.management_read.ticket_detail"

	def test_x07_detail_then_request_action_is_own_team_only(self) -> None:
		from helpdesk.utils import is_agent

		requester = self.manager("chain")  # AI Team Supervisor in the default team, no HD Agent record
		self.assertFalse(is_agent(requester.user))
		assignee = self.agent()
		own = self.ticket()
		foreign = self.ticket(self.team())
		detail = http("GET", self.DETAIL, headers=requester.auth, query={"ticket_id": own})
		self.assertEqual(detail.status, 200, detail.body)
		self.assertEqual(detail.message["data"]["team"], self.default_team())
		proposed = self.request(requester, own, args={"assignee": assignee})
		self.assertEqual(proposed.status, 200, proposed.body)
		self.assertEqual(proposed.message["data"]["status"], "proposed")
		frappe.db.rollback()  # fresh snapshot: see what the HTTP request committed
		self.assertEqual(frappe.db.count(PROPOSAL, {"principal_id": requester.user}), 1)
		out = http("GET", self.DETAIL, headers=requester.auth, query={"ticket_id": foreign})
		self.assertEqual((out.status, out.message["code"]), (404, "not_found"), out.body)
		corr = self.residue.correlation("chain-foreign")
		refused = self.request(requester, foreign, args={"assignee": assignee}, corr=corr)
		self.assertEqual(refused.status, 404, refused.body)
		frappe.db.rollback()
		self.assertEqual(
			frappe.db.count(PROPOSAL, {"principal_id": requester.user}), 1
		)  # only the own-team one
