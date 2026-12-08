"""US-E1 / E2E-12, E2E-40 (owner decision 2026-12-08, Council option B): the Helpdesk ``Agent`` role reads Appointments.

``booking_setup.ensure_agent_appointment_read`` adds exactly one Custom DocPerm row on ``Appointment`` for ``Agent``
(permlevel 0, read and report, every other right 0). The grant is business-wide: an Agent reads every booking, not only
the bookings of the ticket's customer (documented limitation; per-customer scoping is post-MVP).

The booking-blind hooks (``booking_guard.is_booking_blind``) are unchanged and still refuse AI role holders and Nod-only
principals. Frappe evaluates a ``has_permission`` hook after the role grants, so the hook is a veto over them: an AI role
holder who also holds ``Agent`` is refused, and the list condition returns no row to them. A Nod-only principal holds no
``Agent`` role, so no grant applies and the role table refuses it.

Real booking through the published tool first (``BookingToolsTestCase.book_ok``), so the Appointment is a real one.
"""

from __future__ import annotations

from typing import Any

import frappe

from ai_call_center import boundary, booking_setup
from ai_call_center.nod_access import MANAGER_ROLE, SUPERVISOR_ROLE
from ai_call_center.tests.test_book03_3_tools import BookingToolsTestCase

APPOINTMENT = "Appointment"
AGENT = "Agent"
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
		booked = self.book_ok(self.verified_session(), next(self.slots))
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

	def test_ai_role_holder_with_agent_is_still_refused(self) -> None:
		self.as_user(self.ai_with_agent.user)
		self.assertFalse(frappe.has_permission(APPOINTMENT, "read", doc=self.name, user=self.ai_with_agent.user))
		self.assertEqual(frappe.get_list(APPOINTMENT, filters={"name": self.name}, pluck="name"), [])

	def test_nod_only_principals_are_still_refused(self) -> None:
		for principal in (self.supervisor, self.manager):
			with self.subTest(user=principal.user):
				self.as_user(principal.user)
				self.assertFalse(frappe.has_permission(APPOINTMENT, "read", doc=self.name, user=principal.user))
				self.assertEqual(frappe.get_list(APPOINTMENT, filters={"name": self.name}, pluck="name"), [])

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
		self.assertEqual(perm_snapshot_excluding_agent(), others_before, "other Custom DocPerm rows are unchanged")
