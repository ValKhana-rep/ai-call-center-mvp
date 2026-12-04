"""AUTO-02 chunk c: signed after-commit delivery to a REAL local receiver (docs/12 §4, §4.1).

The receiver is an HTTP server thread on 127.0.0.1 in this process (``auto02_support.Receiver``);
the sender is the production ``requests`` POST. Retry delays are proven by driving
``delivery._now`` (no sleeping). Jobs go through Frappe's real ``enqueue(...,
enqueue_after_commit=True)`` run synchronously (``sync_enqueue``). E2E-13, E2E-23, E2E-36 (lost
accepted job -> unknown, no duplicate delivery). Nothing is ever sent to a person (Email Queue).
"""

import hmac
import json
import logging
import time
from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.deferred_insert import save_to_db
from frappe.utils import get_datetime

from ai_call_center import boundary, delivery, events
from ai_call_center.boundary import AI_RECEPTIONIST
from ai_call_center.tests.auto02_support import (
	DELIVERY,
	EVENT_V1_KEYS,
	INJECTED_MARKER,
	RESOLVED,
	TICKET,
	Auto02TestCase,
	Clock,
	Receiver,
	closed_port_url,
	expected_native_event_id,
	expected_signature,
	sync_enqueue,
)
from ai_call_center.tests.auto02_support import unique as auto_unique
from ai_call_center.tests.support import http, unique

RETRY_DELAYS = (10, 60, 300, 900, 3600)  # docs/12 §4, literal
MAX_ATTEMPTS = 6


class DeliveryTestCase(Auto02TestCase):
	def setUp(self) -> None:
		super().setUp()
		self.secret = auto_unique("signing-secret") + "-" + frappe.generate_hash(length=24)
		self.receiver = Receiver().start()
		self.addCleanup(self.receiver.stop)
		# Precondition: no other undelivered event on this site (the scheduler would POST it too).
		frappe.db.rollback()
		open_rows = frappe.db.count(
			DELIVERY, {"delivery_status": ["in", ["pending", "leased", "accepted", "retry_wait", "unknown"]]}
		)
		self.assertEqual(open_rows, 0, "AUTO-02 delivery tests need a site without undelivered events")
		self.auto.configure(self.receiver.url, self.secret, timeout=2)
		self.clock = Clock()
		for context in (self.clock.patch(), sync_enqueue()):
			context.start()
			self.addCleanup(context.stop)

	def resolve_in_process(self, ticket: str) -> str:
		"""Native resolve committed by this connection; the after-commit job runs right after COMMIT."""
		frappe.db.rollback()
		doc = frappe.get_doc(TICKET, ticket)
		doc.status = "Resolved"
		doc.save(ignore_permissions=True)
		frappe.db.commit()
		return self.auto.track(expected_native_event_id(TICKET, ticket, RESOLVED, 1))

	def row(self, event_id: str):
		frappe.db.rollback()
		return frappe.get_doc(DELIVERY, event_id)

	def run_scheduler(self) -> dict:
		return delivery.run_scheduled()

	def assertSigned(self, received, row) -> None:
		timestamp = received.headers["x-ai-timestamp"]
		self.assertRegex(timestamp, r"^\d{10}$")
		self.assertLessEqual(abs(int(time.time()) - int(timestamp)), 300)
		expected = expected_signature(
			"event", self.secret, timestamp, received.body
		)  # the exact received bytes
		self.assertTrue(hmac.compare_digest(received.headers["x-ai-signature"], expected))
		self.assertFalse(  # direction-specific: the outbound signature is not a valid callback signature
			hmac.compare_digest(
				received.headers["x-ai-signature"],
				expected_signature("callback", self.secret, timestamp, received.body),
			)
		)
		self.assertEqual(received.headers["x-ai-event-id"], row.name)
		self.assertEqual(received.body, row.payload.encode("utf-8"))
		self.assertEqual(received.headers["content-type"], "application/json")


