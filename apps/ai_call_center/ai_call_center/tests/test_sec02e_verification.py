"""SEC-02e proofs on the pinned site: verification challenge + failure budget (docs/12 §1.8, §7.3 SEC-02e).

Committing tests over Frappe's real WSGI application (each request on its own connection, see
tests/support.py); everything a test commits is removed in cleanup (challenges with their sessions) and
the CI residue check asserts nothing is left (``AI Verification Challenge (any)`` included). Expected
values are literals from docs/12, never production constants (E-14). Contacts are synthetic
(``@example.test``) and removed in cleanup; nothing is ever sent anywhere (simulated delivery only).
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import frappe
from frappe.deferred_insert import save_to_db
from frappe.utils import add_to_date, get_datetime, now_datetime
from frappe.utils.error import get_error_metadata, log_error_snapshot

from ai_call_center import journal, sessions, verification
from ai_call_center.api import verification as verification_api
from ai_call_center.boundary import AI_RECEPTIONIST, PolicyRefused
from ai_call_center.tests.support import (
	NATIVE_MCP_REFUSED,
	PUBLISHED_METHODS,
	Principal,
	Response,
	events_for,
	http,
	in_new_connection,
	operations_for,
	start_http,
	unique,
)
from ai_call_center.tests.test_sec02b_session import (
	HEADER,
	TRUSTED_ROLE,
	SessionTestCase,
	captured_logs,
	header,
	without_correlation,
)

# docs/12 literals (§1, §1.8, §2, §2.1, §3).
VERIFY = "ai_call_center.api.verification.verify_customer"
READ = "ai_call_center.api.verification.read_verification_token"
COMPLETE = "ai_call_center.api.verification.complete_verification"
VERIFY_PATH, READ_PATH, COMPLETE_PATH = (f"/api/method/{m}" for m in (VERIFY, READ, COMPLETE))
CHALLENGE = "AI Verification Challenge"
SESSION = "AI Session"
COMPLETE_KIND = "verification.complete"
CHALLENGE_TTL = timedelta(minutes=5)
FAILURE_LIMIT = 5
LOCK = timedelta(minutes=15)
VERIFICATION_ABSOLUTE = timedelta(minutes=30)
VERIFY_KEYS = {"challenge_id", "expires_at"}
READ_KEYS = {"challenge_id", "verification_token"}
COMPLETE_KEYS = {"session_id", "verified", "expires_at", "session_token"}
STORED_KEYS = {"session_id", "verified", "expires_at", "verification_marker"}
SEED_CUSTOMER = "Demo Clinic - Patient A"  # seed/04_customer.json

Auth = Principal | dict[str, str] | None


def wrong(code: str) -> str:
	return f"{(int(code) + 1) % 10**6:06d}"


class VerificationTestCase(SessionTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.contact, self.email, self.phone = self.make_contact("alpha")

	# --- fixtures -------------------------------------------------------------------------------

	def make_contact(self, label: str) -> tuple[str, str, str]:
		"""A synthetic Contact with one email, one phone and the seeded Customer link (removed in cleanup)."""
		email = f"{unique(label)}@example.test"
		digits = f"{secrets.randbelow(10**7):07d}"
		phone = f"+1-876-{digits[:3]}-{digits[3:]}"
		doc = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": "SEC02E",
				"last_name": unique(label),
				"email_ids": [{"email_id": email, "is_primary": 1}],
				"phone_nos": [{"phone": phone, "is_primary_phone": 1}],
				"links": [{"link_doctype": "Customer", "link_name": SEED_CUSTOMER}],
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.addCleanup(self.remove_contact, doc.name)
		return doc.name, email, phone

	@staticmethod
	def remove_contact(name: str) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		frappe.delete_doc("Contact", name, ignore_permissions=True, force=True, delete_permanently=True)
		# Deleting a Contact ends the verification bound to it (SEC-02f ``on_trash``): remove the audit
		# rows that records for sessions still bound to it (the CI residue check counts them).
		frappe.db.sql(
			"DELETE FROM `tabAI Action Log` WHERE action = 'verification.invalidate' "
			"AND reason = 'contact_deleted' AND details LIKE %s",
			(f"%{name}%",),
		)
		frappe.db.commit()

	def session(self) -> tuple[str, dict[str, str]]:
		session_id, token = self.started()
		return session_id, header(token)

	# --- requests ---------------------------------------------------------------------------------

	@staticmethod
	def auth(who: Auth, default: Principal) -> dict[str, str]:
		if who is None:
			return default.auth
		return who if isinstance(who, dict) else who.auth

	def verify(
		self,
		session: dict[str, str] | None,
		contact_ref: str,
		who: Auth = None,
		*,
		path: str = VERIFY_PATH,
		label: str = "verify",
		extra: dict[str, Any] | None = None,
	) -> Response:
		headers = {**self.auth(who, self.ai), **(session or {}), **self.residue.correlation(label)}
		return http("POST", path, headers=headers, json_body={"contact_ref": contact_ref, **(extra or {})})

	def read(self, challenge_id: str, who: Auth = None, *, path: str = READ_PATH) -> Response:
		headers = {**self.auth(who, self.runtime), **self.residue.correlation("read")}
		return http("POST", path, headers=headers, json_body={"challenge_id": challenge_id})

	def complete_headers(self, who: Auth, key: str | None, label: str) -> dict[str, str]:
		return {
			**self.auth(who, self.runtime),
			**self.residue.correlation(label),
			"Idempotency-Key": key or unique("key"),
		}

	def complete(
		self,
		challenge_id: str,
		token: str,
		who: Auth = None,
		*,
		key: str | None = None,
		path: str = COMPLETE_PATH,
		label: str = "complete",
	) -> Response:
		body = {"challenge_id": challenge_id, "verification_token": token}
		return http("POST", path, headers=self.complete_headers(who, key, label), json_body=body)

	def challenge(self, session: dict[str, str], contact_ref: str) -> str:
		response = self.verify(session, contact_ref)
		self.assertEqual(response.status, 200, response.body)
		return response.message["data"]["challenge_id"]

	def code_for(self, challenge_id: str) -> str:
		response = self.read(challenge_id)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(set(response.message["data"]), READ_KEYS)
		return response.message["data"]["verification_token"]

	def verified(self, session: dict[str, str]) -> tuple[str, str, Response]:
		"""(challenge, code, response) of a successful verification of the alpha contact."""
		challenge = self.challenge(session, self.email)
		code = self.code_for(challenge)
		response = self.complete(challenge, code)
		self.assertEqual(response.status, 200, response.body)
		return challenge, code, response

	# --- reads ------------------------------------------------------------------------------------

	def completions(self) -> list[Any]:
		"""The trusted runtime's ``verification.complete`` operations: the same principal also owns the
		``session.start`` operations of the sessions it started over HTTP, which are not counted here."""
		return [op for op in operations_for(self.runtime.user) if op.kind == COMPLETE_KIND]

	@staticmethod
	def challenge_row(name: str) -> Any:
		frappe.db.rollback()
		return frappe.db.get_value(CHALLENGE, name, "*", as_dict=True)

	@staticmethod
	def session_doc(name: str) -> Any:
		frappe.db.rollback()
		return frappe.get_doc(SESSION, name)

	def assertNowhere(self, secret: str, logs: list[str] | None = None) -> None:
		super().assertNowhere(secret, logs)
		rows = frappe.get_all(CHALLENGE, filters={"creation": [">=", self.since]}, fields=["*"])
		self.assertFalse([r.name for r in rows if secret in frappe.as_json(r)], (CHALLENGE, "leak"))


class TestChallengeIssue(VerificationTestCase):
	def test_generic_response_for_existing_and_unknown_contacts_code_server_generated_and_hashed(
		self,
	) -> None:
		_sid, session = self.session()
		unknown_ref = f"{unique('nobody')}@example.test"
		deliveries: list[tuple[str, str]] = []
		original_put = verification._outbox_put

		def spy(challenge: str, code: str, ttl: int) -> None:
			deliveries.append((challenge, code))
			original_put(challenge, code, ttl)

		with captured_logs() as logs, patch.object(verification, "_outbox_put", side_effect=spy):
			known = self.verify(session, f"  {self.email.upper()} ", label="known")
			unknown = self.verify(session, unknown_ref, label="unknown")
		for response in (known, unknown):
			self.assertEqual(response.status, 200, response.body)
			self.assertEqual(set(response.body), {"message"})
			self.assertEqual(set(response.message), {"status", "correlation_id", "data"})
			self.assertEqual(response.message["status"], "ok")
			self.assertEqual(set(response.message["data"]), VERIFY_KEYS)
		known_id = known.message["data"]["challenge_id"]
		unknown_id = unknown.message["data"]["challenge_id"]
		# The same work for both: one challenge row and one simulated delivery write each.
		self.assertEqual([c for c, _ in deliveries], [known_id, unknown_id])
		known_row, unknown_row = self.challenge_row(known_id), self.challenge_row(unknown_id)
		for row in (known_row, unknown_row):
			self.assertRegex(row.code_hash, r"\A[0-9a-f]{64}\Z")
			self.assertRegex(row.code_salt, r"\A[0-9a-f]{32}\Z")
			self.assertRegex(row.contact_ref_hash, r"\A[0-9a-f]{64}\Z")
			self.assertEqual((row.failed_attempts, row.outcome, row.consumed_at), (0, "pending", None))
			lifetime = get_datetime(row.expires_at) - get_datetime(row.creation)
			self.assertLessEqual(abs(lifetime - CHALLENGE_TTL), timedelta(seconds=2))
			self.assertNotIn(self.email, frappe.as_json(row))
		self.assertEqual(known_row.contact, self.contact)
		self.assertFalse(unknown_row.contact)
		self.assertEqual(known_row.contact_ref_hash, verification.contact_ref_hash(self.email))
		# Identical audit rows: no reference, no code, no existence flag.
		shapes = []
		for response in (known, unknown):
			rows = self.residue.audit_by_correlation(response.message["correlation_id"])
			self.assertNotIn(self.email, frappe.as_json(rows))
			self.assertNotIn(unknown_ref, frappe.as_json(rows))
			shapes.append([(r.action, r.result_code, r.outcome, r.reason, r.target_doctype) for r in rows])
		self.assertEqual(shapes[0], shapes[1])
		self.assertEqual(shapes[0], [(VERIFY, "ok", "success", "challenge_issued", CHALLENGE)])
		self.assertEqual(operations_for(self.ai.user), [])  # unkeyed: no AI Operation

		# The server-generated code reaches only the owning trusted runtime, once.
		code = self.code_for(known_id)
		self.assertRegex(code, r"\A\d{6}\Z")
		self.assertEqual(verification.code_hash(code, known_row.code_salt), known_row.code_hash)
		self.assertEqual(deliveries[0][1], code)
		self.assertRefused(self.read(known_id), 404, "not_found", "no_message", action=READ)
		self.assertRefused(self.read(unknown_id), 404, "not_found", "no_message", action=READ)
		for response in (known, unknown):
			self.assertNotIn(code, frappe.as_json(response.body))
		self.assertNowhere(code, logs)

	def test_phone_reference_formats_match_the_same_contact_and_budget_key(self) -> None:
		_sid, session = self.session()
		digits = self.phone.replace("-", "")
		variants = (self.phone, f"{digits[:2]} ({digits[2:5]}) {digits[5:8]} {digits[8:]}", digits)
		rows = [self.challenge_row(self.challenge(session, ref)) for ref in variants]
		self.assertEqual({r.contact for r in rows}, {self.contact})
		self.assertEqual(len({r.contact_ref_hash for r in rows}), 1)
		self.assertEqual(rows[0].contact_ref_hash, verification.contact_ref_hash(digits))


class TestTrustedRuntimeBoundary(VerificationTestCase):
	def test_s1_s2_only_the_owning_trusted_runtime_reads_and_completes(self) -> None:
		_sid, session = self.session()
		challenge = self.challenge(session, self.email)
		staff = self.residue.user("staff", ["System Manager"])
		admin = self.admin_auth()
		with captured_logs() as logs:
			for who, code, reason in (
				(self.ai, "forbidden", "role_missing"),
				(staff, "forbidden", "role_missing"),
				(admin, "forbidden", "administrator_not_ai_principal"),
			):
				self.assertRefused(self.read(challenge, who), 403, code, reason, action=READ)
				self.assertRefused(
					self.complete(challenge, "000000", who), 403, code, reason, action=COMPLETE
				)
			# Another trusted-runtime principal (not the session's owner) and an unknown challenge:
			# identical refusals, nothing read, nothing counted.
			other = self.residue.user("rt-other", [TRUSTED_ROLE])
			foreign_read = self.read(challenge, other)
			unknown_read = self.read(unique("nochallenge"))
			foreign = self.complete(challenge, "000000", other)
			unknown = self.complete(unique("nochallenge"), "000000")
		self.assertRefused(foreign_read, 404, "not_found", "no_message", actor=other.user)
		self.assertRefused(unknown_read, 404, "not_found", "no_message")
		self.assertEqual(without_correlation(foreign_read.message), without_correlation(unknown_read.message))
		self.assertRefused(foreign, 403, "policy_refused", "challenge_invalid", actor=other.user)
		self.assertRefused(unknown, 403, "policy_refused", "challenge_invalid")
		self.assertEqual(without_correlation(foreign.message), without_correlation(unknown.message))
		self.assertEqual(self.challenge_row(challenge).failed_attempts, 0)
		code = self.code_for(challenge)  # still undelivered to anyone else
		self.assertNowhere(code, logs)

	def test_a_user_that_is_also_conversational_cannot_read_or_complete(self) -> None:
		"""Main's trusted-runtime gate (``runtime_only``, docs/12 §1.5): a user holding both
		``AI Receptionist`` and ``AI Trusted Runtime`` is refused on the two trusted-runtime methods, so the
		conversational model's credentials never authorize them. Nothing is read, evaluated or counted."""
		_sid, session = self.session()
		challenge = self.challenge(session, self.email)
		dual = self.residue.user("dual", [AI_RECEPTIONIST, TRUSTED_ROLE])
		with captured_logs() as logs:
			read = self.read(challenge, dual)
			complete = self.complete(challenge, "000000", dual)
		self.assertRefused(
			read, 403, "forbidden", "conversational_principal_refused", action=READ, actor=dual.user
		)
		self.assertRefused(
			complete, 403, "forbidden", "conversational_principal_refused", action=COMPLETE, actor=dual.user
		)
		self.assertEqual(operations_for(dual.user), [])
		self.assertEqual(self.challenge_row(challenge).failed_attempts, 0)
		code = self.code_for(challenge)  # still undelivered: the owning runtime reads it once
		self.assertNowhere(code, logs)

	def test_verify_needs_a_session_bound_to_an_ai_or_trusted_caller(self) -> None:
		session_id, session = self.session()
		other_ai = self.residue.user("ai-other", [AI_RECEPTIONIST])
		agent = self.residue.user("agent", ["Agent"])
		self.assertRefused(
			self.verify(session, self.email, other_ai),
			401,
			"unauthenticated",
			"ai_session_invalid",
			action=VERIFY,
		)
		self.assertRefused(
			self.verify(None, self.email), 401, "unauthenticated", "ai_session_required", action=VERIFY
		)
		self.assertRefused(self.verify(session, self.email, agent), 403, "forbidden", "role_missing")
		self.assertRefused(
			self.verify(session, self.email, self.admin_auth()),
			403,
			"forbidden",
			"administrator_not_ai_principal",
		)
		self.assertEqual(self.count(CHALLENGE, {"session": session_id}), 0)
		# The trusted runtime that started the session may start a challenge too.
		self.assertEqual(self.verify(session, self.email, self.runtime).status, 200)

	def test_the_conversational_principal_never_receives_a_code_or_attestation(self) -> None:
		_sid, session = self.session()
		with captured_logs() as logs:
			challenge, code, completed = self.verified(session)
			credential = completed.message["data"]["session_token"]
			# Everything the AI Receptionist principal can call with this session afterwards.
			search = self.search(self.ai, header(credential))
			again = self.verify(header(credential), self.email)
		for response in (search, again):
			self.assertEqual(response.status, 200, response.body)
			self.assertNotIn(code, frappe.as_json(response.body))
		self.assertNotIn(code, frappe.as_json(completed.body))
		self.assertNowhere(code, logs)
		self.assertEqual(self.challenge_row(challenge).outcome, "verified")


