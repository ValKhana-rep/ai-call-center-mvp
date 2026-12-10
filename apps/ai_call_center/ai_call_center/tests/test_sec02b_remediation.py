"""SEC-02b remediation proofs (PR #18 review of cc4a719): trusted-lifecycle gate, replay activity touch,
UTC session time, credential exposure, commit-time wording and an attempt to induce contention on the
session row (docs/12 §1.5).

Same conventions as ``test_sec02b_session.py``: committing tests over Frappe's real WSGI application
(each request on its own connection), residue removed in cleanup, expected values are literals from
docs/12, never production constants (E-14).
"""

from __future__ import annotations

import ast
import inspect
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import frappe
from frappe.core.doctype.user.user import generate_keys
from frappe.utils import cint, get_datetime

from ai_call_center import boundary, journal, sessions
from ai_call_center.boundary import AI_RECEPTIONIST, SessionExpired, trusted_write
from ai_call_center.tests.support import (
	Response,
	http,
	in_new_connection,
	operations_for,
	start_http,
	unique,
)
from ai_call_center.tests.test_sec02b_session import (
	END,
	END_PATH,
	HEADER,
	PROBE_PATH,
	SEARCH_PATH,
	START,
	TRUSTED_ROLE,
	SessionTestCase,
	captured_logs,
	header,
	without_correlation,
)

GATE_REASON = "conversational_principal_refused"  # docs/12 §1.5, §2.1 (403 forbidden)
UUID_HEX = re.compile(r"[0-9a-f]{32}")


