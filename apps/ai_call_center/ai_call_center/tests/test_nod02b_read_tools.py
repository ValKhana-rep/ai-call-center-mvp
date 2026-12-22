"""NOD-02b tests: the Nod read tools (document 12 §2.2 "NOD-02b closed acceptance list").

Test ids R1-R23 map to that list. Every request is real HTTP through Frappe's WSGI application
(``tests/support.http``) with API-key auth of synthetic users, exactly as Nod calls the site. Expected
values are literals from document 12, not production constants.

Isolation: users come from :class:`support.Residue` (prefix ``fnd02``, residue-checked; their audit
rows are deleted there); the committed HD Teams, HD Agents, HD Tickets and their side rows
(Assignment Rules, ToDos, Contacts, Communications, DocShares) carry the prefix ``nod02b`` or
reference such a ticket and are deleted in cleanup; HD Settings changed by a test are restored, and an
``AI Automation`` role created only for the test is removed. ``scripts/ci_frappe_site_checks.py
residue`` asserts zero leftovers.

Fixture rules that keep this module from hurting itself or the rest of the test process (the CI site
has no built assets and no outgoing Email Account):

* Fixture users get ``Notification Settings.enable_email_notifications = 0`` (:class:`QuietResidue`). The
  team's Helpdesk assignment rule still assigns and the in-app Notification Log is still written, but no
  assignment e-mail is rendered. ``frappe.flags.mute_emails`` is no substitute: it makes
  ``EmailAccount.find_outgoing`` return a dummy account instead of raising ``OutgoingEmailError``, which
  sends Frappe on to render the e-mail HTML (``email.bundle.css``; ``get_assets_json()`` is ``None``).
* ``find_outgoing`` memoizes that dummy in ``frappe.local.outgoing_email_account``, and the test thread's
  ``frappe.local`` lives for the whole test process, so the memo is dropped after every test (it otherwise
  broke later in-process Appointment inserts of other modules, e.g. ``test_mis`` and ``test_api``).
* SEC-02d revokes a user's API key and secret after a commit that changes the role set; ``make_agent``
  changes it, so it issues the key again.
"""

from __future__ import annotations

import json
import re
from typing import Any
from unittest import mock

import frappe
import frappe.share
from frappe.core.doctype.user.user import generate_keys
from frappe.desk.doctype.notification_settings.notification_settings import create_notification_settings
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, cint, now_datetime

from ai_call_center import boundary, nod_access, ticket_guard
from ai_call_center.api import management_read
from ai_call_center.tests.name_leak import count_name_leaks
from ai_call_center.tests.support import Principal, Residue, error_type, http

PREFIX = "nod02b"
DETAIL = "ai_call_center.api.management_read.ticket_detail"
DETAIL_PATH = f"/api/method/{DETAIL}"
SEARCH_PATH = "/api/method/ai_call_center.api.kb.search_kb"
REPORT_RUN = "/api/method/frappe.desk.query_report.run"
QUEUE = "AI Team Queue"
KPIS = "AI Operations KPIs"
STAFFING = "AI Staffing Suggestion"
SUPERVISOR = "AI Team Supervisor"
MANAGER = "AI Operations Manager"
AUTOMATION = "AI Automation"
OPEN = {"status_category": "Open"}
KPI_WINDOW = {"from_date": "2001-01-08", "to_date": "2001-01-15", "grouping": "total"}
STAFFING_FILTERS = {"to_date": "2001-01-15"}
PROTECTED = ("raised_by", "contact", "customer")
# document 12 §2.2: exact ticket_detail data keys and AI Team Queue columns.
DETAIL_KEYS = {
	"ticket_id",
	"subject",
	"status",
	"status_category",
	"priority",
	"ticket_type",
	"team",
	"response_by",
	"resolution_by",
	"first_responded_on",
	"resolution_date",
	"assigned_to",
	"created",
	"version",
	"as_of",
}
QUEUE_COLUMNS = [
	"ticket",
	"subject",
	"status",
	"status_category",
	"priority",
	"ticket_type",
	"team",
	"response_by",
	"resolution_by",
	"modified",
]
# What a Nod-only supervisor's key gets on each native read path (``native_calls`` labels). Single-document
# reads run ``doc.check_permission("read")`` (frappe/api/v1.py, v2.py, client.get; Communication defers to
# the ticket), which raises PermissionError = HTTP 403 (frappe/exceptions.py). List-like reads go through
# the ``1=0`` permission_query_condition: 200 with no rows (frappe/model/db_query.py), except v2
# ``/api/v2/document`` (frappe/database/query.py field permission check), which refuses a level-9 field in
# the select list with PermissionError = 403. The Helpdesk methods end in a Frappe exception when the
# ticket read check fails: PermissionError 403, DoesNotExistError 404 or ValidationError 417.
NATIVE_DOC_READS = ("v1 get", "v2 get", "client.get", "communication")
NATIVE_HELPDESK = ("helpdesk get_ticket_contact", "helpdesk get_one")
PERM_KEYS = (
	"role",
	"permlevel",
	"if_owner",
	"select",
	"read",
	"write",
	"create",
	"delete",
	"submit",
	"cancel",
	"amend",
	"report",
	"export",
	"import",
	"share",
	"print",
	"email",
)


def tag(label: str) -> str:
	return f"{PREFIX}-{label}-{frappe.generate_hash(length=8)}"


def perm_rows(doctype: str) -> list[tuple]:
	rows = frappe.get_all(doctype, filters={"parent": "HD Ticket"}, fields=list(PERM_KEYS))
	return sorted(tuple(r[k] if k == "role" else int(r[k] or 0) for k in PERM_KEYS) for r in rows)


# A report's measured run time ("execution_time": 0.0046) is neither request nor record data, and its digits
# can equal a 4-digit ticket name (P-150). Only these keys are dropped before a raw-body name search.
TIMING_KEYS = frozenset({"execution_time"})


def without_timing(node: Any) -> Any:
	"""``node`` with every TIMING_KEYS entry removed from every dict, however deeply nested."""
	if isinstance(node, dict):
		return {key: without_timing(value) for key, value in node.items() if key not in TIMING_KEYS}
	if isinstance(node, list):
		return [without_timing(value) for value in node]
	return node


class QuietResidue(Residue):
	"""``Residue`` whose users never get an e-mail from Frappe's notification machinery.

	``User.after_insert`` creates the user's ``Notification Settings`` (e-mail on). Assigning a ticket
	creates an Assignment ``Notification Log``, whose ``after_insert`` e-mails the assignee when
	``enable_email_notifications`` is on. Turning only that switch off keeps assignment itself, the
	``ToDo``, the ``DocShare`` rules and the in-app log exactly as in production."""

	def user(self, label: str, roles: list[str], **kwargs: Any) -> Principal:
		principal = super().user(label, roles, **kwargs)
		create_notification_settings(principal.user)  # idempotent; User.after_insert already made it
		frappe.db.set_value("Notification Settings", principal.user, "enable_email_notifications", 0)
		frappe.db.commit()
		return principal


