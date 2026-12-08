"""F-EVT (council 2026-12-07, option A): Nod-only principals are booking-blind.

A Nod-only principal holds a Nod record role (``AI Team Supervisor`` or ``AI Operations Manager``) and no role that
reads the protected HD Ticket level (``nod_access.is_nod_only_principal``). Such a Desk user could read, change and
create the Public calendar ``Event`` of a booking (subject: the customer's name), its participant row (the customer's
e-mail), the assignment ``ToDo``, the ``Communication``, the ``Appointment`` and their DocShares. ``booking_guard.is_booking_blind``
(AI role holders and Nod-only principals) now closes those records, the ``get_events`` wrapper and the Desk counters
for them, and refuses new DocShares of them. Staff keep their access, and so do dual-role users.

Review round 1 (PR #6) additions: a Nod-only principal that also holds ``Sales User`` (the pre-split seeded ``clinic.manager``
combination; the seed now gives ``clinic.manager`` ``Sales User`` only) is refused the Appointment on every list path (S1); an AI Automation principal is refused the calendar
in process (O1); shares that already exist are purged at install/migrate and when a role change makes a user
booking-blind (S2); the seeded assignment pool holds no booking-blind user (S3).

Every probe is real HTTP through Frappe's WSGI application with API-key auth, after one real booking made through the
published booking tool (``BookingToolsTestCase.book_ok``). A response may never carry the customer's name or e-mail
(``SEED_CUSTOMER``, the booking's contact e-mail, the Event subject); a successful response may not carry any booking
record name either. Refused writes leave the data unchanged. The same probes, run as a calendar user (Sales User only),
must return 200 and show the record, so a malformed probe cannot pass as a refusal.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import frappe
from frappe.core.doctype.user.user import generate_keys
from frappe.desk.doctype.notification_settings.notification_settings import create_notification_settings
from frappe.utils import add_to_date, get_datetime, now_datetime

from ai_call_center import booking_guard, boundary, desk_guard, nod_access, seeding
from ai_call_center.nod_access import MANAGER_ROLE, SUPERVISOR_ROLE
from ai_call_center.tests.support import Principal, http
from ai_call_center.tests.test_book03_3_tools import BookingToolsTestCase
from ai_call_center.tests.test_sec02e_verification import SEED_CUSTOMER

ACCEPT = {"Accept": "application/json"}
SHARE = "/api/method/frappe.share.add"
GET_EVENTS = "/api/method/frappe.desk.doctype.event.event.get_events"
NOTIFICATION_INFO = "/api/method/frappe.desk.notifications.get_notification_info"
# (label, method, path, kwargs, shows, counts): ``shows`` are tokens a calendar user's response must contain;
# ``counts`` marks a count probe (``message`` is the count, 0 for a booking-blind principal).
Probe = tuple[str, str, str, dict[str, Any], list[str], bool]


def j(value: Any) -> str:
	return json.dumps(value)


class BookingBlindCase(BookingToolsTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.supervisor = self.residue.user("fevt-sup", [SUPERVISOR_ROLE])  # Nod-only
		self.manager = self.nod_manager()  # Nod-only, with a stale HD Agent record
		self.dual = self.residue.user("fevt-nodsales", [MANAGER_ROLE, "Sales User"])  # Nod-only (S1)
		self.sup_agent = self.residue.user("fevt-supagent", [SUPERVISOR_ROLE, "Agent"])
		self.mgr_sysmgr = self.residue.user("fevt-mgrsys", [MANAGER_ROLE, "System Manager"])
		self.agent_mgr = self.residue.user("fevt-agentmgr", ["Agent Manager"])
		self.calendar = self.residue.user("fevt-cal", ["Sales User"])  # plain Desk calendar user (staff control)
		self.staff = self.residue.user("fevt-staff", ["Sales User", "System Manager"])
		self.automation = self.residue.user("fevt-n8n", ["AI Automation"])  # O1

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

	def today_public_event(self) -> str:
		"""A Public calendar Event starting now. The Desk counter counts it for a calendar user, so a zero count for a
		booking-blind principal is a real suppression of a counted row, not an empty site (F-EVT, G3)."""
		doc = frappe.get_doc(
			{
				"doctype": "Event",
				"subject": f"fevt-today-{frappe.generate_hash(length=8)}",
				"event_type": "Public",
				"starts_on": now_datetime(),
				"send_reminder": 0,
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.addCleanup(self.drop_today_event, doc.name)
		return doc.name

	@staticmethod
	def drop_shares(name: str) -> None:
		frappe.db.rollback()
		frappe.db.delete("DocShare", {"share_name": name})
		frappe.db.commit()

	@staticmethod
	def drop_today_event(name: str) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		frappe.delete_doc("Event", name, force=True, ignore_permissions=True)
		frappe.db.commit()

	@staticmethod
	def insert_share(doctype: str, name: str, *, user: str | None = None, everyone: int = 0) -> None:
		"""A share as a legacy row has it: inserted with ``db_insert``, which skips ``validate`` (the refusal hook), so
		the row exists before the cleanup or the role change under test."""
		frappe.get_doc(
			{
				"doctype": "DocShare",
				"name": frappe.generate_hash(length=10),
				"user": user,
				"everyone": everyone,
				"share_doctype": doctype,
				"share_name": name,
				"read": 1,
				"notify_by_email": 0,
			}
		).db_insert()
		frappe.db.commit()

	def secrets(self, b: dict[str, Any]) -> list[str]:
		"""Never allowed in any response, refused or not."""
		return sorted({s for s in (SEED_CUSTOMER, self.email, b["subject"], b["customer"]) if s})

	def readable(self, b: dict[str, Any]) -> list[str]:
		"""Only allowed in a refused response (a successful one with any of them is a read of the record)."""
		return [b["event"], b["appointment"], b["todo"], *b["communications"]]

	def requested_names(self, b: dict[str, Any], path: str, kwargs: dict[str, Any]) -> list[str]:
		"""The record names the probe itself put in its request (path, query or body)."""
		request = path + json.dumps(kwargs, default=str)
		return [name for name in self.readable(b) if name and name in request]

	@staticmethod
	def without_echo(text: str, names: list[str]) -> str:
		"""Caller-echo rationale: a refusal may repeat the document name the caller asked for (Frappe's
		``_error_message`` says "... on Appointment <name> ..."), and that name is the caller's own input, not a
		disclosure. Only those exact names are removed; the customer name anywhere else, or in any other message,
		still fails the secret scan. A successful read of a record still fails the ``readable`` check on the full text."""
		for name in names:
			for form in {name, json.dumps(name)[1:-1]}:
				text = text.replace(form, "")
		return text

	def probes(self, b: dict[str, Any]) -> list[Probe]:
		fields = j(["*"])
		event, appointment, communication = b["event"], b["appointment"], b["communications"][0]
		rows = {"fields": fields, "limit_page_length": 500}
		return [
			("REST get Event", "GET", f"/api/resource/Event/{event}", {}, [event], False),
			("REST list Event", "GET", "/api/resource/Event", {"query": rows}, [event], False),
			("v2 get Event", "GET", f"/api/v2/document/Event/{event}", {}, [event], False),
			("v2 list Event", "GET", "/api/v2/document/Event", {}, [], False),
			(
				"client.get Event",
				"GET",
				"/api/method/frappe.client.get",
				{"query": {"doctype": "Event", "name": event}},
				[event],
				False,
			),
			(
				"client.get_list Event",
				"GET",
				"/api/method/frappe.client.get_list",
				{"query": {"doctype": "Event", "fields": fields, "limit_page_length": 500}},
				[event],
				False,
			),
			(
				"client.get_count Event",
				"GET",
				"/api/method/frappe.client.get_count",
				{"query": {"doctype": "Event"}},
				[],
				True,
			),
			(
				"reportview.get Event",
				"GET",
				"/api/method/frappe.desk.reportview.get",
				{"query": {"doctype": "Event", "fields": fields, "limit_page_length": 500}},
				[event],
				False,
			),
			(
				"search_link Event",
				"GET",
				"/api/method/frappe.desk.search.search_link",
				{"query": {"doctype": "Event", "txt": "Appointment"}},
				[],
				False,
			),
			(
				"global_search",
				"GET",
				"/api/method/frappe.utils.global_search.search",
				{"query": {"text": "Appointment with", "start": 0, "limit": 20}},
				[],
				False,
			),
			("get_events", "GET", GET_EVENTS, {"query": {"start": b["day"], "end": b["day"]}}, [event], False),
			("get_notifications", "GET", "/api/method/frappe.desk.notifications.get_notifications", {}, [], False),
			("get_notification_info", "GET", NOTIFICATION_INFO, {}, [], False),
			(
				"child Event Participants",
				"GET",
				"/api/method/frappe.client.get_list",
				{
					"query": {
						"doctype": "Event Participants",
						"parent": "Event",
						"filters": j({"parent": event, "parenttype": "Event"}),
						"fields": fields,
					}
				},
				[event],
				False,
			),
			("REST get Appointment", "GET", f"/api/resource/Appointment/{appointment}", {}, [appointment], False),
			("REST list Appointment", "GET", "/api/resource/Appointment", {"query": rows}, [appointment], False),
			("v2 list Appointment", "GET", "/api/v2/document/Appointment", {}, [], False),
			(
				"client.get_list Appointment",
				"GET",
				"/api/method/frappe.client.get_list",
				{"query": {"doctype": "Appointment", "fields": fields, "limit_page_length": 500}},
				[appointment],
				False,
			),
			(
				"client.get_count Appointment",
				"GET",
				"/api/method/frappe.client.get_count",
				{"query": {"doctype": "Appointment"}},
				[],
				True,
			),
			(
				"reportview.get Appointment",
				"GET",
				"/api/method/frappe.desk.reportview.get",
				{"query": {"doctype": "Appointment", "fields": fields, "limit_page_length": 500}},
				[appointment],
				False,
			),
			("REST list ToDo", "GET", "/api/resource/ToDo", {"query": rows}, [], False),
			("REST list Communication", "GET", "/api/resource/Communication", {"query": rows}, [], False),
			(
				"child Communication Link",
				"GET",
				"/api/method/frappe.client.get_list",
				{
					"query": {
						"doctype": "Communication Link",
						"parent": "Communication",
						"filters": j({"parent": communication, "parenttype": "Communication"}),
						"fields": fields,
					}
				},
				[],
				False,
			),
		]

	def send(self, principal: Principal, method: str, path: str, label: str, **kwargs: Any) -> Any:
		headers = {**ACCEPT, **principal.auth, **self.residue.correlation(label)}
		return http(method, path, headers=headers, **kwargs)


class TestBookingBlindPrincipals(BookingBlindCase):
	def test_booking_blind_is_the_ai_role_holders_and_the_nod_only_principals(self) -> None:
		blind = (self.ai.user, self.runtime.user, self.supervisor.user, self.manager.user, self.dual.user)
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
		self.today_public_event()
		secrets, readable = self.secrets(b), self.readable(b)
		with patch.object(frappe, "is_setup_complete", return_value=True):  # the Desk counters answer only then
			for principal in (self.supervisor, self.manager, self.dual):
				for index, (label, method, path, kwargs, _shows, counts) in enumerate(self.probes(b)):
					with self.subTest(principal=principal.user, probe=label):
						response = self.send(principal, method, path, f"fevt-read-{index}", **kwargs)
						text = frappe.as_json(response.body)
						# 403 is the refusal; 200 must be an empty answer. Any other status is a malformed probe.
						self.assertIn(response.status, (200, 403), (label, response.body))
						scan = self.without_echo(text, self.requested_names(b, path, kwargs))
						for secret in secrets:
							self.assertNotIn(secret, scan, (label, response.status))
						if counts:
							self.assertTrue(
								response.status == 403 or response.body.get("message") == 0,
								(label, response.body),
							)
						elif response.status == 200:
							for name in readable:
								self.assertNotIn(name, text, (label, response.status))
				counters = self.send(principal, "GET", NOTIFICATION_INFO, f"fevt-counter-{principal.user}").body
				self.assertIn("open_count_doctype", counters.get("message", {}), counters)
				self.assertEqual(counters["message"]["open_count_doctype"].get("Event", 0), 0)

	def test_the_calendar_user_sees_every_probed_record_the_same_way(self) -> None:
		"""The positive control of the read matrix: the same probes as a calendar user (Sales User only, not
		booking-blind) return 200 and show the booking, its counts are 1 or more, and the counter counts today's Event."""
		b = self.booking()
		self.today_public_event()
		with patch.object(frappe, "is_setup_complete", return_value=True):
			for index, (label, method, path, kwargs, shows, counts) in enumerate(self.probes(b)):
				with self.subTest(principal=self.calendar.user, probe=label):
					response = self.send(self.calendar, method, path, f"fevt-staff-{index}", **kwargs)
					text = frappe.as_json(response.body)
					self.assertEqual(response.status, 200, (label, response.body))
					for token in shows:
						self.assertIn(token, text, label)
					if counts:
						self.assertGreaterEqual(response.body.get("message", 0), 1, label)
			counters = self.send(self.calendar, "GET", NOTIFICATION_INFO, "fevt-staff-counter").body
			self.assertGreaterEqual(counters["message"]["open_count_doctype"].get("Event", 0), 1, counters)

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
		for principal in (self.supervisor, self.manager, self.dual):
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
		self.insert_share("Event", b["event"], user=self.supervisor.user)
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

	def test_an_ai_automation_principal_gets_no_calendar_count_or_rows_in_process(self) -> None:
		"""O1: ``desk_guard`` refuses every AI role holder, ``AI Automation`` included (the pre-F-EVT behaviour that the
		booking-guard predicate, which covers two AI roles, had dropped). Over HTTP the request gate answers first; this
		is the in-process layer, which a job or console running as the principal reaches."""
		b = self.booking()
		frappe.set_user(self.automation.user)
		try:
			self.assertEqual(desk_guard.get_todays_events(), 0)
			self.assertEqual(desk_guard.get_todays_events(as_list=True), [])
			with self.assertRaises(frappe.PermissionError):
				desk_guard.get_events(start=b["day"], end=b["day"])
		finally:
			frappe.set_user("Administrator")


