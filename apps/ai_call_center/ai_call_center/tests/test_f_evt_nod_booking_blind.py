"""F-EVT (council 2026-12-07, option A): Nod-only principals are booking-blind.

A Nod-only principal holds a Nod record role (``AI Team Supervisor`` or ``AI Operations Manager``) and no role that
reads the protected HD Ticket level (``nod_access.is_nod_only_principal``). Such a Desk user could read, change and
create the Public calendar ``Event`` of a booking (subject: the customer's name), its participant row (the customer's
e-mail), the assignment ``ToDo``, the ``Communication`` and their DocShares. ``booking_guard.is_booking_blind`` (AI
role holders and Nod-only principals) now closes those records, the booking Appointment, ``get_events``, the Desk
counters and DocShare creation for them. Staff keep their access, and so do dual-role users.

Every probe is real HTTP through Frappe's WSGI application with API-key auth, after one real booking made through the
published booking tool (``BookingToolsTestCase.book_ok``). A response may never carry the customer's name or e-mail
(``SEED_CUSTOMER``, the booking's contact e-mail, the Event subject); a successful response may not carry any booking
record name either. Refused writes leave the data unchanged.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import frappe
from frappe.core.doctype.user.user import generate_keys
from frappe.desk.doctype.notification_settings.notification_settings import create_notification_settings
from frappe.utils import add_to_date, get_datetime

from ai_call_center import booking_guard, desk_guard
from ai_call_center.nod_access import MANAGER_ROLE, SUPERVISOR_ROLE
from ai_call_center.tests.support import Principal, http
from ai_call_center.tests.test_book03_3_tools import BookingToolsTestCase
from ai_call_center.tests.test_sec02e_verification import SEED_CUSTOMER

ACCEPT = {"Accept": "application/json"}
SHARE = "/api/method/frappe.share.add"
GET_EVENTS = "/api/method/frappe.desk.doctype.event.event.get_events"


def j(value: Any) -> str:
	return json.dumps(value)


class BookingBlindCase(BookingToolsTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.supervisor = self.residue.user("fevt-sup", [SUPERVISOR_ROLE])  # Nod-only
		self.manager = self.nod_manager()  # Nod-only, with a stale HD Agent record
		self.sup_agent = self.residue.user("fevt-supagent", [SUPERVISOR_ROLE, "Agent"])
		self.mgr_sysmgr = self.residue.user("fevt-mgrsys", [MANAGER_ROLE, "System Manager"])
		self.agent_mgr = self.residue.user("fevt-agentmgr", ["Agent Manager"])
		self.calendar = self.residue.user("fevt-cal", ["Sales User"])  # plain Desk calendar user
		self.staff = self.residue.user("fevt-staff", ["Sales User", "System Manager"])

	def nod_manager(self) -> Principal:
		"""An ``AI Operations Manager`` without the ``Agent`` role, with a leftover active ``HD Agent`` record
		(Helpdesk adds ``Agent`` on insert; the role is removed again, as NOD-02b R29 does)."""
		manager = self.residue.user("fevt-mgr", [MANAGER_ROLE])
		frappe.get_doc(
			{"doctype": "HD Agent", "user": manager.user, "agent_name": manager.user, "is_active": 1}
		).insert(ignore_permissions=True)
		self.addCleanup(self.drop_agent, manager.user)
		frappe.get_doc("User", manager.user).remove_roles("Agent")
		frappe.db.commit()
		frappe.db.rollback()  # fresh snapshot: read what the SEC-02d role-change hook committed
		manager.api_secret = generate_keys(manager.user)["api_secret"]
		manager.api_key = frappe.db.get_value("User", manager.user, "api_key")
		frappe.db.commit()
		return manager

	@staticmethod
	def drop_agent(user: str) -> None:
		frappe.db.rollback()
		for name in frappe.get_all("HD Agent", filters={"user": user}, pluck="name"):
			frappe.delete_doc("HD Agent", name, force=True, ignore_permissions=True)
		frappe.db.commit()

	@staticmethod
	def quiet(user: str) -> None:
		"""No assignment e-mail for a fixture user (the no-outbound backstop would refuse it)."""
		create_notification_settings(user)  # idempotent
		frappe.db.set_value("Notification Settings", user, "enable_email_notifications", 0)
		frappe.db.commit()

	def booking(self) -> dict[str, Any]:
		"""A real booking through the published tool, plus an open assignment ``ToDo`` allocated to the Nod-only
		manager (the booking's own ToDo is allocated to the pool agent, never to a Nod principal)."""
		booked = self.book_ok(self.verified_session(), next(self.slots))
		row = self.appointment(booked["appointment_id"])
		self.quiet(self.manager.user)
		todo = frappe.get_doc(
			{
				"doctype": "ToDo",
				"reference_type": "Appointment",
				"reference_name": row.name,
				"allocated_to": self.manager.user,
				"description": "fevt booking todo",
				"status": "Open",
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.addCleanup(self.drop_todo, todo.name)
		event = row.calendar_event
		communications = frappe.get_all(
			"Communication", filters={"reference_doctype": "Event", "reference_name": event}, pluck="name"
		)
		self.assertTrue(communications, "the booking created a Communication")
		return {
			"appointment": row.name,
			"event": event,
			"subject": frappe.db.get_value("Event", event, "subject"),
			"day": get_datetime(row.scheduled_time).date().isoformat(),
			"todo": todo.name,
			"communications": communications,
			"customer": row.customer_name,
			"later": add_to_date(get_datetime(row.scheduled_time), hours=1),
		}

	@staticmethod
	def drop_todo(name: str) -> None:
		frappe.db.rollback()
		frappe.delete_doc("ToDo", name, force=True, ignore_permissions=True)
		frappe.db.commit()

	def secrets(self, b: dict[str, Any]) -> list[str]:
		"""Never allowed in any response, refused or not."""
		return sorted({s for s in (SEED_CUSTOMER, self.email, b["subject"], b["customer"]) if s})

	def readable(self, b: dict[str, Any]) -> list[str]:
		"""Only allowed in a refused response (a successful one with any of them is a read of the record)."""
		return [b["event"], b["appointment"], b["todo"], *b["communications"]]

	def probes(self, b: dict[str, Any]) -> list[tuple[str, str, str, dict[str, Any]]]:
		fields = j(["*"])
		return [
			("REST get Event", "GET", f"/api/resource/Event/{b['event']}", {}),
			("REST list Event", "GET", "/api/resource/Event", {"query": {"fields": fields, "limit_page_length": 500}}),
			("v2 get Event", "GET", f"/api/v2/document/Event/{b['event']}", {}),
			("v2 list Event", "GET", "/api/v2/document/Event", {}),
			("client.get Event", "GET", "/api/method/frappe.client.get", {"query": {"doctype": "Event", "name": b["event"]}}),
			(
				"client.get_list Event",
				"GET",
				"/api/method/frappe.client.get_list",
				{"query": {"doctype": "Event", "fields": fields, "limit_page_length": 500}},
			),
			("client.get_count Event", "GET", "/api/method/frappe.client.get_count", {"query": {"doctype": "Event"}}),
			(
				"reportview.get Event",
				"GET",
				"/api/method/frappe.desk.reportview.get",
				{"query": {"doctype": "Event", "fields": fields, "limit_page_length": 500}},
			),
			(
				"search_link Event",
				"GET",
				"/api/method/frappe.desk.search.search_link",
				{"query": {"doctype": "Event", "txt": "Appointment"}},
			),
			(
				"global_search",
				"GET",
				"/api/method/frappe.utils.global_search.search",
				{"query": {"text": "Appointment with", "start": 0, "limit": 20}},
			),
			("get_events", "GET", GET_EVENTS, {"query": {"start": b["day"], "end": b["day"]}}),
			("get_notifications", "GET", "/api/method/frappe.desk.notifications.get_notifications", {}),
			("get_notification_info", "GET", "/api/method/frappe.desk.notifications.get_notification_info", {}),
			(
				"child Event Participants",
				"GET",
				"/api/method/frappe.client.get_list",
				{"query": {"doctype": "Event Participants", "parent": "Event", "fields": fields}},
			),
			("REST get Appointment", "GET", f"/api/resource/Appointment/{b['appointment']}", {}),
			("REST list Appointment", "GET", "/api/resource/Appointment", {"query": {"fields": fields}}),
			("REST list ToDo", "GET", "/api/resource/ToDo", {"query": {"fields": fields, "limit_page_length": 500}}),
			(
				"REST list Communication",
				"GET",
				"/api/resource/Communication",
				{"query": {"fields": fields, "limit_page_length": 500}},
			),
			(
				"child Communication Link",
				"GET",
				"/api/method/frappe.client.get_list",
				{"query": {"doctype": "Communication Link", "parent": "Communication", "fields": fields}},
			),
		]

	def send(self, principal: Principal, method: str, path: str, label: str, **kwargs: Any) -> Any:
		headers = {**ACCEPT, **principal.auth, **self.residue.correlation(label)}
		return http(method, path, headers=headers, **kwargs)


class TestBookingBlindPrincipals(BookingBlindCase):
	def test_booking_blind_is_the_ai_role_holders_and_the_nod_only_principals(self) -> None:
		blind = (self.ai.user, self.runtime.user, self.supervisor.user, self.manager.user)
		open_to_booking = (
			self.sup_agent.user,
			self.mgr_sysmgr.user,
			self.agent_mgr.user,
			self.calendar.user,
			self.staff.user,
			"Administrator",
		)
		for user in blind:
			with self.subTest(user=user, blind=True):
				self.assertTrue(booking_guard.is_booking_blind(user))
				self.assertEqual(booking_guard.ai_blind_query_conditions(user=user), "1=0")
				self.assertFalse(booking_guard.ai_blind_has_permission(None, "read", user))
				# inside a booking write the guard stands aside, exactly as before (short-circuit semantics)
				with booking_guard.ai_booking_write():
					self.assertTrue(booking_guard.ai_blind_has_permission(None, "read", user))
					self.assertEqual(booking_guard.ai_blind_query_conditions(user=user), "")
		for user in open_to_booking:
			with self.subTest(user=user, blind=False):
				self.assertFalse(booking_guard.is_booking_blind(user))
				self.assertEqual(booking_guard.ai_blind_query_conditions(user=user), "")
				self.assertTrue(booking_guard.ai_blind_has_permission(None, "read", user))

	def test_nod_only_principals_get_no_booking_record_on_any_read_probe(self) -> None:
		b = self.booking()
		secrets, readable = self.secrets(b), self.readable(b)
		with patch.object(frappe, "is_setup_complete", return_value=True):  # the Desk counters answer only then
			for principal in (self.supervisor, self.manager):
				for index, (label, method, path, kwargs) in enumerate(self.probes(b)):
					with self.subTest(principal=principal.user, probe=label):
						response = self.send(principal, method, path, f"fevt-read-{index}", **kwargs)
						text = frappe.as_json(response.body)
						self.assertLess(response.status, 500, (label, response.body))  # a crash proves nothing
						for secret in secrets:
							self.assertNotIn(secret, text, (label, response.status))
						if response.status < 400:
							for name in readable:
								self.assertNotIn(name, text, (label, response.status))
				counters = self.send(
					principal,
					"GET",
					"/api/method/frappe.desk.notifications.get_notification_info",
					"fevt-counter",
				).body
				self.assertEqual(counters.get("message", {}).get("open_count_doctype", {}).get("Event", 0), 0)

	def test_nod_only_principals_cannot_write_the_booking_records(self) -> None:
		b = self.booking()
		event_count = frappe.db.count("Event")
		status = self.appointment(b["appointment"]).status
		new_event = {
			"doctype": "Event",
			"subject": "fevt-new-event",
			"event_type": "Public",
			"starts_on": str(b["later"]),
			"ends_on": str(add_to_date(b["later"], hours=1)),
		}
		writes = (
			("PUT Event", "PUT", f"/api/resource/Event/{b['event']}", {"json_body": {"subject": "fevt-overwrite"}}),
			("POST Event", "POST", "/api/resource/Event", {"json_body": new_event}),
			(
				"PUT Appointment",
				"PUT",
				f"/api/resource/Appointment/{b['appointment']}",
				{"json_body": {"status": "Closed"}},
			),
		)
		for principal in (self.supervisor, self.manager):
			for label, method, path, kwargs in writes:
				with self.subTest(principal=principal.user, write=label):
					response = self.send(principal, method, path, f"fevt-write-{label}", **kwargs)
					self.assertEqual(response.status, 403, (label, response.body))
			frappe.db.rollback()
			self.assertEqual(frappe.db.get_value("Event", b["event"], "subject"), b["subject"])
			self.assertEqual(frappe.db.count("Event"), event_count)
			self.assertEqual(self.appointment(b["appointment"]).status, status)

	def test_a_booking_record_is_not_shared_with_a_booking_blind_principal(self) -> None:
		b = self.booking()
		self.addCleanup(self.drop_shares, b["event"])
		for doctype, name in (("Event", b["event"]), ("Appointment", b["appointment"])):
			for label, target in (
				("nod-only supervisor", {"user": self.supervisor.user}),
				("nod-only manager", {"user": self.manager.user}),
				("everyone", {"everyone": 1}),
			):
				with self.subTest(doctype=doctype, share=label):
					response = self.send(
						self.staff,
						"POST",
						SHARE,
						f"fevt-share-{doctype}-{label}",
						data={"doctype": doctype, "name": name, "read": 1, **target},
					)
					self.assertEqual(response.status, 403, response.body)
					self.assertEqual(response.body.get("exc_type"), "PermissionError", response.body)
			# the Nod-only principal cannot share either (no share right; the share it asks for is refused too)
			with self.subTest(doctype=doctype, share="self"):
				response = self.send(
					self.supervisor,
					"POST",
					SHARE,
					f"fevt-share-self-{doctype}",
					data={"doctype": doctype, "name": name, "read": 1, "user": self.supervisor.user},
				)
				self.assertGreaterEqual(response.status, 400, response.body)
		frappe.db.rollback()
		for doctype, name in (("Event", b["event"]), ("Appointment", b["appointment"])):
			self.assertEqual(frappe.db.count("DocShare", {"share_doctype": doctype, "share_name": name}), 0)
		# positive control: the same staff share succeeds for a plain calendar user, so the refusals above are the
		# guard's and not Frappe's own share check (staff hold the share right on both DocTypes)
		for doctype, name in (("Event", b["event"]), ("Appointment", b["appointment"])):
			with self.subTest(doctype=doctype, share="calendar user"):
				response = self.send(
					self.staff,
					"POST",
					SHARE,
					f"fevt-share-calendar-{doctype}",
					data={"doctype": doctype, "name": name, "read": 1, "user": self.calendar.user},
				)
				self.assertEqual(response.status, 200, response.body)
				frappe.db.rollback()
				self.assertEqual(
					frappe.db.count(
						"DocShare", {"share_doctype": doctype, "share_name": name, "user": self.calendar.user}
					),
					1,
				)

	def test_a_pre_existing_booking_share_can_be_revoked_by_staff(self) -> None:
		b = self.booking()
		self.addCleanup(self.drop_shares, b["event"])
		frappe.db.rollback()
		# A share created before the guard existed: inserted with ``db_insert``, which skips ``validate`` (the hook
		# under test) exactly as a legacy row would, so the row exists and the revocation below starts from it.
		share = frappe.get_doc(
			{
				"doctype": "DocShare",
				"name": frappe.generate_hash(length=10),
				"user": self.supervisor.user,
				"share_doctype": "Event",
				"share_name": b["event"],
				"read": 1,
				"notify_by_email": 0,
			}
		)
		share.db_insert()
		frappe.db.commit()
		self.assertEqual(
			frappe.db.count("DocShare", {"share_doctype": "Event", "share_name": b["event"], "read": 1}), 1
		)
		# Revocation as staff, the way the UI path does it: rights are cleared on a saved DocShare, then the share
		# is deleted. The validate hook must let that through (only granting is refused).
		frappe.set_user(self.staff.user)
		try:
			frappe.share.set_permission("Event", b["event"], self.supervisor.user, "read", 0)
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(frappe.db.count("DocShare", {"share_doctype": "Event", "share_name": b["event"]}), 0)

	@staticmethod
	def drop_shares(name: str) -> None:
		frappe.db.rollback()
		frappe.db.delete("DocShare", {"share_name": name})
		frappe.db.commit()

	def test_staff_calendar_and_dual_role_principals_keep_the_booking_event(self) -> None:
		b = self.booking()
		for principal in (self.calendar, self.staff, self.sup_agent, self.mgr_sysmgr, self.agent_mgr):
			with self.subTest(user=principal.user):
				got = self.send(principal, "GET", f"/api/resource/Event/{b['event']}", "fevt-keep-get")
				self.assertEqual(got.status, 200, got.body)
				listed = self.send(
					principal,
					"GET",
					GET_EVENTS,
					"fevt-keep-cal",
					query={"start": b["day"], "end": b["day"]},
				)
				self.assertEqual(listed.status, 200, listed.body)
				self.assertIn(b["event"], frappe.as_json(listed.body))

	def test_a_nod_only_principal_gets_no_calendar_count_or_rows_in_process(self) -> None:
		b = self.booking()
		frappe.set_user(self.supervisor.user)
		try:
			self.assertEqual(desk_guard.get_todays_events(), 0)
			self.assertEqual(desk_guard.get_todays_events(as_list=True), [])
			with self.assertRaises(frappe.PermissionError):
				desk_guard.get_events(start=b["day"], end=b["day"])
		finally:
			frappe.set_user("Administrator")