class TestCompletion(VerificationTestCase):
	def test_complete_binds_contact_and_customer_rotates_credential_single_use(self) -> None:
		session_id, session = self.session()
		old = session[HEADER]
		challenge = self.challenge(session, self.phone)
		code = self.code_for(challenge)
		with captured_logs() as logs:
			response = self.complete(challenge, code)
		self.assertEqual(response.status, 200, response.body)
		message = response.message
		self.assertEqual(message["status"], "committed")
		self.assertEqual(set(message["data"]), COMPLETE_KEYS)
		self.assertEqual(message["data"]["session_id"], session_id)
		self.assertIs(message["data"]["verified"], True)
		new = message["data"]["session_token"]
		self.assertNotEqual(new, old)
		doc = self.session_doc(session_id)
		self.assertEqual(
			(doc.state, doc.verified_contact, doc.verified_customer),
			("verified", self.contact, SEED_CUSTOMER),
		)
		self.assertEqual(
			get_datetime(doc.verification_expires_at) - get_datetime(doc.verified_at),
			VERIFICATION_ABSOLUTE,
		)
		self.assertTrue(verification.verification_is_current(doc))
		self.assertEqual(sessions.hash_credential(new.split(".")[1], doc.token_salt), doc.token_hash)
		# Old credential refused; the rotated one binds.
		self.assertRefused(self.search(self.ai, header(old)), 401, "unauthenticated", "ai_session_invalid")
		self.assertEqual(self.search(self.ai, header(new)).status, 200)
		row = self.challenge_row(challenge)
		self.assertEqual((row.outcome, row.failed_attempts), ("verified", 0))
		self.assertTrue(row.consumed_at)
		# OC-13: one operation of the published kind with the published (empty) event list.
		ops = self.completions()
		self.assertEqual(len(ops), 1)
		published = PUBLISHED_METHODS[COMPLETE]
		self.assertEqual(published["kind"], COMPLETE_KIND)
		self.assertEqual(
			(ops[0].name, ops[0].kind, ops[0].session_id, ops[0].status),
			(message["operation_id"], COMPLETE_KIND, session_id, "committed"),
		)
		self.assertEqual(tuple(e.event_type for e in events_for(ops[0].name)), published["events"])
		self.assertEqual(set(frappe.parse_json(ops[0].result_redacted)), STORED_KEYS)
		rows = self.residue.audit_by_correlation(message["correlation_id"])
		self.assertEqual(
			[(r.result_code, r.outcome, r.operation, r.target_doctype, r.target_name) for r in rows],
			[("committed", "success", ops[0].name, SESSION, session_id)],
		)
		# Single use: a second completion (new key) is refused without evaluation.
		self.assertRefused(self.complete(challenge, code), 403, "policy_refused", "challenge_consumed")
		self.assertNowhere(code, logs)
		self.assertNowhere(new.split(".")[1], logs)

	def test_expired_challenge_is_refused_unread_and_uncounted(self) -> None:
		_sid, session = self.session()
		challenge = self.challenge(session, self.email)
		frappe.db.set_value(CHALLENGE, challenge, "expires_at", add_to_date(now_datetime(), seconds=-1))
		frappe.db.commit()
		self.assertRefused(self.read(challenge), 404, "not_found", "no_message")
		self.assertRefused(self.complete(challenge, "000000"), 403, "policy_refused", "challenge_expired")
		self.assertEqual(self.challenge_row(challenge).failed_attempts, 0)

	def test_missing_idempotency_key_and_unknown_fields_are_rejected_before_anything(self) -> None:
		_sid, session = self.session()
		challenge = self.challenge(session, self.email)
		headers = {**self.runtime.auth, **self.residue.correlation("nokey")}
		body = {"challenge_id": challenge, "verification_token": "000000"}
		self.assertRefused(
			http("POST", COMPLETE_PATH, headers=headers, json_body=body),
			400,
			"invalid_request",
			"idempotency_key_required",
		)
		# The §2 field name `code` is not accepted (S12: `verification_token`); neither is `session_token`.
		for extra in ({"code": "000000"}, {"session_token": session[HEADER]}):
			self.assertRefused(
				self.verify(session, self.email, extra=extra), 400, "invalid_request", "unknown_field"
			)
		self.assertEqual(self.challenge_row(challenge).failed_attempts, 0)

	def test_session_columns_and_windows_use_the_utc_clock_whatever_the_site_clock(self) -> None:
		"""SEC-02b stores every ``AI Session`` time as naive UTC (docs/12 §1.5). The verification flow must
		not read the site-local ``now_datetime`` for them. The site's own offset is irrelevant here: the
		module's ``now_datetime`` is patched 7 hours ahead of UTC, so a session column written or judged
		from it would be 7 hours off (and the session would look idle-expired) on a UTC site too."""
		session_id, session = self.session()
		with patch.object(
			verification, "now_datetime", side_effect=lambda: sessions.utcnow() + timedelta(hours=7)
		):
			challenge = self.challenge(session, self.email)
			code = self.code_for(challenge)  # judges the session's idle/absolute windows
			response = self.complete(challenge, code)
		self.assertEqual(response.status, 200, response.body)
		doc = self.session_doc(session_id)
		utc = sessions.utcnow()
		for column in ("verified_at", "last_activity_at"):
			self.assertLess(abs((get_datetime(doc.get(column)) - utc).total_seconds()), 120, column)
		self.assertEqual(
			get_datetime(doc.verification_expires_at) - get_datetime(doc.verified_at), VERIFICATION_ABSOLUTE
		)
		self.assertTrue(verification.verification_is_current(doc))
		self.assertEqual(
			sessions.iso_utc(doc.verification_expires_at), response.message["data"]["expires_at"]
		)  # RFC 3339 with +00:00

	def test_completion_is_refused_when_the_contact_no_longer_owns_the_delivery_reference(self) -> None:
		"""A challenge is bound to the contact reference it was issued for. If the Contact stopped owning
		that e-mail/phone before completion (changed away, or the reference now matches another Contact
		as well), completion fails with the generic ``verification_failed`` refusal: nothing is bound, the
		attempt counts against the budget exactly like a wrong code (existence hiding preserved)."""
		session_id, session = self.session()
		challenge = self.challenge(session, self.email)
		code = self.code_for(challenge)
		frappe.db.rollback()
		doc = frappe.get_doc("Contact", self.contact)
		doc.email_ids[0].email_id = f"{unique('moved')}@example.test"
		doc.save()
		frappe.db.commit()
		response = self.complete(challenge, code)
		self.assertRefused(response, 403, "policy_refused", "verification_failed")
		self.assertEqual(self.session_doc(session_id).state, "anonymous")
		row = self.challenge_row(challenge)
		self.assertEqual((row.outcome, row.failed_attempts, row.consumed_at), ("pending", 1, None))

		# The reference now also belongs to a second Contact: it no longer resolves to the challenge's.
		beta, beta_email, _beta_phone = self.make_contact("beta")
		session_id2, session2 = self.session()
		challenge2 = self.challenge(session2, beta_email)
		code2 = self.code_for(challenge2)
		frappe.db.rollback()
		clone = frappe.get_doc("Contact", self.contact)
		clone.append("email_ids", {"email_id": beta_email})
		clone.save()
		frappe.db.commit()
		self.assertRefused(self.complete(challenge2, code2), 403, "policy_refused", "verification_failed")
		self.assertEqual(self.session_doc(session_id2).state, "anonymous")
		self.assertEqual(beta, self.challenge_row(challenge2).contact)

	def test_replay_of_an_older_completion_cannot_reissue_a_credential(self) -> None:
		"""Two completions in one session (K1, then K2): only the latest one may be replayed into a fresh
		credential; the superseded one is refused without rotating anything. The second completion's audit
		row records the first one's references as previous."""
		session_id, session = self.session()
		key1, key2 = unique("key"), unique("key")
		first = self.challenge(session, self.email)
		done1 = self.complete(first, self.code_for(first), key=key1)
		self.assertEqual(done1.status, 200, done1.body)
		cred1 = done1.message["data"]["session_token"]
		second = self.challenge(header(cred1), self.email)
		done2 = self.complete(second, self.code_for(second), key=key2)
		self.assertEqual(done2.status, 200, done2.body)
		cred2 = done2.message["data"]["session_token"]

		stale = self.complete(first, "000000", key=key1)
		self.assertRefused(stale, 403, "policy_refused", "verification_not_recoverable")
		self.assertNotIn("session_token", frappe.as_json(stale.body))
		self.assertEqual(self.search(self.ai, header(cred2)).status, 200)  # not rotated by the refusal

		latest = self.complete(second, "000000", key=key2)
		self.assertEqual(latest.status, 200, latest.body)
		cred3 = latest.message["data"]["session_token"]
		self.assertNotEqual(cred3, cred2)
		self.assertEqual(self.search(self.ai, header(cred3)).status, 200)
		self.assertEqual(self.search(self.ai, header(cred2)).status, 401)

		diffs = [
			json.loads(r.allowed_diff)
			for r in frappe.get_all(
				"AI Action Log",
				filters={"operation": done2.message["operation_id"], "reason": ""},
				fields=["allowed_diff"],
			)
			if r.allowed_diff
		]
		self.assertEqual(
			diffs,
			[
				{
					"state": ["verified", "verified"],
					"verified_contact": [self.contact, self.contact],
					"verified_customer": [SEED_CUSTOMER, SEED_CUSTOMER],
				}
			],
		)
		self.assertEqual(self.session_doc(session_id).state, "verified")


	def test_only_the_completion_that_made_the_current_verification_replays_even_across_a_clock_step(self) -> None:
		"""Two completions in the same second, the second one under a clock that stepped BACK: the session's
		``verified_at`` stays strictly increasing, so exactly the newer completion matches it. A completion
		stored without a marker (written before the marker existed) fails closed."""
		session_id, session = self.session()
		key1, key2 = unique("key"), unique("key")
		first = self.challenge(session, self.email)
		done1 = self.complete(first, self.code_for(first), key=key1)
		self.assertEqual(done1.status, 200, done1.body)
		second = self.challenge(header(done1.message["data"]["session_token"]), self.email)
		code2 = self.code_for(second)
		with patch.object(sessions, "utcnow", return_value=sessions.utcnow() - timedelta(seconds=2)):
			done2 = self.complete(second, code2, key=key2)
		self.assertEqual(done2.status, 200, done2.body)
		self.assertEqual(set(done2.message["data"]), COMPLETE_KEYS)  # the marker is never returned
		frappe.db.rollback()
		verified = [
			frappe.db.sql(
				"SELECT verified_at FROM `tabAI Session` WHERE name = %s", (session_id,), as_dict=True
			)[0].verified_at
		]
		first_stamp = json.loads(
			frappe.db.get_value("AI Operation", done1.message["operation_id"], "result_redacted")
		)["verification_marker"]
		self.assertEqual(verified[0] - get_datetime(first_stamp), timedelta(microseconds=1))
		self.assertRefused(
			self.complete(first, "000000", key=key1), 403, "policy_refused", "verification_not_recoverable"
		)
		replay = self.complete(second, "000000", key=key2)
		self.assertEqual(replay.status, 200, replay.body)
		self.assertEqual(set(replay.message["data"]), COMPLETE_KEYS)

		# A legacy operation (no stored marker) fails closed.
		operation = done2.message["operation_id"]
		stored = json.loads(frappe.db.get_value("AI Operation", operation, "result_redacted"))
		stored.pop("verification_marker")
		frappe.db.set_value("AI Operation", operation, "result_redacted", json.dumps(stored), update_modified=False)
		frappe.db.commit()
		self.assertRefused(
			self.complete(second, "000000", key=key2), 403, "policy_refused", "verification_not_recoverable"
		)


