"""S1-4c G1 (PR G, owner decision 2026-12-22): caller's name and callback number, unverified caller.

Server side: ``ticket.set_callback_details`` (runtime role, bound session, keyed), the three HD Ticket fields at
permission level 8 (approved by the coordinator; the spec text said 9), the daily retention job
(``callback_details.purge``), deletion and split of a ticket with values, and the canary that proves the raw values
stay in those fields. The role-by-role read matrix is in ``test_s1_4c_g1_level_eight_reads.py``.

Committing tests for a bench (see ``support.py``). Assertions: a field parser's refusal reason is asserted on the
function (``e.exception.reason``); a method refusal's reason is asserted on the one AI Action Log row it writes; its
HTTP response asserts status and code only.
"""

import hashlib
import io
import json
from contextlib import redirect_stdout
from typing import Any
from unittest.mock import MagicMock, patch

import frappe
from frappe.core.doctype.access_log.access_log import make_access_log
from frappe.deferred_insert import save_to_db
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, now_datetime

from ai_call_center import boundary, callback_details, journal
from ai_call_center.api import ticket as ticket_api  # registers the ticket tools
from ai_call_center.boundary import AI_AUTOMATION, AI_RECEPTIONIST, InvalidRequest
from ai_call_center.patches.v0_1 import mask_callback_access_log_filters as access_log_patch
from ai_call_center.tests.callback_details_support import (
	CANARY_NAME,
	CANARY_NUMBER,
	CANARY_NUMBER_STORED,
	HEADER,
	NAME,
	NUMBER,
	PATH,
	SAVED_AT,
	SET_DETAILS,
	TICKET,
	CallbackDetailsFixtures,
	canary_free,
	resolved_status,
)
from ai_call_center.tests.kb_tkt2_support import TicketResidue
from ai_call_center.tests.support import http, unique
from ai_call_center.tests.test_book03_3_races import wait_for_lock_waiter
from ai_call_center.tests.test_boundary import BoundaryTestCase

TRUSTED_ROLE = "AI Trusted Runtime"


def post(path, headers, body):
	return http("POST", path, headers=headers, json_body=body)