class Nod02bTestCase(FrappeTestCase):
	def setUp(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		nod_access.apply()  # what after_install / after_migrate run (idempotent)
		self.residue = QuietResidue()
		self.addCleanup(self.residue.cleanup)
		self.addCleanup(self.drop_outgoing_account_cache)
		self.tickets: list[str] = []
		self.teams: list[str] = []
		self.agents: list[str] = []
		self.emails: list[str] = []
		self.created_roles: list[str] = []
		self.addCleanup(self.cleanup_records)

	# --- fixtures (committed, removed in cleanup_records) --------------------------------------

	def team(self, members: list[str], *, ignore_restrictions: int = 0) -> str:
		if not members:  # HD Team.users is mandatory and its assignment rule needs a member
			members = [self.residue.user("member", ["Agent"], keys=False).user]
		doc = frappe.get_doc(
			{
				"doctype": "HD Team",
				"team_name": tag("team"),
				"ignore_restrictions": ignore_restrictions,
				"users": [{"user": m} for m in members],
			}
		).insert(ignore_permissions=True)
		self.teams.append(doc.name)
		frappe.db.commit()
		return doc.name

	@staticmethod
	def drop_outgoing_account_cache() -> None:
		"""``EmailAccount.find_outgoing`` memoizes its result in ``frappe.local.outgoing_email_account``;
		never leave one (a dummy account, if an e-mail slipped through) in the process-long test thread."""
		frappe.local.outgoing_email_account = {}

	def make_agent(self, principal: Principal, *, keep_agent_role: bool) -> None:
		"""An active HD Agent record. Helpdesk adds the ``Agent`` role on insert (hd_agent.py
		``set_user_roles``); a Nod-only supervisor is provisioned without it.

		Both role changes are an authorization change for SEC-02d (``staff_sessions``), which clears the
		user's API key and secret after the commit. The principal's credentials are issued again here
		when that happened, so its requests authenticate (a revoked key answers 401, never the response
		under test)."""
		user = principal.user
		frappe.get_doc({"doctype": "HD Agent", "user": user, "agent_name": user, "is_active": 1}).insert(
			ignore_permissions=True
		)
		self.agents.append(user)
		if not keep_agent_role:
			frappe.get_doc("User", user).remove_roles("Agent")
		self.reissue_credentials(principal)

	def reissue_credentials(self, principal: Principal) -> None:
		"""Commit the pending role change and give ``principal`` working credentials again if SEC-02d
		(``staff_sessions._user_change`` -> ``_revoke_api_key``) cleared them. Every test step that changes a
		principal's role set and is followed by an HTTP call from that principal goes through here: a revoked
		key answers 401 ``unauthenticated``, never the response under test."""
		user = principal.user
		frappe.db.commit()  # SEC-02d revocation runs in this commit's after-commit hook
		frappe.db.rollback()  # fresh snapshot: read what the hook committed
		secret = {"doctype": "User", "name": user, "fieldname": "api_secret"}
		revoked = not (frappe.db.get_value("User", user, "api_key") and frappe.db.exists("__Auth", secret))
		if principal.api_key and revoked:
			principal.api_secret = generate_keys(user)["api_secret"]  # a new key too: the old one was cleared
			principal.api_key = frappe.db.get_value("User", user, "api_key")
			frappe.db.commit()

	def supervisor(
		self, label: str = "sup", extra_roles: tuple[str, ...] = (), *, hd_agent: bool = False
	) -> Principal:
		"""A Nod supervisor as the A-10 design provisions it: ``AI Team Supervisor`` and NO HD Agent record
		(X-07; Helpdesk's hooks then treat it as a customer on every native path, and the Nod read tools must
		work anyway). ``hd_agent=True`` adds the active HD Agent record that ``helpdesk.utils.is_agent``
		counts (the leftover-record case, see TestNativeAssignmentWrites). A holder of the native ``Agent``
		role is native Helpdesk staff: it keeps the HD Agent record Helpdesk gives it, as before."""
		principal = self.residue.user(label, [SUPERVISOR, *extra_roles])
		if hd_agent or "Agent" in extra_roles:
			self.make_agent(principal, keep_agent_role="Agent" in extra_roles)
		return principal

	def ensure_role(self, role: str) -> None:
		if not frappe.db.exists("Role", role):
			frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 0}).insert(
				ignore_permissions=True
			)
			self.created_roles.append(role)
			frappe.db.commit()

	def ticket(self, team: str | None) -> dict[str, str]:
		raised_by = f"{tag('cust')}@example.test"
		secret = tag("secret-text")
		self.emails.append(raised_by)
		previous = frappe.flags.mute_emails
		frappe.flags.mute_emails = True
		try:
			doc = frappe.get_doc(
				{
					"doctype": "HD Ticket",
					"subject": tag("subject"),
					"description": f"Synthetic NOD-02b fixture {secret}",
					"raised_by": raised_by,
					"agent_group": team,
				}
			).insert(ignore_permissions=True)
			self.tickets.append(doc.name)
			frappe.db.commit()  # queued mail is sent after commit; keep it muted until then
		finally:
			frappe.flags.mute_emails = previous
		return {"name": doc.name, "raised_by": raised_by, "secret": secret, "subject": doc.subject}

	def set_hd_settings(self, restrict: int, without_team: int = 0) -> None:
		fields = ("restrict_tickets_by_agent_group", "do_not_restrict_tickets_without_an_agent_group")
		before = {f: frappe.db.get_single_value("HD Settings", f) for f in fields}

		def restore() -> None:
			frappe.db.rollback()
			for f, v in before.items():
				frappe.db.set_single_value("HD Settings", f, v)
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.set_single_value("HD Settings", fields[0], restrict)
		frappe.db.set_single_value("HD Settings", fields[1], without_team)
		frappe.db.commit()

	def cleanup_records(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		names = tuple(self.tickets) or ("",)
		frappe.db.delete("ToDo", {"reference_type": "HD Ticket", "reference_name": ["in", names]})
		# assignment notifications (in-app rows; their e-mail is off): by ticket, and by fixture recipient
		frappe.db.delete("Notification Log", {"document_type": "HD Ticket", "document_name": ["in", names]})
		frappe.db.delete("Notification Log", {"for_user": ["in", tuple(self.residue.users) or ("",)]})
		frappe.db.delete("Communication", {"reference_doctype": "HD Ticket", "reference_name": ["in", names]})
		frappe.db.delete("DocShare", {"share_doctype": "HD Ticket", "share_name": ["in", names]})
		for name in self.tickets:
			if frappe.db.exists("HD Ticket", name):
				frappe.delete_doc(
					"HD Ticket", name, ignore_permissions=True, force=True, delete_permanently=True
				)
		for email in self.emails:
			for contact in frappe.get_all("Contact", filters={"email_id": email}, pluck="name"):
				frappe.delete_doc(
					"Contact", contact, ignore_permissions=True, force=True, delete_permanently=True
				)
		for team in self.teams:
			rule = frappe.db.get_value("HD Team", team, "assignment_rule")
			frappe.delete_doc("HD Team", team, ignore_permissions=True, force=True, delete_permanently=True)
			if rule and frappe.db.exists("Assignment Rule", rule):
				frappe.delete_doc("Assignment Rule", rule, ignore_permissions=True, force=True)
		for agent in self.agents:
			if frappe.db.exists("HD Agent", agent):
				frappe.delete_doc(
					"HD Agent", agent, ignore_permissions=True, force=True, delete_permanently=True
				)
		for role in self.created_roles:
			frappe.db.delete("Has Role", {"role": role})
			frappe.delete_doc("Role", role, ignore_permissions=True, force=True)
		frappe.db.commit()

	# --- calls -----------------------------------------------------------------------------------

	def detail(self, principal: Principal | None, ticket_id: str, label: str = "d") -> tuple[Any, str]:
		corr = self.residue.correlation(label)
		headers = {**(principal.auth if principal else {}), **corr}
		response = http("GET", DETAIL_PATH, headers=headers, query={"ticket_id": ticket_id})
		return response, corr["X-Correlation-ID"]

	def report(self, principal: Principal | None, name: str, filters: dict) -> Any:
		return http(
			"GET",
			REPORT_RUN,
			headers=principal.auth if principal else {},
			query={"report_name": name, "filters": json.dumps(filters)},
		)

	def queue_tickets(self, principal: Principal, filters: dict | None = None) -> set[str]:
		response = self.report(principal, QUEUE, filters or OPEN)
		self.assertEqual(response.status, 200, response.body)
		return {row["ticket"] for row in response.message["result"]}

	def native_calls(self, ticket: dict[str, str]) -> dict[str, tuple[str, dict | None]]:
		name = ticket["name"]
		fields = json.dumps(["name", "subject", "description", *PROTECTED])
		filters = json.dumps([["HD Ticket", "name", "=", name]])
		listing = {"doctype": "HD Ticket", "fields": fields, "filters": filters}
		return {
			"v1 get": (f"/api/resource/HD Ticket/{name}", None),
			"v1 list": ("/api/resource/HD Ticket", {"fields": fields, "filters": filters}),
			"v2 get": (f"/api/v2/document/HD Ticket/{name}", None),
			"v2 list": ("/api/v2/document/HD Ticket", {"fields": fields, "filters": filters}),
			"client.get": ("/api/method/frappe.client.get", {"doctype": "HD Ticket", "name": name}),
			"client.get_list": ("/api/method/frappe.client.get_list", listing),
			"client.get_value": (
				"/api/method/frappe.client.get_value",
				{"doctype": "HD Ticket", "fieldname": json.dumps(list(PROTECTED)), "filters": filters},
			),
			"reportview": ("/api/method/frappe.desk.reportview.get", listing),
			"helpdesk get_ticket_contact": (
				"/api/method/helpdesk.helpdesk.doctype.hd_ticket.api.get_ticket_contact",
				{"ticket": name},
			),
			"helpdesk get_one": (
				"/api/method/helpdesk.helpdesk.doctype.hd_ticket.api.get_one",
				{"name": name},
			),
		}

	def assertNoLeak(self, response: Any, ticket: dict[str, str], *, subject: bool = False) -> None:
		text = json.dumps(response.body, default=str)
		self.assertNotIn(ticket["raised_by"], text)
		self.assertNotIn(ticket["secret"], text)
		if subject:
			self.assertNotIn(ticket["subject"], text)

	@staticmethod
	def native_rows(body: Any) -> Any:
		"""The row payload of a successful native list/value response (``data``, ``message``, or the
		``values`` of a compressed report view); falsy when no row came back."""
		payload = body.get("data", body.get("message")) if isinstance(body, dict) else body
		if isinstance(payload, dict) and "values" in payload:
			payload = payload["values"]
		return payload

	def assertNativeNothing(self, response: Any, label: str) -> None:
		"""A native read by the authenticated Nod-only supervisor ends in the documented denial or an
		empty result - never in 401 (a key that did not authenticate proves nothing about the lock)."""
		self.assertNotEqual(response.status, 401, response.body)
		if label in NATIVE_DOC_READS:
			self.assertEqual(response.status, 403, response.body)
		elif label in NATIVE_HELPDESK:
			self.assertIn(response.status, (403, 404, 417), response.body)
		elif response.status == 200:
			self.assertFalse(self.native_rows(response.body), response.body)
		else:
			self.assertEqual(response.status, 403, response.body)

	@staticmethod
	def response_shape(response: Any) -> tuple:
		"""What a client can observe of a refusal or an empty result: status, Frappe error type, the
		envelope's keys and (on 200) the row payload. Values that echo the request are not part of it."""
		body = response.body
		keys = tuple(sorted(body)) if isinstance(body, dict) else type(body).__name__
		rows = json.dumps(Nod02bTestCase.native_rows(body), default=str) if response.status == 200 else None
		return (response.status, error_type(body), keys, rows)

	def assertNotFound(self, response: Any) -> None:
		self.assertEqual(response.status, 404, response.body)
		self.assertEqual(set(response.body), {"message"}, response.body)
		self.assertEqual(response.message["code"], "not_found", response.body)


class TestSetup(Nod02bTestCase):
	def test_r1_custom_docperms_keep_standard_rows_and_mirror_level_9(self) -> None:
		"""R1: every standard HD Ticket DocPerm row exists unchanged as a Custom DocPerm row; every
		level-7 reader holds the same read/write at level 9; AI Team Supervisor holds exactly level 0
		read+report and level 7 read; AI Operations Manager holds nothing; the fields are at level 9."""
		custom = set(perm_rows("Custom DocPerm"))
		for row in perm_rows("DocPerm"):
			self.assertIn(row, custom, row)  # native staff/customer permissions unchanged
		rows = frappe.get_all("Custom DocPerm", filters={"parent": "HD Ticket"}, fields=list(PERM_KEYS))
		by_key = {(r.role, r.permlevel, r.if_owner): r for r in rows}
		for (role, level, if_owner), row in by_key.items():
			if level == 7 and row.read and role not in (SUPERVISOR, MANAGER):
				mirror = by_key.get((role, 9, if_owner))
				self.assertIsNotNone(mirror, role)
				self.assertEqual((mirror.read, mirror.write), (1, row.write), role)
		sup = {r.permlevel: r for r in rows if r.role == SUPERVISOR}
		self.assertEqual(set(sup), {0, 7})
		self.assertEqual((sup[0].read, sup[0].report, sup[7].read), (1, 1, 1))
		for level, row in sup.items():
			for ptype in ("write", "create", "delete", "export", "print", "email", "share", "import"):
				self.assertEqual(row.get(ptype), 0, (level, ptype))
		self.assertFalse([r for r in rows if r.role == MANAGER])
		meta = frappe.get_meta("HD Ticket")
		for fieldname in PROTECTED:
			self.assertEqual(meta.get_field(fieldname).permlevel, 9, fieldname)

	def test_r2_protection_survives_second_migrate_and_seed(self) -> None:
		"""R2: re-importing the standard HD Ticket DocType (what migrate does) and re-running the setup
		twice changes nothing: Custom DocPerm rows and Property Setters identical, fields at level 9."""

		def setters() -> list[tuple]:
			rows = frappe.get_all(
				"Property Setter",
				filters={"doc_type": "HD Ticket", "property": "permlevel"},
				fields=["field_name", "value"],
			)
			return sorted((r.field_name, r.value) for r in rows)

		perms_before, setters_before = perm_rows("Custom DocPerm"), setters()
		frappe.reload_doc("helpdesk", "doctype", "hd_ticket", force=True)
		nod_access.apply()
		nod_access.apply()
		frappe.clear_cache(doctype="HD Ticket")
		self.assertEqual(perm_rows("Custom DocPerm"), perms_before)
		self.assertEqual(setters(), setters_before)
		self.assertEqual({f: v for f, v in setters() if f in PROTECTED}, dict.fromkeys(PROTECTED, "9"))
		meta = frappe.get_meta("HD Ticket")
		for fieldname in PROTECTED:
			self.assertEqual(meta.get_field(fieldname).permlevel, 9, fieldname)

	def test_r3_native_agent_still_reads_and_writes_protected_fields(self) -> None:
		"""R3: a working Helpdesk agent keeps read and write on the moved fields (native behaviour)."""
		team = self.team([])
		agent = self.residue.user("agent", ["Agent"])
		self.make_agent(agent, keep_agent_role=True)
		ticket = self.ticket(team)
		meta = frappe.get_meta("HD Ticket")
		self.assertIn(9, meta.get_permlevel_access("read", user=agent.user))
		self.assertIn(9, meta.get_permlevel_access("write", user=agent.user))
		response = http("GET", f"/api/resource/HD Ticket/{ticket['name']}", headers=agent.auth)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.body["data"]["raised_by"], ticket["raised_by"])