class TestLifecycleGate(SessionTestCase):
	"""Owner decisions: "Approve trusted-runtime-only access to start_session and log_call.", "The
	conversational model's credentials must not authorize trusted session lifecycle operations." and
	"Approve restricting end_session to the trusted runtime ...". A user that also holds AI Receptionist,
	or is the configured receptionist service user, is refused even with the AI Trusted Runtime role."""

	def test_dual_role_principal_cannot_start_or_end_a_session(self) -> None:
		dual = self.residue.user("dual", [AI_RECEPTIONIST, TRUSTED_ROLE])
		refused = self.start(dual, label="dual-start")
		self.assertRefused(refused, 403, "forbidden", GATE_REASON, actor=dual.user, action=START)
		self.assertNotIn("session_token", frappe.as_json(refused.body))  # no credential
		self.assertEqual(self.count("AI Session", {"owner": dual.user}), 0)  # no session row
		self.assertEqual(operations_for(dual.user), [])  # not even an operation: refused before the body

		# Ending a session another runtime started (a would-be owner never exists): refused, unchanged.
		session_id, token = self.started()
		before = self.session_row(session_id)
		self.assertRefused(
			self.end(dual, header(token)), 403, "forbidden", GATE_REASON, actor=dual.user, action=END
		)
		self.assertEqual(self.session_row(session_id), before)
		self.assertEqual(self.search(self.ai, header(token)).status, 200)  # still active

		# The configured receptionist service user is refused even without the AI Receptionist role.
		service = self.residue.user("svc", [TRUSTED_ROLE])
		self.configure_receptionist(service.user)
		self.assertRefused(
			self.start(service, label="svc-start"), 403, "forbidden", GATE_REASON, actor=service.user
		)
		self.assertEqual(self.count("AI Session", {"owner": service.user}), 0)
		self.assertRefused(
			self.end(service, header(token)), 403, "forbidden", GATE_REASON, actor=service.user, action=END
		)
		self.assertEqual(self.session_row(session_id), before)

	def test_replay_of_a_start_key_by_a_principal_that_became_conversational_is_refused(self) -> None:
		# (a) At the gate: the runtime principal is granted AI Receptionist after its session started.
		runtime = self.residue.user("rt-grant", [TRUSTED_ROLE])
		key, ref = unique("key"), unique("ref")
		session_id, token = self.started(principal=runtime, key=key, ref=ref)
		hash_before = self.session_row(session_id).token_hash
		frappe.get_doc("User", runtime.user).add_roles(AI_RECEPTIONIST)
		frappe.db.commit()
		frappe.clear_cache(user=runtime.user)
		# SEC-02d (docs/12 §1.7): a role change revokes the user's API key after commit. Issue a fresh key so
		# that the replay reaches the role gate under test instead of failing authentication (401).
		frappe.db.rollback()
		runtime.api_secret = generate_keys(runtime.user)["api_secret"]
		runtime.api_key = frappe.db.get_value("User", runtime.user, "api_key")
		frappe.db.commit()
		replay = self.start(runtime, key=key, ref=ref, label="dual-replay")
		self.assertRefused(replay, 403, "forbidden", GATE_REASON, actor=runtime.user, action=START)
		self.assertNotIn("session_token", frappe.as_json(replay.body))
		self.assertEqual(self.session_row(session_id).token_hash, hash_before)  # no credential rotated
		self.assertEqual(self.search(self.ai, header(token)).status, 200)  # the first credential stands

		# (b) In the journal: the role arrives after the gate passed, before the replay's fresh re-check.
		other = self.residue.user("rt-grant2", [TRUSTED_ROLE])
		key2, ref2 = unique("key"), unique("ref")
		session_id2, _token2 = self.started(principal=other, key=key2, ref=ref2)
		hash2 = self.session_row(session_id2).token_hash
		original = boundary.recheck_authorization

		def grant_then_recheck() -> str:
			in_new_connection(lambda: frappe.get_doc("User", other.user).add_roles(AI_RECEPTIONIST))
			return original()

		with patch.object(boundary, "recheck_authorization", side_effect=grant_then_recheck):
			raced = self.start(other, key=key2, ref=ref2, label="dual-replay-journal")
		self.assertRefused(raced, 403, "forbidden", GATE_REASON, actor=other.user, action=START)
		self.assertNotIn("session_token", frappe.as_json(raced.body))
		self.assertEqual(self.session_row(session_id2).token_hash, hash2)

	def test_non_owner_gets_the_unknown_credential_refusal_for_ended_and_expired_sessions(self) -> None:
		other = self.residue.user("rt-other", [TRUSTED_ROLE])
		ended_id, ended_token = self.started()
		self.assertEqual(self.end(self.runtime, header(ended_token)).status, 200)
		expired_id, expired_token = self.started()
		frappe.db.rollback()  # fresh transaction before the raw clock arrangement (snapshot isolation ON)
		frappe.db.sql(
			"UPDATE `tabAI Session` SET expires_at = %s WHERE name = %s", (sessions.utcnow(), expired_id)
		)
		frappe.db.commit()
		unknown_token = f"nosuchsession.{'D' * 43}"

		seen: dict[str, Any] = {}
		for label, token in (("ended", ended_token), ("expired", expired_token), ("unknown", unknown_token)):
			response = self.end(other, header(token))
			message = self.assertError(response, 401, "unauthenticated")
			row = self.assertOneDenialRow(
				message["correlation_id"],
				reason="ai_session_invalid",
				result_code="unauthenticated",
				outcome="denied",
				actor=other.user,
				action=END,
			)
			shape = (row.role, row.actor_type, row.result_code, row.outcome, row.reason, row.details)
			seen[label] = (without_correlation(message), shape)
		self.assertEqual(seen["ended"], seen["unknown"])  # same envelope, same audit shape
		self.assertEqual(seen["expired"], seen["unknown"])
		self.assertEqual(self.session_row(expired_id).state, "anonymous")  # a non-owner changed nothing
		# The owner, by contrast, is told the real state.
		self.assertRefused(
			self.end(self.runtime, header(expired_token)), 401, "session_expired", "ai_session_expired"
		)
		self.assertRefused(
			self.end(self.runtime, header(ended_token)), 401, "session_expired", "ai_session_ended"
		)
		self.assertEqual(self.session_row(ended_id).state, "ended")

	def test_former_service_user_with_the_trusted_role_gets_the_unknown_refusal_not_the_session_state(
		self,
	) -> None:
		"""Discriminates the ``owner_only`` binding: the caller is the RECORDED ``service_user`` of the
		sessions below (so a binding without ``owner_only`` would accept it), has since been given the
		trusted role, is no longer a conversational principal (no AI Receptionist, not the configured
		receptionist) and so passes the role gate, yet is not the starting runtime (the owner)."""
		former = self.residue.user("rt-former", [AI_RECEPTIONIST], keys=False)
		self.configure_receptionist(former.user)  # sessions started now record `former` as service_user
		active_id, active_token = self.started()
		ended_id, ended_token = self.started()
		self.assertEqual(self.end(self.runtime, header(ended_token)).status, 200)
		expired_id, expired_token = self.started()
		for name in (active_id, ended_id, expired_id):
			self.assertEqual(self.session_row(name).service_user, former.user)
			self.assertEqual(self.session_row(name).owner, self.runtime.user)
		frappe.db.rollback()  # fresh transaction before the raw clock arrangement (snapshot isolation ON)
		frappe.db.sql(
			"UPDATE `tabAI Session` SET expires_at = %s WHERE name = %s", (sessions.utcnow(), expired_id)
		)
		frappe.db.commit()

		# Reconfigure: `former` stops being conversational and becomes a trusted-runtime principal.
		with trusted_write():
			doc = frappe.get_doc("User", former.user)
			doc.remove_roles(AI_RECEPTIONIST)
			doc.add_roles(TRUSTED_ROLE)
		self.configure_receptionist(self.ai.user)  # the receptionist setting points at another user
		frappe.db.commit()
		frappe.clear_cache(user=former.user)
		# The API key is issued AFTER the final role change (a role change may revoke a user's keys).
		former.api_secret = generate_keys(former.user)["api_secret"]
		former.api_key = frappe.db.get_value("User", former.user, "api_key")
		frappe.db.commit()
		roles = set(frappe.get_roles(former.user))
		self.assertIn(TRUSTED_ROLE, roles)
		self.assertNotIn(AI_RECEPTIONIST, roles)
		self.assertNotEqual(sessions.configured_receptionist(), former.user)
		# Control: the role gate admits `former` (an ordinary trusted-runtime principal) ...
		self.assertEqual(self.start(former, label="former-start").status, 200)
		# ... so what follows is decided by the session binding alone.
		before = self.session_row(active_id)
		unknown_token = f"nosuchsession.{'E' * 43}"
		seen: dict[str, Any] = {}
		for label, token in (
			("active", active_token),
			("ended", ended_token),
			("expired", expired_token),
			("unknown", unknown_token),
		):
			response = self.end(former, header(token))
			message = self.assertError(response, 401, "unauthenticated")
			row = self.assertOneDenialRow(
				message["correlation_id"],
				reason="ai_session_invalid",
				result_code="unauthenticated",
				outcome="denied",
				actor=former.user,
				action=END,
			)
			shape = (row.role, row.actor_type, row.result_code, row.outcome, row.reason, row.details)
			seen[label] = (without_correlation(message), shape)
		for label in ("active", "ended", "expired"):
			self.assertEqual(seen[label], seen["unknown"], label)  # same envelope, same audit shape
		self.assertEqual(self.session_row(active_id), before)
		self.assertEqual(self.session_row(active_id).state, "anonymous")  # still active: not ended
		self.assertEqual(self.session_row(expired_id).state, "anonymous")
		# The starting runtime, by contrast, can still end it (so it was active) and is told the real
		# state of the expired one.
		self.assertEqual(self.end(self.runtime, header(active_token)).status, 200)
		self.assertRefused(
			self.end(self.runtime, header(expired_token)), 401, "session_expired", "ai_session_expired"
		)


