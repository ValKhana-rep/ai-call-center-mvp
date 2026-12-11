"""US-E1 / E2E-12, E2E-40 (owner decision 2026-12-08, Council option B): the Helpdesk ``Agent`` role reads Appointments.

``booking_setup.ensure_agent_appointment_read`` adds exactly one Custom DocPerm row on ``Appointment`` for ``Agent``
(permlevel 0, read and report, every other right 0). The grant is business-wide: an Agent reads every booking, not only
the bookings of the ticket's customer (documented limitation; per-customer scoping is post-MVP).

The booking-blind hooks (``booking_guard.is_booking_blind``) are unchanged and still refuse AI role holders and Nod-only
principals. Frappe evaluates a ``has_permission`` hook before the role grants (``frappe/permissions.py:239``, the grants
at ``:244``), so the hook is a veto over them: an AI role holder who also holds ``Agent`` is refused, and the list
condition returns no row to them. A Nod-only principal holds no ``Agent`` role, so no grant applies and the role table
refuses it. A Nod-only principal who also holds ``Sales User`` is still refused (``is_nod_only_principal``).

A user holding ``Agent`` without a write (or print) right on a booking may not assign it or comment on it
(``booking_guard.refuse_agent_appointment_activity`` on ``ToDo`` and ``Comment``, on insert, update and delete), may not
change or remove an assignment or comment on it, and may not print it. The right is checked per document: an Agent who
is also an Employee keeps write and print on the bookings it owns (Employee's rights are ``if_owner``), and loses them on
the others. Printing is refused by ``booking_guard.appointment_before_print`` (Frappe's print check accepts ``read`` OR
``print``) and, before the legacy WeasyPrint renderers run, by the whitelisted print wrappers in ``desk_guard``
(``before_print`` does not fire on those paths). Booking staff keep all of these.

Real booking through the published tool first (``BookingToolsTestCase.book_ok``), so the Appointment is a real one.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest import mock

import frappe
from frappe.core.doctype.communication import email as communication_email
from frappe.desk.form import assign_to, document_follow
from frappe.desk.form import utils as form_utils
from frappe.utils import print_format

from ai_call_center import booking_guard, booking_setup, boundary, desk_guard, nod_access
from ai_call_center.nod_access import MANAGER_ROLE, SUPERVISOR_ROLE
from ai_call_center.tests.kb_tkt2_support import TicketResidue
from ai_call_center.tests.test_book03_3_tools import BookingToolsTestCase

APPOINTMENT = "Appointment"
AGENT = "Agent"
EMPLOYEE = "Employee"
SALES = "Sales User"
GRANT = booking_setup.AGENT_APPOINTMENT_RIGHTS
RIGHT_FIELDS = list(GRANT)
PRINT_REASON = "agent_read_only_appointment_print"
EMAIL_REASON = "agent_read_only_appointment_email"
FOLLOW_REASON = "agent_read_only_appointment_follow"
ACTIVITY_REASON = "agent_read_only_appointment"
DELETE_REASON = "agent_read_only_appointment_delete"
# The assignment e-mail is not under test here; BookingToolsTestCase.tearDown requires the Email Queue to be unchanged.
NOTIFY = "frappe.desk.form.assign_to.notify_assignment"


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


@contextmanager
def native_stand_in() -> Iterator[list[tuple[Callable[..., Any], dict[str, Any]]]]:
	"""Stands in for the natives behind ``desk_guard``'s wrappers and yields the calls made to them. The wrappers reach
	their native with ``frappe.call(original, **kwargs)``, but Frappe's permission check runs the controller
	``has_permission`` hooks with ``frappe.call`` too, so only a call to a guarded native is intercepted (recorded and
	answered ``"NATIVE"``); every other call runs for real."""
	natives = [frappe.get_attr(path) for path in desk_guard.GUARDED]
	real_call = frappe.call
	calls: list[tuple[Callable[..., Any], dict[str, Any]]] = []

	def call(fn: Any, *args: Any, **kwargs: Any) -> Any:
		if fn in natives:
			calls.append((fn, kwargs))
			return "NATIVE"
		return real_call(fn, *args, **kwargs)

	with mock.patch("frappe.call", call):
		yield calls


def unbuilt_assets() -> Any:
	"""The test bench builds no assets, so ``frappe.utils.get_assets_json`` returns ``None`` and the ``printview`` page
	template fails on its first ``include_style``. An empty manifest keeps the unbundled paths; the permission checks,
	``before_print`` and the print format still run for real."""
	return mock.patch("frappe.utils.get_assets_json", return_value={})


class TestAgentAppointmentRead(BookingToolsTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.addCleanup(frappe.set_user, "Administrator")
		self.agent = self.residue.user("e1-agent", [AGENT])
		self.ai_with_agent = self.residue.user(
			"e1-aiagent", [AGENT, boundary.AI_RECEPTIONIST], ai_with_desk_role=True
		)
		self.agent_employee = self.residue.user("e1-agemp", [AGENT])  # Agent plus owner-scoped staff rights
		self.grant_employee_role(self.agent_employee.user)
		self.supervisor = self.residue.user("e1-sup", [SUPERVISOR_ROLE])  # Nod-only
		self.manager = self.residue.user("e1-mgr", [MANAGER_ROLE])  # Nod-only
		self.sales = self.residue.user("e1-sales", [SALES])  # staff, writes Appointment natively
		booked = self.book_ok(self.verified_session(), next(self.slots))
		# book_ok commits through HTTP, on another DB connection: drop this connection's snapshot before reading it.
		frappe.db.rollback()
		self.name = booked["appointment_id"]
		self.assertTrue(frappe.db.exists(APPOINTMENT, self.name))

	def grant_employee_role(self, user: str) -> None:
		"""ERPNext's ``User`` validate hook drops ``Employee`` from a user with no linked Employee record, so the role row
		is written directly; deleting the user removes it."""
		frappe.get_doc(
			{
				"doctype": "Has Role",
				"parent": user,
				"parenttype": "User",
				"parentfield": "roles",
				"role": EMPLOYEE,
			}
		).db_insert()
		frappe.db.commit()
		frappe.clear_cache(user=user)
		self.assertLessEqual({AGENT, EMPLOYEE}, set(frappe.get_roles(user)))

	@staticmethod
	def as_user(user: str) -> None:
		frappe.set_user(user)

	def refusal(self, call: Callable[[], Any]) -> str:
		"""Runs ``call``, which must raise ``PermissionError``, and returns the reason booking_guard recorded for it."""
		frappe.local.ai_protected_denial = None  # one denial row per request: start clean
		with self.assertRaises(frappe.PermissionError):
			call()
		denial = getattr(frappe.local, "ai_protected_denial", None) or {}
		self.assertEqual(denial.get("doctype"), APPOINTMENT)
		return str(denial.get("reason"))

	def staff_comment(self, content: str) -> str:
		"""A booking-staff comment on the Appointment, written as the Sales User."""
		self.as_user(self.sales.user)
		form_utils.add_comment(APPOINTMENT, self.name, content, self.sales.user, "E1 Sales")
		comment = frappe.db.get_value(
			"Comment",
			{"reference_doctype": APPOINTMENT, "reference_name": self.name, "content": content},
			"name",
		)
		self.assertTrue(comment, "the staff comment exists")
		return comment

	def staff_assign(self, assignee: str, description: str) -> None:
		self.as_user(self.sales.user)
		with mock.patch(NOTIFY):
			assign_to.add(
				{
					"assign_to": [assignee],
					"doctype": APPOINTMENT,
					"name": self.name,
					"description": description,
				}
			)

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

	def test_agent_cannot_assign_or_comment(self) -> None:
		self.as_user(self.agent.user)
		self.assertTrue(booking_guard.agent_lacks_appointment_right(self.name, "write", self.agent.user))

		todos = frappe.db.count("ToDo", {"reference_type": APPOINTMENT, "reference_name": self.name})
		reason = self.refusal(
			lambda: assign_to.add(
				{
					"assign_to": [self.sales.user],
					"doctype": APPOINTMENT,
					"name": self.name,
					"description": "E1 assignment",
				}
			)
		)
		self.assertEqual(reason, ACTIVITY_REASON)
		self.assertEqual(
			frappe.db.count("ToDo", {"reference_type": APPOINTMENT, "reference_name": self.name}),
			todos,
			"a refused assignment must create no ToDo",
		)

		comments = frappe.db.count("Comment", {"reference_doctype": APPOINTMENT, "reference_name": self.name})
		reason = self.refusal(
			lambda: form_utils.add_comment(APPOINTMENT, self.name, "E1 comment", self.agent.user, "E1 Agent")
		)
		self.assertEqual(reason, ACTIVITY_REASON)
		self.assertEqual(
			frappe.db.count("Comment", {"reference_doctype": APPOINTMENT, "reference_name": self.name}),
			comments,
			"a refused comment must create no Comment",
		)

	def test_agent_cannot_insert_an_assignment_todo_directly(self) -> None:
		# The ToDo validate hook is the single write path guard: a ToDo inserted with ignore_permissions is refused too.
		self.as_user(self.agent.user)
		reason = self.refusal(
			lambda: frappe.get_doc(
				{
					"doctype": "ToDo",
					"allocated_to": self.sales.user,
					"reference_type": APPOINTMENT,
					"reference_name": self.name,
					"description": "E1 direct",
					"status": "Open",
				}
			).insert(ignore_permissions=True)
		)
		self.assertEqual(reason, ACTIVITY_REASON)

	def test_agent_cannot_print_appointment_as_html_or_pdf(self) -> None:
		# Frappe's print check accepts read OR print, so the Agent (read only) passes it; the before_print guard refuses
		# both the HTML print view and the PDF before any content is rendered.
		self.as_user(self.agent.user)
		self.assertTrue(frappe.has_permission(APPOINTMENT, "read", doc=self.name, user=self.agent.user))
		self.assertEqual(self.refusal(lambda: frappe.get_print(APPOINTMENT, self.name)), PRINT_REASON)
		self.assertEqual(
			self.refusal(lambda: print_format.download_pdf(APPOINTMENT, self.name)), PRINT_REASON
		)

	def test_agent_cannot_e_mail_the_booking_through_the_native_gate(self) -> None:
		# No share: the native e-mail check is refused by the Agent-only predicate before ``communication.email.make``.
		self.as_user(self.agent.user)
		with native_stand_in() as calls:
			reason = self.refusal(lambda: desk_guard.communication_email_make(**self.email_kwargs()))
		self.assertEqual(calls, [])
		self.assertEqual(reason, EMAIL_REASON)

	def test_agent_with_a_read_share_cannot_print_or_e_mail_the_booking(self) -> None:
		# A read DocShare: Frappe's share fallback grants print and email (permissions.py ``false_if_not_shared``), so
		# the native checks pass on the share alone. The Agent-only predicate ignores the share and refuses both.
		frappe.set_user("Administrator")
		frappe.share.add(APPOINTMENT, self.name, self.agent.user, read=1)
		self.as_user(self.agent.user)
		self.assertTrue(frappe.has_permission(APPOINTMENT, "print", doc=self.name, user=self.agent.user))
		self.assertTrue(frappe.has_permission(APPOINTMENT, "email", doc=self.name, user=self.agent.user))
		self.assertTrue(booking_guard.agent_lacks_appointment_right(self.name, "print", self.agent.user))
		self.assertTrue(booking_guard.agent_lacks_appointment_right(self.name, "email", self.agent.user))

		self.assertEqual(self.refusal(lambda: frappe.get_print(APPOINTMENT, self.name)), PRINT_REASON)
		self.assertEqual(
			self.refusal(lambda: frappe.get_doc(APPOINTMENT, self.name).check_permission("print")),
			PRINT_REASON,
		)
		self.assertEqual(
			self.refusal(lambda: frappe.get_doc(APPOINTMENT, self.name).check_permission("email")),
			EMAIL_REASON,
		)
		with native_stand_in() as calls:
			reason = self.refusal(lambda: desk_guard.communication_email_make(**self.email_kwargs()))
		self.assertEqual(calls, [])
		self.assertEqual(reason, EMAIL_REASON)

	def email_kwargs(self) -> dict[str, Any]:
		return {
			"doctype": APPOINTMENT,
			"name": self.name,
			"content": "E1 e-mail",
			"subject": "E1",
			"sent_or_received": "Sent",
			"send_email": 1,
		}

	def test_booking_staff_e_mail_wrapper_reaches_the_native(self) -> None:
		# Positive control: the native is a stand-in, so nothing is sent (tearDown checks the Email Queue is unchanged).
		self.as_user(self.sales.user)
		kwargs = self.email_kwargs()
		with native_stand_in() as calls:
			self.assertEqual(desk_guard.communication_email_make(**kwargs), "NATIVE")
		self.assertEqual(calls, [(communication_email.make, kwargs)])

	def test_agent_e_mail_of_a_ticket_reaches_the_native(self) -> None:
		tickets = TicketResidue(self.residue)
		self.addCleanup(tickets.cleanup)
		kwargs = {**self.email_kwargs(), "doctype": "HD Ticket", "name": tickets.ticket()}
		self.as_user(self.agent.user)
		with native_stand_in() as calls:
			self.assertEqual(desk_guard.communication_email_make(**kwargs), "NATIVE")
		self.assertEqual(calls, [(communication_email.make, kwargs)])

	def enable_follow(self, user: str, **settings: int) -> None:
		"""Turns Document Follow on for ``user`` (Frappe follows nothing otherwise); its follows are removed after."""
		frappe.set_user("Administrator")
		frappe.db.set_value("User", user, {"document_follow_notify": 1, **settings})
		frappe.clear_document_cache("User", user)
		self.addCleanup(frappe.db.delete, "Document Follow", {"user": user})

	def follows(self, user: str, doctype: str = APPOINTMENT) -> int:
		return frappe.db.count("Document Follow", {"user": user, "ref_doctype": doctype})

	def stored_follow(self, user: str) -> str:
		"""A follow row written past every hook, as one that existed before the guard."""
		doc = frappe.new_doc("Document Follow")
		doc.update({"ref_doctype": APPOINTMENT, "ref_docname": self.name, "user": user})
		doc.set_new_name()
		doc.db_insert()
		return doc.name

	def test_agent_cannot_follow_the_booking_explicitly(self) -> None:
		self.enable_follow(self.agent.user)
		self.as_user(self.agent.user)
		target = {"doctype": APPOINTMENT, "doc_name": self.name}
		for call in (
			lambda: desk_guard.follow_document(**target),
			lambda: desk_guard.update_follow(**target, following="true"),
		):
			with native_stand_in() as calls:
				self.assertEqual(self.refusal(call), FOLLOW_REASON)
			self.assertEqual(calls, [])
		self.assertEqual(self.follows(self.agent.user), 0)
		# Unfollowing is never refused.
		self.assertFalse(desk_guard.update_follow(**target, following="false"))

	def test_agent_follow_row_is_dropped_on_every_other_creation_path(self) -> None:
		# The native function (the Python path auto-follow uses) does not raise, and no row remains.
		self.enable_follow(self.agent.user)
		self.as_user(self.agent.user)
		document_follow.follow_document(APPOINTMENT, self.name)
		self.assertEqual(self.follows(self.agent.user), 0)

	def test_staff_assigning_to_an_auto_following_agent_succeeds_without_a_follow(self) -> None:
		self.enable_follow(self.agent.user, follow_assigned_documents=1)
		self.staff_assign(self.agent.user, "E1 auto follow")
		self.assertTrue(
			frappe.db.exists(
				"ToDo",
				{"reference_type": APPOINTMENT, "reference_name": self.name, "allocated_to": self.agent.user},
			)
		)
		self.assertEqual(self.follows(self.agent.user), 0)

	def test_booking_staff_can_follow_the_booking(self) -> None:
		self.enable_follow(self.sales.user)
		self.as_user(self.sales.user)
		desk_guard.follow_document(doctype=APPOINTMENT, doc_name=self.name)
		self.assertEqual(self.follows(self.sales.user), 1)

	def test_agent_can_follow_a_ticket(self) -> None:
		tickets = TicketResidue(self.residue)
		self.addCleanup(tickets.cleanup)
		ticket = tickets.ticket()
		self.enable_follow(self.agent.user)
		self.as_user(self.agent.user)
		desk_guard.follow_document(doctype="HD Ticket", doc_name=ticket)
		self.assertEqual(self.follows(self.agent.user, "HD Ticket"), 1)

	def test_digest_job_and_setup_remove_existing_agent_follows_only(self) -> None:
		self.enable_follow(self.agent.user)
		self.enable_follow(self.sales.user)
		self.stored_follow(self.sales.user)
		digest = booking_guard.FOLLOW_DIGEST_JOBS[0]
		self.assertIn("ai_call_center.booking_guard.before_follow_digest_job", frappe.get_hooks("before_job"))
		for run in (
			lambda: booking_guard.before_follow_digest_job(kwargs={"job_type": digest}),
			booking_guard.remove_agent_appointment_follows,
		):
			self.stored_follow(self.agent.user)
			run()
			self.assertEqual(self.follows(self.agent.user), 0)
			self.assertEqual(self.follows(self.sales.user), 1, "a staff follow is kept")
		self.assertEqual(document_follow.get_document_followed_by_user(self.agent.user), [])
		# Any other job leaves the rows alone.
		self.stored_follow(self.agent.user)
		booking_guard.before_follow_digest_job(kwargs={"job_type": "frappe.sessions.clear_expired_sessions"})
		self.assertEqual(self.follows(self.agent.user), 1)

	def test_follow_digest_job_names_exist(self) -> None:
		for job in booking_guard.FOLLOW_DIGEST_JOBS:
			self.assertTrue(callable(frappe.get_attr(job)), job)

	def test_legacy_print_entry_points_refuse_agent_before_the_native_runs(self) -> None:
		# The legacy WeasyPrint branches never fire before_print, so each whitelisted print wrapper refuses the Agent
		# itself. A refused entry point must not reach its native (:func:`native_stand_in`).
		self.as_user(self.agent.user)
		for guard, kwargs in self.print_cases().items():
			with self.subTest(entry=guard):
				fn = getattr(desk_guard, guard)
				with native_stand_in() as calls:
					reason = self.refusal(lambda: fn(**kwargs))
				self.assertEqual(calls, [])
				self.assertEqual(reason, PRINT_REASON)

	def test_legacy_print_entry_points_reach_the_native_for_booking_staff(self) -> None:
		# Positive control: a Sales User (write and print on Appointment) reaches the native of every wrapped entry point.
		self.as_user(self.sales.user)
		for guard, kwargs in self.print_cases().items():
			with self.subTest(entry=guard):
				natives = [
					path for path, wrapper in desk_guard.GUARDED.items() if wrapper.endswith(f".{guard}")
				]
				self.assertEqual(len(natives), 1, natives)
				with native_stand_in() as calls:
					self.assertEqual(getattr(desk_guard, guard)(**kwargs), "NATIVE")
				self.assertEqual(calls, [(frappe.get_attr(natives[0]), kwargs)])

	def test_print_entry_points_are_registered_for_the_wrappers(self) -> None:
		for native, guard in desk_guard.GUARDED.items():
			with self.subTest(native=native):
				self.assertEqual(frappe.override_whitelisted_method(native), guard)

	def print_cases(self) -> dict[str, dict[str, Any]]:
		"""One Appointment print call per wrapped entry point (keyword arguments, as Frappe's handler passes them)."""
		name = self.name
		return {
			"get_html_and_style": {"doc": APPOINTMENT, "name": name},
			"get_rendered_raw_commands": {"doc": APPOINTMENT, "name": name},
			"print_download_pdf": {"doctype": APPOINTMENT, "name": name},
			"print_download_multi_pdf": {"doctype": APPOINTMENT, "name": json.dumps([name])},
			"print_download_multi_pdf_async": {"doctype": APPOINTMENT, "name": json.dumps([name])},
			"print_by_server": {"doctype": APPOINTMENT, "name": name, "printer_setting": "E1"},
			"generator_download_pdf": {"doctype": APPOINTMENT, "name": name, "print_format": "E1"},
			"render_builder_preview": {"print_format": "{}", "doctype": APPOINTMENT, "name": name},
			"download_builder_preview_pdf": {"print_format": "{}", "doctype": APPOINTMENT, "name": name},
			"weasyprint_download_pdf": {"doctype": APPOINTMENT, "name": name, "print_format": "E1"},
			"legacy_download_pdf": {"doctype": APPOINTMENT, "name": name, "print_format": "E1"},
		}

	def test_legacy_print_entry_point_refuses_a_json_document_argument(self) -> None:
		# The document may come as a JSON string (``doc``) with its name inside, not as a doctype and a name.
		self.as_user(self.agent.user)
		payload = json.dumps({"doctype": APPOINTMENT, "name": self.name})
		with native_stand_in() as calls:
			reason = self.refusal(lambda: desk_guard.get_html_and_style(doc=payload))
		self.assertEqual(calls, [])
		self.assertEqual(reason, PRINT_REASON)

	def test_booking_staff_can_print_appointment(self) -> None:
		# Positive control for the print guard: a Sales User (write on Appointment) still renders the booking.
		self.as_user(self.sales.user)
		self.assertFalse(booking_guard.agent_lacks_appointment_right(self.name, "print", self.sales.user))
		with unbuilt_assets():
			html = frappe.get_print(APPOINTMENT, self.name)
		self.assertIn(self.name, html, "booking staff can render the print view")

	def test_booking_staff_print_wrapper_reaches_the_real_native(self) -> None:
		# Unmocked: a Sales User through a whitelisted print wrapper renders the booking with the standard format, so the
		# wrapper's delegation to ``printview.get_html_and_style`` is proven end to end, not only with a stand-in.
		self.as_user(self.sales.user)
		result = desk_guard.get_html_and_style(doc=APPOINTMENT, name=self.name)
		self.assertTrue(result.get("html"), "the wrapper returns the native's rendered html")

	def test_agent_cannot_change_or_remove_an_appointment_assignment_or_comment(self) -> None:
		# Staff assign the booking to an Agent-only user. That assignee may not clear the reference, close, or delete the
		# assignment ToDo, nor delete the staff comment on the booking. Each refusal leaves the stored row unchanged.
		self.staff_assign(self.agent.user, "E1 assignment")
		todo = frappe.db.get_value(
			"ToDo",
			{"reference_type": APPOINTMENT, "reference_name": self.name, "allocated_to": self.agent.user},
			"name",
		)
		self.assertTrue(todo, "the assignment ToDo exists")
		comment = self.staff_comment("E1 staff note")
		fields = ["reference_type", "reference_name", "status"]
		todo_before = frappe.db.get_value("ToDo", todo, fields, as_dict=True)

		self.as_user(self.agent.user)
		# Update that clears the reference (the stored reference is Appointment; the incoming one is empty).
		doc = frappe.get_doc("ToDo", todo)
		doc.reference_name = None
		self.assertEqual(self.refusal(lambda: doc.save(ignore_permissions=True)), ACTIVITY_REASON)
		# Close the assignment.
		doc = frappe.get_doc("ToDo", todo)
		doc.status = "Closed"
		self.assertEqual(self.refusal(lambda: doc.save(ignore_permissions=True)), ACTIVITY_REASON)
		# Delete the assignment.
		self.assertEqual(
			self.refusal(lambda: frappe.delete_doc("ToDo", todo, ignore_permissions=True)), DELETE_REASON
		)
		# Delete the staff comment on the booking.
		self.assertEqual(
			self.refusal(lambda: frappe.delete_doc("Comment", comment, ignore_permissions=True)),
			DELETE_REASON,
		)

		self.assertEqual(frappe.db.get_value("ToDo", todo, fields, as_dict=True), todo_before)
		self.assertTrue(frappe.db.exists("Comment", comment), "a refused comment delete keeps the comment")

	def test_agent_cannot_edit_an_appointment_comment_through_update_comment(self) -> None:
		# The edit path of the Desk (frappe.desk.form.utils.update_comment) saves with ignore_permissions; the Comment
		# validate hook refuses it. The Agent is made the comment's owner, the only one update_comment lets edit it.
		comment = self.staff_comment("E1 original note")
		frappe.db.set_value("Comment", comment, "owner", self.agent.user)
		before = frappe.db.get_value("Comment", comment, "content")
		self.as_user(self.agent.user)
		self.assertEqual(
			self.refusal(lambda: form_utils.update_comment(comment, "E1 edited")), ACTIVITY_REASON
		)
		self.assertEqual(frappe.db.get_value("Comment", comment, "content"), before)

	def test_agent_comment_on_other_doctype_is_allowed(self) -> None:
		# The comment guard is scoped to Appointment: an Agent-only user still comments on a ticket.
		tickets = TicketResidue(self.residue)
		self.addCleanup(tickets.cleanup)
		ticket = tickets.ticket()
		self.as_user(self.agent.user)
		before = frappe.db.count("Comment", {"reference_doctype": "HD Ticket", "reference_name": ticket})
		form_utils.add_comment("HD Ticket", ticket, "E1 agent note", self.agent.user, "E1 Agent")
		self.assertEqual(
			frappe.db.count("Comment", {"reference_doctype": "HD Ticket", "reference_name": ticket}),
			before + 1,
			"an Agent-only user comments on an HD Ticket",
		)

	def test_staff_user_can_still_assign_and_comment(self) -> None:
		# The guard targets Agent-only users. A Sales User keeps the native assign and comment rights on the same booking.
		self.as_user(self.sales.user)
		self.assertFalse(booking_guard.agent_lacks_appointment_right(self.name, "write", self.sales.user))
		self.assertTrue(frappe.has_permission(APPOINTMENT, "read", doc=self.name, user=self.sales.user))
		todos = frappe.db.count("ToDo", {"reference_type": APPOINTMENT, "reference_name": self.name})
		self.staff_assign(self.sales.user, "E1 staff assignment")
		self.assertEqual(
			frappe.db.count("ToDo", {"reference_type": APPOINTMENT, "reference_name": self.name}),
			todos + 1,
			"a Sales User assigns the booking",
		)
		comments = frappe.db.count("Comment", {"reference_doctype": APPOINTMENT, "reference_name": self.name})
		form_utils.add_comment(APPOINTMENT, self.name, "E1 staff comment", self.sales.user, "E1 Sales")
		self.assertEqual(
			frappe.db.count("Comment", {"reference_doctype": APPOINTMENT, "reference_name": self.name}),
			comments + 1,
			"a Sales User comments on the booking",
		)

	def test_agent_and_employee_keep_print_comment_and_assign_on_an_owned_booking(self) -> None:
		# Mixed role: Employee's write and print are if_owner, so the owner keeps them on the booking it owns.
		original_owner = frappe.db.get_value(APPOINTMENT, self.name, "owner")
		self.addCleanup(frappe.db.set_value, APPOINTMENT, self.name, "owner", original_owner)
		frappe.db.set_value(APPOINTMENT, self.name, "owner", self.agent_employee.user)
		user = self.agent_employee.user
		self.as_user(user)
		self.assertTrue(frappe.has_permission(APPOINTMENT, "print", doc=self.name, user=user))
		self.assertFalse(booking_guard.agent_lacks_appointment_right(self.name, "print", user))
		self.assertFalse(booking_guard.agent_lacks_appointment_right(self.name, "write", user))
		# The controller check (GuardedAppointment.check_permission) passes for the owner too.
		frappe.get_doc(APPOINTMENT, self.name).check_permission("print")

		with unbuilt_assets():
			html = frappe.get_print(APPOINTMENT, self.name)
		self.assertIn(self.name, html, "the owner prints the booking")
		comments = frappe.db.count("Comment", {"reference_doctype": APPOINTMENT, "reference_name": self.name})
		form_utils.add_comment(APPOINTMENT, self.name, "E1 owner note", user, "E1 Owner")
		self.assertEqual(
			frappe.db.count("Comment", {"reference_doctype": APPOINTMENT, "reference_name": self.name}),
			comments + 1,
			"the owner comments on the booking",
		)
		todos = frappe.db.count("ToDo", {"reference_type": APPOINTMENT, "reference_name": self.name})
		with mock.patch(NOTIFY):
			assign_to.add(
				{
					"assign_to": [self.sales.user],
					"doctype": APPOINTMENT,
					"name": self.name,
					"description": "E1 owner assignment",
				}
			)
		self.assertEqual(
			frappe.db.count("ToDo", {"reference_type": APPOINTMENT, "reference_name": self.name}),
			todos + 1,
			"the owner assigns the booking",
		)

	def test_agent_and_employee_are_refused_on_a_booking_it_does_not_own(self) -> None:
		original_owner = frappe.db.get_value(APPOINTMENT, self.name, "owner")
		self.addCleanup(frappe.db.set_value, APPOINTMENT, self.name, "owner", original_owner)
		frappe.db.set_value(APPOINTMENT, self.name, "owner", self.sales.user)
		user = self.agent_employee.user
		self.as_user(user)
		self.assertTrue(booking_guard.agent_lacks_appointment_right(self.name, "print", user))
		self.assertTrue(booking_guard.agent_lacks_appointment_right(self.name, "write", user))
		self.assertTrue(frappe.has_permission(APPOINTMENT, "read", doc=self.name, user=user))

		self.assertEqual(self.refusal(lambda: frappe.get_print(APPOINTMENT, self.name)), PRINT_REASON)
		self.assertEqual(
			self.refusal(
				lambda: form_utils.add_comment(APPOINTMENT, self.name, "E1 not owner", user, "E1 Owner")
			),
			ACTIVITY_REASON,
		)
		todos = frappe.db.count("ToDo", {"reference_type": APPOINTMENT, "reference_name": self.name})
		self.assertEqual(
			self.refusal(
				lambda: assign_to.add(
					{
						"assign_to": [self.sales.user],
						"doctype": APPOINTMENT,
						"name": self.name,
						"description": "E1 not owner",
					}
				)
			),
			ACTIVITY_REASON,
		)
		self.assertEqual(
			frappe.db.count("ToDo", {"reference_type": APPOINTMENT, "reference_name": self.name}),
			todos,
			"a refused assignment on a booking the user does not own creates no ToDo",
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
