"""HANDOFF-01 proofs: the server side of the minimal browser human handoff (docs/12 §1.10).

A staff user asks for a short-lived single-use GRANT for one call (``handoff.request_grant``, their own
credential); the trusted runtime validates it (``handoff.validate``, non-consuming) and, once the human
is in the room, completes it (``handoff.complete``), the ONLY path that sets ``ai_handoff_status`` to
``transferred``. Committing tests over Frappe's real WSGI application (tests/support.py): real
``AI Session`` rows started by the trusted runtime, real ``ticket.escalate`` calls by the receptionist,
real Helpdesk agents. Everything a test commits is removed again by the residue helpers. Nothing in
``handoff`` or ``api.handoff`` is patched; clock moves are raw, committed UPDATEs after a rollback
(``innodb_snapshot_isolation``).
"""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime

from ai_call_center import boundary, handoff, sessions
from ai_call_center.api import handoff as handoff_api
from ai_call_center.boundary import AI_AUTOMATION, AI_RECEPTIONIST
from ai_call_center.tests.kb_tkt2_support import TicketResidue, email_queue_count
from ai_call_center.tests.kb_tkt2_support import tool as raw_tool
from ai_call_center.tests.support import (
	Principal,
	http,
	in_new_connection,
	operations_for,
	start_http,
	unique,
)
from ai_call_center.tests.test_book03_3_races import finish, wait_for_lock_waiter
from ai_call_center.tests.test_boundary import BoundaryTestCase

TRUSTED_ROLE = "AI Trusted Runtime"
TICKET = "HD Ticket"
GRANT = "AI Handoff Grant"
PATH = "/api/method/ai_call_center.api.handoff."
RUNTIME_PATH = "/api/method/ai_call_center.api."
LOG_CALL = "/api/method/ai_call_center.api.calls.log_call"
END = "/api/method/ai_call_center.api.session.end_session"
HEADER = sessions.SESSION_HEADER


def without_correlation(message: dict[str, Any]) -> dict[str, Any]:
	return {k: v for k, v in message.items() if k != "correlation_id"}


class HandoffTestCase(BoundaryTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.tickets = TicketResidue(self.residue)
		self.addCleanup(self.tickets.cleanup)  # runs before the Residue cleanup (LIFO)
		self.ai = self.residue.user("ai", [AI_RECEPTIONIST])
		self.runtime = self.residue.user("rt", [TRUSTED_ROLE])
		self.agent = self.tickets.agent("agent")
		self.emails_before = email_queue_count()

	def tearDown(self) -> None:
		self.assertEqual(email_queue_count(), self.emails_before, "a handoff path queued an email")
		super().tearDown()

	# --- fixtures -------------------------------------------------------------------------------

	def new_session(self) -> dict[str, str]:
		"""A real anonymous session started by the trusted runtime for the test receptionist."""
		frappe.set_user(self.runtime.user)  # the starting principal becomes the session owner
		try:
			_doc, credential = sessions.start_session(
				channel="simulated", external_session_ref=unique("ref"), service_user=self.ai.user
			)
			frappe.db.commit()
		finally:
			frappe.set_user("Administrator")
		return {HEADER: credential}

	@staticmethod
	def session_name(header: dict[str, str]) -> str:
		return header[HEADER].split(".", 1)[0]

	def escalate(self, session: dict[str, str], request_type: str = "warm_transfer") -> str:
		"""The receptionist escalates in ``session``: a new unlinked assistance ticket with a pending
		handoff (``requested`` for warm_transfer/callback, ``queued`` otherwise)."""
		response = raw_tool(
			self.ai,
			"escalate",
			{"request_type": request_type, "summary": unique("handoff")},
			session=session,
		)
		self.assertEqual(response.status, 200, response.body)
		data = response.message["data"]
		self.assertIn(data["handoff_status"], ("requested", "queued"))
		self.tickets.tickets.add(str(data["ticket_id"]))
		if request_type == "warm_transfer":
			# S1-9: a warm transfer is joinable only once the worker activates it (desk-methods.md §4); the
			# fixture plays the worker's T10 step for escalation 1 so the grant tests start from a live call.
			self.activate(session, str(data["ticket_id"]), int(data["n"]))
		return str(data["ticket_id"])

	def activate(self, session: dict[str, str], ticket: str, n: int) -> None:
		"""The trusted runtime's T10 activation of escalation ``n`` (calls.set_call_live, keyed)."""
		response = self.runtime_call(
			"calls.set_call_live",
			{"ticket_id": ticket, "live": True, "n": n, "epoch": 1},
			session=session,
			keyed=True,
		)
		self.assertEqual(response.status, 200, response.body)

	def escalation_of(self, ticket: str) -> dict[str, Any]:
		"""Test helper: the ``call_key`` and ``n`` the ticket's handoff names (the client sends these; the server never
		derives them)."""
		frappe.db.rollback()
		key = frappe.db.get_value(TICKET, ticket, "acc_handoff_key") or ""
		call_key, _, number = str(key).rpartition(":")
		# A ticket with no recorded escalation (e.g. a callback) still sends a well-formed escalation, so the
		# server reaches its own refusal instead of rejecting the request body.
		return {"call_key": call_key or "no-escalation", "n": int(number or 1)}

	def ticket_status(self, ticket: str) -> str | None:
		frappe.db.rollback()
		return frappe.db.get_value(TICKET, ticket, "ai_handoff_status")

	def grant_row(self, grant_id: str) -> Any:
		frappe.db.rollback()
		return frappe.get_doc(GRANT, grant_id)

	def staff(self, principal: Principal, body: dict[str, Any], *, label: str = "staff") -> Any:
		headers = {**principal.auth, **self.residue.correlation(label)}
		if "ticket_id" in body and "call_key" not in body:
			body = {**body, **self.escalation_of(str(body["ticket_id"]))}
		return http("POST", f"{PATH}request_grant", headers=headers, json_body=body)

	def request_grant(self, ticket: str, principal: Principal | None = None) -> dict[str, Any]:
		response = self.staff(principal or self.agent, {"ticket_id": ticket})
		self.assertEqual(response.status, 200, response.body)
		message = response.message
		self.assertEqual(message["status"], "ok", message)
		return message["data"]

	def runtime_call(
		self,
		method: str,
		body: dict[str, Any] | None,
		*,
		session: dict[str, str],
		principal: Principal | None = None,
		key: str | None = None,
		keyed: bool = False,
		http_method: str = "POST",
		label: str = "rt",
	) -> Any:
		headers = {**(principal or self.runtime).auth, **session, **self.residue.correlation(label)}
		path = RUNTIME_PATH if "." in method else PATH  # a dotted name is a method of another api module
		if keyed:
			headers["Idempotency-Key"] = key or unique("key")
		if http_method == "GET":
			return http("GET", f"{path}{method}", headers=headers, query=body)
		return http("POST", f"{path}{method}", headers=headers, json_body=body or {})

	def validate(self, token: str, session: dict[str, str], **kwargs: Any) -> Any:
		return self.runtime_call("validate", {"handoff_token": token}, session=session, **kwargs)

	def complete(
		self, token: str, participant: str, session: dict[str, str], key: str | None = None, **kwargs: Any
	) -> Any:
		return self.runtime_call(
			"complete",
			{"handoff_token": token, "participant_identity": participant},
			session=session,
			keyed=True,
			key=key,
			**kwargs,
		)

	def query_token_call(
		self, method: str, token: str, body: dict[str, Any], session: dict[str, str], *, keyed: bool = False
	) -> Any:
		"""A runtime POST that puts ``handoff_token`` in the URL query string (always refused)."""
		headers = {**self.runtime.auth, **session, **self.residue.correlation(f"q-{method}")}
		if keyed:
			headers["Idempotency-Key"] = unique("key")
		return http("POST", f"{PATH}{method}", headers=headers, json_body=body, query={"handoff_token": token})

	def committed(self, response: Any) -> dict[str, Any]:
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.message["status"], "committed", response.message)
		return response.message

	def refused(
		self, response: Any, status: int, code: str, reason: str, actor: str | None = None
	) -> dict[str, Any]:
		"""A boundary refusal: stable envelope and exactly one durable audit row with this reason."""
		message = self.assertError(response, status, code)
		rows = self.residue.audit_by_correlation(message["correlation_id"])
		self.assertEqual(len(rows), 1, rows)
		self.assertEqual(rows[0].reason, reason, rows[0])
		if actor:
			self.assertEqual(rows[0].actor, actor)
		return message

	def expire(self, grant_id: str) -> None:
		frappe.db.rollback()
		frappe.db.sql(
			"UPDATE `tabAI Handoff Grant` SET expires_at = %s WHERE name = %s",
			(add_to_date(now_datetime(), minutes=-1), grant_id),
		)
		frappe.db.commit()

	def end(self, session: dict[str, str]) -> None:
		response = http(
			"POST",
			END,
			headers={**self.runtime.auth, **session, **self.residue.correlation("end")},
			json_body={"outcome": "escalated"},
		)
		self.assertEqual(response.status, 200, response.body)