class TestSessionActivityAndTime(SessionTestCase):
	def test_replayed_bound_request_counts_as_activity_but_never_extends_the_deadline(self) -> None:
		session = self.residue.ai_session(self.ai)
		name = session[HEADER].split(".")[0]
		key, title = unique("key"), unique("note")

		def probe(label: str) -> Response:
			headers = {
				**self.ai.auth,
				**session,
				**self.residue.correlation(label),
				"Idempotency-Key": key,
			}
			return http("POST", PROBE_PATH, headers=headers, json_body={"title": title})

		first = probe("first")
		self.assertEqual(first.status, 200, first.body)
		old = sessions.utcnow() - timedelta(minutes=10)  # idle limit is 15 minutes: still active
		frappe.db.rollback()
		frappe.db.sql("UPDATE `tabAI Session` SET last_activity_at = %s WHERE name = %s", (old, name))
		frappe.db.commit()

		def read() -> Any:
			return frappe.db.get_value(
				"AI Session", name, ["last_activity_at", "expires_at", "state"], as_dict=True
			)

		before = in_new_connection(read)  # a SEPARATE connection: only committed state counts
		replay = probe("replay")
		self.assertEqual(replay.status, 200, replay.body)
		self.assertEqual(replay.message["operation_id"], first.message["operation_id"])  # a replay
		after = in_new_connection(read)
		self.assertGreater(after.last_activity_at, old + timedelta(minutes=5))  # touched by the replay
		self.assertEqual(after.expires_at, before.expires_at)  # the absolute deadline is untouched
		self.assertLessEqual(after.last_activity_at, after.expires_at)
		self.assertEqual(after.state, "anonymous")

	def test_session_time_is_utc_and_elapsed_real_time_decides_expiry_across_a_dst_fall_back(self) -> None:
		new_york = ZoneInfo("America/New_York")

		def wall(moment: datetime) -> datetime:
			"""What Frappe's site-local ``now_datetime()`` would read at this (naive UTC) instant."""
			return moment.replace(tzinfo=UTC).astimezone(new_york).replace(tzinfo=None)

		# 2026-11-01: the US falls back at 06:00 UTC (02:00 EDT -> 01:00 EST); the wall clock repeats 01:xx.
		start = datetime(2026, 11, 1, 5, 30)  # 01:30 EDT
		after_61 = start + timedelta(minutes=61)  # 06:31 UTC = 01:31 EST
		idle_start = datetime(2026, 11, 1, 5, 50)  # 01:50 EDT
		idle_after = idle_start + timedelta(minutes=16)  # 06:06 UTC = 01:06 EST
		# The trap this test closes, reproduced: with site-local time 61 real minutes read as 1 minute
		# (a 60-minute limit still "active"), and 16 idle minutes read as time going backwards.
		self.assertEqual(wall(after_61) - wall(start), timedelta(minutes=1))
		self.assertLess(wall(after_61), wall(start) + timedelta(minutes=60))
		self.assertLess(wall(idle_after), wall(idle_start))

		fixed = {"session_absolute_minutes": 60, "session_idle_minutes": 15}
		frappe.set_user(self.runtime.user)
		with patch.object(sessions, "_settings", return_value=fixed):
			with patch.object(sessions, "utcnow", return_value=start):
				doc, _credential = sessions.start_session(
					channel="simulated", external_session_ref=unique("ref"), service_user=self.ai.user
				)
			self.assertEqual(get_datetime(doc.started_at), start)
			self.assertEqual(get_datetime(doc.expires_at), start + timedelta(minutes=60))

			def validate(session: Any, moment: datetime) -> None:
				with patch.object(sessions, "utcnow", return_value=moment):
					sessions.validate_session(session)

			# Absolute window: active one minute ago, so only the 60-minute deadline can end it.
			session = frappe.get_doc("AI Session", doc.name)
			session.last_activity_at = after_61 - timedelta(minutes=1)
			with self.assertRaises(SessionExpired) as expired:
				validate(session, after_61)
			self.assertEqual(expired.exception.reason, "ai_session_expired")
			session.last_activity_at = start + timedelta(minutes=58)
			validate(session, start + timedelta(minutes=59))  # control: inside the deadline

			# Idle window across the fall-back.
			idle = frappe.get_doc("AI Session", doc.name)
			idle.expires_at = idle_start + timedelta(hours=2)
			idle.last_activity_at = idle_start
			with self.assertRaises(SessionExpired) as stale:
				validate(idle, idle_after)
			self.assertEqual(stale.exception.reason, "ai_session_idle")
			idle.last_activity_at = idle_start
			validate(idle, idle_start + timedelta(minutes=14))  # control

		# Structural guard: the session module reads no site-local clock (docstrings excluded).
		tree = ast.parse(inspect.getsource(sessions))
		names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
		names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
		names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
		self.assertNotIn("now_datetime", names)

		# Wire format: ISO 8601 with an explicit +00:00 offset, never read as site-local.
		frappe.db.rollback()  # drop the in-process rows above; fresh snapshot for what the request commits
		frappe.set_user("Administrator")
		stored = datetime(2026, 11, 1, 5, 30, 0, 123456)
		self.assertEqual(sessions.iso_utc(stored), "2026-11-01T05:30:00+00:00")
		response = self.start()
		self.assertEqual(response.status, 200, response.body)
		wire = response.message["data"]["expires_at"]
		self.assertTrue(wire.endswith("+00:00"), wire)
		minutes = cint(frappe.db.get_single_value("AI Settings", "session_absolute_minutes")) or 60
		remaining = datetime.fromisoformat(wire) - datetime.now(UTC)
		self.assertTrue(timedelta(minutes=minutes - 2) < remaining <= timedelta(minutes=minutes), remaining)
		row = frappe.db.get_value(
			"AI Session", response.message["data"]["session_id"], ["expires_at"], as_dict=True
		)
		self.assertEqual(sessions.iso_utc(row.expires_at), wire)


