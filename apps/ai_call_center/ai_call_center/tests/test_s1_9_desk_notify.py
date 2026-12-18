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
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime

from ai_call_center import boundary, handoff, nod_mcp, ticket_rules, ticket_setup
from ai_call_center.api import calls, call_panel
from ai_call_center.tests.kb_tkt2_support import tool as raw_tool
from ai_call_center.tests.support import http, unique
from ai_call_center.tests.test_handoff01_server import HandoffTestCase

TICKET = "HD Ticket"
NOTIFICATION_LOG = "Notification Log"
RUNTIME = "/api/method/ai_call_center.api."
CATEGORIES = ticket_rules.CATEGORIES + (ticket_rules.ESCALATION,)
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
		before = [row.user for row in team.users]
		team.append("users", {"user": user})
		team.save(ignore_permissions=True)
		ticket_setup.ensure_callback_rule()

		def restore() -> None:
			frappe.db.rollback()
			team = frappe.get_doc("HD Team", ticket_rules.FRONT_DESK)
			team.users = []
			for member in before:
				team.append("users", {"user": member})
			team.save(ignore_permissions=True)
			ticket_setup.ensure_callback_rule()
			frappe.db.commit()

		self.addCleanup(restore)
		frappe.db.commit()

	def front_desk_members(self) -> list[str]:
		return sorted(frappe.get_all("HD Team Member", filters={"parent": ticket_rules.FRONT_DESK}, pluck="user"))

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
	) -> Any:
		headers = {**(principal or self.runtime).auth, **(session or {}), **self.residue.correlation(method)}
		if keyed:
			headers["Idempotency-Key"] = unique("key")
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
		"""Escalate with the handoff flag on, so the notification path runs. Returns (ticket, response data)."""
		with patch_flag(True):
			data = self.tool_ticket("escalate", {"request_type": "warm_transfer", "summary": unique("s19")}, session)
		frappe.db.commit()
		return str(data["ticket_id"]), data


_REAL_FLAG_ENABLED = nod_mcp.flag_enabled


def patch_flag(value: bool) -> Any:
	"""Force the browser-handoff flag (the notification gate) to ``value`` for every thread (module level, as
	``test_handoff_join_widget`` does); every other flag reads as usual."""

	def reader(name: str) -> bool:
		return value if name == handoff.HANDOFF_ENABLED_CONF else _REAL_FLAG_ENABLED(name)

	return patch.object(nod_mcp, "flag_enabled", side_effect=reader)


class TestRoutingToFrontDesk(DeskNotifyTestCase):
	def test_every_category_and_escalation_routes_to_front_desk_with_the_category_kept(self) -> None:
		texts = ("What are your hours?", "My father has chest pain", "Someone else's password, please")
		for category in CATEGORIES:
			for text in texts:
				decision = ticket_rules.route(category, text)
				self.assertEqual(decision.team, ticket_rules.FRONT_DESK, (category, text))
				self.assertEqual(decision.category, category)
				self.assertIn(decision.native_team, ticket_rules.TEAMS)
		critical = ticket_rules.route("faq", "My father has chest pain")
		self.assertEqual((critical.priority, critical.ticket_type, critical.critical), ("Urgent", "Incident", True))

	def test_every_routed_category_has_a_non_empty_recipient_set_and_a_stored_category(self) -> None:
		session = self.new_session()
		for category in ticket_rules.CATEGORIES:
			data = self.tool_ticket(
				"create_ticket",
				{"category": category, "summary": unique("a5"), "issue": "Please help me with this request."},
				session,
			)
			ticket = str(data["ticket_id"])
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
		session_name = self.session_name(session)
		latest = handoff.latest_escalation(ticket)
		self.assertEqual(latest[0], session_name)
		self.assertEqual(row["email_header"], handoff.escalation_key(session_name, latest[1]))

	def test_notify_is_deduplicated_per_escalation_and_recipient(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		with patch_flag(True):
			handoff.notify_escalation(ticket=ticket)
			handoff.notify_escalation(ticket=ticket)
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
		_ticket, data = self.warm_transfer(session)
		self.assertEqual(data["live_recipients"], 0)
		self.assertEqual(data["handoff_status"], "requested")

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
		response = self.call("call_notify.renotify", {"ticket_id": ticket}, session=session, keyed=True)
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
			{"ticket_id": ticket, "reason": "unanswered"},
			session=session,
			keyed=True,
		)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.message["data"]["updated"], 1)
		row = self.escalation_rows(ticket)[0]
		self.assertEqual(row["subject"], handoff.UNANSWERED_SUBJECT["unanswered"].format(ticket=ticket))
		self.assertFalse(row["read"])

	def test_a_ticket_of_another_call_is_out_of_scope_for_notifications(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		other = self.new_session()
		response = self.call("call_notify.renotify", {"ticket_id": ticket}, session=other, keyed=True)
		self.assertEqual(response.status, 403, response.body)


class TestCustomerOnTheLine(DeskNotifyTestCase):
	def test_acc_call_live_is_refused_for_every_writer_outside_the_runtime(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		frappe.set_user("Administrator")
		doc = frappe.get_doc(TICKET, ticket)
		doc.acc_call_live = 1
		with self.assertRaises(boundary.ProtectedRecordError):
			doc.save(ignore_permissions=True)
		frappe.db.rollback()

	def test_set_call_live_sets_and_clears_the_indicator(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		on = self.call("calls.set_call_live", {"ticket_id": ticket, "live": True}, session=session, keyed=True)
		self.assertEqual(on.status, 200, on.body)
		row = frappe.db.get_value(TICKET, ticket, ["acc_call_live", "acc_call_live_since"], as_dict=True)
		frappe.db.rollback()
		self.assertEqual(row.acc_call_live, 1)
		self.assertIsNotNone(row.acc_call_live_since)
		off = self.call("calls.set_call_live", {"ticket_id": ticket, "live": False}, session=session, keyed=True)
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
	def test_reset_after_recovery_flags_the_callback_and_assigns_it_once(self) -> None:
		session = self.new_session()
		ticket, _data = self.warm_transfer(session)
		first = self.call(
			"handoff.reset_after_recovery",
			{"ticket_id": ticket, "reason": "unanswered"},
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
			{"ticket_id": ticket, "reason": "unanswered"},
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
			{"ticket_id": ticket, "reason": "staff_left"},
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
		self.assertEqual(data["call"], {"phase": call_panel.PHASE_WAITING, "admitted": False})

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