class TestSignedDelivery(DeliveryTestCase):
	def test_native_resolve_posts_one_signed_event_after_commit(self) -> None:
		staff = self.staff()
		ticket = self.auto.ticket("signed")
		response = self.resolve_set_value(staff.auth, ticket)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(self.receiver.count(), 1)
		(row,) = self.auto.deliveries(ticket)
		received = self.receiver.requests[0]
		self.assertSigned(received, row)
		body = json.loads(received.body)
		self.assertEqual(set(body), EVENT_V1_KEYS)
		self.assertEqual(
			(body["event_id"], body["event_type"], body["operation_id"]), (row.name, RESOLVED, None)
		)
		self.assertEqual((row.delivery_status, row.attempts, row.execution_id), ("accepted", 1, "exec-1"))
		self.assertEqual(received.headers["x-ai-attempt-id"], row.attempt_id)
		# A tampered body or a different timestamp does not verify (the signature binds both).
		self.assertFalse(
			hmac.compare_digest(
				received.headers["x-ai-signature"],
				expected_signature("event", self.secret, "0", received.body),
			)
		)
		self.assertFalse(
			hmac.compare_digest(
				received.headers["x-ai-signature"],
				expected_signature(
					"event", self.secret, received.headers["x-ai-timestamp"], received.body + b" "
				),
			)
		)

	def test_rollback_sends_nothing(self) -> None:
		staff = self.staff()
		ticket = self.auto.ticket("rollback")

		def fail(name: str) -> None:
			if name == "native_event_recorded":
				raise RuntimeError(INJECTED_MARKER)

		with patch.object(events, "_checkpoint", side_effect=fail):
			response = self.resolve_set_value(staff.auth, ticket)
		self.assertGreaterEqual(response.status, 400, response.body)
		# In-process rollback after staging the event: the after-commit job is discarded as well.
		doc = frappe.get_doc(TICKET, ticket)
		doc.status = "Resolved"
		doc.save(ignore_permissions=True)
		frappe.db.rollback()
		self.run_scheduler()
		self.assertEqual(self.receiver.count(), 0)
		self.assertEqual(self.auto.deliveries(ticket), [])


class TestRetrySchedule(DeliveryTestCase):
	def test_retry_delays_dead_letter_and_source_record_unchanged(self) -> None:
		"""E2E-13: delivery keeps failing; retries follow 10 s, 60 s, 5 min, 15 min, 60 min, then the
		event is dead-lettered after the 6th attempt - and the ticket is never changed by it."""
		self.receiver.default = 503
		ticket = self.auto.ticket("retry")
		start = self.clock.now
		event_id = self.resolve_in_process(ticket)
		frappe.db.rollback()
		ticket_before = frappe.db.get_value(TICKET, ticket, ["status", "modified"], as_dict=True)
		self.assertEqual(self.receiver.count(), 1)
		row = self.row(event_id)
		self.assertEqual((row.delivery_status, row.attempts, row.last_error), ("retry_wait", 1, "http_503"))
		self.assertEqual(get_datetime(row.next_retry_at), start + timedelta(seconds=RETRY_DELAYS[0]))

		for attempt, delay in enumerate(RETRY_DELAYS, start=2):
			due = get_datetime(self.row(event_id).next_retry_at)
			self.assertEqual(due, self.clock.now + timedelta(seconds=delay), attempt)
			self.clock.set(due - timedelta(seconds=1))
			self.run_scheduler()
			self.assertEqual(self.receiver.count(), attempt - 1, f"attempt {attempt} sent early")
			self.clock.set(due)
			self.run_scheduler()
			self.assertEqual(self.receiver.count(), attempt, f"attempt {attempt} not sent when due")
		row = self.row(event_id)
		self.assertEqual(
			(row.delivery_status, row.attempts, row.last_error), ("dead_letter", MAX_ATTEMPTS, "http_503")
		)
		self.assertEqual(len({r.headers["x-ai-attempt-id"] for r in self.receiver.requests}), MAX_ATTEMPTS)
		self.assertEqual({r.headers["x-ai-event-id"] for r in self.receiver.requests}, {event_id})

		self.clock.advance(2 * 86400)
		self.run_scheduler()
		self.assertEqual(self.receiver.count(), MAX_ATTEMPTS)  # nothing after the dead letter
		frappe.db.rollback()
		self.assertEqual(
			frappe.db.get_value(TICKET, ticket, ["status", "modified"], as_dict=True), ticket_before
		)
		audit = frappe.get_all(
			"AI Action Log",
			filters={"target_doctype": DELIVERY, "target_name": event_id},
			fields=["result_code", "outcome", "reason"],
		)
		self.assertEqual(
			[(a.result_code, a.outcome, a.reason) for a in audit], [("dead_letter", "failed", "http_503")]
		)

	def test_connection_refused_is_retried_permanent_4xx_is_dead_lettered(self) -> None:
		self.auto.configure(closed_port_url(), self.secret, timeout=2)
		refused = self.resolve_in_process(self.auto.ticket("refused"))
		row = self.row(refused)
		self.assertEqual((row.delivery_status, row.last_error), ("retry_wait", "connection_refused"))

		self.auto.configure(self.receiver.url, self.secret, timeout=2)
		self.receiver.plan = [400]
		permanent = self.resolve_in_process(self.auto.ticket("permanent"))
		row = self.row(permanent)
		self.assertEqual((row.delivery_status, row.attempts, row.last_error), ("dead_letter", 1, "http_400"))
		self.clock.advance(86400)
		self.receiver.default = 200
		self.run_scheduler()  # the refused one is retried now (due); the dead letter is not
		self.assertEqual(self.row(refused).delivery_status, "accepted")
		self.assertEqual([r.headers["x-ai-event-id"] for r in self.receiver.requests], [permanent, refused])