class TestCredentialExposure(SessionTestCase):
	def test_credential_shaped_correlation_id_is_replaced_not_echoed_or_audited(self) -> None:
		_session_id, token = self.started()
		secret = token.split(".")[1]
		self.assertEqual(self.end(self.runtime, header(token)).status, 200)  # later use is refused + audited
		for value in (token, f"corr-{secret}", f"abcdef1234.{'Z' * 43}"):
			headers = {**self.ai.auth, **header(token), "X-Correlation-ID": value}
			response = http("GET", SEARCH_PATH, headers=headers, query={"query": "Demo Clinic"})
			message = self.assertError(response, 401, "session_expired")
			self.assertNotEqual(message["correlation_id"], value)  # replaced by a server-generated ID
			self.assertRegex(message["correlation_id"], UUID_HEX)
			self.assertEqual(response.headers.get("X-Correlation-ID"), message["correlation_id"])
			rows = self.residue.audit_by_correlation(message["correlation_id"])
			self.assertEqual([r.reason for r in rows], ["ai_session_ended"])
			self.assertNotIn(secret, frappe.as_json(response.body) + frappe.as_json(response.headers))
		self.assertNowhere(token)  # no audit row, Error Log, operation or session row holds it
		self.assertNowhere(secret)
		# Control: an ordinary client-chosen ID is still kept and echoed.
		kept = self.residue.correlation("kept")
		headers = {**self.ai.auth, **header(token), **kept}
		response = http("GET", SEARCH_PATH, headers=headers, query={"query": "Demo"})
		message = self.assertError(response, 401, "session_expired")
		self.assertEqual(message["correlation_id"], kept["X-Correlation-ID"])

	def test_query_string_credential_is_refused_and_absent_from_logs_under_the_supported_config(self) -> None:
		# Supported configuration (docs/12 §1.5): Frappe's request logger is off. frappe/app.py:241-253
		# logs ``request.full_path`` (query string included) only when ``enable_frappe_logger`` is set.
		self.assertFalse(frappe.conf.get("enable_frappe_logger"))
		_session_id, token = self.started()
		secret = token.split(".")[1]
		with captured_logs() as logs:
			response = self.search(self.ai, session_token=token)  # query string only, no header
		self.assertRefused(response, 401, "unauthenticated", "ai_session_required")
		self.assertNowhere(token, logs)
		self.assertNowhere(secret, logs)


