"""US-E1 / E2E-12, E2E-40 (owner decision 2026-12-08, Council option B): the Helpdesk ``Agent`` role reads Appointments.

``booking_setup.ensure_agent_appointment_read`` adds exactly one Custom DocPerm row on ``Appointment`` for ``Agent``
(permlevel 0, read and report, every other right 0). The grant is business-wide: an Agent reads every booking, not only
the bookings of the ticket's customer (documented limitation; per-customer scoping is post-MVP).

The booking-blind hooks (``booking_guard.is_booking_blind``) are unchanged and still refuse AI role holders and Nod-only
principals. Frappe evaluates a ``has_permission`` hook before the role grants (``frappe/permissions.py:239``, the grants
at ``:244``), so the hook is a veto over them: an AI role holder who also holds ``Agent`` is refused, and the list
condition returns no row to them. A Nod-only principal holds no ``Agent`` role, so no grant applies and the role table
refuses it. A Nod-only principal who also holds ``Sales User`` is still refused (``is_nod_only_principal``).

An Agent-only user reads a booking but may not assign it or comment on it (``booking_guard.refuse_agent_appointment_activity``
on ``ToDo`` and ``Comment``, on insert, update and delete), may not change or remove an assignment or comment on a booking,
and may not print it: the HTML print view, the PDF and raw printing are refused by ``booking_guard.appointment_before_print``
(Frappe's print check accepts ``read`` OR ``print``). A booking-staff user keeps all of these.

Real booking through the published tool first (``BookingToolsTestCase.book_ok``), so the Appointment is a real one.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe.desk.form.assign_to import add as assign_to_add
from frappe.desk.form.utils import add_comment
from frappe.utils.print_format import download_pdf

from ai_call_center import booking_guard, booking_setup, boundary, nod_access
from ai_call_center.nod_access import MANAGER_ROLE, SUPERVISOR_ROLE
from ai_call_center.tests.kb_tkt2_support import TicketResidue
from ai_call_center.tests.test_book03_3_tools import BookingToolsTestCase

APPOINTMENT = "Appointment"
AGENT = "Agent"
SALES = "Sales User"
GRANT = booking_setup.AGENT_APPOINTMENT_RIGHTS
RIGHT_FIELDS = list(GRANT)


def agent_rows() -> list[dict[str, Any]]:
	return frappe.get_all(
		"Custom DocPerm",
		filters={"parent": APPOINTMENT, "role": AGENT},
		fields=["name", "permlevel", "if_owner", *RIGHT_FIELDS],
	)


def perm_snapshot_excluding_agent() -> list[dict[str, Any]]:
	rows = frappe.get_all(
		"Custom DocPerm",
		filters={"parent": APPOINTMENT},
		fields=["name", "role", "permlevel", "if_owner", *RIGHT_FIELDS],
		order_by="name asc",
	)
	return [row for row in rows if row["role"] != AGENT]


class TestAgentAppointmentRead(BookingToolsTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.addCleanup(frappe.set_user, "Administrator")
		self.agent = self.residue.user("e1-agent", [AGENT])
		self.ai_with_agent = self.residue.user("e1-aiagent", [AGENT, boundary.AI_RECEPTIONIST])
		self.supervisor = self.residue.user("e1-sup", [SUPERVISOR_ROLE])  # Nod-only
		self.manager = self.residue.user("e1-mgr", [MANAGER_ROLE])  # Nod-only
		self.sales = self.residue.user("e1-sales", [SALES])  # staff, writes Appointment natively
		booked = self.book_ok(self.verified_session(), next(self.slots))
		# book_ok commits through HTTP, on another DB connection: drop this connection's snapshot before reading it.
		frappe.db.rollback()
		self.name = booked["appointment_id"]
		self.assertTrue(frappe.db.exists(APPOINTMENT, self.name))

	@staticmethod
	def as_user(user: str) -> None:
		frappe.set_user(user)

	def test_agent_reads_and_lists_appointments(self) -> None:
		self.as_user(self.agent.user)
		self.assertTrue(frappe.has_permission(APPOINTMENT, "read", doc=self.name, user=self.agent.user))
		self.assertTrue(frappe.has_permission(APPOINTMENT, "report", user=self.agent.user))
		rows = frappe.get_list(APPOINTMENT, filters={"name": self.name}, pluck="name")
		self.assertEqual(rows, [self.name])

	def test_agent_cannot_write_create_delete_or_share(self) -> None:
		self.as_user(self.agent.user)
		for ptype in ("write", "create", "delete", "share", "export", "print", "email"):
			self.assertFalse(
				frappe.has_permission(APPOINTMENT, ptype, user=self.agent.user), f"Agent must not {ptype}"
			)
		with self.assertRaises(frappe.PermissionError):
			frappe.delete_doc(APPOINTMENT, self.name, ignore_permissions=False)
		shares_before = frappe.db.count("DocShare", {"share_doctype": APPOINTMENT, "share_name": self.name})
		with self.assertRaises(frappe.PermissionError):
			frappe.share.add(APPOINTMENT, self.name, self.manager.user, write=1)
		shares_after = frappe.db.count("DocShare", {"share_doctype": APPOINTMENT, "share_name": self.name})
		self.assertEqual(shares_after, shares_before, "a refused share must create no DocShare")

	def test_agent_cannot_share_with_a_staff_user(self) -> None:
		# The refusal here is the missing share right (share=0), not the booking-blind rule: the Sales User is staff.
		self.assertFalse(booking_guard.is_booking_blind(self.sales.user))
		self.as_user(self.agent.user)
		self.assertFalse(frappe.has_permission(APPOINTMENT, "share", doc=self.name, user=self.agent.user))
		shares_before = frappe.db.count("DocShare", {"share_doctype": APPOINTMENT, "share_name": self.name})
		with self.assertRaises(frappe.PermissionError):
			frappe.share.add(APPOINTMENT, self.name, self.sales.user, write=1)
		shares_after = frappe.db.count("DocShare", {"share_doctype": APPOINTMENT, "share_name": self.name})
		self.assertEqual(
			shares_after, shares_before, "an Agent's share of a booking to staff must create no DocShare"
		)

	def test_agent_cannot_assign_comment_or_print(self) -> None:
		self.as_user(self.agent.user)
		self.assertTrue(booking_guard.is_agent_read_only_appointment(self.agent.user))
		self.assertFalse(frappe.has_permission(APPOINTMENT, "print", doc=self.name, user=self.agent.user))
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(APPOINTMENT, self.name).check_permission("print")

		todos = frappe.db.count("ToDo", {"reference_type": APPOINTMENT, "reference_name": self.name})
		with self.assertRaises(frappe.PermissionError):
			assign_to_add(
				{
					"assign_to": [self.sales.user],
					"doctype": APPOINTMENT,
					"name": self.name,
					"description": "E1 assignment",
				}
			)
		self.assertEqual(
			frappe.db.count("ToDo", {"reference_type": APPOINTMENT, "reference_name": self.name}),
			todos,
			"a refused assignment must create no ToDo",
		)

		comments = frappe.db.count("Comment", {"reference_doctype": APPOINTMENT, "reference_name": self.name})
		with self.assertRaises(frappe.PermissionError):
			add_comment(APPOINTMENT, self.name, "E1 comment", self.agent.user, "E1 Agent")
		self.assertEqual(
			frappe.db.count("Comment", {"reference_doctype": APPOINTMENT, "reference_name": self.name}),
			comments,
			"a refused comment must create no Comment",
		)

	def test_agent_cannot_print_appointment_as_html_or_pdf(self) -> None:
		# Frappe's print check accepts read OR print, so the Agent (read only) passes it; the before_print guard refuses
		# both the HTML print view and the PDF before any content is rendered.
		self.as_user(self.agent.user)
		self.assertTrue(frappe.has_permission(APPOINTMENT, "read", doc=self.name, user=self.agent.user))
		with self.assertRaises(frappe.PermissionError):
			frappe.get_print(APPOINTMENT, self.name)
		with self.assertRaises(frappe.PermissionError):
			download_pdf(APPOINTMENT, self.name)

	def test_booking_staff_can_print_appointment(self) -> None:
		# Positive control for the print guard: a Sales User (write on Appointment) still renders the booking.
		self.as_user(self.sales.user)
		self.assertFalse(booking_guard.is_agent_read_only_appointment(self.sales.user))
		html = frappe.get_print(APPOINTMENT, self.name)
		self.assertTrue(html, "booking staff can render the print view")

	def test_agent_cannot_change_or_remove_an_appointment_assignment_or_comment(self) -> None:
		# Staff assign the booking to an Agent-only user. That assignee may not clear the reference, close, or delete the
		# assignment ToDo, nor delete the staff comment on the booking. Each refusal leaves the stored row unchanged.
		self.as_user(self.sales.user)
		assign_to_add(
			{
				"assign_to": [self.agent.user],
				"doctype": APPOINTMENT,
				"name": self.name,
				"description": "E1 assignment",
			}
		)
		todo = frappe.db.get_value(
			"ToDo",
			{"reference_type": APPOINTMENT, "reference_name": self.name, "allocated_to": self.agent.user},
			"name",
		)
		self.assertTrue(todo, "the assignment ToDo exists")
		add_comment(APPOINTMENT, self.name, "E1 staff note", self.sales.user, "E1 Sales")
		comment = frappe.db.get_value(
			"Comment",
			{"reference_doctype": APPOINTMENT, "reference_name": self.name, "content": "E1 staff note"},
			"name",
		)
		self.assertTrue(comment, "the staff comment exists")
		fields = ["reference_type", "reference_name", "status"]
		todo_before = frappe.db.get_value("ToDo", todo, fields, as_dict=True)

		self.as_user(self.agent.user)
		# Update that clears the reference (the stored reference is Appointment; the incoming one is empty).
		doc = frappe.get_doc("ToDo", todo)
		doc.reference_name = None
		with self.assertRaises(frappe.PermissionError):
			doc.save()
		# Close the assignment.
		doc = frappe.get_doc("ToDo", todo)
		doc.status = "Closed"
		with self.assertRaises(frappe.PermissionError):
			doc.save()
		# Delete the assignment.
		with self.assertRaises(frappe.PermissionError):
			frappe.delete_doc("ToDo", todo)
		# Delete the staff comment on the booking.
		with self.assertRaises(frappe.PermissionError):
			frappe.delete_doc("Comment", comment)

		self.assertEqual(frappe.db.get_value("ToDo", todo, fields, as_dict=True), todo_before)
		self.assertTrue(frappe.db.exists("Comment", comment), "a refused comment delete keeps the comment")

	def test_agent_comment_on_other_doctype_is_allowed(self) -> None:
		# The comment guard is scoped to Appointment: an Agent-only user still comments on a ticket.
		tickets = TicketResidue(self.residue)
		self.addCleanup(tickets.cleanup)
		ticket = tickets.ticket()
		self.as_user(self.agent.user)
		before = frappe.db.count("Comment", {"reference_doctype": "HD Ticket", "reference_name": ticket})
		add_comment("HD Ticket", ticket, "E1 agent note", self.agent.user, "E1 Agent")
		self.assertEqual(
			frappe.db.count("Comment", {"reference_doctype": "HD Ticket", "reference_name": ticket}),
			before + 1,
			"an Agent-only user comments on an HD Ticket",
		)

	def test_staff_user_can_still_assign_and_comment(self) -> None:
		# The guard targets Agent-only users. A Sales User keeps the native assign and comment rights on the same booking.
		self.as_user(self.sales.user)
		self.assertFalse(booking_guard.is_agent_read_only_appointment(self.sales.user))
		self.assertTrue(frappe.has_permission(APPOINTMENT, "read", doc=self.name, user=self.sales.user))
		todos = frappe.db.count("ToDo", {"reference_type": APPOINTMENT, "reference_name": self.name})
		assign_to_add(
			{
				"assign_to": [self.sales.user],
				"doctype": APPOINTMENT,
				"name": self.name,
				"description": "E1 staff assignment",
			}
		)
		self.assertEqual(
			frappe.db.count("ToDo", {"reference_type": APPOINTMENT, "reference_name": self.name}),
			todos + 1,
			"a Sales User assigns the booking",
		)
		comments = frappe.db.count("Comment", {"reference_doctype": APPOINTMENT, "reference_name": self.name})
		add_comment(APPOINTMENT, self.name, "E1 staff comment", self.sales.user, "E1 Sales")
		self.assertEqual(
			frappe.db.count("Comment", {"reference_doctype": APPOINTMENT, "reference_name": self.name}),
			comments + 1,
			"a Sales User comments on the booking",
		)

	def test_ai_role_holder_with_agent_is_still_refused(self) -> None:
		self.as_user(self.ai_with_agent.user)
		self.assertFalse(
			frappe.has_permission(APPOINTMENT, "read", doc=self.name, user=self.ai_with_agent.user)
		)
		self.assertEqual(frappe.get_list(APPOINTMENT, filters={"name": self.name}, pluck="name"), [])

	def test_nod_only_principals_are_still_refused(self) -> None:
		# A Nod record role plus Sales User is still Nod-only: Sales User is no protected-level role.
		nod_with_sales = self.residue.user("e1-nodsales", [SUPERVISOR_ROLE, SALES])
		self.assertTrue(nod_access.is_nod_only_principal(nod_with_sales.user))
		for principal in (self.supervisor, self.manager, nod_with_sales):
			with self.subTest(user=principal.user):
				self.as_user(principal.user)
				self.assertFalse(
					frappe.has_permission(APPOINTMENT, "read", doc=self.name, user=principal.user)
				)
				# Without any Appointment role get_list raises; with Sales User the list condition returns nothing.
				try:
					listed = frappe.get_list(APPOINTMENT, filters={"name": self.name}, pluck="name")
				except frappe.PermissionError:
					listed = []
				self.assertEqual(listed, [])

	def test_setup_keeps_every_standard_appointment_role_and_sales_user_reads(self) -> None:
		# Custom DocPerm must hold a row for every standard role (setup_custom_perms copies them). Removing the
		# setup call leaves only the Agent row on a fresh site, and this fails.
		standard = set(frappe.get_all("DocPerm", filters={"parent": APPOINTMENT}, pluck="role"))
		custom = set(frappe.get_all("Custom DocPerm", filters={"parent": APPOINTMENT}, pluck="role"))
		self.assertTrue(standard, "the standard Appointment DocPerm rows exist")
		self.assertLessEqual(
			standard, custom, f"standard roles missing from Custom DocPerm: {standard - custom}"
		)
		self.assertIn(AGENT, custom)
		self.assertTrue(frappe.has_permission(APPOINTMENT, "read", doc=self.name, user=self.sales.user))

	def test_setup_grant_is_exact_and_idempotent(self) -> None:
		rows = agent_rows()
		self.assertEqual(len(rows), 1, rows)
		self.assertEqual(rows[0]["permlevel"], 0)
		self.assertEqual(rows[0]["if_owner"], 0)
		self.assertEqual({k: rows[0][k] for k in RIGHT_FIELDS}, GRANT)
		others_before = perm_snapshot_excluding_agent()

		# Tamper with the Agent row, then run setup twice: the row returns to exactly the grant, one row only.
		frappe.db.set_value("Custom DocPerm", rows[0]["name"], {"write": 1, "share": 1, "export": 1})
		booking_setup.ensure_agent_appointment_read()
		booking_setup.ensure_agent_appointment_read()
		booking_setup.setup()

		rows = agent_rows()
		self.assertEqual(len(rows), 1, rows)
		self.assertEqual({k: rows[0][k] for k in RIGHT_FIELDS}, GRANT)
		self.assertEqual(
			perm_snapshot_excluding_agent(), others_before, "other Custom DocPerm rows are unchanged"
		)

	def test_setup_reconciles_duplicate_agent_rows(self) -> None:
		others_before = perm_snapshot_excluding_agent()
		exact = {"parent": APPOINTMENT, "parenttype": "DocType", "parentfield": "permissions", "role": AGENT}
		# A second row with the exact Agent key (a duplicate from an earlier run), with a wrong right set.
		frappe.get_doc(
			{"doctype": "Custom DocPerm", **exact, "permlevel": 0, "if_owner": 0, **{**GRANT, "write": 1}}
		).insert(ignore_permissions=True)
		# A non-exact Agent row (if_owner = 1, which could grant write on the owner's rows): the setup deletes it.
		owner_row = frappe.get_doc(
			{"doctype": "Custom DocPerm", **exact, "permlevel": 0, "if_owner": 1, **GRANT}
		).insert(ignore_permissions=True)
		self.addCleanup(frappe.db.delete, "Custom DocPerm", {"name": owner_row.name})
		self.assertEqual(len(agent_rows()), 3)

		booking_setup.ensure_agent_appointment_read()

		rows = agent_rows()
		self.assertEqual(len(rows), 1, rows)
		self.assertEqual(rows[0]["permlevel"], 0)
		self.assertEqual(rows[0]["if_owner"], 0)
		self.assertEqual({k: rows[0][k] for k in RIGHT_FIELDS}, GRANT)
		self.assertFalse(
			frappe.db.exists("Custom DocPerm", owner_row.name), "the if_owner Agent row is deleted"
		)
		self.assertEqual(perm_snapshot_excluding_agent(), others_before, "other roles' rows are unchanged")