class TestFailureBudget(VerificationTestCase):
	"""E2E-26: wrong code, nonexistent contact, lockout after 5 failures in 15 minutes; new challenges
	and new sessions do not reset the budget for the same target contact; no existence leak."""

	def test_failures_across_challenges_and_sessions_lock_the_target_contact(self) -> None:
		headers = [self.session()[1] for _ in range(4)]
		refs = (self.email, self.email.upper(), f" {self.email} ", self.email)
		challenges = [self.challenge(s, ref) for s, ref in zip(headers, refs, strict=True)]
		codes = [self.code_for(c) for c in challenges]
		for index, failures in ((0, 2), (1, 2), (2, 1)):
			for _ in range(failures):
				self.assertRefused(
					self.complete(challenges[index], wrong(codes[index])),
					403,
					"policy_refused",
					"verification_failed",
				)
		self.assertEqual([self.challenge_row(c).failed_attempts for c in challenges], [2, 2, 1, 0])
		# Locked: the fourth challenge (issued before the lock) with its CORRECT code is not evaluated.
		self.assertRefused(
			self.complete(challenges[3], codes[3]), 403, "policy_refused", "verification_locked"
		)
		row = self.challenge_row(challenges[3])
		self.assertEqual((row.failed_attempts, row.outcome), (0, "pending"))
		# A new session asking for a new challenge for the same target: refused, in any formatting.
		_sid, fresh = self.session()
		for ref in (self.email, self.email.upper()):
			self.assertRefused(
				self.verify(fresh, ref), 403, "policy_refused", "verification_locked", action=VERIFY
			)
		# Unrelated contact: unaffected.
		_other, other_email, _phone = self.make_contact("beta")
		self.assertEqual(self.verify(fresh, other_email).status, 200)
		# The lock ends 15 minutes after the last counted failure.
		frappe.db.sql(
			f"UPDATE `tab{CHALLENGE}` SET modified = %s WHERE name IN %s",
			(now_datetime() - LOCK - timedelta(minutes=1), tuple(challenges[:3])),
		)
		frappe.db.commit()
		self.assertEqual(self.verify(fresh, self.email).status, 200)

	def test_five_failures_on_one_challenge_fail_it(self) -> None:
		session_id, session = self.session()
		challenge = self.challenge(session, self.email)
		code = self.code_for(challenge)
		for _ in range(FAILURE_LIMIT):
			self.assertRefused(
				self.complete(challenge, wrong(code)), 403, "policy_refused", "verification_failed"
			)
		row = self.challenge_row(challenge)
		self.assertEqual((row.failed_attempts, row.outcome), (FAILURE_LIMIT, "failed"))
		self.assertRefused(self.complete(challenge, code), 403, "policy_refused", "challenge_failed")
		self.assertEqual(self.session_doc(session_id).state, "anonymous")

	def test_session_budget_spans_target_references(self) -> None:
		_sid, session = self.session()
		for index in range(FAILURE_LIMIT):
			challenge = self.challenge(session, f"{unique(f'ghost{index}')}@example.test")
			self.assertRefused(
				self.complete(challenge, "000000"), 403, "policy_refused", "verification_failed"
			)
		self.assertRefused(
			self.verify(session, f"{unique('ghost')}@example.test"),
			403,
			"policy_refused",
			"verification_locked",
		)
		_sid2, other_session = self.session()
		self.assertEqual(self.verify(other_session, f"{unique('ghost')}@example.test").status, 200)

	def test_unknown_contact_is_indistinguishable_and_never_verifiable(self) -> None:
		_known_sid, known_session = self.session()
		unknown_sid, unknown_session = self.session()
		unknown_ref = f"{unique('nobody')}@example.test"
		known = self.challenge(known_session, self.email)
		unknown = self.challenge(unknown_session, unknown_ref)
		known_code = self.code_for(known)
		self.assertRefused(self.read(unknown), 404, "not_found", "no_message")  # nothing delivered
		for _ in range(FAILURE_LIMIT):
			pair = (self.complete(known, wrong(known_code)), self.complete(unknown, wrong(known_code)))
			self.assertEqual(pair[0].status, pair[1].status)
			self.assertEqual(without_correlation(pair[0].message), without_correlation(pair[1].message))
			rows = [self.residue.audit_by_correlation(r.message["correlation_id"]) for r in pair]
			self.assertEqual(
				[[(r.result_code, r.reason) for r in group] for group in rows],
				[[("policy_refused", "verification_failed")]] * 2,
			)
		locked = (self.verify(known_session, self.email), self.verify(unknown_session, unknown_ref))
		self.assertEqual([r.status for r in locked], [403, 403])
		self.assertEqual(without_correlation(locked[0].message), without_correlation(locked[1].message))
		self.assertEqual(self.session_doc(unknown_sid).state, "anonymous")