class TestAcceptedConfirmedAndUnknown(DeliveryTestCase):
	def test_confirmed_delivery_is_never_retried(self) -> None:
		event_id = self.resolve_in_process(self.auto.ticket("confirmed"))
		self.assertEqual(self.row(event_id).delivery_status, "accepted")
		self.clock.advance(121)
		with patch.object(delivery, "execution_status", return_value="delivered"):
			self.run_scheduler()
		self.assertEqual(self.row(event_id).delivery_status, "delivered")
		for _ in range(3):
			self.clock.advance(86400)
			self.run_scheduler()
		self.assertEqual(self.receiver.count(), 1)
		frappe.set_user("Administrator")
		with self.assertRaises(boundary.Conflict):
			delivery.manual_retry(event_id, "operator asked")
		frappe.db.rollback()
		self.assertEqual(self.row(event_id).delivery_status, "delivered")

	def test_lost_accepted_job_becomes_unknown_and_stays_until_reconciled(self) -> None:
		"""E2E-36 (lost job): accepted, no callback -> after 2 minutes the reconcile cannot confirm it
		-> unknown; never re-sent; resolved only by a verified execution status."""
		event_id = self.resolve_in_process(self.auto.ticket("lost"))
		accepted_at = get_datetime(self.row(event_id).accepted_at)
		self.clock.set(accepted_at + timedelta(seconds=119))
		self.run_scheduler()
		self.assertEqual(self.row(event_id).delivery_status, "accepted")
		self.clock.set(accepted_at + timedelta(seconds=120))
		self.run_scheduler()  # execution_status: inconclusive
		row = self.row(event_id)
		self.assertEqual((row.delivery_status, row.last_error), ("unknown", "unconfirmed"))
		for _ in range(3):
			self.clock.advance(86400)
			self.run_scheduler()
		self.assertEqual(self.row(event_id).delivery_status, "unknown")
		self.assertEqual(self.receiver.count(), 1)  # no duplicate delivery
		with patch.object(delivery, "execution_status", return_value="delivered"):
			self.run_scheduler()
		self.assertEqual(self.row(event_id).delivery_status, "delivered")
		self.assertEqual(self.receiver.count(), 1)

	def test_connection_lost_after_send_is_unknown_not_resent(self) -> None:
		self.receiver.plan = ["drop"]
		event_id = self.resolve_in_process(self.auto.ticket("dropped"))
		row = self.row(event_id)
		self.assertEqual((row.delivery_status, row.last_error), ("unknown", "connection_lost"))
		self.clock.advance(86400)
		self.run_scheduler()
		self.assertEqual(self.receiver.count(), 1)
		with patch.object(delivery, "execution_status", return_value="failed"):
			self.run_scheduler()  # verified failure -> back on the retry schedule
		row = self.row(event_id)
		self.assertEqual(row.delivery_status, "retry_wait")
		self.clock.set(get_datetime(row.next_retry_at))
		self.run_scheduler()
		self.assertEqual(self.receiver.count(), 2)
		self.assertEqual(self.row(event_id).delivery_status, "accepted")

	def test_expired_lease_becomes_unknown_and_is_not_resent(self) -> None:
		self.auto.disable_delivery()  # leave the row pending, then lease it like a crashed worker
		event_id = self.resolve_in_process(self.auto.ticket("lease"))
		self.auto.configure(self.receiver.url, self.secret, timeout=2)
		attempt = delivery._claim(event_id)
		self.assertIsNotNone(attempt)
		self.assertIsNone(delivery._claim(event_id))  # a second worker cannot take the lease
		self.clock.advance(61)
		self.run_scheduler()
		row = self.row(event_id)
		self.assertEqual((row.delivery_status, row.last_error), ("unknown", "lease_expired"))
		self.assertEqual(self.receiver.count(), 0)
		# The crashed worker's late outcome cannot overwrite the reconciled state.
		self.assertEqual(delivery._record_outcome(attempt, "accepted", None, "late"), "unknown")