class TestHappyPath(HandoffTestCase):
	def test_grant_validate_complete_transfers_once(self) -> None:
		"""Owner decisions 2026-12-01: an authenticated, authorized human and a completed handoff set
		``transferred``; nothing before ``complete`` does; no new ticket status, no event, no assignment."""
		session = self.new_session()
		ticket = self.escalate(session)
		self.assertEqual(self.ticket_status(ticket), "requested")

		grant = self.request_grant(ticket)
		self.assertEqual(set(grant), {"grant_id", "ticket_id", "handoff_token", "expires_at"})
		token = grant["handoff_token"]
		self.assertEqual(grant["ticket_id"], ticket)
		self.assertEqual(self.ticket_status(ticket), "requested")  # a grant is not a handoff

		pending = self.runtime_call("list_pending", None, session=session, http_method="GET")
		self.assertEqual(pending.status, 200, pending.body)
		items = pending.message["data"]["items"]
		self.assertEqual(
			[(i["grant_id"], i["ticket_id"], i["staff_user"]) for i in items],
			[(grant["grant_id"], ticket, self.agent.user)],
		)
		self.assertNotIn(token, json.dumps(pending.body))  # the list never carries the secret

		validated = self.validate(token, session)
		self.assertEqual(validated.status, 200, validated.body)
		data = validated.message["data"]
		self.assertEqual(
			(data["grant_id"], data["ticket_id"], data["staff_user"]),
			(grant["grant_id"], ticket, self.agent.user),
		)
		self.assertTrue(data["display_name"])
		self.assertEqual(self.ticket_status(ticket), "requested")  # validate does not consume
		self.assertEqual(self.grant_row(grant["grant_id"]).status, "pending")
		self.assertEqual(self.validate(token, session).status, 200)  # non-consuming: usable again

		done = self.committed(self.complete(token, self.agent.user, session, key=unique("key")))
		self.assertEqual(done["data"]["handoff_status"], "transferred")
		self.assertEqual((done["data"]["ticket_id"], done["data"]["staff_user"]), (ticket, self.agent.user))
		self.assertTrue(done["data"]["completed_at"])
		self.assertEqual(self.ticket_status(ticket), "transferred")

		row = self.tickets.ticket_row(ticket)
		self.assertEqual(row.ai_last_operation, done["operation_id"])
		self.assertFalse(self.tickets.open_todos(ticket))  # takeover is recorded, not assigned
		grant_row = self.grant_row(grant["grant_id"])
		self.assertEqual(
			(grant_row.status, grant_row.participant, grant_row.consumed_by_operation),
			("consumed", self.agent.user, done["operation_id"]),
		)
		ops = [op for op in operations_for(self.runtime.user) if op.kind == "handoff.complete"]
		self.assertEqual(len(ops), 1, ops)
		self.assertEqual(
			(ops[0].status, ops[0].target_doctype, ops[0].target_name), ("committed", TICKET, ticket)
		)
		self.assertEqual(frappe.db.count("AI Operation Event", {"parent": ops[0].name}), 0)  # no event
		rows = frappe.get_all("AI Action Log", filters={"operation": ops[0].name}, fields=["allowed_diff"])
		self.assertEqual(len(rows), 1, rows)
		diff = json.loads(rows[0].allowed_diff)
		self.assertEqual(diff["ai_handoff_status"], ["requested", "transferred"])
		self.assertEqual(diff["taken_by"], [None, self.agent.user])

	def test_complete_same_key_replay_returns_the_stored_result(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		token = self.request_grant(ticket)["handoff_token"]
		key = unique("key")
		first = self.committed(self.complete(token, self.agent.user, session, key=key))
		second = self.committed(self.complete(token, self.agent.user, session, key=key))
		self.assertEqual(first["operation_id"], second["operation_id"])
		self.assertEqual(first["data"], second["data"])
		ops = [op for op in operations_for(self.runtime.user) if op.kind == "handoff.complete"]
		self.assertEqual(len(ops), 1)
		self.assertEqual(self.ticket_status(ticket), "transferred")
		# A changed request under the same key is a conflict, not a second handoff.
		changed = self.complete(token, "someone.else@example.test", session, key=key)
		self.assertError(changed, 409, "idempotency_conflict")

	def test_grant_is_single_use(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		token = self.request_grant(ticket)["handoff_token"]
		self.committed(self.complete(token, self.agent.user, session))
		again = self.complete(token, self.agent.user, session)  # a new key is a new attempt
		self.refused(again, 403, "policy_refused", "grant_consumed")
		self.refused(self.validate(token, session), 403, "policy_refused", "grant_consumed")
		self.assertEqual(
			len([o for o in operations_for(self.runtime.user) if o.kind == "handoff.complete"]), 1
		)

	def test_new_grant_supersedes_the_previous_pending_grant_of_the_same_user(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		first = self.request_grant(ticket)
		second = self.request_grant(ticket)
		self.assertNotEqual(first["handoff_token"], second["handoff_token"])
		row = self.grant_row(first["grant_id"])
		self.assertEqual((row.status, row.revoke_reason), ("revoked", "superseded"))
		self.refused(self.validate(first["handoff_token"], session), 403, "policy_refused", "grant_revoked")
		self.assertEqual(self.validate(second["handoff_token"], session).status, 200)

	def test_concurrent_requests_for_one_ticket_leave_exactly_one_usable_grant(self) -> None:
		"""Issuance is serialized: the first request is parked inside its transaction right after it wrote
		its grant (before commit); the second blocks on the session lock instead of reading a stale
		pending set, and, once the first commits, supersedes that grant."""
		session = self.new_session()
		ticket = self.escalate(session)
		reached, release = threading.Event(), threading.Event()
		parked = threading.Lock()
		first_call = [True]
		original = handoff_api.rfc3339

		def park_first_issuer(value: Any) -> str:
			with parked:
				mine, first_call[0] = first_call[0], False
			if mine:
				reached.set()
				release.wait(60)
			return original(value)

		headers = {**self.agent.auth, **self.residue.correlation("race-1")}
		with patch.object(handoff_api, "rfc3339", park_first_issuer):
			first_thread, first_box = start_http(
				"POST",
				f"{PATH}request_grant",
				headers=headers,
				json_body={"ticket_id": ticket, **self.escalation_of(ticket)},
			)
			self.assertTrue(reached.wait(60), "the first issuer never reached its parking point")
			second_headers = {**self.agent.auth, **self.residue.correlation("race-2")}
			second_thread, second_box = start_http(
				"POST",
				f"{PATH}request_grant",
				headers=second_headers,
				json_body={"ticket_id": ticket, **self.escalation_of(ticket)},
			)
			wait_for_lock_waiter("%tabAI Session%FOR UPDATE%")  # the second one waits for the first
			release.set()
			first = finish(first_thread, first_box)
			second = finish(second_thread, second_box)
		self.assertEqual((first.status, second.status), (200, 200), (first.body, second.body))
		first_grant, second_grant = first.message["data"], second.message["data"]
		frappe.db.rollback()
		pending = frappe.get_all(GRANT, filters={"ticket": ticket, "status": "pending"}, pluck="name")
		self.assertEqual(pending, [second_grant["grant_id"]])
		self.assertEqual(
			tuple(frappe.db.get_value(GRANT, first_grant["grant_id"], ["status", "revoke_reason"])),
			("revoked", "superseded"),
		)
		self.refused(
			self.validate(first_grant["handoff_token"], session), 403, "policy_refused", "grant_revoked"
		)
		self.assertEqual(self.validate(second_grant["handoff_token"], session).status, 200)

	def test_log_call_after_the_handoff_links_the_ticket_once(self) -> None:
		"""The call log already carries the handoff evidence (ticket link, outcome ``escalated``); there
		is no completion event and still one call log per session (docs/12 CALL-01)."""
		session = self.new_session()
		call_id = f"AI-CALL-{self.session_name(session)}"
		self.addCleanup(self.remove_call_log, call_id)
		ticket = self.escalate(session)
		token = self.request_grant(ticket)["handoff_token"]
		self.committed(self.complete(token, self.agent.user, session))

		now = datetime.now(UTC)
		body = {
			"direction": "inbound",
			"started_at": (now - timedelta(minutes=12)).isoformat(),
			"ended_at": (now - timedelta(minutes=2)).isoformat(),
			"summary": "A colleague joined the call.",
			"ticket_id": ticket,
			"outcome": "escalated",
		}

		def log(key: str) -> Any:
			headers = {
				**self.runtime.auth,
				**session,
				**self.residue.correlation("log"),
				"Idempotency-Key": key,
			}
			return http("POST", LOG_CALL, headers=headers, json_body=body)

		first = log(unique("key"))
		self.assertEqual(first.status, 200, first.body)
		self.assertEqual(first.message["data"]["call_log_id"], call_id)
		frappe.db.rollback()
		links = frappe.get_all(
			"Dynamic Link",
			filters={"parenttype": "TP Call Log", "parent": call_id},
			fields=["link_doctype", "link_name"],
		)
		self.assertEqual([(link.link_doctype, link.link_name) for link in links], [(TICKET, ticket)])
		self.refused(log(unique("key")), 403, "policy_refused", "call_already_logged")

	@staticmethod
	def remove_call_log(call_id: str) -> None:
		frappe.db.rollback()
		frappe.db.delete("Comment", {"reference_doctype": "TP Call Log", "reference_name": call_id})
		frappe.db.delete("Dynamic Link", {"parenttype": "TP Call Log", "parent": call_id})
		frappe.db.delete("TP Call Log", {"name": call_id})
		frappe.db.commit()


class TestCompleteReplayIsSessionBound(HandoffTestCase):
	"""``complete`` lets the journal take the session from the bound request (as ``calls.log_call`` does),
	so every same-key replay re-checks the session and counts as session activity."""

	def completed(self) -> tuple[dict[str, str], str, str, str, dict[str, Any]]:
		session = self.new_session()
		ticket = self.escalate(session)
		token = self.request_grant(ticket)["handoff_token"]
		key = unique("key")
		first = self.committed(self.complete(token, self.agent.user, session, key=key))
		return session, ticket, token, key, first

	def test_a_same_key_replay_after_end_session_is_refused_not_served_from_the_journal(self) -> None:
		session, ticket, token, key, first = self.completed()
		self.end(session)
		replay = self.complete(token, self.agent.user, session, key=key)
		self.refused(replay, 401, "session_expired", "ai_session_ended")
		self.assertNotIn(first["operation_id"], json.dumps(replay.body))
		self.assertEqual(self.ticket_status(ticket), "transferred")  # the original completion stands

	def test_a_session_ended_between_binding_and_the_replay_recheck_is_refused(self) -> None:
		"""The session is valid when the boundary binds the request and is ended by another connection
		before the journal's replay re-check: the journal itself must refuse the stored result."""
		session, _ticket, token, key, first = self.completed()
		name = self.session_name(session)
		original = boundary.recheck_authorization

		def end_then_recheck() -> Any:
			in_new_connection(
				lambda: sessions.end_session(frappe.get_doc("AI Session", name), outcome="escalated")
			)
			return original()

		with patch.object(boundary, "recheck_authorization", side_effect=end_then_recheck):
			replay = self.complete(token, self.agent.user, session, key=key, label="race")
		self.refused(replay, 401, "session_expired", "ai_session_ended")
		self.assertNotIn(first["operation_id"], json.dumps(replay.body))

	def test_a_same_key_replay_counts_as_session_activity(self) -> None:
		session, _ticket, token, key, first = self.completed()
		name = self.session_name(session)
		old = sessions.utcnow() - timedelta(minutes=10)
		frappe.db.rollback()  # a fresh transaction first: innodb_snapshot_isolation
		frappe.db.sql("UPDATE `tabAI Session` SET last_activity_at = %s WHERE name = %s", (old, name))
		frappe.db.commit()
		replay = self.committed(self.complete(token, self.agent.user, session, key=key))
		self.assertEqual(replay["operation_id"], first["operation_id"])
		frappe.db.rollback()
		touched = frappe.db.get_value("AI Session", name, "last_activity_at")
		self.assertGreater(touched, old + timedelta(minutes=5))


class TestTokenNeverTravelsInTheUrl(HandoffTestCase):
	def test_a_token_in_the_query_string_is_refused_and_changes_nothing(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		grant = self.request_grant(ticket)
		token = grant["handoff_token"]
		identity = {"participant_identity": self.agent.user}
		responses = [
			self.query_token_call("validate", token, {}, session),
			self.query_token_call("validate", token, {"handoff_token": token}, session),
			self.query_token_call("complete", token, identity, session, keyed=True),
			self.query_token_call("complete", token, {**identity, "handoff_token": token}, session, keyed=True),
		]
		for response in responses:
			self.refused(response, 400, "invalid_request", handoff.TOKEN_IN_QUERY, actor=self.runtime.user)
			self.assertNotIn(token, json.dumps(response.body))  # never echoed
		# No grant state, ticket or operation changed; the refusals left no token in the audit trail.
		self.assertEqual(self.ticket_status(ticket), "requested")
		self.assertEqual(self.grant_row(grant["grant_id"]).status, "pending")
		self.assertEqual([o for o in operations_for(self.runtime.user) if o.kind == "handoff.complete"], [])
		haystack = json.dumps(
			frappe.get_all("AI Action Log", filters={"actor": self.runtime.user}, fields=["*"]), default=str
		)
		self.assertNotIn(token, haystack)
		# The same grant still works when the token is in the body.
		self.assertEqual(self.validate(token, session).status, 200)
		self.committed(self.complete(token, self.agent.user, session))
		self.assertEqual(self.ticket_status(ticket), "transferred")


class TestFailurePaths(HandoffTestCase):
	def test_an_expired_grant_is_refused_and_the_handoff_stays_requested(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		grant = self.request_grant(ticket)
		self.expire(grant["grant_id"])
		self.refused(self.validate(grant["handoff_token"], session), 403, "policy_refused", "grant_expired")
		done = self.complete(grant["handoff_token"], self.agent.user, session)
		self.refused(done, 403, "policy_refused", "grant_expired")
		self.assertEqual(self.ticket_status(ticket), "requested")
		pending = self.runtime_call("list_pending", None, session=session, http_method="GET")
		self.assertEqual(pending.message["data"]["items"], [])  # expired grants are not listed
		self.assertEqual([o for o in operations_for(self.runtime.user) if o.kind == "handoff.complete"], [])

	def test_ending_the_session_revokes_the_grant_and_blocks_redeeming(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		grant = self.request_grant(ticket)
		self.end(session)
		row = self.grant_row(grant["grant_id"])
		self.assertEqual((row.status, row.revoke_reason), ("revoked", "session_ended"))
		for response in (
			self.validate(grant["handoff_token"], session),
			self.complete(grant["handoff_token"], self.agent.user, session),
		):
			self.refused(response, 401, "session_expired", "ai_session_ended")
		self.assertEqual(self.ticket_status(ticket), "requested")
		# And a staff user can no longer ask for a grant for that ended call: the one not_found.
		self.refused(self.staff(self.agent, {"ticket_id": ticket}), 404, "not_found", "session_not_active")

	def test_role_loss_between_issue_and_redeem_refuses_validate_and_complete(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		grant = self.request_grant(ticket)
		frappe.db.rollback()
		frappe.set_user("Administrator")
		frappe.get_doc("User", self.agent.user).remove_roles("Agent")
		frappe.db.commit()
		self.refused(
			self.validate(grant["handoff_token"], session), 403, "policy_refused", "staff_not_authorized"
		)
		self.refused(
			self.complete(grant["handoff_token"], self.agent.user, session),
			403,
			"policy_refused",
			"staff_not_authorized",
		)
		self.assertEqual(self.ticket_status(ticket), "requested")
		self.assertEqual(self.grant_row(grant["grant_id"]).status, "pending")  # refused, not consumed

	def test_a_deactivated_helpdesk_agent_is_refused_at_redeem(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		grant = self.request_grant(ticket)
		frappe.db.rollback()
		frappe.db.set_value("HD Agent", self.agent.user, "is_active", 0, update_modified=False)
		frappe.db.commit()
		self.refused(
			self.complete(grant["handoff_token"], self.agent.user, session),
			403,
			"policy_refused",
			"staff_not_authorized",
		)
		self.assertEqual(self.ticket_status(ticket), "requested")
		# The deactivated agent cannot ask for a new grant either.
		self.assertEqual(self.staff(self.agent, {"ticket_id": ticket}).status, 403)

	def test_participant_identity_must_be_the_granted_staff_user(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		grant = self.request_grant(ticket)
		wrong = self.complete(grant["handoff_token"], "intruder@example.test", session)
		self.refused(wrong, 403, "policy_refused", "participant_mismatch")
		self.assertEqual(self.ticket_status(ticket), "requested")
		self.assertEqual(self.grant_row(grant["grant_id"]).status, "pending")
		self.committed(self.complete(grant["handoff_token"], self.agent.user, session))

	def test_a_closed_ticket_cannot_be_transferred(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		grant = self.request_grant(ticket)
		frappe.db.rollback()
		frappe.db.set_value(
			TICKET, ticket, {"status": "Closed", "status_category": "Resolved"}, update_modified=False
		)
		frappe.db.commit()
		self.refused(
			self.complete(grant["handoff_token"], self.agent.user, session),
			403,
			"policy_refused",
			"no_pending_handoff",
		)
		self.assertEqual(self.ticket_status(ticket), "requested")

	def test_cross_session_grant_is_refused_like_an_unknown_one(self) -> None:
		session_a, session_b = self.new_session(), self.new_session()
		ticket = self.escalate(session_a)
		grant = self.request_grant(ticket)
		other = self.complete(grant["handoff_token"], self.agent.user, session_b)
		unknown = self.complete("U" * 43, self.agent.user, session_b)
		first = self.refused(other, 403, "policy_refused", "grant_not_found")
		second = self.refused(unknown, 403, "policy_refused", "grant_not_found")
		self.assertEqual(without_correlation(first), without_correlation(second))  # no oracle
		self.refused(
			self.validate(grant["handoff_token"], session_b), 403, "policy_refused", "grant_not_found"
		)
		pending_b = self.runtime_call("list_pending", None, session=session_b, http_method="GET")
		self.assertEqual(pending_b.message["data"]["items"], [])
		self.assertEqual(self.ticket_status(ticket), "requested")
		self.committed(self.complete(grant["handoff_token"], self.agent.user, session_a))  # its own session

	def test_a_grant_binds_one_ticket_and_completion_ends_the_sessions_other_grants(self) -> None:
		session = self.new_session()
		# S1-9: the call's escalation count is per call, so a second warm transfer is escalation 2 and supersedes the
		# grant of escalation 1; completing escalation 2 ends the session's other grants.
		first = self.escalate(session)
		grant_1 = self.request_grant(first)
		second = self.escalate(session, "warm_transfer")
		self.assertEqual(self.ticket_status(second), "requested")
		self.refused(self.validate(grant_1["handoff_token"], session), 403, "policy_refused", handoff.GRANT_SUPERSEDED)
		grant_2 = self.request_grant(second)
		self.committed(self.complete(grant_2["handoff_token"], self.agent.user, session))
		self.assertEqual(self.ticket_status(second), "transferred")
		self.assertEqual(self.ticket_status(first), "requested")  # untouched: the grant named the second
		row = self.grant_row(grant_1["grant_id"])
		self.assertEqual((row.status, row.revoke_reason), ("revoked", "handoff_completed"))
		self.refused(
			self.complete(grant_1["handoff_token"], self.agent.user, session),
			403,
			"policy_refused",
			"grant_revoked",
		)
		self.assertEqual(self.ticket_status(first), "requested")


class TestRequestGrantRefusals(HandoffTestCase):
	def restrict_tickets_by_team(self) -> None:
		frappe.db.rollback()
		fields = ("restrict_tickets_by_agent_group", "do_not_restrict_tickets_without_an_agent_group")
		original = {field: frappe.db.get_single_value("HD Settings", field) for field in fields}

		def restore() -> None:
			frappe.db.rollback()
			for field, value in original.items():
				frappe.db.set_single_value("HD Settings", field, value)
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.set_single_value("HD Settings", "restrict_tickets_by_agent_group", 1)
		frappe.db.set_single_value("HD Settings", "do_not_restrict_tickets_without_an_agent_group", 0)
		frappe.db.commit()

	def test_every_ticket_level_refusal_is_one_indistinguishable_not_found(self) -> None:
		session = self.new_session()
		plain = self.tickets.ticket()  # a native ticket: no pending handoff
		ended = self.new_session()
		ended_ticket = self.escalate(ended)
		self.end(ended)
		restricted = self.escalate(session)
		cases = [
			("missing", unique("nosuch"), "ticket_not_visible"),
			("no-pending-handoff", plain, "no_pending_handoff"),
			("ended-session", ended_ticket, "session_not_active"),
		]
		messages = []
		for label, ticket, reason in cases:
			response = self.staff(self.agent, {"ticket_id": ticket}, label=label)
			messages.append(self.refused(response, 404, "not_found", reason, actor=self.agent.user))
		# A ticket the agent cannot natively write (team restriction) looks the same.
		self.restrict_tickets_by_team()
		response = self.staff(self.agent, {"ticket_id": restricted}, label="restricted")
		messages.append(self.refused(response, 404, "not_found", "ticket_not_visible", actor=self.agent.user))
		self.assertEqual(len({json.dumps(without_correlation(m), sort_keys=True) for m in messages}), 1)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(GRANT, {"staff_user": self.agent.user}), 0)

	def test_only_helpdesk_agents_may_ask_for_a_grant(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		# Role gate (boundary): a user without a Helpdesk staff role, e.g. a System Manager-only user
		# standing in for a management principal that is not a Helpdesk agent (the dedicated Nod-only
		# check depends on nod-02-b, docs/12 §1.10).
		manager = self.residue.user("mgr", ["System Manager"])
		self.refused(
			self.staff(manager, {"ticket_id": ticket}), 403, "forbidden", "role_missing", manager.user
		)
		# Agent role plus an AI principal role, or plus the trusted-runtime role: refused in the method.
		dual_ai = self.residue.user("dualai", ["Agent", AI_RECEPTIONIST], ai_with_desk_role=True)
		self.refused(
			self.staff(dual_ai, {"ticket_id": ticket}), 403, "forbidden", "staff_not_authorized", dual_ai.user
		)
		dual_rt = self.residue.user("dualrt", ["Agent", TRUSTED_ROLE], ai_with_desk_role=True)
		self.refused(
			self.staff(dual_rt, {"ticket_id": ticket}), 403, "forbidden", "staff_not_authorized", dual_rt.user
		)
		anonymous = http(
			"POST",
			f"{PATH}request_grant",
			headers=self.residue.correlation("anon"),
			json_body={"ticket_id": ticket},
		)
		self.assertError(anonymous, 401, "unauthenticated")
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(GRANT), 0)

	def test_the_receptionist_and_other_roles_are_refused_on_every_handoff_method(self) -> None:
		"""Standing rule: the conversational model's credentials never authorize a trusted lifecycle
		operation, and the staff-called method is not an AI method either."""
		session = self.new_session()
		ticket = self.escalate(session)
		grant = self.request_grant(ticket)
		token = grant["handoff_token"]
		bodies = {
			"request_grant": ({"ticket_id": ticket}, "POST"),
			"list_pending": (None, "GET"),
			"validate": ({"handoff_token": token}, "POST"),
			"complete": ({"handoff_token": token, "participant_identity": self.agent.user}, "POST"),
		}
		for method, (body, http_method) in bodies.items():
			response = self.runtime_call(
				method,
				body,
				session=session,  # a valid bound session: the role gate comes first
				principal=self.ai,
				keyed=method == "complete",
				http_method=http_method,
				label=f"ai-{method}",
			)
			self.refused(response, 403, "forbidden", "role_missing", actor=self.ai.user)
		# The agent (staff) cannot call the runtime-only methods either.
		for method in ("validate", "list_pending"):
			get = method == "list_pending"
			response = self.runtime_call(
				method,
				None if get else {"handoff_token": token},
				session=session,
				principal=self.agent,
				http_method="GET" if get else "POST",
				label=f"agent-{method}",
			)
			self.refused(response, 403, "forbidden", "role_missing", actor=self.agent.user)
		self.assertEqual(self.ticket_status(ticket), "requested")
		self.assertEqual(self.grant_row(grant["grant_id"]).status, "pending")
		self.assertEqual([o for o in operations_for(self.ai.user) if o.kind.startswith("handoff")], [])

	def test_an_agent_who_also_holds_the_ai_automation_role_is_refused_a_grant(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		dual = self.residue.user("dualauto", ["Agent", AI_AUTOMATION], ai_with_desk_role=True)
		self.refused(
			self.staff(dual, {"ticket_id": ticket}), 403, "forbidden", "staff_not_authorized", dual.user
		)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(GRANT), 0)
		self.assertEqual(self.ticket_status(ticket), "requested")

	def test_request_shapes_are_validated(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		grant = self.request_grant(ticket)
		no_key = self.runtime_call(
			"complete",
			{"handoff_token": grant["handoff_token"], "participant_identity": self.agent.user},
			session=session,
		)
		self.assertError(no_key, 400, "invalid_request")
		unknown = self.runtime_call(
			"validate", {"handoff_token": grant["handoff_token"], "ticket_id": ticket}, session=session
		)
		self.assertError(unknown, 400, "invalid_request")  # the ticket is never taken from the request
		wrong_verb = self.runtime_call("validate", None, session=session, http_method="GET")
		self.assertError(wrong_verb, 405, "method_not_allowed")
		unbound = http(
			"POST",
			f"{PATH}validate",
			headers={**self.runtime.auth, **self.residue.correlation("unbound")},
			json_body={"handoff_token": grant["handoff_token"]},
		)
		self.assertError(unbound, 401, "unauthenticated")
		self.assertEqual(self.ticket_status(ticket), "requested")


class TestGrantScopeIsLiveTransferOnly(HandoffTestCase):
	"""Owner decisions 2026-12-01/02: only ``warm_transfer`` requests may be joined; callback, message and
	``transfer_simulated`` requests never authorize a join, and only ``complete`` after an authorized
	takeover records ``transferred``."""

	def set_type(self, ticket: str, request_type: str) -> None:
		frappe.db.rollback()
		frappe.db.set_value(TICKET, ticket, "ai_handoff_type", request_type, update_modified=False)
		frappe.db.commit()

	def assert_no_grant_and_untransferred(self, ticket: str, status: str) -> None:
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(GRANT, {"ticket": ticket}), 0)
		self.assertEqual(self.ticket_status(ticket), status)
		self.assertNotEqual(self.ticket_status(ticket), "transferred")

	def test_warm_transfer_still_gets_a_grant_and_can_complete(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session, "warm_transfer")
		self.assertEqual(self.ticket_status(ticket), "requested")
		grant = self.request_grant(ticket)
		self.assertEqual(self.validate(grant["handoff_token"], session).status, 200)
		self.committed(self.complete(grant["handoff_token"], self.agent.user, session))
		self.assertEqual(self.ticket_status(ticket), "transferred")

	def test_transfer_simulated_is_refused_a_grant(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session, "transfer_simulated")
		self.refused(
			self.staff(self.agent, {"ticket_id": ticket}),
			403,
			"policy_refused",
			"handoff_not_live_transfer",
			self.agent.user,
		)
		self.assert_no_grant_and_untransferred(ticket, "queued")
		self.assertEqual(handoff.LIVE_TRANSFER_TYPES, ("warm_transfer",))

	def test_callback_is_refused_a_grant(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session, "callback")
		self.refused(
			self.staff(self.agent, {"ticket_id": ticket}),
			403,
			"policy_refused",
			"handoff_not_live_transfer",
			self.agent.user,
		)
		self.assert_no_grant_and_untransferred(ticket, "requested")

	def test_message_is_refused_a_grant(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session, "message")
		self.refused(
			self.staff(self.agent, {"ticket_id": ticket}),
			403,
			"policy_refused",
			"handoff_not_live_transfer",
			self.agent.user,
		)
		self.assert_no_grant_and_untransferred(ticket, "queued")

	def test_a_ticket_without_a_recorded_type_is_refused(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		self.set_type(ticket, "")  # e.g. a handoff requested before the type was recorded
		self.refused(
			self.staff(self.agent, {"ticket_id": ticket}),
			403,
			"policy_refused",
			"handoff_not_live_transfer",
			self.agent.user,
		)
		self.assert_no_grant_and_untransferred(ticket, "requested")

	def test_a_grant_cannot_be_validated_or_completed_once_the_request_became_simulated(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		grant = self.request_grant(ticket)
		self.set_type(ticket, "transfer_simulated")
		self.refused(self.validate(grant["handoff_token"], session), 403, "policy_refused", "handoff_not_live_transfer")
		self.refused(
			self.complete(grant["handoff_token"], self.agent.user, session),
			403,
			"policy_refused",
			"handoff_not_live_transfer",
		)
		self.assertEqual(self.ticket_status(ticket), "requested")

	def test_a_grant_cannot_be_validated_or_completed_once_the_request_became_a_callback(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		grant = self.request_grant(ticket)
		self.set_type(ticket, "callback")  # what a later callback escalation of this ticket records
		self.refused(self.validate(grant["handoff_token"], session), 403, "policy_refused", "handoff_not_live_transfer")
		self.refused(
			self.complete(grant["handoff_token"], self.agent.user, session),
			403,
			"policy_refused",
			"handoff_not_live_transfer",
		)
		self.assertEqual(self.ticket_status(ticket), "requested")


class TestNeverTransferredExceptThroughComplete(HandoffTestCase):
	def test_no_other_path_sets_transferred(self) -> None:
		session = self.new_session()
		for request_type in ("callback", "message", "transfer_simulated", "warm_transfer"):
			ticket = self.escalate(session, request_type)
			self.assertNotEqual(self.ticket_status(ticket), "transferred", request_type)
		ticket = self.escalate(session)
		grant = self.request_grant(ticket)
		self.assertEqual(self.validate(grant["handoff_token"], session).status, 200)
		self.assertNotEqual(self.ticket_status(ticket), "transferred")  # grant + validate are not a handoff
		# A native write of the protected field is refused for staff, whoever sends it.
		response = http(
			"PUT",
			f"/api/resource/HD Ticket/{ticket}",
			headers={**self.agent.auth, **self.residue.correlation("native")},
			json_body={"ai_handoff_status": "transferred"},
		)
		self.assertEqual(response.status, 403, response.body)
		self.assertNotEqual(self.ticket_status(ticket), "transferred")
		self.assertEqual(
			(handoff.PENDING_HANDOFF, handoff.TRANSFERRED, handoff_api.KIND_COMPLETE),
			(("requested", "queued"), "transferred", "handoff.complete"),
		)
		self.committed(self.complete(grant["handoff_token"], self.agent.user, session))
		self.assertEqual(self.ticket_status(ticket), "transferred")


class TestSecretsAndStorage(HandoffTestCase):
	def test_audit_journal_errors_and_rows_never_contain_the_token(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		token = self.request_grant(ticket)["handoff_token"]
		refused = self.complete(token, "intruder@example.test", session)
		self.refused(refused, 403, "policy_refused", "participant_mismatch")  # a refusal row too
		self.committed(self.complete(token, self.agent.user, session))
		frappe.db.rollback()
		users = [self.agent.user, self.runtime.user, self.ai.user]
		haystack = json.dumps(
			{
				"audit": frappe.get_all("AI Action Log", filters={"actor": ["in", users]}, fields=["*"]),
				"operations": frappe.get_all(
					"AI Operation", filters={"principal_id": ["in", users]}, fields=["*"]
				),
				"errors": frappe.get_all(
					"Error Log", filters={"error": ["like", f"%{token}%"]}, pluck="name"
				),
				"versions": frappe.get_all("Version", filters={"docname": ticket}, fields=["data"]),
			},
			default=str,
		)
		self.assertNotIn(token, haystack)
		issued = frappe.get_all(
			"AI Action Log",
			filters={"actor": self.agent.user, "reason": "grant_issued"},
			fields=["action", "target_name"],
		)
		self.assertEqual(len(issued), 1, issued)
		self.assertEqual(
			(issued[0].action, issued[0].target_name), ("ai_call_center.api.handoff.request_grant", ticket)
		)

	def test_the_grant_row_stores_only_a_hash_and_is_protected(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		grant = self.request_grant(ticket)
		token = grant["handoff_token"]
		row = self.grant_row(grant["grant_id"])
		self.assertEqual(row.token_hash, hashlib.sha256(token.encode()).hexdigest())
		self.assertEqual(
			(row.staff_user, row.session, row.ticket), (self.agent.user, self.session_name(session), ticket)
		)
		self.assertNotIn(token, json.dumps(row.as_dict(), default=str))
		token_fields = [f.fieldname for f in frappe.get_meta(GRANT).fields if "token" in f.fieldname]
		self.assertEqual(token_fields, ["token_hash"])
		# Native paths never reach it: the receptionist has no permission, an agent has none either.
		for principal in (self.ai, self.agent):
			for method, path, kwargs in (
				("GET", f"/api/resource/{GRANT}", {}),
				("PUT", f"/api/resource/{GRANT}/{grant['grant_id']}", {"json_body": {"status": "consumed"}}),
				("POST", f"/api/resource/{GRANT}", {"json_body": {"ticket": ticket}}),
				("DELETE", f"/api/resource/{GRANT}/{grant['grant_id']}", {}),
			):
				headers = {**principal.auth, **self.residue.correlation("native")}
				response = http(method, path, headers=headers, **kwargs)
				self.assertEqual(response.status, 403, (principal.user, method, response.body))
		self.assertEqual(self.grant_row(grant["grant_id"]).status, "pending")
		self.assertEqual(self.ticket_status(ticket), "requested")

	def test_list_pending_shows_the_waiting_staff_users_without_a_secret(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		other = self.tickets.agent("agent2")
		self.emails_before = email_queue_count()  # creating a second agent is not a handoff path
		first = self.request_grant(ticket)
		# P2 atomic claim: exactly one staff user holds a call, so the second claim is refused (409) and the
		# refusal carries no token; the pending list shows only the holder.
		refused = self.staff(other, {"ticket_id": ticket})
		self.assertEqual(refused.status, 409, refused.body)
		self.assertEqual(refused.message["code"], "handoff_claimed")
		self.assertNotIn("handoff_token", json.dumps(refused.body))
		response = self.runtime_call("list_pending", None, session=session, http_method="GET")
		self.assertEqual(response.status, 200, response.body)
		items = response.message["data"]["items"]
		self.assertEqual({i["grant_id"] for i in items}, {first["grant_id"]})
		for item in items:
			self.assertEqual(set(item), {"grant_id", "ticket_id", "staff_user", "display_name", "expires_at"})
		dumped = json.dumps(response.body)
		self.assertNotIn(first["handoff_token"], dumped)