def fail_after_next_commit(boom: Callable[[], None]) -> None:
	"""Make the next ``frappe.db.commit()`` run the real SQL COMMIT and then raise from ``boom``.

	Frappe 16.65 no longer propagates an exception from an ``after_commit`` callback (it logs it, see
	``Database.run_after_transaction_callbacks``), whereas 16.56 re-raised it out of ``commit()``. Wrapping
	``commit`` itself reproduces "failure after the SQL COMMIT" on both. One shot: the wrapper removes itself."""
	real_commit = frappe.db.commit

	def commit_then_fail(*args: Any, **kwargs: Any) -> None:
		del frappe.db.commit  # back to the class method before anything else runs
		real_commit(*args, **kwargs)
		boom()

	frappe.db.commit = commit_then_fail  # type: ignore[method-assign]


class TestCommitAndRace(SessionTestCase):
	def assertSanitizedFailure(self, response: Response) -> None:
		self.assertEqual((response.status, response.message["code"]), (500, "internal_error"), response.body)
		rows = self.residue.audit_by_correlation(response.message["correlation_id"])
		self.assertEqual([(r.result_code, r.outcome) for r in rows], [("internal_error", "failed")])

	def test_failure_after_the_boundary_commit_leaves_one_session_and_a_same_key_replay_recovers(
		self,
	) -> None:
		marker, key, ref = unique("after-commit"), unique("key"), unique("ref")
		issued: list[str] = []
		original_secret = sessions._new_secret

		def capture() -> tuple[str, str, str]:
			value = original_secret()
			issued.append(value[0])
			return value

		def boom() -> None:
			raise RuntimeError(f"after commit failed {issued[-1]} {marker}")

		def inject(name: str) -> None:
			if name == "finalized":  # the operation is final; the SQL COMMIT is next, boom() runs after it
				fail_after_next_commit(boom)

		with captured_logs() as logs, patch.object(sessions, "_new_secret", side_effect=capture):
			with patch.object(journal, "_checkpoint", side_effect=inject):
				failed = self.start(key=key, ref=ref, label="after-commit")
		# (ii): the caller sees the 500 envelope although the data is committed: the audit rows are the
		# operation's own committed success row (written before the commit) and the failure row.
		self.assertEqual((failed.status, failed.message["code"]), (500, "internal_error"), failed.body)
		rows = self.residue.audit_by_correlation(failed.message["correlation_id"])
		self.assertEqual(
			sorted((r.result_code, r.outcome) for r in rows),
			[("committed", "success"), ("internal_error", "failed")],
		)
		self.assertNotIn("session_token", frappe.as_json(failed.body))
		self.assertEqual(self.count("AI Session", {"external_session_ref": ref}), 1)  # the write stands
		ops = operations_for(self.runtime.user)
		self.assertEqual([(o.kind, o.status) for o in ops], [("session.start", "committed")])
		session_id = frappe.db.get_value("AI Session", {"external_session_ref": ref}, "name")
		# Nobody holds a usable credential yet: the first one never reached the caller.
		lost = header(f"{session_id}.{issued[-1]}")
		self.assertEqual(self.search(self.ai, lost).status, 200)  # it IS valid server-side (never delivered)

		replay = self.start(key=key, ref=ref, label="after-commit-replay")  # same key: recovery
		self.assertEqual(replay.status, 200, replay.body)
		self.assertEqual(replay.message["status"], "committed")
		self.assertEqual(replay.message["data"]["session_id"], session_id)
		self.assertEqual(replay.message["operation_id"], ops[0].name)
		frappe.db.rollback()  # fresh snapshot: read the committed row
		stored_expiry = frappe.db.get_value("AI Session", session_id, "expires_at")
		self.assertEqual(replay.message["data"]["expires_at"], sessions.iso_utc(stored_expiry))
		fresh = replay.message["data"]["session_token"]
		self.assertNotEqual(fresh.split(".")[1], issued[-1])
		self.assertEqual(self.count("AI Session", {"external_session_ref": ref}), 1)  # never a second session
		self.assertEqual(len(operations_for(self.runtime.user)), 1)
		self.assertRefused(self.search(self.ai, lost), 401, "unauthenticated", "ai_session_invalid")
		self.assertEqual(self.search(self.ai, header(fresh)).status, 200)
		self.assertNowhere(issued[-1], logs)
		self.assertNowhere(marker, logs)

	def test_a_framework_4xx_after_the_sql_commit_is_still_a_500_with_the_data_committed(self) -> None:
		"""Commit-time failures are always server failures: an ``after_commit`` callback raising a
		framework exception with a 4xx status (``frappe.ValidationError``, 417) must not take the native
		4xx mapping (400 ``invalid_request``, denied, not retryable) although the data is committed."""
		marker, key, ref = unique("after-commit-4xx"), unique("key"), unique("ref")

		def boom() -> None:
			raise frappe.ValidationError(f"after commit rejected {marker}")

		def inject(name: str) -> None:
			if name == "finalized":  # the SQL COMMIT is next; boom() runs after it
				fail_after_next_commit(boom)

		with captured_logs() as logs, patch.object(journal, "_checkpoint", side_effect=inject):
			failed = self.start(key=key, ref=ref, label="after-commit-4xx")
		self.assertEqual((failed.status, failed.message["code"]), (500, "internal_error"), failed.body)
		rows = self.residue.audit_by_correlation(failed.message["correlation_id"])
		self.assertEqual(
			sorted((r.result_code, r.outcome) for r in rows),
			[("committed", "success"), ("internal_error", "failed")],
		)
		self.assertNotIn("session_token", frappe.as_json(failed.body))
		self.assertEqual(self.count("AI Session", {"external_session_ref": ref}), 1)  # the write stands
		self.assertEqual(
			[(o.kind, o.status) for o in operations_for(self.runtime.user)], [("session.start", "committed")]
		)
		self.assertNowhere(marker, logs)

	def test_a_framework_4xx_before_the_sql_commit_is_a_500_and_rolls_everything_back(self) -> None:
		"""The same rule before the SQL ``COMMIT`` (a ``before_commit`` callback): 500 ``internal_error``,
		exactly one audit row, nothing committed."""
		marker, ref = unique("before-commit-4xx"), unique("ref")

		def boom() -> None:
			raise frappe.ValidationError(f"before commit rejected {marker}")

		def inject(name: str) -> None:
			if name == "finalized":  # Database.commit runs before_commit callbacks before the SQL COMMIT
				frappe.db.before_commit.add(boom)

		with captured_logs() as logs, patch.object(journal, "_checkpoint", side_effect=inject):
			failed = self.start(ref=ref, label="before-commit-4xx")
		self.assertSanitizedFailure(failed)  # 500 internal_error, exactly one internal_error audit row
		self.assertNotIn("session_token", frappe.as_json(failed.body))
		self.assertEqual(self.count("AI Session", {"external_session_ref": ref}), 0)
		self.assertEqual(operations_for(self.runtime.user), [])
		self.assertNowhere(marker, logs)

	# --- a bound tool call and end_session launched on one session row (docs/12 §1.5): an attempt ---

	def lock_waiters(self) -> int | None:
		"""Transactions waiting on a lock, when the DB user may read ``INNODB_TRX`` (else ``None``)."""
		try:
			rows = frappe.db.sql(
				"SELECT COUNT(*) FROM information_schema.INNODB_TRX WHERE trx_state = 'LOCK WAIT'"
			)
			return int(rows[0][0])
		except Exception:
			return None

	def wait_for_launch(
		self, expected: int, entered: list[str], boxes: list[dict[str, Any]], *, can_see: bool
	) -> None:
		"""Wait (an ATTEMPT to let the launched requests reach the row this test connection locks) until
		the count of all InnoDB lock waiters reaches ``expected`` when it is readable, or until the
		requests' own signal (sent just BEFORE their locking read) plus a settle time has passed. Neither
		identifies the target row: this does not confirm that the requests were waiting on it. It asserts
		that no request finished while the lock was held."""
		signalled: float | None = None
		deadline = time.monotonic() + 60
		while time.monotonic() < deadline:
			for box in boxes:
				self.assertNotIn("response", box, "a request finished while the session row was locked")
				self.assertNotIn("error", box, box.get("error"))
			waiters = self.lock_waiters() if can_see else None
			if waiters is not None and waiters >= expected:
				return
			if len(entered) >= expected:
				signalled = signalled or time.monotonic()
				if time.monotonic() - signalled >= 3:
					return
			time.sleep(0.05)
		self.fail(f"{expected} request(s) did not reach the point of the locked session row in time")

	def race(self, first: str, second: str) -> tuple[Response, Response, str, str]:
		"""Two real HTTP requests (``search_kb`` as the receptionist, ``end_session`` as the runtime) on
		separate connections, launched in the given order while this connection holds the session row
		lock, then the lock is released: an attempt to induce contention, not a confirmed one.
		Returns (tool response, end response, session id, credential)."""
		session_id, token = self.started()
		can_see = (
			self.lock_waiters() is not None
		)  # probed BEFORE the lock: a failed probe must not release it
		frappe.db.rollback()
		entered: list[str] = []
		original = sessions.resolve_session

		def watch(*args: Any, **kwargs: Any) -> Any:
			entered.append("bound")  # signalled just before the SELECT ... FOR UPDATE
			return original(*args, **kwargs)

		frappe.db.rollback()
		frappe.db.sql("SELECT name FROM `tabAI Session` WHERE name = %s FOR UPDATE", (session_id,))
		self.addCleanup(frappe.db.rollback)  # never leave the row locked
		boxes: list[dict[str, Any]] = []
		threads: list[Any] = []
		launch = {
			"tool": lambda: start_http(
				"GET",
				SEARCH_PATH,
				headers={**self.ai.auth, **header(token), **self.residue.correlation("race-tool")},
				query={"query": "Demo Clinic"},
			),
			"end": lambda: start_http(
				"POST",
				END_PATH,
				headers={**self.runtime.auth, **header(token), **self.residue.correlation("race-end")},
				json_body={"outcome": "resolved_by_ai"},
			),
		}
		with patch.object(sessions, "resolve_session", side_effect=watch):
			for position, kind in enumerate((first, second), start=1):
				thread, box = launch[kind]()
				threads.append(thread)
				boxes.append(box)
				self.wait_for_launch(position, entered, boxes, can_see=can_see)
			frappe.db.rollback()  # release the lock: the queued requests run in arrival order
			for thread in threads:
				thread.join(90)
		for box in boxes:
			self.assertNotIn("error", box, box.get("error"))
			self.assertIn("response", box)
		by_kind = dict(zip((first, second), boxes, strict=True))
		return by_kind["tool"]["response"], by_kind["end"]["response"], session_id, token

	def test_tool_call_then_end_session_launched_under_a_row_lock_give_the_expected_outcomes(self) -> None:
		"""Tool first: 200 then 200, and no 500 or MariaDB 1020. Not a proof that both waited on the row."""
		tool, end, session_id, token = self.race("tool", "end")
		self.assertEqual(tool.status, 200, tool.body)  # the tool call ran first, on the active session
		self.assertEqual(end.status, 200, end.body)  # then the end succeeded
		self.assertEqual(self.session_row(session_id).state, "ended")
		self.assertNotIn("1020", frappe.as_json([tool.body, end.body]))
		self.assertRefused(self.search(self.ai, header(token)), 401, "session_expired", "ai_session_ended")

	def test_end_session_then_tool_call_launched_under_a_row_lock_refuses_the_tool(self) -> None:
		"""End first: 200, then the tool 401 ``ai_session_ended``; no 500 or MariaDB 1020. Not a proof that
		both waited on the row."""
		tool, end, session_id, _token = self.race("end", "tool")
		self.assertEqual(end.status, 200, end.body)  # the end ran first
		self.assertRefused(tool, 401, "session_expired", "ai_session_ended")  # the documented refusal
		self.assertNotIn("1020", frappe.as_json([tool.body, end.body]))
		self.assertEqual(self.session_row(session_id).state, "ended")
