"""S3-11 staff ticket loop (business-day Part A, Helpdesk natives only).

An AI-created ticket (``create_ticket`` through the real tool, as the receptionist) is worked by an
Agent in the Front Desk team the way Helpdesk's own Desk and SPA do it: the agent lists the team's
tickets, self-assigns through ``frappe.desk.form.assign_to.add``, replies through
``HD Ticket.reply_via_agent`` and resolves by saving the status.

Asserted: the ``ticket.resolved`` native event is recorded once, no ``Email Queue`` row is written
during the loop, with outgoing e-mail off in the deployed state (K3: ``enable_reply_email_via_agent``
is 0 and no outgoing Email Account is enabled), SLA dates follow the priority, the ticket types the
routing uses exist, and the preflight row lists the enabled SLAs.

Nothing is seeded: the default SLA and the ticket types come from the pinned Helpdesk install
(``setup/install.py``). The Front Desk membership is restored in cleanup. Committing fixtures are
tracked by ``TicketResidue`` and the FND-02 ``Residue``.
"""

from __future__ import annotations

import frappe
from frappe.desk.form import assign_to

from ai_call_center import ticket_rules, ticket_setup
from ai_call_center.api import ticket  # noqa: F401  registers the ticket tools
from ai_call_center.boundary import AI_RECEPTIONIST
from ai_call_center.tests.kb_tkt2_support import TicketResidue
from ai_call_center.tests.kb_tkt2_support import tool as raw_tool
from ai_call_center.tests.support import unique
from ai_call_center.tests.test_boundary import BoundaryTestCase

TICKET = "HD Ticket"
ROUTING_PRIORITIES = ("Urgent", "High", "Medium", "Low")
RESOLVED = "Resolved"
NATIVE_RESOLVED = "ticket.resolved"
DELIVERY = "AI Event Delivery"


def email_queue_count() -> int:
	# No rollback (unlike kb_tkt2_support.email_queue_count): this test's own writes must survive.
	return frappe.db.count("Email Queue")


def assert_outbound_email_off(test: BoundaryTestCase) -> None:
	"""The deployed email-off state (K3): the agent reply switch is 0 and no outgoing Email Account
	is enabled, so the reply is only recorded in the ticket, never queued for e-mail."""
	test.assertEqual(frappe.db.get_single_value("HD Settings", "enable_reply_email_via_agent"), 0)
	test.assertEqual(frappe.db.count("Email Account", {"enable_outgoing": 1}), 0)


