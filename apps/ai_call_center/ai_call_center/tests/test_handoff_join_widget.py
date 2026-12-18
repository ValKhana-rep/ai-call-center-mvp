"""P2 staff join widget: the server side (HANDOFF-01, docs/12 §1.10; I8 in the Frappe upgrade plan).

Proves, over Frappe's real WSGI application like ``test_handoff01_server.py``:

* the ``acc_call_escalation`` notice goes only to eligible staff (team member, staff role, native write),
  only for a warm_transfer, only when the handoff is enabled, carries only the ticket id, fixed text and a
  join URL (no caller free text, so no caller name), and is never an ``exotel_call``;
* exactly one staff user can hold a live grant for a CALL (session); a second one is refused with an
  audited 409, a released or expired grant lets the next one claim, a grant of an earlier call on a reused
  ticket never blocks the new call, and a release is bound to the one grant id it names: it never touches
  another user's grant nor a newer grant of the same user in another tab;
* the grant's lifetime is five minutes and it is the same single-use grant the worker's room token is
  minted from (the worker side is covered by ``agent/tests/test_handoff_endpoint.py``);
* the join page gets nothing for a non-staff caller and nothing for a ticket without a pending call.

Not run in this session: this module needs a Frappe bench (``bench --site <site> run-tests``); it runs in
hosted CI or on the staging stack. Nothing here is claimed as passed until it runs there.
"""

from __future__ import annotations

import re
import threading
from typing import Any
from unittest.mock import patch

import frappe
from frappe.utils import get_datetime

from ai_call_center import handoff, nod_mcp, ticket_guard
from ai_call_center.api import handoff as handoff_api
from ai_call_center.tests.kb_tkt2_support import tool as raw_tool
from ai_call_center.tests.support import http, start_http, unique
from ai_call_center.tests.test_book03_3_races import finish, wait_for_lock_waiter
from ai_call_center.tests.test_handoff01_server import GRANT, PATH, HandoffTestCase

EVENT = "acc_call_escalation"
ENABLED = {handoff.HANDOFF_ENABLED_CONF: 1}


_REAL_FLAG_ENABLED = nod_mcp.flag_enabled


def flag_enabled_for_handoff(name: str) -> bool:
	"""``nod_mcp.flag_enabled`` with only the browser-handoff flag forced on; every other flag reads as usual."""
	return True if name == handoff.HANDOFF_ENABLED_CONF else _REAL_FLAG_ENABLED(name)


def handoff_flag_as(value: Any, seen: list[bool]) -> Any:
	"""A ``nod_mcp.flag_enabled`` replacement for the HTTP worker thread: the handoff flag is read by the REAL strict
	parser from ``value``, and every result is appended to ``seen`` so a test can prove the worker observed it. Other
	flags read as usual. ``patch.dict(frappe.conf)`` in the test thread never reaches the worker (own ``frappe.local``)."""

	def reader(name: str) -> bool:
		if name != handoff.HANDOFF_ENABLED_CONF:
			return _REAL_FLAG_ENABLED(name)
		with patch.dict(frappe.conf, {name: value}):  # ``frappe.conf`` here is the calling (worker) thread's
			result = _REAL_FLAG_ENABLED(name)
		seen.append(result)
		return result

	return reader


def escalation_notices(publish: Any) -> list[Any]:
	"""The ``acc_call_escalation`` calls only: the ticket and Helpdesk code publishes its own realtime events."""
	return [call for call in publish.call_args_list if call.args and call.args[0] == EVENT]


