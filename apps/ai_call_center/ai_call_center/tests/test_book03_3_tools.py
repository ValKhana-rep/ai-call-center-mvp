"""BOOK-03 chunk 3: the booking tools over Frappe's real WSGI application (docs/12 §2, §2.1, §3 "BOOK-03
booking tools"; E2E-05-09, 29-31, 33 changed-slot, 34, OC-3/5/6/13/21; owner decisions B1-B5).

Committing tests: every request runs on its own DB connection (tests/support.py). Each test starts from a
real verified session (``start_session`` -> ``verify_customer`` -> the pending simulated message ->
``complete_verification``, SEC-02b/e) for a synthetic Contact linked to the seeded Customer, and removes
everything it committed (appointments with their Event, ToDo, Comment, Communication, Notification Log,
Version and Deleted Document rows, confirmations, sessions, operations, audit rows). Expected values are
literals from docs/12, never production constants (E-14). Every test asserts that the ``Email Queue`` and
the ``Lead`` count are unchanged (no outbound message, no Lead).
"""

from __future__ import annotations

import datetime
import hashlib
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import frappe
from frappe.desk.doctype.event.event import Event
from frappe.utils import add_to_date, get_datetime, now_datetime
from frappe.utils.error import get_error_metadata

from ai_call_center import booking_setup, confirmations, journal, seeding, sessions
from ai_call_center.api import booking as booking_api
from ai_call_center.boundary import AI_RECEPTIONIST, trusted_write
from ai_call_center.tests.support import (
	Principal,
	Response,
	events_for,
	http,
	in_new_connection,
	operations_for,
	unique,
)
from ai_call_center.tests.test_book03_capacity import (
	NOTIFICATION_EMAIL_FAILURE,
	POOL,
	SETTINGS,
	email_queue_count,
	ensure_pool_sales_user,
	future_slots,
	purge_test_appointments,
	set_pool,
)
from ai_call_center.tests.test_sec02b_session import HEADER, header
from ai_call_center.tests.test_sec02e_verification import SEED_CUSTOMER, VerificationTestCase

# docs/12 literals (§2, §2.1, §3 "BOOK-03 booking tools").
BASE = "/api/method/ai_call_center.api.booking."
KEYED = {"propose_booking", "book", "reschedule", "cancel"}
SERVICE = "sunrise-sound-bath"
SERVICE_MINUTES = 45  # S3-1 catalogue length (the slot grid is 30 minutes; a treatment is 45)
RESOURCE = "agent-pool"
KINDS = {
	"propose_booking": "booking.propose",
	"book": "booking.book",
	"reschedule": "booking.reschedule",
	"cancel": "booking.cancel",
}
EVENTS = {
	"propose_booking": [],
	"book": ["appointment.booked"],
	"reschedule": ["appointment.changed"],
	"cancel": ["appointment.cancelled"],
}
SLOT_KEYS = {"slot_id", "service_code", "resource_id", "starts_at", "ends_at", "expires_at"}
PROPOSE_KEYS = {"action", "display_summary", "expires_at", "confirmation_token"}
PROPOSE_STORED_KEYS = {"action", "display_summary", "expires_at"}
CONFIRM_KEYS = {"action", "confirmed_at", "expires_at"}
BOOK_KEYS = {
	"appointment_id",
	"status",
	"starts_at",
	"ends_at",
	"version",
	"customer_id",
	"calendar_event_id",
}
RESCHEDULE_KEYS = {"appointment_id", "status", "starts_at", "ends_at", "version"}
CANCEL_KEYS = RESCHEDULE_KEYS | {"cancelled_at"}
CONFIRMATION = "AI Confirmation"
REASON = "synthetic: customer cannot attend"
OTHER_CUSTOMER = "Demo Clinic - Patient B"  # seed/04_customer.json


# --- fixtures --------------------------------------------------------------------------------------------


def slot_id(start: datetime.datetime) -> str:
	return f"slot-{start:%Y%m%d-%H%M}-{SERVICE}"  # S3-1: slot-YYYYMMDD-HHMM-<service_code>, site-local


def hashed(token: str) -> str:
	return hashlib.sha256(token.encode("utf-8")).hexdigest()  # docs/12 §3: token_hash = sha256(token)


def lead_count() -> int:
	frappe.db.rollback()
	return frappe.db.count("Lead")


def ai_appointments(users: list[str]) -> list[str]:
	frappe.db.rollback()
	ops = frappe.get_all("AI Operation", filters={"principal_id": ["in", users or [""]]}, pluck="name")
	return frappe.get_all("Appointment", filters={"ai_operation": ["in", ops or [""]]}, pluck="name")


def purge_appointments(names: list[str], since: datetime.datetime) -> None:
	"""Remove the given Appointments and everything native created alongside them (test-only)."""
	frappe.db.rollback()
	frappe.set_user("Administrator")
	events = [
		e
		for e in frappe.get_all(
			"Appointment", filters={"name": ["in", names or [""]]}, pluck="calendar_event"
		)
		if e
	]
	communications = frappe.get_all(
		"Communication",
		filters={"reference_doctype": "Event", "reference_name": ["in", events or [""]]},
		pluck="name",
	)
	for name in names:  # Appointment.on_trash deletes its Event
		frappe.delete_doc("Appointment", name, ignore_permissions=True, force=True, delete_permanently=True)
	for event in events:
		if frappe.db.exists("Event", event):
			frappe.delete_doc("Event", event, ignore_permissions=True, force=True, delete_permanently=True)
	for communication in communications:
		if frappe.db.exists("Communication", communication):
			frappe.delete_doc(
				"Communication", communication, ignore_permissions=True, force=True, delete_permanently=True
			)
	if names:
		frappe.db.delete("Notification Log", {"document_type": "Appointment", "document_name": ["in", names]})
		frappe.db.delete("ToDo", {"reference_type": "Appointment", "reference_name": ["in", names]})
		frappe.db.delete("DocShare", {"share_doctype": "Appointment", "share_name": ["in", names]})
	touched = names + events + communications
	if touched:
		doctypes = ["Appointment", "Event", "Communication"]
		frappe.db.delete(
			"Comment", {"reference_doctype": ["in", doctypes], "reference_name": ["in", touched]}
		)
		subjects = (
			[f"Appointment {n}" for n in names]
			+ [f"Event {e}" for e in events]
			+ [f"Communication {c}" for c in communications]
		)
		frappe.db.delete("Comment", {"comment_type": "Deleted", "subject": ["in", subjects]})
		frappe.db.delete("Version", {"ref_doctype": ["in", doctypes], "docname": ["in", touched]})
		frappe.db.delete(
			"Deleted Document", {"deleted_doctype": ["in", doctypes], "deleted_name": ["in", touched]}
		)
	frappe.db.delete(
		"Error Log",
		{
			"method": NOTIFICATION_EMAIL_FAILURE,
			"reference_doctype": "Notification Log",
			"creation": [">=", since],
		},
	)
	frappe.db.commit()


def remove_confirmations(users: list[str]) -> None:
	frappe.db.rollback()
	users_t = tuple(users) or ("",)
	frappe.db.sql(
		"""DELETE FROM `tabAI Confirmation` WHERE principal_id IN %s OR session IN (SELECT name FROM
		`tabAI Session` WHERE service_user IN %s OR owner IN %s)""",
		(users_t, users_t, users_t),
	)
	frappe.db.commit()


