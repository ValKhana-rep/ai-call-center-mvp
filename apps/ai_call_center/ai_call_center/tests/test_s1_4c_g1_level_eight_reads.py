"""S1-4c G1: who reads and who writes the caller's name and number, role by role (permission level 8).

The three fields are at level 8 (``ticket_setup.custom_fields``; the coordinator approved this in place of the spec's
level 9). On the pinned Helpdesk, level 8 on HD Ticket is read and written by System Manager, Agent and Agent Manager
only. Customer roles (``HD Customer``, ``HD Customer Manager``) read level 7 and get no level 8; the Nod roles
(``AI Team Supervisor``, ``AI Operations Manager``) have no level 8 either.

Each role is tested on the site, not against the JSON: the form load, the document route, a resource list,
``frappe.client.get_value`` and ``get_list``, the Report Builder list, the CSV export and Helpdesk's own
``get_one`` (customers). A customer's read must succeed (the ticket's name is in the response), so the absence of the
values cannot come from a refusal. A staff read must return the values. Committing tests for a bench.
"""

import json
from typing import Any

import frappe
from frappe.client import set_value as client_set_value
from frappe.utils import now_datetime

from ai_call_center import boundary, insights_security, nod_access
from ai_call_center.boundary import AI_RECEPTIONIST
from ai_call_center.tests.callback_details_support import (
	CANARY_NAME,
	CANARY_NUMBER_STORED,
	NAME,
	NUMBER,
	SAVED_AT,
	TICKET,
	CallbackDetailsFixtures,
	body_text,
	canary_free,
	holds,
)
from ai_call_center.tests.kb_tkt2_support import TicketResidue
from ai_call_center.tests.support import http, unique
from ai_call_center.tests.test_boundary import BoundaryTestCase

TRUSTED_ROLE = "AI Trusted Runtime"
STAFF_ROLES = ("System Manager", "Agent", "Agent Manager")
CUSTOMER_ROLES = ("HD Customer", "HD Customer Manager")
NOD_ROLES = (nod_access.SUPERVISOR_ROLE, nod_access.MANAGER_ROLE)
LEVEL = 8
FIELDS = (NAME, NUMBER, SAVED_AT)
REQUIRED_FOR_CUSTOMERS = ("document", "resource_list", "get_value", "get_list", "helpdesk_get_one")


def read_paths(principal: Any, ticket: str) -> dict[str, Any]:
	"""Every read route the site offers for one ticket, as ``principal``. The report and export routes need the
	Report and Export rights: a role without them is refused there, and the test says so rather than passing."""
	headers = principal.auth
	fields = json.dumps(["name", NAME, NUMBER])
	by_name = json.dumps({"name": ticket})
	return {
		"form_load": http(
			"GET",
			"/api/method/frappe.desk.form.load.getdoc",
			headers=headers,
			query={"doctype": TICKET, "name": ticket},
		),
		"document": http("GET", f"/api/resource/HD%20Ticket/{ticket}", headers=headers),
		"resource_list": http(
			"GET",
			"/api/resource/HD%20Ticket",
			headers=headers,
			query={"fields": fields, "filters": json.dumps([["name", "=", ticket]])},
		),
		"get_value": http(
			"GET",
			"/api/method/frappe.client.get_value",
			headers=headers,
			query={"doctype": TICKET, "filters": by_name, "fieldname": fields},
		),
		"get_list": http(
			"GET",
			"/api/method/frappe.client.get_list",
			headers=headers,
			query={"doctype": TICKET, "fields": fields, "filters": by_name},
		),
		"report": http(
			"GET",
			"/api/method/frappe.desk.reportview.get",
			headers=headers,
			query={"doctype": TICKET, "fields": fields, "filters": by_name},
		),
		"export_csv": http(
			"GET",
			"/api/method/frappe.desk.reportview.export_query",
			headers=headers,
			query={
				"doctype": TICKET,
				"fields": fields,
				"filters": by_name,
				"file_format_type": "CSV",
			},
		),
	}


