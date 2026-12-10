"""SEC-02b proofs on the pinned site: AI Session core + boundary binding (docs/12 §1.5, §7.3 SEC-02b).

Committing tests over Frappe's real WSGI application (each request on its own connection, see
tests/support.py); everything a test commits is removed in cleanup and the CI residue check asserts
nothing is left (``AI Session (any)`` included). Expected values are literals from docs/12, never
production constants (E-14).
"""

from __future__ import annotations

import base64
import logging
import threading
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import frappe
from frappe.deferred_insert import save_to_db
from frappe.installer import update_site_config
from frappe.utils import add_to_date, now_datetime
from frappe.utils.error import get_error_metadata, log_error_snapshot

from ai_call_center import boundary, journal, sessions
from ai_call_center.api import session as session_api
from ai_call_center.boundary import AI_RECEPTIONIST, AIRequest
from ai_call_center.tests.support import (
	NATIVE_MCP_REFUSED,
	PUBLISHED_METHODS,
	Principal,
	Response,
	events_for,
	http,
	in_new_connection,
	notes_titled,
	operations_for,
	unique,
)
from ai_call_center.tests.test_boundary import BoundaryTestCase

# docs/12 literals (§1, §1.5, §2, §2.1).
START = "ai_call_center.api.session.start_session"
END = "ai_call_center.api.session.end_session"
SEARCH = "ai_call_center.api.kb.search_kb"
PROBE = "ai_call_center.api.testonly.journal_probe"
START_PATH, END_PATH = f"/api/method/{START}", f"/api/method/{END}"
SEARCH_PATH, PROBE_PATH = f"/api/method/{SEARCH}", f"/api/method/{PROBE}"
TRUSTED_ROLE = "AI Trusted Runtime"
HEADER = "X-AI-Session"
RECEPTIONIST_KEY = "ai_call_center_receptionist_user"
START_KIND = "session.start"
DATA_KEYS = {"session_id", "session_token", "expires_at"}


@contextmanager
def captured_logs() -> Iterator[list[str]]:
	"""Every log record any handler emits while the block runs (all threads), with its traceback."""
	records: list[str] = []
	original = logging.Handler.handle

	def handle(handler: logging.Handler, record: logging.LogRecord) -> Any:
		try:
			text = record.getMessage()
		except Exception:
			text = str(record.msg)
		if record.exc_info:
			text += "".join(traceback.format_exception(*record.exc_info))
		records.append(text)
		return original(handler, record)

	with patch.object(logging.Handler, "handle", handle):
		yield records


def header(token: str) -> dict[str, str]:
	return {HEADER: token}


def without_correlation(message: dict[str, Any]) -> dict[str, Any]:
	return {k: v for k, v in message.items() if k != "correlation_id"}