class TestTicketDetail(Nod02bTestCase):
	def test_r4_own_team_ticket_sanitized_and_nothing_written(self) -> None:
		"""R4: a Nod-only supervisor reads an own-team ticket: exact data keys, no protected field or
		ticket text, no AI Operation; X-08: its one success row names the ticket and carries no field value."""
		sup = self.supervisor()
		team = self.team([sup.user])
		ticket = self.ticket(team)
		operations = frappe.db.count("AI Operation")
		response, corr = self.detail(sup, ticket["name"])
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.message["status"], "ok")
		data = response.message["data"]
		self.assertEqual(set(data), DETAIL_KEYS)
		self.assertEqual(
			(data["ticket_id"], data["team"], data["subject"]), (ticket["name"], team, ticket["subject"])
		)
		self.assertNoLeak(response, ticket)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("AI Operation"), operations)
		rows = self.residue.audit_by_correlation(corr)
		self.assertEqual([(r.outcome, r.reason) for r in rows], [("success", "nod_read")], rows)
		self.assertEqual(json.loads(rows[0].details)["ticket_ids"], [ticket["name"]])
		self.assertNotIn(ticket["subject"], rows[0].details)

	def test_r5_other_team_and_missing_ticket_are_indistinguishable(self) -> None:
		"""R5 (E2E-16, no existence leak): another team's ticket and a non-existent id both answer
		404 not_found with the same envelope keys; each refusal leaves one durable audit row."""
		sup = self.supervisor()
		self.team([sup.user])
		other = self.ticket(self.team([]))
		for ticket_id in (other["name"], tag("missing")):
			response, corr = self.detail(sup, ticket_id)
			self.assertNotFound(response)
			self.assertNoLeak(response, other, subject=True)
			rows = self.residue.audit_by_correlation(corr)
			self.assertEqual(
				[(r.result_code, r.action, r.actor) for r in rows], [("not_found", DETAIL, sup.user)]
			)

	def test_r6_helpdesk_settings_and_ignore_restrictions_do_not_widen_scope(self) -> None:
		"""R6: with Helpdesk's team restriction off, and on but with the supervisor's team flagged
		ignore_restrictions, another team's ticket and a team-less ticket stay out of scope for both
		ticket_detail and the team queue."""
		sup = self.supervisor()
		own = self.team([sup.user], ignore_restrictions=1)
		other = self.ticket(self.team([]))
		teamless = self.ticket(None)
		mine = self.ticket(own)
		for restrict in (0, 1):
			self.set_hd_settings(restrict, without_team=1)
			for ticket in (other, teamless):
				response, _ = self.detail(sup, ticket["name"], f"r6-{restrict}")
				self.assertNotFound(response)
			response, _ = self.detail(sup, mine["name"], f"r6-own-{restrict}")
			self.assertEqual(response.status, 200, response.body)
			self.assertEqual(self.queue_tickets(sup), {mine["name"]})

	def test_r7_refused_principals(self) -> None:
		"""R7: AI Receptionist, AI Trusted Runtime, AI Automation and role-less users
		are refused by the allow-list (403 forbidden role_missing), Guest 401; each refusal is audited.
		A supervisor who also holds a working Helpdesk role (reads the protected fields natively) is
		refused as not a Nod record reader."""
		ticket = self.ticket(self.team([]))
		self.ensure_role(AUTOMATION)
		for label, roles in (
			("rec", ["AI Receptionist"]),
			("trusted", ["AI Trusted Runtime"]),
			("auto", [AUTOMATION]),
			("none", []),
		):
			principal = self.residue.user(label, roles)
			response, corr = self.detail(principal, ticket["name"], label)
			self.assertEqual(response.status, 403, response.body)
			self.assertEqual(response.message["code"], "forbidden")
			self.assertNoLeak(response, ticket, subject=True)
			rows = self.residue.audit_by_correlation(corr)
			self.assertEqual([(r.result_code, r.reason) for r in rows], [("forbidden", "role_missing")])
		response, corr = self.detail(None, ticket["name"], "guest")
		self.assertEqual(response.status, 401, response.body)
		self.assertEqual(len(self.residue.audit_by_correlation(corr)), 1)
		dual = self.supervisor("dual", ("Agent",))
		response, corr = self.detail(dual, ticket["name"], "dual")
		self.assertEqual(response.status, 403, response.body)
		self.assertNoLeak(response, ticket, subject=True)
		rows = self.residue.audit_by_correlation(corr)
		self.assertEqual([r.reason for r in rows], ["nod_principal_reads_protected_fields"])

	def test_r8_manager_without_ticket_permission_gets_not_found(self) -> None:
		"""R8: an AI Operations Manager without HD Ticket permission may call, but every ticket reads
		as not_found (individual records only as explicitly authorized)."""
		manager = self.residue.user("mgr", [MANAGER])
		ticket = self.ticket(self.team([]))
		response, _ = self.detail(manager, ticket["name"])
		self.assertNotFound(response)
		self.assertNoLeak(response, ticket, subject=True)

	def test_r28_explicit_shares_do_not_widen_ticket_detail_scope(self) -> None:
		"""R28 (OC-18, R10): a DocShare satisfies Frappe's permission check, but ``ticket_detail`` keeps its
		own Nod scope. A supervisor shared ANOTHER team's ticket gets not_found; an AI Operations Manager
		shared a ticket (own-team or not) gets not_found. Controls: the supervisor still reads its own-team
		ticket (200) and the manager's key authenticates (KPI report 200); both shares are effective natively
		(200 on REST v1), so the refusal is the tool's scope and not a missing share or a 401."""
		sup = self.supervisor()
		manager = self.residue.user("mgr", [MANAGER])
		own = self.ticket(self.team([sup.user]))
		other = self.ticket(self.team([]))
		control, _ = self.detail(sup, own["name"], "r28-control")
		self.assertEqual(control.status, 200, control.body)
		self.assertEqual(control.message["data"]["ticket_id"], own["name"])
		self.assertEqual(self.report(manager, KPIS, KPI_WINDOW).status, 200)
		for principal, ticket in ((sup, other), (manager, other), (manager, own)):
			frappe.share.add_docshare(
				"HD Ticket", ticket["name"], principal.user, read=1, flags={"ignore_share_permission": True}
			)
		frappe.db.commit()
		for principal, ticket in ((sup, other), (manager, other), (manager, own)):
			native = http("GET", f"/api/resource/HD Ticket/{ticket['name']}", headers=principal.auth)
			self.assertEqual(native.status, 200, native.body)  # the share is effective natively
			response, corr = self.detail(principal, ticket["name"], "r28")
			with self.subTest(user=principal.user, ticket=ticket["name"]):
				self.assertNotFound(response)
				self.assertNoLeak(response, ticket, subject=True)
				rows = self.residue.audit_by_correlation(corr)
				self.assertEqual(
					[(r.result_code, r.action, r.actor) for r in rows],
					[("not_found", DETAIL, principal.user)],
				)
		again, _ = self.detail(sup, own["name"], "r28-again")  # the other team's share changed nothing here
		self.assertEqual(again.status, 200, again.body)


