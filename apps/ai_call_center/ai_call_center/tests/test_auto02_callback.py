"""AUTO-02 chunk d: signed inbound delivery callback and the ``ai-automation`` read surface
(docs/12 §2, §2.1, §4, §4.1; OC-16(b)-(d), OC-17; E2E-13, E2E-23, E2E-36).

Every callback is a real HTTP request through Frappe's WSGI application (``tests/support.http``);
its signature is computed here from the docs/12 §4.1 formula (``auto02_support.expected_signature``,
never production code) over the exact bytes sent. Events are produced by the chunk b/c path (a
native ``ticket.resolved`` POSTed to the real 127.0.0.1 receiver), so ``attempt_id`` and
``execution_id`` are the values n8n would have seen on the wire. Nothing is sent to a person
(``Email Queue`` unchanged after every test, ``Auto02TestCase``).
"""

import hashlib
import hmac
import json
import logging
import secrets
import time
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import frappe
from frappe.deferred_insert import save_to_db
from frappe.utils import get_datetime

import ai_call_center.api.kb  # REGISTRY must hold every covered method
import ai_call_center.api.testonly
import ai_call_center.api.ticket
from ai_call_center import boundary, delivery, seeding, sessions
from ai_call_center.api import automation
from ai_call_center.tests.auto02_support import (
	DELIVERY,
	EVENT_V1_KEYS,
	RESOLVED,
	TICKET,
	Auto02TestCase,
	Clock,
	Receiver,
	expected_native_event_id,
	expected_signature,
	sync_enqueue,
)
from ai_call_center.tests.auto02_support import unique as auto_unique
from ai_call_center.tests.kb_tkt2_support import TicketResidue
from ai_call_center.tests.kb_tkt2_support import tool as raw_tool
from ai_call_center.tests.support import (
	NATIVE_MCP_REFUSED,
	Principal,
	http,
	in_new_connection,
	reset_ai_request_state,
	start_http,
	unique,
	website_assets_manifest,
)
from ai_call_center.tests.test_sec02h_request_gate import calls, dispatchers

# docs/12 literals (E-14: never production constants)
AI_AUTOMATION = "AI Automation"
AI_RECEPTIONIST = "AI Receptionist"
SEEDED_AUTOMATION_USER = "ai-automation@example.test"
CALLBACK = "ai_call_center.api.automation.delivery_callback"
GET_EVENT = "ai_call_center.api.automation.get_event"
CALLBACK_PATH = f"/api/method/{CALLBACK}"
GET_EVENT_PATH = f"/api/method/{GET_EVENT}"
SKEW_SECONDS = 300
FIRST_RETRY_DELAY = 10
UNRESOLVED = "(unresolved)"
ERROR_KEYS = {"status", "code", "correlation_id", "retryable"}
OPEN_STATES = ["pending", "leased", "accepted", "retry_wait", "unknown"]
_DEFAULT: Any = object()


def canonical(fields: dict[str, Any]) -> bytes:
	return json.dumps(fields, sort_keys=True, separators=(",", ":")).encode("utf-8")