class EscalationNoticeTests(HandoffTestCase):
	def escalate_with_summary(self, session: dict[str, str], summary: str, request_type: str) -> str:
		response = raw_tool(
			self.ai,
			"escalate",
			{"request_type": request_type, "summary": summary},
			session=session,
		)
		self.assertEqual(response.status, 200, response.body)
		ticket = str(response.message["data"]["ticket_id"])
		self.tickets.tickets.add(ticket)
		return ticket

	def escalate_publishing(
		self, session: dict[str, str], flag: Any, request_type: str, summary: str
	) -> tuple[list[Any], list[bool]]:
		"""Escalate over HTTP with the handoff flag set to ``flag`` as the WORKER thread sees it and the recipient fixed
		(so the flag is the only thing that can suppress the notice). Returns the notices and what the worker read."""
		seen: list[bool] = []
		with (
			patch.object(nod_mcp, "flag_enabled", side_effect=handoff_flag_as(flag, seen)),
			patch.object(handoff, "escalation_recipients", return_value=[self.agent.user]),
			patch("frappe.publish_realtime") as publish,
		):
			ticket = self.escalate_with_summary(session, summary, request_type)
			if request_type == "warm_transfer":
				# S1-9: the waiting pings are sent by the worker's activation of this escalation's own number
				self.activate(session, ticket, self.escalation_of(ticket)["n"])
		return escalation_notices(publish), seen

	def test_the_notice_reaches_only_eligible_team_members(self) -> None:
		agent = self.agent
		outsider = self.tickets.agent("outsider")  # a staff user, but not a member of the ticket's team
		no_staff_role = self.residue.user("notstaff", ["System Manager"])  # a member without a staff role
		team = self.tickets.team([agent.user, no_staff_role.user])
		session = self.new_session()
		ticket = self.escalate(session)
		frappe.db.rollback()
		frappe.db.set_value("HD Ticket", ticket, "agent_group", team)
		frappe.db.commit()
		recipients = handoff.escalation_recipients(ticket)
		self.assertEqual(recipients, [agent.user])
		self.assertNotIn(outsider.user, recipients)
		self.assertNotIn(no_staff_role.user, recipients)

	def test_a_warm_transfer_publishes_only_acc_events_and_never_exotel(self) -> None:
		session = self.new_session()
		summary = "call me on 020 7946 0958 or jane.doe@example.test, password is hunter2x9"
		# The routed team is chosen by the ticket rules; fix the recipients so the escalate -> notify wiring
		# through the real tool is proven (a warm transfer MUST publish at least one notice).
		# The tool runs in the HTTP worker thread, which has its own ``frappe.conf``: ``patch.dict(frappe.conf)``
		# in this thread never reaches it. Patch the flag reader instead (module level, seen by every thread).
		with (
			patch.object(nod_mcp, "flag_enabled", side_effect=flag_enabled_for_handoff),
			patch.object(handoff, "escalation_recipients", return_value=[self.agent.user]),
			patch("frappe.publish_realtime") as publish,
		):
			ticket = self.escalate_with_summary(session, summary, "warm_transfer")
			self.activate(session, ticket, 1)  # S1-9: the waiting pings are sent by the worker's activation
		events = [call.args[0] for call in publish.call_args_list]
		self.assertNotIn("exotel_call", events)
		notices = escalation_notices(publish)
		self.assertGreaterEqual(len(notices), 1, "a warm transfer published no acc_call_escalation notice")
		for call in notices:
			self.assertTrue(call.kwargs.get("after_commit"))
			self.assertEqual(call.kwargs.get("user"), self.agent.user)

	def test_the_notice_payload_is_ticket_id_status_and_epoch_only(self) -> None:
		agent = self.agent
		team = self.tickets.team([agent.user])
		session = self.new_session()
		summary = "Zebediah Quillfeather on 020 7946 0958 or jane.doe@example.test, password is hunter2x9"
		ticket = self.escalate_with_summary(session, summary, "warm_transfer")
		frappe.db.rollback()
		frappe.db.set_value("HD Ticket", ticket, "agent_group", team)
		frappe.db.commit()
		with patch.dict(frappe.conf, ENABLED), patch("frappe.publish_realtime") as publish:
			call_key = handoff.call_key_of(self.session_name(session))
			recipients = handoff.notify_escalation(
				ticket=ticket, session_id=self.session_name(session), call_key=call_key, n=1
			)
			frappe.db.commit()  # the activation's session touch must not wait on this thread's row lock
			self.activate(session, ticket, 1)  # the waiting pings are sent by the activation (after its commit)
		self.assertEqual(recipients, [agent.user])
		# The Notification Log insert also publishes 'notification' through the same patch: count only EVENT.
		notices = escalation_notices(publish)
		self.assertEqual(len(notices), 1)
		args, kwargs = notices[0].args, notices[0].kwargs
		self.assertEqual(args[0], EVENT)
		self.assertEqual(kwargs, {"user": agent.user, "after_commit": True})
		payload = args[1]
		# S1-9 (notifications.md §2): ticket id, status word and epoch only; the link lives in the Notification Log row.
		self.assertEqual(set(payload), {"ticket_id", "call_key", "n", "status", "epoch"})  # Sol round 7
		self.assertEqual(payload["ticket_id"], ticket)
		self.assertEqual(payload["status"], "waiting")
		self.assertEqual(payload["n"], 1)
		# No caller free text of any kind: not the name, the number, the e-mail or the secret.
		rendered = repr(payload)
		for leaked in ("Zebediah", "Quillfeather", "7946", "@", "jane.doe", "hunter2x9"):
			self.assertNotIn(leaked, rendered)

	def test_no_notice_when_the_handoff_is_disabled_or_the_request_is_not_a_warm_transfer(self) -> None:
		session = self.new_session()
		off, seen_off = self.escalate_publishing(session, 0, "warm_transfer", "disabled handoff")
		self.assertTrue(seen_off, "the worker never read the handoff flag")
		self.assertFalse(any(seen_off), "the worker must have observed the handoff flag as OFF")
		self.assertEqual(off, [])
		# Positive control: the identical setup with the flag ON does publish, so the empty result above is the flag.
		on, seen_on = self.escalate_publishing(session, 1, "warm_transfer", "enabled handoff")
		self.assertTrue(seen_on and all(seen_on), "the worker must have observed the handoff flag as ON")
		self.assertGreaterEqual(len(on), 1, "the control (flag ON, warm transfer) published no notice")
		callback, _ = self.escalate_publishing(session, 1, "callback", "a callback, not a transfer")
		self.assertEqual(callback, [])

	def test_the_handoff_flag_is_parsed_strictly_and_fails_closed(self) -> None:
		session = self.new_session()
		for value in ("0", "false", "off", "", "no", 2, None, [], 0.5):
			notices, seen = self.escalate_publishing(session, value, "warm_transfer", f"flag {value!r}")
			self.assertTrue(seen, f"the worker never read the handoff flag for {value!r}")
			self.assertFalse(any(seen), f"the worker must have observed {value!r} as OFF")
			self.assertEqual(notices, [], f"{value!r} must not enable the notice")
		# Positive control: the identical setup with a valid ON value does publish.
		notices, seen = self.escalate_publishing(session, True, "warm_transfer", "flag True")
		self.assertTrue(seen and all(seen), "the worker must have observed True as ON")
		self.assertGreaterEqual(len(notices), 1, "the control (flag ON, warm transfer) published no notice")
		for value in (True, 1, "1", "true", " TRUE "):
			with patch.dict(frappe.conf, {handoff.HANDOFF_ENABLED_CONF: value}):
				self.assertTrue(nod_mcp.flag_enabled(handoff.HANDOFF_ENABLED_CONF), repr(value))

	def test_the_join_page_csp_allows_only_self_the_pinned_script_and_the_two_servers(self) -> None:
		config = {"endpoint": "http://10.0.0.5:8081/room", "livekit_url": "wss://lk.example.test"}
		csp = handoff.join_csp(config)
		self.assertIn("default-src 'none'", csp)
		self.assertIn(f"script-src 'self' {handoff.LIVEKIT_CLIENT_SRC}", csp)
		self.assertIn(
			"connect-src 'self' http://10.0.0.5:8081 wss://lk.example.test https://lk.example.test", csp
		)
		self.assertIn("object-src 'none'", csp)
		self.assertIn("base-uri 'self'", csp)
		self.assertNotIn("unsafe-eval", csp)
		self.assertNotIn("*", csp)
		self.assertIn("connect-src 'self'; object-src", handoff.join_csp(None))

	def test_join_config_needs_an_http_endpoint_and_a_wss_livekit_url(self) -> None:
		ok = {
			handoff.HANDOFF_ENDPOINT_CONF: "http://127.0.0.1:8787",
			handoff.LIVEKIT_URL_CONF: "wss://example.livekit.test",
		}
		with patch.dict(frappe.conf, ok):
			self.assertEqual(
				handoff.join_config(),
				{"endpoint": ok[handoff.HANDOFF_ENDPOINT_CONF], "livekit_url": ok[handoff.LIVEKIT_URL_CONF]},
			)
		with patch.dict(frappe.conf, {**ok, handoff.LIVEKIT_URL_CONF: "http://insecure.example"}):
			self.assertIsNone(handoff.join_config())
		with patch.dict(frappe.conf, {**ok, handoff.HANDOFF_ENDPOINT_CONF: "ftp://nope"}):
			self.assertIsNone(handoff.join_config())