class TestNativePaths(Nod02bTestCase):
	def test_r9_nod_supervisor_key_reads_nothing_natively(self) -> None:
		"""R9 (OC-18): the Nod-only supervisor's own key returns no ticket data on any native read path
		- not even for an own-team ticket - and never the customer email, ticket text or subject,
		including through a Communication linked to the ticket."""
		# False: the A-10 provisioning (no HD Agent record); True: a leftover active HD Agent record,
		# where only ACC's deny hooks protect the native paths.
		for hd_agent in (False, True):
			with self.subTest(hd_agent=hd_agent):
				self.check_r9(hd_agent)

	def check_r9(self, hd_agent: bool) -> None:
		sup = self.supervisor(hd_agent=hd_agent)
		ticket = self.ticket(self.team([sup.user]))
		comm = frappe.get_doc(
			{
				"doctype": "Communication",
				"communication_type": "Communication",
				"communication_medium": "Email",
				"sent_or_received": "Received",
				"sender": ticket["raised_by"],
				"subject": ticket["subject"],
				"content": ticket["secret"],
				"reference_doctype": "HD Ticket",
				"reference_name": ticket["name"],
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		# control: the same key authenticates and reads this very ticket through the sanctioned tool
		control, _ = self.detail(sup, ticket["name"], "r9-control")
		self.assertEqual(control.status, 200, control.body)
		self.assertEqual(control.message["data"]["ticket_id"], ticket["name"])
		calls = self.native_calls(ticket)
		calls["communication"] = (f"/api/resource/Communication/{comm.name}", None)
		for label, (path, query) in calls.items():
			response = http("GET", path, headers=sup.auth, query=query)
			with self.subTest(path=label):
				self.assertNativeNothing(response, label)
				self.assertNoLeak(response, ticket, subject=True)

	def test_r10_shared_ticket_never_returns_protected_fields(self) -> None:
		"""R10 (OC-18, permission level 9): an explicit DocShare is Frappe's own grant and bypasses
		controller hooks; the protected fields are still stripped for a supervisor and a manager on
		REST v1, REST v2 and frappe.client.get."""
		sup = self.supervisor()
		manager = self.residue.user("mgr", [MANAGER])
		ticket = self.ticket(self.team([]))
		# controls, before any share exists: each principal's key authenticates and runs a sanctioned read it is
		# allowed (supervisor: team queue; manager: KPI report, R13), so the native responses below are not
		# 401s in disguise.
		self.assertEqual(self.report(sup, QUEUE, OPEN).status, 200)
		self.assertEqual(self.report(manager, KPIS, KPI_WINDOW).status, 200)
		for principal in (sup, manager):
			frappe.share.add_docshare(
				"HD Ticket", ticket["name"], principal.user, read=1, flags={"ignore_share_permission": True}
			)
		frappe.db.commit()
		# MIS-02: a share is no right to aggregate HD Ticket (``mis.source_unavailable_reason`` ignores shares), so
		# the manager's KPI report still returns: the backlog is unavailable with a reason, every other metric
		# (AI Session aggregates included) is present, and no protected field or ticket text is in the report.
		kpis = self.report(manager, KPIS, KPI_WINDOW)
		self.assertEqual(kpis.status, 200, kpis.body)
		by_key = {row["metric_key"]: row for row in kpis.message["result"] if row["period"] == "Total"}
		self.assertIsNone(by_key["open_ticket_backlog"]["value"])
		self.assertTrue(by_key["open_ticket_backlog"]["note"], by_key["open_ticket_backlog"])
		self.assertEqual(by_key["sessions_total"]["value"], 0)  # present and computed (empty 2001 window)
		self.assertEqual(by_key["sessions_total"]["source"], "AI Session")
		self.assertFalse(by_key["sessions_total"]["note"])
		self.assertIn("HD Ticket: current user may not read HD Ticket", kpis.message.get("message") or "")
		leaked = json.dumps(kpis.body, default=str)
		for needle in (ticket["raised_by"], ticket["secret"], ticket["subject"]):
			self.assertNotIn(needle, leaked)
		for principal in (sup, manager):
			for path, query in (
				(f"/api/resource/HD Ticket/{ticket['name']}", None),
				(f"/api/v2/document/HD Ticket/{ticket['name']}", None),
				("/api/method/frappe.client.get", {"doctype": "HD Ticket", "name": ticket["name"]}),
			):
				response = http("GET", path, headers=principal.auth, query=query)
				with self.subTest(user=principal.user, path=path):
					# the share is Frappe's own grant: the read must succeed and return this ticket
					self.assertEqual(response.status, 200, response.body)
					self.assertNotIn(ticket["raised_by"], json.dumps(response.body, default=str))
					body = response.body if isinstance(response.body, dict) else {}
					doc = body.get("data") or body.get("message") or {}
					self.assertIsInstance(doc, dict, response.body)
					self.assertEqual(doc.get("name"), ticket["name"], response.body)
					for fieldname in PROTECTED:
						self.assertFalse(doc.get(fieldname), fieldname)

	def test_r11_filter_on_protected_field_is_no_oracle(self) -> None:
		"""R11: filtering by a protected field through the supervisor's key does not tell a matching
		ticket from a non-matching one (refused, or both empty)."""
		# False: the A-10 provisioning (no HD Agent record); True: a leftover active HD Agent record,
		# where only ACC's deny hooks protect the native paths.
		for hd_agent in (False, True):
			with self.subTest(hd_agent=hd_agent):
				self.check_r11(hd_agent)

	def check_r11(self, hd_agent: bool) -> None:
		sup = self.supervisor(hd_agent=hd_agent)
		ticket = self.ticket(self.team([sup.user]))
		# control: the same key authenticates and reads this very ticket through the sanctioned tool
		control, _ = self.detail(sup, ticket["name"], "r11-control")
		self.assertEqual(control.status, 200, control.body)
		self.assertEqual(control.message["data"]["ticket_id"], ticket["name"])
		# leak count: the ticket name as a real occurrence (exact leaf, or bounded in text), not as digits
		# inside a larger number or a traceback line number (name_leak.py)
		results, shapes = [], []
		for value in (ticket["raised_by"], f"{tag('nobody')}@example.test"):
			response = http(
				"GET",
				"/api/resource/HD Ticket",
				headers=sup.auth,
				query={"filters": json.dumps([["HD Ticket", "raised_by", "=", value]])},
			)
			self.assertNativeNothing(response, "v1 list")
			results.append((response.status, count_name_leaks(response.body, ticket["name"])))
			shapes.append(self.response_shape(response))
		self.assertEqual(results[0], results[1])
		self.assertEqual(results[0][1], 0)
		self.assertEqual(shapes[0], shapes[1])  # same status, error type, envelope keys and rows


class TestAutomaticAssignment(Nod02bTestCase):
	"""Owner decision 2026-12-01 (document 12 §2.2 "Automatic assignment and sharing"): a Nod-only
	supervisor is never picked by the team's Helpdesk assignment rule and never gets the share Frappe's
	assign_to creates for an assignee without read; users who also hold a native Helpdesk role keep
	native assignment and read."""

	ROUNDS = 6  # three full cycles of a three-member round robin

	def agent(self, label: str = "agent") -> Principal:
		principal = self.residue.user(label, ["Agent"])
		self.make_agent(principal, keep_agent_role=True)
		return principal

	def open_todos(self, ticket: str) -> list[str]:
		return frappe.get_all(
			"ToDo",
			filters={"reference_type": "HD Ticket", "reference_name": ticket, "status": "Open"},
			pluck="allocated_to",
		)

	def shares(self, ticket: str, user: str) -> int:
		return frappe.db.count("DocShare", {"share_doctype": "HD Ticket", "share_name": ticket, "user": user})

	def test_r16_round_robin_skips_nod_only_supervisor(self) -> None:
		"""R16: tickets of a team whose rule lists the Nod-only supervisor first are assigned, over three
		round-robin cycles, only to the eligible agents; the supervisor gets no ToDo and no DocShare, and
		its key still reads nothing natively; with only the supervisor in the team the ticket is created
		unassigned."""
		sup = self.supervisor()
		agents = [self.agent("agent1"), self.agent("agent2")]
		team = self.team([sup.user, *(a.user for a in agents)])
		rule = frappe.db.get_value("HD Team", team, "assignment_rule")
		self.assertEqual(frappe.db.get_value("Assignment Rule", rule, "rule"), "Round Robin")
		tickets = [self.ticket(team) for _ in range(self.ROUNDS)]
		frappe.db.rollback()
		assigned = []
		for ticket in tickets:
			with self.subTest(ticket=ticket["name"]):
				todos = self.open_todos(ticket["name"])
				self.assertEqual(len(todos), 1, todos)
				self.assertIn(todos[0], {a.user for a in agents})
				self.assertEqual(self.shares(ticket["name"], sup.user), 0)
				assigned.extend(todos)
		self.assertEqual(set(assigned), {a.user for a in agents})
		self.assertEqual(frappe.db.count("ToDo", {"allocated_to": sup.user}), 0)
		self.assertEqual(frappe.db.count("DocShare", {"share_doctype": "HD Ticket", "user": sup.user}), 0)
		# the native reads with a leftover active HD Agent record (hd_agent=True): a second supervisor outside
		# these teams, where only ACC's deny hooks protect the native paths
		leftover = self.supervisor("r16-agent", hd_agent=True)
		for ticket in tickets:
			for label, (path, query) in self.native_calls(ticket).items():
				for hd_agent, reader in ((False, sup), (True, leftover)):
					response = http("GET", path, headers=reader.auth, query=query)
					with self.subTest(ticket=ticket["name"], path=label, hd_agent=hd_agent):
						self.assertNativeNothing(response, label)
						self.assertNoLeak(response, ticket, subject=True)

		alone = self.ticket(self.team([sup.user]))
		frappe.db.rollback()
		self.assertTrue(frappe.db.exists("HD Ticket", alone["name"]))
		self.assertEqual(self.open_todos(alone["name"]), [])
		self.assertEqual(self.shares(alone["name"], sup.user), 0)

	def test_r17_supervisor_with_agent_role_keeps_native_assignment_and_read(self) -> None:
		"""R17: a user holding AI Team Supervisor and the native Agent role is assigned by the rule as
		before and reads the ticket, protected fields included, through the native API."""
		dual = self.supervisor("dual", extra_roles=("Agent",))
		ticket = self.ticket(self.team([dual.user]))
		frappe.db.rollback()
		self.assertEqual(self.open_todos(ticket["name"]), [dual.user])
		response = http("GET", f"/api/resource/HD Ticket/{ticket['name']}", headers=dual.auth)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.body["data"]["name"], ticket["name"])
		self.assertEqual(response.body["data"]["raised_by"], ticket["raised_by"])

	def test_r18_manual_assignment_share_refused_explicit_share_unchanged(self) -> None:
		"""R18: an agent's manual assign of an HD Ticket to the Nod-only supervisor is refused (the share
		assign_to would create is refused) and leaves no ToDo and no DocShare; an explicit share is
		still Frappe's own grant (R10)."""
		sup = self.supervisor()
		agent = self.agent()
		ticket = self.ticket(self.team([agent.user]))
		response = http(
			"POST",
			"/api/method/frappe.desk.form.assign_to.add",
			headers=agent.auth,
			json_body={"args": {"assign_to": [sup.user], "doctype": "HD Ticket", "name": ticket["name"]}},
		)
		self.assertEqual(response.status, 403, response.body)
		self.assertIn("Nod-only principals", json.dumps(response.body, default=str))
		frappe.db.rollback()
		self.assertNotIn(sup.user, self.open_todos(ticket["name"]))
		self.assertEqual(frappe.db.count("ToDo", {"allocated_to": sup.user}), 0)
		self.assertEqual(self.shares(ticket["name"], sup.user), 0)
		frappe.share.add_docshare(
			"HD Ticket", ticket["name"], sup.user, read=1, flags={"ignore_share_permission": True}
		)
		frappe.db.commit()
		self.assertEqual(self.shares(ticket["name"], sup.user), 1)

	def manager(self, label: str = "mgr", *, hd_agent: bool = False) -> Principal:
		"""An ``AI Operations Manager``: a Nod-only principal (a Nod record role, no protected-level role).
		``hd_agent`` adds the leftover active HD Agent record without the Agent role (X-05c)."""
		principal = self.residue.user(label, [MANAGER])
		if hd_agent:
			self.make_agent(principal, keep_agent_role=False)
		return principal

	def test_r16_mgr_round_robin_and_load_balancing_skip_nod_only_manager(self) -> None:
		"""R16-mgr (X-05c): a team whose rule lists an AI Operations Manager with a leftover active HD Agent
		record first assigns only its eligible agents, under Round Robin and under Load Balancing, over three
		cycles; the manager gets no ToDo and no DocShare; a team where the manager is the only member
		(under Load Balancing too) leaves the ticket unassigned."""
		for rule_name in ("Round Robin", "Load Balancing"):
			with self.subTest(rule=rule_name):
				self.check_r16_mgr(rule_name)

	def check_r16_mgr(self, rule_name: str) -> None:
		mgr = self.manager(hd_agent=True)
		agents = [self.agent("agent1"), self.agent("agent2")]
		team = self.team([mgr.user, *(a.user for a in agents)])
		rule = frappe.get_doc("Assignment Rule", frappe.db.get_value("HD Team", team, "assignment_rule"))
		rule.rule = rule_name
		rule.save(ignore_permissions=True)
		frappe.db.commit()
		tickets = [self.ticket(team) for _ in range(self.ROUNDS)]
		frappe.db.rollback()
		assigned = []
		for ticket in tickets:
			with self.subTest(ticket=ticket["name"]):
				todos = self.open_todos(ticket["name"])
				self.assertEqual(len(todos), 1, todos)
				self.assertIn(todos[0], {a.user for a in agents})
				self.assertEqual(self.shares(ticket["name"], mgr.user), 0)
				assigned.extend(todos)
		self.assertEqual(set(assigned), {a.user for a in agents})
		self.assertEqual(frappe.db.count("ToDo", {"allocated_to": mgr.user}), 0)
		self.assertEqual(frappe.db.count("DocShare", {"share_doctype": "HD Ticket", "user": mgr.user}), 0)
		alone_team = self.team([mgr.user])
		alone_rule = frappe.get_doc(
			"Assignment Rule", frappe.db.get_value("HD Team", alone_team, "assignment_rule")
		)
		alone_rule.rule = "Load Balancing"
		alone_rule.save(ignore_permissions=True)
		alone = self.ticket(alone_team)
		frappe.db.rollback()
		self.assertTrue(frappe.db.exists("HD Ticket", alone["name"]))
		self.assertEqual(self.open_todos(alone["name"]), [])
		self.assertEqual(self.shares(alone["name"], mgr.user), 0)

	def test_r16_mgr_based_on_field_refuses_nod_only_manager(self) -> None:
		"""R16-mgr, Based on Field (X-05c): a rule that takes the assignee from ``raised_by`` refuses an AI
		Operations Manager named there (``TicketAssignmentRule.get_user`` returns no user), with or without a
		leftover active HD Agent record, and still returns an agent named there (control)."""
		agent = self.agent()
		team = self.team([agent.user])
		rule = frappe.get_doc("Assignment Rule", frappe.db.get_value("HD Team", team, "assignment_rule"))
		rule.rule = "Based on Field"  # in memory only: get_user reads the rule's attributes, nothing is saved
		rule.field = "raised_by"
		for hd_agent in (False, True):
			with self.subTest(hd_agent=hd_agent):
				mgr = self.manager(hd_agent=hd_agent)
				ticket = self.ticket(team)
				frappe.db.set_value("HD Ticket", ticket["name"], "raised_by", mgr.user)
				frappe.db.commit()
				doc = frappe.get_doc("HD Ticket", ticket["name"])
				self.assertIsNone(rule.get_user(doc))
				doc.raised_by = agent.user
				self.assertEqual(rule.get_user(doc), agent.user)

	def test_r18_mgr_manual_assignment_refused_with_and_without_hd_agent(self) -> None:
		"""R18-mgr (X-05c): an agent's manual assign of an HD Ticket to an AI Operations Manager is refused
		(403, the Nod-only principal message) and leaves no ToDo and no DocShare, both with a leftover active
		HD Agent record and with no HD Agent record at all."""
		for hd_agent in (False, True):
			with self.subTest(hd_agent=hd_agent):
				self.check_r18_mgr(hd_agent)

	def check_r18_mgr(self, hd_agent: bool) -> None:
		mgr = self.manager(hd_agent=hd_agent)
		agent = self.agent()
		ticket = self.ticket(self.team([agent.user]))
		response = http(
			"POST",
			"/api/method/frappe.desk.form.assign_to.add",
			headers=agent.auth,
			json_body={"args": {"assign_to": [mgr.user], "doctype": "HD Ticket", "name": ticket["name"]}},
		)
		self.assertEqual(response.status, 403, response.body)
		self.assertIn("Nod-only principals", json.dumps(response.body, default=str))
		frappe.db.rollback()
		self.assertNotIn(mgr.user, self.open_todos(ticket["name"]))
		self.assertEqual(frappe.db.count("ToDo", {"allocated_to": mgr.user}), 0)
		self.assertEqual(self.shares(ticket["name"], mgr.user), 0)

	def test_r18_mgr_explicit_share_without_todo_still_allowed(self) -> None:
		"""R18-mgr regression (R10, X-05c): an explicit share of an HD Ticket to an AI Operations Manager with
		no open ToDo is still created by an administrator, is not refused by the DocShare hook, and survives
		the migrate cleanup; it creates no assignment for the manager."""
		mgr = self.manager()
		ticket = self.ticket(self.team([]))
		frappe.share.add_docshare(
			"HD Ticket", ticket["name"], mgr.user, read=1, flags={"ignore_share_permission": True}
		)
		frappe.db.commit()
		self.assertEqual(self.shares(ticket["name"], mgr.user), 1)
		nod_access.apply()
		self.assertEqual(self.shares(ticket["name"], mgr.user), 1)
		self.assertNotIn(mgr.user, self.open_todos(ticket["name"]))

	def test_r17_mgr_with_agent_role_keeps_rule_assignment_share_and_read(self) -> None:
		"""R17-mgr (control, X-05c): an AI Operations Manager who also holds the native Agent role is not a
		Nod-only principal: the team rule assigns it, a share of the ticket to it is kept by the migrate
		cleanup, and it reads the ticket natively with the protected fields."""
		dual = self.residue.user("mgrdual", [MANAGER, "Agent"])
		self.make_agent(dual, keep_agent_role=True)
		ticket = self.ticket(self.team([dual.user]))
		frappe.db.rollback()
		self.assertEqual(self.open_todos(ticket["name"]), [dual.user])
		frappe.share.add_docshare(
			"HD Ticket", ticket["name"], dual.user, read=1, flags={"ignore_share_permission": True}
		)
		frappe.db.commit()
		nod_access.apply()
		self.assertEqual(self.shares(ticket["name"], dual.user), 1)
		self.assertEqual(self.open_todos(ticket["name"]), [dual.user])
		response = http("GET", f"/api/resource/HD Ticket/{ticket['name']}", headers=dual.auth)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.body["data"]["raised_by"], ticket["raised_by"])


