"""BOOK-03 chunk 3, review round 4: every side record of a booking, and who can read it (docs/12 "Side
records of a booking").

* **G2 matrix.** One complete booking (book -> reschedule -> cancel through the published tools) is run
  between two table checksums of the whole site database; the set of DocTypes whose tables changed must equal
  :data:`SIDE_RECORDS`, so a booking that starts producing a new record type fails here until the new type
  is reviewed and documented. Every DocType in that set is then read as an AI principal (receptionist with
  no session, with an unverified session, with ANOTHER customer's verified session and with the booking
  customer's own session, and the trusted runtime) over the standard native routes; no response may carry
  anything of the booking (customer, e-mail, appointment, calendar event, assignment, communication names).
* **G1.** ``Communication`` (``Event.after_insert`` makes one with the subject ``Appointment with <customer>``)
  is part of that matrix; ``Event Participants`` (the customer's e-mail) too.
* **G3.** The Desk notification counters call the native ``get_events`` directly in Python
  (``frappe.core.notifications.get_todays_events``), past the whitelisted-method override. Over HTTP the
  request gate (``boundary.decline_non_app_request``) now answers 403 to both AI roles before those handlers
  run; the counter's own AI-blindness (``desk_guard``) is proved in process.

``ACC_SIDE_TABLE=1`` prints the DocType x identity table (and the discovered changed set).
"""

from __future__ import annotations

import json
import os
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

import frappe
from frappe.desk.doctype.notification_settings.notification_settings import create_notification_settings
from frappe.utils import add_to_date, now_datetime

from ai_call_center import desk_guard
from ai_call_center.tests.support import http, unique
from ai_call_center.tests.test_book03_3_tools import BookingToolsTestCase, slot_id
from ai_call_center.tests.test_book03_capacity import POOL
from ai_call_center.tests.test_sec02b_session import header
from ai_call_center.tests.test_sec02e_verification import SEED_CUSTOMER

OTHER_CUSTOMER = "Demo Clinic - Patient B"  # seed/04_customer.json
ACCEPT = {"Accept": "application/json"}

# Every table a complete booking changes, and how an AI principal is kept from the customer data in it
# (mirrored in docs/12 "Side records of a booking and how each is protected").
SIDE_RECORDS: dict[str, str] = {
	"Appointment": "has_permission hook denies every AI principal (booking_guard)",
	"Event": "AI-blind hooks (has_permission + permission_query_conditions) and get_events wrapper",
	"Event Participants": "AI-blind hooks (child of Event; carries the customer's e-mail)",
	"ToDo": "AI-blind hooks (assignment of the Appointment)",
	"Communication": "AI-blind hooks (Event.after_insert makes one with the customer in the subject)",
	"Communication Link": "AI-blind hooks (child of Communication; names the Event)",
	"Comment": "no role grants AI principals read (assignment comment)",
	"Notification Log": "readable only by its for_user; not readable natively by AI principals",
	"AI Event Delivery": (
		"AI-protected (boundary.PROTECTED_DOCTYPES; System Manager-only DocPerm): written by events.record_event "
		"on the AI Operation on_update mirror (AUTO-02); stores the Appointment name (as AI Operation.target_name "
		"does) and a payload with the HMAC'd entity id and the operation kind, no contact e-mail or phone"
	),
	"Series": "naming counters (no customer data; not a DocType)",
}
CHILD_PARENT = {
	"Event Participants": {"parent": "Event"},
	"Communication Link": {"parent": "Communication"},
}
CONTROLLED = ("Appointment", "Event", "Event Participants", "ToDo", "Communication", "Communication Link")
STAFF = "staff (control)"
# Routes on which staff must read every customer-bearing DocType (the control that shows the probe can see a
# record); ``search_link`` is excluded (a DocType need not be link-searchable by the probe's text) and the
# child tables need only one readable route (they are read through their parent).
CONTROL_ROUTES = frozenset(
	{
		"REST list",
		"get_list",
		"get_count",
		"reportview.get",
		"v2 list",
		"REST get",
		"client.get",
		"v2 get",
		"get_value",
		"getdoc",
	}
)
# Read by the matrix although a booking leaves them unchanged (a future change must not expose them).
ALSO_PROBED = ("Version", "Activity Log", "DocShare")
# The AI audit/journal tables the tools themselves write (their own protection is SEC-02/FND-02).
OWN_TABLES = frozenset(
	{
		"AI Action Log",
		"AI Operation",
		"AI Operation Event",
		"AI Session",
		"AI Verification Challenge",
		"AI Confirmation",
		"AI Settings",
	}
)
# Site bookkeeping that changes with any request (no booking data).
NOISE = frozenset({"User", "Sessions", "Scheduled Job Log", "Route History", "Access Log"})