class TestManualRetryAndConsent(DeliveryTestCase):
	def test_authorized_manual_retry_keeps_event_id_with_new_attempt(self) -> None:
		self.receiver.plan = [400]
		event_id = self.resolve_in_process(self.auto.ticket("manual"))
		self.assertEqual(self.row(event_id).delivery_status, "dead_letter")
		agent = self.residue.user("agent-only", ["Agent"], keys=False)
		frappe.set_user(agent.user)
		with self.assertRaises(boundary.Forbidden):
			delivery.manual_retry(event_id, "not allowed")
		frappe.db.rollback()
		frappe.set_user("Administrator")  # generate_keys is System Manager-only
		staff = self.staff()
		frappe.set_user(staff.user)
		with self.assertRaises(boundary.InvalidRequest):
			delivery.manual_retry(event_id, "  ")
		delivery.manual_retry(event_id, "endpoint fixed by operator")
		frappe.db.commit()  # the after-commit job sends the next attempt
		frappe.set_user("Administrator")
		self.assertEqual(self.receiver.count(), 2)
		first, second = self.receiver.requests
		self.assertEqual(first.headers["x-ai-event-id"], second.headers["x-ai-event-id"])
		self.assertEqual(second.headers["x-ai-event-id"], event_id)
		self.assertNotEqual(first.headers["x-ai-attempt-id"], second.headers["x-ai-attempt-id"])
		row = self.row(event_id)
		self.assertEqual((row.delivery_status, row.attempts), ("accepted", 2))
		self.assertSigned(second, row)
		audit = frappe.get_all(
			"AI Action Log",
			filters={"target_name": event_id, "action": delivery.MANUAL_RETRY_AUDIT_ACTION},
			fields=["actor", "reason", "details"],
		)
		self.assertEqual(len(audit), 1)
		self.assertEqual((audit[0].actor, audit[0].reason), (staff.user, "manual_retry"))
		self.assertEqual(json.loads(audit[0].details)["manual_reason"], "endpoint fixed by operator")

	def test_followup_without_consent_sends_nothing_and_is_audited(self) -> None:
		"""E2E-23: a followup.requested event without recorded consent is never POSTed; a durable,
		terminal row (dead_letter / consent_missing) and one AI Action Log row record the decision."""
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		response = http(
			"POST",
			"/api/method/ai_call_center.api.testonly.journal_probe",
			headers={**ai.auth, **self.residue.correlation("consent"), "Idempotency-Key": unique("key")},
			json_body={"title": unique("note")},
		)
		self.assertEqual(response.status, 200, response.body)
		frappe.db.rollback()
		(row,) = frappe.get_all(
			DELIVERY, filters={"operation": response.message["operation_id"]}, fields=["*"]
		)
		self.auto.track(row.name)
		self.assertEqual(
			(row.event_type, row.delivery_status, row.last_error, row.attempts),
			("followup.requested", "dead_letter", "consent_missing", 0),
		)
		audit = frappe.get_all(
			"AI Action Log",
			filters={"target_doctype": DELIVERY, "target_name": row.name},
			fields=["action", "result_code", "outcome", "actor"],
		)
		self.assertEqual(
			[(a.action, a.result_code, a.outcome, a.actor) for a in audit],
			[("automation.event", "consent_missing", "denied", ai.user)],
		)
		self.clock.advance(86400)
		self.run_scheduler()
		self.assertEqual(self.receiver.count(), 0)
		frappe.set_user("Administrator")
		with self.assertRaises(boundary.PolicyRefused):
			delivery.manual_retry(row.name, "operator override")
		frappe.db.rollback()
		self.assertEqual(self.receiver.count(), 0)

		# Positive control: the same event type WITH recorded consent is delivered.
		consented = self.auto.track(auto_unique("consented"))
		events.record_event(
			event_id=consented,
			event_type="followup.requested",
			origin="operation",
			operation=None,
			entity_type="Note",
			entity_id=auto_unique("note"),
			occurred_at=frappe.utils.now_datetime(),
			correlation_id=auto_unique("corr"),
			metadata={"consent": True},
		)
		frappe.db.commit()
		self.assertEqual([r.headers["x-ai-event-id"] for r in self.receiver.requests], [consented])


