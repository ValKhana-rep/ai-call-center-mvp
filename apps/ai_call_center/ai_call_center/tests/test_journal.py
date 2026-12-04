"""FND-02 journal proofs on the pinned site: P2, P4, P5, OC-13 and contract/crash tests (a)-(d), docs/12 §3.

``TestJournalLibrary`` runs in-process with ``Database.commit`` patched (rolled back afterwards);
``TestJournalReplayCommitted`` commits like a request does, because replay starts a fresh transaction.
``TestJournalOverHTTP`` drives the test-only keyed method ``testonly.journal_probe`` through the real
WSGI application on separate DB connections (threads) and commits; it cleans up after itself.
"""

import threading
import time
from unittest.mock import patch

import frappe
from frappe.deferred_insert import save_to_db
from frappe.tests.utils import FrappeTestCase

from ai_call_center import boundary, journal
from ai_call_center.api import testonly
from ai_call_center.boundary import AI_RECEPTIONIST, AIRequest, trusted_write
from ai_call_center.tests.support import (
	PUBLISHED_METHODS,
	Residue,
	events_for,
	http,
	in_new_connection,
	notes_titled,
	operations_for,
	reset_ai_request_state,
	start_http,
	unique,
)

PROBE = "/api/method/ai_call_center.api.testonly.journal_probe"
PROBE_SPEC = boundary.REGISTRY[testonly.journal_probe]
PROBE_PUBLISHED = PUBLISHED_METHODS["ai_call_center.api.testonly.journal_probe"]  # docs/12 literal
ERROR_KEYS = {"status", "code", "correlation_id", "retryable"}


class _DatabaseUnavailable(Exception):
	"""Stands in for a database ``OperationalError`` (no ``http_status_code``: an unexpected failure)."""


def _as(user: str) -> AIRequest:
	"""In-process request context for library tests (what enforce() establishes over HTTP)."""
	frappe.set_user(user)
	req = AIRequest(
		method=PROBE_SPEC.name,
		route="internal",
		canonical=True,
		correlation_id=unique("corr"),
		principal=user,
		role=AI_RECEPTIONIST,
		spec=PROBE_SPEC,
	)
	frappe.local.ai_request = req
	return req


class TestJournalLibrary(FrappeTestCase):
	def setUp(self) -> None:
		frappe.set_user("Administrator")
		commit_patch = patch.object(type(frappe.local.db), "commit", lambda *args, **kwargs: None)
		commit_patch.start()
		self.addCleanup(commit_patch.stop)
		self.user = (
			frappe.get_doc(
				{
					"doctype": "User",
					"email": f"{unique('lib')}@example.test",
					"first_name": "Lib",
					"send_welcome_email": 0,
					"roles": [{"role": AI_RECEPTIONIST}],
				}
			)
			.insert(ignore_permissions=True)
			.name
		)

	def tearDown(self) -> None:
		reset_ai_request_state()
		frappe.db.rollback()
		frappe.set_user("Administrator")

	def test_principal_is_server_side_and_identity_immutable(self) -> None:
		_as(self.user)
		with trusted_write():  # the journal's own write path (untrusted writes: TestProtectedRecords)
			op = frappe.get_doc(
				{
					"doctype": "AI Operation",
					"principal_id": "spoofed@example.test",
					"kind": testonly.KIND,
					"idempotency_key": unique("key"),
					"request_fingerprint": "v1:x",
				}
			).insert(ignore_permissions=True)
			self.assertEqual(op.principal_id, self.user)
			self.assertEqual(op.session_id, journal.NO_SESSION)
			self.assertEqual(
				op.identity_key,
				journal.identity_key(self.user, journal.NO_SESSION, testonly.KIND, op.idempotency_key),
			)
			op.status = "committed"
			op.save(ignore_permissions=True)
			op.reload()
			op.attempt_count = 5
			with self.assertRaisesRegex(frappe.ValidationError, "cannot be changed"):
				op.save(ignore_permissions=True)

	def test_fingerprint_is_canonical(self) -> None:
		fp = journal.request_fingerprint
		self.assertEqual(fp("k", None, {"a": 1, "b": "x"}), fp("k", None, {"b": "x", "a": 1}))
		self.assertNotEqual(fp("k", None, {"a": 1}), fp("k", ("Note", "n"), {"a": 1}))
		self.assertNotEqual(fp("k", None, {"a": 1}), fp("k2", None, {"a": 1}))
		self.assertTrue(fp("k", None, {}).startswith("v1:"))