class TestBlindBookingShares(BookingBlindCase):
	"""S2: shares that exist before the refusal, and shares of users who become booking-blind later."""

	def test_the_install_and_migrate_cleanup_removes_blind_shares_and_keeps_a_staff_share(self) -> None:
		b = self.booking()
		self.addCleanup(self.drop_shares, b["event"])
		self.addCleanup(self.drop_shares, b["appointment"])
		self.insert_share("Event", b["event"], user=self.supervisor.user)  # legacy, direct
		self.insert_share("Event", b["event"], everyone=1)  # legacy, everyone
		self.insert_share("Appointment", b["appointment"], user=self.manager.user)  # legacy, direct
		self.insert_share("Event", b["event"], user=self.calendar.user)  # staff: must survive

		result = booking_guard.remove_blind_booking_shares()

		self.assertGreaterEqual(result["shares_removed"], 3)
		self.assertEqual(frappe.db.count("DocShare", {"share_name": b["event"], "user": self.supervisor.user}), 0)
		self.assertEqual(frappe.db.count("DocShare", {"share_name": b["event"], "everyone": 1}), 0)
		self.assertEqual(
			frappe.db.count("DocShare", {"share_name": b["appointment"], "user": self.manager.user}), 0
		)
		self.assertEqual(frappe.db.count("DocShare", {"share_name": b["event"], "user": self.calendar.user}), 1)
		# idempotent: a second run has nothing left to remove for these rows
		again = booking_guard.remove_blind_booking_shares()
		self.assertEqual(frappe.db.count("DocShare", {"share_name": b["event"], "user": self.calendar.user}), 1)
		self.assertGreaterEqual(again["shares_removed"], 0)

	def test_adding_a_nod_role_to_a_user_purges_its_existing_booking_share(self) -> None:
		b = self.booking()
		self.addCleanup(self.drop_shares, b["event"])
		self.insert_share("Event", b["event"], user=self.calendar.user)
		self.insert_share("Event", b["event"], user=self.staff.user)  # staff: survives the role change

		user = frappe.get_doc("User", self.calendar.user)
		user.append("roles", {"role": SUPERVISOR_ROLE})
		user.save(ignore_permissions=True)
		frappe.db.commit()

		self.assertEqual(frappe.db.count("DocShare", {"share_name": b["event"], "user": self.calendar.user}), 0)
		self.assertEqual(frappe.db.count("DocShare", {"share_name": b["event"], "user": self.staff.user}), 1)

	def test_deleting_the_staff_role_row_makes_a_nod_user_blind_and_purges_its_booking_share(self) -> None:
		"""S2 (round 2): ``Has Role`` on_trash runs before the row is deleted, so the purge is on after_delete. An
		admin deleting the user's last staff (permlevel-9 reader) role row leaves a Nod-only user, who must lose the
		booking shares it held while it was staff; an unaffected staff user keeps its share."""
		b = self.booking()
		self.addCleanup(self.drop_shares, b["event"])
		nod_staff = self.residue.user("fevt-nodstaff", [SUPERVISOR_ROLE, "System Manager"])  # Nod role + staff role
		self.insert_share("Event", b["event"], user=nod_staff.user)  # held while staff
		self.insert_share("Event", b["event"], user=self.staff.user)  # unaffected staff user: must survive
		self.assertFalse(booking_guard.is_booking_blind(nod_staff.user))
		self.assertEqual(frappe.db.count("DocShare", {"share_name": b["event"], "user": nod_staff.user}), 1)

		row = frappe.db.get_value(
			"Has Role",
			{"parenttype": "User", "parent": nod_staff.user, "role": "System Manager"},
			"name",
		)
		self.assertTrue(row, "the staff Has Role row exists")
		frappe.delete_doc("Has Role", row, ignore_permissions=True)  # the admin path under test
		frappe.db.commit()

		self.assertTrue(booking_guard.is_booking_blind(nod_staff.user))
		self.assertEqual(frappe.db.count("DocShare", {"share_name": b["event"], "user": nod_staff.user}), 0)
		self.assertEqual(frappe.db.count("DocShare", {"share_name": b["event"], "user": self.staff.user}), 1)

	def test_moving_a_staff_role_row_makes_its_former_parent_blind_and_purges_its_share(self) -> None:
		"""S2 (moved row): a ``Has Role`` row whose ``parent`` changes is saved, so ``on_update`` re-evaluates the
		former parent. The user left with only a Nod role becomes booking-blind and loses the share it held; a
		staff user sharing the record keeps its share."""
		b = self.booking()
		self.addCleanup(self.drop_shares, b["event"])
		former = self.residue.user("fevt-moveout", [SUPERVISOR_ROLE, "System Manager"])  # Nod role + staff role
		receiver = self.residue.user("fevt-movein", ["Sales User"])
		self.insert_share("Event", b["event"], user=former.user)
		self.insert_share("Event", b["event"], user=self.staff.user)  # staff: survives the move
		self.assertFalse(booking_guard.is_booking_blind(former.user))

		row = frappe.db.get_value(
			"Has Role", {"parenttype": "User", "parent": former.user, "role": "System Manager"}, "name"
		)
		self.assertTrue(row, "the staff Has Role row exists")
		moved = frappe.get_doc("Has Role", row)
		moved.parent = receiver.user
		moved.save(ignore_permissions=True)  # the on_update path under test: the row changes parent
		frappe.db.commit()

		self.assertTrue(booking_guard.is_booking_blind(former.user))
		self.assertEqual(frappe.db.count("DocShare", {"share_name": b["event"], "user": former.user}), 0)
		self.assertEqual(frappe.db.count("DocShare", {"share_name": b["event"], "user": self.staff.user}), 1)

	def test_a_role_change_never_raises_even_when_the_share_purge_fails(self) -> None:
		user = frappe.get_doc("User", self.calendar.user)
		user.append("roles", {"role": SUPERVISOR_ROLE})
		with patch.object(booking_guard, "is_booking_blind", side_effect=RuntimeError("boom")):
			user.save(ignore_permissions=True)  # must not raise: the purge is best-effort, the role change is not
		frappe.db.commit()
		self.assertEqual(
			frappe.db.count("Has Role", {"parenttype": "User", "parent": self.calendar.user, "role": SUPERVISOR_ROLE}),
			1,
		)