class SessionTestCase(BoundaryTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.since = add_to_date(now_datetime(), seconds=-5)
		self.ai = self.residue.user("ai", [AI_RECEPTIONIST])
		self.runtime = self.residue.user("rt", [TRUSTED_ROLE])
		self.configure_receptionist(self.ai.user)

	def configure_receptionist(self, user: str) -> None:
		"""Server configuration (site config), never request input: bind new sessions to ``user``."""
		original = frappe.conf.get(RECEPTIONIST_KEY)

		def restore() -> None:
			update_site_config(RECEPTIONIST_KEY, original or "None")
			if original:
				frappe.local.conf[RECEPTIONIST_KEY] = original
			else:
				frappe.local.conf.pop(RECEPTIONIST_KEY, None)

		update_site_config(RECEPTIONIST_KEY, user)
		frappe.local.conf[RECEPTIONIST_KEY] = user
		self.addCleanup(restore)

	@staticmethod
	def count(doctype: str, filters: dict[str, Any]) -> int:
		frappe.db.rollback()  # fresh snapshot: read what the request connections committed
		return frappe.db.count(doctype, filters)

	def start(
		self,
		principal: Principal | None = None,
		*,
		key: str | None = None,
		ref: str | None = None,
		channel: str = "simulated",
		path: str = START_PATH,
		extra: dict[str, Any] | None = None,
		label: str = "start",
	) -> Response:
		headers = {
			**(principal or self.runtime).auth,
			**self.residue.correlation(label),
			"Idempotency-Key": key or unique("key"),
		}
		body = {"channel": channel, "external_session_ref": ref or unique("ref"), **(extra or {})}
		return http("POST", path, headers=headers, json_body=body)

	def started(self, **kwargs: Any) -> tuple[str, str]:
		"""(session_id, credential) of a successful start_session."""
		response = self.start(**kwargs)
		self.assertEqual(response.status, 200, response.body)
		return response.message["data"]["session_id"], response.message["data"]["session_token"]

	def search(self, principal: Principal, session: dict[str, str] | None = None, **query: Any) -> Response:
		headers = {**principal.auth, **(session or {}), **self.residue.correlation("search")}
		return http("GET", SEARCH_PATH, headers=headers, query={"query": "Demo Clinic", **query})

	def end(
		self, principal: Principal, session: dict[str, str] | None, outcome: str = "resolved_by_ai"
	) -> Response:
		headers = {**principal.auth, **(session or {}), **self.residue.correlation("end")}
		return http("POST", END_PATH, headers=headers, json_body={"outcome": outcome})

	def assertRefused(self, response: Response, status: int, code: str, reason: str, **row: Any) -> Any:
		message = self.assertError(response, status, code)  # exactly the error keys: no credential
		row.setdefault("outcome", "conflict" if status == 409 else "denied")  # docs/12 §1.2 audit outcome
		return self.assertOneDenialRow(message["correlation_id"], reason=reason, **row)

	def session_row(self, name: str) -> Any:
		frappe.db.rollback()
		return frappe.db.get_value(
			"AI Session",
			name,
			["name", "owner", "service_user", "business", "state", "token_hash", "token_salt", "outcome"],
			as_dict=True,
		)

	def assertNowhere(self, secret: str, logs: list[str] | None = None) -> None:
		"""The secret is in no Error Log field, AI Action Log row, Version, AI Operation, AI Session row
		or captured log line (Frappe's deferred error snapshots are flushed first)."""
		save_to_db()
		frappe.db.commit()
		for doctype in ("Error Log", "AI Action Log", "Version", "AI Operation", "AI Session"):
			rows = frappe.get_all(doctype, filters={"creation": [">=", self.since]}, fields=["*"])
			self.assertFalse([r.name for r in rows if secret in frappe.as_json(r)], (doctype, "leak"))
		for line in logs or []:
			self.assertNotIn(secret, line)


class TestSessionLifecycle(SessionTestCase):
	def test_start_issues_hashed_256_bit_credential_for_configured_receptionist_end_revokes(self) -> None:
		with captured_logs() as logs:
			ref = unique("ref")
			response = self.start(ref=ref)
			self.assertEqual(response.status, 200, response.body)
			message = response.message
			self.assertEqual(message["status"], "committed")
			self.assertEqual(set(message["data"]), DATA_KEYS)
			session_id, token = message["data"]["session_id"], message["data"]["session_token"]
			name, secret = token.split(".")
			self.assertEqual(name, session_id)
			self.assertEqual(len(base64.urlsafe_b64decode(secret + "=")), 32)  # 256 bits

			row = self.session_row(session_id)
			self.assertEqual(
				(row.service_user, row.owner, row.state), (self.ai.user, self.runtime.user, "anonymous")
			)
			self.assertEqual(row.business, frappe.db.get_single_value("AI Settings", "business"))
			self.assertNotIn(secret, frappe.as_json(row))  # salted hash + salt only
			self.assertEqual(sessions.hash_credential(secret, row.token_salt), row.token_hash)

			# OC-13: keyed, kind session.start, no §4 event row; the journal stores no credential.
			ops = operations_for(self.runtime.user)
			self.assertEqual(len(ops), 1)
			published = PUBLISHED_METHODS[START]
			self.assertEqual((ops[0].kind, ops[0].session_id), (published["kind"], "none"))
			self.assertEqual(ops[0].kind, START_KIND)
			self.assertEqual(tuple(e.event_type for e in events_for(ops[0].name)), published["events"])
			self.assertEqual(set(frappe.parse_json(ops[0].result_redacted)), {"session_id", "expires_at"})

			# The receptionist service user uses the anonymous session (S6); the trusted runtime that
			# started it ends it (normal call termination).
			self.assertEqual(self.search(self.ai, header(token)).status, 200)
			ended = self.end(self.runtime, header(token), "resolved_by_ai")
			self.assertEqual(ended.status, 200, ended.body)
			self.assertEqual(set(ended.message["data"]), {"session_id", "ended_at"})
			after = self.session_row(session_id)
			self.assertEqual((after.state, after.outcome), ("ended", "resolved_by_ai"))
			self.assertRefused(
				self.search(self.ai, header(token)), 401, "session_expired", "ai_session_ended"
			)
			# A second end (replay/double end) is refused like any use of an ended session.
			self.assertRefused(
				self.end(self.runtime, header(token)), 401, "session_expired", "ai_session_ended"
			)
			# The external reference may start a new session once the previous one has ended.
			self.assertEqual(self.start(ref=ref).status, 200)
		self.assertNowhere(token, logs)
		self.assertNowhere(secret, logs)

	def test_e2e25_client_supplied_business_role_or_principal_rejected(self) -> None:
		business = frappe.db.get_single_value("AI Settings", "business")
		for extra in (
			{"business": "Other Business"},
			{"role": "System Manager"},
			{"service_user": self.runtime.user},
			{"state": "verified"},
			{"session_token": unique("token")},
		):
			self.assertRefused(
				self.start(extra=extra, label="e2e25"), 400, "invalid_request", "unknown_field"
			)
		self.assertRefused(self.start(channel="phone"), 400, "invalid_request", "field_choice")
		self.assertEqual(self.count("AI Session", {"owner": self.runtime.user}), 0)
		self.assertEqual(frappe.db.get_single_value("AI Settings", "business"), business)

	def test_start_only_by_trusted_runtime_and_end_only_by_bound_callers(self) -> None:
		"""S1/S2 + E-06: the conversational AI principal, staff, Administrator and Guest cannot start a
		session; end_session needs the trusted-runtime role and a session bound to the caller."""
		agent = self.residue.user("agent", ["Agent"])
		self.assertRefused(self.start(self.ai), 403, "forbidden", "role_missing", actor=self.ai.user)
		self.assertRefused(self.start(agent), 403, "forbidden", "role_missing")
		admin_headers = self.admin_auth()
		corr = self.residue.correlation("admin")
		response = http(
			"POST",
			START_PATH,
			headers={**admin_headers, **corr, "Idempotency-Key": unique("key")},
			json_body={"channel": "simulated", "external_session_ref": unique("ref")},
		)
		self.assertRefused(
			response, 403, "forbidden", "administrator_not_ai_principal", actor="Administrator"
		)
		corr = self.residue.correlation("guest")
		response = http("POST", START_PATH, headers=corr, json_body={"channel": "simulated"})
		self.assertRefused(response, 401, "unauthenticated", "no_credentials", actor="Guest")
		self.assertEqual(self.count("AI Session", {"service_user": self.ai.user}), 0)

		_session_id, token = self.started()
		other_runtime = self.residue.user("rt2", [TRUSTED_ROLE])
		self.assertRefused(self.end(agent, header(token)), 403, "forbidden", "role_missing")
		corr = self.residue.correlation("admin-end")
		response = http(
			"POST",
			END_PATH,
			headers={**admin_headers, **header(token), **corr},
			json_body={"outcome": "unknown"},
		)
		self.assertRefused(response, 403, "forbidden", "administrator_not_ai_principal")
		self.assertRefused(
			self.end(other_runtime, header(token)), 401, "unauthenticated", "ai_session_invalid"
		)
		self.assertRefused(self.end(self.runtime, None), 401, "unauthenticated", "ai_session_required")
		# The trusted runtime that started the session may end it (e.g. call hang-up).
		self.assertEqual(self.end(self.runtime, header(token), "abandoned").status, 200)

	def test_end_only_by_the_starting_trusted_runtime_receptionist_refused(self) -> None:
		"""Owner decision 2026-12-01: end_session is trusted-runtime only. The receptionist (with a valid
		bound session), another trusted runtime and a user that also holds AI Receptionist plus the
		trusted-runtime role are refused and change nothing; the starting runtime ends the session."""

		def state(name: str) -> tuple[Any, ...]:
			frappe.db.rollback()
			row = frappe.db.get_value("AI Session", name, ["state", "ended_at", "outcome"], as_dict=True)
			return (row.state, row.ended_at, row.outcome)

		session_id, token = self.started()
		before = state(session_id)
		self.assertEqual(before[:2], ("anonymous", None))
		self.assertRefused(
			self.end(self.ai, header(token)), 403, "forbidden", "role_missing", actor=self.ai.user, action=END
		)
		self.assertEqual(state(session_id), before)
		self.assertEqual(self.search(self.ai, header(token)).status, 200)  # still active

		other_runtime = self.residue.user("rt2", [TRUSTED_ROLE])
		foreign = self.end(other_runtime, header(token))
		unknown = self.end(other_runtime, header(f"nosuchsession.{'C' * 43}"))
		self.assertRefused(foreign, 401, "unauthenticated", "ai_session_invalid", actor=other_runtime.user)
		self.assertEqual(  # OC-1: a foreign session is indistinguishable from an unknown one
			without_correlation(self.assertError(foreign, 401, "unauthenticated")),
			without_correlation(self.assertError(unknown, 401, "unauthenticated")),
		)
		self.assertEqual(state(session_id), before)

		# A user that holds AI Receptionist AND AI Trusted Runtime is a conversational principal: the
		# lifecycle gate refuses it (403, before any session binding); nothing changes.
		dual = self.residue.user("dual", [AI_RECEPTIONIST, TRUSTED_ROLE])
		self.assertRefused(
			self.end(dual, header(token)),
			403,
			"forbidden",
			"conversational_principal_refused",
			actor=dual.user,
			action=END,
		)
		self.assertEqual(state(session_id), before)

		# The starting runtime ends it; the credential is refused afterwards.
		ended = self.end(self.runtime, header(token), "escalated")
		self.assertEqual(ended.status, 200, ended.body)
		after = state(session_id)
		self.assertEqual((after[0], after[2]), ("ended", "escalated"))
		self.assertIsNotNone(after[1])
		self.assertRefused(self.search(self.ai, header(token)), 401, "session_expired", "ai_session_ended")

	def test_external_session_ref_deduplicated_and_receptionist_from_configuration(self) -> None:
		ref = unique("ref")
		self.started(ref=ref)
		self.assertRefused(self.start(ref=ref), 409, "idempotency_conflict", "external_session_ref_active")
		self.assertEqual(self.count("AI Session", {"external_session_ref": ref}), 1)
		# A configured user without the AI Receptionist role is refused (fail closed, nothing written).
		staff = self.residue.user("agent", ["Agent"])
		self.configure_receptionist(staff.user)
		self.assertRefused(self.start(), 403, "policy_refused", "receptionist_not_configured")
		self.assertEqual(self.count("AI Session", {"service_user": staff.user}), 0)


class TestLostResponseRecovery(SessionTestCase):
	"""OC-2 (S3): a same-key replay of start_session issues a FRESH credential to the owning principal
	only and invalidates the previous credential in the same transaction."""

	def test_replay_issues_fresh_credential_old_refused_other_principals_get_none(self) -> None:
		key, ref = unique("key"), unique("ref")
		session_id, first = self.started(key=key, ref=ref)
		replay = self.start(key=key, ref=ref, label="replay")
		self.assertEqual(replay.status, 200, replay.body)
		self.assertEqual(replay.message["data"]["session_id"], session_id)
		second = replay.message["data"]["session_token"]
		self.assertNotEqual(second, first)
		ops = operations_for(self.runtime.user)
		self.assertEqual([o.name for o in ops], [replay.message["operation_id"]])
		self.assertRefused(self.search(self.ai, header(first)), 401, "unauthenticated", "ai_session_invalid")
		self.assertEqual(self.search(self.ai, header(second)).status, 200)
		reissued = self.residue.audit_rows(reason="credential_reissued")
		self.assertEqual(
			[(r.operation, r.target_name, r.outcome) for r in reissued],
			[(ops[0].name, session_id, "success")],
		)

		# Same logical request on the other served alias: again a fresh credential.
		v1 = self.start(key=key, ref=ref, path=f"/api/v1/method/{START}")
		third = v1.message["data"]["session_token"]
		self.assertRefused(self.search(self.ai, header(second)), 401, "unauthenticated", "ai_session_invalid")

		# Changed request under the same key: conflict, no credential.
		changed = self.start(key=key, ref=ref, channel="browser")
		self.assertRefused(changed, 409, "idempotency_conflict", "request_mismatch")
		# Another principal using the same key never receives this session's credential.
		self.assertRefused(self.start(self.ai, key=key, ref=ref), 403, "forbidden", "role_missing")
		other = self.residue.user("rt2", [TRUSTED_ROLE])
		self.assertRefused(
			self.start(other, key=key, ref=ref), 409, "idempotency_conflict", "external_session_ref_active"
		)
		# Authorization lost before the replay: refused, no credential, the current credential kept.
		frappe.db.delete(
			"Has Role", {"parent": self.runtime.user, "parenttype": "User", "role": TRUSTED_ROLE}
		)
		frappe.db.commit()
		frappe.clear_cache(user=self.runtime.user)
		self.assertRefused(self.start(key=key, ref=ref), 403, "forbidden", "role_missing")
		self.assertEqual(self.search(self.ai, header(third)).status, 200)
		self.assertEqual(self.count("AI Session", {"external_session_ref": ref}), 1)

	def test_replay_refused_once_the_session_is_no_longer_anonymous_and_active(self) -> None:
		key, ref = unique("key"), unique("ref")
		_session_id, token = self.started(key=key, ref=ref)
		self.assertEqual(self.end(self.runtime, header(token)).status, 200)
		self.assertRefused(self.start(key=key, ref=ref), 403, "policy_refused", "session_not_recoverable")

	def test_e13_reissue_is_safe_under_both_snapshot_isolation_settings(self) -> None:
		"""Another connection rotates the credential after this transaction's read view exists; reissue
		starts a fresh transaction before locking the row (MariaDB 11.8 CI default: ON)."""
		frappe.db.rollback()
		supported = frappe.db.sql("SHOW SESSION VARIABLES LIKE 'innodb_snapshot_isolation'")
		original = supported[0][1] if supported else None

		def restore() -> None:
			frappe.db.rollback()
			if original is not None:
				frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {original}")
			frappe.set_user("Administrator")
			frappe.local.ai_request = None

		self.addCleanup(restore)
		spec = boundary.REGISTRY[session_api.start_session]
		for setting in ("OFF", "ON") if supported else (None,):
			frappe.db.rollback()
			if setting is not None:
				frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {setting}")
			frappe.set_user(self.runtime.user)
			doc, _token = sessions.start_session(
				channel="simulated", external_session_ref=unique("ref"), service_user=self.ai.user
			)
			frappe.db.commit()
			frappe.db.get_value("AI Session", doc.name, "token_hash")  # read view before the rotation

			def rotate_elsewhere(name: str = doc.name) -> None:
				sessions.rotate_credential(frappe.get_doc("AI Session", name))

			in_new_connection(rotate_elsewhere)
			frappe.local.ai_request = AIRequest(
				method=START,
				route="internal",
				canonical=True,
				correlation_id=self.residue.correlation("e13")["X-Correlation-ID"],
				principal=self.runtime.user,
				role=TRUSTED_ROLE,
				spec=spec,
			)
			fresh = sessions.reissue_credential(doc.name)
			frappe.db.commit()
			row = self.session_row(doc.name)
			self.assertEqual(
				sessions.hash_credential(fresh.split(".")[1], row.token_salt), row.token_hash, setting
			)


class TestSessionBinding(SessionTestCase):
	def test_s6_search_kb_needs_an_active_session_for_the_ai_principal_only(self) -> None:
		session_id, token = self.started()
		self.assertEqual(self.search(self.ai, header(token)).status, 200)  # anonymous session suffices
		self.assertRefused(self.search(self.ai), 401, "unauthenticated", "ai_session_required", action=SEARCH)
		secret = token.split(".")[1]
		for bad in ("not-a-credential", f"{session_id}.{'A' * 43}", f"nosuchsession.{secret}"):
			self.assertRefused(
				self.search(self.ai, header(bad)), 401, "unauthenticated", "ai_session_invalid"
			)
		# Staff callers present none (a header is ignored for them).
		agent = self.residue.user("agent", ["Agent"])
		self.assertEqual(self.search(agent).status, 200)
		self.assertEqual(self.search(agent, header("not-a-credential")).status, 200)

		# Expired (absolute), idle and ended sessions: 401 session_expired, audited (E2E-27).
		for column, reason in (("expires_at", "ai_session_expired"), ("last_activity_at", "ai_session_idle")):
			sid, credential = self.started()
			now = sessions.utcnow()  # session times are UTC (sessions.utcnow), never site-local
			past = now - timedelta(minutes=16) if column == "last_activity_at" else now
			# Test-only arrangement of the session's clock (no API moves time). Fresh transaction first:
			# the row was committed by a request connection after this connection's read view
			# (MariaDB innodb_snapshot_isolation=ON would raise error 1020 on the UPDATE).
			frappe.db.rollback()
			frappe.db.sql(f"UPDATE `tabAI Session` SET `{column}` = %s WHERE name = %s", (past, sid))
			frappe.db.commit()
			self.assertRefused(self.search(self.ai, header(credential)), 401, "session_expired", reason)
		self.assertEqual(self.end(self.runtime, header(token)).status, 200)
		self.assertRefused(self.search(self.ai, header(token)), 401, "session_expired", "ai_session_ended")

	def test_oc1_cross_user_session_is_indistinguishable_from_an_unknown_one(self) -> None:
		"""E2E-27 wrong service user: another receptionist cannot use the session and learns nothing."""
		_sid, token = self.started()
		other = self.residue.user("ai2", [AI_RECEPTIONIST])
		foreign = self.assertError(self.search(other, header(token)), 401, "unauthenticated")
		unknown = self.assertError(
			self.search(other, header(f"nosuchsession.{'B' * 43}")), 401, "unauthenticated"
		)
		self.assertEqual(without_correlation(foreign), without_correlation(unknown))
		rows = self.residue.audit_by_correlation(foreign["correlation_id"])
		self.assertEqual([r.reason for r in rows], ["ai_session_invalid"])
		self.assertEqual(self.search(self.ai, header(token)).status, 200)  # the owner is unaffected

	def test_activity_is_touched_on_use_even_for_reads(self) -> None:
		sid, token = self.started()
		old = sessions.utcnow() - timedelta(minutes=10)
		# Test-only arrangement of the session's clock (fresh transaction: snapshot isolation ON).
		frappe.db.rollback()
		frappe.db.sql("UPDATE `tabAI Session` SET last_activity_at = %s WHERE name = %s", (old, sid))
		frappe.db.commit()
		self.assertEqual(self.search(self.ai, header(token)).status, 200)
		frappe.db.rollback()
		touched = frappe.db.get_value("AI Session", sid, "last_activity_at")
		self.assertGreater(touched, old + timedelta(minutes=5))

	def test_credential_is_accepted_only_in_the_header(self) -> None:
		"""E-07: a credential sent as a query or body field is never read as one."""
		_sid, token = self.started()
		self.assertRefused(
			self.search(self.ai, session_token=token), 401, "unauthenticated", "ai_session_required"
		)
		self.assertRefused(
			self.search(self.ai, header(token), session_token=token), 400, "invalid_request", "unknown_field"
		)
		headers = {**self.runtime.auth, **self.residue.correlation("end-body")}
		body = {"outcome": "unknown", "session_token": token}
		response = http("POST", END_PATH, headers=headers, json_body=body)
		self.assertRefused(response, 401, "unauthenticated", "ai_session_required")
		self.assertNowhere(token)


class TestSessionBoundJournal(SessionTestCase):
	"""E2E-33 session variants and contract/crash test (b) over HTTP with real AI Session revocation."""

	def probe(self, session: dict[str, str], key: str, title: str, label: str = "probe") -> Response:
		headers = {**self.ai.auth, **session, **self.residue.correlation(label), "Idempotency-Key": key}
		return http("POST", PROBE_PATH, headers=headers, json_body={"title": title})

	def test_a_two_sessions_same_key_and_body_are_independent(self) -> None:
		a, b = self.residue.ai_session(self.ai), self.residue.ai_session(self.ai)
		key, title = unique("key"), unique("note")
		first, second = self.probe(a, key, title), self.probe(b, key, title)
		self.assertEqual((first.status, second.status), (200, 200), (first.body, second.body))
		self.assertNotEqual(first.message["operation_id"], second.message["operation_id"])
		session_of = {o.name: o.session_id for o in operations_for(self.ai.user)}
		self.assertEqual(
			{session_of[first.message["operation_id"]], session_of[second.message["operation_id"]]},
			{a[HEADER].split(".")[0], b[HEADER].split(".")[0]},
		)
		self.assertEqual(self.probe(a, key, title).message["operation_id"], first.message["operation_id"])
		self.assertEqual(notes_titled(title), 2)

	def test_b_replay_after_real_session_revocation_refused_changed_request_conflicts(self) -> None:
		_sid, token = self.started()  # owned by the trusted runtime that may end it
		session = header(token)
		key, title = unique("key"), unique("note")
		first = self.probe(session, key, title)
		self.assertEqual(first.status, 200, first.body)
		op_id = first.message["operation_id"]
		conflict = self.probe(session, key, f"{title}-changed", label="conflict")
		self.assertRefused(conflict, 409, "idempotency_conflict", "request_mismatch")

		# Revoked through the real end_session method: the replay is refused, no operation ID/result.
		self.assertEqual(self.end(self.runtime, session, "abandoned").status, 200)
		replay = self.probe(session, key, title, label="revoked")
		self.assertRefused(replay, 401, "session_expired", "ai_session_ended")
		self.assertNotIn(op_id, frappe.as_json(replay.body))
		self.assertEqual(notes_titled(title), 1)

	def test_b_journal_recheck_refuses_a_session_revoked_or_rotated_while_replaying(self) -> None:
		"""The session is valid when the boundary binds it and is ended (or its credential rotated) by
		another connection before the journal's replay re-check: the journal itself refuses."""
		for revoke, code, reason in (
			(lambda s: sessions.end_session(s, outcome="abandoned"), "session_expired", "ai_session_ended"),
			(sessions.rotate_credential, "unauthenticated", "ai_session_invalid"),
		):
			session = self.residue.ai_session(self.ai)
			name = session[HEADER].split(".")[0]
			key, title = unique("key"), unique("note")
			first = self.probe(session, key, title)
			self.assertEqual(first.status, 200, first.body)
			original = boundary.recheck_authorization

			def revoke_then_recheck(
				_name: str = name, _revoke: Any = revoke, _original: Any = original
			) -> str:
				in_new_connection(lambda: _revoke(frappe.get_doc("AI Session", _name)))
				return _original()

			with patch.object(boundary, "recheck_authorization", side_effect=revoke_then_recheck):
				replay = self.probe(session, key, title, label="race")
			self.assertRefused(replay, 401, code, reason)
			self.assertNotIn(first.message["operation_id"], frappe.as_json(replay.body))
			self.assertEqual(notes_titled(title), 1)


class TestSessionRoutes(SessionTestCase):
	"""E-01, E-02, E-03, E-09 for the session methods (``kb.search_kb``: FND-02 tests plus S6 above)."""

	def test_e09_served_and_rejected_aliases(self) -> None:
		for path in (START_PATH, f"/api/v1/method/{START}", f"{START_PATH}/"):
			self.assertEqual(self.start(path=path).status, 200, path)
			corr = self.residue.correlation("alias-anon")
			self.assertError(http("POST", path, headers=corr, json_body={}), 401, "unauthenticated")
			self.assertOneDenialRow(corr["X-Correlation-ID"], actor="Guest", action=START)
		_sid, token = self.started()
		served_end = http(
			"POST",
			f"/api/v1/method/{END}",
			headers={**self.runtime.auth, **header(token)},
			json_body={"outcome": "unknown"},
		)
		self.assertEqual(served_end.status, 200, served_end.body)
		for method in (START, END):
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
					headers = {**auth, **corr, "Idempotency-Key": unique("key")}
					response = http("POST", path, headers=headers, json_body=body)
					self.assertError(response, status, code)
					self.assertOneDenialRow(corr["X-Correlation-ID"], action=method)
		self.assertEqual(self.count("AI Session", {"owner": self.runtime.user}), 4)

	def test_e03_mcp_call_method_refused_and_audited(self) -> None:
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
			START: {"channel": "simulated", "external_session_ref": unique("ref")},
			END: {"outcome": "unknown"},
			SEARCH: {"query": "Demo"},
		}
		for method in (START, END, SEARCH):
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
					# A Desk user without a Nod role is refused by the default-deny gate (I3), before the transport
					# runs; the AI-role principals are declined by the request gate and the anonymous one by the transport.
					reason = NATIVE_MCP_REFUSED if status == 200 else "mcp_transport_refused"
					action = "mcp_tool_refused" if status == 200 else method
					self.assertNotIn("session_token", frappe.as_json(response.body))
					row = self.assertOneDenialRow(corr["X-Correlation-ID"], action=action, reason=reason)
					self.assertIn('"route": "mcp"', row.details)
		self.assertEqual(self.count("AI Session", {"service_user": self.ai.user}), 0)

	def test_e01_e02_csrf_failure_and_malformed_json(self) -> None:
		password = frappe.generate_hash(length=24)
		runtime = self.residue.user("rt-login", [TRUSTED_ROLE], keys=False, password=password)
		login = http("POST", "/api/method/login", data={"usr": runtime.user, "pwd": password})
		self.assertEqual(login.status, 200, login.body)
		sid = login.cookies["sid"]
		# What loading /desk does (frappe.sessions.get_csrf_token): bind a CSRF token to the session.
		token = frappe.generate_hash()
		cached = frappe.cache.hget("session", sid)
		cached["data"]["csrf_token"] = token
		frappe.cache.hset("session", sid, cached)
		body = {"channel": "simulated", "external_session_ref": unique("ref")}
		cookie = {"Cookie": f"sid={sid}", "Idempotency-Key": unique("key")}
		corr = self.residue.correlation("csrf")
		response = http("POST", START_PATH, headers={**cookie, **corr}, json_body=body)
		self.assertRefused(response, 401, "unauthenticated", "credential_rejected", action=START)
		self.assertEqual(self.count("AI Session", {"owner": runtime.user}), 0)
		ok = http("POST", START_PATH, headers={**cookie, "X-Frappe-CSRF-Token": token}, json_body=body)
		self.assertEqual(ok.status, 200, ok.body)  # control: the same request with the session's token

		corr = self.residue.correlation("badjson")
		response = http(
			"POST",
			START_PATH,
			headers={**self.runtime.auth, **corr, "Idempotency-Key": unique("key")},
			data='{"channel": ',
			content_type="application/json",
		)
		self.assertError(response, 400, "invalid_request")
		self.assertOneDenialRow(corr["X-Correlation-ID"], action=START, outcome="denied")
		self.assertEqual(self.count("AI Session", {"owner": self.runtime.user}), 0)


