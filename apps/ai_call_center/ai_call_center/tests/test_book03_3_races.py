"""BOOK-03 chunk 3: real two-connection races for the booking tools (OC-4 native-vs-tool and tool-vs-tool,
concurrent same-key duplicate; E-13 under ``innodb_snapshot_isolation`` OFF and ON).

Every racer is a real request (or a native write) on its own DB connection. The first racer is parked
INSIDE its transaction - after its Appointment write, before commit, still holding the native capacity
lock - by the journal's ``_checkpoint("domain_written")`` seam (or, for a native writer, by an explicit
wait); the second racer is started and the test waits until it blocks on that lock, so its read view
predates the winner's commit. The session isolation setting is applied to every HTTP request through the
first ``before_request`` statement, so the MariaDB 1020 path ("Record has changed since last read",
``QueryDeadlockError``) is exercised deliberately under ON and the native capacity refusal under OFF;
both must end as the retryable 409 ``slot_no_longer_available`` with nothing written.
"""

from __future__ import annotations

import contextvars
import datetime
import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import frappe

from ai_call_center import boundary, journal, sessions
from ai_call_center.tests.support import SITE, Response, start_http, unique
from ai_call_center.tests.test_book03_3_tools import BASE, BookingToolsTestCase, slot_id
from ai_call_center.tests.test_book03_capacity import (
	CAPACITY_ERROR,
	RaceDiagnostics,
	appointment,
	global_snapshot_isolation,
	isolation_settings,
)

CAPACITY_WAIT = "%Appointment Booking Settings%FOR UPDATE%"
SESSION_WAIT = "%tabAI Session%FOR UPDATE%"


class Hold:
	"""Park the first request that reaches journal checkpoint ``at`` until released."""

	def __init__(self, at: str = "domain_written") -> None:
		self.at = at
		self.reached = threading.Event()
		self.release = threading.Event()
		self._lock = threading.Lock()
		self._used = False

	def __call__(self, name: str) -> None:
		if name != self.at:
			return
		with self._lock:
			if self._used:
				return
			self._used = True
		self.reached.set()
		self.release.wait(60)


@contextmanager
def snapshot_isolation(setting: str | None) -> Iterator[None]:
	"""Apply ``innodb_snapshot_isolation`` to every HTTP request's connection (first statement)."""
	if setting is None:
		yield
		return
	original = boundary.before_request

	def before_request() -> None:
		frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {setting}")
		original()

	with patch.object(boundary, "before_request", before_request):
		yield


def wait_for_lock_waiter(pattern: str) -> None:
	"""Until another connection waits on a locking read matching ``pattern``."""
	deadline = time.monotonic() + 15
	while time.monotonic() < deadline:
		frappe.db.rollback()
		waiting = frappe.db.sql(
			"""SELECT COUNT(*) FROM information_schema.PROCESSLIST
			WHERE INFO LIKE %s AND ID != CONNECTION_ID()""",
			(pattern,),
		)[0][0]
		if waiting:
			return
		time.sleep(0.1)
	time.sleep(2)  # processlist not visible to this user: fall back to a fixed wait


def finish(thread: threading.Thread, box: dict[str, Any]) -> Response:
	thread.join(120)
	if "error" in box:
		raise box["error"]
	return box["response"]


class BookingRaceTestCase(BookingToolsTestCase):
	def setUp(self) -> None:
		super().setUp()
		# Under snapshot isolation ON the native Desk loser can fail with MariaDB 1020 on `tabSeries`, which
		# Frappe records as an Error Log diagnostic; the exact identities are captured and dropped (chunk 1's
		# mechanism) so the site-wide residue gate stays empty.
		self.diagnostics = RaceDiagnostics()
		self.addCleanup(self.diagnostics.drop)

	def start_call(
		self, name: str, session: dict[str, str], body: dict[str, Any], *, key: str | None = None
	) -> tuple[threading.Thread, dict[str, Any]]:
		headers = {
			**self.ai.auth,
			**session,
			**self.residue.correlation(name),
			"Idempotency-Key": key or unique("key"),
		}
		return start_http("POST", BASE + name, headers=headers, json_body=body)

	@staticmethod
	def expected_loser_reason(setting: str | None) -> str:
		effective = setting or global_snapshot_isolation()
		# ON: the loser's read view predates the winner's commit -> MariaDB 1020 (QueryDeadlockError);
		# OFF: the loser sees the winner's row -> the native capacity refusal (pre-check under the lock).
		return "booking_concurrent_conflict" if effective == "ON" else "slot_capacity_full"

	def assert_conflict(self, response: Response, setting: str | None) -> None:
		message = self.assertError(response, 409, "slot_no_longer_available")
		self.assertTrue(message["retryable"])
		row = self.denial(response)
		self.assertEqual((row.outcome, row.reason), ("conflict", self.expected_loser_reason(setting)))