def j(value: Any) -> str:
	return json.dumps(value)


def table_checksums() -> dict[str, int]:
	frappe.db.rollback()
	tables = frappe.db.sql(
		"SELECT table_name FROM information_schema.tables WHERE table_schema = DATABASE() "
		"AND table_type = 'BASE TABLE'",
		pluck=True,
	)
	out: dict[str, int] = {}
	for start in range(0, len(tables), 80):
		chunk = tables[start : start + 80]
		for table, checksum in frappe.db.sql("CHECKSUM TABLE " + ",".join(f"`{t}`" for t in chunk)):
			out[table.split(".", 1)[1]] = checksum or 0
	return out


def doctype_of(table: str) -> str:
	return table[3:] if table.startswith("tab") else table


class SideRecordCase(BookingToolsTestCase):
	def other_customer_session(self) -> dict[str, str]:
		email = f"{unique('beta')}@example.test"
		doc = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": "BOOK03",
				"last_name": unique("beta"),
				"email_ids": [{"email_id": email, "is_primary": 1}],
				"links": [{"link_doctype": "Customer", "link_name": OTHER_CUSTOMER}],
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.addCleanup(self.remove_contact, doc.name)
		_session_id, anonymous = self.session()
		challenge = self.challenge(anonymous, email)
		response = self.complete(challenge, self.code_for(challenge))
		self.assertEqual(response.status, 200, response.body)
		return header(response.message["data"]["session_token"])

	def full_booking(self, session: dict[str, str]) -> dict[str, Any]:
		"""book -> reschedule -> cancel, each through the published tool; returns the booking's identifiers."""
		start, later = next(self.slots), next(self.slots)
		booked = self.book_ok(session, start)
		appointment_id = booked["appointment_id"]
		token = self.confirmed(
			session,
			action="reschedule",
			slot_id=slot_id(later),
			appointment_id=appointment_id,
			expected_version=booked["version"],
		)
		moved = self.call(
			"reschedule",
			session,
			{
				"appointment_id": appointment_id,
				"new_slot_id": slot_id(later),
				"expected_version": booked["version"],
				"confirmation_token": token,
			},
		)
		self.assertEqual(moved.status, 200, moved.body)
		version = moved.message["data"]["version"]
		token = self.confirmed(
			session, action="cancel", appointment_id=appointment_id, expected_version=version, reason="x"
		)
		cancelled = self.call(
			"cancel",
			session,
			{
				"appointment_id": appointment_id,
				"expected_version": version,
				"confirmation_token": token,
				"reason": "x",
			},
		)
		self.assertEqual(cancelled.status, 200, cancelled.body)
		return {"appointment": appointment_id, "event": self.appointment(appointment_id).calendar_event}