class StaffLoopTestCase(BoundaryTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.tickets = TicketResidue(self.residue)
		self.addCleanup(self.tickets.cleanup)  # LIFO: runs after the team and settings restores
		self.addCleanup(self.delete_ticket_events)  # LIFO: runs before the ticket cleanup
		self.ai = self.residue.user("ai", [AI_RECEPTIONIST])
		self.session = self.residue.ai_session(self.ai)

	# --- helpers --------------------------------------------------------------------------------

	def delete_ticket_events(self) -> None:
		"""Native ``ticket.resolved`` deliveries are not swept by ``TicketResidue``; remove them
		(and their audit rows) for this test's tickets, then commit. Same shape as AUTO-02."""
		frappe.db.rollback()
		frappe.set_user("Administrator")
		tickets = tuple(str(name) for name in self.tickets.tickets) or ("",)
		events = tuple(
			frappe.get_all(
				DELIVERY,
				filters={"entity_type": TICKET, "entity_id": ["in", tickets]},
				pluck="name",
			)
		) or ("",)
		frappe.db.sql(
			"DELETE FROM `tabAI Action Log` WHERE target_doctype = %s AND target_name IN %s",
			(DELIVERY, events),
		)
		frappe.db.sql("DELETE FROM `tabAI Event Delivery` WHERE name IN %s", (events,))
		frappe.db.commit()

	def ai_ticket(self, category: str, issue: str) -> dict:
		"""The receptionist's ``create_ticket`` call through the real tool (committed, audited)."""
		body = {"category": category, "summary": unique("ticket"), "issue": issue}
		response = raw_tool(self.ai, "create_ticket", body, session=self.session)
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(response.message["status"], "committed", response.message)
		data = response.message["data"]
		self.tickets.tickets.add(data["ticket_id"])
		return data

	def join_front_desk(self, user: str) -> None:
		self.assertTrue(frappe.db.exists("HD Team", ticket_rules.FRONT_DESK), "no Front Desk team")
		team = frappe.get_doc("HD Team", ticket_rules.FRONT_DESK)
		team.append("users", {"user": user})
		team.save(ignore_permissions=True)
		frappe.db.commit()
		self.addCleanup(self.leave_front_desk, user)

	def leave_front_desk(self, user: str) -> None:
		team = frappe.get_doc("HD Team", ticket_rules.FRONT_DESK)
		team.set("users", [row for row in team.users if row.user != user])
		# An empty users table fails Helpdesk's mandatory check; the native team sync still runs
		# on save and clears the Assignment Rule for the departed agent.
		team.flags.ignore_mandatory = True
		team.save(ignore_permissions=True)
		frappe.db.commit()

	def default_sla(self) -> str:
		rows = ticket_setup.preflight_enabled_slas()
		defaults = [row["name"] for row in rows if row["default_sla"]]
		self.assertTrue(defaults, "the pinned Helpdesk install must provide an enabled default SLA")
		return defaults[0]

	# --- tests ----------------------------------------------------------------------------------

	def test_ticket_types_the_routing_uses_exist(self) -> None:
		types = {kind for _priority, kind in ticket_rules.CATEGORY_DEFAULTS.values()}
		types.add(ticket_rules.CRITICAL_TICKET_TYPE)
		self.assertTrue(types)
		missing = sorted(t for t in types if not frappe.db.exists("HD Ticket Type", t))
		self.assertEqual(missing, [])

	def test_preflight_lists_the_enabled_default_sla(self) -> None:
		rows = ticket_setup.preflight_enabled_slas()
		self.assertTrue(all(isinstance(row["priorities"], list) for row in rows))
		default = [row for row in rows if row["default_sla"]]
		self.assertEqual(len(default), 1, rows)
		self.assertTrue(set(ROUTING_PRIORITIES).issubset(default[0]["priorities"]), default[0])

	def test_ai_created_tickets_get_sla_dates_per_priority(self) -> None:
		sla = self.default_sla()
		cases = (
			("faq", "What are your opening hours?", "Low"),
			("booking", "Please move my appointment.", "Medium"),
			("sensitive", "I have a question about my records.", "High"),
			("faq", "Opening hours? My father has chest pain.", "Urgent"),
		)
		response_by: dict[str, object] = {}
		resolution_by: dict[str, object] = {}
		for category, issue, priority in cases:
			with self.subTest(priority=priority):
				name = self.ai_ticket(category, issue)["ticket_id"]
				# The tool commits on its own connection: end this read snapshot first.
				frappe.db.rollback()
				row = frappe.db.get_value(
					TICKET, name, ["priority", "sla", "response_by", "resolution_by"], as_dict=True
				)
				self.assertEqual(row.priority, priority)
				self.assertEqual(row.sla, sla)
				self.assertIsNotNone(row.response_by)
				self.assertIsNotNone(row.resolution_by)
				response_by[priority] = row.response_by
				resolution_by[priority] = row.resolution_by

		# Helpdesk default SLA targets (helpdesk/setup/install.py): response Urgent 30m, High 1h,
		# Medium 8h, Low 24h; resolution Urgent 2h, High 4h, Medium 24h, Low 72h. Every priority has
		# its own target, so the ordering is strict (no equal pair to relax to <=).
		self.assertEqual(set(response_by), set(ROUTING_PRIORITIES))
		self.assertEqual(set(resolution_by), set(ROUTING_PRIORITIES))
		for label, dates in (("response_by", response_by), ("resolution_by", resolution_by)):
			for earlier, later in zip(ROUTING_PRIORITIES, ROUTING_PRIORITIES[1:]):
				self.assertLess(dates[earlier], dates[later], f"{label}: {earlier} must precede {later}")

	def test_front_desk_agent_lists_claims_replies_and_resolves(self) -> None:
		agent = self.tickets.agent("desk")
		self.join_front_desk(agent.user)
		ticket_name = self.ai_ticket("faq", "What are your opening hours?")["ticket_id"]
		group = frappe.db.get_value(TICKET, ticket_name, "agent_group")
		self.assertEqual(group, ticket_rules.FRONT_DESK)

		# outgoing e-mail off as deployed (K3), not by skipping Helpdesk's e-mail workflow
		assert_outbound_email_off(self)
		resolved_status = frappe.db.get_value("HD Ticket Status", {"category": RESOLVED}, "name")
		self.assertTrue(resolved_status, "a Resolved ticket status must exist")
		emails_before = email_queue_count()

		frappe.set_user(agent.user)
		try:
			# 1. the agent lists the Front Desk queue and finds the AI ticket
			listed = frappe.get_list(
				TICKET,
				filters={"agent_group": ticket_rules.FRONT_DESK},
				pluck="name",
				limit_page_length=0,
			)
			self.assertIn(ticket_name, listed)

			# 2. self-assignment through the native path (ToDo; no notification for self-assign)
			assign_to.add({"doctype": TICKET, "name": ticket_name, "assign_to": [agent.user]})
			todos = frappe.get_all(
				"ToDo",
				filters={
					"reference_type": TICKET,
					"reference_name": ticket_name,
					"allocated_to": agent.user,
					"status": "Open",
				},
				pluck="name",
			)
			self.assertEqual(len(todos), 1)

			# 3. reply through Helpdesk's agent reply, with outgoing e-mail disabled
			communication = frappe.get_doc(TICKET, ticket_name).reply_via_agent(
				"Our opening hours are Monday to Friday, 10:00 to 18:00."
			)
			reply = frappe.db.get_value(
				"Communication",
				communication,
				["reference_doctype", "reference_name", "sent_or_received", "communication_medium"],
				as_dict=True,
			)
			self.assertEqual((reply.reference_doctype, reply.reference_name), (TICKET, ticket_name))
			self.assertEqual(reply.sent_or_received, "Sent")
			self.assertEqual(reply.communication_medium, "Email")

			# 4. resolve by saving the status
			doc = frappe.get_doc(TICKET, ticket_name)
			doc.status = resolved_status
			doc.save()
		finally:
			frappe.set_user("Administrator")

		frappe.db.commit()
		self.assertEqual(frappe.db.get_value(TICKET, ticket_name, "status"), resolved_status)

		# the native ticket.resolved event is recorded exactly once for the transition
		events = frappe.get_all(
			DELIVERY,
			filters={
				"origin": "native",
				"entity_type": TICKET,
				"entity_id": ticket_name,
				"event_type": NATIVE_RESOLVED,
			},
			pluck="name",
		)
		self.assertEqual(len(events), 1)

		# nothing was queued for e-mail during the whole loop
		self.assertEqual(email_queue_count(), emails_before, "Email Queue must stay unchanged")