class LevelEightReadTestCase(CallbackDetailsFixtures, BoundaryTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.started_at = now_datetime()  # before any cleanup is registered: the cleanups read it
		self.tickets = TicketResidue(self.residue)
		self.addCleanup(self.tickets.cleanup)  # runs before the Residue cleanup (LIFO)
		self.addCleanup(self.clean_side_effects)  # registered last, so it runs first
		self.ai = self.residue.user("ai", [AI_RECEPTIONIST])
		self.runtime = self.residue.user("rt", [TRUSTED_ROLE])

	# --- fixtures ------------------------------------------------------------------------------------

	def contact_for(self, user: str) -> str:
		"""The one Contact of ``user``. Frappe creates it when the User is saved (user.py ``on_update`` ->
		``create_contact``), and Helpdesk ``get_user_contact`` takes ONE Contact by ``user``: a second Contact
		for the same user could hide the customer membership. One is created only if Frappe made none."""
		names = frappe.get_all("Contact", filters={"email_id": user}, pluck="name")
		if not names:
			doc = frappe.get_doc(
				{
					"doctype": "Contact",
					"first_name": unique("contact"),
					"user": user,
					"email_ids": [{"email_id": user, "is_primary": 1}],
				}
			).insert(ignore_permissions=True)
			frappe.db.commit()
			names = [doc.name]
		self.assertEqual(len(names), 1, names)
		self.tickets.contacts.append(names[0])
		return str(names[0])

	def linked_customer(self, role: str) -> tuple[Any, str]:
		"""A portal user with ``role``, linked the way Helpdesk links one. The user is created without roles and
		without keys; the HD Customer's FIRST save grants the role (hd_customer.py ``handle_roles``): ``HD Customer`` for a
		member, ``HD Customer Manager`` and ``HD Customer`` for a manager whose ``is_manager`` is set in that save. The
		keys are issued last. A manager's ticket is raised by someone else, so the read can only come from the
		manager membership."""
		principal = self.residue.user(unique(role.lower().replace(" ", "")), [], keys=False)
		contact = self.contact_for(principal.user)
		manager = role == "HD Customer Manager"
		customer = self.customer_with_contact(contact, manager)
		self.assertTrue(holds(principal.user, role), f"{role} not granted by the HD Customer save")
		if manager:
			flag = frappe.db.get_value(
				"HD Customer Member", {"parent": customer, "contact_name": contact}, "is_manager"
			)
			self.assertEqual(flag, 1)  # the membership, not only the role, makes the manager
		raiser = principal.user
		if manager:
			raiser = f"{unique('raiser')}@example.test"  # the manager did not raise this ticket
		ticket = self.saved_by_runtime(label=role)
		frappe.db.set_value(
			TICKET,
			ticket,
			{"customer": customer, "contact": contact, "raised_by": raiser},
			update_modified=False,
		)
		frappe.db.commit()
		return self.issue_keys(principal), ticket

	# --- the guard --------------------------------------------------------------------------------------

	def test_only_the_staff_roles_hold_level_eight_on_ticket(self) -> None:
		rows = frappe.get_all(
			"Custom DocPerm",
			filters={"parent": TICKET, "permlevel": LEVEL},
			fields=["role", "read", "write", "if_owner"],
		)
		granting = {row.role for row in rows if row.read or row.write}
		self.assertEqual(granting, set(STAFF_ROLES), rows)
		standard = frappe.get_all(
			"DocPerm",
			filters={"parent": TICKET, "permlevel": LEVEL},
			fields=["role", "read", "write"],
		)
		self.assertLessEqual({row.role for row in standard if row.read or row.write}, set(STAFF_ROLES))

	def test_fields_are_level_eight_read_only_and_out_of_list_global_search_and_print(self) -> None:
		meta = frappe.get_meta(TICKET)
		for fieldname in FIELDS:
			field = meta.get_field(fieldname)
			self.assertIsNotNone(field, fieldname)
			self.assertEqual(field.permlevel, LEVEL, fieldname)
			self.assertEqual((field.read_only, field.no_copy), (1, 1), fieldname)
			self.assertFalse(field.in_list_view, fieldname)
			self.assertFalse(field.in_global_search, fieldname)
			self.assertTrue(field.print_hide, fieldname)

	# --- reads, per role --------------------------------------------------------------------------------

	def test_customer_roles_read_the_ticket_and_never_the_values(self) -> None:
		for role in CUSTOMER_ROLES:
			with self.subTest(role=role):
				principal, ticket = self.linked_customer(role)
				self.assert_logged_in(principal)
				paths = read_paths(principal, ticket)
				doc = paths["document"]
				self.assertEqual(doc.status, 200, doc.body)  # the ticket is readable: not a refusal
				self.assertEqual((doc.body.get("data") or {}).get("name"), ticket)
				helpdesk = http(
					"GET",
					"/api/method/helpdesk.helpdesk.doctype.hd_ticket.api.get_one",
					headers=principal.auth,
					query={"name": ticket},
				)
				self.assertEqual(helpdesk.status, 200, helpdesk.body)
				paths["helpdesk_get_one"] = helpdesk
				for label, response in paths.items():
					text = body_text(response)
					if label in REQUIRED_FOR_CUSTOMERS:
						self.assertEqual(response.status, 200, (label, response.body))
						self.assertIn(ticket, text, label)
					else:
						# the desk form load and the Report Builder need desk rights a portal role does not hold:
						# such a route may refuse the customer, and the test says so rather than passing
						self.assertIn(response.status, (200, 403), (label, response.status))
					canary_free(text, f"{role} {label}")
				self.assertEqual(paths["export_csv"].status, 200, paths["export_csv"].body)
				self.assertIn(ticket, body_text(paths["export_csv"]))

	def test_nod_roles_get_no_value_through_any_route(self) -> None:
		ticket = self.saved_by_runtime(label="nod")
		for role in NOD_ROLES:
			with self.subTest(role=role):
				principal = self.residue.user(unique(role.lower().replace(" ", "")), [role])
				self.assert_logged_in(principal)
				for label, response in read_paths(principal, ticket).items():
					self.assertNotEqual(response.status, 401, (role, label, response.body))  # not a dead key
					canary_free(body_text(response), f"{role} {label}")

	def test_staff_roles_read_the_values_through_every_route(self) -> None:
		ticket = self.saved_by_runtime(label="staffread")
		for role in STAFF_ROLES:
			with self.subTest(role=role):
				principal = self.staff_with_agent(role)
				for label, response in read_paths(principal, ticket).items():
					self.assertEqual(response.status, 200, (role, label, response.body))
					text = body_text(response)
					self.assertIn(CANARY_NAME, text, (role, label))
					self.assertIn(CANARY_NUMBER_STORED, text, (role, label))

	def test_system_manager_without_an_agent_record_sees_no_row_and_no_value(self) -> None:
		"""Helpdesk v16.3.0 is_agent() is false for a System Manager with no HD Agent record. The desk form load and the
		document route are refused (403). A refusal's text may echo the ticket name the caller asked for (Frappe's
		message), so the name is checked only on the 200 routes, where it must be absent. Every route, refusals included,
		is checked for the canary and the values."""
		ticket = self.saved_by_runtime(label="smnoagent")
		principal = self.residue.user(unique("smplain"), ["System Manager"])
		self.assert_logged_in(principal)
		paths = read_paths(principal, ticket)
		self.assertEqual(paths["form_load"].status, 403, paths["form_load"].body)
		self.assertEqual(paths["document"].status, 403, paths["document"].body)
		for label in ("resource_list", "get_value", "get_list", "report", "export_csv"):
			self.assertEqual(paths[label].status, 200, (label, paths[label].body))
		self.assertEqual(paths["resource_list"].body.get("data"), [])
		self.assertFalse(paths["get_list"].message)
		self.assertFalse(paths["get_value"].message)
		for label, response in paths.items():
			text = body_text(response)
			canary_free(text, f"System Manager without HD Agent {label}")  # every route, refusals included
			if (
				response.status == 200
			):  # a refusal's text may echo the name the caller asked for (Frappe's message)
				self.assertNotIn(ticket, text, label)

	# --- writes, per staff role (condition 3) ----------------------------------------------------------

	def test_staff_cannot_change_the_values_by_save_or_set_value(self) -> None:
		ticket = self.saved_by_runtime(label="staffwrite")
		for role in STAFF_ROLES:
			with self.subTest(role=role):
				principal = self.staff_with_agent(role)
				frappe.set_user(principal.user)
				try:
					doc = frappe.get_doc(TICKET, ticket)
					doc.set(NAME, "Someone Else")
					with self.assertRaises(boundary.ProtectedRecordError):
						doc.save()
					# read BEFORE the rollback: this transaction would see a value it had written
					after_save = frappe.db.get_value(TICKET, ticket, NAME)
					frappe.db.rollback()
					with self.assertRaises(boundary.ProtectedRecordError):
						client_set_value(TICKET, ticket, NUMBER, "+15550100999")
					after_set = frappe.db.get_value(TICKET, ticket, NUMBER)
					frappe.db.rollback()
				finally:
					frappe.set_user("Administrator")
				self.assertEqual((after_save, after_set), (CANARY_NAME, CANARY_NUMBER_STORED), role)
				row = self.row(ticket)
				self.assertEqual(row[NAME], CANARY_NAME, role)
				self.assertEqual(row[NUMBER], CANARY_NUMBER_STORED, role)

	# --- search and Insights ------------------------------------------------------------------------------

	def test_global_search_index_holds_no_value(self) -> None:
		from frappe.utils.global_search import sync_global_search, update_global_search

		ticket = self.saved_by_runtime(label="search")
		doc = frappe.get_doc(TICKET, ticket)
		# positive control: the indexer writes this ticket's searchable fields, so an empty result below would mean nothing
		update_global_search(doc)  # queues on Redis only
		sync_global_search()  # moves the queue into __global_search
		frappe.db.commit()
		indexed = frappe.db.sql(
			"SELECT content FROM `__global_search` WHERE doctype = %s AND name = %s",
			(TICKET, ticket),
			as_dict=True,
		)
		self.assertTrue(indexed, "the positive control row is missing")
		self.assertIn(doc.subject, str(indexed[0].content))
		for row in indexed:
			canary_free(str(row.content), "__global_search")

	def test_insights_roles_hold_no_grant_on_the_ticket_table(self) -> None:
		self.assertIn(TICKET, insights_security.NATIVE_PROTECTED_TABLES)
		granted = frappe.get_all(
			"Custom DocPerm",
			filters={"parent": TICKET, "role": ["in", list(insights_security.INSIGHTS_ROLES)]},
			fields=["role", "read", "permlevel"],
		)
		self.assertEqual([row for row in granted if row.read], [])