class TestSecretRedaction(SessionTestCase):
	"""E-07 / S12 / E2E-21: native masking verified on Frappe's own error path, and forced errors on the
	real session paths (pre-dispatch binding, method body, commit) leave the credential and the synthetic
	markers in no Error Log field, no AI Action Log row and no log output."""

	def test_s12_frappe_native_mask_covers_the_session_token_field(self) -> None:
		marker, title = unique("mask"), unique("snapshot")
		saved_request = getattr(frappe.local, "request", None)
		saved_form = frappe.local.form_dict
		frappe.local.request = frappe._dict(method="POST", path="/api/method/frappe.ping", referrer=None)
		frappe.local.form_dict = frappe._dict({"session_token": marker, "query": "Demo"})
		try:
			metadata = frappe.parse_json(get_error_metadata())
			self.assertEqual(metadata["form_dict"]["session_token"], "********")
			self.assertEqual(metadata["form_dict"]["query"], "Demo")  # control: other keys are kept
			try:
				raise RuntimeError(title)
			except RuntimeError as exc:
				log_error_snapshot(exc)  # Frappe's real 5xx snapshot (deferred insert)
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
		self.assertIn("********", rows[0].metadata)

	def assertSanitizedFailure(self, response: Response) -> None:
		self.assertEqual((response.status, response.message["code"]), (500, "internal_error"), response.body)
		rows = self.residue.audit_by_correlation(response.message["correlation_id"])
		self.assertEqual([(r.result_code, r.outcome) for r in rows], [("internal_error", "failed")])

	def test_forced_errors_on_the_real_paths_leak_nothing(self) -> None:
		marker = unique("s12-marker")
		_sid, token = self.started()
		# (1) Pre-dispatch: the binding fails; credential in the header, markers in the query (incl. a
		# `session_token` field), the Referer and the exception message.
		failing = patch.object(
			sessions, "validate_session", side_effect=RuntimeError(f"bind {token} {marker}")
		)
		with captured_logs() as logs, failing:
			headers = {
				**self.ai.auth,
				**header(token),
				**self.residue.correlation("s12-pre"),
				"Referer": f"https://referrer.example.test/{marker}",
			}
			query = {"query": marker, "session_token": marker}
			response = http("GET", SEARCH_PATH, headers=headers, query=query)
		self.assertSanitizedFailure(response)
		self.assertNowhere(token, logs)
		self.assertNowhere(marker, logs)

		# (2) Method body: start_session fails after the credential was generated.
		issued: list[str] = []
		original_secret = sessions._new_secret

		def capture() -> tuple[str, str, str]:
			value = original_secret()
			issued.append(value[0])
			return value

		def fail(name: str) -> None:
			if name == "domain_written":
				raise RuntimeError(f"staged write failed {issued[-1]} {marker}")

		ref = unique("ref")
		with captured_logs() as logs, patch.object(sessions, "_new_secret", side_effect=capture):
			with patch.object(journal, "_checkpoint", side_effect=fail):
				response = self.start(ref=ref, label="s12-body")
		self.assertSanitizedFailure(response)
		self.assertEqual(self.count("AI Session", {"external_session_ref": ref}), 0)
		self.assertNowhere(issued[-1], logs)
		self.assertNowhere(marker, logs)

	def test_commit_time_failure_is_enveloped_audited_and_redacted(self) -> None:
		"""§1.2 follow-up: a failure while committing a covered request (after the method returned) is
		handled by the boundary: 500 envelope, rollback, one audit row, sanitized diagnostic only."""
		marker = unique("s12-commit")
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
			# The first commit of the request thread after the credential was generated fails.
			if issued and not failed and threading.current_thread() is not test_thread:
				failed.append(True)
				raise RuntimeError(f"commit failed {issued[-1]} {marker}")
			return original_commit(db, *args, **kwargs)

		ref = unique("ref")
		with captured_logs() as logs, patch.object(sessions, "_new_secret", side_effect=capture):
			with patch.object(db_class, "commit", flaky_commit):
				response = self.start(ref=ref, label="s12-commit")
		self.assertEqual(failed, [True])
		self.assertSanitizedFailure(response)
		self.assertNotIn("session_token", frappe.as_json(response.body))
		self.assertEqual(self.count("AI Session", {"external_session_ref": ref}), 0)
		self.assertEqual(operations_for(self.runtime.user), [])
		self.assertNowhere(issued[-1], logs)
		self.assertNowhere(marker, logs)
		diagnostics = frappe.get_all(
			"Error Log",
			filters={"error": ["like", f"%{response.message['correlation_id']}%"]},
			fields=["method", "metadata"],
		)
		self.assertEqual(len(diagnostics), 1)
		self.assertIn(START, diagnostics[0].method)
		self.assertEqual(
			frappe.parse_json(diagnostics[0].metadata)["exception_type"], "builtins.RuntimeError"
		)