class TestBookingSideRecords(SideRecordCase):
	def silence_assignment_email(self) -> None:
		"""The pool agent's assignment Notification Log is still produced (``enabled`` stays on), but its
		synchronous e-mail attempt would fail with ``OutgoingEmailError`` and write an ``Error Log`` row inside
		the checksum window (the no-outbound backstop refuses the queue row). Turn that one e-mail off for the
		pool agent and restore it afterwards (R6-4)."""
		agent = POOL[0]
		frappe.db.rollback()
		created = not frappe.db.exists("Notification Settings", agent)
		if created:
			create_notification_settings(agent)
		original = frappe.db.get_value("Notification Settings", agent, "enable_email_notifications")

		def restore() -> None:
			frappe.db.rollback()
			if created:
				frappe.delete_doc("Notification Settings", agent, force=True, ignore_permissions=True)
			else:
				frappe.db.set_value("Notification Settings", agent, "enable_email_notifications", original)
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.set_value("Notification Settings", agent, "enable_email_notifications", 0)
		frappe.db.commit()

	def test_a_booking_changes_exactly_the_documented_side_records_and_no_ai_principal_reads_them(
		self,
	) -> None:
		session = self.verified_session()
		other = self.other_customer_session()
		unverified = self.session()[1]
		contact_email = self.email
		self.silence_assignment_email()
		before = table_checksums()
		booking = self.full_booking(session)
		frappe.db.commit()
		after = table_checksums()
		changed = {doctype_of(t) for t in after if after[t] != before.get(t)}
		changed -= OWN_TABLES | NOISE
		if os.environ.get("ACC_SIDE_TABLE"):
			print("\nSIDE-CHANGED", sorted(changed))
		self.assertEqual(changed, set(SIDE_RECORDS), "a booking changed a record type that is not documented")

		names = {
			dt: frappe.get_all(dt, fields=["name"], order_by="modified desc", limit=5, pluck="name")
			for dt in (*SIDE_RECORDS, *ALSO_PROBED)
			if dt != "Series"
		}
		todos = frappe.get_all(
			"ToDo",
			filters={"reference_type": "Appointment", "reference_name": booking["appointment"]},
			pluck="name",
		)
		communications = frappe.get_all(
			"Communication",
			filters={"reference_doctype": "Event", "reference_name": booking["event"]},
			pluck="name",
		)
		self.assertTrue(todos and communications, "the booking created a ToDo and a Communication")
		markers = [
			SEED_CUSTOMER,
			contact_email,
			booking["appointment"],
			booking["event"],
			*todos,
			*communications,
		]
		self.staff = self.residue.user("book03-matrix-staff", ["Sales User", "System Manager"])
		identities = {
			"receptionist/no-session": {**self.ai.auth},
			"receptionist/unverified": {**self.ai.auth, **unverified},
			"receptionist/other-customer": {**self.ai.auth, **other},
			"receptionist/own-verified": {**self.ai.auth, **session},
			"runtime/no-session": {**self.runtime.auth},
			"staff (control)": {**self.staff.auth},
		}
		table: list[tuple[str, str, str]] = []
		leaks: list[str] = []
		errors: list[str] = []
		control: dict[tuple[str, str], bool] = {}
		for doctype in sorted(d for d in (*SIDE_RECORDS, *ALSO_PROBED) if d != "Series"):
			path = quote(doctype)
			parent = CHILD_PARENT.get(doctype, {})
			routes: list[tuple[str, str, str, dict[str, Any]]] = [
				("REST list", "GET", f"/api/resource/{path}", {"fields": j(["*"]), "limit_page_length": 500}),
				(
					"get_list",
					"GET",
					"/api/method/frappe.client.get_list",
					{"doctype": doctype, "fields": j(["*"]), "limit_page_length": 500},
				),
				("get_count", "GET", "/api/method/frappe.client.get_count", {"doctype": doctype}),
				(
					"reportview.get",
					"GET",
					"/api/method/frappe.desk.reportview.get",
					{"doctype": doctype, "fields": j(["*"]), "limit_page_length": 500},
				),
				(
					"search_link",
					"GET",
					"/api/method/frappe.desk.search.search_link",
					{"doctype": doctype, "txt": "Appointment"},
				),
				("v2 list", "GET", f"/api/v2/document/{path}", {}),
			]
			# a child row is not fetchable by its own name; its parent DocType is probed instead
			for name in () if doctype in CHILD_PARENT else names.get(doctype, [])[:3]:
				routes += [
					("REST get", "GET", f"/api/resource/{path}/{quote(name)}", {}),
					(
						"client.get",
						"GET",
						"/api/method/frappe.client.get",
						{"doctype": doctype, "name": name},
					),
					("v2 get", "GET", f"/api/v2/document/{path}/{quote(name)}", {}),
					(
						"get_value",
						"GET",
						"/api/method/frappe.client.get_value",
						{
							"doctype": doctype,
							"filters": j({"name": name}),
							"fieldname": j(["name", "creation"]),
						},
					),
					(
						"getdoc",
						"GET",
						"/api/method/frappe.desk.form.load.getdoc",
						{"doctype": doctype, "name": name},
					),
				]
			if doctype in CHILD_PARENT:
				# ``reportview.get`` answers 500 for a child DocType for every caller, staff included (Frappe
				# lists child rows only through their parent); not a guard behaviour, so it is not probed.
				routes = [r for r in routes if r[0] != "reportview.get"]
			for who, headers in identities.items():
				readable = False
				for label, method, url, query in routes:
					query = {**query, **(parent if "parent" not in query and label != "get_count" else {})}
					response = http(
						method,
						url,
						headers={**ACCEPT, **headers, **self.residue.correlation("side")},
						query=query,
					)
					text = frappe.as_json(response.body)
					asked = json.dumps([url, query])
					if response.status >= 500:  # a crash is not "not readable"
						errors.append(f"{who}: {doctype} {label} -> {response.status}")
					if who != STAFF:
						hit = [
							m for m in markers if m in text and not (response.status >= 400 and m in asked)
						]
						if hit:
							leaks.append(f"{who}: {doctype} {label} -> {response.status} {hit}")
					body = response.body if isinstance(response.body, dict) else {}
					rows = body.get("data", body.get("message", body.get("docs")))
					this = response.status < 400 and (
						(isinstance(rows, list) and rows)
						or (isinstance(rows, dict) and (rows.get("values") or rows.get("name")))
						or (isinstance(rows, int) and rows > 0)
					)
					if this:
						readable = True
					if who == STAFF:  # OR across the probed names of one route
						control[(doctype, label)] = control.get((doctype, label), False) or bool(this)
				table.append((doctype, who, "readable" if readable else "blind"))
		search = http(
			"GET",
			"/api/method/frappe.utils.global_search.search",
			headers={**ACCEPT, **self.ai.auth, **unverified},
			query={"text": "Appointment", "start": 0, "limit": 20},
		)
		self.assertLess(search.status, 500, search.body)
		for m in markers:
			self.assertNotIn(m, frappe.as_json(search.body), "global search")
		if os.environ.get("ACC_SIDE_TABLE"):
			for doctype, who, state in table:
				print(f"SIDE-TABLE {doctype} | {who} | {state}")
		self.assertEqual(errors, [], "a probe that crashes proves nothing about readability")
		self.assertEqual(leaks, [], "AI principals must not read a booking's side records")
		# Positive control: staff read each customer-bearing DocType on every probe route (so each probe can
		# see a readable record), except the routes that do not apply to the DocType.
		missing = sorted(
			(doctype, label)
			for (doctype, label), ok in control.items()
			if not ok and doctype in CONTROLLED and doctype not in CHILD_PARENT and label in CONTROL_ROUTES
		)
		missing += [  # a route that never ran for a customer-bearing DocType proves nothing either
			(doctype, label)
			for doctype in CONTROLLED
			if doctype not in CHILD_PARENT
			for label in CONTROL_ROUTES
			if (doctype, label) not in control
		]
		missing += [
			(doctype, "any route")
			for doctype in CHILD_PARENT
			if not any(ok for (dt, _label), ok in control.items() if dt == doctype)
		]
		self.assertEqual(missing, [], "a probe route that cannot detect a readable record")
		blind = ("Appointment", "Event", "Event Participants", "ToDo", "Communication")
		self.assertEqual(
			[row for row in table if row[0] in blind and row[1] != STAFF and row[2] != "blind"],
			[],
			"the booking's customer-bearing records are blind to every AI identity",
		)

	def test_staff_keep_the_event_and_the_communication(self) -> None:
		booking = self.full_booking(self.verified_session())
		staff = self.residue.user("book03-staff", ["Sales User", "System Manager"])
		got = http("GET", f"/api/resource/Event/{booking['event']}", headers={**ACCEPT, **staff.auth})
		self.assertEqual(got.status, 200, got.body)
		listed = http(
			"GET",
			"/api/resource/Communication",
			headers={**ACCEPT, **staff.auth},
			query={
				"fields": j(["name", "subject"]),
				"filters": j(
					[["reference_doctype", "=", "Event"], ["reference_name", "=", booking["event"]]]
				),
			},
		)
		self.assertEqual(listed.status, 200, listed.body)
		self.assertTrue(listed.body["data"], "staff read the booking's Communication")
		doc = got.body["data"]
		self.assertTrue(doc["event_participants"], "staff read the participant rows with the Event")

	def test_a_booking_after_the_guard_still_creates_and_moves_the_native_records(self) -> None:
		booking = self.full_booking(self.verified_session())
		event = frappe.get_doc("Event", booking["event"])
		self.assertEqual(event.status, "Closed")
		self.assertTrue(event.event_participants)
		self.assertTrue(
			frappe.db.exists("Communication", {"reference_doctype": "Event", "reference_name": event.name})
		)