class CallbackDetailsTestCase(CallbackDetailsFixtures, BoundaryTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.started_at = now_datetime()  # before any cleanup is registered: the cleanups read it
		self.tickets = TicketResidue(self.residue)
		self.addCleanup(self.tickets.cleanup)  # runs before the Residue cleanup (LIFO)
		self.addCleanup(self.clean_side_effects)  # registered last, so it runs first
		self.ai = self.residue.user("ai", [AI_RECEPTIONIST])
		self.runtime = self.residue.user("rt", [TRUSTED_ROLE])

	def refusals_for(self, correlation: str) -> list[str]:
		"""Reasons of the AI Action Log rows one request wrote (a refusal writes one denial row)."""
		return [row.reason for row in self.residue.audit_by_correlation(correlation)]

	def assert_refused(self, response, code: str, status: int = 403) -> None:
		self.assertEqual(response.status, status, response.body)
		self.assertEqual(response.message.get("code") if response.message else None, code, response.body)

	def raw_set(self, session, ticket, *, name=CANARY_NAME, number=CANARY_NUMBER, principal=None):
		"""One method call with its own correlation id, so the refusal row can be found."""
		correlation = self.residue.correlation("raw")
		headers = {
			**(principal or self.runtime).auth,
			**session,
			**correlation,
			"Idempotency-Key": unique("g1"),
		}
		response = post(
			f"{PATH}{SET_DETAILS}",
			headers,
			{"ticket_id": ticket, "name": name, "number": number},
		)
		return response, correlation["X-Correlation-ID"]

	# --- the method and its role --------------------------------------------------------------------

	def test_registered_as_runtime_only_keyed_bound_method(self) -> None:
		name = "ai_call_center.api.ticket.set_callback_details"
		specs = [s for s in boundary.REGISTRY.values() if s.name == name]
		self.assertEqual(len(specs), 1)
		spec = specs[0]
		self.assertEqual(spec.roles, (TRUSTED_ROLE,))
		self.assertTrue(spec.runtime_only)
		self.assertTrue(spec.keyed)
		self.assertEqual(spec.session, "required")
		self.assertEqual(spec.http_methods, ("POST",))

	def test_receptionist_and_automation_cannot_call_it(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		automation = self.residue.user("automation", [AI_AUTOMATION])
		self.assert_logged_in(self.ai)
		# AI Automation is refused get_logged_user too (api.automation.confine_principal), so its live key is
		# shown by the refusal's audit row, written for that user (a dead key is 401 and its row is Guest's).
		for principal in (self.ai, automation):
			with self.subTest(user=principal.user):
				response, correlation = self.raw_set(session, ticket, principal=principal)
				self.assert_refused(response, "forbidden")
				rows = self.residue.audit_by_correlation(correlation)
				self.assertEqual(
					[(row.actor, row.reason) for row in rows], [(principal.user, "role_missing")]
				)
		self.assertTrue(self.empty(ticket))

	def test_runtime_that_is_also_a_receptionist_is_refused(self) -> None:
		both = self.residue.user("both", [TRUSTED_ROLE, AI_RECEPTIONIST])
		session = self.new_session()
		ticket = self.escalate(session)
		self.assert_logged_in(both)
		response, _corr = self.raw_set(session, ticket, principal=both)
		self.assert_refused(response, "forbidden")
		self.assertTrue(self.empty(ticket))

	# --- values (refused by the field parser; reason asserted on the function) ------------------

	def test_name_shape_is_checked_on_the_function(self) -> None:
		parse = callback_details.name_field().parse
		self.assertEqual(parse("  Ayla   O'Neil-Diaz. "), "Ayla O'Neil-Diaz.")
		self.assertEqual(parse("Zoë Ångström"), "Zoë Ångström")  # letters and combining marks
		bad_names = ("", "   ", "A" * 81, "Ayla2", "ayla@example", "see https://x", "www.x", "ayla.com")
		for bad in bad_names:
			with self.subTest(name=bad), self.assertRaises(InvalidRequest) as e:
				parse(bad)
			self.assertEqual(e.exception.reason, "name_invalid")

	def test_number_shape_is_checked_on_the_function(self) -> None:
		parse = callback_details.number_field().parse
		self.assertEqual(parse("+1 (555) 010-0777"), "+15550100777")
		self.assertEqual(parse("5550100"), "5550100")  # 7 digits
		self.assertEqual(parse("555010007771234"), "555010007771234")  # 15 digits
		bad_numbers = (
			"",
			"555010",
			"5550100777712345",
			"+1555ab10077",
			"+",
			"++15550100777",
			"1-800-CALL-NOW",
		)
		for bad in bad_numbers:
			with self.subTest(number=bad), self.assertRaises(InvalidRequest) as e:
				parse(bad)
			self.assertEqual(e.exception.reason, "number_invalid")

	def test_values_in_the_url_are_refused_and_nothing_is_saved(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		for query in ({"name": CANARY_NAME}, {"number": CANARY_NUMBER}):
			with self.subTest(query=list(query)):
				headers = {
					**self.runtime.auth,
					**session,
					**self.residue.correlation("url"),
					"Idempotency-Key": unique("u"),
				}
				response = http(
					"POST",
					f"{PATH}{SET_DETAILS}",
					headers=headers,
					json_body={"ticket_id": ticket, "name": CANARY_NAME, "number": CANARY_NUMBER},
					query=query,
				)
				self.assert_refused(response, "invalid_request", status=400)
		self.assertTrue(self.empty(ticket))

	def test_name_rules_are_table_driven(self) -> None:
		cases = (
			("Ayla O'Neil-Diaz", "Ayla O'Neil-Diaz"),
			("Ayla O\u2019Neil", "Ayla O'Neil"),  # curly apostrophe folded to straight
			("J.Smith", "J.Smith"),
			("St.John", "St.John"),
			("Zoë Ångström", "Zoë Ångström"),
			("J. R. R. Tolkien", "J. R. R. Tolkien"),
			("Ayla2", None),
			("", None),
			("   ", None),
			("...", None),  # no letter
			("A" * 81, None),
			("ayla@example.com", None),
			("ayla@example", None),
			("www.example", None),
			("see https://example", None),
			("Ayla.com", None),
			("Ayla.net", None),
			("Ayla.org", None),
			("Ayla.io", None),
			("Ayla.app", "Ayla.app"),  # accepted on purpose: only the known endings above are refused
		)
		for raw, expected in cases:
			with self.subTest(raw=raw):
				self.assertEqual(callback_details.clean_name(raw), expected)

	def test_invalid_values_are_refused_over_http_by_code(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		response = self.set_details(session, ticket, name="Ayla2")
		self.assert_refused(response, "invalid_request", status=400)
		response = self.set_details(session, ticket, number="555")
		self.assert_refused(response, "invalid_request", status=400)
		self.assertTrue(self.empty(ticket))

	# --- the save ------------------------------------------------------------------------------------

	def test_saves_normalised_values_in_three_fields_and_only_booleans_elsewhere(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		response = self.set_details(session, ticket)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.message["status"], "committed")
		self.assertEqual(response.message["data"], {"ticket_id": ticket, "saved": True})
		row = self.row(ticket)
		self.assertEqual(row[NAME], CANARY_NAME)
		self.assertEqual(row[NUMBER], CANARY_NUMBER_STORED)
		self.assertIsNotNone(row[SAVED_AT])
		self.assertEqual(
			(row.ai_callback, row.ai_handoff_type, row.ai_handoff_status), (1, "callback", "requested")
		)

	def test_save_writes_no_version_row(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		versions = frappe.db.count("Version", {"ref_doctype": TICKET, "docname": ticket})
		self.assertEqual(self.set_details(session, ticket).status, 200)
		frappe.db.rollback()  # fresh snapshot: the save committed in another connection
		self.assertEqual(frappe.db.count("Version", {"ref_doctype": TICKET, "docname": ticket}), versions)

	def test_journal_carries_hmac_digests_not_the_raw_values(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		response = self.set_details(session, ticket, key=unique("g1-hmac"))
		self.assertEqual(response.status, 200, response.body)
		op = frappe.get_all(
			"AI Operation",
			filters={"kind": callback_details.KIND, "target_name": ticket, "status": "committed"},
			fields=["name", "request_fingerprint", "result_redacted"],
		)
		self.assertEqual(len(op), 1)
		target = (TICKET, ticket)
		# positive control: the stored fingerprint is the one the peppered digests give
		peppered = {
			"ticket_id": ticket,
			"name": callback_details.digest(NAME, CANARY_NAME),
			"number": callback_details.digest(NUMBER, CANARY_NUMBER_STORED),
		}
		self.assertEqual(
			op[0].request_fingerprint, journal.request_fingerprint(callback_details.KIND, target, peppered)
		)
		# the fingerprint an UNPEPPERED digest of the same values would give must differ from the stored one
		unpeppered = {
			"ticket_id": ticket,
			"name": hashlib.sha256(CANARY_NAME.encode()).hexdigest(),
			"number": hashlib.sha256(CANARY_NUMBER_STORED.encode()).hexdigest(),
		}
		self.assertNotEqual(
			op[0].request_fingerprint, journal.request_fingerprint(callback_details.KIND, target, unpeppered)
		)
		self.assertEqual(json.loads(op[0].result_redacted), {"ticket_id": ticket, "saved": True})

	def test_same_key_and_same_values_replay_one_save(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		key = unique("g1-replay")
		first = self.set_details(session, ticket, key=key)
		second = self.set_details(session, ticket, key=key)
		self.assertEqual((first.status, second.status), (200, 200))
		frappe.db.rollback()  # fresh snapshot: both requests committed in other connections
		self.assertEqual(
			frappe.db.count("AI Operation", {"kind": callback_details.KIND, "target_name": ticket}), 1
		)

	def test_same_key_other_values_is_a_conflict(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		key = unique("g1-conflict")
		self.assertEqual(self.set_details(session, ticket, key=key).status, 200)
		response = self.set_details(session, ticket, name="Other Person", key=key)
		self.assert_refused(response, "idempotency_conflict", status=409)

	def test_one_save_per_ticket_ever_refuses_another_key_with_the_same_values(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		self.assertEqual(self.set_details(session, ticket).status, 200)
		for name, number in ((CANARY_NAME, CANARY_NUMBER), ("Other Person", "+15550100888")):
			response, correlation = self.raw_set(session, ticket, name=name, number=number)
			self.assert_refused(response, "policy_refused")
			self.assertIn("callback_details_already_saved", self.refusals_for(correlation))
		self.assertEqual(self.row(ticket)[NAME], CANARY_NAME)

	def test_refusals_leave_no_details_and_name_their_reason(self) -> None:
		session = self.new_session()
		message_ticket = self.escalate(session, request_type="message")
		response, correlation = self.raw_set(session, message_ticket)
		self.assert_refused(response, "policy_refused")
		self.assertIn("not_requested_callback", self.refusals_for(correlation))
		self.assertTrue(self.empty(message_ticket))

	def test_a_session_verified_at_any_time_is_refused(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		session_name = session[HEADER].split(".", 1)[0]
		frappe.db.set_value("AI Session", session_name, "verified_at", now_datetime(), update_modified=False)
		frappe.db.commit()
		self.assertTrue(ticket_api._ever_verified(session_name))
		response, correlation = self.raw_set(session, ticket)
		self.assert_refused(response, "policy_refused")
		self.assertIn("session_verified", self.refusals_for(correlation))
		self.assertTrue(self.empty(ticket))

	def test_a_ticket_of_another_session_is_out_of_scope(self) -> None:
		owner = self.new_session()
		other = self.new_session()
		ticket = self.escalate(owner)
		response, correlation = self.raw_set(other, ticket)
		self.assert_refused(response, "policy_refused")
		self.assertIn("ticket_out_of_scope", self.refusals_for(correlation))
		self.assertTrue(self.empty(ticket))

	def test_a_resolved_callback_is_refused(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		frappe.db.set_value(TICKET, ticket, "status", resolved_status(), update_modified=False)
		frappe.db.commit()
		response, correlation = self.raw_set(session, ticket)
		self.assert_refused(response, "policy_refused")
		self.assertIn("ticket_not_open", self.refusals_for(correlation))

	def test_a_failed_write_leaves_nothing_and_promises_nothing(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		with patch.object(ticket_api, "now_datetime", side_effect=RuntimeError("boom")):
			response = self.set_details(session, ticket)
		self.assertEqual(response.status, 500, response.body)
		self.assertTrue(self.empty(ticket))
		committed = {"kind": callback_details.KIND, "target_name": ticket, "status": "committed"}
		frappe.db.rollback()  # fresh snapshot: the failed request ran in another connection
		self.assertEqual(frappe.db.count("AI Operation", committed), 0)

	def test_no_contact_lead_customer_or_comment_is_created_or_read_by_the_save(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		# Rows that name a ticket are counted for this ticket only, so another job cannot turn the test red.
		# The four party doctypes carry no ticket: counted site-wide; CI starts no worker or scheduler.
		counted: dict[str, dict[str, str]] = {
			"Contact": {},
			"Lead": {},
			"Customer": {},
			"HD Customer": {},
			"Comment": {"reference_doctype": TICKET, "reference_name": ticket},
			"Version": {"ref_doctype": TICKET, "docname": ticket},
			"ToDo": {"reference_type": TICKET, "reference_name": ticket},
		}
		before = {dt: frappe.db.count(dt, filters) for dt, filters in counted.items()}
		self.assertEqual(self.set_details(session, ticket).status, 200)
		frappe.db.rollback()  # fresh snapshot: the save committed in another connection
		self.assertEqual({dt: frappe.db.count(dt, filters) for dt, filters in counted.items()}, before)

	# --- retention -------------------------------------------------------------------------------------

	def _saved(self, ticket: str, *, days_ago: int, resolved_days_ago: int | None = None) -> None:
		now = now_datetime()
		frappe.db.set_value(
			TICKET,
			ticket,
			{NAME: CANARY_NAME, NUMBER: CANARY_NUMBER_STORED, SAVED_AT: add_days(now, -days_ago)},
			update_modified=False,
		)
		if resolved_days_ago is not None:
			frappe.db.set_value(
				TICKET,
				ticket,
				{"status": resolved_status(), "resolution_date": add_days(now, -resolved_days_ago)},
				update_modified=False,
			)
		frappe.db.commit()

	def test_saved_thirty_days_ago_is_emptied_and_twenty_nine_is_kept(self) -> None:
		session = self.new_session()
		old, fresh = self.escalate(session), self.escalate(session)
		self._saved(old, days_ago=31)
		self._saved(fresh, days_ago=29)
		versions = frappe.db.count("Version", {"ref_doctype": TICKET, "docname": ["in", [old, fresh]]})
		self.assertGreaterEqual(callback_details.purge(), 1)
		frappe.db.commit()  # purge commits per ticket; the commit here only makes the test read its own writes
		self.assertTrue(self.empty(old))
		self.assertFalse(self.empty(fresh))
		self.assertEqual(
			frappe.db.count("Version", {"ref_doctype": TICKET, "docname": ["in", [old, fresh]]}), versions
		)

	def test_resolved_seven_days_ago_is_emptied_and_six_is_kept(self) -> None:
		session = self.new_session()
		done, recent = self.escalate(session), self.escalate(session)
		self._saved(done, days_ago=2, resolved_days_ago=8)
		self._saved(recent, days_ago=2, resolved_days_ago=6)
		callback_details.purge()
		frappe.db.commit()
		self.assertTrue(self.empty(done))
		self.assertFalse(self.empty(recent))

	def test_a_locked_ticket_is_skipped_alone_and_caught_by_the_next_run(self) -> None:
		session = self.new_session()
		locked, free = self.escalate(session), self.escalate(session)
		self._saved(locked, days_ago=31)
		self._saved(free, days_ago=31)
		real = callback_details._expired_names

		def refuse_one(now, name=None, lock=False):
			if name == locked and lock:
				raise frappe.QueryTimeoutError("row is locked")  # a lock that could not be taken at once
			return real(now, name=name, lock=lock)

		with patch.object(callback_details, "_expired_names", side_effect=refuse_one):
			cleared = callback_details.purge()
		self.assertTrue(self.empty(free))
		self.assertFalse(self.empty(locked))
		self.assertGreaterEqual(cleared, 1)  # the locked one is not counted
		self.assertGreaterEqual(callback_details.purge(), 1)  # the next run clears it
		self.assertTrue(self.empty(locked))

	def _fail_lock_checks(self, failing, error=None):
		"""Patches the locking re-check: a name in ``failing`` (every name when None) raises ``error``."""
		real = callback_details._expired_names

		def fail(now, name=None, lock=False):
			if lock and (failing is None or name in failing):
				raise error or RuntimeError("boom")
			return real(now, name=name, lock=lock)

		return patch.object(callback_details, "_expired_names", side_effect=fail)

	def test_one_failure_of_three_is_logged_at_error_and_two_are_erased(self) -> None:
		session = self.new_session()
		tickets = [self.escalate(session) for _ in range(3)]
		for name in tickets:
			self._saved(name, days_ago=31)
		logger = MagicMock()
		with patch.object(callback_details, "_purge_logger", return_value=logger):
			with self._fail_lock_checks({tickets[1]}, ValueError("not a lock")):
				cleared = callback_details.purge()  # no raise: the others were erased
		frappe.db.commit()
		self.assertGreaterEqual(cleared, 2)
		self.assertTrue(self.empty(tickets[0]))
		self.assertFalse(self.empty(tickets[1]))
		self.assertTrue(self.empty(tickets[2]))
		logger.error.assert_called_once()
		payload = logger.error.call_args.args[0]
		self.assertEqual(payload["event"], "callback_details_purge_failed")
		self.assertEqual(payload["error"], "ValueError")
		self.assertEqual(payload["failed"], 1)
		self.assertGreaterEqual(payload["cleared"], 2)
		text = repr(payload)
		for name in tickets:
			self.assertNotIn(name, text)
		canary_free(text, "the ERROR log line")

	def test_all_failures_raise_and_erase_nothing_and_store_no_value_or_ticket(self) -> None:
		session = self.new_session()
		tickets = [self.escalate(session) for _ in range(2)]
		for name in tickets:
			self._saved(name, days_ago=31)
		failure: Exception | None = None
		stored = ""
		with self._fail_lock_checks(None, ValueError("ticket text must not leak")):
			with patch.dict(frappe.local.conf, {"developer_mode": 0}):
				try:
					callback_details.purge()
				except callback_details.PurgeFailed as exc:
					failure = exc
					# what the scheduler stores for a failed job (scheduled_job_type.py log_status)
					stored = frappe.get_traceback(with_context=True)
		frappe.db.commit()
		self.assertIsNotNone(failure, "purge did not raise PurgeFailed")
		for name in tickets:
			self.assertFalse(self.empty(name))  # nothing was erased
		self.assertIsNone(failure.__cause__)
		self.assertTrue(failure.__suppress_context__)
		self.assertIn("PurgeFailed", stored)  # positive control: the traceback was captured
		self.assertNotIn("ticket text must not leak", stored)
		for name in tickets:
			self.assertNotIn(name, stored)
		canary_free(stored, "the stored traceback")
		canary_free(str(failure), "the exception message")

	def test_only_locks_and_deadlocks_write_one_error_line_and_do_not_raise(self) -> None:
		session = self.new_session()
		tickets = [self.escalate(session) for _ in range(2)]
		for name in tickets:
			self._saved(name, days_ago=31)
		real = callback_details._expired_names

		def blocked(now, name=None, lock=False):
			if lock and name == tickets[0]:
				raise frappe.QueryTimeoutError("locked")
			if lock:
				raise frappe.QueryDeadlockError("(1213, 'Deadlock found when trying to get lock')")
			return real(now, name=name, lock=lock)

		logger = MagicMock()
		with patch.object(callback_details, "_purge_logger", return_value=logger):
			with patch.object(callback_details, "_expired_names", side_effect=blocked):
				self.assertEqual(callback_details.purge(), 0)  # no raise
		logger.error.assert_called_once()
		payload = logger.error.call_args.args[0]
		self.assertEqual(set(payload), {"event", "due", "cleared", "locked"})  # counts only
		self.assertEqual((payload["event"], payload["cleared"]), ("callback_details_purge_blocked", 0))
		self.assertEqual(payload["due"], payload["locked"])
		self.assertGreaterEqual(payload["locked"], 2)
		self.assertEqual(logger.warning.call_count, payload["locked"])
		canary_free(repr(payload), "the ERROR log line")
		for name in tickets:
			self.assertNotIn(name, repr(payload))
			self.assertFalse(self.empty(name))

	def test_a_deadlock_on_the_second_ticket_does_not_stop_the_run(self) -> None:
		"""MariaDB 1213 or 1020 surfaces as QueryDeadlockError and rolls back that ticket's transaction. The
		run goes on: the first and third tickets are cleared, the second is caught by the next run."""
		session = self.new_session()
		first, second, third = (self.escalate(session) for _ in range(3))
		for name in (first, second, third):
			self._saved(name, days_ago=31)
		real = callback_details._expired_names
		locks: list[str] = []

		def deadlock_on_second(now, name=None, lock=False):
			if lock and name is not None:
				locks.append(name)
				if len(locks) == 2:
					raise frappe.QueryDeadlockError("(1213, 'Deadlock found when trying to get lock')")
			return real(now, name=name, lock=lock)

		logger = MagicMock()
		with patch.object(callback_details, "_purge_logger", return_value=logger):
			with patch.object(callback_details, "_expired_names", side_effect=deadlock_on_second):
				cleared_by_run = callback_details.purge()
		self.assertEqual(len(locks), 3)  # every due ticket was tried
		self.assertTrue(self.empty(first))
		self.assertFalse(self.empty(second))
		self.assertTrue(self.empty(third))
		self.assertEqual(cleared_by_run, 2)
		logger.error.assert_not_called()  # tickets were erased: a WARNING only
		logger.warning.assert_called_once()
		self.assertEqual(self._purge_rows(), 2)
		self.assertGreaterEqual(callback_details.purge(), 1)  # the next run clears the rest
		self.assertTrue(self.empty(second))

	def _purge_rows(self) -> int:
		"""The purge audit rows of this test (they carry no ticket name). Read after a purge in this
		connection."""
		return frappe.db.count(
			"AI Action Log",
			{"action": callback_details.PURGE_ACTION, "creation": [">=", self.started_at]},
		)

	def test_a_deadlock_after_the_erasure_rolls_back_the_value_and_its_audit_row_together(self) -> None:
		session = self.new_session()
		first, second, third = (self.escalate(session) for _ in range(3))
		for name in (first, second, third):
			self._saved(name, days_ago=31)
		real = boundary.log_action
		writes: list[str] = []

		def deadlock_on_second_row(**kwargs):
			writes.append(kwargs["action"])
			if len(writes) == 2:  # the second ticket's fields are already emptied in this transaction
				raise frappe.QueryDeadlockError("(1213, 'Deadlock found when trying to get lock')")
			return real(**kwargs)

		with patch.object(boundary, "log_action", side_effect=deadlock_on_second_row):
			self.assertEqual(callback_details.purge(), 2)
		self.assertTrue(self.empty(first))
		self.assertFalse(self.empty(second))  # its erasure was rolled back with its row
		self.assertTrue(self.empty(third))
		self.assertEqual(self._purge_rows(), 2)

	def test_a_ticket_reopened_after_the_listing_is_kept(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		self._saved(ticket, days_ago=2, resolved_days_ago=8)  # expired by the resolution rule only
		now = now_datetime()
		listing = callback_details._expired_names(now)
		self.assertIn(ticket, listing)
		frappe.db.set_value(TICKET, ticket, "status", "Open", update_modified=False)  # reopened in between
		frappe.db.commit()
		real = callback_details._expired_names

		def stale_listing(when, name=None, lock=False):
			return listing if name is None else real(when, name=name, lock=lock)

		with patch.object(callback_details, "_expired_names", side_effect=stale_listing):
			callback_details.purge()
		self.assertFalse(self.empty(ticket))  # the locking re-check found it no longer expired: kept

	def test_resolved_without_resolution_date_uses_modified(self) -> None:
		session = self.new_session()
		old, recent = self.escalate(session), self.escalate(session)
		now = now_datetime()
		for name, days in ((old, 8), (recent, 6)):
			frappe.db.set_value(
				TICKET,
				name,
				{
					NAME: CANARY_NAME,
					NUMBER: CANARY_NUMBER_STORED,
					SAVED_AT: add_days(now, -2),
					"status": resolved_status(),
					"resolution_date": None,
				},
				update_modified=False,
			)
			frappe.db.set_value(TICKET, name, "modified", add_days(now, -days), update_modified=False)
		frappe.db.commit()
		callback_details.purge()
		frappe.db.commit()
		self.assertTrue(self.empty(old))
		self.assertFalse(self.empty(recent))

	def test_a_callback_from_reset_after_recovery_is_accepted(self) -> None:
		"""A failed live handoff is reset by handoff.reset_after_recovery to a requested callback; that is a callback
		the details may be saved on."""
		from ai_call_center.tests.kb_tkt2_support import tool as raw_tool

		session = self.new_session()
		response = raw_tool(
			self.ai,
			"escalate",
			{"request_type": "warm_transfer", "summary": unique("wt")},
			session=session,
		)
		self.assertEqual(response.status, 200, response.body)
		ticket = str(response.message["data"]["ticket_id"])
		n = int(response.message["data"]["n"])
		self.tickets.tickets.add(ticket)
		reset = http(
			"POST",
			"/api/method/ai_call_center.api.handoff.reset_after_recovery",
			headers={
				**self.runtime.auth,
				**session,
				**self.residue.correlation("reset"),
				"Idempotency-Key": unique("r"),
			},
			json_body={"ticket_id": ticket, "n": n, "reason": "unanswered"},
		)
		self.assertEqual(reset.status, 200, reset.body)
		self.assertTrue(reset.message["data"]["changed"], reset.body)
		row = self.row(ticket)
		self.assertEqual(
			(row.ai_handoff_type, row.ai_handoff_status, row.ai_callback), ("callback", "requested", 1)
		)
		self.assertEqual(self.set_details(session, ticket).status, 200)

	def test_staff_save_resolve_and_assign_keep_the_values(self) -> None:
		from frappe.utils import nowdate

		ticket = self.saved_by_runtime(label="staffkeep")
		manager = self.staff_with_agent("System Manager")
		agent = self.staff_with_agent("Agent")
		frappe.set_user(manager.user)
		try:
			doc = frappe.get_doc(TICKET, ticket)
			doc.subject = "Renamed by staff"
			doc.save()
			doc = frappe.get_doc(TICKET, ticket)
			doc.status = resolved_status()
			doc.save()
			frappe.get_doc(
				{
					"doctype": "ToDo",
					"allocated_to": agent.user,
					"assigned_by": manager.user,
					"reference_type": TICKET,
					"reference_name": ticket,
					"description": "Call back",
					"status": "Open",
					"priority": "Medium",
					"date": nowdate(),
				}
			).insert()
		finally:
			frappe.set_user("Administrator")
		frappe.db.commit()
		# every new row: Frappe's assignment and notification mails carry no ticket reference
		self.assertEqual(
			frappe.db.count("Email Queue", {"creation": [">=", self.started_at]}), 0
		)  # no outbound
		row = self.row(ticket)
		self.assertEqual((row[NAME], row[NUMBER]), (CANARY_NAME, CANARY_NUMBER_STORED))
		self.assertIsNotNone(row[SAVED_AT])
		self.assertEqual(frappe.db.get_value(TICKET, ticket, "subject"), "Renamed by staff")

	def test_two_saves_racing_for_one_ticket_save_exactly_once(self) -> None:
		"""The first save is held at its claim (journal checkpoint 'claimed', after the AI Session row lock). The second
		save of the same session starts and waits on that lock until the first commits; then it is refused."""
		import threading

		session = self.new_session()
		ticket = self.escalate(session)
		gate, held = threading.Event(), threading.Event()

		def checkpoint(name: str) -> None:
			if name == "claimed" and threading.current_thread().name == "g1-first":
				held.set()
				gate.wait(timeout=120)

		results: dict[str, Any] = {}

		def first_worker(thread: threading.Thread) -> None:
			thread.name = "g1-first"

		def run_first() -> None:
			results["first"] = self.set_details(session, ticket, key=unique("g1-a"), on_worker=first_worker)

		def run_second() -> None:
			results["second"] = self.set_details(session, ticket, key=unique("g1-b"))

		with patch.object(journal, "_checkpoint", side_effect=checkpoint):
			runner = threading.Thread(target=run_first)
			runner.start()
			self.assertTrue(held.wait(timeout=120))
			second = threading.Thread(target=run_second)
			second.start()
			wait_for_lock_waiter("%tabAI Session%FOR UPDATE%")  # the second save now really blocks
			gate.set()
			runner.join(timeout=240)
			second.join(timeout=240)
		self.assertEqual(results["first"].status, 200, results["first"].body)
		self.assertEqual(results["second"].status, 403, results["second"].body)
		self.assertEqual(results["second"].message.get("code"), "policy_refused")
		frappe.db.rollback()
		committed = frappe.db.count(
			"AI Operation", {"kind": callback_details.KIND, "target_name": ticket, "status": "committed"}
		)
		self.assertEqual(committed, 1)
		self.assertEqual(self.row(ticket)[NAME], CANARY_NAME)

	def _save_while_the_ticket_changes(self, session, ticket, *, key: str, setting: str, change: dict):
		"""Sends the save while THIS connection holds the ticket row (``change`` written, not committed),
		commits once the request waits for that row, and returns ``(response, settings)``. ``settings`` is
		``innodb_snapshot_isolation`` as read on the web worker's own connection. The variable is set on that
		one new connection before its first statement; the connection is closed with the request."""
		import threading
		import time

		database = type(frappe.local.db)  # the class itself: ``frappe.db`` is a proxy
		connect = database.get_connection
		settings: list[int] = []
		worker_ids: list[int] = []  # the web worker's own connection id (P-320)
		results: dict[str, Any] = {}
		worker_name = "g1-lock-waiter"

		def connect_with_setting(db):
			connection = connect(db)
			if threading.current_thread().name == worker_name:
				cursor = connection.cursor()
				cursor.execute(f"SET SESSION innodb_snapshot_isolation = {setting}")
				cursor.execute("SELECT CONNECTION_ID()")
				worker_ids.append(int(cursor.fetchone()[0]))
				cursor.close()
			return connection

		def checkpoint(name: str) -> None:
			if name == "claimed" and threading.current_thread().name == worker_name:
				settings.append(int(frappe.db.sql("SELECT @@session.innodb_snapshot_isolation")[0][0]))

		def name_worker(thread: threading.Thread) -> None:
			thread.name = worker_name

		def run() -> None:
			try:
				results["response"] = self.set_details(session, ticket, key=key, on_worker=name_worker)
			except BaseException as exc:  # surfaced in the test thread
				results["error"] = exc

		runner = threading.Thread(target=run)
		waiting = False
		frappe.db.rollback()
		with patch.object(database, "get_connection", connect_with_setting):
			with patch.object(journal, "_checkpoint", side_effect=checkpoint):
				try:
					frappe.db.set_value(TICKET, ticket, change, update_modified=False)  # holds the row lock
					runner.start()
					deadline = time.monotonic() + 30
					while not waiting and runner.is_alive() and time.monotonic() < deadline:
						# no rollback here: it would release the row lock
						# P-320: only the worker's own connection counts, not any other FOR UPDATE on the table
						waiting = bool(worker_ids) and bool(
							frappe.db.sql(
								"""SELECT COUNT(*) FROM information_schema.PROCESSLIST
								WHERE ID = %s AND INFO LIKE %s""",
								(worker_ids[-1], "%tabHD Ticket%FOR UPDATE%"),
							)[0][0]
						)
						time.sleep(0.1)
					frappe.db.commit()
				finally:
					frappe.db.rollback()  # releases the lock if anything above failed
					if runner.ident is not None:
						runner.join(timeout=240)
		self.assertNotIn("error", results)
		self.assertTrue(waiting, "the request never waited for the ticket row lock")
		return results["response"], settings

	def test_a_change_during_the_lock_wait_is_seen_with_snapshot_isolation_off_and_on(self) -> None:
		"""Staff resolve the ticket, or another save lands on it, while the runtime waits for the row lock.
		Nothing is saved over it. OFF: the locking read sees the current row. ON: that, or a retryable 409
		(MariaDB 1020)."""
		for setting, value in (("OFF", 0), ("ON", 1)):
			for label, reason in (
				("resolved", "ticket_not_open"),
				("saved", "callback_details_already_saved"),
			):
				with self.subTest(setting=setting, change=label):
					session = self.new_session()
					ticket = self.escalate(session)
					change = (
						{"status": resolved_status()} if label == "resolved" else {SAVED_AT: now_datetime()}
					)
					key = unique("g1-lock")
					response, settings = self._save_while_the_ticket_changes(
						session, ticket, key=key, setting=setting, change=change
					)
					self.assertEqual(
						settings, [value]
					)  # the setting applied to the connection that ran the method
					allowed = [(403, "policy_refused")]
					if setting == "ON":
						allowed.append((409, "operation_in_progress"))
					self.assertIn((response.status, response.message.get("code")), allowed, response.body)
					if response.status == 403:
						self.assertIn(reason, self.refusals_for(response.message["correlation_id"]))
					row = self.row(ticket)
					self.assertFalse(row[NAME] or row[NUMBER])
					retry = self.set_details(session, ticket, key=key)  # the same key
					self.assert_refused(retry, "policy_refused")
					self.assertIn(reason, self.refusals_for(retry.message["correlation_id"]))
					row = self.row(ticket)
					self.assertFalse(row[NAME] or row[NUMBER])
					committed = {"kind": callback_details.KIND, "target_name": ticket, "status": "committed"}
					self.assertEqual(frappe.db.count("AI Operation", committed), 0)

	def test_missed_runs_are_caught_by_the_next_run(self) -> None:
		session = self.new_session()
		missed = self.escalate(session)
		self._saved(missed, days_ago=45)
		self.assertGreaterEqual(callback_details.purge(), 1)
		frappe.db.commit()
		self.assertTrue(self.empty(missed))

	def test_each_cleared_ticket_writes_its_count_only_audit_row_in_the_same_commit(self) -> None:
		session = self.new_session()
		first, second = self.escalate(session), self.escalate(session)
		self._saved(first, days_ago=31)
		self._saved(second, days_ago=31)
		count = callback_details.purge()
		frappe.db.commit()
		self.assertGreaterEqual(count, 2)
		rows = frappe.get_all(
			"AI Action Log",
			filters={"action": callback_details.PURGE_ACTION, "creation": [">=", self.started_at]},
			fields=["details", "target_name", "target_doctype"],
			order_by="creation asc",
		)
		self.assertEqual(len(rows), count)  # one row per ticket cleared, no more
		for row in rows:
			self.assertEqual(json.loads(row.details), {"tickets_cleared": 1})  # counts only
			self.assertIsNone(row.target_name)  # no ticket name
			self.assertIsNone(row.target_doctype)
		self.assertTrue(self.empty(first))
		self.assertTrue(self.empty(second))

	def test_run_with_nothing_to_clear_writes_no_row(self) -> None:
		with patch.object(callback_details, "_expired_names", return_value=[]):
			before = frappe.db.count("AI Action Log", {"action": callback_details.PURGE_ACTION})
			self.assertEqual(callback_details.purge(), 0)
			after = frappe.db.count("AI Action Log", {"action": callback_details.PURGE_ACTION})
			self.assertEqual(after, before)

	def test_purge_writes_no_version_row(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		self._saved(ticket, days_ago=31)
		before = frappe.db.count("Version", {"ref_doctype": TICKET, "docname": ticket})
		callback_details.purge()
		self.assertEqual(frappe.db.count("Version", {"ref_doctype": TICKET, "docname": ticket}), before)
		self.assertTrue(self.empty(ticket))  # positive control: the purge did write this ticket

	def test_reopened_ticket_does_not_get_its_details_back(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		self.assertEqual(self.set_details(session, ticket).status, 200)
		self._saved(ticket, days_ago=31)
		callback_details.purge()
		frappe.db.commit()
		self.assertTrue(self.empty(ticket))
		frappe.db.set_value(TICKET, ticket, "status", "Open", update_modified=False)
		frappe.db.commit()
		response, correlation = self.raw_set(session, ticket)
		self.assert_refused(response, "policy_refused")
		self.assertIn("callback_details_already_saved", self.refusals_for(correlation))
		self.assertTrue(self.empty(ticket))

	# --- deletion and split (values saved) -----------------------------------------------------------

	def test_helpdesk_delete_keeps_no_value_in_deleted_document(self) -> None:
		"""Helpdesk's own delete_ticket (pinned v16.3.0: Administrator only, force=True, ignore_permissions) is the
		route that works. Frappe writes the Deleted Document copy from the same object after on_trash."""
		# helpdesk/api/ticket.py:83 at the pinned v16.3.0 commit
		from helpdesk.api.ticket import delete_ticket

		since = self.started_at
		ticket = self.saved_by_runtime(label="delete")
		frappe.set_user("Administrator")
		delete_ticket(ticket)  # no error
		frappe.db.commit()
		self.assertFalse(frappe.db.exists(TICKET, ticket))
		deleted = frappe.get_all(
			"Deleted Document",
			filters={"deleted_doctype": TICKET, "deleted_name": ticket},
			fields=["data"],
		)
		self.assertEqual(len(deleted), 1)
		self.assertNotIn(CANARY_NAME, deleted[0].data)
		self.assertNotIn(CANARY_NUMBER_STORED, deleted[0].data)
		self.assertNotIn("15550100777", deleted[0].data)
		self.assert_no_canary_since(since)

	def test_a_refused_native_delete_keeps_the_stored_values(self) -> None:
		"""Frappe's own delete without force raises LinkExistsError after on_trash, because AI Operation.target_name
		links to the ticket (existing behaviour). on_trash empties the object only: the database row keeps the values,
		and other staff cannot delete such a ticket, as before."""
		ticket = self.saved_by_runtime(label="refused")
		agent = self.staff_with_agent("System Manager")
		frappe.set_user(agent.user)
		try:
			with self.assertRaises(frappe.LinkExistsError):
				frappe.delete_doc(TICKET, ticket)
		finally:
			frappe.set_user("Administrator")
		# read BEFORE any rollback: this transaction sees its own writes, and a rollback would hide one
		row = frappe.db.get_value(TICKET, ticket, [NAME, NUMBER], as_dict=True)
		frappe.db.rollback()
		self.assertEqual(row[NAME], CANARY_NAME)
		self.assertEqual(row[NUMBER], CANARY_NUMBER_STORED)

	def test_split_copy_carries_no_value(self) -> None:
		from helpdesk.helpdesk.doctype.hd_ticket.api import duplicate_ticket

		ticket = self.saved_by_runtime(label="split")
		agent = self.staff_with_agent("System Manager")
		frappe.set_user(agent.user)
		try:
			# Helpdesk copies the document and inserts it; the AI fields the copy carries refuse the insert.
			with self.assertRaises(boundary.ProtectedRecordError):
				duplicate_ticket(frappe.get_doc(TICKET, ticket), "Split copy")
		finally:
			frappe.set_user("Administrator")
		# read BEFORE the rollback: this transaction would see a copy it had written
		copies = frappe.get_all(TICKET, filters={"ticket_split_from": ticket}, fields=["name"])
		frappe.db.rollback()
		self.assertEqual(copies, [])  # the refused insert left no copy at all
		self.assertEqual(self.row(ticket)[NAME], CANARY_NAME)

	def test_the_three_fields_alone_refuse_an_insert(self) -> None:
		"""Without any other AI field: a copy holding only the three values must still be refused."""
		doc = frappe.get_doc(
			{
				"doctype": TICKET,
				"subject": unique("split"),
				NAME: CANARY_NAME,
				NUMBER: CANARY_NUMBER_STORED,
				SAVED_AT: now_datetime(),
			}
		)
		with self.assertRaises(boundary.ProtectedRecordError):
			doc.insert(ignore_permissions=True)
		written = frappe.db.exists(TICKET, {"subject": doc.subject})  # BEFORE the rollback that would hide it
		frappe.db.rollback()
		self.assertFalse(written)

	def test_merging_a_ticket_with_details_carries_no_value_to_the_target(self) -> None:
		"""Helpdesk merge_ticket (hd_ticket/api.py:263, agent_only) copies comments, communications and attachments of
		the source to the target; it copies none of the callback fields."""
		from helpdesk.helpdesk.doctype.hd_ticket.api import merge_ticket

		source = self.saved_by_runtime(label="mergesrc")
		session = self.new_session()
		target = self.escalate(session)
		agent = self.staff_with_agent("System Manager")
		frappe.set_user(agent.user)
		try:
			merge_ticket(source, target)
		finally:
			frappe.set_user("Administrator")
		frappe.db.commit()
		# every new row: Frappe's assignment and notification mails carry no ticket reference
		self.assertEqual(
			frappe.db.count("Email Queue", {"creation": [">=", self.started_at]}), 0
		)  # no outbound
		row = self.row(target)
		self.assertTrue(self.empty(target))
		self.assertEqual(
			row.ai_callback, 1
		)  # the target keeps its own callback; only the values are not copied
		for doctype in ("Comment", "Communication"):
			rows = frappe.get_all(
				doctype,
				filters={"reference_doctype": TICKET, "reference_name": target},
				fields=["*"],
			)
			canary_free(json.dumps([{k: str(v) for k, v in r.items()} for r in rows], default=str), doctype)

	# --- canary and error log ---------------------------------------------------------------------------

	def test_canary_is_in_the_three_fields_and_nowhere_else(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		self.assertEqual(self.set_details(session, ticket, key=unique("g1-canary")).status, 200)
		# a read-back and a correction attempt, both refused or replayed: neither may echo the values
		self.set_details(session, ticket, name=CANARY_NAME, number=CANARY_NUMBER)
		self.set_details(session, ticket, name="Other Person", number="+15550100888")
		self.assertEqual(self.row(ticket)[NAME], CANARY_NAME)
		self.assert_no_canary_since(self.started_at)
		ticket_row = frappe.get_doc(TICKET, ticket)  # the three fields hold the canary, and only them
		self.assertEqual(ticket_row.get(NAME), CANARY_NAME)
		self.assertEqual(ticket_row.get(NUMBER), CANARY_NUMBER_STORED)
		self.assertIsNotNone(ticket_row.get(SAVED_AT))

	def test_refused_and_invalid_requests_leave_no_value_in_error_log(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		message_ticket = self.escalate(session, request_type="message")
		self.assertEqual(self.set_details(session, ticket, name="Ayla2", number=CANARY_NUMBER).status, 400)
		response, _corr = self.raw_set(session, message_ticket)
		self.assertEqual(response.status, 403)
		with patch.object(ticket_api, "now_datetime", side_effect=RuntimeError("boom")):
			failed = self.set_details(session, ticket)
		self.assertEqual(failed.status, 500, failed.body)
		correlation = failed.message["correlation_id"]
		rows = self.canary_rows_since("Error Log", self.started_at)  # fresh snapshot
		# positive control: the 500 wrote its diagnostic row (boundary._log_diagnostic: a direct insert,
		# committed inside after_request, so it is there when the response returns), and this search sees it
		self.assertTrue(any(correlation in str(row.error) for row in rows), (correlation, len(rows)))
		for row in rows:
			text = json.dumps({k: str(v) for k, v in row.items()}, default=str)
			for needle in (CANARY_NAME, "Quillfeather", "15550100777", "0100777"):
				self.assertNotIn(needle, text)


ACCESS_LOG = "Access Log"
FILTER_MARKER = "[removed: a filter on the callback name or number]"


class Unprintable:
	def __str__(self) -> str:
		raise RuntimeError(CANARY_NUMBER)


class TestAccessLogCallbackFilters(FrappeTestCase):
	"""L-68: Access Log keeps the filter of an export, past the retention job. A filter on the callback name or number
	is replaced by a marker before the row is inserted. In test mode ``make_access_log`` uses ``db_insert``, which runs
	no doc event, so these tests take the production path (``deferred_insert`` then ``save_to_db``) or ``insert``."""

	def setUp(self) -> None:
		frappe.set_user("Administrator")

	def exported(self, filters: Any) -> str | None:
		"""The stored ``filters`` of the row one export leaves in production."""
		marker = unique("l68")
		with patch.object(frappe, "in_test", False):
			make_access_log(doctype=TICKET, file_type="CSV", report_name=marker, filters=filters)
		save_to_db()
		rows = frappe.get_all(ACCESS_LOG, filters={"report_name": marker}, fields=["name", "filters"])
		self.assertEqual(len(rows), 1, "the audit row is kept")
		return rows[0].filters

	def inserted(self, filters: Any) -> str | None:
		doc = frappe.get_doc({"doctype": ACCESS_LOG, "user": "Administrator", "filters": filters})
		return doc.insert(ignore_permissions=True).filters

	def test_an_export_filtered_on_the_name_or_number_stores_the_marker_only(self) -> None:
		for filters in (
			json.dumps([[TICKET, NUMBER, "=", CANARY_NUMBER_STORED]]),
			[[TICKET, NAME, "like", f"%{CANARY_NAME}%"]],
			{NUMBER: CANARY_NUMBER_STORED, "status": "Open"},
			f"`tab{TICKET}`.`{NAME.upper()}` = '{CANARY_NAME}'",
		):
			with self.subTest(filters=type(filters).__name__):
				self.assertEqual(self.exported(filters), FILTER_MARKER)

	def test_a_list_or_dict_value_on_the_document_is_replaced_whole(self) -> None:
		self.assertEqual(self.inserted([[TICKET, NUMBER, "=", CANARY_NUMBER_STORED]]), FILTER_MARKER)
		self.assertEqual(self.inserted({NAME: CANARY_NAME}), FILTER_MARKER)

	def test_other_filters_are_kept(self) -> None:
		filters = json.dumps([[TICKET, "status", "=", "Open"]])
		self.assertEqual(self.exported(filters), filters)
		self.assertIsNone(self.exported(None))

	def test_a_text_that_cannot_be_checked_is_replaced_and_nothing_is_raised_or_logged(self) -> None:
		doc = frappe._dict(filters=Unprintable())
		with patch.object(frappe, "log_error") as log_error, patch.object(frappe, "logger") as logger:
			callback_details.mask_access_log(doc)
		self.assertEqual(doc.filters, FILTER_MARKER)
		log_error.assert_not_called()
		logger.assert_not_called()

	def old_row(self, filters: str) -> str:
		"""A row written before this change: ``db_insert`` runs no doc event."""
		doc = frappe.get_doc({"doctype": ACCESS_LOG, "user": "Administrator", "filters": filters})
		doc.set_new_name()
		doc.creation = doc.modified = add_days(now_datetime(), -3)
		doc.owner = doc.modified_by = "Administrator"
		doc.db_insert()
		return str(doc.name)

	def stored(self, name: str) -> Any:
		return frappe.db.get_value(ACCESS_LOG, name, ["filters", "modified"], as_dict=True)

	def run_patch(self) -> str:
		output = io.StringIO()
		with redirect_stdout(output):
			access_log_patch.execute()
		return output.getvalue().strip()

	def test_the_patch_masks_old_rows_keeps_modified_and_a_second_run_changes_nothing(self) -> None:
		by_name = self.old_row(f"{{'{NAME}': '{CANARY_NAME}'}}")
		by_number = self.old_row(json.dumps([[TICKET, NUMBER, "=", CANARY_NUMBER_STORED]]))
		other = self.old_row(json.dumps([[TICKET, "status", "=", "Open"]]))
		before = {name: self.stored(name) for name in (by_name, by_number, other)}
		total = frappe.db.count(ACCESS_LOG)

		output = self.run_patch()
		self.assertRegex(output, r"^callback filter mask: [0-9]+ Access Log row\(s\)$")
		self.assertGreaterEqual(int(output.split()[3]), 2)
		canary_free(output, "the patch output")
		for name in (by_name, by_number):
			self.assertEqual(self.stored(name).filters, FILTER_MARKER)
		self.assertEqual(self.stored(other), before[other])
		for name in (by_name, by_number):
			self.assertEqual(self.stored(name).modified, before[name].modified)
		self.assertEqual(frappe.db.count(ACCESS_LOG), total, "no row is removed")

		self.assertEqual(self.run_patch(), "callback filter mask: 0 Access Log row(s)")