def random_hex(length: int) -> str:
	return secrets.token_hex(length // 2)


class CallbackTestCase(Auto02TestCase):
	def setUp(self) -> None:
		super().setUp()
		self.secret = auto_unique("cb-secret") + "-" + frappe.generate_hash(length=24)
		self.receiver = Receiver().start()
		self.addCleanup(self.receiver.stop)
		frappe.db.rollback()
		open_rows = frappe.db.count(DELIVERY, {"delivery_status": ["in", OPEN_STATES]})
		self.assertEqual(open_rows, 0, "AUTO-02 callback tests need a site without undelivered events")
		self.auto.configure(self.receiver.url, self.secret, timeout=2)
		self.clock = Clock()
		for context in (self.clock.patch(), sync_enqueue()):
			context.start()
			self.addCleanup(context.stop)
		self.n8n = self.residue.user("automation", [AI_AUTOMATION])

	# --- fixtures ---------------------------------------------------------------------------------

	def resolve(self, label: str) -> str:
		"""A native resolve committed here; with delivery enabled the after-commit job POSTs it."""
		ticket = self.auto.ticket(label)
		frappe.db.rollback()
		doc = frappe.get_doc(TICKET, ticket)
		doc.status = "Resolved"
		doc.save(ignore_permissions=True)
		frappe.db.commit()
		return self.auto.track(expected_native_event_id(TICKET, ticket, RESOLVED, 1))

	def sent(self, label: str = "cb") -> Any:
		return self.row(self.resolve(label))

	def unsent(self, label: str) -> Any:
		"""A ``pending`` row that was never put on the wire (delivery disabled, attempts 0)."""
		self.auto.disable_delivery()
		event_id = self.resolve(label)
		self.auto.configure(self.receiver.url, self.secret, timeout=2)
		row = self.row(event_id)
		self.assertEqual((row.delivery_status, row.attempts), ("pending", 0))
		return row

	def row(self, event_id: str) -> Any:
		frappe.db.rollback()
		return frappe.get_doc(DELIVERY, event_id)

	def state(self, event_id: str) -> tuple:
		row = self.row(event_id)
		return (
			row.delivery_status,
			row.attempts,
			row.attempt_id,
			row.execution_id,
			row.last_error,
			str(row.modified),
		)

	def total_events(self) -> int:
		frappe.db.rollback()
		return frappe.db.count(DELIVERY)

	# --- requests ---------------------------------------------------------------------------------

	def fields(self, row: Any, outcome: str = "delivered", **overrides: Any) -> dict[str, Any]:
		fields = {
			"event_id": row.name,
			"execution_id": row.execution_id or "exec-late",
			"attempt_id": row.attempt_id,
			"outcome": outcome,
			**overrides,
		}
		return {k: v for k, v in fields.items() if v is not None}

	def auth_headers(self, principal: Any) -> dict[str, str]:
		if principal is _DEFAULT:
			return self.n8n.auth
		if isinstance(principal, Principal):
			return principal.auth
		return dict(principal or {})

	def post(
		self,
		body: dict[str, Any] | bytes,
		*,
		principal: Any = _DEFAULT,
		secret: str | None = None,
		timestamp: str | None = None,
		signature: str | None = None,
		path: str = CALLBACK_PATH,
		content_type: str = "application/json",
		label: str = "cb",
	) -> tuple[Any, str]:
		"""POST ``body`` (dict -> canonical JSON bytes) signed per docs/12 §4.1; an empty ``timestamp``
		or ``signature`` omits that header."""
		raw = body if isinstance(body, bytes) else canonical(body)
		ts = str(int(time.time())) if timestamp is None else timestamp
		sig = (
			expected_signature("callback", secret or self.secret, ts, raw) if signature is None else signature
		)
		corr = self.residue.correlation(label)
		headers = {**self.auth_headers(principal), **corr}
		if ts:
			headers["X-AI-Timestamp"] = ts
		if sig:
			headers["X-AI-Signature"] = sig
		response = http("POST", path, headers=headers, data=raw.decode("utf-8"), content_type=content_type)
		return response, corr["X-Correlation-ID"]

	def get_event(self, event_id: str, *, principal: Any = _DEFAULT, label: str = "read") -> tuple[Any, str]:
		corr = self.residue.correlation(label)
		response = http(
			"GET",
			GET_EVENT_PATH,
			headers={**self.auth_headers(principal), **corr},
			query={"event_id": event_id},
		)
		return response, corr["X-Correlation-ID"]

	# --- assertions -------------------------------------------------------------------------------

	def assertEnvelope(self, response: Any, status: int, code: str) -> dict:
		self.assertEqual(response.status, status, response.body)
		self.assertEqual(set(response.body), {"message"}, response.body)
		message = response.message
		self.assertEqual(set(message), ERROR_KEYS, message)
		self.assertEqual(message["code"], code, message)
		self.assertEqual(response.headers.get("X-Correlation-ID"), message["correlation_id"])
		return message

	def assertRejected(
		self,
		response: Any,
		correlation_id: str,
		status: int,
		code: str,
		*,
		reason: str | tuple[str, ...] | None = None,
		actor: str | None = None,
		action: str | None = None,
		event_id: str | None = None,
		before: tuple | None = None,
		events_before: int | None = None,
	) -> Any:
		self.assertEnvelope(response, status, code)
		rows = self.residue.audit_by_correlation(correlation_id)
		self.assertEqual(len(rows), 1, rows)  # exactly one durable row, written after the rollback
		row = rows[0]
		self.assertEqual(row.result_code, code, row)
		self.assertIn(row.outcome, ("denied", "conflict", "failed"), row)
		if isinstance(reason, tuple):
			self.assertIn(row.reason, reason, row)
		elif reason is not None:
			self.assertEqual(row.reason, reason, row)
		if actor is not None:
			self.assertEqual(row.actor, actor, row)
		if action is not None:
			self.assertEqual(row.action, action, row)
		if event_id is not None and before is not None:
			self.assertEqual(self.state(event_id), before, "a rejected callback changed the delivery")
		if events_before is not None:
			self.assertEqual(self.total_events(), events_before, "a rejected callback created an event")
		return row

	def assertOk(self, response: Any, data: dict) -> None:
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(set(response.message), {"status", "correlation_id", "data"}, response.body)
		self.assertEqual(response.message["status"], "ok")
		self.assertEqual(response.message["data"], data)


class TestPrincipal(CallbackTestCase):
	def test_seeded_automation_principal_is_minimal_and_idempotent(self) -> None:
		"""(a): service user with role AI Automation only, Website User (no Desk), no seeded API key,
		no DocType permission for the role; re-seeding leaves the user untouched."""
		frappe.db.rollback()
		user = frappe.db.get_value(
			"User", SEEDED_AUTOMATION_USER, ["enabled", "user_type", "api_key", "modified"], as_dict=True
		)
		self.assertEqual((user.enabled, user.user_type), (1, "Website User"))
		self.assertFalse(user.api_key)
		roles = frappe.get_all(
			"Has Role", filters={"parent": SEEDED_AUTOMATION_USER, "parenttype": "User"}, pluck="role"
		)
		self.assertEqual(roles, [AI_AUTOMATION])
		self.assertEqual(frappe.db.get_value("Role", AI_AUTOMATION, "desk_access"), 0)
		self.assertEqual(frappe.get_all("DocPerm", filters={"role": AI_AUTOMATION}), [])
		self.assertEqual(frappe.get_all("Custom DocPerm", filters={"role": AI_AUTOMATION}), [])
		seeding.seed()  # after_migrate: insert-if-missing
		frappe.db.rollback()
		self.assertEqual(
			str(frappe.db.get_value("User", SEEDED_AUTOMATION_USER, "modified")), str(user.modified)
		)


class TestValidCallback(CallbackTestCase):
	def test_valid_callback_moves_accepted_to_delivered_once(self) -> None:
		row = self.sent("valid")
		self.assertEqual((row.delivery_status, row.execution_id), ("accepted", "exec-1"))
		events_before = self.total_events()
		response, corr = self.post(self.fields(row, provider_ref="n8n-run-1"))
		self.assertOk(response, {"accepted": True, "delivery_status": "delivered"})
		after = self.row(row.name)
		self.assertEqual(
			(after.delivery_status, after.attempts, after.attempt_id), ("delivered", 1, row.attempt_id)
		)
		self.assertEqual(get_datetime(after.completion_at), self.clock.now)
		audit = self.residue.audit_by_correlation(corr)
		self.assertEqual(
			[(a.action, a.result_code, a.outcome, a.reason, a.target_doctype, a.target_name) for a in audit],
			[(CALLBACK, "applied", "success", "callback_applied", DELIVERY, row.name)],
		)
		self.assertEqual(audit[0].actor, self.n8n.user)
		self.assertEqual(json.loads(audit[0].details)["provider_ref"], "n8n-run-1")
		# Bookkeeping only (OC-16(b)): no new event, no AI Operation, no re-send, ticket untouched.
		self.assertEqual(self.total_events(), events_before)
		self.assertEqual(frappe.db.count("AI Operation", {"principal_id": self.n8n.user}), 0)
		self.clock.advance(86400)
		delivery.run_scheduled()
		self.assertEqual(self.receiver.count(), 1)
		self.assertEqual(self.row(row.name).delivery_status, "delivered")

	def test_failure_outcomes_follow_the_state_machine_and_never_touch_the_ticket(self) -> None:
		"""E2E-13: a failure reported by n8n is visible on the delivery; the ticket is unchanged."""
		retry = self.sent("retryable")
		sent_before = self.receiver.count()
		response, _ = self.post(self.fields(retry, "retryable_failure", error_code="n8n.http_503"))
		self.assertOk(response, {"accepted": True, "delivery_status": "retry_wait"})
		row = self.row(retry.name)
		self.assertEqual(row.last_error, "callback_retryable_failure")
		self.assertEqual(
			get_datetime(row.next_retry_at), self.clock.now + timedelta(seconds=FIRST_RETRY_DELAY)
		)
		self.assertEqual(self.receiver.count(), sent_before)  # the callback itself never sends

		permanent = self.sent("permanent")
		frappe.db.rollback()
		ticket_before = frappe.db.get_value(TICKET, permanent.entity_id, ["status", "modified"], as_dict=True)
		response, _ = self.post(self.fields(permanent, "permanent_failure"))
		self.assertOk(response, {"accepted": True, "delivery_status": "dead_letter"})
		self.assertEqual(self.row(permanent.name).last_error, "callback_permanent_failure")
		frappe.db.rollback()
		self.assertEqual(
			frappe.db.get_value(TICKET, permanent.entity_id, ["status", "modified"], as_dict=True),
			ticket_before,
		)
		audit = frappe.get_all(
			"AI Action Log",
			filters={"target_doctype": DELIVERY, "target_name": permanent.name},
			fields=["action", "result_code"],
		)
		self.assertEqual(
			sorted((a.action, a.result_code) for a in audit),
			sorted([("automation.delivery", "dead_letter"), (CALLBACK, "applied")]),
		)

		unknown = self.sent("unknown")
		response, _ = self.post(self.fields(unknown, "unknown"))
		self.assertOk(response, {"accepted": True, "delivery_status": "unknown"})
		self.assertEqual(self.row(unknown.name).last_error, "callback_unknown")


class TestSignature(CallbackTestCase):
	def test_forged_missing_tampered_and_stale_signatures_are_rejected(self) -> None:
		row = self.sent("sig")
		before, events_before = self.state(row.name), self.total_events()
		body = canonical(self.fields(row))
		other = canonical(self.fields(row, "permanent_failure"))
		now = str(int(time.time()))
		cases: tuple[tuple[str, dict[str, str], str], ...] = (
			("forged", {"secret": "f" * 48}, "signature_invalid"),
			(
				"tampered",
				{"signature": expected_signature("callback", self.secret, now, other)},
				"signature_invalid",
			),
			(
				"other-timestamp",
				{"signature": expected_signature("callback", self.secret, str(int(now) - 10), body)},
				"signature_invalid",
			),
			(
				"unversioned",
				{"signature": expected_signature("callback", self.secret, now, body).removeprefix("v1=")},
				"signature_invalid",
			),
			(
				"event-direction",
				{"signature": expected_signature("event", self.secret, now, body)},
				"signature_invalid",
			),
			("non-ascii", {"signature": "v1=é" + "0" * 63}, "signature_invalid"),
			("missing-signature", {"signature": ""}, "signature_missing"),
			("missing-timestamp", {"timestamp": ""}, "signature_missing"),
			("stale", {"timestamp": str(int(now) - SKEW_SECONDS - 5)}, "timestamp_stale"),
			("future", {"timestamp": str(int(now) + SKEW_SECONDS + 5)}, "timestamp_stale"),
			("not-a-number", {"timestamp": "12a4"}, "timestamp_invalid"),
		)
		for label, kwargs, reason in cases:
			response, corr = self.post(body, label=label, **{"timestamp": now, **kwargs})
			self.assertRejected(
				response,
				corr,
				401,
				"unauthenticated",
				reason=reason,
				actor=self.n8n.user,
				action=CALLBACK,
				event_id=row.name,
				before=before,
				events_before=events_before,
			)
		# Control: inside the window and correctly signed, the same body is applied.
		response, _ = self.post(body, timestamp=str(int(time.time()) - SKEW_SECONDS + 20))
		self.assertOk(response, {"accepted": True, "delivery_status": "delivered"})

	def test_no_configured_signing_secret_fails_closed(self) -> None:
		"""docs/12 §4.1: with no signing secret there is nothing to verify with: 401
		``signature_unverifiable`` (after the header and timestamp checks), nothing applied. The row is
		deleted directly because ``delivery.configure(signing_secret=None)`` keeps the stored secret."""
		row = self.sent("unverifiable")
		before, events_before = self.state(row.name), self.total_events()
		frappe.db.sql(
			"DELETE FROM `__Auth` WHERE doctype = %s AND name = %s AND fieldname = 'signing_secret'",
			(delivery.SETTINGS_DOCTYPE, delivery.SETTINGS_DOCTYPE),
		)
		frappe.db.commit()
		self.assertIsNone(delivery.signing_secret())
		response, corr = self.post(self.fields(row), label="unverifiable")
		self.assertRejected(
			response,
			corr,
			401,
			"unauthenticated",
			reason="signature_unverifiable",
			actor=self.n8n.user,
			action=CALLBACK,
			event_id=row.name,
			before=before,
			events_before=events_before,
		)

	def test_wrong_principals_are_refused_even_with_a_valid_signature(self) -> None:
		row = self.sent("principal")
		before, events_before = self.state(row.name), self.total_events()
		receptionist = self.residue.user("receptionist", [AI_RECEPTIONIST])  # also the trusted runtime
		staff = self.residue.user("staff", ["Agent", "System Manager"])
		wrong_secret = {"Authorization": f"token {self.n8n.api_key}:wrong-secret"}
		cases = (
			(receptionist, 403, "forbidden", "role_missing", receptionist.user),
			(staff, 403, "forbidden", "role_missing", staff.user),
			(self.auto.admin_auth(), 403, "forbidden", "administrator_not_ai_principal", "Administrator"),
			(None, 401, "unauthenticated", "no_credentials", "Guest"),  # valid HMAC, no principal
			(wrong_secret, 401, "unauthenticated", "credential_rejected", "Guest"),
		)
		for principal, status, code, reason, actor in cases:
			response, corr = self.post(self.fields(row), principal=principal)
			self.assertRejected(
				response,
				corr,
				status,
				code,
				reason=reason,
				actor=actor,
				action=CALLBACK,
				event_id=row.name,
				before=before,
				events_before=events_before,
			)
		response, _ = self.post(self.fields(row))
		self.assertOk(response, {"accepted": True, "delivery_status": "delivered"})

	def test_malformed_non_json_and_unsigned_shapes_are_rejected(self) -> None:
		"""E-01/E-02: a malformed JSON body is rejected by Frappe before any hook (DataError) and still
		enveloped + audited; non-JSON, duplicate-key, oversized and invalid-field bodies are refused."""
		row = self.sent("shape")
		before, events_before = self.state(row.name), self.total_events()
		fields = self.fields(row)
		ordered = ",".join(f'"{k}":"{v}"' for k, v in sorted(fields.items()))
		duplicate = ("{" + ordered + f',"outcome":"{fields["outcome"]}"' + "}").encode()
		padded = canonical(fields)[:-1] + b" " * 5000 + b"}"
		urlencoded = "&".join(f"{k}={v}" for k, v in fields.items()).encode()
		json_type = "application/json"
		cases: tuple[tuple[bytes, str, Any], ...] = (
			(b'{"event_id": ', json_type, None),
			(urlencoded, "application/x-www-form-urlencoded", "content_type"),
			# orjson in make_form_dict keeps the last value; the method's own parse refuses duplicates.
			(duplicate, json_type, ("duplicate_key", "framework_DataError")),
			(padded, json_type, "body_too_large"),
			(canonical({**fields, "delivery_status": "delivered"}), json_type, "unknown_field"),
			(canonical({**fields, "outcome": "done"}), json_type, "field_value"),
			(canonical({k: v for k, v in fields.items() if k != "execution_id"}), json_type, "missing_field"),
		)
		for raw, content_type, reason in cases:
			response, corr = self.post(raw, content_type=content_type, label="shape")
			self.assertRejected(
				response,
				corr,
				400,
				"invalid_request",
				reason=reason,
				action=CALLBACK,
				event_id=row.name,
				before=before,
				events_before=events_before,
			)


class TestDedupeAndStaleness(CallbackTestCase):
	def test_replayed_and_duplicate_callbacks_transition_exactly_once(self) -> None:
		"""E2E-36 (duplicate): a byte-identical replay and a re-sent duplicate are acknowledged
		idempotently without a second transition; a contradicting outcome is a stale transition."""
		row = self.sent("replay")
		events_before = self.total_events()
		body = canonical(self.fields(row))
		ts = str(int(time.time()))
		sig = expected_signature("callback", self.secret, ts, body)
		first, c1 = self.post(body, timestamp=ts, signature=sig)
		self.assertOk(first, {"accepted": True, "delivery_status": "delivered"})
		applied = self.state(row.name)
		replay, c2 = self.post(body, timestamp=ts, signature=sig)
		self.assertOk(replay, first.message["data"])
		resent, c3 = self.post(self.fields(row))  # same content, fresh timestamp and signature
		self.assertOk(resent, first.message["data"])
		self.assertEqual(self.state(row.name), applied)
		results = [self.residue.audit_by_correlation(c)[0].result_code for c in (c1, c2, c3)]
		self.assertEqual(results, ["applied", "duplicate", "duplicate"])
		for outcome in ("permanent_failure", "retryable_failure", "unknown"):
			response, corr = self.post(self.fields(row, outcome), label=f"stale-{outcome}")
			self.assertRejected(
				response,
				corr,
				409,
				"callback_conflict",
				reason="stale_transition",
				actor=self.n8n.user,
				event_id=row.name,
				before=applied,
				events_before=events_before,
			)
		frappe.db.rollback()
		transitions = frappe.db.count(
			"AI Action Log", {"target_name": row.name, "action": CALLBACK, "result_code": "applied"}
		)
		self.assertEqual(transitions, 1)

	def test_concurrent_duplicate_callbacks_apply_one_transition(self) -> None:
		row = self.sent("concurrent")
		body = canonical(self.fields(row))
		ts = str(int(time.time()))
		signed = {
			"X-AI-Timestamp": ts,
			"X-AI-Signature": expected_signature("callback", self.secret, ts, body),
		}
		corrs = [self.residue.correlation("race") for _ in range(2)]
		started = [
			start_http(
				"POST",
				CALLBACK_PATH,
				headers={**self.n8n.auth, **signed, **corr},
				data=body.decode(),
				content_type="application/json",
			)
			for corr in corrs
		]
		for thread, _box in started:
			thread.join(120)
		for _thread, box in started:
			self.assertNotIn("error", box)
			self.assertOk(box["response"], {"accepted": True, "delivery_status": "delivered"})
		results = sorted(
			self.residue.audit_by_correlation(c["X-Correlation-ID"])[0].result_code for c in corrs
		)
		self.assertEqual(results, ["applied", "duplicate"])

	def test_transition_reads_the_current_row_under_both_isolation_settings(self) -> None:
		"""E-13: a callback committed by another connection after this transaction's snapshot is seen
		(duplicate), never overwritten, and never fails with 'record has changed' (snapshot ON)."""
		frappe.db.rollback()
		supported = frappe.db.sql("SHOW SESSION VARIABLES LIKE 'innodb_snapshot_isolation'")
		original = supported[0][1] if supported else None

		def restore() -> None:
			frappe.db.rollback()
			if original is not None:
				frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {original}")

		self.addCleanup(restore)
		for setting in ("OFF", "ON") if supported else (None,):
			row = self.sent(f"iso-{setting}")
			frappe.db.rollback()
			if setting is not None:
				frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {setting}")
			# This transaction's snapshot sees `accepted` ...
			self.assertEqual(frappe.db.get_value(DELIVERY, row.name, "delivery_status"), "accepted")
			args = {
				"event_id": row.name,
				"attempt_id": row.attempt_id,
				"execution_id": row.execution_id,
				"outcome": "delivered",
			}
			# ... while another connection applies and commits the same callback.
			elsewhere = in_new_connection(lambda args=args: delivery.apply_callback(**args))
			self.assertTrue(elsewhere.applied, setting)
			result = delivery.apply_callback(**args)
			frappe.db.rollback()
			self.assertEqual((result.applied, result.delivery_status), (False, "delivered"), setting)
			self.assertEqual(self.row(row.name).delivery_status, "delivered")

	def test_non_active_attempt_other_execution_and_unknown_event_are_rejected(self) -> None:
		self.receiver.plan = [503]
		first = self.sent("attempts")
		self.assertEqual((first.delivery_status, first.attempts), ("retry_wait", 1))
		self.clock.advance(FIRST_RETRY_DELAY)
		delivery.run_scheduled()
		active = self.row(first.name)
		self.assertEqual((active.delivery_status, active.attempts), ("accepted", 2))
		self.assertNotEqual(active.attempt_id, first.attempt_id)
		before, events_before = self.state(active.name), self.total_events()
		cases = (
			("previous-attempt", self.fields(active, attempt_id=first.attempt_id), "attempt_not_active"),
			("random-attempt", self.fields(active, attempt_id=random_hex(32)), "attempt_not_active"),
			("unknown-event", self.fields(active, event_id=random_hex(64)), "attempt_not_active"),
			("other-execution", self.fields(active, execution_id="exec-999"), "execution_mismatch"),
		)
		bodies = {}
		for label, fields, reason in cases:
			response, corr = self.post(fields, label=label)
			audit = self.assertRejected(
				response,
				corr,
				409,
				"callback_conflict",
				reason=reason,
				actor=self.n8n.user,
				event_id=active.name,
				before=before,
				events_before=events_before,
			)
			self.assertEqual(audit.outcome, "conflict")
			bodies[label] = {k: v for k, v in response.message.items() if k != "correlation_id"}
		# No existence signal: an unknown event answers exactly like a non-active attempt.
		self.assertEqual(bodies["unknown-event"], bodies["previous-attempt"])
		response, _ = self.post(self.fields(active))
		self.assertOk(response, {"accepted": True, "delivery_status": "delivered"})

	def test_callback_for_terminal_unsent_or_consent_missing_delivery_is_rejected(self) -> None:
		"""Stale transition on a terminal delivery; E2E-23: a consent-missing follow-up was never sent,
		so no callback can match it and it is not readable."""
		self.receiver.plan = [400]
		dead = self.sent("dead")
		self.assertEqual(dead.delivery_status, "dead_letter")
		pending = self.unsent("pending")
		ai = self.residue.user("receptionist", [AI_RECEPTIONIST])
		probe = http(
			"POST",
			"/api/method/ai_call_center.api.testonly.journal_probe",
			headers={**ai.auth, **self.residue.correlation("consent"), "Idempotency-Key": unique("key")},
			json_body={"title": unique("note")},
		)
		self.assertEqual(probe.status, 200, probe.body)
		frappe.db.rollback()
		(consent,) = frappe.get_all(
			DELIVERY, filters={"operation": probe.message["operation_id"]}, pluck="name"
		)
		consent_row = self.row(self.auto.track(consent))
		self.assertEqual(
			(consent_row.delivery_status, consent_row.last_error), ("dead_letter", "consent_missing")
		)
		events_before = self.total_events()
		cases = (
			(dead, self.fields(dead), "stale_transition"),  # dead-lettered by the sender (http_400)
			(pending, self.fields(pending, attempt_id=random_hex(32)), "attempt_not_active"),
			(consent_row, self.fields(consent_row, attempt_id=random_hex(32)), "attempt_not_active"),
		)
		for row, fields, reason in cases:
			before = self.state(row.name)
			response, corr = self.post(fields, label="terminal")
			self.assertRejected(
				response,
				corr,
				409,
				"callback_conflict",
				reason=reason,
				event_id=row.name,
				before=before,
				events_before=events_before,
			)
		response, corr = self.get_event(consent_row.name, label="consent-read")
		self.assertRejected(response, corr, 404, "not_found", reason="event_not_available")
		self.assertEqual(self.receiver.count(), 1)  # only the dead-lettered attempt was ever sent


class TestE2E36(CallbackTestCase):
	def test_lost_accepted_job_becomes_unknown_then_late_callback_delivers(self) -> None:
		"""E2E-36: accepted, no callback -> after 2 minutes the (faked) execution-status seam is
		inconclusive -> unknown; the late signed callback for the same attempt -> delivered; no
		duplicate delivery at any point."""
		row = self.sent("e2e36")
		accepted_at = get_datetime(row.accepted_at)
		with patch.object(delivery, "execution_status", return_value=None) as seam:
			self.clock.set(accepted_at + timedelta(seconds=119))
			delivery.run_scheduled()
			self.assertEqual(self.row(row.name).delivery_status, "accepted")
			self.clock.set(accepted_at + timedelta(seconds=120))
			delivery.run_scheduled()
		self.assertTrue(seam.called)
		unknown = self.row(row.name)
		self.assertEqual((unknown.delivery_status, unknown.last_error), ("unknown", "unconfirmed"))
		self.clock.advance(3600)
		response, corr = self.post(self.fields(unknown))
		self.assertOk(response, {"accepted": True, "delivery_status": "delivered"})
		details = json.loads(self.residue.audit_by_correlation(corr)[0].details)
		self.assertEqual(details["previous_status"], "unknown")
		self.clock.advance(86400)
		delivery.run_scheduled()
		self.assertEqual(self.row(row.name).delivery_status, "delivered")
		self.assertEqual(self.receiver.count(), 1)

	def test_callback_during_the_lease_wins_and_the_late_sender_outcome_cannot_overwrite_it(self) -> None:
		row = self.unsent("lease")
		attempt = delivery._claim(row.name)  # a worker holds the lease and has POSTed
		self.assertIsNotNone(attempt)
		leased = self.row(row.name)
		self.assertEqual(leased.delivery_status, "leased")
		response, _ = self.post(self.fields(leased, execution_id="exec-early"))
		self.assertOk(response, {"accepted": True, "delivery_status": "delivered"})
		self.assertEqual(delivery._record_outcome(attempt, "accepted", None, "exec-late"), "delivered")
		final = self.row(row.name)
		self.assertEqual((final.delivery_status, final.execution_id), ("delivered", "exec-early"))


class TestRetryAfterUnknown(CallbackTestCase):
	"""AUTO-02 chunk e: an authorized retry starts a new attempt that has no execution of its own yet
	(``delivery._claim`` clears the previous attempt's ``execution_id`` in the same locked row and
	transaction as the new ``attempt_id``); the OLD attempt's callbacks stay refused."""

	def unknown_after_accept(self, label: str) -> Any:
		row = self.sent(label)
		self.assertEqual((row.delivery_status, row.attempts, row.execution_id), ("accepted", 1, "exec-1"))
		with patch.object(delivery, "execution_status", return_value=None):
			self.clock.set(get_datetime(row.accepted_at) + timedelta(seconds=120))
			delivery.run_scheduled()
		unknown = self.row(row.name)
		self.assertEqual((unknown.delivery_status, unknown.execution_id), ("unknown", "exec-1"))
		return unknown

	def manual_retry(self, event_id: str, *, send: bool) -> None:
		"""Authorized retry (System Manager). ``send=False`` suppresses the after-commit job so the
		test can hold the new attempt's lease itself (a worker that has POSTed, awaiting n8n)."""
		frappe.set_user(self.staff().user)
		if send:
			delivery.manual_retry(event_id, "operator retry after unknown")
		else:
			with patch.object(delivery, "enqueue_delivery"):
				delivery.manual_retry(event_id, "operator retry after unknown")
		frappe.db.commit()
		frappe.set_user("Administrator")

	def test_retry_after_accepted_unknown_accepts_the_fresh_execution_id(self) -> None:
		old = self.unknown_after_accept("fresh-exec")
		self.manual_retry(old.name, send=False)
		attempt = delivery._claim(old.name)
		self.assertIsNotNone(attempt)
		leased = self.row(old.name)
		self.assertEqual((leased.delivery_status, leased.attempts), ("leased", 2))
		self.assertEqual(leased.attempt_id, attempt.attempt_id)
		self.assertNotEqual(leased.attempt_id, old.attempt_id)
		self.assertFalse(leased.execution_id)  # cleared with the claim, committed with the lease
		# n8n reports the new attempt under a fresh execution id: applied, no execution_mismatch.
		response, corr = self.post(self.fields(leased, execution_id="exec-fresh"))
		self.assertOk(response, {"accepted": True, "delivery_status": "delivered"})
		self.assertEqual(self.residue.audit_by_correlation(corr)[0].result_code, "applied")
		final = self.row(old.name)
		self.assertEqual(
			(final.delivery_status, final.attempt_id, final.execution_id),
			("delivered", attempt.attempt_id, "exec-fresh"),
		)
		# The worker's late sender outcome cannot overwrite the callback's result.
		self.assertEqual(delivery._record_outcome(attempt, "accepted", None, "exec-late"), "delivered")
		self.assertEqual(self.row(old.name).execution_id, "exec-fresh")
		self.assertEqual(self.receiver.count(), 1)  # the retry was claimed here, never re-sent

	def test_old_attempt_callback_after_reclaim_is_rejected_and_changes_nothing(self) -> None:
		old = self.unknown_after_accept("old-attempt")
		self.manual_retry(old.name, send=False)
		self.assertIsNotNone(delivery._claim(old.name))
		leased = self.row(old.name)
		before, events_before = self.state(old.name), self.total_events()
		cases = (
			("old-attempt-old-exec", self.fields(old)),  # exactly what the old execution would send
			("old-attempt-old-exec-fail", self.fields(old, "permanent_failure")),
			("old-attempt-new-exec", self.fields(old, execution_id="exec-fresh")),
		)
		for label, fields in cases:
			self.assertEqual(fields["attempt_id"], old.attempt_id)
			response, corr = self.post(fields, label=label)
			self.assertRejected(
				response,
				corr,
				409,
				"callback_conflict",
				reason="attempt_not_active",
				actor=self.n8n.user,
				event_id=old.name,
				before=before,
				events_before=events_before,
			)
		self.assertEqual(self.row(old.name).delivery_status, "leased")
		# The new attempt is unaffected by the refused callbacks.
		response, _ = self.post(self.fields(leased, execution_id="exec-fresh"))
		self.assertOk(response, {"accepted": True, "delivery_status": "delivered"})

	def test_replay_semantics_are_unchanged_after_a_retry(self) -> None:
		"""Through the real sender: the retried POST is accepted as exec-2; its callback applies once,
		byte-identical and re-signed replays are duplicates, another execution is a mismatch."""
		old = self.unknown_after_accept("retry-replay")
		self.manual_retry(old.name, send=True)
		active = self.row(old.name)
		self.assertEqual(
			(active.delivery_status, active.attempts, active.execution_id), ("accepted", 2, "exec-2")
		)
		self.assertEqual(self.receiver.count(), 2)
		body = canonical(self.fields(active))
		ts = str(int(time.time()))
		sig = expected_signature("callback", self.secret, ts, body)
		first, c1 = self.post(body, timestamp=ts, signature=sig)
		self.assertOk(first, {"accepted": True, "delivery_status": "delivered"})
		applied = self.state(old.name)
		replay, c2 = self.post(body, timestamp=ts, signature=sig)
		self.assertOk(replay, first.message["data"])
		resent, c3 = self.post(self.fields(active))
		self.assertOk(resent, first.message["data"])
		self.assertEqual(self.state(old.name), applied)
		results = [self.residue.audit_by_correlation(c)[0].result_code for c in (c1, c2, c3)]
		self.assertEqual(results, ["applied", "duplicate", "duplicate"])
		for label, fields, reason in (
			("previous-execution", self.fields(active, execution_id="exec-1"), "execution_mismatch"),
			("previous-attempt", self.fields(old), "attempt_not_active"),
		):
			response, corr = self.post(fields, label=label)
			self.assertRejected(
				response, corr, 409, "callback_conflict", reason=reason, event_id=old.name, before=applied
			)


class TestReadSurface(CallbackTestCase):
	def test_get_event_returns_only_the_payload_already_sent(self) -> None:
		row = self.sent("read")
		response, _ = self.get_event(row.name)
		self.assertOk(response, {"event": json.loads(row.payload), "delivery_status": "accepted"})
		self.assertEqual(set(response.message["data"]["event"]), EVENT_V1_KEYS)
		# Byte-equal (canonical JSON) to what was on the wire.
		self.assertEqual(canonical(response.message["data"]["event"]), self.receiver.requests[0].body)

		# Not entitled: a never-sent event and an unknown id answer identically.
		pending = self.unsent("read-pending")
		bodies = []
		for label, event_id in (("pending", pending.name), ("unknown", random_hex(64))):
			response, corr = self.get_event(event_id, label=label)
			self.assertRejected(
				response, corr, 404, "not_found", reason="event_not_available", actor=self.n8n.user
			)
			bodies.append({k: v for k, v in response.message.items() if k != "correlation_id"})
		self.assertEqual(bodies[0], bodies[1])

		for label, query, reason in (
			("format", {"event_id": "not-an-id"}, "field_format"),
			("extra-field", {"event_id": row.name, "fields": "*"}, "unknown_field"),
		):
			corr = self.residue.correlation(label)
			response = http("GET", GET_EVENT_PATH, headers={**self.n8n.auth, **corr}, query=query)
			self.assertRejected(response, corr["X-Correlation-ID"], 400, "invalid_request", reason=reason)

		receptionist = self.residue.user("receptionist", [AI_RECEPTIONIST])
		staff = self.residue.user("staff", ["Agent", "System Manager"])
		for principal, status, code, reason in (
			(receptionist, 403, "forbidden", "role_missing"),
			(staff, 403, "forbidden", "role_missing"),
			(self.auto.admin_auth(), 403, "forbidden", "administrator_not_ai_principal"),
			(None, 401, "unauthenticated", "no_credentials"),
		):
			response, corr = self.get_event(row.name, principal=principal, label="read-principal")
			self.assertRejected(response, corr, status, code, reason=reason, action=GET_EVENT)
		corr = self.residue.correlation("read-post")
		response = http(
			"POST", GET_EVENT_PATH, headers={**self.n8n.auth, **corr}, json_body={"event_id": row.name}
		)
		self.assertRejected(response, corr["X-Correlation-ID"], 405, "method_not_allowed")

	def test_customer_marker_in_correlation_header_never_reaches_n8n(self) -> None:
		"""Review blocker (PR #25): the boundary accepts any well-formed ``X-Correlation-ID``, so a client
		may put a customer-like value there. The journal and the delivery row keep it, but the outbound
		webhook body, the stored payload and ``get_event`` carry only the keyed pseudonym (docs/12 §4.1)."""
		tickets = TicketResidue(self.residue)
		self.addCleanup(tickets.cleanup)  # runs before the Residue cleanup (LIFO)
		ai = self.residue.user("ai", [AI_RECEPTIONIST])
		session = self.residue.ai_session(ai)
		marker = "Jane.Doe.Synthetic"
		header = f"{self.residue.correlation_prefix}-{marker}-{frappe.generate_hash(length=6)}"
		response = raw_tool(
			ai,
			"create_ticket",
			{"category": "faq", "summary": auto_unique("ticket"), "issue": "Hours?"},
			session=session,
			corr={"X-Correlation-ID": header},
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.headers.get("X-Correlation-ID"), header)  # the caller's own value is echoed
		frappe.db.rollback()
		rows = frappe.get_all(DELIVERY, filters={"operation": response.message["operation_id"]}, fields=["*"])
		self.assertEqual([r.event_type for r in rows], ["ticket.created"])
		(row,) = rows
		self.auto.track(row.name)
		tickets.tickets_of(response.message["operation_id"])
		self.assertEqual((row.delivery_status, row.attempts), ("accepted", 1))
		self.assertEqual(row.correlation_id, header)  # the internal row keeps the raw value

		expected = hmac.new(
			sessions._pepper(), f"event.correlation_id.v1:{header}".encode(), hashlib.sha256
		).hexdigest()
		(sent,) = self.receiver.requests
		read, _ = self.get_event(row.name)
		self.assertEqual(read.status, 200, read.body)
		surfaces = {
			"outbound webhook body": sent.body.decode("utf-8"),
			"stored payload": row.payload,
			"get_event response": json.dumps(read.body, ensure_ascii=False),
		}
		for label, text in surfaces.items():
			for leaked in (marker, header):
				self.assertNotIn(leaked, text, label)
		self.assertEqual(json.loads(sent.body)["correlation_id"], expected)
		self.assertEqual(read.message["data"]["event"]["correlation_id"], expected)
		self.assertEqual(sent.body, row.payload.encode("utf-8"))


class TestConfinement(CallbackTestCase):
	"""OC-16(d), OC-17: the automation principal reaches nothing but its own two methods."""

	def test_native_rest_and_client_api_answer_403_and_write_nothing(self) -> None:
		"""Second layer: ``automation.confine_principal`` (envelope + one audit row). The AI-role request
		gate (``boundary.decline_non_app_request``) answers these requests first and with Frappe's own 403,
		so it is switched off here (``is_ai_role_holder`` patched, as in ``test_sec02h_request_gate``); the
		gate itself is covered by ``test_request_gate_declines_native_endpoints_first``."""
		row = self.sent("native")
		ticket = row.entity_id
		frappe.db.rollback()
		ticket_before = frappe.db.get_value(TICKET, ticket, ["status", "modified"], as_dict=True)
		before = self.state(row.name)
		contact_marker = unique("contact")
		ticket_subject = auto_unique("confined")
		requests: list[tuple[str, str, dict[str, Any]]] = []
		for doctype in ("HD Ticket", "Contact", "Appointment", "AI Operation", "AI Event Delivery"):
			requests += [
				("GET", f"/api/resource/{doctype}", {}),
				("GET", f"/api/v2/document/{doctype}", {}),
				("GET", "/api/method/frappe.client.get_list", {"query": {"doctype": doctype}}),
			]
		requests += [
			("GET", f"/api/resource/HD Ticket/{ticket}", {}),
			("GET", "/api/resource/Contact/Alex Rivera", {}),
			("GET", f"/api/resource/AI Event Delivery/{row.name}", {}),
			(
				"GET",
				"/api/method/frappe.client.get",
				{"query": {"doctype": "Contact", "name": "Alex Rivera"}},
			),
			("GET", "/api/method/frappe.client.get", {"query": {"doctype": TICKET, "name": ticket}}),
			("POST", "/api/resource/Contact", {"json_body": {"first_name": contact_marker}}),
			("POST", "/api/v2/document/Contact", {"json_body": {"first_name": contact_marker}}),
			("POST", "/api/resource/HD Ticket", {"json_body": {"subject": ticket_subject}}),
			(
				"PUT",
				f"/api/resource/AI Event Delivery/{row.name}",
				{"json_body": {"delivery_status": "delivered"}},
			),
			(
				"POST",
				"/api/method/frappe.client.set_value",
				{"data": {"doctype": TICKET, "name": ticket, "fieldname": "status", "value": "Open"}},
			),
		]
		with patch.object(boundary, "is_ai_role_holder", return_value=False):
			for method, path, kwargs in requests:
				corr = self.residue.correlation("confined")
				response = http(method, path, headers={**self.n8n.auth, **corr}, **kwargs)
				self.assertRejected(
					response,
					corr["X-Correlation-ID"],
					403,
					"forbidden",
					reason="automation_principal_confined",
					actor=self.n8n.user,
					action=UNRESOLVED,
				)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Contact", {"first_name": contact_marker}), 0)
		self.assertEqual(frappe.db.count(TICKET, {"subject": ticket_subject}), 0)
		self.assertEqual(
			frappe.db.get_value(TICKET, ticket, ["status", "modified"], as_dict=True), ticket_before
		)
		self.assertEqual(self.state(row.name), before)
		# Control: confinement is principal-specific; a Helpdesk agent still reads tickets natively.
		agent = self.residue.user("agent", ["Agent"])
		self.assertEqual(http("GET", "/api/resource/HD Ticket", headers=agent.auth).status, 200)

	def test_request_gate_declines_native_endpoints_first(self) -> None:
		"""SEC gate (docs/12 §1.1, §4.1): ``AI Automation`` is an AI role holder, so ``boundary.enforce``
		declines every non-app request with Frappe's own 403 before any handler runs - and before
		``confine_principal``, which would have left an envelope and an audit row. The targets are not
		audited DocTypes, so the gate leaves no row (an audited target such as ``Contact`` would get the
		native-denial row instead; docs/12 §4.1). Its own app endpoints still reach the existing guards
		(here: the served ``get_event`` read and the callback's signature check).

		The ``cmd`` request on ``/`` carries no ``Accept: application/json``, so Frappe renders its HTML 403
		page; the CI site has no built assets, hence ``website_assets_manifest`` (as in
		``test_sec02h_request_gate``). Every other request here is on an ``/api/`` path and answers JSON."""
		row = self.sent("gate")
		before = self.state(row.name)
		targets = (
			("GET", "/api/resource/ToDo", {}),
			("GET", "/api/v2/document/ToDo", {}),
			("GET", "/api/method/frappe.client.get_list", {"query": {"doctype": "ToDo"}}),
			("GET", "/api/method/frappe.ping", {}),
			("GET", "/", {"query": {"cmd": "frappe.ping"}}),
		)
		with website_assets_manifest(), dispatchers() as spies:
			for method, path, kwargs in targets:
				for spy in spies.values():
					spy.reset_mock()
				corr = self.residue.correlation("gate")
				response = http(method, path, headers={**self.n8n.auth, **corr}, **kwargs)
				self.assertEqual(response.status, 403, (path, response.body))
				self.assertEqual(calls(spies), dict.fromkeys(spies, 0), (path, "a handler ran"))
				self.assertNotIn("automation_principal_confined", json.dumps(response.body), path)
				# the gate answered: confine_principal never ran, so no envelope-backed audit row exists
				self.assertEqual(self.residue.audit_by_correlation(corr["X-Correlation-ID"]), [], path)
		# Control: the app's own endpoints of the same principal are not touched by the gate.
		response, _ = self.get_event(row.name, label="gate-app")
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.message["data"]["delivery_status"], row.delivery_status)
		response, corr_id = self.post(self.fields(row), signature="", timestamp="", label="gate-app")
		self.assertRejected(response, corr_id, 401, "unauthenticated", reason="signature_missing")
		self.assertEqual(self.state(row.name), before)

	def test_allowlisted_names_pass_the_gate_and_confine_principal_refuses_them(self) -> None:
		"""The gate lets the requested names ``ping`` and ``frappe.auth.get_logged_user`` through (they are
		in ``boundary.AI_ROLE_ALLOWED_METHODS``), the gate stays ON here, and ``automation.confine_principal``
		- the next ``auth_hooks`` entry - then refuses them: 403 ``forbidden`` with the envelope and exactly
		one ``automation_principal_confined`` audit row, before any handler runs (docs/12 §4.1)."""
		row = self.sent("allowlisted")
		before = self.state(row.name)
		targets = (
			("GET", "/api/method/ping", {}),
			("GET", "/api/method/frappe.auth.get_logged_user", {}),
			("GET", "/api/v1/method/ping", {}),
		)
		with dispatchers() as spies:
			for method, path, kwargs in targets:
				for spy in spies.values():
					spy.reset_mock()
				corr = self.residue.correlation("allowlisted")
				response = http(method, path, headers={**self.n8n.auth, **corr}, **kwargs)
				self.assertRejected(
					response,
					corr["X-Correlation-ID"],
					403,
					"forbidden",
					reason="automation_principal_confined",
					actor=self.n8n.user,
					action=UNRESOLVED,
				)
				self.assertEqual(calls(spies), dict.fromkeys(spies, 0), (path, "a handler ran"))
		self.assertEqual(self.state(row.name), before)

	def test_every_other_covered_method_refuses_the_automation_principal(self) -> None:
		"""OC-17: never a protected write under ai-automation. ``ticket.assign_ticket`` and
		``management.execute_action`` are not on this base; the keyed mutating ``journal_probe`` stands
		in over HTTP, and the registry invariant below covers them the moment they are added."""
		cases: tuple[tuple[str, str, dict[str, Any], dict[str, str], str], ...] = (
			("GET", "/api/method/ai_call_center.api.ping", {}, {}, "ai_call_center.api.ping"),
			(
				"GET",
				"/api/method/ai_call_center.api.kb.search_kb",
				{"query": {"query": "Demo"}},
				{},
				"ai_call_center.api.kb.search_kb",
			),
			(
				"POST",
				"/api/method/ai_call_center.api.testonly.journal_probe",
				{"json_body": {"title": unique("note")}},
				{"Idempotency-Key": unique("key")},
				"ai_call_center.api.testonly.journal_probe",
			),
		)
		for method, path, kwargs, extra, name in cases:
			corr = self.residue.correlation("other-method")
			response = http(method, path, headers={**self.n8n.auth, **corr, **extra}, **kwargs)
			self.assertRejected(
				response, corr["X-Correlation-ID"], 403, "forbidden", reason="role_missing", action=name
			)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("AI Operation", {"principal_id": self.n8n.user}), 0)

		# Registry invariant: the role is granted on the two automation methods only, and alone.
		granted = {spec.name for spec in boundary.REGISTRY.values() if AI_AUTOMATION in spec.roles}
		self.assertEqual(granted, {CALLBACK, GET_EVENT})
		for spec in boundary.REGISTRY.values():
			if spec.name in granted:
				self.assertEqual(spec.roles, (AI_AUTOMATION,), spec.name)
		for name in (
			"ai_call_center.api.ticket.assign_ticket",
			"ai_call_center.api.management.execute_action",
		):
			try:
				fn = frappe.get_attr(name)
			except AttributeError, ImportError:
				continue  # not on this base (sibling branches); the invariant above covers it on arrival
			spec = boundary.REGISTRY[fn]
			corr = self.residue.correlation("protected-write")
			response = http(spec.http_methods[0], f"/api/method/{name}", headers={**self.n8n.auth, **corr})
			self.assertRejected(response, corr["X-Correlation-ID"], 403, "forbidden", reason="role_missing")