class TestNotificationsPath(SideRecordCase):
	"""G3: ``frappe.desk.notifications.get_notifications`` counts today's events by calling the native
	``get_events`` in Python (``frappe.core.notifications.get_todays_events``), which a name-based
	``override_whitelisted_methods`` entry does not intercept.

	Over HTTP an AI role holder never reaches those handlers: the request gate
	(``boundary.decline_non_app_request``) answers 403 first. The counter's own AI-blindness
	(``desk_guard.get_todays_events``) is therefore proved in process, by
	:meth:`test_the_python_level_counter_is_closed_for_ai_role_holders_and_open_for_staff`, which is the only
	remaining test that an AI principal cannot see booking notification counts at the Python level (a job or
	a console running as the AI user does not pass the gate)."""

	def setUp(self) -> None:
		super().setUp()
		frappe.db.rollback()
		frappe.set_user("Administrator")
		doc = frappe.get_doc(
			{
				"doctype": "Event",
				"subject": unique("today"),
				"event_type": "Public",
				"starts_on": add_to_date(now_datetime().replace(hour=12, minute=0, second=0), days=0),
				"send_reminder": 0,
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.today_event = doc.name
		self.addCleanup(self.drop_event)

	def drop_event(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		frappe.delete_doc("Event", self.today_event, force=True, ignore_permissions=True)
		frappe.db.commit()

	def counts(self, auth: dict[str, str], route: str) -> dict[str, Any]:
		# The notification counters answer only on a site whose setup wizard is complete (the test site's is
		# not; every real site's is). Only the staff control reaches the handler.
		with patch.object(frappe, "is_setup_complete", return_value=True):
			response = http(
				"GET", f"/api/method/frappe.desk.notifications.{route}", headers={**ACCEPT, **auth}
			)
		self.assertEqual(response.status, 200, response.body)
		return response.body["message"]["open_count_doctype"]

	def test_ai_role_holders_are_refused_the_notification_counters_and_staff_still_count(self) -> None:
		staff = self.residue.user("book03-staff", ["Sales User"])
		self.assertGreaterEqual(
			self.counts(staff.auth, "get_notifications").get("Event", 0), 1, "control: staff count today"
		)
		for label, auth in (("receptionist", self.ai.auth), ("runtime", self.runtime.auth)):
			for route in ("get_notifications", "get_notification_info"):
				with self.subTest(identity=label, route=route):
					# No ``is_setup_complete`` patch: the gate refuses before any handler (or that check) runs.
					response = http(
						"GET", f"/api/method/frappe.desk.notifications.{route}", headers={**ACCEPT, **auth}
					)
					self.assertEqual(response.status, 403, response.body)
					self.assertIsInstance(response.body, dict, response.body)
					self.assertEqual(response.body.get("exc_type"), "PermissionError", response.body)
					text = frappe.as_json(response.body)
					self.assertNotIn("open_count_doctype", text)
					for doctype in ("Event", "ToDo", "Communication"):
						self.assertNotIn(doctype, text)

	def test_the_python_level_counter_is_closed_for_ai_role_holders_and_open_for_staff(self) -> None:
		"""Over HTTP the gate already declines both AI roles, so this is the only remaining proof that
		``desk_guard.get_todays_events`` itself is AI-blind (a caller that does not pass the gate, such as a job
		or a console running as the AI user, still gets no count)."""
		staff = self.residue.user("book03-staff2", ["Sales User"])
		try:
			frappe.set_user(self.ai.user)
			self.assertEqual(desk_guard.get_todays_events(), 0)
			self.assertEqual(desk_guard.get_todays_events(as_list=True), [])
			frappe.set_user(staff.user)
			self.assertGreaterEqual(desk_guard.get_todays_events(), 1)
		finally:
			frappe.set_user("Administrator")

	def test_open_count_and_digest_readers_are_refused(self) -> None:
		booking = self.full_booking(self.verified_session())
		for path, query in (
			(
				"/api/method/frappe.desk.notifications.get_open_count",
				{"doctype": "Appointment", "name": booking["appointment"]},
			),
			(
				"/api/method/frappe.desk.notifications.get_open_count",
				{"doctype": "Event", "name": booking["event"]},
			),
			(
				"/api/method/erpnext.setup.doctype.email_digest.email_digest.get_digest_msg",
				{"name": "Daily Reminders"},
			),
		):
			for label, auth in (("receptionist", self.ai.auth), ("runtime", self.runtime.auth)):
				with self.subTest(path=path, identity=label):
					response = http("GET", path, headers={**ACCEPT, **auth}, query=query)
					self.assertGreaterEqual(response.status, 400, response.body)
					text = frappe.as_json(response.body)
					self.assertNotIn("Appointment with", text)
					self.assertNotIn(SEED_CUSTOMER, text)

	def test_the_notification_override_is_registered_after_the_native_one(self) -> None:
		# frappe merges every app's notification_config in installed-app order; ours must come last.
		hooks = frappe.get_hooks("notification_config")
		self.assertEqual(hooks[-1], "ai_call_center.desk_guard.get_notification_config", hooks)