class TestBookingCommentAccess(BookingBlindCase):
	"""The assignment ``ToDo`` of a booking writes a core ``Assigned`` Comment on the Appointment (``reference_name`` is
	the Appointment name, which embeds the customer's name). Nothing guards it: Nod-only principals read it only because
	no role they hold reads or shares ``Comment`` (docs/12, F-EVT). The pin below fails when that changes, so the
	documented limitation is reviewed before it is weakened."""

	@staticmethod
	def drop_comments(appointment: str) -> None:
		frappe.db.rollback()
		frappe.db.delete("Comment", {"reference_doctype": "Appointment", "reference_name": appointment})
		frappe.db.commit()

	def test_comment_read_and_share_are_granted_only_to_the_core_roles(self) -> None:
		"""Pin: the effective DocPerm of ``Comment`` (every ``Custom DocPerm`` row when one exists, else the standard
		``DocPerm`` rows) shares only to ``System Manager``, ``Website Manager`` and ``Administrator``, and reads only to
		those or to a role that reads the protected HD Ticket level (``nod_access.protected_level_roles``, the predicate
		behind ``reads_protected_fields``). Such a role makes its holders ticket staff, so they are not booking-blind;
		no Nod role and no AI role reads or shares ``Comment``."""
		core = {"System Manager", "Website Manager", "Administrator"}
		custom = frappe.get_all("Custom DocPerm", filters={"parent": "Comment"}, fields=["role", "read", "share"])
		rows = custom or frappe.get_all("DocPerm", filters={"parent": "Comment"}, fields=["role", "read", "share"])
		reads = {row.role for row in rows if row.read}
		shares = {row.role for row in rows if row.share}
		protected = nod_access.protected_level_roles()
		self.assertIn("System Manager", reads, rows)  # the query found the core rows
		# premise: the Helpdesk staff roles read the protected level, so their holders are not booking-blind
		self.assertTrue({"Agent", "Agent Manager"} <= protected, protected)
		self.assertLessEqual(shares, core, rows)  # share: Agent and Agent Manager hold share 0
		self.assertLessEqual(reads, core | protected, rows)
		self.assertFalse(reads & set(nod_access.NOD_RECORD_ROLES), rows)
		self.assertFalse(reads & set(boundary.AI_ROLES), rows)
		self.assertFalse(shares & (set(nod_access.NOD_RECORD_ROLES) | set(boundary.AI_ROLES)), rows)

	def test_nod_only_principals_read_no_booking_comment(self) -> None:
		b = self.booking()
		appointment = b["appointment"]
		self.addCleanup(self.drop_comments, appointment)
		comments = frappe.get_all(
			"Comment",
			filters={"reference_doctype": "Appointment", "reference_name": appointment, "comment_type": "Assigned"},
			pluck="name",
		)
		self.assertTrue(comments, "the booking's assignment wrote an Assigned Comment on the Appointment")
		comment = comments[0]
		filters = j([["reference_name", "=", appointment]])
		rows = {"filters": filters, "fields": j(["name", "reference_name"]), "limit_page_length": 500}
		# (label, method, path, kwargs, key of the rows in the body; None for a single get, whose body is ``data``)
		probes: list[tuple[str, str, str, dict[str, Any], str | None]] = [
			("REST list Comment", "GET", "/api/resource/Comment", {"query": rows}, "data"),
			(
				"client.get_list Comment",
				"GET",
				"/api/method/frappe.client.get_list",
				{"query": {"doctype": "Comment", **rows}},
				"message",
			),
			("REST get Comment", "GET", f"/api/resource/Comment/{comment}", {}, None),
		]
		secrets = self.secrets(b)
		for principal in (self.supervisor, self.manager, self.dual):
			for index, (label, method, path, kwargs, key) in enumerate(probes):
				with self.subTest(principal=principal.user, probe=label):
					response = self.send(principal, method, path, f"fevt-comment-{index}", **kwargs)
					# Only the names this probe itself sent may be stripped: a list names the Appointment in its filter,
					# the single get names the Comment in its path. The scan below looks for the booking's customer
					# tokens (``secrets``), not for record ids; the strip only keeps a caller-supplied name from
					# counting as a customer-token hit.
					request = path + json.dumps(kwargs, default=str)
					echoed = [name for name in (appointment, comment) if name in request]
					text = self.without_echo(frappe.as_json(response.body), echoed)
					for secret in secrets:
						self.assertNotIn(secret, text, (label, response.status))
					if key is None:
						self.assertEqual(response.status, 403, (label, response.body))
					else:
						# 403 is the refusal; a 200 must be an empty list, never a row
						self.assertIn(response.status, (200, 403), (label, response.body))
						if response.status == 200:
							self.assertEqual(response.body.get(key), [], (label, response.body))
		# positive control: System Manager (core Comment read) sees the same rows, so the probes can fail
		for index, (label, method, path, kwargs, key) in enumerate(probes):
			with self.subTest(principal=self.staff.user, probe=label):
				response = self.send(self.staff, method, path, f"fevt-comment-staff-{index}", **kwargs)
				self.assertEqual(response.status, 200, (label, response.body))
				if key is None:
					self.assertEqual(response.body["data"]["name"], comment, label)
				else:
					self.assertIn(comment, [row["name"] for row in response.body[key]], label)


class TestSeededAssignmentPool(BookingBlindCase):
	def test_the_seeded_agent_pool_holds_no_booking_blind_user(self) -> None:
		"""S3: a booking-blind user in the agent pool would make native assignment write a Notification Log that names
		the booking (readable by the assignee), and the share refusal would abort the booking. docs/12 forbids it."""
		(record,) = json.loads((seeding.SEED_DIR / "03_appointment_booking_settings.json").read_text(encoding="utf-8"))
		seeded = [row["user"] for row in record["agent_list"]]
		self.assertTrue(seeded)
		for user in seeded:
			with self.subTest(user=user):
				self.assertFalse(booking_guard.is_booking_blind(user))