class TestToolRaces(BookingRaceTestCase):
	def test_tool_vs_tool_for_the_last_place_books_exactly_one(self) -> None:
		for setting in isolation_settings():
			with self.subTest(snapshot_isolation=setting):
				first, second = self.verified_session(), self.verified_session()
				start = next(self.slots)
				tokens = [self.confirmed(s, action="book", slot_id=slot_id(start)) for s in (first, second)]
				hold = Hold()
				with snapshot_isolation(setting), patch.object(journal, "_checkpoint", hold):
					winner = self.start_call(
						"book", first, {"slot_id": slot_id(start), "confirmation_token": tokens[0]}
					)
					self.assertTrue(hold.reached.wait(60), "winner never reached its write")
					loser = self.start_call(
						"book", second, {"slot_id": slot_id(start), "confirmation_token": tokens[1]}
					)
					wait_for_lock_waiter(CAPACITY_WAIT)
					hold.release.set()
					won, lost = finish(*winner), finish(*loser)
				self.assertEqual(won.status, 200, won.body)
				self.assert_conflict(lost, setting)
				rows = self.booked_at(start)
				self.assertEqual([r.name for r in rows], [won.message["data"]["appointment_id"]])
				self.assertEqual(self.confirmation_rows(second)[0].status, "confirmed")  # not consumed
				# Retrying the loser now meets the native capacity check: still no overbooking.
				retry = self.call(
					"book", second, {"slot_id": slot_id(start), "confirmation_token": tokens[1]}
				)
				message = self.assertError(retry, 409, "slot_no_longer_available")
				self.assertTrue(message["retryable"])
				self.assertEqual(len(self.booked_at(start)), 1)

	def test_concurrent_same_key_duplicate_gets_the_stored_result_one_appointment(self) -> None:
		for setting in isolation_settings():
			with self.subTest(snapshot_isolation=setting):
				session = self.verified_session()
				start = next(self.slots)
				token = self.confirmed(session, action="book", slot_id=slot_id(start))
				key = unique("key")
				body = {"slot_id": slot_id(start), "confirmation_token": token}
				hold = Hold()
				with snapshot_isolation(setting), patch.object(journal, "_checkpoint", hold):
					first = self.start_call("book", session, body, key=key)
					self.assertTrue(hold.reached.wait(60))
					duplicate = self.start_call("book", session, body, key=key)
					wait_for_lock_waiter(SESSION_WAIT)  # the duplicate waits on the bound session row
					hold.release.set()
					a, b = finish(*first), finish(*duplicate)
				self.assertEqual((a.status, b.status), (200, 200), (a.body, b.body))
				self.assertEqual(a.message["operation_id"], b.message["operation_id"])
				self.assertEqual(a.message["data"], b.message["data"])
				self.assertEqual(len(self.booked_at(start)), 1)
				self.assertEqual(len([op for op in self.ops("booking.book") if op.idempotency_key == key]), 1)


class TestNativeVsToolRace(BookingRaceTestCase):
	"""OC-4: a staff Desk booking and an AI ``book`` for the same last place - exactly one succeeds."""

	def test_tool_holds_the_last_place_and_desk_savedocs_loses(self) -> None:
		staff = self.residue.user("book03-staff", ["Sales User"])
		for setting in isolation_settings():
			with self.subTest(snapshot_isolation=setting):
				session = self.verified_session()
				start = next(self.slots)
				token = self.confirmed(session, action="book", slot_id=slot_id(start))
				desk_doc = {
					**appointment(start, f"desk-{setting}"),
					"__islocal": 1,
					"name": "new-appointment-1",
				}
				hold = Hold()
				with (
					snapshot_isolation(setting),
					patch.object(journal, "_checkpoint", hold),
					self.diagnostics.capture(),
				):
					tool = self.start_call(
						"book", session, {"slot_id": slot_id(start), "confirmation_token": token}
					)
					self.assertTrue(hold.reached.wait(60))
					desk = start_http(
						"POST",
						"/api/method/frappe.desk.form.save.savedocs",
						headers={**staff.auth, **self.residue.correlation("desk")},
						data={"doc": json.dumps(desk_doc), "action": "Save"},
						on_worker=self.diagnostics.workers.adopt,
					)
					wait_for_lock_waiter(CAPACITY_WAIT)
					hold.release.set()
					won, lost = finish(*tool), finish(*desk)
				self.diagnostics.drop()
				self.assertEqual(won.status, 200, won.body)
				self.assertNotEqual(lost.status, 200, lost.body)
				if (setting or global_snapshot_isolation()) != "ON":
					self.assertEqual(lost.status, 417, lost.body)
					self.assertIn(CAPACITY_ERROR, json.dumps(lost.body))
				rows = self.booked_at(start)
				self.assertEqual([r.name for r in rows], [won.message["data"]["appointment_id"]])

	def test_native_holds_the_last_place_and_the_tool_gets_the_retryable_conflict(self) -> None:
		site, sites_path = SITE(), frappe.local.sites_path
		for setting in isolation_settings():
			with self.subTest(snapshot_isolation=setting):
				session = self.verified_session()
				start = next(self.slots)
				token = self.confirmed(session, action="book", slot_id=slot_id(start))
				holding, release = threading.Event(), threading.Event()
				result: dict[str, Any] = {}

				def native(
					setting: str | None = setting,
					start: datetime.datetime = start,
					result: dict[str, Any] = result,
					holding: threading.Event = holding,
					release: threading.Event = release,
				) -> None:
					frappe.init(site, sites_path=sites_path)
					frappe.connect()
					frappe.set_user("Administrator")
					try:
						if setting:
							frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {setting}")
						doc = frappe.get_doc(appointment(start, f"native-{setting}"))
						doc.insert()  # native controller: capacity lock, overlap check, Event
						holding.set()
						release.wait(60)
						frappe.db.commit()
						result["name"] = doc.name
					except BaseException as exc:
						result["error"] = exc
						holding.set()
						frappe.db.rollback()
					finally:
						frappe.destroy()

				holder = threading.Thread(target=native, context=contextvars.Context())
				holder.start()
				self.assertTrue(holding.wait(60))
				self.assertNotIn("error", result, result)
				with snapshot_isolation(setting):
					tool = self.start_call(
						"book", session, {"slot_id": slot_id(start), "confirmation_token": token}
					)
					wait_for_lock_waiter(CAPACITY_WAIT)
					release.set()
					holder.join(60)
					lost = finish(*tool)
				self.assertNotIn("error", result, result)
				self.assert_conflict(lost, setting)
				self.assertEqual([r.name for r in self.booked_at(start)], [result["name"]])
				self.assertEqual(self.confirmation_rows(session)[0].status, "confirmed")  # not consumed
				self.assertEqual(self.ops("booking.book"), [])