class TestSecretNeverLeaks(DeliveryTestCase):
	def test_signing_secret_never_in_logs_error_log_audit_rows_or_exceptions(self) -> None:
		since = frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-1)
		records: list[str] = []

		class Capture(logging.Handler):
			def emit(self, record: logging.LogRecord) -> None:
				records.append(record.getMessage())

		capture = Capture(level=logging.DEBUG)
		loggers = [
			logging.getLogger(),
			frappe.logger("ai_call_center.delivery", allow_site=True),
			frappe.logger(),
		]
		for logger in loggers:
			logger.addHandler(capture)
			self.addCleanup(logger.removeHandler, capture)

		self.receiver.plan = [503, "drop", 400]
		ids = [self.resolve_in_process(self.auto.ticket(f"leak-{i}")) for i in range(3)]
		self.auto.configure(closed_port_url(), self.secret, timeout=2)
		ids.append(self.resolve_in_process(self.auto.ticket("leak-refused")))
		# An exception raised inside the HTTP client that carries the secret must not escape or be logged.
		self.auto.configure(self.receiver.url, self.secret, timeout=2)
		with patch.object(delivery.requests, "post", side_effect=RuntimeError(f"boom {self.secret}")):
			ids.append(self.resolve_in_process(self.auto.ticket("leak-exception")))
			self.assertIsNone(delivery.deliver(ids[-1]))  # never raises
		self.assertIn("Endpoint(<redacted>)", repr(delivery.endpoint()))

		save_to_db()
		frappe.db.commit()
		haystack = {
			"logs": records,
			"error_log": frappe.get_all("Error Log", filters={"creation": [">=", since]}, fields=["*"]),
			"audit": frappe.get_all("AI Action Log", filters={"creation": [">=", since]}, fields=["*"]),
			"deliveries": frappe.get_all(DELIVERY, filters={"name": ["in", ids]}, fields=["*"]),
			"received_headers": [r.headers for r in self.receiver.requests],
			"received_bodies": [r.body.decode() for r in self.receiver.requests],
		}
		dump = frappe.as_json(haystack)
		self.assertTrue(haystack["deliveries"])
		self.assertNotIn(self.secret, dump)
		self.assertNotIn(self.secret[-24:], dump)
