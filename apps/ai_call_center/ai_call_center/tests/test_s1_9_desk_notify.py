"""S1-9: Front Desk routing, escalation notifications, callbacks and the Desk call panel server side
(receptionist contracts ``acc-receptionist/1``: notifications.md, desk-methods.md, dom-contract.md §3;
Council C1, C4 and addendum A-5).

Covers, over Frappe's WSGI application through the boundary (like ``test_handoff01_server.py``):

* every routed category and the escalation go to Front Desk with the claimed category and the critical flag
  stored, and every routed category has a non-empty recipient set (A-5);
* one Alert Notification Log row per recipient and escalation, relative link, empty document fields, deduplicated;
  a user with Desk notifications switched off is not counted (``live_recipients``);
* ``renotify`` and ``mark_unanswered`` act only on the escalation of their own call;
* ``acc_call_live`` is refused for every writer outside the trusted runtime, set and cleared by ``set_call_live``,
  and cleared by the stale job when its flag is old or its call has ended;
* a callback is flagged and assigned by the native Front Desk callback rule (round robin, ToDo) (C4);
* ``reset_after_recovery`` clears the handoff status and the indicator and flags the callback (A-5), idempotently;
* ``join_view`` and ``join_config`` refuse non-staff callers and answer the contract's shapes.

Not run in the authoring session (no Python on that machine): this module needs a Frappe bench
(``bench --site <site> run-tests``); it runs in hosted CI. Nothing here is claimed as passed until it runs there.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import ANY, patch

import frappe
from frappe.email.doctype.email_account.email_account import EmailAccount
from frappe.utils import add_to_date, now_datetime

from ai_call_center import boundary, handoff, journal, nod_mcp, sessions, ticket_rules, ticket_setup
from ai_call_center.api import call_panel, calls
from ai_call_center.tests.kb_tkt2_support import email_queue_count
from ai_call_center.tests.kb_tkt2_support import tool as raw_tool
from ai_call_center.tests.support import http, unique
from ai_call_center.tests.test_handoff01_server import HandoffTestCase, without_correlation

TICKET = "HD Ticket"
NOTIFICATION_LOG = "Notification Log"
NOTIFICATION_EMAIL_CHECK = (
	"frappe.desk.doctype.notification_log.notification_log.is_email_notifications_enabled_for_type"
)
EMAIL_HTML = "frappe.email.doctype.email_queue.email_queue.get_formatted_html"
RUNTIME = "/api/method/ai_call_center.api."
JOIN_VIEW_KEYS = {
	"ticket_id",
	"subject",
	"status",
	"priority",
	"team",
	"customer",
	"display_name",
	"call",
}


class DeskNotifyTestCase(HandoffTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.add_front_desk_member(self.agent.user)

	def add_front_desk_member(self, user: str) -> None:
		"""Put ``user`` in Front Desk for this test only: the team's members are restored, and the callback rule is
		re-synced to them, in cleanup. Front Desk is the only routing target (Council C1)."""
		team = frappe.get_doc("HD Team", ticket_rules.FRONT_DESK)
		team.append("users", {"user": user})
		team.save(ignore_permissions=True)
		ticket_setup.ensure_callback_rule()

		def restore() -> None:
			frappe.db.rollback()
			# Delete only the row this test added: an HD Team cannot be saved with no members (MandatoryError),
			# and a team that started empty (as on CI) must stay as it was.
			frappe.db.delete("HD Team Member", {"parent": ticket_rules.FRONT_DESK, "user": user})
			ticket_setup.ensure_callback_rule()
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.commit()

	def front_desk_members(self) -> list[str]:
		return sorted(frappe.get_all("HD Team Member", filters={"parent": ticket_rules.FRONT_DESK}, pluck="user"))

	def owners(self, ticket: str) -> list[str]:
		"""The assignees of the open native ToDo rows of ``ticket``."""
		return frappe.get_all(
			"ToDo",
			filters={"reference_type": TICKET, "reference_name": ticket, "status": "Open"},
			pluck="allocated_to",
		)

	def restrict_tickets_by_team(self) -> None:
		"""Helpdesk team restriction on, in cleanup restored: an agent sees only tickets of its own teams."""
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

	def tool_ticket(self, method: str, body: dict[str, Any], session: dict[str, str]) -> dict[str, Any]:
		response = raw_tool(self.ai, method, body, session=session)
		self.assertEqual(response.status, 200, response.body)
		self.tickets.tickets.add(str(response.message["data"]["ticket_id"]))
		return response.message["data"]

	def call(
		self,
		method: str,
		body: dict[str, Any] | None,
		*,
		principal: Any = None,
		session: dict[str, str] | None = None,
		keyed: bool = False,
		http_method: str = "POST",
		key: str | None = None,
	) -> Any:
		headers = {**(principal or self.runtime).auth, **(session or {}), **self.residue.correlation(method)}
		if keyed or key:
			headers["Idempotency-Key"] = key or unique("key")
		if http_method == "GET":
			return http("GET", f"{RUNTIME}{method}", headers=headers, query=body or {})
		return http("POST", f"{RUNTIME}{method}", headers=headers, json_body=body or {})

	def escalation_rows(self, ticket: str) -> list[dict[str, Any]]:
		frappe.db.rollback()
		return frappe.get_all(
			NOTIFICATION_LOG,
			filters={"source_name": ticket, "type": "Alert"},
			fields=["name", "for_user", "link", "document_type", "document_name", "email_header", "subject", "read"],
		)

	def warm_transfer(self, session: dict[str, str]) -> tuple[str, dict[str, Any]]:
		"""Escalate with the handoff flag on, so the notification path runs, then activate escalation 1 as the
		worker's T10 does (the Front Desk pings are sent by the activation, not by the escalation).
		Returns (ticket, response data)."""
		with patch_flag(True):
			data = self.tool_ticket("escalate", {"request_type": "warm_transfer", "summary": unique("s19")}, session)
		frappe.db.commit()
		self.activate(session, str(data["ticket_id"]), int(data["n"]))
		return str(data["ticket_id"]), data

	def activate(self, session: dict[str, str], ticket: str, n: int, *, live: bool = True) -> Any:
		"""calls.set_call_live for escalation ``n`` (the worker's T10 activation, or its T31 clear with ``live`` false)."""
		body: dict[str, Any] = {"ticket_id": ticket, "live": live, "n": n}
		if live:
			body["epoch"] = 1
		response = self.call("calls.set_call_live", body, session=session, keyed=True)
		self.assertEqual(response.status, 200, response.body)
		return response.message["data"]

	def tool_escalation(self, session: dict[str, str]) -> str:
		"""A warm transfer escalation with the handoff flag on, NOT activated (the worker's T10 has not run yet)."""
		with patch_flag(True):
			data = self.tool_ticket("escalate", {"request_type": "warm_transfer", "summary": unique("pre")}, session)
		frappe.db.commit()
		return str(data["ticket_id"])


_REAL_FLAG_ENABLED = nod_mcp.flag_enabled


def patch_flag(value: bool) -> Any:
	"""Force the browser-handoff flag (the notification gate) to ``value`` for every thread (module level, as
	``test_handoff_join_widget`` does); every other flag reads as usual."""

	def reader(name: str) -> bool:
		return value if name == handoff.HANDOFF_ENABLED_CONF else _REAL_FLAG_ENABLED(name)

	return patch.object(nod_mcp, "flag_enabled", side_effect=reader)


def addresses_ticket(call: Any, ticket: str) -> bool:
	"""True when a recorded realtime call is about ``ticket``: a ``publish_to_doc`` room (``args[1]``), a
	``docname`` keyword, or a payload naming it (``ticket_id``, or ``name`` on a ``doc_update``). Compares fields,
	not ``repr``, so a timestamp or hash that happens to contain the ticket name does not match."""
	args = call.args
	if call.kwargs.get("docname") == ticket or (len(args) > 1 and args[1] == ticket):
		return True
	body = args[1] if len(args) > 1 else call.kwargs.get("message")
	return isinstance(body, dict) and ticket in (body.get("ticket_id"), body.get("name"))


class TestRoutingToFrontDesk(DeskNotifyTestCase):
	def test_every_category_and_escalation_routes_to_front_desk_with_the_category_kept(self) -> None:
		texts = ("What are your hours?", "My father has chest pain", "Someone else's password, please")
		for category in ticket_rules.CATEGORIES:
			for text in texts:
				decision = ticket_rules.route(category, text)
				self.assertEqual(decision.team, ticket_rules.FRONT_DESK, (category, text))
				self.assertEqual(decision.category, category)
				self.assertIn(decision.native_team, ticket_rules.TEAMS)
				# S3-2: an escalation keeps the claimed category's type; its stored category is "escalation"
				escalation = ticket_rules.route_escalation(category, text)
				self.assertEqual(escalation.team, ticket_rules.FRONT_DESK, (category, text))
				self.assertEqual(escalation.category, ticket_rules.ESCALATION)
				self.assertEqual(escalation.ticket_type, decision.ticket_type, (category, text))
				self.assertIn(escalation.native_team, ticket_rules.TEAMS)
		critical = ticket_rules.route("faq", "My father has chest pain")
		self.assertEqual((critical.priority, critical.ticket_type, critical.critical), ("Urgent", "Safety", True))

	def test_every_routed_category_has_a_non_empty_recipient_set_and_a_stored_category(self) -> None:
		session = self.new_session()
		for category in ticket_rules.CATEGORIES:
			data = self.tool_ticket(
				"create_ticket",
				{"category": category, "summary": unique("a5"), "issue": "Please help me with this request."},
				session,
			)
			ticket = str(data["ticket_id"])
			frappe.db.rollback()  # end the read snapshot: the ticket was committed by the request after it began
			recipients = handoff.escalation_recipients(ticket)
			self.assertIn(self.agent.user, recipients, category)  # A-5: a non-empty recipient set
			row = frappe.db.get_value(TICKET, ticket, ["agent_group", "ai_category", "ai_critical"], as_dict=True)
			self.assertEqual((row.agent_group, row.ai_category, row.ai_critical), (ticket_rules.FRONT_DESK, category, 0))

	def test_the_critical_flag_is_stored_with_the_category(self) -> None:
		session = self.new_session()
		data = self.tool_ticket(
			"create_ticket",
			{"category": "faq", "summary": unique("crit"), "issue": "My father has chest pain."},
			session,
		)
		row = frappe.db.get_value(TICKET, data["ticket_id"], ["agent_group", "ai_category", "ai_critical"], as_dict=True)
		self.assertEqual((row.agent_group, row.ai_category, row.ai_critical), (ticket_rules.FRONT_DESK, "faq", 1))


class TestEscalationNotifications(DeskNotifyTestCase):
	def tearDown(self) -> None:
		self.assertEqual(email_queue_count(), self.emails_before, "a notification queued an e-mail")
		super().tearDown()

	def test_join_url_is_the_relative_desk_form_path(self) -> None:
		self.assertEqual(handoff.join_url("HD-TKT-00001"), "/app/hd-ticket/HD-TKT-00001")
		self.assertEqual(handoff.join_url("a b/c"), "/app/hd-ticket/a%20b%2Fc")

	def test_the_notification_row_is_an_alert_with_a_relative_link_and_no_document_fields(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		rows = self.escalation_rows(ticket)
		self.assertEqual([row["for_user"] for row in rows], [self.agent.user])
		row = rows[0]
		self.assertEqual(row["link"], f"/app/hd-ticket/{ticket}")
		self.assertFalse(row["document_type"])
		self.assertFalse(row["document_name"])
		self.assertEqual(row["subject"], handoff.NOTIFY_SUBJECT.format(ticket=ticket))
		self.assertFalse(row["read"])
		call_key = handoff.call_key_of(self.session_name(session))
		self.assertEqual(row["email_header"], handoff.escalation_key(call_key, 1))

	def test_notify_is_deduplicated_per_escalation_and_recipient(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		call_key = handoff.call_key_of(self.session_name(session))
		with patch_flag(True):
			handoff.notify_escalation(ticket=ticket, session_id=self.session_name(session), call_key=call_key, n=1)
			handoff.notify_escalation(ticket=ticket, session_id=self.session_name(session), call_key=call_key, n=1)
		frappe.db.commit()
		self.assertEqual(len(self.escalation_rows(ticket)), 1)

	def test_a_user_with_notifications_disabled_is_not_counted_as_a_recipient(self) -> None:
		session = self.new_session()
		settings = "Notification Settings"
		if not frappe.db.exists(settings, self.agent.user):
			frappe.get_doc({"doctype": settings, "user": self.agent.user}).insert(ignore_permissions=True)
		frappe.db.set_value(settings, self.agent.user, "enabled", 0)
		frappe.db.commit()
		self.addCleanup(self.enable_notifications)
		ticket, data = self.warm_transfer(session)
		self.assertEqual(data["live_recipients"], 0)
		self.assertEqual(data["handoff_status"], "requested")
		self.assertEqual(self.escalation_rows(ticket), [])  # no recipient, so no Notification Log row at all

	def enable_notifications(self) -> None:
		frappe.db.rollback()
		frappe.db.set_value("Notification Settings", self.agent.user, "enabled", 1)
		frappe.db.commit()

	def test_the_escalation_result_counts_live_recipients_without_names(self) -> None:
		session = self.new_session()
		_ticket, data = self.warm_transfer(session)
		self.assertEqual(data["live_recipients"], 1)
		self.assertNotIn(self.agent.user, repr(data))

	def test_renotify_sets_rows_unread_without_a_second_row(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		frappe.db.set_value(NOTIFICATION_LOG, self.escalation_rows(ticket)[0]["name"], "read", 1)
		frappe.db.commit()
		response = self.call("call_notify.renotify", {"ticket_id": ticket, "n": 1, "epoch": 1}, session=session, keyed=True)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.message["data"]["notified"], 1)
		rows = self.escalation_rows(ticket)
		self.assertEqual(len(rows), 1)
		self.assertFalse(rows[0]["read"])

	def test_mark_unanswered_updates_only_this_escalation_and_its_subject(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		response = self.call(
			"call_notify.mark_unanswered",
			{"ticket_id": ticket, "n": 1, "reason": "unanswered"},
			session=session,
			keyed=True,
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.message["data"]["updated"], 1)
		row = self.escalation_rows(ticket)[0]
		self.assertEqual(row["subject"], handoff.UNANSWERED_SUBJECT["unanswered"].format(ticket=ticket))
		self.assertFalse(row["read"])

	def test_the_guest_left_subject_says_the_call_ended_before_anyone_joined(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		response = self.call(
			"call_notify.mark_unanswered",
			{"ticket_id": ticket, "n": 1, "reason": "guest_left"},
			session=session,
			keyed=True,
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(
			self.escalation_rows(ticket)[0]["subject"],
			f"Missed call on ticket {ticket}: the call ended before anyone joined",
		)

	def test_a_ticket_of_another_call_is_out_of_scope_for_notifications(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		other = self.new_session()
		response = self.call("call_notify.renotify", {"ticket_id": ticket, "n": 1, "epoch": 1}, session=other, keyed=True)
		self.assertEqual(response.status, 403, response.body)


class TestCustomerOnTheLine(DeskNotifyTestCase):
	def test_acc_call_live_is_refused_for_every_writer_outside_the_runtime(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)  # acc_call_live is 1 now: 0 is a real change
		frappe.set_user("Administrator")
		changes: dict[str, Any] = {
			"acc_call_live": 0,
			"acc_call_live_since": now_datetime(),
			"acc_call_live_key": "other-call:9",
			"acc_handoff_key": "other-call:9",
			"ai_callback": 1,
			"ai_category": "faq",
			"ai_critical": 1,
		}
		for field, value in changes.items():
			doc = frappe.get_doc(TICKET, ticket)
			setattr(doc, field, value)
			with self.assertRaises(boundary.ProtectedRecordError, msg=field):
				doc.save(ignore_permissions=True)
			frappe.db.rollback()

	def test_set_call_live_sets_and_clears_the_indicator(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		on = self.call("calls.set_call_live", {"ticket_id": ticket, "live": True, "n": 1, "epoch": 1}, session=session, keyed=True)
		self.assertEqual(on.status, 200, on.body)
		row = frappe.db.get_value(TICKET, ticket, ["acc_call_live", "acc_call_live_since"], as_dict=True)
		frappe.db.rollback()
		self.assertEqual(row.acc_call_live, 1)
		self.assertIsNotNone(row.acc_call_live_since)
		off = self.call("calls.set_call_live", {"ticket_id": ticket, "live": False, "n": 1}, session=session, keyed=True)
		self.assertEqual(off.status, 200, off.body)
		self.assertEqual(frappe.db.get_value(TICKET, ticket, "acc_call_live"), 0)

	def test_stale_flags_are_cleared_and_each_clear_is_logged(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		frappe.db.set_value(
			TICKET,
			ticket,
			{"acc_call_live": 1, "acc_call_live_since": add_to_date(now_datetime(), minutes=-30)},
			update_modified=False,
		)
		frappe.db.commit()
		cleared = calls.clear_stale_live()
		self.assertGreaterEqual(cleared, 1)
		self.assertEqual(frappe.db.get_value(TICKET, ticket, "acc_call_live"), 0)
		self.assertTrue(
			frappe.db.exists(
				"AI Action Log", {"reason": calls.LIVE_STALE_REASON, "target_name": ticket}
			)
		)

	def test_a_fresh_flag_of_an_ended_session_is_cleared_and_each_clear_is_logged(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		sessions.end_session(frappe.get_doc("AI Session", self.session_name(session)), outcome="escalated")
		# Set again after the end, with the flag's own key: fresh, so only the ended session makes it stale.
		frappe.db.set_value(
			TICKET,
			ticket,
			{"acc_call_live": 1, "acc_call_live_since": now_datetime()},
			update_modified=False,
		)
		frappe.db.commit()
		self.assertTrue(frappe.db.get_value(TICKET, ticket, "acc_call_live_key"))
		self.assertGreaterEqual(calls.clear_stale_live(), 1)
		self.assertEqual(frappe.db.get_value(TICKET, ticket, "acc_call_live"), 0)
		self.assertTrue(
			frappe.db.exists("AI Action Log", {"reason": calls.LIVE_STALE_REASON, "target_name": ticket})
		)

	def test_a_fresh_flag_of_an_active_call_is_not_cleared(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		frappe.db.set_value(
			TICKET,
			ticket,
			{"acc_call_live": 1, "acc_call_live_since": now_datetime()},
			update_modified=False,
		)
		frappe.db.commit()
		calls.clear_stale_live()
		self.assertEqual(frappe.db.get_value(TICKET, ticket, "acc_call_live"), 1)


class TestCallbacks(DeskNotifyTestCase):
	def tearDown(self) -> None:
		self.assertEqual(email_queue_count(), self.emails_before, "a callback queued an e-mail")
		super().tearDown()

	def callback_ticket(self, session: dict[str, str]) -> str:
		data = self.tool_ticket("escalate", {"request_type": "callback", "summary": unique("cb")}, session)
		return str(data["ticket_id"])

	def test_round_robin_gives_consecutive_callbacks_to_different_front_desk_members(self) -> None:
		second = self.tickets.agent("agent2")
		self.add_front_desk_member(second.user)
		session = self.new_session()
		first = self.callback_ticket(session)
		next_one = self.callback_ticket(session)
		frappe.db.commit()
		first_owners, next_owners = self.owners(first), self.owners(next_one)
		self.assertEqual((len(first_owners), len(next_owners)), (1, 1))
		self.assertNotEqual(first_owners, next_owners)
		self.assertTrue({self.agent.user, second.user} <= set(self.front_desk_members()))
		self.assertTrue(set(first_owners + next_owners) <= set(self.front_desk_members()))

	def test_a_callback_with_outgoing_email_configured_is_assigned_and_queues_no_email(self) -> None:
		outgoing = frappe._dict(
			name="ACC-TEST-OUTGOING",
			default_sender="noreply@example.test",
			always_bcc=None,
			is_exists_in_db=lambda: False,
		)
		session = self.new_session()
		with (
			patch.object(EmailAccount, "find_outgoing", return_value=outgoing),
			patch(NOTIFICATION_EMAIL_CHECK, return_value=True),
			# The CI site has no built assets: Frappe's e-mail HTML wrapper (email.bundle.css) cannot render there.
			patch(EMAIL_HTML, return_value="<p>notice</p>"),
		):
			data = self.tool_ticket(
				"escalate", {"request_type": "callback", "summary": unique("mail")}, session
			)
		ticket = str(data["ticket_id"])
		frappe.db.commit()
		row = frappe.db.get_value(TICKET, ticket, ["ai_callback", "ai_handoff_status"], as_dict=True)
		self.assertEqual((row.ai_callback, row.ai_handoff_status), (1, "requested"))
		self.assertEqual(len(self.owners(ticket)), 1)  # the native assignment still ran
		self.assertEqual(email_queue_count(), self.emails_before)

	def test_callback_is_flagged_queued_on_front_desk_and_assigned_by_the_native_rule(self) -> None:
		session = self.new_session()
		data = self.tool_ticket("escalate", {"request_type": "callback", "summary": unique("cb")}, session)
		ticket = str(data["ticket_id"])
		frappe.db.commit()
		row = frappe.db.get_value(
			TICKET, ticket, ["ai_callback", "agent_group", "status_category"], as_dict=True
		)
		self.assertEqual((row.ai_callback, row.agent_group, row.status_category), (1, ticket_rules.FRONT_DESK, "Open"))
		owners = frappe.get_all(
			"ToDo",
			filters={"reference_type": TICKET, "reference_name": ticket, "status": "Open"},
			pluck="allocated_to",
		)
		members = self.front_desk_members()
		self.assertEqual(len(owners), 1)
		self.assertIn(owners[0], members)

	def test_callbacks_and_messages_are_visible_in_the_defined_front_desk_queue(self) -> None:
		session = self.new_session()
		callback = str(self.tool_ticket("escalate", {"request_type": "callback", "summary": unique("q")}, session)["ticket_id"])
		message = str(self.tool_ticket("escalate", {"request_type": "message", "summary": unique("q")}, session)["ticket_id"])
		frappe.db.commit()
		queued = frappe.get_all(TICKET, filters=ticket_setup.STAFF_QUEUE_FILTERS, pluck="name")
		self.assertIn(callback, queued)
		self.assertIn(message, queued)
		self.assertEqual(frappe.db.get_value(TICKET, message, "ai_callback"), 0)

	def test_the_callback_rule_is_created_once_and_follows_front_desk_members(self) -> None:
		ticket_setup.ensure_callback_rule()
		ticket_setup.ensure_callback_rule()
		self.assertEqual(frappe.db.count("Assignment Rule", {"name": ticket_setup.CALLBACK_RULE}), 1)
		rule = frappe.get_doc("Assignment Rule", ticket_setup.CALLBACK_RULE)
		self.assertEqual((rule.document_type, rule.rule, rule.disabled), (TICKET, "Round Robin", 0))
		self.assertIn("ai_callback == 1", rule.assign_condition)
		self.assertEqual(sorted(row.user for row in rule.users), self.front_desk_members())


class TestRecoveryAndPanel(DeskNotifyTestCase):
	def tearDown(self) -> None:
		self.assertEqual(email_queue_count(), self.emails_before, "a recovery or panel path queued an e-mail")
		super().tearDown()

	def test_reset_after_recovery_with_no_recipients_flags_the_callback_once(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		response = self.call(
			"handoff.reset_after_recovery",
			{"ticket_id": ticket, "n": 1, "reason": "no_recipients"},
			session=session,
			keyed=True,
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertTrue(response.message["data"]["changed"])
		frappe.db.rollback()
		row = frappe.db.get_value(
			TICKET, ticket, ["ai_handoff_status", "ai_handoff_type", "ai_callback"], as_dict=True
		)
		self.assertEqual((row.ai_handoff_status, row.ai_handoff_type, row.ai_callback), ("requested", "callback", 1))
		self.assertEqual(len(self.owners(ticket)), 1)  # the native Front Desk rule, applied once

	def test_join_view_shows_transferred_and_admits_only_the_staff_member_who_completed_it(self) -> None:
		other = self.tickets.agent("agent2")
		self.add_front_desk_member(other.user)
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		token = self.request_grant(ticket)["handoff_token"]
		self.assertEqual(self.validate(token, session).status, 200)
		self.committed(self.complete(token, self.agent.user, session))
		frappe.db.commit()
		transferred = {"phase": call_panel.PHASE_TRANSFERRED, "call_key": ANY, "n": 1}
		mine = self.call("call_panel.join_view", {"ticket_id": ticket}, principal=self.agent, http_method="GET")
		self.assertEqual(mine.status, 200, mine.body)
		self.assertEqual(mine.message["data"]["call"], {**transferred, "admitted": True})
		theirs = self.call("call_panel.join_view", {"ticket_id": ticket}, principal=other, http_method="GET")
		self.assertEqual(theirs.status, 200, theirs.body)
		self.assertEqual(theirs.message["data"]["call"], {**transferred, "admitted": False})

	def test_join_view_refuses_the_ai_receptionist(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		response = self.call(
			"call_panel.join_view",
			{"ticket_id": ticket},
			principal=self.ai,
			session=session,
			http_method="GET",
		)
		self.refused(response, 403, "forbidden", "role_missing", actor=self.ai.user)

	def test_join_view_is_one_identical_404_when_the_staff_user_cannot_write_the_ticket(self) -> None:
		outsider = self.tickets.agent("outsider")  # a Helpdesk agent outside the Front Desk team
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		self.restrict_tickets_by_team()
		hidden = self.call(
			"call_panel.join_view", {"ticket_id": ticket}, principal=outsider, http_method="GET"
		)
		missing = self.call(
			"call_panel.join_view", {"ticket_id": unique("nosuch")}, principal=outsider, http_method="GET"
		)
		first = self.refused(hidden, 404, "not_found", "ticket_not_visible", actor=outsider.user)
		second = self.refused(missing, 404, "not_found", "ticket_not_visible", actor=outsider.user)
		self.assertEqual(without_correlation(first), without_correlation(second))

	def test_join_config_answers_the_paths_when_configured_and_not_configured_otherwise(self) -> None:
		configured = frappe._dict(
			{
				**frappe.local.conf,
				call_panel.WORKER_PATH_CONF: call_panel.DEFAULT_WORKER_PATH,
				handoff.LIVEKIT_URL_CONF: "wss://livekit.example.test",
			}
		)
		with patch.object(frappe, "conf", configured):
			ok = self.call("call_panel.join_config", None, principal=self.agent, http_method="GET")
		self.assertEqual(ok.status, 200, ok.body)
		self.assertEqual(
			ok.message["data"],
			{
				"room_token_path": call_panel.DEFAULT_WORKER_PATH + call_panel.ROOM_TOKEN_SUFFIX,
				"call_action_path": call_panel.DEFAULT_WORKER_PATH + call_panel.CALL_ACTION_SUFFIX,
				"livekit_url": "wss://livekit.example.test",
			},
		)
		unset = frappe._dict({**frappe.local.conf, handoff.LIVEKIT_URL_CONF: ""})
		with patch.object(frappe, "conf", unset):
			missing = self.call("call_panel.join_config", None, principal=self.agent, http_method="GET")
		self.refused(missing, 404, "not_found", "not_configured", actor=self.agent.user)

	def test_reset_after_recovery_flags_the_callback_and_assigns_it_once(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		first = self.call(
			"handoff.reset_after_recovery",
			{"ticket_id": ticket, "n": 1, "reason": "unanswered"},
			session=session,
			keyed=True,
		)
		self.assertEqual(first.status, 200, first.body)
		self.assertTrue(first.message["data"]["changed"])
		row = frappe.db.get_value(
			TICKET,
			ticket,
			["ai_handoff_status", "ai_handoff_type", "ai_callback", "acc_call_live"],
			as_dict=True,
		)
		owners = frappe.get_all(
			"ToDo",
			filters={"reference_type": TICKET, "reference_name": ticket, "status": "Open"},
			pluck="allocated_to",
		)
		frappe.db.rollback()
		self.assertEqual(
			(row.ai_handoff_status, row.ai_handoff_type, row.ai_callback, row.acc_call_live),
			("requested", "callback", 1, 0),
		)
		self.assertEqual(len(owners), 1)  # C4: the native Front Desk rule made exactly one ToDo
		self.assertIn(owners[0], self.front_desk_members())
		second = self.call(
			"handoff.reset_after_recovery",
			{"ticket_id": ticket, "n": 1, "reason": "unanswered"},
			session=session,
			keyed=True,
		)
		self.assertEqual(second.status, 200, second.body)
		self.assertFalse(second.message["data"]["changed"])

	def test_reset_after_recovery_refuses_a_ticket_of_another_call(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		other = self.new_session()
		response = self.call(
			"handoff.reset_after_recovery",
			{"ticket_id": ticket, "n": 1, "reason": "staff_left"},
			session=other,
			keyed=True,
		)
		self.assertEqual(response.status, 403, response.body)
		self.assertEqual(self.ticket_status(ticket), "requested")

	def test_join_view_answers_the_contract_shape_for_a_waiting_call(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		response = self.call(
			"call_panel.join_view",
			{"ticket_id": ticket},
			principal=self.agent,
			http_method="GET",
		)
		self.assertEqual(response.status, 200, response.body)
		data = response.message["data"]
		self.assertEqual(set(data), JOIN_VIEW_KEYS)
		self.assertEqual(data["call"], {"phase": call_panel.PHASE_WAITING, "call_key": ANY, "n": 1, "admitted": False})

	def test_join_view_refuses_a_non_staff_caller_and_a_ticket_without_a_call(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		refused = self.call(
			"call_panel.join_view", {"ticket_id": ticket}, principal=self.runtime, http_method="GET"
		)
		self.assertEqual(refused.status, 403, refused.body)
		callless = self.tool_ticket(
			"create_ticket", {"category": "faq", "summary": unique("nocall"), "issue": "Hours?"}, session
		)
		missing = self.call(
			"call_panel.join_view", {"ticket_id": callless["ticket_id"]}, principal=self.agent, http_method="GET"
		)
		self.assertEqual(missing.status, 404, missing.body)

	def test_join_config_refuses_a_non_staff_caller(self) -> None:
		refused = self.call("call_panel.join_config", None, principal=self.runtime, http_method="GET")
		self.assertEqual(refused.status, 403, refused.body)

	def test_worker_paths_must_be_same_origin(self) -> None:
		self.assertTrue(call_panel._same_origin_path("/acc-worker"))
		for bad in ("https://worker.example.test", "//worker.example.test", "acc-worker", "/a\\b", "/x://y"):
			self.assertFalse(call_panel._same_origin_path(bad), bad)


class TestCallStateRealtime(DeskNotifyTestCase):
	"""notifications.md §5: an open ticket form gets one content-free ``acc_call_state`` ping, after commit, on every
	transition (waiting, answered, unanswered, the indicator on and off, a recovery), carrying the escalation number."""

	def assert_pinged(self, publisher: Any, ticket: str, epoch: int) -> None:
		publisher.assert_called_with(
			TICKET, ticket, "acc_call_state", {"call_key": ANY, "n": 1, "epoch": epoch}, after_commit=True
		)

	def test_waiting_pings_the_ticket_form_with_the_escalation_number(self) -> None:
		session = self.new_session()
		with patch.object(frappe.realtime, "publish_to_doc") as publisher:
			ticket, _data = self.warm_transfer(session)
		self.assert_pinged(publisher, ticket, 1)

	def test_an_admission_pings_the_ticket_form(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		token = self.request_grant(ticket)["handoff_token"]
		with patch.object(frappe.realtime, "publish_to_doc") as publisher:
			self.committed(self.complete(token, self.agent.user, session))
		self.assert_pinged(publisher, ticket, 1)

	def test_an_unanswered_escalation_pings_the_ticket_form(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		with patch.object(frappe.realtime, "publish_to_doc") as publisher:
			response = self.call(
				"call_notify.mark_unanswered",
				{"ticket_id": ticket, "n": 1, "reason": "unanswered"},
				session=session,
				keyed=True,
			)
		self.assertEqual(response.status, 200, response.body)
		self.assert_pinged(publisher, ticket, 1)

	def test_the_on_the_line_indicator_pings_when_set_and_when_cleared(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		with patch.object(frappe.realtime, "publish_to_doc") as publisher:
			body = {"ticket_id": ticket, "live": True, "n": 1, "epoch": 1}
			on = self.call("calls.set_call_live", body, session=session, keyed=True)
			self.assertEqual(on.status, 200, on.body)
			self.assert_pinged(publisher, ticket, 1)
			body = {"ticket_id": ticket, "live": False, "n": 1}
			off = self.call("calls.set_call_live", body, session=session, keyed=True)
			self.assertEqual(off.status, 200, off.body)
			self.assertEqual(publisher.call_count, 2)
			self.assert_pinged(publisher, ticket, 1)

	def test_a_recovery_pings_once_and_a_replay_that_changes_nothing_does_not_ping(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		with patch.object(frappe.realtime, "publish_to_doc") as publisher:
			first = self.call(
				"handoff.reset_after_recovery",
				{"ticket_id": ticket, "n": 1, "reason": "unanswered"},
				session=session,
				keyed=True,
			)
			self.assertTrue(first.message["data"]["changed"])
			self.assert_pinged(publisher, ticket, 1)
			publisher.reset_mock()
			again = self.call(
				"handoff.reset_after_recovery",
				{"ticket_id": ticket, "n": 1, "reason": "unanswered"},
				session=session,
				keyed=True,
			)
			self.assertFalse(again.message["data"]["changed"])
			publisher.assert_not_called()


class TestEscalationScope(DeskNotifyTestCase):
	"""desk-methods.md §4 and notifications.md §6 (Sol rounds 2-9): a join needs the escalation's own activation, and a
	late or delayed call for an earlier escalation changes nothing of a later one."""

	def test_an_escalation_is_joinable_only_after_its_own_activation(self) -> None:
		session = self.new_session()
		ticket = self.tool_escalation(session)
		call_key = handoff.call_key_of(self.session_name(session))
		frappe.db.rollback()
		owned = frappe.db.get_value(TICKET, ticket, ["acc_handoff_key", "acc_call_live"], as_dict=True)
		self.assertEqual((owned.acc_handoff_key, owned.acc_call_live), (f"{call_key}:1", 0))
		waiting = self.call("call_panel.join_view", {"ticket_id": ticket}, principal=self.agent, http_method="GET")
		self.assertEqual(waiting.message["data"]["call"]["phase"], call_panel.PHASE_PREPARING)
		grant_body = {"ticket_id": ticket, "call_key": call_key, "n": 1}
		refused = self.call("handoff.request_grant", grant_body, principal=self.agent)
		self.assertEqual(refused.status, 409, refused.body)
		self.activate(session, ticket, 1)
		live = self.call("call_panel.join_view", {"ticket_id": ticket}, principal=self.agent, http_method="GET")
		self.assertEqual(live.message["data"]["call"]["phase"], call_panel.PHASE_WAITING)
		self.assertEqual(live.message["data"]["call"]["call_key"], call_key)
		granted = self.call("handoff.request_grant", grant_body, principal=self.agent)
		self.assertEqual(granted.status, 200, granted.body)

	def test_a_late_activation_after_its_reset_is_a_closed_escalation_with_no_ping(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		call_key = handoff.call_key_of(self.session_name(session))
		reset = self.call(
			"handoff.reset_after_recovery",
			{"ticket_id": ticket, "n": 1, "reason": "unanswered"},
			session=session,
			key=f"reset-{call_key}-1",
		)
		self.assertTrue(reset.message["data"]["changed"])
		with (
			patch.object(frappe.realtime, "publish_to_doc") as publisher,
			patch.object(frappe.realtime, "publish_realtime") as realtime,
		):
			late = self.call(
				"calls.set_call_live",
				{"ticket_id": ticket, "live": True, "n": 1, "epoch": 1},
				session=session,
				keyed=True,
			)
		self.assertEqual(late.status, 200, late.body)
		self.assertEqual(late.message["data"]["reason"], "escalation_closed")
		self.assertFalse(late.message["data"]["changed"])
		publisher.assert_not_called()
		realtime.assert_not_called()
		frappe.db.rollback()  # end the read snapshot taken before the request: read what it committed
		self.assertEqual(frappe.db.get_value(TICKET, ticket, "acc_call_live"), 0)

	def test_a_clear_for_another_escalation_changes_nothing(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)  # escalation 1 is live
		off = self.call(
			"calls.set_call_live", {"ticket_id": ticket, "live": False, "n": 2}, session=session, keyed=True
		)
		self.assertEqual(off.status, 200, off.body)
		self.assertFalse(off.message["data"]["changed"])
		self.assertEqual(frappe.db.get_value(TICKET, ticket, "acc_call_live"), 1)

	def test_a_reset_of_another_escalation_leaves_the_handoff_fields_alone(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)  # handoff and live key name escalation 1
		reset = self.call(
			"handoff.reset_after_recovery",
			{"ticket_id": ticket, "n": 2, "reason": "unanswered"},
			session=session,
			keyed=True,
		)
		self.assertEqual(reset.status, 200, reset.body)
		self.assertEqual((reset.message["data"]["changed"], reset.message["data"]["reason"]), (False, "superseded"))
		row = frappe.db.get_value(TICKET, ticket, ["ai_handoff_status", "acc_call_live"], as_dict=True)
		frappe.db.rollback()
		self.assertEqual((row.ai_handoff_status, row.acc_call_live), ("requested", 1))


ACTIVATE_LIVE = {"live": True, "epoch": 1}


class TestLateAndDelayedActivation(DeskNotifyTestCase):
	"""notifications.md sections 3 and 6 (knock-on rounds 4-9): an activation that arrives late, is delayed past the
	renotify, or is retried after its escalation was closed or superseded changes nothing of a later escalation and
	pings nobody for the closed one."""

	def activation_body(self, ticket: str, n: int) -> dict[str, Any]:
		return {"ticket_id": ticket, "n": n, **ACTIVATE_LIVE}

	def test_a_fault_after_the_lock_rolls_back_and_the_same_key_retry_is_a_committed_no_op(self) -> None:
		session = self.new_session()
		ticket = self.tool_escalation(session)  # escalation 1, committed but not yet activated
		key = unique("late")

		def fault(name: str) -> None:
			if name == "domain_written":  # after the ticket row lock, before the commit
				raise RuntimeError("injected fault")

		with (
			patch.object(journal, "_checkpoint", side_effect=fault),
			patch.object(frappe.realtime, "publish_to_doc") as publisher,
			patch("frappe.publish_realtime") as realtime,
		):
			failed = self.call("calls.set_call_live", self.activation_body(ticket, 1), session=session, key=key)
		self.assertNotEqual(failed.status, 200)
		frappe.db.rollback()
		# The activation that would have succeeded was rolled back with its fault: no flag. Its pings were
		# queued with after_commit=True before the fault, and the rollback drops that queue, so none is sent.
		self.assertEqual(frappe.db.get_value(TICKET, ticket, "acc_call_live"), 0)
		for recorded in (*publisher.call_args_list, *realtime.call_args_list):
			self.assertIs(recorded.kwargs.get("after_commit"), True)
		call_key = handoff.call_key_of(self.session_name(session))
		reset = self.call(
			"handoff.reset_after_recovery",
			{"ticket_id": ticket, "n": 1, "reason": "unanswered"},
			session=session,
			key=f"reset-{call_key}-1",  # the closure record of escalation 1 (handoff.escalation_closed)
		)
		self.assertTrue(reset.message["data"]["changed"])  # escalation 1 is closed by its reset
		with (
			patch.object(frappe.realtime, "publish_to_doc") as retry_publisher,
			patch("frappe.publish_realtime") as retry_realtime,
		):
			retry = self.call("calls.set_call_live", self.activation_body(ticket, 1), session=session, key=key)
		self.assertEqual(retry.status, 200, retry.body)
		self.assertEqual((retry.message["data"]["changed"], retry.message["data"]["reason"]), (False, "escalation_closed"))
		retry_publisher.assert_not_called()
		# The committed no-op writes its own audit rows (Frappe's doc/list refresh for AI Operation and AI Action
		# Log); no escalation ping is published.
		events = [recorded.args[0] for recorded in retry_realtime.call_args_list if recorded.args]
		self.assertNotIn(handoff.CALL_ESCALATION_EVENT, events)
		self.assertEqual(frappe.db.get_value(TICKET, ticket, "acc_call_live"), 0)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("AI Operation", {"idempotency_key": key}), 1)  # one audit row for the key

	def test_a_fault_in_a_clear_rolls_back_and_the_same_key_retry_clears_once(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)  # escalation 1 is live
		key = unique("clear")
		clear_body = {"ticket_id": ticket, "live": False, "n": 1}

		def fault(name: str) -> None:
			if name == "domain_written":  # after the ticket row lock, before the commit
				raise RuntimeError("injected fault")

		with (
			patch.object(journal, "_checkpoint", side_effect=fault),
			patch("frappe.publish_realtime") as realtime,
		):
			failed = self.call("calls.set_call_live", clear_body, session=session, key=key)
		self.assertNotEqual(failed.status, 200)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value(TICKET, ticket, "acc_call_live"), 1)  # the clear rolled back
		# Realtime queued with after_commit=True (the doc_update/list_update of the audit and Error Log inserts, and
		# the clear's own ping) is dropped by the rollback; nothing may be sent at once.
		for recorded in realtime.call_args_list:
			self.assertIs(recorded.kwargs.get("after_commit"), True)
		retry = self.call("calls.set_call_live", clear_body, session=session, key=key)
		self.assertEqual(retry.status, 200, retry.body)
		self.assertEqual((retry.message["data"]["changed"], retry.message["data"]["live"]), (True, False))
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value(TICKET, ticket, "acc_call_live"), 0)
		self.assertEqual(frappe.db.count("AI Operation", {"idempotency_key": key}), 1)

	def test_a_committed_activation_whose_response_was_lost_replays_without_a_second_ping(self) -> None:
		session = self.new_session()
		ticket = self.tool_escalation(session)
		key = unique("live")
		fields = ["acc_call_live", "acc_call_live_key", "acc_handoff_key", "ai_handoff_status"]
		with patch("frappe.publish_realtime") as first_pings:
			first = self.call("calls.set_call_live", self.activation_body(ticket, 1), session=session, key=key)
		self.assertEqual(first.status, 200, first.body)
		self.assertTrue(first.message["data"]["changed"])
		self.assertGreater(first_pings.call_count, 0)
		cleared = self.activate(session, ticket, 1, live=False)  # escalation 1 is cleared after its commit
		self.assertTrue(cleared["changed"])
		frappe.db.rollback()
		state = frappe.db.get_value(TICKET, ticket, fields, as_dict=True)
		with patch("frappe.publish_realtime") as replay_pings:
			replay = self.call("calls.set_call_live", self.activation_body(ticket, 1), session=session, key=key)
		self.assertEqual(replay.status, 200, replay.body)
		self.assertEqual(replay.message["data"], first.message["data"])
		replay_pings.assert_not_called()
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value(TICKET, ticket, fields, as_dict=True), state)

	def test_an_activation_delayed_past_the_renotify_is_not_live_and_a_later_activation_pings(self) -> None:
		session = self.new_session()
		ticket = self.tool_escalation(session)
		renotify = self.call(
			"call_notify.renotify", {"ticket_id": ticket, "n": 1, "epoch": 1}, session=session, keyed=True
		)
		self.assertEqual(renotify.status, 200, renotify.body)
		self.assertEqual((renotify.message["data"]["changed"], renotify.message["data"]["reason"]), (False, "not_live"))
		with patch("frappe.publish_realtime") as pings:
			self.activate(session, ticket, 1)
		self.assertTrue(any(call.args[0] == handoff.CALL_ESCALATION_EVENT for call in pings.call_args_list))

	def test_an_activation_retry_of_escalation_1_after_escalation_2_is_superseded_and_bobs_grant_stays_valid(self) -> None:
		bob = self.tickets.agent("agent2")
		self.add_front_desk_member(bob.user)
		session = self.new_session()
		first = self.tool_escalation(session)
		second = self.tool_escalation(session)
		self.activate(session, second, 2)
		bobs = self.request_grant(second, bob)
		retry = self.call("calls.set_call_live", self.activation_body(first, 1), session=session, keyed=True)
		self.assertEqual(retry.status, 200, retry.body)
		self.assertEqual((retry.message["data"]["changed"], retry.message["data"]["reason"]), (False, "superseded"))
		self.assertEqual(self.validate(bobs["handoff_token"], session).status, 200)

	def test_the_gap_between_escalate_and_activation_refuses_both_escalations_as_not_live(self) -> None:
		session = self.new_session()
		first_ticket, _data = self.warm_transfer(session)  # escalation 1, activated
		alice = self.request_grant(first_ticket)  # escalation 1's grant, held when escalation 2 arrives
		second_ticket = self.tool_escalation(session)  # escalation 2, not yet activated
		call_key = handoff.call_key_of(self.session_name(session))
		for ticket, n in ((first_ticket, 1), (second_ticket, 2)):
			refused = self.call(
				"handoff.request_grant", {"ticket_id": ticket, "call_key": call_key, "n": n}, principal=self.agent
			)
			self.refused(refused, 409, "conflict", handoff.CALL_NOT_LIVE, self.agent.user)
		for n in (1, 2):
			renotify = self.call(
				"call_notify.renotify", {"ticket_id": first_ticket, "n": n, "epoch": 1}, session=session, keyed=True
			)
			self.assertEqual(renotify.status, 200, renotify.body)
			self.assertEqual((renotify.message["data"]["changed"], renotify.message["data"]["reason"]), (False, "not_live"))
		self.refused(self.validate(alice["handoff_token"], session), 403, "policy_refused", handoff.GRANT_SUPERSEDED)
		fields = ["acc_handoff_key", "acc_call_live", "acc_call_live_key", "ai_handoff_status"]
		frappe.db.rollback()
		before = frappe.db.get_value("HD Ticket", second_ticket, fields, as_dict=True)
		# Escalation 1's delayed writes, after escalation 2 was escalated, change nothing of escalation 2.
		self.call("handoff.reset_after_recovery", {"ticket_id": first_ticket, "n": 1, "reason": "unanswered"}, session=session, keyed=True)
		self.activate(session, first_ticket, 1, live=False)
		marked = self.call(
			"call_notify.mark_unanswered", {"ticket_id": first_ticket, "reason": "unanswered", "n": 1}, session=session, keyed=True
		)
		self.assertEqual(marked.status, 200, marked.body)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("HD Ticket", second_ticket, fields, as_dict=True), before)


class TestDelayedResetAndClaims(DeskNotifyTestCase):
	"""desk-methods.md section 4 (Sol rounds 4-9): a reset or a claim of one escalation never touches another's."""

	def test_a_delayed_reset_of_escalation_1_leaves_escalation_2s_grant_claim_and_keys(self) -> None:
		session = self.new_session()
		first, _data = self.warm_transfer(session)
		second = self.tool_escalation(session)
		self.activate(session, second, 2)
		grant = self.request_grant(second)
		reset = self.call(
			"handoff.reset_after_recovery", {"ticket_id": first, "n": 1, "reason": "unanswered"}, session=session, keyed=True
		)
		self.assertEqual(reset.status, 200, reset.body)
		self.assertTrue(reset.message["data"]["changed"])
		row = frappe.db.get_value(
			TICKET, second, ["acc_handoff_key", "acc_call_live", "acc_call_live_key"], as_dict=True
		)
		frappe.db.rollback()
		call_key = handoff.call_key_of(self.session_name(session))
		self.assertEqual((row.acc_handoff_key, row.acc_call_live, row.acc_call_live_key), (f"{call_key}:2", 1, f"{call_key}:2"))
		self.assertEqual(self.grant_row(grant["grant_id"]).status, "pending")
		self.assertEqual(self.validate(grant["handoff_token"], session).status, 200)

	def test_bob_claims_escalation_2_while_alices_escalation_1_grant_is_pending(self) -> None:
		bob = self.tickets.agent("agent2")
		self.add_front_desk_member(bob.user)
		session = self.new_session()
		first, _data = self.warm_transfer(session)
		alice = self.request_grant(first)  # Alice holds escalation 1
		second = self.tool_escalation(session)
		self.activate(session, second, 2)
		bobs = self.request_grant(second, bob)  # Bob claims escalation 2 while Alice's grant is still pending
		listed = self.call("handoff.list_pending", None, session=session, http_method="GET")
		self.assertEqual(listed.status, 200, listed.body)
		self.assertEqual([item["grant_id"] for item in listed.message["data"]["items"]], [bobs["grant_id"]])
		self.refused(self.validate(alice["handoff_token"], session), 403, "policy_refused", handoff.GRANT_SUPERSEDED)
		reset = self.call(
			"handoff.reset_after_recovery", {"ticket_id": first, "n": 1, "reason": "unanswered"}, session=session, keyed=True
		)
		self.assertEqual(reset.status, 200, reset.body)
		self.assertTrue(reset.message["data"]["changed"])
		self.assertEqual(self.grant_row(alice["grant_id"]).status, "revoked")  # the reset revokes only Alice's grant
		self.assertEqual(self.grant_row(bobs["grant_id"]).status, "pending")
		self.assertEqual(self.validate(bobs["handoff_token"], session).status, 200)


class TestCommittedEscalateReplay(DeskNotifyTestCase):
	def test_a_committed_escalate_replay_returns_the_stored_result_and_notifies_nobody_twice(self) -> None:
		session = self.new_session()
		key = unique("esc")
		body = {"request_type": "warm_transfer", "summary": unique("replay")}
		with patch_flag(True):
			first = raw_tool(self.ai, "escalate", body, key=key, session=session)
		self.assertEqual(first.status, 200, first.body)
		ticket = str(first.message["data"]["ticket_id"])
		self.tickets.tickets.add(ticket)
		frappe.db.commit()
		frappe.db.rollback()
		operations = frappe.db.count("AI Operation", {"session_id": self.session_name(session), "kind": "ticket.escalate"})
		with patch_flag(True):
			again = raw_tool(self.ai, "escalate", body, key=key, session=session)
		self.assertEqual(again.status, 200, again.body)
		self.assertEqual(again.message["data"], first.message["data"])
		frappe.db.rollback()
		self.assertEqual(
			frappe.db.count("AI Operation", {"session_id": self.session_name(session), "kind": "ticket.escalate"}),
			operations,
		)
		self.assertEqual(len(self.escalation_rows(ticket)), 1)
		self.assertEqual(handoff.escalation_number(self.session_name(session)), 1)


class TestTicketKeyedWritesAreScoped(DeskNotifyTestCase):
	def test_every_ticket_keyed_runtime_write_refuses_a_ticket_of_another_call_and_changes_nothing(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		other = self.new_session()
		fields = ["acc_call_live", "acc_call_live_key", "acc_handoff_key", "ai_handoff_status", "ai_handoff_type"]
		frappe.db.rollback()
		before = frappe.db.get_value(TICKET, ticket, fields, as_dict=True)
		cases = (
			("calls.set_call_live", {"ticket_id": ticket, "live": False, "n": 1}),
			("call_notify.renotify", {"ticket_id": ticket, "n": 1, "epoch": 1}),
			("call_notify.mark_unanswered", {"ticket_id": ticket, "reason": "unanswered", "n": 1}),
			("handoff.reset_after_recovery", {"ticket_id": ticket, "n": 1, "reason": "unanswered"}),
		)
		for method, body in cases:
			response = self.call(method, body, session=other, keyed=True)
			self.assertEqual(response.status, 403, (method, response.body))
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value(TICKET, ticket, fields, as_dict=True), before)


class TestEscalationOneWritesLeaveEscalationTwoAlone(DeskNotifyTestCase):
	"""Knock-on rounds 8-9: with escalation 2 live and Bob's grant held, every write that names escalation 1 on its own
	ticket (the keyed escalate replay, activation and clear, renotify, unanswered, reset, grant calls, validate, complete,
	release and the stale job) leaves escalation 2's keys, grant, rows and pings unchanged."""

	def test_escalation_1_writes_change_nothing_of_escalation_2(self) -> None:
		bob = self.tickets.agent("agent2")
		self.add_front_desk_member(bob.user)
		session = self.new_session()
		body = {"request_type": "warm_transfer", "summary": unique("first")}
		key = unique("esc1")
		with patch_flag(True):
			first_response = raw_tool(self.ai, "escalate", body, key=key, session=session)
		self.assertEqual(first_response.status, 200, first_response.body)
		first = str(first_response.message["data"]["ticket_id"])
		self.tickets.tickets.add(first)
		frappe.db.commit()
		self.activate(session, first, 1)
		alice = self.request_grant(first)  # escalation 1's grant, superseded once escalation 2 is live
		second = self.tool_escalation(session)
		self.activate(session, second, 2)
		bobs = self.request_grant(second, bob)
		call_key = handoff.call_key_of(self.session_name(session))
		fields = ["acc_handoff_key", "acc_call_live", "acc_call_live_key", "ai_handoff_status", "ai_handoff_type"]

		def snapshot() -> tuple[Any, ...]:
			frappe.db.rollback()
			row = frappe.db.get_value(TICKET, second, fields, as_dict=True)
			logs = [log["name"] for log in self.escalation_rows(second)]
			return (dict(row), self.grant_row(bobs["grant_id"]).status, logs)

		before = snapshot()
		with (
			patch("frappe.publish_realtime") as pings,
			patch.object(frappe.realtime, "publish_to_doc") as doc_pings,
		):
			with patch_flag(True):
				replay = raw_tool(self.ai, "escalate", body, key=key, session=session)
			self.assertEqual(replay.message["data"], first_response.message["data"])  # the stored result
			self.activate(session, first, 1)  # escalation 1 is superseded: a committed no-op
			self.activate(session, first, 1, live=False)  # its own clear
			renotify = self.call("call_notify.renotify", {"ticket_id": first, "n": 1, "epoch": 1}, session=session, keyed=True)
			self.assertEqual(renotify.status, 200, renotify.body)
			unanswered = self.call(
				"call_notify.mark_unanswered", {"ticket_id": first, "reason": "unanswered", "n": 1}, session=session, keyed=True
			)
			self.assertEqual(unanswered.status, 200, unanswered.body)
			reset = self.call("handoff.reset_after_recovery", {"ticket_id": first, "n": 1, "reason": "unanswered"}, session=session, keyed=True)
			self.assertEqual(reset.status, 200, reset.body)
			self.call("handoff.request_grant", {"ticket_id": first, "call_key": call_key, "n": 1}, principal=bob)
			self.call("handoff.release", {"ticket_id": first, "grant_id": alice["grant_id"]}, principal=self.agent)
			self.validate(alice["handoff_token"], session)
			self.complete(alice["handoff_token"], self.agent.user, session)
			calls.clear_stale_live()
		self.assertEqual(snapshot(), before)
		self.assertFalse(any(addresses_ticket(call, second) for call in pings.call_args_list))
		self.assertFalse(any(addresses_ticket(call, second) for call in doc_pings.call_args_list))
		self.assertEqual(self.validate(bobs["handoff_token"], session).status, 200)


class TestNotifyDedupeOrder(DeskNotifyTestCase):
	def test_notify_takes_the_call_lock_before_its_dedupe_read(self) -> None:
		"""Dedupe under concurrency (notifications.md section 2): the one-row-per-recipient read runs only under the
		call's row lock, so two escalation paths cannot both insert the row. Checked as the order of the two steps
		(a serialization proof, not a two-connection race)."""
		order: list[str] = []
		real_lock, real_logs = handoff.lock_session, handoff.escalation_logs

		def lock(session_id: str) -> None:
			order.append("lock")
			real_lock(session_id)

		def logs(ticket: str, key: str) -> list[dict[str, Any]]:
			order.append("read")
			return real_logs(ticket, key)

		session = self.new_session()
		with (
			patch.object(handoff, "lock_session", side_effect=lock),
			patch.object(handoff, "escalation_logs", side_effect=logs),
		):
			self.tool_escalation(session)
		self.assertIn("lock", order)
		self.assertLess(order.index("lock"), order.index("read"))


class TestUnansweredSurvivesOpening(DeskNotifyTestCase):
	def test_an_unanswered_escalation_keeps_its_missed_call_subject_when_the_ticket_is_opened(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		marked = self.call(
			"call_notify.mark_unanswered", {"ticket_id": ticket, "reason": "unanswered", "n": 1}, session=session, keyed=True
		)
		self.assertEqual(marked.status, 200, marked.body)
		opened = self.call("call_panel.join_view", {"ticket_id": ticket}, principal=self.agent, http_method="GET")
		self.assertEqual(opened.status, 200, opened.body)
		row = self.escalation_rows(ticket)[0]
		self.assertEqual(row["subject"], handoff.UNANSWERED_SUBJECT["unanswered"].format(ticket=ticket))
		self.assertFalse(row["read"])
		self.assertEqual(self.ticket_status(ticket), "requested")