class AtomicClaimTests(HandoffTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.second = self.tickets.agent("agent2")

	def release(self, principal: Any, ticket: str, grant_id: str, label: str) -> Any:
		return http(
			"POST",
			f"{PATH}release",
			headers={**principal.auth, **self.residue.correlation(label)},
			json_body={"ticket_id": ticket, "grant_id": grant_id},
		)

	def test_a_second_staff_user_is_refused_while_the_first_holds_the_call(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		first = self.request_grant(ticket)
		refusal = self.staff(self.second, {"ticket_id": ticket})
		self.refused(refusal, 409, "handoff_claimed", handoff.CLAIMED_BY_OTHER, self.second.user)
		self.assertEqual(self.validate(first["handoff_token"], session).status, 200)
		frappe.db.rollback()
		self.assertEqual(
			frappe.get_all(GRANT, filters={"ticket": ticket, "status": "pending"}, pluck="name"),
			[first["grant_id"]],
		)

	def test_a_second_warm_transfer_of_the_call_supersedes_the_first_grant(self) -> None:
		"""The call's escalation count is per CALL (desk-methods.md section 4): a second warm transfer on another ticket is
		escalation 2, so staff A's grant of escalation 1 is superseded and can neither be validated nor completed, while
		staff B claims escalation 2. Never two usable grants for the one call."""
		session = self.new_session()
		first_ticket = self.escalate(session)  # escalation 1, activated
		held = self.request_grant(first_ticket)  # staff A holds escalation 1
		second_ticket = self.escalate(session)  # escalation 2, activated
		self.assertNotEqual(first_ticket, second_ticket)
		self.assertEqual(self.ticket_status(second_ticket), "requested")
		self.refused(self.validate(held["handoff_token"], session), 403, "policy_refused", handoff.GRANT_SUPERSEDED)
		self.refused(
			self.complete(held["handoff_token"], self.agent.user, session),
			403,
			"policy_refused",
			handoff.GRANT_SUPERSEDED,
		)
		self.assertEqual(self.ticket_status(first_ticket), "requested")
		second_grant = self.request_grant(second_ticket, self.second)  # staff B claims escalation 2
		self.assertTrue(second_grant["handoff_token"])
		self.committed(self.complete(second_grant["handoff_token"], self.second.user, session))
		self.assertEqual(self.ticket_status(second_ticket), "transferred")
		self.assertEqual(self.ticket_status(first_ticket), "requested")

	def test_a_released_grant_lets_the_next_eligible_staff_user_claim(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		held = self.request_grant(ticket)
		released = self.release(self.agent, ticket, held["grant_id"], "rel")
		self.assertEqual(released.status, 200, released.body)
		self.assertEqual(released.message["data"]["released"], 1)
		second = self.request_grant(ticket, self.second)
		self.assertTrue(second["handoff_token"])

	def test_a_late_release_from_one_tab_never_revokes_the_newer_grant_of_another_tab(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		tab_one = self.request_grant(ticket)
		tab_two = self.request_grant(ticket)  # the same user in a second tab: supersedes the first grant
		self.assertNotEqual(tab_one["grant_id"], tab_two["grant_id"])
		late = self.release(self.agent, ticket, tab_one["grant_id"], "late")  # tab one's delayed cleanup
		self.assertEqual(late.status, 200, late.body)
		self.assertEqual(late.message["data"]["released"], 0)  # an audited no-op
		self.assertEqual(self.validate(tab_two["handoff_token"], session).status, 200)
		self.assertEqual(self.grant_row(tab_two["grant_id"]).status, "pending")
		own = self.release(self.agent, ticket, tab_two["grant_id"], "own")  # tab two releases its own
		self.assertEqual(own.message["data"]["released"], 1)
		self.assertEqual(self.grant_row(tab_two["grant_id"]).status, "revoked")

	def test_a_grant_of_an_earlier_call_on_a_reused_ticket_does_not_block_the_new_call(self) -> None:
		first_session = self.new_session()
		ticket = self.escalate(first_session)
		old = self.request_grant(ticket)  # still pending from the earlier call
		second_session = self.new_session()
		frappe.db.rollback()
		pending = handoff.pending_handoff(ticket)
		# The ticket's pending handoff now belongs to the new call (an escalate with ``existing_ticket_id``
		# from a new session makes exactly this the latest escalate operation).
		second_name = self.session_name(second_session)
		moved = (second_name, pending[1], pending[2])
		# S1-9: a grant is issued only for an escalation the client names that is join-eligible (desk-methods.md
		# section 4), so the ticket must be owned and activated by the new call's escalation 1, which the client
		# names with that call's key (the ticket's own handoff key still names the earlier call here).
		second_key = handoff.call_key_of(second_name)
		escalation_key = handoff.escalation_key_of(second_key, 1)
		with ticket_guard.ai_ticket_write():
			frappe.db.set_value(
				"HD Ticket",
				ticket,
				{"acc_handoff_key": escalation_key, "acc_call_live": 1, "acc_call_live_key": escalation_key},
				update_modified=False,
			)
		frappe.db.commit()
		with (
			patch.object(handoff, "pending_handoff", return_value=moved),
			patch.object(handoff, "escalation_number", return_value=1),
		):
			response = self.staff(self.second, {"ticket_id": ticket, "call_key": second_key, "n": 1})
		self.assertEqual(response.status, 200, response.body)
		fresh = response.message["data"]
		self.assertTrue(fresh["handoff_token"])
		self.assertEqual(self.grant_row(fresh["grant_id"]).session, self.session_name(second_session))
		self.assertEqual(self.grant_row(old["grant_id"]).status, "pending")  # untouched, unusable, expires
		self.refused(
			self.validate(old["handoff_token"], second_session), 403, "policy_refused", handoff.GRANT_NOT_FOUND
		)

	def test_release_never_touches_another_users_grant(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		first = self.request_grant(ticket)
		other = self.release(self.second, ticket, first["grant_id"], "rel2")
		self.assertEqual(other.status, 200, other.body)
		self.assertEqual(other.message["data"]["released"], 0)
		self.assertEqual(self.validate(first["handoff_token"], session).status, 200)

	def test_release_is_refused_to_a_non_staff_user_and_audited(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		manager = self.residue.user("mgr2", ["System Manager"])
		response = self.release(manager, ticket, unique("grant"), "rel3")
		self.refused(response, 403, "forbidden", "role_missing", manager.user)

	def test_an_expired_grant_does_not_block_the_next_staff_user(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		first = self.request_grant(ticket)
		self.expire(first["grant_id"])
		self.assertEqual(self.request_grant(ticket, self.second)["ticket_id"], ticket)

	def test_concurrent_claims_leave_exactly_one_holder(self) -> None:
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

		with patch.object(handoff_api, "rfc3339", park_first_issuer):
			first_thread, first_box = start_http(
				"POST",
				f"{PATH}request_grant",
				headers={**self.agent.auth, **self.residue.correlation("claim-1")},
				json_body={"ticket_id": ticket, **self.escalation_of(ticket)},
			)
			self.assertTrue(reached.wait(60), "the first claim never reached its parking point")
			second_thread, second_box = start_http(
				"POST",
				f"{PATH}request_grant",
				headers={**self.second.auth, **self.residue.correlation("claim-2")},
				json_body={"ticket_id": ticket, **self.escalation_of(ticket)},
			)
			wait_for_lock_waiter("%tabAI Session%FOR UPDATE%")
			release.set()
			first = finish(first_thread, first_box)
			second = finish(second_thread, second_box)
		statuses = sorted([first.status, second.status])
		self.assertEqual(statuses, [200, 409], (first.body, second.body))
		winner = first if first.status == 200 else second
		self.assertEqual(self.validate(winner.message["data"]["handoff_token"], session).status, 200)
		frappe.db.rollback()
		self.assertEqual(len(frappe.get_all(GRANT, filters={"ticket": ticket, "status": "pending"})), 1)


class TokenScopeTests(HandoffTestCase):
	def test_the_grant_lives_five_minutes_and_validates_to_the_one_staff_identity(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		grant = self.request_grant(ticket)
		row = self.grant_row(grant["grant_id"])
		lifetime = get_datetime(row.expires_at) - get_datetime(row.creation)
		self.assertGreater(lifetime.total_seconds(), 4 * 60 + 55)
		self.assertLessEqual(lifetime.total_seconds(), 5 * 60 + 5)
		checked = self.validate(grant["handoff_token"], session)
		self.assertEqual(checked.message["data"]["staff_user"], self.agent.user)
		self.assertEqual(checked.message["data"]["ticket_id"], ticket)


class JoinViewTests(HandoffTestCase):
	def tearDown(self) -> None:
		frappe.set_user("Administrator")
		super().tearDown()

	def test_the_join_view_is_empty_for_a_non_staff_user_and_for_no_pending_call(self) -> None:
		session = self.new_session()
		ticket = self.escalate(session)
		manager = self.residue.user("mgr3", ["System Manager"])  # created before the session user changes
		frappe.set_user(self.agent.user)
		view = handoff.join_view(ticket)
		self.assertIsNotNone(view)
		self.assertEqual(view["ticket_id"], ticket)
		self.assertNotIn("handoff_token", view)
		frappe.set_user(manager.user)
		self.assertIsNone(handoff.join_view(ticket))
		frappe.set_user(self.agent.user)
		self.assertIsNone(handoff.join_view(unique("no-such-ticket")))