class TestRoutes(CallbackTestCase):
	def test_route_aliases_of_the_automation_methods(self) -> None:
		"""E-09: served /api/method and /api/v1/method (+ trailing slash); v2, path-suffix and ``cmd``
		rejected with 404 ``route_not_supported`` (401 when unauthenticated), each audited once."""
		row = self.sent("alias")
		before = self.state(row.name)
		for prefix in ("/api/method/", "/api/v1/method/"):
			for trailing in ("", "/"):
				path = f"{prefix}{GET_EVENT}{trailing}"
				corr = self.residue.correlation("served")
				response = http("GET", path, headers={**self.n8n.auth, **corr}, query={"event_id": row.name})
				self.assertEqual(response.status, 200, (path, response.body))
				# The callback body is reached on the served aliases (it asks for the signature).
				callback_path = f"{prefix}{CALLBACK}{trailing}"
				response, corr_id = self.post(
					self.fields(row), signature="", timestamp="", path=callback_path
				)
				self.assertRejected(response, corr_id, 401, "unauthenticated", reason="signature_missing")
				response, corr_id = self.post(self.fields(row), principal=None, path=callback_path)
				self.assertRejected(response, corr_id, 401, "unauthenticated", reason="no_credentials")
		for name in (CALLBACK, GET_EVENT):
			paths = (
				f"/api/v2/method/{name}?event_id={row.name}",
				f"/api/method/{name}/extra?event_id={row.name}",
				f"/?cmd={name}&event_id={row.name}",
			)
			for path in paths:
				for headers, status, code in (
					(self.n8n.auth, 404, "route_not_supported"),
					({}, 401, "unauthenticated"),
				):
					corr = self.residue.correlation("rejected")
					response = http("GET", path, headers={**headers, **corr})
					self.assertRejected(response, corr["X-Correlation-ID"], status, code, action=name)
		self.assertEqual(self.state(row.name), before)

	def test_in_process_callback_is_refused_http_only(self) -> None:
		"""docs/12 §4.1: the raw signed body exists only over HTTP, so an in-process call by the
		authorized principal is refused 404 ``route_not_supported`` / ``http_only`` and changes nothing."""
		row = self.sent("in-process")
		before, events_before = self.state(row.name), self.total_events()
		frappe.set_user(self.n8n.user)
		try:
			with self.assertRaises(boundary.RouteNotSupported) as raised:
				automation.delivery_callback(**self.fields(row))
		finally:
			frappe.db.rollback()
			frappe.set_user("Administrator")
			# The refused in-process call leaves its request (with the spec) on this thread: clear it now, so
			# the native resolves of later tests are not skipped as "inside an authorized AI method".
			reset_ai_request_state()
		self.assertEqual(raised.exception.reason, "http_only")
		self.assertEqual(raised.exception.code, "route_not_supported")
		self.assertEqual(self.state(row.name), before)
		self.assertEqual(self.total_events(), events_before)

	def test_mcp_call_method_of_the_automation_methods_is_refused_and_audited(self) -> None:
		"""E-03: a desk user's MCP ``call_method`` reaches the decorator and is refused (HTTP 200 tool
		error); the automation principal is declined by the AI-role request gate (Frappe's own 403, before the
		MCP transport runs) and Guest is refused by the transport; both leave the one ``mcp_transport_refused``
		row."""
		row = self.sent("mcp")
		before = self.state(row.name)
		previous = frappe.db.get_single_value("System Settings", "enable_mcp")

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_single_value("System Settings", "enable_mcp", previous)
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.set_single_value("System Settings", "enable_mcp", 1)
		frappe.db.commit()
		agent = self.residue.user("agent", ["Agent"])
		calls = (
			(CALLBACK, self.fields(row), "/api/v2/mcp"),
			(GET_EVENT, {"event_id": row.name}, "/api/v2/mcp/"),
		)
		for method, args, path in calls:
			# A Desk user without a Nod role is refused by the default-deny gate (I3) before the transport runs.
			for principal, status, action, code, reason in (
				(agent, 200, "mcp_tool_refused", "policy_refused", NATIVE_MCP_REFUSED),
				(self.n8n, 403, method, "forbidden", "mcp_transport_refused"),
				(None, 401, method, "unauthenticated", "mcp_transport_refused"),
			):
				corr = self.residue.correlation("mcp")
				response = http(
					"POST",
					path,
					headers={**(principal.auth if principal else {}), **corr, "Accept": "application/json"},
					json_body={
						"jsonrpc": "2.0",
						"id": 1,
						"method": "tools/call",
						"params": {"name": "call_method", "arguments": {"method": method, "args": args}},
					},
				)
				self.assertEqual(response.status, status, response.body)
				if status == 200:
					self.assertTrue(response.body["result"]["isError"], response.body)
				rows = self.residue.audit_by_correlation(corr["X-Correlation-ID"])
				self.assertEqual(len(rows), 1, rows)
				self.assertEqual(
					(rows[0].action, rows[0].result_code, rows[0].reason), (action, code, reason)
				)
		self.assertEqual(self.state(row.name), before)


