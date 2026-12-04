"""BOOK-03 chunk 3: native ``Appointment`` protection (OC-10, B2) and the no-outbound backstop.

* The AI principal is refused on every native Appointment path - REST v1 resource (read, list, insert,
  update, delete), REST v2 document, ``frappe.client.insert``/``set_value``/``bulk_update``, Desk
  ``savedocs`` and the MCP document tool - with exactly one durable denial row each and no mutation.
  Over HTTP the request gate (``boundary.decline_non_app_request``) now stops AI principals first, with
  a 403 on every one of these paths; the ``booking_guard`` AI coverage is in process
  (``TestNoOutbound.test_email_queue_refused_for_ai_principal_and_booking_writes`` and
  ``TestRuntimeIdentityAppointmentGuards``).
* Staff keep native appointment editing (B2), but the AI fields are refused for everyone, Administrator
  included (403 + one denial row, never silently reset: E-10).
* No ``Email Queue`` row can be written for an AI principal or inside a booking write.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import frappe
from frappe.utils import get_datetime

from ai_call_center import booking_guard, boundary
from ai_call_center.boundary import ProtectedRecordError
from ai_call_center.tests.support import Principal, Response, http, in_new_connection
from ai_call_center.tests.test_book03_3_tools import BookingToolsTestCase
from ai_call_center.tests.test_book03_capacity import appointment


class TestNativeAppointmentGuard(BookingToolsTestCase):
	def native(
		self, auth: Principal | dict[str, str], method: str, path: str, label: str, **kwargs: Any
	) -> tuple[Response, list[Any]]:
		headers = auth.auth if isinstance(auth, Principal) else auth
		correlation = self.residue.correlation(label)
		response = http(method, path, headers={**headers, **correlation}, **kwargs)
		return response, self.residue.audit_by_correlation(correlation["X-Correlation-ID"])

	def enable_mcp(self) -> None:
		previous = frappe.db.get_single_value("System Settings", "enable_mcp")

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_single_value("System Settings", "enable_mcp", previous)
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.set_single_value("System Settings", "enable_mcp", 1)
		frappe.db.commit()

	def test_ai_principal_is_refused_on_every_native_appointment_path(self) -> None:
		session = self.verified_session()
		booked = self.book_ok(session, next(self.slots))
		name = booked["appointment_id"]
		before = self.appointment(name)
		count = frappe.db.count("Appointment")
		new = appointment(next(self.slots), "ai-native")
		desk_doc = {
			**{k: v for k, v in before.items() if v is not None},
			"doctype": "Appointment",
			"status": "Closed",
		}
		self.enable_mcp()
		mcp = {
			"jsonrpc": "2.0",
			"id": 1,
			"method": "tools/call",
			"params": {"name": "create_document", "arguments": {"doctype": "Appointment", "data": new}},
		}
		set_value = {"doctype": "Appointment", "name": name, "fieldname": "status", "value": "Closed"}
		bulk = json.dumps([{"doctype": "Appointment", "docname": name, "status": "Closed"}])
		paths: tuple[tuple[str, str, dict[str, Any]], ...] = (
			("GET", f"/api/resource/Appointment/{name}", {}),
			("GET", "/api/resource/Appointment", {}),
			("POST", "/api/resource/Appointment", {"json_body": new}),
			("PUT", f"/api/resource/Appointment/{name}", {"json_body": {"status": "Closed"}}),
			("DELETE", f"/api/resource/Appointment/{name}", {}),
			("GET", f"/api/v2/document/Appointment/{name}", {}),
			("POST", "/api/method/frappe.client.insert", {"json_body": {"doc": new}}),
			("POST", "/api/method/frappe.client.set_value", {"json_body": set_value}),
			("POST", "/api/method/frappe.client.bulk_update", {"data": {"docs": bulk}}),
			(
				"POST",
				"/api/method/frappe.desk.form.save.savedocs",
				{"data": {"doc": json.dumps(desk_doc, default=str), "action": "Save"}},
			),
			("POST", "/api/v2/mcp", {"json_body": mcp}),
		)
		for index, (method, path, kwargs) in enumerate(paths):
			auth = {**self.ai.auth, "Accept": "application/json"}
			with self.subTest(method=method, path=path):
				response, rows = self.native(auth, method, path, f"native-{index}", **kwargs)
				# The request gate declines every non-app request of an AI role holder with Frappe's own 403
				# before dispatch, so this is deterministic for every path, bulk_update included.
				self.assertEqual(response.status, 403, (path, response.body))
				self.assertEqual(len(rows), 1, (response.status, rows))
				row = rows[0]
				self.assertEqual(
					(row.actor, row.target_doctype, row.outcome), (self.ai.user, "Appointment", "denied")
				)
		after = self.appointment(name)
		self.assertEqual((after.status, after.modified), (before.status, before.modified))
		self.assertEqual(frappe.db.count("Appointment"), count)

	def test_native_write_without_appointment_permission_is_denied_by_the_permission_layer(self) -> None:
		"""OC-10 (BOOK-03): a native Desk/REST write to an Appointment that Frappe's own document-permission
		layer refuses, before any ``validate`` hook, leaves no mutation and exactly one durable denial row.

		The #33 request gate stops every AI role holder before that layer, and the staff/Administrator
		forgery cases above reach ``booking_guard`` validation, so this uses an authenticated user with no
		AI role and no Appointment permission (the role-less ``owner`` principal of
		``test_sec02c_contact_guard``) and a field the validation guard would accept from staff: only the
		permission layer can refuse it."""
		booked = self.book_ok(self.verified_session(), next(self.slots))
		name = booked["appointment_id"]
		user = self.residue.user("book03-noperm", [])
		frappe.db.rollback()
		self.assertFalse(booking_guard.is_ai_role_holder(user.user))
		self.assertFalse(boundary.is_ai_role_holder(user.user))
		self.assertFalse(frappe.has_permission("Appointment", "write", doc=name, user=user.user))
		before = self.appointment(name)
		count = frappe.db.count("Appointment")
		note = "no-permission note"
		cases: tuple[tuple[str, str, dict[str, Any]], ...] = (
			("PUT", f"/api/resource/Appointment/{name}", {"json_body": {"customer_details": note}}),
			(
				"POST",
				"/api/method/frappe.client.set_value",
				{
					"json_body": {
						"doctype": "Appointment",
						"name": name,
						"fieldname": "customer_details",
						"value": note,
					}
				},
			),
		)
		for index, (method, path, kwargs) in enumerate(cases):
			with self.subTest(method=method, path=path):
				correlation = self.residue.correlation(f"noperm-{index}")
				response = http(method, path, headers={**user.auth, **correlation}, **kwargs)
				# Frappe's own refusal: a plain PermissionError, not the gate's or the guard's
				# (``ProtectedRecordError`` would report its own exc_type).
				self.assertEqual(response.status, 403, (path, response.body))
				self.assertEqual(response.body.get("exc_type"), "PermissionError", response.body)
				after = self.appointment(name)
				self.assertEqual(after, before)
				self.assertNotEqual(after.customer_details, note)
				self.assertEqual(frappe.db.count("Appointment"), count)
				# The durable row, read on a separate connection after the failed request rolled back.
				rows = in_new_connection(
					lambda: frappe.get_all(
						"AI Action Log",
						filters={"correlation_id": correlation["X-Correlation-ID"]},
						fields=["*"],
					)
				)
				self.assertEqual(len(rows), 1, rows)
				row = rows[0]
				self.assertEqual(
					(row.actor, row.action, row.target_doctype, row.target_name, row.outcome),
					(user.user, "native_request", "Appointment", name, "denied"),
				)
				self.assertEqual(
					(row.result_code, row.reason), ("permission_denied", "native_permission_layer")
				)
				self.assertEqual(json.loads(row.details or "{}").get("http_status"), 403)

	def test_staff_native_edit_works_and_ai_field_forgery_is_refused_for_everyone(self) -> None:
		session = self.verified_session()
		booked = self.book_ok(session, next(self.slots))
		name = booked["appointment_id"]
		staff = self.residue.user("book03-staff", ["Sales User"])
		admin = self.admin_auth()
		later = next(self.slots)

		# B2: an authorized staff move through REST is native (no AI confirmation); the Event follows.
		response, rows = self.native(
			staff,
			"PUT",
			f"/api/resource/Appointment/{name}",
			"staff-move",
			json_body={"scheduled_time": str(later)},
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(rows, [])
		row = self.appointment(name)
		self.assertEqual(str(row.scheduled_time), str(later))
		self.assertEqual(str(frappe.db.get_value("Event", row.calendar_event, "starts_on")), str(later))
		self.assertEqual(row.ai_operation, booked["operation_id"])

		# The AI fields are refused for staff and Administrator alike (update and insert).
		for principal, label in ((staff, "staff"), (admin, "admin")):
			for field, value in (("ai_operation", "forged-op"), ("ai_cancelled_at", "2026-12-01 10:00:00")):
				with self.subTest(principal=label, field=field):
					response, rows = self.native(
						principal,
						"PUT",
						f"/api/resource/Appointment/{name}",
						f"forge-{label}",
						json_body={field: value},
					)
					self.assertEqual(response.status, 403, response.body)
					self.assertEqual(len(rows), 1, rows)
					self.assertEqual(rows[0].reason, f"protected_field_update:{field}")
					self.assertEqual(rows[0].target_doctype, "Appointment")
		forged = {**appointment(next(self.slots), "forged"), "ai_operation": "forged-op"}
		response, rows = self.native(
			staff, "POST", "/api/resource/Appointment", "forge-insert", json_body=forged
		)
		self.assertEqual(response.status, 403, response.body)
		self.assertEqual([r.reason for r in rows], ["protected_field_insert:ai_operation"])
		after = self.appointment(name)
		self.assertEqual(after.ai_operation, booked["operation_id"])
		self.assertFalse(after.ai_cancelled_at)
		self.assertFalse(frappe.db.exists("Appointment", {"customer_name": forged["customer_name"]}))

		# Staff may still close natively (B2); that is not an AI cancellation (ai_cancelled_at stays empty).
		response, rows = self.native(
			staff, "PUT", f"/api/resource/Appointment/{name}", "staff-close", json_body={"status": "Closed"}
		)
		self.assertEqual(response.status, 200, response.body)
		after = self.appointment(name)
		self.assertEqual((after.status, after.ai_cancelled_at), ("Closed", None))


class TestNoOutbound(BookingToolsTestCase):
	def test_email_queue_refused_for_ai_principal_and_booking_writes(self) -> None:
		def queue() -> Any:
			return frappe.get_doc(
				{"doctype": "Email Queue", "sender": "noreply@example.test", "message": "x"}
			)

		frappe.set_user(self.ai.user)
		try:
			with self.assertRaises(frappe.OutgoingEmailError):
				queue().insert(ignore_permissions=True)
		finally:
			frappe.set_user("Administrator")
			frappe.db.rollback()
		with booking_guard.ai_booking_write(), self.assertRaises(frappe.OutgoingEmailError):
			queue().insert(ignore_permissions=True)
		frappe.db.rollback()
		booking_guard.refuse_outbound_for_ai(queue())  # staff outside a booking write: not refused


class TestCalendarEventExposure(BookingToolsTestCase):
	"""R1: the calendar ``Event`` ERPNext creates for a booking is Public, so Frappe's own rules let any
	logged-in user (an unverified ``AI Receptionist`` principal included) read other customers' names and
	times. AI principals get no native access to any ``Event``; staff keep it."""

	def fetch(self, headers: dict[str, str], method: str, path: str, label: str, **kwargs: Any) -> Response:
		return http(method, path, headers={**headers, **self.residue.correlation(label)}, **kwargs)

	def test_an_ai_principal_cannot_read_a_booking_event_on_any_native_route(self) -> None:
		verified = self.verified_session()
		booked = self.book_ok(verified, next(self.slots))
		row = self.appointment(booked["appointment_id"])
		event = row.calendar_event
		subject = frappe.db.get_value("Event", event, "subject")
		day = get_datetime(row.scheduled_time).date().isoformat()
		_session_id, anonymous = self.session()
		fields = '["name","subject"]'
		routes = (
			("GET", f"/api/resource/Event/{event}", {}),
			("GET", "/api/resource/Event", {"query": {"fields": fields, "limit_page_length": 500}}),
			("GET", f"/api/v2/document/Event/{event}", {}),
			("GET", "/api/v2/document/Event", {"query": {"fields": fields}}),
			("GET", "/api/method/frappe.client.get_list", {"query": {"doctype": "Event", "fields": fields}}),
			("GET", "/api/method/frappe.client.get", {"query": {"doctype": "Event", "name": event}}),
			(
				"GET",
				"/api/method/frappe.desk.doctype.event.event.get_events",
				{"query": {"start": day, "end": day}},
			),
			(
				"GET",
				"/api/method/frappe.desk.reportview.get",
				{"query": {"doctype": "Event", "fields": fields}},
			),
			(
				"GET",
				"/api/resource/ToDo",
				{"query": {"fields": '["name","description"]', "limit_page_length": 500}},
			),
			("GET", "/api/resource/Comment", {"query": {"fields": '["name","content","reference_name"]'}}),
			("GET", "/api/resource/Version", {"query": {"fields": '["name","ref_doctype","docname"]'}}),
			("GET", "/api/resource/DocShare", {"query": {"fields": '["name","share_name"]'}}),
		)
		for label, headers in (("none", {}), ("anonymous", anonymous), ("verified", verified)):
			for index, (method, path, kwargs) in enumerate(routes):
				with self.subTest(session=label, path=path):
					response = self.fetch(
						{**self.ai.auth, **headers}, method, path, f"event-{label}-{index}", **kwargs
					)
					text = frappe.as_json(response.body)
					names_it = event in path or event in json.dumps(kwargs)  # an error echoes the asked name
					if names_it:
						self.assertGreaterEqual(response.status, 400, (path, response.body))
					for secret in (
						subject,
						"Appointment with",
						booked["appointment_id"],
						*(() if names_it else (event,)),
					):
						self.assertNotIn(secret, text, (response.status, path))

	def test_staff_still_see_the_booking_event_and_the_tool_result_is_unchanged(self) -> None:
		verified = self.verified_session()
		booked = self.book_ok(
			verified, next(self.slots)
		)  # asserts the contract keys, calendar_event_id included
		row = self.appointment(booked["appointment_id"])
		event = row.calendar_event
		self.assertEqual(booked["calendar_event_id"], event)
		staff = self.residue.user("book03-staff", ["Sales User"])
		day = get_datetime(row.scheduled_time).date().isoformat()
		got = self.fetch(staff.auth, "GET", f"/api/resource/Event/{event}", "staff-event")
		self.assertEqual(got.status, 200, got.body)
		listed = self.fetch(
			staff.auth,
			"GET",
			"/api/method/frappe.desk.doctype.event.event.get_events",
			"staff-cal",
			query={"start": day, "end": day},
		)
		self.assertEqual(listed.status, 200, listed.body)
		self.assertIn(event, frappe.as_json(listed.body))

	def test_a_booking_event_sends_no_reminder_even_if_the_site_enables_them(self) -> None:
		settings = "Appointment Booking Settings"
		original = frappe.db.get_single_value(settings, "email_reminders")

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_single_value(settings, "email_reminders", original)
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.rollback()
		frappe.db.set_single_value(settings, "email_reminders", 1)
		frappe.db.commit()
		booked = self.book_ok(self.verified_session(), next(self.slots))
		event = self.appointment(booked["appointment_id"]).calendar_event
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Event", event, "send_reminder"), 0)


class TestRuntimeIdentityAppointmentGuards(BookingToolsTestCase):
	"""R5-4/R6-5: the Appointment guards cover the trusted runtime too (it has no DocPerm on Appointment, but
	the guards must not depend on that)."""

	def test_the_trusted_runtime_is_refused_on_appointment_read_write_delete_and_rename(self) -> None:
		doc = SimpleNamespace(name="APMT-guard-probe", is_new=lambda: False, get=lambda *_a, **_k: None)
		frappe.set_user(self.runtime.user)
		try:
			self.assertFalse(booking_guard.appointment_has_permission(doc, "read", self.runtime.user))
			for guard in (
				booking_guard.appointment_validate,
				booking_guard.appointment_on_trash,
				booking_guard.appointment_before_rename,
			):
				with self.subTest(guard=guard.__name__):
					with self.assertRaises(ProtectedRecordError):
						guard(doc)
					frappe.local.ai_protected_denial = None
		finally:
			frappe.set_user("Administrator")