class TestVerificationExpiresWhileWaiting(BookingRaceTestCase):
	"""R2: a first-claim write that passed the early verification check waits on the capacity lock while the
	verification's absolute window ends. A real two-connection race: the test connection holds the native
	capacity lock, the request blocks on it, the window ends, the lock is released."""

	def prepare(self, name: str, session: dict[str, str]) -> dict[str, Any]:
		start = self.slot_start = next(self.slots)
		if name == "book":
			token = self.confirmed(session, action="book", slot_id=slot_id(start))
			return {"slot_id": slot_id(start), "confirmation_token": token}
		made = self.book_ok(session, start)
		if name == "reschedule":
			later = next(self.slots)
			token = self.confirmed(
				session,
				action="reschedule",
				slot_id=slot_id(later),
				appointment_id=made["appointment_id"],
				expected_version=made["version"],
			)
			return {
				"appointment_id": made["appointment_id"],
				"new_slot_id": slot_id(later),
				"expected_version": made["version"],
				"confirmation_token": token,
			}
		token = self.confirmed(
			session,
			action="cancel",
			appointment_id=made["appointment_id"],
			expected_version=made["version"],
			reason="test",
		)
		return {
			"appointment_id": made["appointment_id"],
			"expected_version": made["version"],
			"confirmation_token": token,
			"reason": "test",
		}

	@staticmethod
	def hold_capacity() -> tuple[threading.Event, threading.Event]:
		"""Hold the native capacity lock (``lock_booking_capacity``) on its own connection until released."""
		site, sites_path = SITE(), frappe.local.sites_path
		locked, release = threading.Event(), threading.Event()

		def run() -> None:
			from erpnext.crm.doctype.appointment.appointment import lock_booking_capacity

			frappe.init(site, sites_path=sites_path)
			frappe.connect()
			frappe.set_user("Administrator")
			try:
				lock_booking_capacity()
				locked.set()
				release.wait(120)
			finally:
				frappe.db.rollback()
				frappe.destroy()

		threading.Thread(target=run, context=contextvars.Context()).start()
		return locked, release

	def test_a_verification_that_ends_while_waiting_on_the_capacity_lock_is_refused(self) -> None:
		for name in ("book", "reschedule", "cancel"):
			with self.subTest(method=name):
				session = self.verified_session()
				body = self.prepare(name, session)
				frappe.db.rollback()
				expires = sessions.utcnow() + datetime.timedelta(seconds=12)  # AI Session: naive UTC
				frappe.db.sql(
					"UPDATE `tabAI Session` SET verification_expires_at = %s WHERE name = %s",
					(expires, self.session_name(session)),
				)
				frappe.db.commit()
				locked, release = self.hold_capacity()
				self.assertTrue(locked.wait(30))
				key = unique("key")
				try:
					call = self.start_call(name, session, body, key=key)
					wait_for_lock_waiter(CAPACITY_WAIT)  # the request passed the early check and waits
					self.assertTrue(call[0].is_alive())
					while sessions.utcnow() < expires + datetime.timedelta(seconds=1):
						time.sleep(0.5)
				finally:
					release.set()  # release the capacity lock
				response = finish(*call)
				self.assertRefused(response, 403, "policy_refused", "verification_required")
				rows = self.confirmation_rows(session)
				self.assertEqual(rows[-1].status, "confirmed")  # not consumed
				self.assertIsNone(rows[-1].consumed_by_operation)
				if name == "book":
					self.assertEqual(self.booked_at(self.slot_start), [])  # nothing was created
				repeat = self.call(name, session, body, key=key)  # later same-key repeat: refused too
				self.assertRefused(repeat, 403, "policy_refused", "verification_required")