class TestSecretsNeverLeak(CallbackTestCase):
	def test_signing_and_api_secrets_never_reach_logs_error_log_audit_or_responses(self) -> None:
		since = frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-1)
		records: list[str] = []

		class Capture(logging.Handler):
			def emit(self, record: logging.LogRecord) -> None:
				records.append(record.getMessage())

		capture = Capture(level=logging.DEBUG)
		for logger in (
			logging.getLogger(),
			frappe.logger("ai_call_center.boundary", allow_site=True),
			frappe.logger("ai_call_center.delivery", allow_site=True),
			frappe.logger(),
		):
			logger.addHandler(capture)
			self.addCleanup(logger.removeHandler, capture)

		markers = (self.secret, self.secret[-24:], self.n8n.api_secret)
		row = self.sent("leak")
		responses = [
			self.post(self.fields(row), secret="f" * 48)[0],  # forged
			self.post(self.fields(row), timestamp="1")[0],  # stale
		]
		# Forced unexpected errors carrying both secrets in the exception message (E2E-21 / E-07).
		boom = RuntimeError(f"boom {self.secret} {self.n8n.api_secret}")
		correlations = []
		with patch.object(delivery, "apply_callback", side_effect=boom):
			response, corr = self.post(self.fields(row), label="boom-callback")
			self.assertEnvelope(response, 500, "internal_error")
			responses.append(response)
			correlations.append(corr)
		with patch.object(automation, "json", MagicMock(loads=MagicMock(side_effect=boom))):
			response, corr = self.get_event(row.name, label="boom-read")
			self.assertEnvelope(response, 500, "internal_error")
			responses.append(response)
			correlations.append(corr)
		responses.append(self.post(self.fields(row))[0])  # applied

		save_to_db()
		frappe.db.commit()
		error_logs = frappe.get_all("Error Log", filters={"creation": [">=", since]}, fields=["*"])
		for corr in correlations:
			diagnostics = [e for e in error_logs if corr in (e.error or "")]
			self.assertEqual(len(diagnostics), 1, [e.method for e in error_logs])
		haystack = {
			"logs": records,
			"error_log": error_logs,
			"audit": frappe.get_all("AI Action Log", filters={"creation": [">=", since]}, fields=["*"]),
			"delivery": frappe.get_all(DELIVERY, filters={"name": row.name}, fields=["*"]),
			"responses": [(r.status, r.body, r.headers) for r in responses],
		}
		dump = frappe.as_json(haystack)
		self.assertTrue(haystack["audit"])
		for marker in markers:
			self.assertNotIn(marker, dump)