class TestConcurrencyAndRecovery(VerificationTestCase):
	def concurrent_pair(self, challenge: str, code: str, keys: tuple[str, str]) -> list[Response]:
		"""The first request holds its locks right after its claim while the second one starts."""
		entered, release = threading.Event(), threading.Event()

		def hold(name: str) -> None:
			if name == "claimed" and not entered.is_set():
				entered.set()
				release.wait(30)

		body = {"challenge_id": challenge, "verification_token": code}
		with patch.object(journal, "_checkpoint", side_effect=hold):
			first, box1 = start_http(
				"POST", COMPLETE_PATH, headers=self.complete_headers(None, keys[0], "race-1"), json_body=body
			)
			self.assertTrue(entered.wait(30))
			second, box2 = start_http(
				"POST", COMPLETE_PATH, headers=self.complete_headers(None, keys[1], "race-2"), json_body=body
			)
			time.sleep(1.0)  # the second request now waits for the session row lock
			release.set()
			first.join(90)
			second.join(90)
		for box in (box1, box2):
			if "error" in box:
				raise box["error"]
		return [box1["response"], box2["response"]]

	def test_concurrent_double_complete_exactly_one_success(self) -> None:
		session_id, session = self.session()
		challenge = self.challenge(session, self.email)
		code = self.code_for(challenge)
		winner, loser = self.concurrent_pair(challenge, code, (unique("key"), unique("key")))
		self.assertEqual(winner.status, 200, winner.body)
		self.assertRefused(loser, 403, "policy_refused", "challenge_consumed")
		self.assertEqual(len(self.completions()), 1)
		self.assertEqual(self.search(self.ai, header(winner.message["data"]["session_token"])).status, 200)
		self.assertEqual(self.challenge_row(challenge).failed_attempts, 0)
		self.assertEqual(self.session_doc(session_id).state, "verified")

	def test_concurrent_same_key_pair_replays_and_only_the_last_credential_binds(self) -> None:
		_session_id, session = self.session()
		challenge = self.challenge(session, self.email)
		code = self.code_for(challenge)
		key = unique("key")
		first, second = self.concurrent_pair(challenge, code, (key, key))
		self.assertEqual((first.status, second.status), (200, 200), (first.body, second.body))
		self.assertEqual(first.message["operation_id"], second.message["operation_id"])
		self.assertEqual(len(self.completions()), 1)
		old, new = first.message["data"]["session_token"], second.message["data"]["session_token"]
		self.assertRefused(self.search(self.ai, header(old)), 401, "unauthenticated", "ai_session_invalid")
		self.assertEqual(self.search(self.ai, header(new)).status, 200)

	def test_oc2_replay_issues_fresh_credential_to_the_owner_only(self) -> None:
		session_id, session = self.session()
		challenge = self.challenge(session, self.email)
		code = self.code_for(challenge)
		key = unique("key")
		first = self.complete(challenge, code, key=key)
		self.assertEqual(first.status, 200, first.body)
		lost = first.message["data"]["session_token"]
		# The replay carries no valid X-AI-Session and not even the right code: never evaluated.
		replay = self.complete(challenge, "not-the-code", key=key, label="replay")
		self.assertEqual(replay.status, 200, replay.body)
		self.assertEqual(replay.message["operation_id"], first.message["operation_id"])
		fresh = replay.message["data"]["session_token"]
		self.assertNotEqual(fresh, lost)
		self.assertEqual(
			{k: v for k, v in replay.message["data"].items() if k != "session_token"},
			{k: v for k, v in first.message["data"].items() if k != "session_token"},
		)
		self.assertRefused(self.search(self.ai, header(lost)), 401, "unauthenticated", "ai_session_invalid")
		self.assertEqual(self.search(self.ai, header(fresh)).status, 200)
		self.assertEqual(self.challenge_row(challenge).failed_attempts, 0)
		reissued = self.residue.audit_rows(reason="credential_reissued")
		self.assertEqual(
			[(r.operation, r.target_name, r.outcome) for r in reissued],
			[(first.message["operation_id"], session_id, "success")],
		)
		# Another trusted runtime with the same key: refused, no credential; the receptionist: by role.
		other = self.residue.user("rt-other", [TRUSTED_ROLE])
		foreign = self.complete(challenge, code, other, key=key)
		self.assertRefused(foreign, 403, "policy_refused", "challenge_invalid")
		self.assertNotIn("session_token", frappe.as_json(foreign.body))
		self.assertRefused(self.complete(challenge, code, self.ai, key=key), 403, "forbidden", "role_missing")
		# A changed request (another challenge of the session) under the same key: conflict, unevaluated.
		second = self.challenge(header(fresh), self.email)
		self.assertRefused(
			self.complete(second, "000000", key=key), 409, "idempotency_conflict", "request_mismatch"
		)
		self.assertEqual(self.challenge_row(second).failed_attempts, 0)
		# Authorization lost before the replay: refused, no credential; the current credential kept.
		frappe.db.delete(
			"Has Role", {"parent": self.runtime.user, "parenttype": "User", "role": TRUSTED_ROLE}
		)
		frappe.db.commit()
		frappe.clear_cache(user=self.runtime.user)
		self.assertRefused(self.complete(challenge, code, key=key), 403, "forbidden", "role_missing")
		self.assertEqual(self.search(self.ai, header(fresh)).status, 200)

	def test_verified_state_ends_with_the_session_and_replay_is_refused(self) -> None:
		session_id, session = self.session()
		key = unique("key")
		challenge = self.challenge(session, self.email)
		completed = self.complete(challenge, self.code_for(challenge), key=key)
		credential = completed.message["data"]["session_token"]
		self.assertEqual(self.end(self.runtime, header(credential)).status, 200)
		self.assertFalse(verification.verification_is_current(self.session_doc(session_id)))
		replay = self.complete(challenge, "000000", key=key)
		self.assertRefused(replay, 401, "session_expired", "ai_session_ended")
		self.assertNotIn("session_token", frappe.as_json(replay.body))
		self.assertRefused(
			self.verify(header(credential), self.email), 401, "session_expired", "ai_session_ended"
		)

	def test_verification_expiry_absolute_and_idle(self) -> None:
		session_id, session = self.session()
		key = unique("key")
		challenge = self.challenge(session, self.email)
		self.assertEqual(self.complete(challenge, self.code_for(challenge), key=key).status, 200)
		self.assertTrue(verification.verification_is_current(self.session_doc(session_id)))
		past = add_to_date(sessions.utcnow(), seconds=-1)  # AI Session times are naive UTC (docs/12 §1.5)
		frappe.db.set_value(SESSION, session_id, "verification_expires_at", past, update_modified=False)
		frappe.db.commit()
		self.assertFalse(verification.verification_is_current(self.session_doc(session_id)))
		self.assertRefused(
			self.complete(challenge, "000000", key=key),
			403,
			"policy_refused",
			"verification_not_recoverable",
		)
		doc = self.session_doc(session_id)
		doc.verification_expires_at = add_to_date(sessions.utcnow(), minutes=10)
		doc.last_activity_at = add_to_date(sessions.utcnow(), minutes=-16)  # 15 minutes idle exceeded
		self.assertFalse(verification.verification_is_current(doc))

	def test_e13_completion_locks_after_a_concurrent_change_under_both_isolation_settings(self) -> None:
		"""Another connection changes the challenge after this transaction's read view exists; the
		completion starts a fresh transaction before its locking reads (MariaDB 11.8 CI default: ON)."""
		frappe.db.rollback()
		supported = frappe.db.sql("SHOW SESSION VARIABLES LIKE 'innodb_snapshot_isolation'")
		original = supported[0][1] if supported else None

		def restore() -> None:
			frappe.db.rollback()
			if original is not None:
				frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {original}")
			frappe.set_user("Administrator")

		self.addCleanup(restore)
		for setting in ("OFF", "ON") if supported else (None,):
			frappe.db.rollback()
			if setting is not None:
				frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {setting}")
			frappe.set_user(self.runtime.user)
			doc, _token = sessions.start_session(
				channel="simulated", external_session_ref=unique("ref"), service_user=self.ai.user
			)
			challenge = str(verification.issue_challenge(doc, self.email).name)
			frappe.db.commit()
			frappe.db.get_value(CHALLENGE, challenge, "failed_attempts")  # read view before the change

			def count_elsewhere(name: str = challenge) -> None:
				frappe.db.set_value(CHALLENGE, name, "failed_attempts", 1)

			in_new_connection(count_elsewhere)
			target = verification.lock_for_completion(challenge)
			self.assertEqual(target.challenge.failed_attempts, 1, setting)
			with self.assertRaises(PolicyRefused):
				verification.check_attempt(target, "not-the-code")
			self.assertEqual(self.challenge_row(challenge).failed_attempts, 2, setting)