class TestJournalReplayCommitted(FrappeTestCase):
	"""(a) and (b) against committed rows: the replay path starts a fresh transaction (docs/12 §3)."""

	def setUp(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		self.residue = Residue()
		self.addCleanup(self.residue.cleanup)
		self.addCleanup(reset_ai_request_state)
		self.ai = self.residue.user("lib", [AI_RECEPTIONIST], keys=False)

	def _run(self, *, key: str, session: str, title: str, target=None, recheck=None):
		outcome = journal.run_keyed(
			kind=testonly.KIND,
			payload={"title": title},
			execute=lambda _op: testonly.write_note(title),
			target=target,
			events=testonly.EVENTS,
			session_id=session,
			recheck=recheck,
			idempotency_key=key,
		)
		frappe.db.commit()  # what Frappe does when the POST returns
		return outcome

	def test_a_two_sessions_same_key_and_body_are_independent(self) -> None:
		_as(self.ai.user)
		key, title = unique("key"), unique("note")
		first = self._run(key=key, session="session-A", title=title)
		second = self._run(key=key, session="session-B", title=title)
		self.assertEqual((first.status, second.status), ("committed", "committed"))
		self.assertNotEqual(first.operation_id, second.operation_id)
		self.assertEqual(notes_titled(title), 2)
		replay = self._run(key=key, session="session-A", title=title)
		self.assertEqual(replay.operation_id, first.operation_id)
		self.assertEqual(notes_titled(title), 2)

	def test_b_replay_after_session_revocation_refused_and_changed_target_conflicts(self) -> None:
		_as(self.ai.user)
		key, title = unique("key"), unique("note")
		first = self._run(key=key, session="session-A", title=title, target=("Note", "slot-1"))

		def revoked() -> None:
			raise boundary.Unauthenticated("session_revoked")

		with self.assertRaises(boundary.Unauthenticated) as refused:
			self._run(key=key, session="session-A", title=title, target=("Note", "slot-1"), recheck=revoked)
		self.assertNotIn(first.operation_id, str(refused.exception))
		self.assertFalse(hasattr(refused.exception, "operation_id"))

		with self.assertRaises(boundary.Conflict):
			self._run(key=key, session="session-A", title=title, target=("Note", "slot-2"))
		with self.assertRaises(boundary.Conflict):
			self._run(key=key, session="session-A", title=f"{title}-changed", target=("Note", "slot-1"))
		self.assertEqual(notes_titled(title), 1)


class TestJournalOverHTTP(FrappeTestCase):
	def setUp(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		self.residue = Residue()
		self.addCleanup(self.residue.cleanup)
		self.ai = self.residue.user("ai", [AI_RECEPTIONIST])

	def probe(self, title: str, key: str | None, *, path: str = PROBE, label: str = "probe"):
		headers = {**self.ai.auth, **self.residue.correlation(label)}
		if key is not None:
			headers["Idempotency-Key"] = key
		return http("POST", path, headers=headers, json_body={"title": title})

	def test_p2_atomic_finalization_replay_and_conflict(self) -> None:
		key, title = unique("key"), unique("note")
		first = self.probe(title, key)
		self.assertEqual(first.status, 200, first.body)
		self.assertEqual(first.message["status"], "committed")
		op_id = first.message["operation_id"]
		ops = operations_for(self.ai.user)
		self.assertEqual(len(ops), 1)
		self.assertEqual((ops[0].name, ops[0].status, ops[0].target_doctype), (op_id, "committed", "Note"))
		# OC-13: exactly the event rows the docs/12 §2.1 table publishes (literal, not code constants).
		self.assertEqual(ops[0].kind, "test.journal_probe")
		self.assertEqual(ops[0].kind, PROBE_PUBLISHED["kind"])
		events = events_for(op_id)
		self.assertEqual(sorted(e.event_type for e in events), ["followup.requested"])
		self.assertEqual(tuple(e.event_type for e in events), PROBE_PUBLISHED["events"])
		self.assertEqual(len(events), 1)
		self.assertEqual(events[0].delivery_status, "pending")
		logs = frappe.get_all(
			"AI Action Log", filters={"operation": op_id}, fields=["outcome", "allowed_diff"]
		)
		self.assertEqual(len(logs), 1)
		self.assertEqual(logs[0].outcome, "success")

		# Same logical request via the other served alias: stored result, no second write.
		replay = self.probe(title, key, path=PROBE.replace("/api/method/", "/api/v1/method/"))
		self.assertEqual(replay.status, 200, replay.body)
		self.assertEqual(
			(replay.message["operation_id"], replay.message["data"]), (op_id, first.message["data"])
		)
		self.assertEqual(notes_titled(title), 1)
		self.assertEqual(len(operations_for(self.ai.user)), 1)
		self.assertEqual(len(events_for(op_id)), 1)

		conflict = self.probe(f"{title}-changed", key, label="conflict")
		self.assertEqual(conflict.status, 409, conflict.body)
		self.assertEqual(conflict.message["code"], "idempotency_conflict")
		self.assertNotIn("operation_id", conflict.message)
		self.assertEqual(len(self.residue.audit_rows(outcome="conflict")), 1)

		missing = self.probe(unique("note"), None, label="nokey")
		self.assertEqual((missing.status, missing.message["code"]), (400, "invalid_request"))

	def test_p2_failure_injection_leaves_nothing_but_the_failure_row(self) -> None:
		for checkpoint in ("domain_written", "before_operation_save", "before_action_log", "finalized"):
			title = unique("note")

			def fail(name: str, _at=checkpoint) -> None:
				if name == _at:
					raise RuntimeError("injected")

			with patch.object(journal, "_checkpoint", side_effect=fail):
				response = self.probe(title, unique("key"), label="inject")
			self.assertEqual(response.status, 500, (checkpoint, response.body))
			self.assertEqual(response.message["code"], "internal_error")
			self.assertTrue(response.message["retryable"])
			self.assertEqual(notes_titled(title), 0, checkpoint)
			self.assertEqual(operations_for(self.ai.user), [], checkpoint)
			self.assertEqual(
				len(self.residue.audit_by_correlation(response.message["correlation_id"])), 1, checkpoint
			)

	def test_s4_unexpected_failure_leaves_no_payload_in_error_log(self) -> None:
		"""E2E-21: an unexpected exception in a covered method (staged-write failure) answers 500
		``internal_error``; neither Error Log (all fields, incl. Frappe's deferred error snapshot, which
		stores the request path, Referer and form_dict) nor AI Action Log carries the marker sent in the
		body, the Referer header, the query string or the exception message, while one sanitized
		diagnostic (allow-listed metadata, type + frames, correlation ID) is still recorded."""
		marker = unique("e2e21-marker")

		def fail(name: str) -> None:
			if name == "domain_written":
				raise RuntimeError(f"staged write failed for {marker}")

		with patch.object(journal, "_checkpoint", side_effect=fail):
			response = self.leaky_probe(marker)
		diagnostic = self.assert_sanitized_failure(response, marker)
		self.assertIn("ai_call_center/journal.py", diagnostic.error)
		self.assertEqual(notes_titled(marker), 0)

	def test_t1_pre_dispatch_failure_leaves_no_payload_in_error_log(self) -> None:
		"""E2E-21 (T1b): an unexpected exception in the boundary's own pre-dispatch code (auth hook:
		the AI-principal throttle, e.g. Redis unavailable) is handled like one in the method: 500
		envelope, one audit row, one sanitized diagnostic, no payload-bearing Error Log row. The request
		path carries the marker too (a v1 alias; the throttle runs before the alias check)."""
		marker = unique("e2e21-pre")
		throttle = patch.object(
			boundary, "_count_ai_principal_request", side_effect=RuntimeError(f"redis down {marker}")
		)
		with throttle:
			response = self.leaky_probe(marker, path=f"{PROBE}/{marker}")
		diagnostic = self.assert_sanitized_failure(response, marker)
		self.assertIn("ai_call_center/boundary.py", diagnostic.error)
		self.assertIn('"route": "v1"', diagnostic.metadata)
		self.assertEqual(notes_titled(marker), 0)

		# T2: a failing diagnostic insert cannot roll back the committed denial audit row.
		with throttle, patch.object(boundary, "_log_diagnostic", side_effect=RuntimeError("boom")):
			response = self.leaky_probe(marker)
		self.assertEqual((response.status, response.message["code"]), (500, "internal_error"), response.body)
		self.assertEqual(len(self.residue.audit_by_correlation(response.message["correlation_id"])), 1)

		# T2 (round 4, C): the diagnostic is written only after the audit row committed; a failing
		# audit write leaves no Error Log diagnostic for the request, which still gets its envelope.
		with throttle, patch.object(boundary, "log_action", side_effect=RuntimeError("audit down")):
			response = self.leaky_probe(marker)
		self.assertEqual((response.status, response.message["code"]), (500, "internal_error"), response.body)
		correlation_id = response.message["correlation_id"]
		self.assertEqual(self.residue.audit_by_correlation(correlation_id), [])
		save_to_db()
		frappe.db.commit()
		diagnostics = frappe.get_all("Error Log", filters={"error": ["like", f"%{correlation_id}%"]})
		self.assertEqual(diagnostics, [])

	def test_t1_unexpected_method_resolution_failure_is_internal_error(self) -> None:
		"""Round 4 (B): only a missing/invalid target is ``unknown_method`` (404). Any other failure of
		the method lookup for a valid covered method (here a database-style error) is the sanitized
		500 ``internal_error``: one audit row, one sanitized diagnostic, no marker in Error Log."""
		marker = unique("e2e21-resolve")
		real_get_attr = frappe.get_attr

		def lookup(method_string: str):
			if method_string == PROBE_SPEC.name:
				raise _DatabaseUnavailable(f"lost connection while resolving {marker}")
			return real_get_attr(method_string)

		with patch.object(frappe, "get_attr", side_effect=lookup):
			response = self.leaky_probe(marker)
			unknown = [
				self.leaky_probe(marker, path="/api/method/ai_call_center.api.testonly.no_such_probe"),
				self.leaky_probe(marker, path="/api/method/ai_call_center.no_such_module.probe"),
			]
		exception_type = f"{_DatabaseUnavailable.__module__}.{_DatabaseUnavailable.__qualname__}"
		diagnostic = self.assert_sanitized_failure(response, marker, exception_type=exception_type)
		self.assertIn("ai_call_center/boundary.py", diagnostic.error)
		audit = self.residue.audit_by_correlation(response.message["correlation_id"])
		self.assertEqual(audit[0].action, PROBE_SPEC.name)  # a published method keeps its dotted name
		self.assertEqual(notes_titled(marker), 0)

		# Genuinely unknown targets (missing attribute, missing module) are still 404 unknown_method.
		for unknown_response in unknown:
			self.assertEqual(
				(unknown_response.status, unknown_response.message["code"]),
				(404, "not_found"),
				unknown_response.body,
			)
			rows = self.residue.audit_by_correlation(unknown_response.message["correlation_id"])
			self.assertEqual([(r.reason, r.action) for r in rows], [("unknown_method", "(unresolved)")])

	def leaky_probe(self, marker: str, *, path: str = PROBE):
		"""A covered request carrying ``marker`` in the JSON body, the Referer and the query string."""
		headers = {
			**self.ai.auth,
			**self.residue.correlation("e2e21"),
			"Idempotency-Key": unique("key"),
			"Referer": f"https://referrer.example.test/{marker}?ref={marker}",
		}
		# A JSON body is the whole form_dict (frappe.app.make_form_dict); the query string still
		# reaches the request (full_path) without becoming an unknown field.
		return http("POST", path, headers=headers, json_body={"title": marker}, query={"q": marker})

	def assert_sanitized_failure(self, response, marker: str, exception_type: str = "builtins.RuntimeError"):
		since = frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-2)
		self.assertEqual((response.status, response.message["code"]), (500, "internal_error"), response.body)
		self.assertNotIn(marker, frappe.as_json(response.body))
		correlation_id = response.message["correlation_id"]
		# Flush Frappe's deferred inserts (the error snapshot is queued in Redis, not inserted directly).
		save_to_db()
		frappe.db.commit()
		error_logs = frappe.get_all("Error Log", filters={"creation": [">=", since]}, fields=["*"])
		self.assertFalse([e.name for e in error_logs if marker in frappe.as_json(e)], "payload in Error Log")
		audit = self.residue.audit_by_correlation(correlation_id)
		self.assertEqual(len(audit), 1)
		self.assertNotIn(marker, frappe.as_json(audit))
		self.assertEqual(audit[0].result_code, "internal_error")
		diagnostics = [e for e in error_logs if correlation_id in (e.error or "")]
		self.assertEqual(len(diagnostics), 1, [e.method for e in error_logs])
		diagnostic = diagnostics[0]
		self.assertIn(exception_type, diagnostic.error)
		self.assertIn(testonly.journal_probe.__module__, diagnostic.method)
		metadata = frappe.parse_json(diagnostic.metadata)
		self.assertEqual(
			set(metadata),
			{
				"type",
				"correlation_id",
				"method",
				"route",
				"http_method",
				"http_status",
				"exception_type",
				"user",
			},
		)
		self.assertEqual(metadata["exception_type"], exception_type)
		self.assertEqual((metadata["correlation_id"], metadata["http_status"]), (correlation_id, 500))
		self.assertEqual((diagnostic.reference_doctype, diagnostic.reference_name), (None, None))
		return diagnostic

	def test_p4_in_method_rejection_after_staged_write_rolls_back_and_audits(self) -> None:
		title = unique("note")

		def refuse(name: str) -> None:
			if name == "domain_written":
				raise boundary.PolicyRefused("test_policy_refusal")

		with patch.object(journal, "_checkpoint", side_effect=refuse):
			response = self.probe(title, unique("key"), label="p4")
		self.assertEqual((response.status, response.message["code"]), (403, "policy_refused"))
		self.assertEqual(notes_titled(title), 0)
		self.assertEqual(operations_for(self.ai.user), [])
		rows = self.residue.audit_by_correlation(response.message["correlation_id"])
		self.assertEqual(
			[(r.outcome, r.reason, r.actor) for r in rows], [("denied", "test_policy_refusal", self.ai.user)]
		)

	def test_test_only_method_disabled_in_production(self) -> None:
		"""The REAL gate over HTTP: ``allow_tests`` removed from site_config.json (production state)."""
		from frappe.installer import update_site_config

		original = frappe.conf.get("allow_tests")
		self.assertTrue(original)  # bench run-tests requires it

		def restore() -> None:
			update_site_config("allow_tests", original)
			frappe.local.conf["allow_tests"] = original

		update_site_config("allow_tests", "None")  # deletes the key and clears the config cache
		self.addCleanup(restore)
		title = unique("note")
		response = self.probe(title, unique("key"), label="prod")
		restore()
		self.assertEqual((response.status, response.message["code"]), (404, "not_found"))
		self.assertEqual(operations_for(self.ai.user), [])
		self.assertEqual(notes_titled(title), 0)
		rows = self.residue.audit_by_correlation(response.message["correlation_id"])
		self.assertEqual([(r.outcome, r.reason) for r in rows], [("denied", "test_method_disabled")])

	# --- concurrency: (d) and P5 ---------------------------------------------------------------

	def _race(self, winner_title: str, loser_title: str, key: str, *, while_blocked=None):
		"""Hold the winner after its claim; let the loser block on the claim's unique index; release."""
		claimed, release, loser_ready = threading.Event(), threading.Event(), threading.Event()

		def checkpoint(name: str) -> None:
			if name == "claimed" and not claimed.is_set():
				claimed.set()
				release.wait(30)
			elif name == "before_claim" and claimed.is_set():
				loser_ready.set()

		with patch.object(journal, "_checkpoint", side_effect=checkpoint):
			winner, wbox = start_http(
				"POST",
				PROBE,
				headers={**self.ai.auth, "Idempotency-Key": key},
				json_body={"title": winner_title},
			)
			self.assertTrue(claimed.wait(30))
			loser, lbox = start_http(
				"POST",
				PROBE,
				headers={**self.ai.auth, "Idempotency-Key": key},
				json_body={"title": loser_title},
			)
			self.assertTrue(loser_ready.wait(30))
			self._wait_for_blocked_claim()
			if while_blocked:
				while_blocked()
			release.set()
			winner.join(60)
			loser.join(60)
		return wbox["response"], lbox["response"]

	@staticmethod
	def _wait_for_blocked_claim() -> None:
		deadline = time.monotonic() + 10
		while time.monotonic() < deadline:
			frappe.db.rollback()
			blocked = frappe.db.sql(
				"SELECT COUNT(*) FROM information_schema.PROCESSLIST WHERE INFO LIKE %s",
				("INSERT INTO `tabAI Operation`%",),
			)[0][0]
			if blocked:
				return
			time.sleep(0.1)
		time.sleep(1)  # processlist not visible: fall back to a fixed wait

	def test_d_concurrent_duplicate_pair_one_write_one_operation(self) -> None:
		key, title = unique("key"), unique("note")
		winner, loser = self._race(title, title, key)
		self.assertEqual((winner.status, loser.status), (200, 200), (winner.body, loser.body))
		self.assertEqual(winner.message["operation_id"], loser.message["operation_id"])
		self.assertEqual(winner.message["data"], loser.message["data"])
		self.assertEqual(notes_titled(title), 1)
		ops = operations_for(self.ai.user)
		self.assertEqual(len(ops), 1)
		self.assertEqual(len(events_for(ops[0].name)), 1)

	def test_p5_pending_winner_identity_recheck_conflict(self) -> None:
		key, title = unique("key"), unique("note")
		winner, loser = self._race(title, f"{title}-different", key)
		self.assertEqual(winner.status, 200, winner.body)
		self.assertEqual((loser.status, loser.message["code"]), (409, "idempotency_conflict"))
		self.assertNotIn("operation_id", loser.message)
		self.assertEqual(notes_titled(title), 1)
		self.assertEqual(notes_titled(f"{title}-different"), 0)

	def _revoke_ai_role(self) -> None:
		frappe.db.delete("Has Role", {"parent": self.ai.user, "role": AI_RECEPTIONIST})
		frappe.db.commit()

	def test_p5_pending_winner_authorization_recheck(self) -> None:
		key, title = unique("key"), unique("note")
		winner, loser = self._race(title, title, key, while_blocked=self._revoke_ai_role)
		self.assertEqual(winner.status, 200, winner.body)
		self.assertEqual((loser.status, loser.message["code"]), (403, "forbidden"))
		self.assertEqual(set(loser.message), ERROR_KEYS)
		rows = self.residue.audit_by_correlation(loser.message["correlation_id"])
		self.assertEqual([(r.outcome, r.reason) for r in rows], [("denied", "role_missing")])

	def test_p5_revoked_loser_with_changed_request_gets_denial_not_conflict(self) -> None:
		"""Authorization is checked BEFORE the fingerprint: a revoked loser whose logical request also
		differs gets the denial envelope - no operation id, stored result or conflict signal."""
		key, title = unique("key"), unique("note")
		changed = f"{title}-different"
		winner, loser = self._race(title, changed, key, while_blocked=self._revoke_ai_role)
		self.assertEqual(winner.status, 200, winner.body)
		self.assertEqual((loser.status, loser.message["code"]), (403, "forbidden"), loser.body)
		self.assertEqual(set(loser.message), ERROR_KEYS)  # no operation_id, no data
		self.assertNotIn(winner.message["operation_id"], str(loser.body))
		self.assertNotIn(title, str(loser.body))
		rows = self.residue.audit_by_correlation(loser.message["correlation_id"])
		self.assertEqual(
			[(r.outcome, r.result_code, r.reason) for r in rows], [("denied", "forbidden", "role_missing")]
		)
		self.assertEqual(self.residue.audit_rows(outcome="conflict"), [])
		self.assertEqual(notes_titled(changed), 0)

	def test_p5_persisted_pending_operation_rechecked_then_reported_pending(self) -> None:
		key = unique("key")
		frappe.set_user(self.ai.user)
		frappe.local.ai_request = None
		op = journal.claim_external(
			kind=testonly.KIND, payload={"title": "x"}, external_ref=unique("ext"), idempotency_key=key
		)
		frappe.set_user("Administrator")
		pending = self.probe("x", key, label="pending")
		self.assertEqual(pending.status, 202, pending.body)
		self.assertEqual((pending.message["status"], pending.message["operation_id"]), ("pending", op.name))
		self.assertEqual(pending.message["data"], {})

		frappe.db.set_value("User", self.ai.user, "enabled", 0)
		frappe.db.commit()
		refused = self.probe("x", key, label="pending-disabled")
		self.assertEqual(refused.status, 401)
		self.assertNotIn("operation_id", refused.message)

	# --- (c) crash between verified outcome and finalization -----------------------------------

	@staticmethod
	def _verify_by_note(external_ref: str):
		note = frappe.db.get_value("Note", {"title": external_ref}, "name")
		if not note:
			return None
		return "committed", journal.DomainResult({"note": note}, "Note", note)

	def _claim_external(self, ref: str):
		frappe.set_user(self.ai.user)
		frappe.local.ai_request = None
		op = journal.claim_external(
			kind=testonly.KIND, payload={"title": ref}, external_ref=ref, idempotency_key=unique("key")
		)
		frappe.set_user("Administrator")
		return op

	def _assert_unfinalized(self, name: str) -> None:
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("AI Operation", name, "status"), "pending")
		self.assertEqual(events_for(name), [])
		self.assertEqual(frappe.db.count("AI Action Log", {"operation": name}), 0)

	def test_c_crash_reconciliation_exactly_one_commit_and_event(self) -> None:
		proven, unproven = unique("ext"), unique("ext")
		op = self._claim_external(proven)
		other = self._claim_external(unproven)
		testonly.write_note(proven)  # the outside-authority write happens
		frappe.db.commit()
		self._assert_unfinalized(op.name)

		# The reconciler crashes AFTER verify() proved the outcome and BEFORE finalization committed:
		# right after verification, and part-way through finalization (operation saved, no audit row).
		for crash_at in ("reconcile_verified", "before_action_log"):

			def crash(name: str, _at=crash_at) -> None:
				if name == _at:
					raise RuntimeError(f"crash at {_at}")

			with patch.object(journal, "_checkpoint", side_effect=crash):
				with self.assertRaisesRegex(RuntimeError, crash_at):
					journal.reconcile(testonly.KIND, self._verify_by_note, events=testonly.EVENTS)
			frappe.db.rollback()  # the crashed process's open transaction is lost
			self._assert_unfinalized(op.name)

		# Recovery: a fresh process/connection reconciles (twice: reconciliation is idempotent).
		for _ in range(2):
			in_new_connection(
				lambda: journal.reconcile(testonly.KIND, self._verify_by_note, events=testonly.EVENTS)
			)
		frappe.db.rollback()
		committed = frappe.get_all(
			"AI Operation", filters={"principal_id": self.ai.user, "status": "committed"}, pluck="name"
		)
		self.assertEqual(committed, [op.name])
		self.assertEqual([e.event_type for e in events_for(op.name)], ["followup.requested"])
		rows = frappe.get_all("AI Action Log", filters={"operation": op.name}, fields=["reason", "outcome"])
		self.assertEqual([(r.reason, r.outcome) for r in rows], [("reconciled", "success")])
		self.assertEqual(frappe.db.get_value("AI Operation", other.name, "status"), "unknown")
		self.assertEqual(events_for(other.name), [])

	def test_reconcile_never_regresses_a_concurrently_finalized_operation(self) -> None:
		"""A request finalizes the operation and commits between the reconciler's read and its write;
		the reconciler's inconclusive verdict must not overwrite ``committed`` with ``unknown``."""
		frappe.db.rollback()
		supported = frappe.db.sql("SHOW SESSION VARIABLES LIKE 'innodb_snapshot_isolation'")
		original = supported[0][1] if supported else None
		settings = ("OFF", "ON") if supported else (None,)

		def restore() -> None:
			frappe.db.rollback()
			if original is not None:
				frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {original}")

		self.addCleanup(restore)
		for setting in settings:
			frappe.db.rollback()
			if setting is not None:
				frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {setting}")
			ref = unique("ext")
			op = self._claim_external(ref)

			def finalize_elsewhere() -> None:
				journal.finalize_external(
					op.name,
					status="committed",
					result=journal.DomainResult({"note": "elsewhere"}),
					events=testonly.EVENTS,
				)

			def verify(external_ref: str):
				if external_ref != ref:
					return None
				# The reconciler has read the operation as pending in its snapshot ...
				self.assertEqual(frappe.db.get_value("AI Operation", op.name, "status"), "pending")
				in_new_connection(finalize_elsewhere)  # ... and a request now finalizes and commits.
				return None  # inconclusive from the reconciler's point of view

			journal.reconcile(testonly.KIND, verify, events=testonly.EVENTS)
			frappe.db.rollback()
			self.assertEqual(frappe.db.get_value("AI Operation", op.name, "status"), "committed", setting)
			self.assertEqual(len(events_for(op.name)), 1, setting)