class TestNativeAssignmentWrites(Nod02bTestCase):
	"""Role model C' (owner decision 2026-12-03, document 12 §2.4): a restricted Nod principal reads and
	never writes. The principal here is the hard case: a Nod-only supervisor that still has an ACTIVE
	``HD Agent`` record (the ``Agent`` role removed afterwards, as ``supervisor`` provisions it), which
	``helpdesk.utils.is_agent`` counts as an agent. ``ticket_guard.is_ticket_staff`` must still not treat
	it as ticket staff, or the native ``ToDo`` paths would assign any ticket."""

	def principal(self) -> tuple[Principal, dict[str, str], Principal]:
		"""(restricted supervisor, an own-team ticket, a Helpdesk agent to assign to). The ticket's team
		lists only the supervisor, whom the assignment rule skips, so the ticket starts unassigned."""
		from helpdesk.utils import is_agent

		# X-05/X-05b: this is the leftover-HD-Agent case on purpose (a restricted principal Helpdesk counts as agent)
		sup = self.supervisor(hd_agent=True)
		other = self.residue.user("other", ["Agent"])
		self.make_agent(other, keep_agent_role=True)
		ticket = self.ticket(self.team([sup.user]))
		frappe.db.rollback()
		self.assertTrue(nod_access.is_restricted_nod_principal(sup.user))
		self.assertTrue(is_agent(sup.user))  # the review panel's PLAUSIBLE scenario: restricted AND an agent
		self.assertEqual(self.assignment_state(ticket["name"]), (None, []))
		return sup, ticket, other

	def assertProtectedAssignment(
		self, corr: dict[str, str], actor: Principal, ticket: str, reason: str
	) -> None:
		"""The guard's durable audit row of a refused assignment write: ``protected_assignment`` with the
		operation-specific ``reason``, against this ticket and actor."""
		rows = self.residue.audit_by_correlation(corr["X-Correlation-ID"])
		self.assertIn(
			(actor.user, "protected_assignment", reason, "HD Ticket", ticket),
			[(r.actor, r.result_code, r.reason, r.target_doctype, r.target_name) for r in rows],
			rows,
		)

	def assignment_state(self, ticket: str) -> tuple[Any, list[str]]:
		"""(``HD Ticket._assign``, open ToDo assignees) read from the database."""
		frappe.db.rollback()
		assign = frappe.db.get_value("HD Ticket", ticket, "_assign")
		open_todos = frappe.get_all(
			"ToDo",
			filters={"reference_type": "HD Ticket", "reference_name": ticket, "status": "Open"},
			pluck="allocated_to",
		)
		return (assign if assign not in ("", "[]") else None), sorted(open_todos)

	def owned_todo(self, ticket: str, assignee: str, owner: str) -> str:
		"""An existing assignment ToDo whose ``owner`` is the supervisor, so Frappe's own ToDo DocPerm
		(owner may write) lets the request through and only the ticket guard can refuse it."""
		todo = frappe.get_doc(
			{
				"doctype": "ToDo",
				"reference_type": "HD Ticket",
				"reference_name": ticket,
				"allocated_to": assignee,
				"description": tag("todo"),
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value("ToDo", todo.name, {"owner": owner, "assigned_by": owner}, update_modified=False)
		frappe.db.commit()
		return todo.name

	def test_r24_restricted_supervisor_cannot_create_or_modify_assignment_todo_via_rest(self) -> None:
		"""R24: through ``/api/resource/ToDo`` the supervisor can neither create an assignment ToDo for an
		HD Ticket nor update or delete one it owns; no ToDo changes and ``_assign`` stays as it was."""
		sup, ticket, other = self.principal()
		name = ticket["name"]
		corr = self.residue.correlation("r24-insert")
		created = http(
			"POST",
			"/api/resource/ToDo",
			headers={**sup.auth, **corr},
			json_body={
				"reference_type": "HD Ticket",
				"reference_name": name,
				"allocated_to": other.user,
				"description": tag("assign"),
			},
		)
		self.assertEqual(created.status, 403, created.body)
		self.assertProtectedAssignment(corr, sup, name, "protected_assignment_insert")
		self.assertEqual(self.assignment_state(name), (None, []))
		todo = self.owned_todo(name, other.user, sup.user)
		before = self.assignment_state(name)
		self.assertEqual(before[1], [other.user])
		corr = self.residue.correlation("r24-update")
		updated = http(
			"PUT",
			f"/api/resource/ToDo/{todo}",
			headers={**sup.auth, **corr},
			json_body={"allocated_to": sup.user, "status": "Cancelled"},
		)
		self.assertEqual(updated.status, 403, updated.body)
		self.assertProtectedAssignment(corr, sup, name, "protected_assignment_update")
		corr = self.residue.correlation("r24-delete")
		deleted = http("DELETE", f"/api/resource/ToDo/{todo}", headers={**sup.auth, **corr})
		self.assertEqual(deleted.status, 403, deleted.body)
		self.assertProtectedAssignment(corr, sup, name, "protected_assignment_delete")
		frappe.db.rollback()
		row = frappe.db.get_value("ToDo", todo, ["allocated_to", "status"], as_dict=True)
		self.assertEqual((row.allocated_to, row.status), (other.user, "Open"))
		self.assertEqual(self.assignment_state(name), before)

	def test_r24b_restricted_supervisor_cannot_read_an_assignment_todo_of_a_ticket(self) -> None:
		"""R24b (F-EVT): a Nod-only supervisor can neither read an HD Ticket assignment ToDo (by REST or in a
		list) nor is the ToDo hook granting it a read. The booking hook (``ai_blind_has_permission``) hands
		HD Ticket ToDo write types to ``ticket_guard`` (R24 refuses those with an audit row) and keeps reads
		denied; a booking ToDo stays denied for every type."""
		from ai_call_center import booking_guard

		sup, ticket, other = self.principal()
		name = ticket["name"]
		todo = frappe.get_doc(
			{
				"doctype": "ToDo",
				"reference_type": "HD Ticket",
				"reference_name": name,
				"allocated_to": other.user,
				"description": tag("read"),
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		read = http(
			"GET",
			f"/api/resource/ToDo/{todo.name}",
			headers={**sup.auth, **self.residue.correlation("r24b-get")},
		)
		self.assertEqual(read.status, 403, read.body)
		self.assertNotIn(todo.description, str(read.body))
		listing = http(
			"GET",
			"/api/resource/ToDo",
			headers={**sup.auth, **self.residue.correlation("r24b-list")},
			query={
				"filters": json.dumps([["reference_type", "=", "HD Ticket"], ["reference_name", "=", name]]),
				"fields": json.dumps(["name", "description"]),
			},
		)
		self.assertEqual(listing.status, 200, listing.body)
		self.assertNotIn(todo.description, str(listing.body))
		ticket_todo = frappe.new_doc("ToDo")
		ticket_todo.update({"reference_type": "HD Ticket", "reference_name": name, "allocated_to": other.user})
		booking_todo = frappe.new_doc("ToDo")
		booking_todo.update({"reference_type": "Appointment", "reference_name": name, "allocated_to": other.user})
		for ptype in ("read", "select", "print", "email"):
			self.assertFalse(booking_guard.ai_blind_has_permission(ticket_todo, ptype, user=sup.user), ptype)
		for ptype in ("create", "write", "delete"):
			self.assertTrue(booking_guard.ai_blind_has_permission(ticket_todo, ptype, user=sup.user), ptype)
			self.assertFalse(booking_guard.ai_blind_has_permission(booking_todo, ptype, user=sup.user), ptype)
		self.assertFalse(booking_guard.ai_blind_has_permission(booking_todo, "read", user=sup.user))

	def test_r25_restricted_supervisor_cannot_call_assign_to_add(self) -> None:
		"""R25: ``frappe.desk.form.assign_to.add`` by the supervisor (to a Helpdesk agent and to itself) is
		refused by the ticket guard and leaves the ticket unassigned.

		Frappe's ``assign_to._add`` first runs ``frappe.get_doc(doctype, name).check_permission()`` (a read
		check) and ``nod_access.ticket_has_permission`` already refuses a restricted principal that read, so
		with the production read lock alone the call is a 403 whether or not ``is_ticket_staff`` excludes the
		principal (it would pass R25 with that check removed). The test therefore runs the calls with the
		supervisor's own-team read sanctioned, as ``ticket_detail`` does (``nod_access.in_sanctioned_read``
		patched for the process, which the request's worker thread shares), proves by a native read that the
		ticket read check passes during the call, and only then expects the refusal: the ``ToDo`` insert
		reaches ``ticket_guard._guard_todo`` and is refused there (``protected_assignment_insert``). Without
		the restricted check in ``is_ticket_staff`` the active ``HD Agent`` record makes the principal staff,
		the insert passes and this test fails."""
		sup, ticket, other = self.principal()
		name = ticket["name"]
		read_path = f"/api/resource/HD Ticket/{name}"
		self.assertGreaterEqual(http("GET", read_path, headers=sup.auth).status, 400)  # the production lock
		with mock.patch.object(nod_access, "in_sanctioned_read", return_value=True):
			read = http("GET", read_path, headers=sup.auth)
			self.assertEqual(read.status, 200, read.body)  # precondition: the read check passes in the call
			self.assertEqual(read.body["data"]["name"], name)
			for assignee in (other.user, sup.user):
				corr = self.residue.correlation("assign")
				response = http(
					"POST",
					"/api/method/frappe.desk.form.assign_to.add",
					headers={**sup.auth, **corr},
					json_body={"args": {"assign_to": [assignee], "doctype": "HD Ticket", "name": name}},
				)
				with self.subTest(assignee=assignee):
					self.assertEqual(response.status, 403, response.body)
					self.assertEqual(self.assignment_state(name), (None, []))
					rows = self.residue.audit_by_correlation(corr["X-Correlation-ID"])
					self.assertEqual(len(rows), 1, rows)
					self.assertEqual(rows[0].actor, sup.user)
					self.assertEqual(rows[0].result_code, "protected_assignment")
					self.assertEqual(rows[0].reason, "protected_assignment_insert")
					self.assertEqual((rows[0].target_doctype, rows[0].target_name), ("HD Ticket", name))
		self.assertEqual(frappe.db.count("ToDo", {"allocated_to": sup.user}), 0)

	def test_r26_restricted_supervisor_cannot_write_hd_ticket_natively(self) -> None:
		"""R26: REST PUT, ``frappe.client.set_value`` and a REST DELETE of an own-team HD Ticket by the
		supervisor are refused and no ticket field changes."""
		sup, ticket, _ = self.principal()
		name = ticket["name"]
		frappe.db.rollback()
		before = frappe.db.get_value(
			"HD Ticket", name, ["subject", "priority", "status", "agent_group"], as_dict=True
		)
		changed = {"subject": tag("changed"), "priority": "Urgent"}
		put = http("PUT", f"/api/resource/HD Ticket/{name}", headers=sup.auth, json_body=changed)
		self.assertEqual(put.status, 403, put.body)
		set_value = http(
			"POST",
			"/api/method/frappe.client.set_value",
			headers=sup.auth,
			json_body={"doctype": "HD Ticket", "name": name, "fieldname": changed},
		)
		self.assertEqual(set_value.status, 403, set_value.body)
		deleted = http("DELETE", f"/api/resource/HD Ticket/{name}", headers=sup.auth)
		self.assertEqual(deleted.status, 403, deleted.body)
		frappe.db.rollback()
		after = frappe.db.get_value(
			"HD Ticket", name, ["subject", "priority", "status", "agent_group"], as_dict=True
		)
		self.assertEqual(after, before)
		self.assertEqual(self.assignment_state(name), (None, []))

	def test_r27_supervisor_with_agent_role_is_staff_and_keeps_native_assignment(self) -> None:
		"""R27 (positive control): ``AI Team Supervisor`` plus the native ``Agent`` role is not a restricted
		principal and is ticket staff, so it still creates an assignment ``ToDo`` for an HD Ticket natively
		(``/api/resource/ToDo``, assigned to itself so no assignment notification is sent) and Helpdesk's
		``_assign`` follows. The R24-R26 refusals therefore target the restricted principal only."""
		dual = self.supervisor("dual", extra_roles=("Agent",))
		team = self.team([])  # a team of someone else (a synthetic member): not a staff assignment target
		# Helpdesk's own team rule (HD Team.assignment_rule, hd_team.py:63-81) would assign the open ticket to
		# that member on insert and send a Desk notification (mute_emails does not cover it): disable it first.
		rule = frappe.get_doc("Assignment Rule", frappe.db.get_value("HD Team", team, "assignment_rule"))
		rule.disabled = 1
		rule.save(ignore_permissions=True)  # clear_cache drops the cached rule map apply() reads
		frappe.db.commit()
		notifications = {"document_type": "HD Ticket"}
		logs_before = frappe.db.count("Notification Log", notifications)
		ticket = self.ticket(team)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Assignment Rule", rule.name, "disabled"), 1)
		self.assertEqual(self.assignment_state(ticket["name"]), (None, []))  # the rule did not assign
		self.assertFalse(nod_access.is_restricted_nod_principal(dual.user))
		self.assertTrue(ticket_guard.is_ticket_staff(dual.user))
		before = self.assignment_state(ticket["name"])
		self.assertNotIn(dual.user, before[1])
		response = http(
			"POST",
			"/api/resource/ToDo",
			headers=dual.auth,
			json_body={
				"reference_type": "HD Ticket",
				"reference_name": ticket["name"],
				"allocated_to": dual.user,
				"description": tag("assign"),
			},
		)
		self.assertEqual(response.status, 200, response.body)
		assign, open_todos = self.assignment_state(ticket["name"])
		self.assertEqual(open_todos, sorted([*before[1], dual.user]))
		self.assertIn(dual.user, json.loads(assign))
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Notification Log", notifications), logs_before)  # none created

	def test_r29_manager_with_agent_record_is_not_ticket_staff(self) -> None:
		"""R29: an AI Operations Manager without the Agent role but with a leftover ACTIVE ``HD Agent``
		record counts as an agent for ``helpdesk.utils.is_agent``, yet is not ticket staff: a native
		assignment ``ToDo`` for an HD Ticket is refused (403, audited ``protected_assignment_insert``) and
		``_assign`` is unchanged. Controls: the same key authenticates (KPI report 200); a manager who also
		holds the ``Agent`` role (reads level 9) stays staff."""
		from helpdesk.utils import is_agent

		manager = self.residue.user("mgr", [MANAGER])
		dual = self.residue.user("mgrdual", [MANAGER, "Agent"])
		other = self.residue.user("other", ["Agent"])
		self.make_agent(other, keep_agent_role=True)
		self.make_agent(dual, keep_agent_role=True)
		self.make_agent(manager, keep_agent_role=False)
		team = self.team([])
		rule = frappe.get_doc("Assignment Rule", frappe.db.get_value("HD Team", team, "assignment_rule"))
		rule.disabled = 1  # no automatic assignment (and no Desk notification): the ticket stays unassigned
		rule.save(ignore_permissions=True)
		frappe.db.commit()
		ticket = self.ticket(team)
		frappe.db.rollback()
		frappe.clear_cache(user=manager.user)
		frappe.clear_cache(user=dual.user)
		self.assertEqual(self.assignment_state(ticket["name"]), (None, []))
		self.assertNotIn("Agent", frappe.get_roles(manager.user))
		self.assertTrue(is_agent(manager.user))  # the scenario: no Agent role, active HD Agent record
		self.assertFalse(nod_access.is_restricted_nod_principal(manager.user))  # not a supervisor
		self.assertFalse(ticket_guard.is_ticket_staff(manager.user))
		self.assertTrue(ticket_guard.is_ticket_staff(dual.user))  # positive control: reads level 9
		self.assertEqual(self.report(manager, KPIS, KPI_WINDOW).status, 200)
		corr = self.residue.correlation("r29")
		response = http(
			"POST",
			"/api/resource/ToDo",
			headers={**manager.auth, **corr},
			json_body={
				"reference_type": "HD Ticket",
				"reference_name": ticket["name"],
				"allocated_to": other.user,
				"description": tag("assign"),
			},
		)
		self.assertEqual(response.status, 403, response.body)
		self.assertProtectedAssignment(corr, manager, ticket["name"], "protected_assignment_insert")
		self.assertEqual(self.assignment_state(ticket["name"]), (None, []))


class TestLegacyAssignmentShares(Nod02bTestCase):
	"""Owner decision 2026-12-01 (document 12 §2.2 "Pre-existing assignment shares"): a DocShare an
	earlier version created through ``assign_to`` for a Nod-only supervisor is removed on migrate
	(``nod_access.remove_assignment_derived_shares``, run by ``apply``), with the open ToDo that caused
	it; Frappe honours a share after the permission hooks, so the hooks cannot veto it at read time."""

	def legacy(
		self, user: str, ticket: str, *, todo_status: str = "Open", age: int = 0, gap: int = 1
	) -> tuple[str, str]:
		"""What the old ``assign_to._add`` left behind: a ToDo, then (``gap`` seconds later) the DocShare.
		The share is inserted first only because the R18 hook refuses a share while an open ToDo exists."""
		frappe.share.add_docshare("HD Ticket", ticket, user, read=1, flags={"ignore_share_permission": True})
		share = frappe.db.get_value(
			"DocShare", {"share_doctype": "HD Ticket", "share_name": ticket, "user": user}
		)
		todo = frappe.get_doc(
			{
				"doctype": "ToDo",
				"allocated_to": user,
				"reference_type": "HD Ticket",
				"reference_name": ticket,
				"description": "legacy assignment",
				"status": todo_status,
				"assigned_by": "Administrator",
			}
		).insert(ignore_permissions=True)
		base = add_to_date(now_datetime(), seconds=-age)
		frappe.db.set_value("DocShare", share, "creation", base, update_modified=False)
		frappe.db.set_value(
			"ToDo", todo.name, "creation", add_to_date(base, seconds=-gap), update_modified=False
		)
		frappe.db.commit()
		return share, todo.name

	def shares(self, ticket: str, user: str) -> int:
		return frappe.db.count("DocShare", {"share_doctype": "HD Ticket", "share_name": ticket, "user": user})

	def todo_status(self, name: str) -> str | None:
		return frappe.db.get_value("ToDo", name, "status")

	def read_v1(self, principal: Principal, ticket: dict[str, str]) -> Any:
		return http("GET", f"/api/resource/HD Ticket/{ticket['name']}", headers=principal.auth)

	def assertNothingNative(self, principal: Principal, ticket: dict[str, str]) -> None:
		for label, (path, query) in self.native_calls(ticket).items():
			response = http("GET", path, headers=principal.auth, query=query)
			with self.subTest(path=label):
				# documented denial or empty result, and never a 401 (an unauthenticated key proves nothing)
				self.assertNativeNothing(response, label)
				self.assertNoLeak(response, ticket, subject=True)
				if label in ("v1 get", "v2 get", "client.get"):
					self.assertGreaterEqual(response.status, 400, response.body)

	def row_counts(self) -> dict[str, int]:
		doctypes = ("HD Ticket", "AI Action Log", "AI Operation", "AI Operation Event", "ToDo")
		return {doctype: frappe.db.count(doctype) for doctype in doctypes}

	def test_r19_assignment_share_removed_native_paths_close(self) -> None:
		"""R19: the old behaviour's ToDo + DocShare for a Nod-only supervisor on an own-team ticket grants
		native read before the cleanup; after it the share is gone, the ToDo is Cancelled (kept as
		history), all ten native read paths return nothing, and no ticket, audit, journal or ToDo row is
		deleted."""
		# False: the A-10 provisioning (no HD Agent record); True: a leftover active HD Agent record,
		# where only ACC's deny hooks protect the native paths.
		for hd_agent in (False, True):
			with self.subTest(hd_agent=hd_agent):
				self.check_r19(hd_agent)

	def check_r19(self, hd_agent: bool) -> None:
		sup = self.supervisor(hd_agent=hd_agent)
		ticket = self.ticket(self.team([sup.user]))
		share, todo = self.legacy(sup.user, ticket["name"])
		before = self.read_v1(sup, ticket)
		self.assertEqual(before.status, 200, before.body)  # the legacy share does grant read
		counts = self.row_counts()
		nod_access.apply()
		self.assertEqual(self.row_counts(), counts)  # nothing deleted, nothing created
		self.assertFalse(frappe.db.exists("DocShare", share))
		self.assertEqual(self.todo_status(todo), "Cancelled")
		self.assertTrue(frappe.db.exists("HD Ticket", ticket["name"]))
		self.assertNothingNative(sup, ticket)
		# the Nod read tool is unaffected: its own-team scope comes from ticket_in_nod_scope, not from the share
		response, _ = self.detail(sup, ticket["name"])
		self.assertEqual(response.status, 200, response.body)

	def test_r20_closed_todo_share_removed_and_untouched_cases(self) -> None:
		"""R20: a share matched only by a Closed ToDo is removed and the ToDo stays Closed; the share of an
		AI Operations Manager (a Nod-only principal) with an open ToDo is removed and the ToDo Cancelled
		(R20 inverted for managers, Nod-only principals, AI Council decision 2026-12-08, X-05c); the share of an
		Agent-holding supervisor (not Nod-only) is left alone even with a matching ToDo; a share created
		long after the ToDo (an explicit re-share) survives."""
		sup = self.supervisor()
		manager = self.residue.user("mgr", [MANAGER])
		dual = self.supervisor("dual", extra_roles=("Agent",))
		ticket = self.ticket(self.team([sup.user, dual.user]))
		# control: the manager's key authenticates and runs a sanctioned read (KPI report, R13); ``sup`` and
		# ``dual`` are checked by their 200 native reads below
		self.assertEqual(self.report(manager, KPIS, KPI_WINDOW).status, 200)
		closed_share, closed_todo = self.legacy(sup.user, ticket["name"], todo_status="Closed")
		manager_share, manager_todo = self.legacy(manager.user, ticket["name"])
		dual_share, dual_todo = self.legacy(dual.user, ticket["name"])
		other = self.ticket(self.team([sup.user]))
		late_share, late_todo = self.legacy(sup.user, other["name"], gap=3600)
		nod_access.apply()
		self.assertFalse(frappe.db.exists("DocShare", closed_share))
		self.assertEqual(self.todo_status(closed_todo), "Closed")
		self.assertFalse(frappe.db.exists("DocShare", manager_share))
		self.assertEqual(self.todo_status(manager_todo), "Cancelled")
		self.assertTrue(frappe.db.exists("DocShare", dual_share))
		self.assertEqual(self.todo_status(dual_todo), "Open")
		self.assertTrue(frappe.db.exists("DocShare", late_share))
		self.assertEqual(self.todo_status(late_todo), "Open")
		self.assertEqual(self.read_v1(sup, other).status, 200)
		# the Agent-holding supervisor's key authenticates and still reads natively through its kept share
		self.assertEqual(self.read_v1(dual, ticket).status, 200)

	def test_r21_explicit_share_without_todo_keeps_documented_behaviour(self) -> None:
		"""R21: an explicit share to a Nod-only supervisor with no ToDo is not removed by the cleanup and
		keeps its R10 behaviour (readable natively, protected fields stripped); an explicit re-share
		after a cleanup survives the next migrate."""
		sup = self.supervisor()
		ticket = self.ticket(self.team([sup.user]))
		frappe.share.add_docshare(
			"HD Ticket", ticket["name"], sup.user, read=1, flags={"ignore_share_permission": True}
		)
		frappe.db.commit()
		nod_access.apply()
		self.assertEqual(self.shares(ticket["name"], sup.user), 1)
		response = self.read_v1(sup, ticket)
		self.assertEqual(response.status, 200, response.body)
		self.assertNotIn(ticket["raised_by"], json.dumps(response.body, default=str))
		for fieldname in PROTECTED:
			self.assertFalse(response.body["data"].get(fieldname), fieldname)
		# a legacy share is removed; an administrator's explicit re-share afterwards stays
		legacy_ticket = self.ticket(self.team([sup.user]))
		self.legacy(sup.user, legacy_ticket["name"], age=3600)
		nod_access.apply()
		self.assertEqual(self.shares(legacy_ticket["name"], sup.user), 0)
		frappe.share.add_docshare(
			"HD Ticket", legacy_ticket["name"], sup.user, read=1, flags={"ignore_share_permission": True}
		)
		frappe.db.commit()
		nod_access.apply()
		self.assertEqual(self.shares(legacy_ticket["name"], sup.user), 1)

	def test_r22_dual_role_user_keeps_share_todo_and_native_read(self) -> None:
		"""R22: a supervisor who also holds Agent (not a Nod-only supervisor) keeps the legacy share, the
		open ToDo and native read, protected fields included."""
		dual = self.supervisor("dual", extra_roles=("Agent",))
		ticket = self.ticket(self.team([dual.user]))
		share, todo = self.legacy(dual.user, ticket["name"])
		nod_access.apply()
		self.assertTrue(frappe.db.exists("DocShare", share))
		self.assertEqual(self.todo_status(todo), "Open")
		response = self.read_v1(dual, ticket)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.body["data"]["raised_by"], ticket["raised_by"])

	def test_r23_cleanup_is_idempotent_and_covers_a_later_role_change(self) -> None:
		"""R23: a second run changes nothing and reports zero; a user who held Agent when the share and
		ToDo were made and later lost it (now Nod-only) is cleaned by the next run - the case no hook can
		cover at read time."""
		sup = self.supervisor()
		ticket = self.ticket(self.team([sup.user]))
		# control: the supervisor's key authenticates and reads this very ticket through the sanctioned tool
		control, _ = self.detail(sup, ticket["name"], "r23-control")
		self.assertEqual(control.status, 200, control.body)
		self.assertEqual(control.message["data"]["ticket_id"], ticket["name"])
		_, todo = self.legacy(sup.user, ticket["name"])
		self.assertEqual(
			nod_access.remove_assignment_derived_shares(), {"shares_removed": 1, "todos_cancelled": 1}
		)
		counts = self.row_counts()
		self.assertEqual(
			nod_access.remove_assignment_derived_shares(), {"shares_removed": 0, "todos_cancelled": 0}
		)
		self.assertEqual(self.row_counts(), counts)
		self.assertEqual(self.todo_status(todo), "Cancelled")

		later = self.supervisor("later", extra_roles=("Agent",))
		other = self.ticket(self.team([later.user]))
		share2, todo2 = self.legacy(later.user, other["name"])
		self.assertEqual(
			nod_access.remove_assignment_derived_shares(), {"shares_removed": 0, "todos_cancelled": 0}
		)
		frappe.get_doc("User", later.user).remove_roles("Agent")
		# the role change revokes ``later``'s key (SEC-02d): issue it again before ``later`` makes a request
		self.reissue_credentials(later)
		frappe.clear_cache(user=later.user)
		# ``later`` held Agent when ``other`` was created, so the team's round-robin rule also left its own
		# open ToDo for ``later`` on the ticket; every open ToDo of the user on the ticket is cancelled.
		open_todos = frappe.db.count(
			"ToDo",
			{
				"reference_type": "HD Ticket",
				"reference_name": other["name"],
				"allocated_to": later.user,
				"status": "Open",
			},
		)
		self.assertGreaterEqual(open_todos, 1)
		self.assertEqual(
			nod_access.remove_assignment_derived_shares(),
			{"shares_removed": 1, "todos_cancelled": open_todos},
		)
		self.assertFalse(frappe.db.exists("DocShare", share2))
		self.assertEqual(self.todo_status(todo2), "Cancelled")
		# control: ``later``'s key authenticates (now as a Nod-only supervisor) and reads its own-team ticket
		later_control, _ = self.detail(later, other["name"], "r23-later-control")
		self.assertEqual(later_control.status, 200, later_control.body)
		self.assertEqual(later_control.message["data"]["ticket_id"], other["name"])

	def test_r19_mgr_assignment_share_removed_and_todo_cancelled(self) -> None:
		"""R19-mgr (X-05c): the old behaviour's ToDo + DocShare for an AI Operations Manager (a Nod-only
		principal, with or without a leftover active HD Agent record) on an own-team ticket is removed by the
		migrate cleanup, and its open ToDo is Cancelled; no ticket, audit, journal or ToDo row is deleted."""
		for hd_agent in (False, True):
			with self.subTest(hd_agent=hd_agent):
				mgr = self.residue.user("mgr", [MANAGER])
				if hd_agent:
					self.make_agent(mgr, keep_agent_role=False)
				ticket = self.ticket(self.team([mgr.user]))
				share, todo = self.legacy(mgr.user, ticket["name"])
				self.assertEqual(self.todo_status(todo), "Open")
				before = self.read_v1(mgr, ticket)
				self.assertEqual(before.status, 200, before.body)  # the legacy share does grant read
				counts = self.row_counts()
				nod_access.apply()
				self.assertEqual(self.row_counts(), counts)
				self.assertFalse(frappe.db.exists("DocShare", share))
				self.assertEqual(self.todo_status(todo), "Cancelled")
				self.assertTrue(frappe.db.exists("HD Ticket", ticket["name"]))
				self.assertNothingNative(mgr, ticket)


class TestReports(Nod02bTestCase):
	def test_r12_team_queue_own_teams_only_and_safe_columns(self) -> None:
		"""R12 (E2E-16): AI Team Queue returns exactly the caller's own teams' open tickets with the
		documented columns; a team filter narrows to that own team; a foreign team filter gives an empty
		queue; nothing is written."""
		sup = self.supervisor()
		own_a, own_b, other = self.team([sup.user]), self.team([sup.user]), self.team([])
		ticket_a, ticket_b = self.ticket(own_a), self.ticket(own_b)
		foreign = self.ticket(other)
		operations, logs = frappe.db.count("AI Operation"), frappe.db.count("AI Action Log")
		response = self.report(sup, QUEUE, OPEN)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual([c["fieldname"] for c in response.message["columns"]], QUEUE_COLUMNS)
		self.assertEqual(
			{r["ticket"] for r in response.message["result"]}, {ticket_a["name"], ticket_b["name"]}
		)
		self.assertNoLeak(response, foreign, subject=True)
		self.assertNoLeak(response, ticket_a)
		self.assertEqual(self.queue_tickets(sup, {**OPEN, "team": own_a}), {ticket_a["name"]})
		self.assertEqual(self.queue_tickets(sup, {**OPEN, "team": other}), set())
		frappe.db.rollback()
		self.assertEqual(
			(frappe.db.count("AI Operation"), frappe.db.count("AI Action Log")), (operations, logs)
		)

	def test_r13_report_access_matrix(self) -> None:
		"""R13 (E2E-17): the supervisor is denied the CEO/manager aggregates (KPIs, staffing); the manager
		runs them but is denied the team queue (no HD Ticket report permission); AI Receptionist,
		AI Automation, role-less users and Guest are denied all three; a supervisor who also holds a
		working Helpdesk role is denied the queue."""
		self.ensure_role(AUTOMATION)
		sup = self.supervisor()
		manager = self.residue.user("mgr", [MANAGER])
		dual = self.supervisor("dual", ("Agent",))
		cases: list[tuple[Principal | None, str, dict, int]] = [
			(sup, QUEUE, OPEN, 200),
			(sup, KPIS, KPI_WINDOW, 403),
			(sup, STAFFING, STAFFING_FILTERS, 403),
			(manager, KPIS, KPI_WINDOW, 200),
			(manager, STAFFING, STAFFING_FILTERS, 200),
			(manager, QUEUE, OPEN, 403),
			(dual, QUEUE, OPEN, 403),
		]
		refused = [
			self.residue.user(label, roles)
			for label, roles in (("rec", ["AI Receptionist"]), ("auto", [AUTOMATION]), ("none", []))
		]
		for principal in [*refused, None]:
			for report, filters in ((QUEUE, OPEN), (KPIS, KPI_WINDOW), (STAFFING, STAFFING_FILTERS)):
				cases.append((principal, report, filters, 403))
		for principal, report, filters, status in cases:
			response = self.report(principal, report, filters)
			who = principal.user if principal else "Guest"
			with self.subTest(user=who, report=report):
				if principal is None:
					self.assertIn(response.status, (401, 403), response.body)
				else:
					self.assertEqual(response.status, status, response.body)
				if status != 200:
					message = response.message if isinstance(response.message, dict) else {}
					self.assertNotIn("result", message)

	def test_r14_kb_search_not_reachable_for_nod_roles(self) -> None:
		"""R14 (OC-18(b)): KB search is not a Nod tool; the Nod roles are not search_kb principals
		(403 forbidden role_missing, audited)."""
		for principal in (self.supervisor(), self.residue.user("mgr", [MANAGER])):
			corr = self.residue.correlation("kb")
			response = http("GET", SEARCH_PATH, headers={**principal.auth, **corr}, query={"query": "Demo"})
			self.assertEqual(response.status, 403, response.body)
			self.assertEqual(response.message["code"], "forbidden")
			rows = self.residue.audit_by_correlation(corr["X-Correlation-ID"])
			self.assertEqual([r.reason for r in rows], ["role_missing"])

	def test_r15_published_method_spec(self) -> None:
		"""R15 (OC-13): ticket_detail is an unkeyed GET read with exactly the two Nod roles, published
		in boundary.PUBLISHED_METHODS; POST answers 405."""
		spec = boundary.REGISTRY[management_read.ticket_detail]
		self.assertEqual(spec.name, DETAIL)
		self.assertEqual(
			(spec.keyed, spec.http_methods, set(spec.roles)), (False, ("GET",), {SUPERVISOR, MANAGER})
		)
		self.assertIn(DETAIL, boundary.PUBLISHED_METHODS)
		response = http("POST", DETAIL_PATH, headers=self.supervisor().auth, json_body={"ticket_id": "x"})
		self.assertEqual(response.status, 405, response.body)


class TestNoHdAgentSupervisor(Nod02bTestCase):
	"""X-07 (AI Council 2026-12-08, unanimous: Opus 9, Astra 9, Hydrogen 9). A Nod-only supervisor provisioned
	as A-10 designs it has NO HD Agent record. Helpdesk's HD Ticket hooks then treat it as a customer on every
	native path, so ``ticket_detail`` and the AI Team Queue must read without them and enforce the Nod scope
	themselves. Every other read path stays closed. The tests use supervisors without an HD Agent record
	(``supervisor()``); a control in each test shows that the key authenticates."""

	def test_x07_queue_and_detail_show_own_team_tickets_to_a_supervisor_without_hd_agent(self) -> None:
		"""Own-team open tickets in the queue and a ticket_detail for an own-team ticket the supervisor did
		not raise; the response keeps the documented keys and no customer identity or description."""
		from helpdesk.utils import is_agent

		sup = self.supervisor()
		self.assertFalse(is_agent(sup.user))  # the A-10 provisioning: no active HD Agent record
		ticket_a = self.ticket(self.team([sup.user]))
		ticket_b = self.ticket(self.team([sup.user]))
		self.assertEqual(self.queue_tickets(sup), {ticket_a["name"], ticket_b["name"]})
		report = self.report(sup, QUEUE, OPEN)  # the same report run as the queue check above
		self.assertEqual(report.status, 200, report.body)
		self.assertEqual([c["fieldname"] for c in report.message["columns"]], QUEUE_COLUMNS)
		self.assertNoLeak(report, ticket_a)  # customer identity and description never in the queue
		response, _ = self.detail(sup, ticket_a["name"], "x07-own")
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.message["status"], "ok")
		data = response.message["data"]
		self.assertEqual(set(data), DETAIL_KEYS)
		self.assertEqual(data["ticket_id"], ticket_a["name"])
		self.assertEqual(data["subject"], ticket_a["subject"])
		self.assertNoLeak(response, ticket_a)

	def test_x07_other_team_no_team_missing_and_shared_tickets_are_not_found_and_not_queued(self) -> None:
		"""Another team's ticket, a team-less ticket, a missing id and an explicitly DocShared other-team ticket
		answer the same 404 not_found; none of them is in the queue. The share is effective natively (a
		control), so the refusal is the tool's scope and not a missing grant."""
		sup = self.supervisor()
		own = self.ticket(self.team([sup.user]))
		other = self.ticket(self.team([]))
		teamless = self.ticket(None)
		shared = self.ticket(self.team([]))
		frappe.share.add_docshare(
			"HD Ticket", shared["name"], sup.user, read=1, flags={"ignore_share_permission": True}
		)
		frappe.db.commit()
		native = http("GET", f"/api/resource/HD Ticket/{shared['name']}", headers=sup.auth)
		self.assertEqual(native.status, 200, native.body)  # control: the share is effective natively
		control, _ = self.detail(sup, own["name"], "x07-control")
		self.assertEqual(control.status, 200, control.body)
		for ticket in (other, teamless, shared):
			response, _ = self.detail(sup, ticket["name"], "x07-out")
			with self.subTest(ticket=ticket["name"]):
				self.assertNotFound(response)
				self.assertNoLeak(response, ticket, subject=True)
		missing, _ = self.detail(sup, tag("missing"), "x07-missing")
		self.assertNotFound(missing)
		queue = self.report(sup, QUEUE, OPEN)
		self.assertEqual(queue.status, 200, queue.body)
		self.assertEqual({row["ticket"] for row in queue.message["result"]}, {own["name"]})
		for ticket in (other, teamless, shared):
			# Digit-boundary match on the serialized body: a 4-digit name must not match inside a longer number
			# ("...650034" in the summary timestamp). count_name_leaks is not used here: it also counts numbers
			# equal to the name, and the queue columns carry widths (90, 100, ...) that equal ticket names such as
			# "0090". The whole body is still searched (message, columns, result, report_summary); only the
			# timing keys are dropped, since a run time such as 0.0046 would match ticket "0046" (P-150).
			text = json.dumps(without_timing(queue.body), default=str)
			self.assertIsNone(re.search(rf"(?<![0-9]){re.escape(ticket['name'])}(?![0-9])", text), text)

	def test_x07_native_paths_still_read_nothing_without_hd_agent(self) -> None:
		"""The native paths of an own-team ticket still answer a documented denial or an empty result (the
		Helpdesk hooks deny a non-agent, the ACC hooks deny outside sanctioned reads), never the ticket."""
		sup = self.supervisor()
		ticket = self.ticket(self.team([sup.user]))
		control, _ = self.detail(sup, ticket["name"], "x07-native-control")
		self.assertEqual(control.status, 200, control.body)
		for label, (path, query) in self.native_calls(ticket).items():
			response = http("GET", path, headers=sup.auth, query=query)
			with self.subTest(path=label):
				self.assertNativeNothing(response, label)
				self.assertNoLeak(response, ticket, subject=True)

	def test_x07_any_user_permission_fails_closed(self) -> None:
		"""ANY ``User Permission`` would be ignored by ``frappe.get_all`` and the doctype-level read check: HD Ticket
		and HD Team, and also HD Ticket Priority, a doctype HD Ticket only links to (Frappe applies User Permissions
		there too). So both reads refuse the supervisor while such a permission exists: the queue is a refused report
		(403) and ticket_detail the same not_found as a missing ticket."""
		self.assertTrue(frappe.db.exists("HD Ticket Priority", "Medium"))  # a Helpdesk default priority record
		sup = self.supervisor()
		team = self.team([sup.user])
		ticket = self.ticket(team)
		self.assertEqual(self.queue_tickets(sup), {ticket["name"]})  # control, no User Permission
		for allow, value in (("HD Ticket", ticket["name"]), ("HD Team", team), ("HD Ticket Priority", "Medium")):
			with self.subTest(allow=allow):
				permission = frappe.get_doc(
					{"doctype": "User Permission", "user": sup.user, "allow": allow, "for_value": value}
				).insert(ignore_permissions=True)
				# SEC-02d revokes the user's key when its User Permissions change; reissue so the call under
				# test reaches the gate instead of answering 401
				self.reissue_credentials(sup)
				try:
					report = self.report(sup, QUEUE, OPEN)
					self.assertEqual(report.status, 403, report.body)
					self.assertEqual(count_name_leaks(report.body, ticket["name"]), 0, report.body)
					response, _ = self.detail(sup, ticket["name"], f"x07-up-{allow}")
					self.assertNotFound(response)
					self.assertNoLeak(response, ticket, subject=True)
				finally:
					frappe.delete_doc("User Permission", permission.name, ignore_permissions=True, force=True)
					self.reissue_credentials(sup)  # the delete revokes the key again
		self.assertEqual(self.queue_tickets(sup), {ticket["name"]})  # restored after the permissions are gone

	def test_x07_queue_needs_the_supervisor_role_and_ticket_read(self) -> None:
		"""Read gate of the queue (Sol Medium): a manager with team membership but no supervisor role gets no rows.
		The report API refuses it first (no HD Ticket report permission, R13), so the proof of the gate itself is
		the direct call of ``queue_rows``: it raises ``PermissionError`` before ``get_all`` and returns nothing. The
		same gate also demands the doctype-level HD Ticket read, which the supervisor role grants."""
		from ai_call_center.ai_call_center.report.ai_team_queue import ai_team_queue

		manager = self.residue.user("mgr-member", [MANAGER])
		ticket = self.ticket(self.team([manager.user]))
		self.assertEqual(self.report(manager, QUEUE, OPEN).status, 403)
		with self.assertRaises(frappe.PermissionError):
			ai_team_queue.queue_rows(manager.user, dict(OPEN))
		supervisor = self.supervisor()  # control: the supervisor role and the ticket read pass the gate
		# the control supervisor is a member of no team, so the gate passes and the queue is empty
		self.assertEqual(ai_team_queue.queue_rows(supervisor.user, dict(OPEN))[0], [])
		self.assertTrue(frappe.db.exists("HD Ticket", ticket["name"]))

	def test_x07_supervisor_who_also_holds_an_ai_service_role_is_refused(self) -> None:
		"""An AI service role holder keeps no Nod read: the boundary's role allow-list would pass the supervisor
		role, so ``require_record_reader`` refuses it explicitly (reason ``ai_service_role_refused``). Over HTTP the
		detail read is refused by that check (audited). The queue's 403 comes from ``boundary.decline_non_app_request``,
		which refuses the native ``query_report.run`` for an AI-role holder before dispatch; ``require_caller`` (the
		in-process guard) is asserted directly below. A supervisor without the role still reads (control)."""
		self.ensure_role(AUTOMATION)
		control = self.supervisor("ctl")
		control_ticket = self.ticket(self.team([control.user]))
		response, _ = self.detail(control, control_ticket["name"], "x07-ai-control")
		self.assertEqual(response.status, 200, response.body)
		for index, role in enumerate(("AI Receptionist", "AI Trusted Runtime", AUTOMATION)):
			principal = self.supervisor(f"ai{index}", (role,))
			ticket = self.ticket(self.team([principal.user]))
			with self.subTest(role=role):
				response, corr = self.detail(principal, ticket["name"], f"x07-ai-{index}")
				self.assertEqual(response.status, 403, response.body)
				self.assertNoLeak(response, ticket, subject=True)
				rows = self.residue.audit_by_correlation(corr)
				self.assertEqual([(r.result_code, r.reason) for r in rows], [("forbidden", "ai_service_role_refused")])
				report = self.report(principal, QUEUE, OPEN)
				self.assertEqual(report.status, 403, report.body)
				self.assertEqual(count_name_leaks(report.body, ticket["name"]), 0, report.body)
				# in-process: the reason of the explicit refusal, and the queue's own guard refusing the same caller
				from ai_call_center.ai_call_center.report.ai_team_queue import ai_team_queue

				previous = frappe.session.user
				frappe.set_user(principal.user)
				try:
					with self.assertRaises(boundary.Forbidden) as refused:
						management_read.require_record_reader(principal.user)
					self.assertEqual(refused.exception.reason, "ai_service_role_refused")
					with self.assertRaises(frappe.PermissionError):
						ai_team_queue.require_caller()
				finally:
					frappe.set_user(previous)

	def test_x07_queue_and_detail_fields_carry_no_protected_or_higher_level_field(self) -> None:
		"""The allow-listed fields of both reads are never a protected field (customer identity) and never above
		permission level 7, the level the supervisor role reads by design (R1). ``frappe.get_all`` selects
		without the role's field-level check, so the lists themselves carry this guarantee. Standard fields
		(``name``, ``modified``) have no permission level and count as level 0."""
		from ai_call_center.ai_call_center.report.ai_team_queue.ai_team_queue import QUEUE_FIELDS

		meta = frappe.get_meta(nod_access.TICKET)
		fields = {*management_read.DETAIL_FIELDS, *QUEUE_FIELDS}
		levels = {}
		for fieldname in fields:
			field = meta.get_field(fieldname)
			levels[fieldname] = cint(field.permlevel) if field else 0
		self.assertFalse(set(PROTECTED) & fields)
		self.assertTrue(all(level in (0, 7) for level in levels.values()), levels)

	# --- review round 2 (Sol Medium, Sol Low): unrestricted read and permitted queue fields ----------

	def change_supervisor_docperm(self, permlevel: int, values: dict[str, int]) -> None:
		"""Changes the standard ``AI Team Supervisor`` row of HD Ticket at ``permlevel`` for one test and restores
		the original values at cleanup. The row is changed in the database; the doctype meta and the per-request
		role permissions are reloaded, so the next check reads the new grant."""
		name = frappe.db.get_value(
			"Custom DocPerm",
			{"parent": nod_access.TICKET, "role": SUPERVISOR, "permlevel": permlevel, "if_owner": 0},
			"name",
		)
		self.assertTrue(name, f"no standard supervisor row at permlevel {permlevel}")
		before = frappe.db.get_value("Custom DocPerm", name, list(values), as_dict=True)

		def restore() -> None:
			frappe.db.set_value("Custom DocPerm", name, before, update_modified=False)
			frappe.db.commit()
			frappe.clear_cache(doctype=nod_access.TICKET)
			frappe.local.role_permissions = {}

		self.addCleanup(restore)
		frappe.db.set_value("Custom DocPerm", name, values, update_modified=False)
		frappe.db.commit()
		frappe.clear_cache(doctype=nod_access.TICKET)
		frappe.local.role_permissions = {}

	def test_x07_owner_only_ticket_read_is_no_unrestricted_read(self) -> None:
		"""Sol Medium (round 2): ``frappe.has_permission(HD Ticket, read)`` without a document is also true for an
		``If Owner``-only read, which Frappe reports as ``read`` 1. The supervisor's level-0 row is made ``If Owner``
		only (its only HD Ticket read), so the queue is refused and ``ticket_detail`` answers not_found for an own-team
		ticket another user raised. The unchanged grant is the control and reads both."""
		from ai_call_center.ai_call_center.report.ai_team_queue import ai_team_queue

		sup = self.supervisor()
		ticket = self.ticket(self.team([sup.user]))
		self.assertEqual(self.queue_tickets(sup), {ticket["name"]})  # control: the standard grant
		response, _ = self.detail(sup, ticket["name"], "x07-owner-control")
		self.assertEqual(response.status, 200, response.body)
		self.change_supervisor_docperm(0, {"if_owner": 1})
		# the premise: the bare doctype-level check the gates used to make still says yes ...
		self.assertTrue(
			frappe.has_permission(nod_access.TICKET, "read", user=sup.user, ignore_share_permissions=True)
		)
		# ... but the read is owner-restricted, so no unrestricted read
		self.assertFalse(nod_access.has_unrestricted_ticket_read(sup.user))
		with self.assertRaises(frappe.PermissionError):
			ai_team_queue.queue_rows(sup.user, dict(OPEN))
		report = self.report(sup, QUEUE, OPEN)
		# refused, and the refusal carries no result rows
		self.assertEqual(report.status, 403, report.body)
		self.assertFalse(
			isinstance(report.body, dict)
			and isinstance(report.body.get("message"), dict)
			and "result" in report.body["message"],
			report.body,
		)
		# the ticket's unique random strings, never its name: a 4-digit name also matches inside the random
		# hex __frappe_exc_id of the 403 body (flaky); count_name_leaks ignores that hex
		text = json.dumps(report.body, default=str)
		for needle in (ticket["raised_by"], ticket["secret"], ticket["subject"]):
			self.assertNotIn(needle, text)
		self.assertEqual(count_name_leaks(report.body, ticket["name"]), 0, report.body)
		response, _ = self.detail(sup, ticket["name"], "x07-owner-only")
		self.assertNotFound(response)
		self.assertNoLeak(response, ticket, subject=True)

	def test_x07_queue_selects_every_queue_field_for_a_normal_supervisor(self) -> None:
		"""Shipped metadata is unchanged (Sol Low, round 2): a supervisor with the standard grants may read every
		``QUEUE_FIELDS`` field, so the queue selects all of them, keeps all ten columns and every row carries them."""
		from ai_call_center.ai_call_center.report.ai_team_queue import ai_team_queue
		from ai_call_center.ai_call_center.report.ai_team_queue.ai_team_queue import QUEUE_FIELDS

		sup = self.supervisor()
		ticket = self.ticket(self.team([sup.user]))
		rows, context = ai_team_queue.queue_rows(sup.user, dict(OPEN))
		self.assertEqual(context["fields"], list(QUEUE_FIELDS))
		self.assertEqual([c["fieldname"] for c in ai_team_queue.columns(context["fields"])], QUEUE_COLUMNS)
		self.assertEqual([r["ticket"] for r in rows], [ticket["name"]])
		self.assertEqual(set(rows[0]), set(QUEUE_COLUMNS))

	def test_x07_queue_omits_the_columns_of_fields_the_supervisor_may_not_read(self) -> None:
		"""Sol Low (round 2): the supervisor's level-7 read (team, priority, status category, SLA times) is removed
		for this test. The queue still runs (its own-team scope is a query condition on ``agent_group``) but selects
		only the fields the caller may read: no level-7 field is selected, and no column or value of one is returned.
		``name`` is always kept as the row key."""
		from ai_call_center.ai_call_center.report.ai_team_queue import ai_team_queue
		from ai_call_center.ai_call_center.report.ai_team_queue.ai_team_queue import QUEUE_FIELDS

		sup = self.supervisor()
		ticket = self.ticket(self.team([sup.user]))
		self.change_supervisor_docperm(7, {"read": 0})
		# no caller filter: the default Open category is server-side, so the queue runs (Sol Low, round 3)
		rows, context = ai_team_queue.queue_rows(sup.user, {})
		# the level-7 queue fields are read from the site's HD Ticket meta (property setters can move a field, e.g.
		# ticket_type), not hardcoded; the ones the brief names must be among them
		meta = frappe.get_meta(nod_access.TICKET)
		level_seven = {f for f in QUEUE_FIELDS if meta.get_field(f) and meta.get_field(f).permlevel == 7}
		self.assertTrue({"agent_group", "priority", "status_category", "response_by", "resolution_by"} <= level_seven)
		self.assertEqual(context["fields"], [f for f in QUEUE_FIELDS if f not in level_seven])
		self.assertIn("name", context["fields"])
		self.assertEqual([r["ticket"] for r in rows], [ticket["name"]])
		# no value of a level-7 field: their row keys are absent (``team`` is the popped agent_group, set to None)
		self.assertFalse(set(rows[0]) & (level_seven - {"agent_group"}))
		self.assertIsNone(rows[0]["team"])
		columns = [c["fieldname"] for c in ai_team_queue.columns(context["fields"])]
		level_seven_columns = {"team" if f == "agent_group" else f for f in level_seven}
		self.assertEqual(columns, [c for c in QUEUE_COLUMNS if c not in level_seven_columns])

	def test_x07_queue_refuses_a_caller_filter_on_an_unreadable_field(self) -> None:
		"""Sol Low (round 3): with the level-7 read removed as above, a caller-supplied ``priority``,
		``status_category`` or ``team`` filter is refused (fail closed), not dropped: which rows match would reveal
		the unreadable value. The same queue with no caller filter still runs (see the test above)."""
		from ai_call_center.ai_call_center.report.ai_team_queue import ai_team_queue

		sup = self.supervisor()
		self.ticket(self.team([sup.user]))
		self.change_supervisor_docperm(7, {"read": 0})
		for supplied in ({"priority": "Medium"}, {"status_category": "Open"}, {"team": "any-team"}):
			with self.subTest(filter=supplied), self.assertRaises(frappe.PermissionError):
				ai_team_queue.queue_rows(sup.user, supplied)


class TestWithoutTiming(FrappeTestCase):
	def test_drops_execution_time_at_every_depth_and_keeps_other_keys(self) -> None:
		body = {
			"execution_time": 0.0046,
			"result": [{"name": "0046", "execution_time": 1}],
			"report_summary": {"x": {"execution_time": 2, "name": "0046"}},
		}
		self.assertEqual(
			without_timing(body),
			{"result": [{"name": "0046"}], "report_summary": {"x": {"name": "0046"}}},
		)

	def test_scalars_pass_through_and_the_input_is_not_mutated(self) -> None:
		self.assertEqual(without_timing("0046"), "0046")
		self.assertEqual(without_timing(7), 7)
		body = {"execution_time": 1, "name": "0046"}
		without_timing(body)
		self.assertEqual(body, {"execution_time": 1, "name": "0046"})