class TestVerificationRoutes(VerificationTestCase):
	"""E-01, E-02, E-03, E-09 for the three verification methods."""

	def test_e09_served_and_rejected_aliases(self) -> None:
		_sid, session = self.session()
		for prefix, suffix in (("/api/method/", ""), ("/api/v1/method/", ""), ("/api/method/", "/")):
			verified = self.verify(session, self.email, path=f"{prefix}{VERIFY}{suffix}")
			self.assertEqual(verified.status, 200, (prefix, suffix, verified.body))
			challenge = verified.message["data"]["challenge_id"]
			read = self.read(challenge, path=f"{prefix}{READ}{suffix}")
			self.assertEqual(read.status, 200, read.body)
			code = read.message["data"]["verification_token"]
			done = self.complete(challenge, code, path=f"{prefix}{COMPLETE}{suffix}")
			self.assertEqual(done.status, 200, done.body)
			session = header(done.message["data"]["session_token"])
			for method in (VERIFY, READ, COMPLETE):
				corr = self.residue.correlation("alias-anon")
				response = http("POST", f"{prefix}{method}{suffix}", headers=corr, json_body={})
				self.assertError(response, 401, "unauthenticated")
				self.assertOneDenialRow(corr["X-Correlation-ID"], actor="Guest", action=method)
		for method in (VERIFY, READ, COMPLETE):
			for path, body in (
				(f"/api/v2/method/{method}", {}),
				(f"/api/method/{method}/extra", {}),
				("/", {"cmd": method}),
				("/api/method/frappe.ping", {"cmd": method}),
			):
				for principal, status, code in (
					(self.runtime, 404, "route_not_supported"),
					(None, 401, "unauthenticated"),
				):
					corr = self.residue.correlation("alias-rejected")
					auth = principal.auth if principal else {}
					headers = {**auth, **session, **corr, "Idempotency-Key": unique("key")}
					response = http("POST", path, headers=headers, json_body=body)
					self.assertError(response, status, code)
					self.assertOneDenialRow(corr["X-Correlation-ID"], action=method)

	def test_e03_mcp_call_method_refused_and_audited(self) -> None:
		session_id, session = self.session()
		challenge = self.challenge(session, self.email)
		agent = self.residue.user("agent", ["Agent"])
		previous = frappe.db.get_single_value("System Settings", "enable_mcp")

		def restore() -> None:
			frappe.db.rollback()
			frappe.db.set_single_value("System Settings", "enable_mcp", previous)
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.set_single_value("System Settings", "enable_mcp", 1)
		frappe.db.commit()
		args = {
			VERIFY: {"contact_ref": self.email},
			READ: {"challenge_id": challenge},
			COMPLETE: {"challenge_id": challenge, "verification_token": "000000"},
		}
		for method in (VERIFY, READ, COMPLETE):
			for path in ("/api/v2/mcp", "/api/v2/mcp/"):
				for principal, status in ((agent, 200), (self.runtime, 403), (self.ai, 403), (None, 401)):
					corr = self.residue.correlation("mcp")
					auth = principal.auth if principal else {}
					call = {"name": "call_method", "arguments": {"method": method, "args": args[method]}}
					response = http(
						"POST",
						path,
						headers={**auth, **corr, "Accept": "application/json"},
						json_body={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
					)
					self.assertEqual(response.status, status, (method, path, response.body))
					if status == 200:
						self.assertTrue(response.body["result"]["isError"], response.body)
					# A Desk user without a Nod role is refused by the default-deny gate (I3), before the transport runs.
					reason = NATIVE_MCP_REFUSED if status == 200 else "mcp_transport_refused"
					action = "mcp_tool_refused" if status == 200 else method
					row = self.assertOneDenialRow(corr["X-Correlation-ID"], action=action, reason=reason)
					self.assertIn('"route": "mcp"', row.details)
		# Nothing was read, counted or issued through MCP: the code is still undelivered.
		self.assertEqual(self.challenge_row(challenge).failed_attempts, 0)
		self.assertEqual(self.count(CHALLENGE, {"session": session_id}), 1)
		self.code_for(challenge)

	def test_e01_e02_csrf_failure_and_malformed_json(self) -> None:
		password = frappe.generate_hash(length=24)
		runtime = self.residue.user("rt-login", [TRUSTED_ROLE], keys=False, password=password)
		login = http("POST", "/api/method/login", data={"usr": runtime.user, "pwd": password})
		self.assertEqual(login.status, 200, login.body)
		sid = login.cookies["sid"]
		token = frappe.generate_hash()
		cached = frappe.cache.hget("session", sid)
		cached["data"]["csrf_token"] = token
		frappe.cache.hset("session", sid, cached)
		_session_id, session = self.session()
		challenge = self.challenge(session, self.email)
		body = {"challenge_id": challenge, "verification_token": "000000"}
		cookie = {"Cookie": f"sid={sid}", "Idempotency-Key": unique("key")}
		corr = self.residue.correlation("csrf")
		response = http("POST", COMPLETE_PATH, headers={**cookie, **corr}, json_body=body)
		self.assertRefused(response, 401, "unauthenticated", "credential_rejected", action=COMPLETE)
		# Control: with the session's token the request reaches the method (not the owner: refused).
		ok = http("POST", COMPLETE_PATH, headers={**cookie, "X-Frappe-CSRF-Token": token}, json_body=body)
		self.assertError(ok, 403, "policy_refused")
		self.assertEqual(self.challenge_row(challenge).failed_attempts, 0)

		corr = self.residue.correlation("badjson")
		response = http(
			"POST",
			COMPLETE_PATH,
			headers={**self.runtime.auth, **corr, "Idempotency-Key": unique("key")},
			data='{"challenge_id": ',
			content_type="application/json",
		)
		self.assertError(response, 400, "invalid_request")
		self.assertOneDenialRow(corr["X-Correlation-ID"], action=COMPLETE, outcome="denied")
		self.assertEqual(self.completions(), [])


class TestVerificationRedaction(VerificationTestCase):
	"""E-07 / S12: the native mask verified on Frappe's own error path for ``verification_token``, and
	forced errors on the real verification paths leave the code, the credential and synthetic markers in
	no Error Log field, no AI Action Log row, no other record and no log output."""

	def test_s12_frappe_native_mask_covers_the_verification_token_field(self) -> None:
		marker, title = unique("mask"), unique("snapshot")
		saved_request = getattr(frappe.local, "request", None)
		saved_form = frappe.local.form_dict
		frappe.local.request = frappe._dict(method="POST", path="/api/method/frappe.ping", referrer=None)
		frappe.local.form_dict = frappe._dict({"verification_token": marker, "challenge_id": "visible"})
		try:
			metadata = frappe.parse_json(get_error_metadata())
			self.assertEqual(metadata["form_dict"]["verification_token"], "********")
			self.assertEqual(metadata["form_dict"]["challenge_id"], "visible")  # control
			try:
				raise RuntimeError(title)
			except RuntimeError as exc:
				log_error_snapshot(exc)
		finally:
			if saved_request is None:
				del frappe.local.request
			else:
				frappe.local.request = saved_request
			frappe.local.form_dict = saved_form

		def remove() -> None:
			frappe.db.rollback()
			frappe.db.delete("Error Log", {"method": title})
			frappe.db.commit()

		self.addCleanup(remove)
		save_to_db()
		frappe.db.commit()
		rows = frappe.get_all("Error Log", filters={"method": title}, fields=["*"])
		self.assertEqual(len(rows), 1)
		self.assertNotIn(marker, frappe.as_json(rows[0]))

	def assertSanitizedFailure(self, response: Response) -> None:
		self.assertEqual((response.status, response.message["code"]), (500, "internal_error"), response.body)
		rows = self.residue.audit_by_correlation(response.message["correlation_id"])
		self.assertEqual([(r.result_code, r.outcome) for r in rows], [("internal_error", "failed")])

	def test_forced_errors_on_verify_and_read_leak_nothing(self) -> None:
		marker = unique("s12-marker")
		session_id, session = self.session()
		# (1) Pre-dispatch binding failure; marker in the reference, the Referer and the message.
		failing = patch.object(sessions, "validate_session", side_effect=RuntimeError(f"bind {marker}"))
		with captured_logs() as logs, failing:
			headers = {
				**self.ai.auth,
				**session,
				**self.residue.correlation("s12-pre"),
				"Referer": f"https://referrer.example.test/{marker}",
			}
			body = {"contact_ref": f"{marker}@example.test"}
			response = http("POST", VERIFY_PATH, headers=headers, json_body=body)
		self.assertSanitizedFailure(response)
		self.assertNowhere(marker, logs)
		self.assertNowhere(session[HEADER].split(".")[1], logs)

		# (2) verify_customer fails after the code was generated: nothing kept, nothing delivered.
		codes: list[str] = []
		original_new_code = verification._new_code

		def capture(deliverable: bool) -> str:
			codes.append(original_new_code(deliverable))
			return codes[-1]

		def fail_audit(**_kwargs: Any) -> None:
			raise RuntimeError(f"audit failed {codes[-1]} {marker}")

		puts: list[str] = []
		with captured_logs() as logs, patch.object(verification, "_new_code", side_effect=capture):
			with patch.object(verification_api, "log_action", side_effect=fail_audit):
				with patch.object(verification, "_outbox_put", side_effect=lambda c, *_: puts.append(c)):
					response = self.verify(session, self.email, label="s12-body")
		self.assertSanitizedFailure(response)
		self.assertEqual(self.count(CHALLENGE, {"session": session_id}), 0)
		self.assertEqual(puts, [])  # rolled back: the after-commit delivery never ran
		self.assertNowhere(codes[-1], logs)
		self.assertNowhere(marker, logs)

		# (3) read_verification_token fails after the code was read.
		challenge = self.challenge(session, self.email)
		read_codes: list[str] = []
		original_pop = verification._outbox_pop

		def pop(name: str) -> str | None:
			value = original_pop(name)
			read_codes.append(value or "")
			return value

		def fail_read_audit(**_kwargs: Any) -> None:
			raise RuntimeError(f"audit failed {read_codes[-1]} {marker}")

		with captured_logs() as logs, patch.object(verification, "_outbox_pop", side_effect=pop):
			with patch.object(verification_api, "log_action", side_effect=fail_read_audit):
				response = self.read(challenge)
		self.assertSanitizedFailure(response)
		self.assertRegex(read_codes[-1], r"\A\d{6}\Z")
		self.assertNowhere(read_codes[-1], logs)
		self.assertNowhere(marker, logs)

	def test_forced_errors_on_complete_leak_nothing_and_change_nothing(self) -> None:
		marker = unique("s12-marker")
		session_id, session = self.session()
		challenge = self.challenge(session, self.email)
		code = self.code_for(challenge)
		# (1) A failure on the real path with the marker IN verification_token.
		with captured_logs() as logs:
			with patch.object(verification, "lock_for_completion", side_effect=RuntimeError(marker)):
				response = self.complete(challenge, marker, label="s12-lock")
		self.assertSanitizedFailure(response)
		self.assertNowhere(marker, logs)
		# (2) A wrong attempt carrying the marker: refused and counted, the marker recorded nowhere.
		with captured_logs() as logs:
			refused = self.complete(challenge, marker)
		self.assertRefused(refused, 403, "policy_refused", "verification_failed")
		self.assertNowhere(marker, logs)
		self.assertEqual(self.challenge_row(challenge).failed_attempts, 1)

		# (3) The correct code, failing after the credential was rotated: everything rolled back.
		issued: list[str] = []
		original_secret = sessions._new_secret

		def capture() -> tuple[str, str, str]:
			value = original_secret()
			issued.append(value[0])
			return value

		def fail(name: str) -> None:
			if name == "domain_written":
				raise RuntimeError(f"staged write failed {issued[-1]} {code} {marker}")

		with captured_logs() as logs, patch.object(sessions, "_new_secret", side_effect=capture):
			with patch.object(journal, "_checkpoint", side_effect=fail):
				response = self.complete(challenge, code, label="s12-body")
		self.assertSanitizedFailure(response)
		self.assertEqual(self.session_doc(session_id).state, "anonymous")
		row = self.challenge_row(challenge)
		self.assertEqual((row.outcome, row.consumed_at, row.failed_attempts), ("pending", None, 1))
		self.assertEqual(self.completions(), [])
		self.assertEqual(self.search(self.ai, session).status, 200)  # the old credential still binds
		for secret in (issued[-1], code, marker):
			self.assertNowhere(secret, logs)

	def test_commit_time_failure_on_complete_is_enveloped_audited_and_redacted(self) -> None:
		marker = unique("s12-commit")
		session_id, session = self.session()
		challenge = self.challenge(session, self.email)
		code = self.code_for(challenge)
		issued: list[str] = []
		failed: list[bool] = []
		original_secret = sessions._new_secret
		db_class = type(frappe.local.db)  # frappe.db is a LocalProxy; patch the real connection class
		original_commit = db_class.commit
		test_thread = threading.current_thread()

		def capture() -> tuple[str, str, str]:
			value = original_secret()
			issued.append(value[0])
			return value

		def flaky_commit(db: Any, *args: Any, **kwargs: Any) -> Any:
			if issued and not failed and threading.current_thread() is not test_thread:
				failed.append(True)
				raise RuntimeError(f"commit failed {issued[-1]} {code} {marker}")
			return original_commit(db, *args, **kwargs)

		with captured_logs() as logs, patch.object(sessions, "_new_secret", side_effect=capture):
			with patch.object(db_class, "commit", flaky_commit):
				response = self.complete(challenge, code, label="s12-commit")
		self.assertEqual(failed, [True])
		self.assertSanitizedFailure(response)
		self.assertNotIn("session_token", frappe.as_json(response.body))
		self.assertEqual(self.session_doc(session_id).state, "anonymous")
		self.assertEqual(self.challenge_row(challenge).outcome, "pending")
		self.assertEqual(self.completions(), [])
		for secret in (issued[-1], code, marker):
			self.assertNowhere(secret, logs)
		diagnostics = frappe.get_all(
			"Error Log",
			filters={"error": ["like", f"%{response.message['correlation_id']}%"]},
			fields=["method", "metadata"],
		)
		self.assertEqual(len(diagnostics), 1)
		self.assertIn(COMPLETE, diagnostics[0].method)