class BookingToolsTestCase(VerificationTestCase):
	"""Verified-session fixtures for the booking tools; capacity 1 unless a test sets another pool."""

	def setUp(self) -> None:
		super().setUp()
		ensure_pool_sales_user()  # POOL[:3] names pool.sales@example.test (this shard does not run test_book03_capacity)
		self.started_at = now_datetime() - datetime.timedelta(seconds=1)
		self.original_pool = [row.user for row in frappe.get_single(SETTINGS).agent_list]
		self.email_queue_before = email_queue_count()
		self.leads_before = lead_count()
		self.addCleanup(self._restore_booking)
		set_pool(POOL[:1])
		self.slots: Iterator[datetime.datetime] = future_slots(step_minutes=60, minutes=SERVICE_MINUTES)

	def _restore_booking(self) -> None:
		purge_appointments(ai_appointments(self.residue.users), self.started_at)
		purge_test_appointments(self.started_at)  # staff-native rows (customer_name "BOOK03 ...")
		remove_confirmations(self.residue.users)
		set_pool(self.original_pool)

	def tearDown(self) -> None:
		self.assertEqual(email_queue_count(), self.email_queue_before, "Email Queue must stay unchanged")
		self.assertEqual(lead_count(), self.leads_before, "no Lead may be created")

	# --- requests -------------------------------------------------------------------------------------

	def call(
		self,
		name: str,
		session: dict[str, str] | None,
		body: dict[str, Any] | None = None,
		*,
		who: Principal | None = None,
		key: str | None = None,
		label: str | None = None,
	) -> Response:
		headers = {**(who or self.ai).auth, **(session or {}), **self.residue.correlation(label or name)}
		if name in KEYED:
			headers["Idempotency-Key"] = key or unique("key")
		if name in ("find_slots", "get_my_appointments"):
			return http("GET", BASE + name, headers=headers, query=body)
		return http("POST", BASE + name, headers=headers, json_body=body or {})

	def find(self, session: dict[str, str] | None, day: datetime.date, **extra: Any) -> Response:
		return self.call(
			"find_slots", session, {"service_code": SERVICE, "local_date": day.isoformat(), **extra}
		)

	def verified_session(self) -> dict[str, str]:
		"""A fresh session verified for the alpha contact (header with the rotated credential)."""
		_session_id, anonymous = self.session()
		_challenge, _code, response = self.verified(anonymous)
		return header(response.message["data"]["session_token"])

	@staticmethod
	def session_name(session: dict[str, str]) -> str:
		return session[HEADER].split(".", 1)[0]

	def lose_verification(self, session: dict[str, str]) -> None:
		frappe.db.rollback()
		frappe.db.sql(
			"UPDATE `tabAI Session` SET verification_expires_at = %s WHERE name = %s",
			(add_to_date(sessions.utcnow(), minutes=-1), self.session_name(session)),  # AI Session: naive UTC
		)
		frappe.db.commit()

	def other_customer_session(self) -> dict[str, str]:
		"""A session verified for a second Contact linked to ANOTHER Customer (removed in cleanup)."""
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

	@staticmethod
	def clock(moment: datetime.datetime) -> Any:
		"""The site-local business clock of the booking code (``booking.now_datetime``)."""
		return patch.object(booking_api.booking, "now_datetime", return_value=moment)

	def propose_ok(self, session: dict[str, str], **body: Any) -> str:
		response = self.call("propose_booking", session, body)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(set(response.message["data"]), PROPOSE_KEYS)
		return response.message["data"]["confirmation_token"]

	def confirm_ok(self, session: dict[str, str], token: str) -> dict[str, Any]:
		response = self.call(
			"confirm_booking_choice",
			session,
			{"confirmation_token": token, "approved": True},
			who=self.runtime,
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(set(response.message["data"]), CONFIRM_KEYS)
		return response.message["data"]

	def confirmed(self, session: dict[str, str], **body: Any) -> str:
		token = self.propose_ok(session, **body)
		self.confirm_ok(session, token)
		return token

	def book_ok(
		self, session: dict[str, str], start: datetime.datetime, *, key: str | None = None
	) -> dict[str, Any]:
		token = self.confirmed(session, action="book", slot_id=slot_id(start))
		response = self.call(
			"book", session, {"slot_id": slot_id(start), "confirmation_token": token}, key=key
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.message["status"], "committed")
		self.assertEqual(set(response.message["data"]), BOOK_KEYS)
		return {**response.message["data"], "operation_id": response.message["operation_id"]}

	# --- reads ----------------------------------------------------------------------------------------

	@staticmethod
	def appointment(name: str) -> Any:
		frappe.db.rollback()
		return frappe.db.get_value("Appointment", name, "*", as_dict=True)

	def confirmation_rows(self, session: dict[str, str]) -> list[Any]:
		frappe.db.rollback()
		return frappe.get_all(
			CONFIRMATION,
			filters={"session": self.session_name(session)},
			fields=["name", "status", "action", "slot_id", "revoke_reason", "consumed_by_operation"],
			order_by="creation asc",
		)

	@staticmethod
	def booked_at(start: datetime.datetime) -> list[Any]:
		frappe.db.rollback()
		return frappe.get_all(
			"Appointment",
			filters={"scheduled_time": start, "status": "Open"},
			fields=["name", "party", "calendar_event", "ai_operation", "customer_name"],
		)

	def denial(self, response: Response) -> Any:
		rows = self.residue.audit_by_correlation(response.message["correlation_id"])
		self.assertEqual(len(rows), 1, rows)
		return rows[0]

	def ops(self, kind: str) -> list[Any]:
		return [op for op in operations_for(self.ai.user) if op.kind == kind]


# ------------------------------------------------------------------------------------------- happy paths


class TestHappyPaths(BookingToolsTestCase):
	def test_find_propose_confirm_book_reschedule_cancel(self) -> None:
		session = self.verified_session()
		start = next(self.slots)

		# find_slots: availability of the date on the configured grid, docs/12 §2 shape.
		found = self.find(session, start.date())
		self.assertEqual(found.status, 200, found.body)
		self.assertEqual(found.message["status"], "ok")
		data = found.message["data"]
		self.assertEqual(set(data), {"slots", "timezone"})
		offers = {s["slot_id"]: s for s in data["slots"]}
		self.assertIn(slot_id(start), offers)
		offer = offers[slot_id(start)]
		self.assertEqual(set(offer), SLOT_KEYS)
		self.assertEqual((offer["service_code"], offer["resource_id"]), (SERVICE, RESOURCE))
		self.assertEqual(get_datetime(offer["starts_at"]).replace(tzinfo=None), start)
		self.assertEqual(
			get_datetime(offer["ends_at"]) - get_datetime(offer["starts_at"]), datetime.timedelta(minutes=SERVICE_MINUTES)
		)

		# propose -> confirm (trusted runtime) -> book.
		token = self.propose_ok(session, action="book", slot_id=slot_id(start))
		(pending,) = self.confirmation_rows(session)
		self.assertEqual(
			(pending.status, pending.action, pending.slot_id), ("pending", "book", slot_id(start))
		)
		self.confirm_ok(session, token)
		self.assertEqual(self.confirmation_rows(session)[0].status, "confirmed")
		response = self.call("book", session, {"slot_id": slot_id(start), "confirmation_token": token})
		self.assertEqual(response.status, 200, response.body)
		booked = response.message["data"]
		booked_operation = response.message["operation_id"]  # envelope field, not in `data`
		self.assertEqual(set(booked), BOOK_KEYS)
		self.assertEqual((booked["status"], booked["customer_id"]), ("Open", SEED_CUSTOMER))
		row = self.appointment(booked["appointment_id"])
		self.assertEqual((row.appointment_with, row.party, row.status), ("Customer", SEED_CUSTOMER, "Open"))
		self.assertEqual(get_datetime(row.scheduled_time), start)
		self.assertEqual((row.ai_service_code, row.ai_resource), (SERVICE, RESOURCE))
		self.assertEqual(row.ai_operation, response.message["operation_id"])  # OC-3
		self.assertEqual(row.calendar_event, booked["calendar_event_id"])
		self.assertEqual(get_datetime(frappe.db.get_value("Event", row.calendar_event, "starts_on")), start)
		consumed = self.confirmation_rows(session)[0]
		self.assertEqual(
			(consumed.status, consumed.consumed_by_operation), ("consumed", response.message["operation_id"])
		)

		# OC-13: each keyed method's committed operation has exactly the published event rows.
		for kind in ("propose_booking", "book"):
			for op in self.ops(KINDS[kind]):
				self.assertEqual(op.status, "committed")
				self.assertEqual([e.event_type for e in events_for(op.name)], EVENTS[kind])

		# reschedule (own appointment, current version) moves the appointment and its Event.
		later = next(self.slots)
		token = self.confirmed(
			session,
			action="reschedule",
			slot_id=slot_id(later),
			appointment_id=booked["appointment_id"],
			expected_version=booked["version"],
		)
		response = self.call(
			"reschedule",
			session,
			{
				"appointment_id": booked["appointment_id"],
				"new_slot_id": slot_id(later),
				"expected_version": booked["version"],
				"confirmation_token": token,
			},
		)
		self.assertEqual(response.status, 200, response.body)
		moved = response.message["data"]
		self.assertEqual(set(moved), RESCHEDULE_KEYS)
		self.assertNotEqual(moved["version"], booked["version"])
		row = self.appointment(booked["appointment_id"])
		self.assertEqual(get_datetime(row.scheduled_time), later)
		self.assertEqual(row.ai_operation, booked_operation)  # the creating operation is immutable
		self.assertEqual(row.ai_last_operation, response.message["operation_id"])
		self.assertEqual(get_datetime(frappe.db.get_value("Event", row.calendar_event, "starts_on")), later)
		self.assertEqual(self.booked_at(start), [])  # the old slot is free again

		# cancel = native Closed; nothing is deleted (B4/B5); ai_cancelled_at marks it (OC-6).
		watched = (
			("Appointment", {"name": booked["appointment_id"]}),
			("Event", {"name": row.calendar_event}),
			("ToDo", {"reference_type": "Appointment", "reference_name": booked["appointment_id"]}),
		)
		counts = {doctype: frappe.db.count(doctype, filters) for doctype, filters in watched}
		token = self.confirmed(
			session,
			action="cancel",
			appointment_id=booked["appointment_id"],
			expected_version=moved["version"],
			reason=REASON,
		)
		response = self.call(
			"cancel",
			session,
			{
				"appointment_id": booked["appointment_id"],
				"expected_version": moved["version"],
				"confirmation_token": token,
				"reason": REASON,
			},
		)
		self.assertEqual(response.status, 200, response.body)
		cancelled = response.message["data"]
		self.assertEqual(set(cancelled), CANCEL_KEYS)
		self.assertEqual(cancelled["status"], "Closed")
		row = self.appointment(booked["appointment_id"])
		self.assertEqual(row.status, "Closed")
		self.assertTrue(row.ai_cancelled_at)
		self.assertEqual(row.ai_cancel_reason, REASON)
		for doctype, filters in watched:
			self.assertEqual(frappe.db.count(doctype, filters), counts[doctype], doctype)
		self.assertEqual(frappe.db.get_value("Event", row.calendar_event, "status"), "Closed")
		self.assertFalse(
			frappe.db.exists("Deleted Document", {"deleted_doctype": "Appointment", "deleted_name": row.name})
		)
		self.assertEqual(self.booked_at(later), [])  # capacity freed
		for kind in ("reschedule", "cancel"):
			(op,) = self.ops(KINDS[kind])
			self.assertEqual([e.event_type for e in events_for(op.name)], EVENTS[kind])

	def test_pool_of_n_fills_to_exactly_n_through_the_tool(self) -> None:
		"""B1: four confirmed bookings of one slot with a pool of 3 - exactly 3 commit; the 4th is the
		retryable conflict, consumes nothing and writes nothing."""
		set_pool(POOL[:3])
		session = self.verified_session()
		start = next(self.slots)
		tokens = [self.confirmed(session, action="book", slot_id=slot_id(start)) for _ in range(4)]
		for token in tokens[:3]:
			response = self.call("book", session, {"slot_id": slot_id(start), "confirmation_token": token})
			self.assertEqual(response.status, 200, response.body)
		response = self.call("book", session, {"slot_id": slot_id(start), "confirmation_token": tokens[3]})
		message = self.assertError(response, 409, "slot_no_longer_available")
		self.assertTrue(message["retryable"])
		row = self.denial(response)
		self.assertEqual((row.outcome, row.reason), ("conflict", "slot_capacity_full"))
		self.assertEqual(len(self.booked_at(start)), 3)
		statuses = [r.status for r in self.confirmation_rows(session)]
		self.assertEqual(statuses, ["consumed", "consumed", "consumed", "confirmed"])
		self.assertEqual(len(self.ops("booking.book")), 3)
		offered = {s["slot_id"] for s in self.find(session, start.date()).message["data"]["slots"]}
		self.assertNotIn(slot_id(start), offered)  # find_slots no longer offers the full slot


# ------------------------------------------------------------------------------------- anonymous (OC-21)


class TestAnonymousBoundary(BookingToolsTestCase):
	def test_anonymous_slot_lookup_returns_availability_only(self) -> None:
		other = self.verified_session()
		taken = next(self.slots)
		booked = self.book_ok(other, taken)
		_session_id, anonymous = self.session()
		response = self.find(anonymous, taken.date())
		self.assertEqual(response.status, 200, response.body)
		data = response.message["data"]
		self.assertEqual(set(data), {"slots", "timezone"})
		for offer in data["slots"]:
			self.assertEqual(set(offer), SLOT_KEYS)
		ids = {s["slot_id"] for s in data["slots"]}
		self.assertNotIn(slot_id(taken), ids)  # the booked slot (capacity 1) is simply not offered
		self.assertTrue(ids)
		body = json.dumps(response.body)
		for leak in (
			SEED_CUSTOMER,
			booked["appointment_id"],
			booked["calendar_event_id"],
			self.email,
			POOL[0],
			"APMT-",
		):
			self.assertNotIn(leak, body)

	def test_anonymous_proposal_and_writes_are_refused_and_audited(self) -> None:
		_session_id, anonymous = self.session()
		start = next(self.slots)
		response = self.call("propose_booking", anonymous, {"action": "book", "slot_id": slot_id(start)})
		self.assertError(response, 403, "policy_refused")
		row = self.denial(response)
		self.assertEqual((row.reason, row.outcome), ("verification_required", "denied"))
		self.assertEqual(self.confirmation_rows(anonymous), [])
		self.assertEqual(self.ops("booking.propose"), [])
		cancel_body = {
			"appointment_id": "APMT-unknown",
			"expected_version": "2026-12-01 10:00:00",
			"confirmation_token": "x",
			"reason": "r",
		}
		for name, body in (
			("book", {"slot_id": slot_id(start), "confirmation_token": "x" * 43}),
			("cancel", cancel_body),
		):
			response = self.call(name, anonymous, body)
			self.assertError(response, 403, "policy_refused")
			self.assertEqual(self.denial(response).reason, "verification_required")
		self.assertEqual(self.booked_at(start), [])


# ------------------------------------------------------------------------------- confirmation binding


class TestConfirmationBinding(BookingToolsTestCase):
	def test_e2e34_confirmation_for_slot_a_cannot_book_slot_b(self) -> None:
		session = self.verified_session()
		slot_a, slot_b = next(self.slots), next(self.slots)
		token = self.confirmed(session, action="book", slot_id=slot_id(slot_a))
		response = self.call("book", session, {"slot_id": slot_id(slot_b), "confirmation_token": token})
		self.assertError(response, 403, "policy_refused")
		self.assertEqual(self.denial(response).reason, "confirmation_action_mismatch")
		self.assertEqual((self.booked_at(slot_a), self.booked_at(slot_b)), ([], []))
		self.assertEqual(self.confirmation_rows(session)[0].status, "confirmed")  # not consumed
		self.assertEqual(self.ops("booking.book"), [])

	def test_e2e33_changed_slot_and_stale_version_conflict_without_write(self) -> None:
		session = self.verified_session()
		booked = self.book_ok(session, next(self.slots))
		target, other = next(self.slots), next(self.slots)
		token = self.confirmed(
			session,
			action="reschedule",
			slot_id=slot_id(target),
			appointment_id=booked["appointment_id"],
			expected_version=booked["version"],
		)
		body = {
			"appointment_id": booked["appointment_id"],
			"new_slot_id": slot_id(other),  # the confirmation names `target`
			"expected_version": booked["version"],
			"confirmation_token": token,
		}
		response = self.call("reschedule", session, body)
		self.assertError(response, 403, "policy_refused")
		self.assertEqual(self.denial(response).reason, "confirmation_action_mismatch")
		# A staff edit changes the version: the stale expected_version is a conflict, nothing is written.
		frappe.db.rollback()
		doc = frappe.get_doc("Appointment", booked["appointment_id"])
		doc.customer_details = "synthetic staff note"
		doc.save(ignore_permissions=True)
		frappe.db.commit()
		before = self.appointment(booked["appointment_id"])
		response = self.call("reschedule", session, {**body, "new_slot_id": slot_id(target)})
		self.assertError(response, 409, "version_conflict")
		self.assertEqual(self.denial(response).outcome, "conflict")
		after = self.appointment(booked["appointment_id"])
		self.assertEqual((after.scheduled_time, after.modified), (before.scheduled_time, before.modified))
		self.assertEqual(self.ops("booking.reschedule"), [])
		self.assertEqual(self.confirmation_rows(session)[-1].status, "confirmed")
		# Proposing against the stale version is refused the same way (no confirmation issued).
		response = self.call(
			"propose_booking",
			session,
			{
				"action": "cancel",
				"appointment_id": booked["appointment_id"],
				"expected_version": booked["version"],
				"reason": REASON,
			},
		)
		self.assertError(response, 409, "version_conflict")

	def test_expired_consumed_foreign_and_unknown_confirmations_are_refused_identically(self) -> None:
		session, foreign_session = self.verified_session(), self.verified_session()
		start = next(self.slots)
		used = self.confirmed(session, action="book", slot_id=slot_id(start))
		response = self.call("book", session, {"slot_id": slot_id(start), "confirmation_token": used})
		self.assertEqual(response.status, 200, response.body)
		set_pool(POOL[:3])  # capacity is not the reason for any refusal below
		expired = self.confirmed(session, action="book", slot_id=slot_id(start))
		frappe.db.sql(  # test-only: move the expiry into the past
			"UPDATE `tabAI Confirmation` SET expires_at = %s WHERE session = %s AND status = 'confirmed'",
			(add_to_date(now_datetime(), minutes=-1), self.session_name(session)),
		)
		frappe.db.commit()
		foreign = self.confirmed(foreign_session, action="book", slot_id=slot_id(start))
		envelopes, reasons = [], []
		for token in (expired, used, foreign, "unknown-" + unique("t")):
			response = self.call("book", session, {"slot_id": slot_id(start), "confirmation_token": token})
			message = self.assertError(response, 403, "policy_refused")
			envelopes.append({k: v for k, v in message.items() if k != "correlation_id"})
			reasons.append(self.denial(response).reason)
		self.assertEqual(len({json.dumps(e, sort_keys=True) for e in envelopes}), 1, envelopes)
		self.assertEqual(
			reasons,
			[
				"confirmation_expired",
				"confirmation_consumed",
				"confirmation_not_found",
				"confirmation_not_found",
			],
		)
		self.assertEqual(len(self.booked_at(start)), 1)
		self.assertEqual(len(self.ops("booking.book")), 1)

	def test_receptionist_cannot_confirm_and_model_text_never_counts(self) -> None:
		session = self.verified_session()
		start = next(self.slots)
		token = self.propose_ok(session, action="book", slot_id=slot_id(start))
		response = self.call(
			"confirm_booking_choice", session, {"confirmation_token": token, "approved": True}
		)
		self.assertError(response, 403, "forbidden")
		self.assertEqual(self.denial(response).reason, "role_missing")
		self.assertEqual(self.confirmation_rows(session)[0].status, "pending")
		response = self.call("book", session, {"slot_id": slot_id(start), "confirmation_token": token})
		self.assertError(response, 403, "policy_refused")
		self.assertEqual(self.denial(response).reason, "confirmation_not_confirmed")
		response = self.call(  # `approved` must be literally true
			"confirm_booking_choice",
			session,
			{"confirmation_token": token, "approved": False},
			who=self.runtime,
		)
		self.assertError(response, 400, "invalid_request")
		self.assertEqual(self.booked_at(start), [])

	def test_verification_loss_and_session_end_revoke_pending_confirmations(self) -> None:
		session = self.verified_session()
		start = next(self.slots)
		token = self.confirmed(session, action="book", slot_id=slot_id(start))
		# Fresh transaction first: the session row was committed by a request connection after this
		# connection's read view (innodb_snapshot_isolation=ON would raise MariaDB error 1020).
		frappe.db.rollback()
		frappe.db.sql(  # test-only: the verification's absolute window has passed
			"UPDATE `tabAI Session` SET verification_expires_at = %s WHERE name = %s",
			(add_to_date(sessions.utcnow(), minutes=-1), self.session_name(session)),  # AI Session: naive UTC
		)
		frappe.db.commit()
		response = self.call("book", session, {"slot_id": slot_id(start), "confirmation_token": token})
		self.assertError(response, 403, "policy_refused")
		self.assertEqual(self.denial(response).reason, "verification_required")
		(row,) = self.confirmation_rows(session)
		self.assertEqual((row.status, row.revoke_reason), ("revoked", "verification_lost"))  # committed
		self.assertEqual(self.booked_at(start), [])

		second = self.verified_session()
		self.propose_ok(second, action="book", slot_id=slot_id(start))
		response = self.end(self.runtime, second)
		self.assertEqual(response.status, 200, response.body)
		(row,) = self.confirmation_rows(second)
		self.assertEqual((row.status, row.revoke_reason), ("revoked", "session_ended"))

	def test_an_idle_verification_is_refused_and_revokes_the_pending_confirmation(self) -> None:
		"""The binding ends an idle verification before it advances the session's activity (SEC-02), so the
		booking tools judge the verification on that row: 403 ``verification_required``, confirmations
		revoked (``verification_lost``), nothing booked."""
		original = frappe.db.get_single_value("AI Settings", "verification_idle_minutes")

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_single_value("AI Settings", "verification_idle_minutes", original)
			frappe.db.commit()

		self.addCleanup(restore)
		session = self.verified_session()
		start = next(self.slots)
		token = self.confirmed(session, action="book", slot_id=slot_id(start))
		frappe.db.rollback()
		frappe.db.set_single_value("AI Settings", "verification_idle_minutes", 5)
		frappe.db.set_value(
			"AI Session",
			self.session_name(session),
			"last_activity_at",
			add_to_date(sessions.utcnow(), minutes=-6),  # AI Session: naive UTC
			update_modified=False,
		)
		frappe.db.commit()
		response = self.call("book", session, {"slot_id": slot_id(start), "confirmation_token": token})
		self.assertError(response, 403, "policy_refused")
		self.assertEqual(self.denial(response).reason, "verification_required")
		(row,) = self.confirmation_rows(session)
		self.assertEqual((row.status, row.revoke_reason), ("revoked", "verification_lost"))
		self.assertEqual(self.booked_at(start), [])


# ---------------------------------------------------------------------------------- journal semantics


class TestJournalSemantics(BookingToolsTestCase):
	def test_same_key_replay_returns_the_stored_result_and_changed_payload_conflicts(self) -> None:
		session = self.verified_session()
		start, other = next(self.slots), next(self.slots)
		token = self.confirmed(session, action="book", slot_id=slot_id(start))
		key = unique("key")
		body = {"slot_id": slot_id(start), "confirmation_token": token}
		first = self.call("book", session, body, key=key)
		self.assertEqual(first.status, 200, first.body)
		replay = self.call("book", session, body, key=key)
		self.assertEqual(replay.status, 200, replay.body)
		self.assertEqual(replay.message["operation_id"], first.message["operation_id"])
		self.assertEqual(replay.message["data"], first.message["data"])
		self.assertEqual(len(self.booked_at(start)), 1)
		self.assertEqual(len(self.ops("booking.book")), 1)
		conflict = self.call("book", session, {**body, "slot_id": slot_id(other)}, key=key)
		message = self.assertError(conflict, 409, "idempotency_conflict")
		self.assertNotIn("operation_id", message)
		self.assertEqual(self.booked_at(other), [])

	def test_proposal_replay_issues_a_fresh_token_and_revokes_the_old(self) -> None:
		session = self.verified_session()
		start = next(self.slots)
		key = unique("key")
		body = {"action": "book", "slot_id": slot_id(start)}
		first = self.call("propose_booking", session, body, key=key)
		second = self.call("propose_booking", session, body, key=key)
		self.assertEqual((first.status, second.status), (200, 200), (first.body, second.body))
		self.assertEqual(first.message["operation_id"], second.message["operation_id"])
		old, new = first.message["data"]["confirmation_token"], second.message["data"]["confirmation_token"]
		self.assertNotEqual(old, new)
		rows = self.confirmation_rows(session)
		self.assertEqual([r.status for r in rows], ["revoked", "pending"])
		self.assertEqual(rows[0].revoke_reason, "confirmation_reissued")
		(op,) = self.ops("booking.propose")
		self.assertEqual(set(json.loads(op.result_redacted)), PROPOSE_STORED_KEYS)  # never the token
		for token in (old, new):
			self.assertNotIn(token, frappe.as_json(op))
			self.assertNotIn(token, frappe.as_json(self.residue.audit_rows()))
		response = self.call("book", session, {"slot_id": slot_id(start), "confirmation_token": old})
		self.assertError(response, 403, "policy_refused")
		self.confirm_ok(session, new)
		response = self.call("book", session, {"slot_id": slot_id(start), "confirmation_token": new})
		self.assertEqual(response.status, 200, response.body)

	def test_persisted_pending_operation_replays_pending_and_writes_nothing(self) -> None:
		"""A pending operation with this identity (an in-flight winner) -> 202 pending, no second write.
		Local booking writes are single-transaction, so a crash itself leaves no pending row at all
		(test_e2e09_...: the retry then books exactly once)."""
		session = self.verified_session()
		start = next(self.slots)
		token = self.confirmed(session, action="book", slot_id=slot_id(start))
		key = unique("key")
		frappe.db.rollback()
		frappe.set_user(self.ai.user)
		try:
			op = frappe.get_doc(
				{
					"doctype": "AI Operation",
					"session_id": self.session_name(session),
					"kind": "booking.book",
					"idempotency_key": key,
					"request_fingerprint": journal.request_fingerprint(
						"booking.book",
						None,
						{
							"slot_id": slot_id(start),
							"confirmation": hashed(token),
							"verified_contact": self.contact,
							"verified_customer": SEED_CUSTOMER,
						},
					),
					"status": "pending",
					"attempt_count": 1,
				}
			)
			op.flags.ignore_links = True
			with trusted_write():
				op.insert(ignore_permissions=True)
			frappe.db.commit()
		finally:
			frappe.set_user("Administrator")
		response = self.call(
			"book", session, {"slot_id": slot_id(start), "confirmation_token": token}, key=key
		)
		self.assertEqual(response.status, 202, response.body)
		self.assertEqual((response.message["status"], response.message["operation_id"]), ("pending", op.name))
		self.assertEqual(self.booked_at(start), [])
		self.assertEqual(self.confirmation_rows(session)[0].status, "confirmed")

	def test_e2e09_event_failure_rolls_back_everything_and_a_retry_books_once(self) -> None:
		session = self.verified_session()
		start = next(self.slots)
		token = self.confirmed(session, action="book", slot_id=slot_id(start))
		key = unique("key")
		body = {"slot_id": slot_id(start), "confirmation_token": token}
		with patch.object(Event, "validate", side_effect=RuntimeError("injected calendar failure")):
			response = self.call("book", session, body, key=key)
		self.assertError(response, 500, "internal_error")
		self.assertEqual(self.denial(response).outcome, "failed")
		self.assertEqual(self.booked_at(start), [])
		self.assertEqual(
			frappe.db.count("Event", {"starts_on": start, "subject": ["like", "Appointment with %"]}), 0
		)
		self.assertEqual(self.ops("booking.book"), [])  # the claim rolled back too
		self.assertEqual(self.confirmation_rows(session)[0].status, "confirmed")  # not consumed
		retry = self.call("book", session, body, key=key)
		self.assertEqual(retry.status, 200, retry.body)
		self.assertEqual(len(self.booked_at(start)), 1)
		self.assertEqual(len(self.ops("booking.book")), 1)


# --------------------------------------------------------------------------------------- capacity (B3)


class TestEmptyPool(BookingToolsTestCase):
	def test_empty_pool_offers_nothing_and_refuses_booking(self) -> None:
		session = self.verified_session()
		start = next(self.slots)
		token = self.confirmed(session, action="book", slot_id=slot_id(start))
		set_pool([])
		self.assertEqual(self.find(session, start.date()).message["data"]["slots"], [])
		response = self.call("propose_booking", session, {"action": "book", "slot_id": slot_id(start)})
		self.assertError(response, 403, "policy_refused")
		self.assertEqual(self.denial(response).reason, "booking_capacity_empty")
		response = self.call("book", session, {"slot_id": slot_id(start), "confirmation_token": token})
		self.assertError(response, 403, "policy_refused")
		self.assertEqual(self.denial(response).reason, "booking_capacity_empty")
		self.assertEqual(self.booked_at(start), [])
		self.assertEqual(self.confirmation_rows(session)[0].status, "confirmed")

	def test_seed_refill_opt_out_keeps_an_intentionally_empty_pool(self) -> None:
		path = seeding.SEED_DIR / "03_appointment_booking_settings.json"
		(record,) = json.loads(path.read_text(encoding="utf-8"))
		set_pool([])
		frappe.local.conf["ai_call_center_seed_booking_pool"] = 0  # docs/12 literal
		try:
			seeding._insert_if_missing(record)
			frappe.db.commit()
			frappe.clear_document_cache(SETTINGS, SETTINGS)
			self.assertEqual(frappe.get_single(SETTINGS).agent_list, [])
		finally:
			frappe.local.conf.pop(booking_setup.SEED_POOL_CONFIG_KEY, None)
		seeding._insert_if_missing(record)  # default: the synthetic pilot seed refills
		frappe.db.commit()
		frappe.clear_document_cache(SETTINGS, SETTINGS)
		self.assertEqual([r.user for r in frappe.get_single(SETTINGS).agent_list], [POOL[0]])


# ------------------------------------------------------------------------------- fields and redaction (S12)


class TestFieldsAndRedaction(BookingToolsTestCase):
	def test_s12_native_mask_covers_confirmation_token_not_confirmation_id(self) -> None:
		marker = unique("mask")
		saved_request = getattr(frappe.local, "request", None)
		saved_form = frappe.local.form_dict
		frappe.local.request = frappe._dict(method="POST", path="/api/method/frappe.ping", referrer=None)
		frappe.local.form_dict = frappe._dict({"confirmation_token": marker, "confirmation_id": "visible"})
		try:
			metadata = frappe.parse_json(get_error_metadata())
		finally:
			if saved_request is None:
				del frappe.local.request
			else:
				frappe.local.request = saved_request
			frappe.local.form_dict = saved_form
		self.assertEqual(metadata["form_dict"]["confirmation_token"], "********")
		self.assertEqual(metadata["form_dict"]["confirmation_id"], "visible")  # why the field was renamed

	def test_field_validation_and_unknown_fields(self) -> None:
		session = self.verified_session()
		start = next(self.slots)
		for body in (
			{"action": "book"},  # slot_id missing
			{"action": "book", "slot_id": "slot-2026-12-10"},  # malformed slot ID
			{"action": "book", "slot_id": slot_id(start), "reason": "x"},  # field not allowed for book
			{"action": "book", "slot_id": slot_id(start), "confirmation_id": "x"},  # unknown field
			{"action": "delete", "slot_id": slot_id(start)},
		):
			response = self.call("propose_booking", session, body)
			self.assertError(response, 400, "invalid_request")
		self.assertError(
			self.find(session, start.date(), resource_id="consultation-room-9"), 400, "invalid_request"
		)
		off_grid = start + datetime.timedelta(minutes=15)
		response = self.call("propose_booking", session, {"action": "book", "slot_id": slot_id(off_grid)})
		self.assertError(response, 409, "slot_no_longer_available")
		self.assertEqual(self.denial(response).reason, "slot_not_offered")
		self.assertEqual(self.confirmation_rows(session), [])


# ------------------------------------------------------------------------------- review round 2 (P2)

TRUSTED_ROLE = "AI Trusted Runtime"
class TestReviewRound2(BookingToolsTestCase):
	# --- B1 --------------------------------------------------------------------------------------

	def test_confirm_booking_choice_refuses_a_dual_role_principal_at_the_boundary(self) -> None:
		session = self.verified_session()
		start = next(self.slots)
		token = self.propose_ok(session, action="book", slot_id=slot_id(start))
		self.lose_verification(session)  # a call that got past the boundary would revoke and COMMIT
		dual = self.residue.user("dual", [AI_RECEPTIONIST, TRUSTED_ROLE])
		response = self.call(
			"confirm_booking_choice", session, {"confirmation_token": token, "approved": True}, who=dual
		)
		self.assertRefused(response, 403, "forbidden", "conversational_principal_refused", actor=dual.user)
		(row,) = self.confirmation_rows(session)
		self.assertEqual((row.status, row.revoke_reason), ("pending", None))  # nothing revoked or confirmed

		# The receptionist service user (the configured one, whose role set additionally holds
		# ``AI Trusted Runtime``) is refused at the boundary too, before any session is bound (D3).
		service = self.residue.user("svc", [TRUSTED_ROLE])
		with patch.object(sessions, "configured_receptionist", return_value=service.user):
			response = self.call(
				"confirm_booking_choice",
				session,
				{"confirmation_token": token, "approved": True},
				who=service,
			)
		self.assertRefused(response, 403, "forbidden", "conversational_principal_refused", actor=service.user)
		(row,) = self.confirmation_rows(session)
		self.assertEqual((row.status, row.revoke_reason), ("pending", None))

	# --- B2 --------------------------------------------------------------------------------------

	def replay_is_refused_after_verification_loss(
		self, name: str, session: dict[str, str], body: dict[str, Any]
	) -> None:
		key = unique("key")
		first = self.call(name, session, body, key=key)
		self.assertEqual(first.status, 200, first.body)
		frappe.db.rollback()
		verified = frappe.get_doc("AI Session", self.session_name(session))
		self.lose_verification(session)
		# The early check (``_verified_session``) is bypassed to model a duplicate that passed it before
		# the verification ended and wakes after the claim: the replay re-check must still refuse.
		with patch.object(booking_api, "_verified_session", return_value=verified):
			replay = self.call(name, session, body, key=key)
		self.assertRefused(replay, 403, "policy_refused", "verification_required")

	def test_a_same_key_replay_after_verification_loss_is_refused_for_every_keyed_method(self) -> None:
		start, later, third = next(self.slots), next(self.slots), next(self.slots)
		for name in ("propose_booking", "book", "reschedule", "cancel"):
			with self.subTest(method=name):
				session = self.verified_session()
				if name == "propose_booking":
					body = {"action": "book", "slot_id": slot_id(start)}
				elif name == "book":
					token = self.confirmed(session, action="book", slot_id=slot_id(start))
					body = {"slot_id": slot_id(start), "confirmation_token": token}
				else:
					made = self.book_ok(session, third)
					appointment_id, version = made["appointment_id"], made["version"]
					if name == "reschedule":
						token = self.confirmed(
							session,
							action="reschedule",
							slot_id=slot_id(later),
							appointment_id=appointment_id,
							expected_version=version,
						)
						body = {
							"appointment_id": appointment_id,
							"new_slot_id": slot_id(later),
							"expected_version": version,
							"confirmation_token": token,
						}
					else:
						token = self.confirmed(
							session,
							action="cancel",
							appointment_id=appointment_id,
							expected_version=version,
							reason="test",
						)
						body = {
							"appointment_id": appointment_id,
							"expected_version": version,
							"confirmation_token": token,
							"reason": "test",
						}
				self.replay_is_refused_after_verification_loss(name, session, body)
				start, later, third = next(self.slots), next(self.slots), next(self.slots)

	# --- B3 --------------------------------------------------------------------------------------

	def test_a_proposal_replay_returns_the_expiry_of_the_confirmation_actually_issued(self) -> None:
		session = self.verified_session()
		start = next(self.slots)
		key = unique("key")
		body = {"action": "book", "slot_id": slot_id(start)}
		first = self.call("propose_booking", session, body, key=key)
		self.assertEqual(first.status, 200, first.body)
		with patch.object(confirmations, "ttl_minutes", return_value=20):  # the reissue is clearly later
			replay = self.call("propose_booking", session, body, key=key)
		self.assertEqual(replay.status, 200, replay.body)
		rows = self.confirmation_rows(session)
		self.assertEqual([r.status for r in rows], ["revoked", "pending"])
		frappe.db.rollback()
		issued = frappe.db.get_value("AI Confirmation", rows[1].name, "expires_at")
		self.assertEqual(replay.message["data"]["expires_at"], booking_api.rfc3339(issued))
		self.assertNotEqual(replay.message["data"]["expires_at"], first.message["data"]["expires_at"])

	# --- B4 --------------------------------------------------------------------------------------

	def test_another_customers_appointment_is_indistinguishable_from_a_missing_one(self) -> None:
		first = self.verified_session()
		made = self.book_ok(first, next(self.slots))
		appointment_id, version = made["appointment_id"], made["version"]
		second = self.other_customer_session()
		before = self.appointment(appointment_id)
		spare = next(self.slots)
		missing_id = unique("missing")
		replies = {}
		for label, target in (("foreign", appointment_id), ("missing", missing_id)):
			for action, extra in (
				("reschedule", {"slot_id": slot_id(spare)}),
				("cancel", {"reason": "test"}),
			):
				replies[(label, "propose", action)] = self.call(
					"propose_booking",
					second,
					{"action": action, "appointment_id": target, "expected_version": version, **extra},
				)
			token = self.confirmed(second, action="book", slot_id=slot_id(spare))  # the second customer's own
			replies[(label, "reschedule")] = self.call(
				"reschedule",
				second,
				{
					"appointment_id": target,
					"new_slot_id": slot_id(spare),
					"expected_version": version,
					"confirmation_token": token,
				},
			)
			replies[(label, "cancel")] = self.call(
				"cancel",
				second,
				{
					"appointment_id": target,
					"expected_version": version,
					"confirmation_token": token,
					"reason": "test",
				},
			)
		for key, response in replies.items():
			self.assertRefused(response, 404, "not_found", "appointment_not_found")
			twin = replies[("missing", *key[1:])]
			self.assertEqual(
				(response.status, response.message["code"], response.message["retryable"]),
				(twin.status, twin.message["code"], twin.message["retryable"]),
				key,
			)
		after = self.appointment(appointment_id)
		self.assertEqual(
			(after.status, after.modified, after.scheduled_time),
			(before.status, before.modified, before.scheduled_time),
		)
		self.assertEqual(
			[r.status for r in self.confirmation_rows(second)], ["confirmed", "confirmed"]
		)  # the second customer's own confirmations were never consumed

	# --- E: past appointments (owner decision 2026-12-02) ----------------------------------------------

	def booked_appointment(self, session: dict[str, str]) -> tuple[dict[str, Any], datetime.datetime]:
		made = self.book_ok(session, next(self.slots))
		return made, get_datetime(self.appointment(made["appointment_id"]).scheduled_time)

	def propose_change(
		self, session: dict[str, str], action: str, made: dict[str, Any], **extra: Any
	) -> Response:
		body = {
			"action": action,
			"appointment_id": made["appointment_id"],
			"expected_version": made["version"],
			**extra,
		}
		return self.call("propose_booking", session, body)

	def test_the_start_time_is_the_boundary_exactly_now_and_earlier_are_past(self) -> None:
		session = self.verified_session()
		made, start = self.booked_appointment(session)
		second = datetime.timedelta(seconds=1)
		for label, now in (("one second after", start + second), ("exactly now", start)):
			with self.subTest(clock=label), self.clock(now):
				for action, extra in (
					("cancel", {"reason": "test"}),
					("reschedule", {"slot_id": slot_id(start + second * 7200)}),
				):
					response = self.propose_change(session, action, made, **extra)
					self.assertRefused(response, 403, "appointment_in_past", "appointment_in_past")
					self.assertFalse(response.message["retryable"])
		rows = [
			r for r in self.confirmation_rows(session) if r.status != "consumed"
		]  # booking's own is consumed
		self.assertEqual(rows, [])  # nothing was proposed
		with self.subTest(clock="one second before"), self.clock(start - second):
			response = self.propose_change(session, "cancel", made, reason="test")
			self.assertEqual(response.status, 200, response.body)

	def test_a_past_appointment_is_refused_at_proposal_and_at_execution_and_nothing_is_written(self) -> None:
		session = self.verified_session()
		made, start = self.booked_appointment(session)
		later = next(self.slots)
		move = self.confirmed(
			session,
			action="reschedule",
			slot_id=slot_id(later),
			appointment_id=made["appointment_id"],
			expected_version=made["version"],
		)  # issued while the appointment was still in the future
		drop = self.confirmed(
			session,
			action="cancel",
			appointment_id=made["appointment_id"],
			expected_version=made["version"],
			reason="test",
		)
		before = self.appointment(made["appointment_id"])
		with self.clock(start + datetime.timedelta(seconds=1)):
			for action, extra in (
				("reschedule", {"slot_id": slot_id(later)}),
				("cancel", {"reason": "test"}),
			):
				response = self.propose_change(session, action, made, **extra)
				self.assertRefused(response, 403, "appointment_in_past", "appointment_in_past")
			key = unique("key")
			cancel = {
				"appointment_id": made["appointment_id"],
				"expected_version": made["version"],
				"confirmation_token": drop,
				"reason": "test",
			}
			first = self.call("cancel", session, cancel, key=key)
			self.assertRefused(first, 403, "appointment_in_past", "appointment_in_past")
			replay = self.call("cancel", session, cancel, key=key)  # the same refusal, not a stored result
			self.assertRefused(replay, 403, "appointment_in_past", "appointment_in_past")
			self.assertEqual(first.message["code"], replay.message["code"])
			response = self.call(
				"reschedule",
				session,
				{
					"appointment_id": made["appointment_id"],
					"new_slot_id": slot_id(later),
					"expected_version": made["version"],
					"confirmation_token": move,
				},
			)
			self.assertRefused(response, 403, "appointment_in_past", "appointment_in_past")
		after = self.appointment(made["appointment_id"])
		self.assertEqual(
			(after.status, after.modified, after.scheduled_time),
			(before.status, before.modified, before.scheduled_time),
		)
		self.assertEqual(self.booked_at(later), [])
		self.assertEqual([r.status for r in self.confirmation_rows(session)][-2:], ["confirmed", "confirmed"])

	def test_another_customers_past_appointment_is_still_a_404_and_staff_can_edit_a_past_one(self) -> None:
		session = self.verified_session()
		made, start = self.booked_appointment(session)
		other = self.other_customer_session()
		with self.clock(start + datetime.timedelta(seconds=1)):
			response = self.propose_change(other, "cancel", made, reason="test")
			self.assertRefused(response, 404, "not_found", "appointment_not_found")  # ownership first
		# Staff native edits are unchanged: move the appointment into the real past and edit it natively.
		frappe.db.rollback()
		frappe.db.set_value(
			"Appointment",
			made["appointment_id"],
			"scheduled_time",
			add_to_date(now_datetime(), days=-2),
			update_modified=False,
		)
		frappe.db.commit()
		staff = self.residue.user("book03-staff", ["Sales User"])
		headers = {**staff.auth, **self.residue.correlation("staff-past")}
		reply = http(
			"PUT",
			f"/api/resource/Appointment/{made['appointment_id']}",
			headers=headers,
			json_body={"customer_details": "staff note on a past appointment"},
		)
		self.assertEqual(reply.status, 200, reply.body)
		self.assertEqual(
			self.appointment(made["appointment_id"]).customer_details, "staff note on a past appointment"
		)

	# --- R3: a same-key propose replay (``_reissue``) re-checks the session and the proposal ------------

	def reissue_in_a_gap(self, interfere: Any) -> Any:
		"""Run ``interfere`` on its own committed connection in the window between the journal's replay
		re-check and the transaction that issues the new confirmation (``_reissue`` begins with a rollback)."""
		real = booking_api._reissue

		def gap(*args: Any, **kwargs: Any) -> Any:
			frappe.db.rollback()  # what _reissue does first: the session row lock is released
			in_new_connection(interfere)
			return real(*args, **kwargs)

		return patch.object(booking_api, "_reissue", gap)

	def test_a_replay_is_refused_when_the_session_ended_or_rotated_or_lost_verification_in_the_gap(
		self,
	) -> None:
		def end(name: str) -> Any:
			return lambda: frappe.db.sql(
				"UPDATE `tabAI Session` SET state = 'ended' WHERE name = %s", (name,)
			)

		def rotate(name: str) -> Any:
			return lambda: frappe.db.sql(
				"UPDATE `tabAI Session` SET token_hash = 'rotated' WHERE name = %s", (name,)
			)

		def lose(name: str) -> Any:
			past = add_to_date(sessions.utcnow(), minutes=-1)
			return lambda: frappe.db.sql(
				"UPDATE `tabAI Session` SET verification_expires_at = %s WHERE name = %s", (past, name)
			)

		for label, make in (("ended", end), ("rotated", rotate), ("verification lost", lose)):
			with self.subTest(gap=label):
				session = self.verified_session()
				body = {"action": "book", "slot_id": slot_id(next(self.slots))}
				key = unique("key")
				self.assertEqual(self.call("propose_booking", session, body, key=key).status, 200)
				before = self.confirmation_rows(session)
				with self.reissue_in_a_gap(make(self.session_name(session))):
					replay = self.call("propose_booking", session, body, key=key)
				self.assertGreaterEqual(replay.status, 400, replay.body)
				self.assertNotIn("confirmation_token", frappe.as_json(replay.body))
				after = self.confirmation_rows(session)
				self.assertEqual([r.name for r in after], [r.name for r in before])  # no new confirmation row
				self.assertEqual([r.status for r in after], [r.status for r in before])

	def test_a_replay_after_the_appointment_started_or_the_slot_filled_issues_nothing(self) -> None:
		session = self.verified_session()
		made, start = self.booked_appointment(session)
		key = unique("key")
		body = {
			"action": "cancel",
			"appointment_id": made["appointment_id"],
			"expected_version": made["version"],
			"reason": "test",
		}
		self.assertEqual(self.call("propose_booking", session, body, key=key).status, 200)
		before = self.confirmation_rows(session)
		with self.clock(start + datetime.timedelta(seconds=1)):
			replay = self.call("propose_booking", session, body, key=key)
		self.assertRefused(replay, 403, "appointment_in_past", "appointment_in_past")
		self.assertEqual([r.name for r in self.confirmation_rows(session)], [r.name for r in before])

		# A book proposal whose slot another customer took meanwhile: the replay is refused like a fresh one.
		slot = next(self.slots)
		second = self.other_customer_session()
		body = {"action": "book", "slot_id": slot_id(slot)}
		self.assertEqual(self.call("propose_booking", session, body, key=key + "-b").status, 200)
		self.book_ok(second, slot)  # capacity 1: the slot is now full
		before = self.confirmation_rows(session)
		replay = self.call("propose_booking", session, body, key=key + "-b")
		self.assertRefused(replay, 409, "slot_no_longer_available", "slot_capacity_full")
		self.assertEqual([r.name for r in self.confirmation_rows(session)], [r.name for r in before])


class TestGetMyAppointments(BookingToolsTestCase):
	def test_own_open_future_only_and_allow_listed_fields(self) -> None:
		session = self.verified_session()
		other = self.other_customer_session()
		s1, s2, s3, s_closed, s_other = (next(self.slots) for _ in range(5))
		a1 = self.book_ok(session, s1)
		a2 = self.book_ok(session, s2)
		a3 = self.book_ok(session, s3)
		a_closed = self.book_ok(session, s_closed)
		a_other = self.book_ok(other, s_other)

		cancel_token = self.confirmed(
			session,
			action="cancel",
			appointment_id=a_closed["appointment_id"],
			expected_version=a_closed["version"],
			reason="test",
		)
		self.assertEqual(
			self.call(
				"cancel",
				session,
				{
					"appointment_id": a_closed["appointment_id"],
					"expected_version": a_closed["version"],
					"confirmation_token": cancel_token,
					"reason": "test",
				},
			).status,
			200,
		)

		with self.clock(s1 + datetime.timedelta(seconds=1)):
			response = self.call("get_my_appointments", session)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.message["status"], "ok")
		data = response.message["data"]
		self.assertEqual(set(data), {"appointments", "truncated"})
		self.assertFalse(data["truncated"])
		self.assertEqual(
			[item["appointment_id"] for item in data["appointments"]],
			[a2["appointment_id"], a3["appointment_id"]],
		)
		for item, start in zip(data["appointments"], (s2, s3), strict=True):
			self.assertEqual(set(item), {"appointment_id", "starts_at", "service_code", "version"})
			self.assertEqual(item["starts_at"], booking_api.booking.rfc3339(start))
			self.assertEqual(item["service_code"], SERVICE)
			row = self.appointment(item["appointment_id"])
			self.assertEqual(item["version"], booking_api.booking.version_of(row))
		body_json = frappe.as_json(response.body)
		self.assertNotIn(a1["appointment_id"], body_json)
		self.assertNotIn(a_closed["appointment_id"], body_json)
		self.assertNotIn(a_other["appointment_id"], body_json)
		self.assertNotIn(OTHER_CUSTOMER, body_json)

	def test_date_filter_returns_only_that_local_day(self) -> None:
		session = self.verified_session()
		s1 = next(self.slots)
		s2 = next(s for s in self.slots if s.date() > s1.date())
		a1 = self.book_ok(session, s1)
		a2 = self.book_ok(session, s2)

		day1 = self.call("get_my_appointments", session, {"date": s1.date().isoformat()})
		self.assertEqual(day1.status, 200, day1.body)
		self.assertEqual(
			[item["appointment_id"] for item in day1.message["data"]["appointments"]],
			[a1["appointment_id"]],
		)

		day2 = self.call("get_my_appointments", session, {"date": s2.date().isoformat()})
		self.assertEqual(day2.status, 200, day2.body)
		self.assertEqual(
			[item["appointment_id"] for item in day2.message["data"]["appointments"]],
			[a2["appointment_id"]],
		)

		empty = self.call(
			"get_my_appointments",
			session,
			{"date": (s2.date() + datetime.timedelta(days=1)).isoformat()},
		)
		self.assertEqual(empty.status, 200, empty.body)
		self.assertEqual(empty.message["data"], {"appointments": [], "truncated": False})

		bad = self.call("get_my_appointments", session, {"date": "tomorrow"})
		self.assertEqual(bad.status, 400, bad.body)

	def test_limit_and_truncated_flag(self) -> None:
		session = self.verified_session()
		s1, s2, s3 = (next(self.slots) for _ in range(3))
		a1 = self.book_ok(session, s1)
		a2 = self.book_ok(session, s2)
		self.book_ok(session, s3)

		with patch.object(booking_api.booking, "APPOINTMENT_LIST_LIMIT", 2):
			response = self.call("get_my_appointments", session)
		self.assertEqual(response.status, 200, response.body)
		data = response.message["data"]
		self.assertTrue(data["truncated"])
		self.assertEqual(
			[item["appointment_id"] for item in data["appointments"]],
			[a1["appointment_id"], a2["appointment_id"]],
		)

	def test_unverified_and_unknown_field_refused(self) -> None:
		_sid, anonymous = self.session()
		refused = self.call("get_my_appointments", anonymous)
		self.assertRefused(refused, 403, "policy_refused", "verification_required")

		verified = self.verified_session()
		for field in ("customer_id", "contact_id", "appointment_id"):
			bad = self.call("get_my_appointments", verified, {field: "anything"})
			self.assertEqual(bad.status, 400, bad.body)

		wrong_verb = http("POST", BASE + "get_my_appointments", headers={**self.ai.auth, **verified}, json_body={})
		self.assertEqual(wrong_verb.status, 405, wrong_verb.body)

	def test_returned_version_accepted_by_propose_reschedule_and_stale_refused(self) -> None:
		session = self.verified_session()
		s1, s2, s3 = (next(self.slots) for _ in range(3))
		self.book_ok(session, s1)

		listed = self.call("get_my_appointments", session)
		self.assertEqual(listed.status, 200, listed.body)
		(item,) = listed.message["data"]["appointments"]

		token = self.confirmed(
			session,
			action="reschedule",
			slot_id=slot_id(s2),
			appointment_id=item["appointment_id"],
			expected_version=item["version"],
		)
		moved = self.call(
			"reschedule",
			session,
			{
				"appointment_id": item["appointment_id"],
				"new_slot_id": slot_id(s2),
				"expected_version": item["version"],
				"confirmation_token": token,
			},
		)
		self.assertEqual(moved.status, 200, moved.body)

		stale = self.call(
			"propose_booking",
			session,
			{
				"action": "reschedule",
				"slot_id": slot_id(s3),
				"appointment_id": item["appointment_id"],
				"expected_version": item["version"],
			},
		)
		self.assertRefused(stale, 409, "version_conflict", "version_mismatch")

	@staticmethod
	def _set_contact_customer(contact: str, customer: str) -> None:
		frappe.db.rollback()
		frappe.db.sql(
			"UPDATE `tabDynamic Link` SET link_name = %s WHERE parent = %s AND parenttype = 'Contact' "
			"AND link_doctype = 'Customer'",
			(customer, contact),
		)
		frappe.db.commit()

	def test_stale_verified_customer_refused_and_leaks_nothing(self) -> None:
		session = self.verified_session()
		a1 = self.book_ok(session, next(self.slots))
		self.addCleanup(self._set_contact_customer, self.contact, SEED_CUSTOMER)
		self._set_contact_customer(self.contact, OTHER_CUSTOMER)

		refused = self.call("get_my_appointments", session)
		self.assertRefused(refused, 403, "policy_refused", "verification_required")
		body_json = frappe.as_json(refused.body)
		for secret in (a1["appointment_id"], SEED_CUSTOMER, OTHER_CUSTOMER):
			self.assertNotIn(secret, body_json)

	def test_verified_contact_without_customer_refused_with_customer_not_linked(self) -> None:
		email = f"{unique('nocust')}@example.test"
		doc = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": "BOOK03",
				"last_name": unique("nocust"),
				"email_ids": [{"email_id": email, "is_primary": 1}],
				"links": [],
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.addCleanup(self.remove_contact, doc.name)
		_sid, anonymous = self.session()
		challenge = self.challenge(anonymous, email)
		complete = self.complete(challenge, self.code_for(challenge))
		self.assertEqual(complete.status, 200, complete.body)
		no_customer = header(complete.message["data"]["session_token"])

		refused = self.call("get_my_appointments", no_customer)
		self.assertRefused(refused, 403, "policy_refused", "customer_not_linked")

	def test_max_date_overflow_refused_as_invalid_request(self) -> None:
		session = self.verified_session()
		overflow = self.call("get_my_appointments", session, {"date": "9999-12-31"})
		self.assertRefused(overflow, 400, "invalid_request", "local_date_invalid")
