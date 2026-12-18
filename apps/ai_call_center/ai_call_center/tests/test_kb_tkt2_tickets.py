"""KB-TKT ticket tools over Frappe's real WSGI application (docs/12 §3 "KB-TKT tickets").

E2E-10, E2E-11, E2E-22 (tool level), E2E-32, E2E-33 (ticket variants), OC-3 (tickets), OC-13 (event rows),
OC-23 and the no-outbound rule (K3). INTEGRATION (SEC-02b/e): every call presents a real
``X-AI-Session`` (the tools are ``session=REQUIRED``); a verified caller is that session with its
verification fields set directly on the committed row (synthetic contact), an expired one has
``verification_expires_at`` in the past. Nothing in ``api.ticket`` is patched.
Committing tests: everything is removed again by ``TicketResidue`` and the FND-02 ``Residue``.
"""

from datetime import timedelta
from unittest.mock import patch

import frappe

from ai_call_center import (
	boundary,
	journal,
	nod_access,
	profile,
	sessions,
	ticket_guard,
	ticket_rules,
)
from ai_call_center.api import ticket  # registers the ticket tools
from ai_call_center.boundary import AI_RECEPTIONIST, PolicyRefused
from ai_call_center.tests.kb_tkt2_support import TicketResidue, email_queue_count
from ai_call_center.tests.kb_tkt2_support import tool as raw_tool
from ai_call_center.tests.support import (
	PUBLISHED_METHODS,
	error_type,
	events_for,
	http,
	operations_for,
	quiet_for,
	shorten_verification_idle,
	unique,
)
from ai_call_center.tests.test_boundary import BoundaryTestCase

CREATE = "ai_call_center.api.ticket.create_ticket"
ESCALATE = "ai_call_center.api.ticket.escalate"
ASSIGN = "ai_call_center.api.ticket.assign_ticket"


SESSION = "AI Session"
HEADER = "X-AI-Session"  # docs/12 §1


def session_name(header: dict[str, str]) -> str:
	return header[HEADER].split(".", 1)[0]


class TicketToolTestCase(BoundaryTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.tickets = TicketResidue(self.residue)
		self.addCleanup(self.tickets.cleanup)  # runs before the Residue cleanup (LIFO)
		self.ai = self.residue.user("ai", [AI_RECEPTIONIST])
		self.session = self.residue.ai_session(self.ai)  # anonymous SEC-02b session (OC-21)
		self.emails_before = email_queue_count()

	def tool(self, method: str, body: dict, **kwargs):
		"""A ticket tool call by the test receptionist in its session (``self.session``)."""
		return raw_tool(self.ai, method, body, session=self.session, **kwargs)

	def tearDown(self) -> None:
		# K3: no ticket path queues an email (muting would still queue a row; nothing may be queued).
		self.assertEqual(email_queue_count(), self.emails_before, "a ticket path queued an email")
		super().tearDown()

	def committed(self, response) -> dict:
		self.assertEqual(response.status, 200, response.body)
		message = response.message
		self.assertEqual(message["status"], "committed", message)
		return message

	def kinds(self) -> list[str]:
		return sorted(op.kind for op in operations_for(self.ai.user))

	def set_verification(self, contact: str, *, current: bool) -> None:
		"""Make ``self.session`` verified for ``contact`` (synthetic; SEC-02e's completion writes the same
		fields); ``current=False`` puts the absolute verification expiry in the past."""
		frappe.db.rollback()
		now = sessions.utcnow()  # AI Session timestamps are naive UTC (docs/12 §1.5)
		expires = now + timedelta(minutes=30) if current else now - timedelta(minutes=1)
		frappe.db.set_value(
			SESSION,
			session_name(self.session),
			{
				"state": "verified",
				"verified_contact": contact,
				"verified_at": now - timedelta(minutes=1),
				"verification_expires_at": expires,
			},
			update_modified=False,
		)
		frappe.db.commit()

	def linked_caller(self, *, current: bool = True) -> tuple[str, str]:
		"""A synthetic contact the test session is verified for (current or expired)."""
		contact, email = self.tickets.contact()
		self.set_verification(contact, current=current)
		return contact, email


class TestTicketResidueCleanup(TicketToolTestCase):
	def test_cleanup_removes_only_the_invalidation_rows_its_own_contact_deletion_wrote(self) -> None:
		"""``TicketResidue.cleanup`` itself deletes the verified Contact; that writes one ``contact_deleted``
		row (Administrator, no correlation ID) which ``Residue.cleanup`` cannot match, and only that row is
		removed. Three rows inserted before the cleanup stay: a HISTORICAL row of the same session with the
		same predicate fields and details, one of a different session, and one of the same session with
		another reason."""
		hook_rows, inserted, same_session, _info = self.cleanup_with_bystanders(cascade=False)
		self.assertEqual(len(hook_rows), 1, "deleting the Contact must write exactly one hook row")
		self.assert_only_hook_rows_removed(hook_rows, inserted, same_session)

	def test_cleanup_through_the_customer_path_removes_only_the_hook_row(self) -> None:
		"""Deterministic SIMULATION of the HD Customer -> Contact cascade. Helpdesk does not cascade in
		reality (``HDCustomer.on_trash`` leaves Contacts alone, and the ERPNext Customer mirror exists only
		when ``ERPNext HD Settings.enabled`` is on, so a plain Contact delete is what removes it). The patched
		``delete_doc`` therefore makes the HD Customer delete also delete the linked Contact, through the
		real ``delete_doc`` and inside the customer call: the Contact is removed by the HD Customer delete,
		never directly by the cleanup's Contact loop. What the assertions prove: the member link row exists
		before cleanup; the Contact is gone right after the HD Customer delete and that delete is what
		removed it; the Contact loop issued no direct Contact ``delete_doc``; exactly one
		``contact_deleted`` hook row was written and ``cleanup`` removed exactly it by name; the three
		bystander rows stay. It fails if the ``before`` snapshot in ``TicketResidue.cleanup`` moves below
		the customer deletes: the cascade has then already written its hook row and removed the Contact, so
		the row is in ``before`` and the Contact is not in ``existing``, ``remove_contact_invalidations``
		skips it and the hook row stays behind (``remaining`` would then differ from the bystanders)."""
		hook_rows, inserted, same_session, info = self.cleanup_with_bystanders(cascade=True)
		self.assertIs(info["member_row_before_cleanup"], True, info)
		self.assertEqual(info["contact_removed_by"], "HD Customer", info)
		self.assertIs(info["contact_gone_after_customer_delete"], True, info)
		self.assertEqual(info["direct_contact_deletes"], 0, "the Contact loop must not delete it")
		self.assertEqual(len(hook_rows), 1, "the cascaded Contact delete must write exactly one hook row")
		self.assert_only_hook_rows_removed(hook_rows, inserted, same_session)

	def session_rows(self, target: str, reason: str) -> set[str]:
		return set(
			frappe.db.sql_list(
				"SELECT name FROM `tabAI Action Log` WHERE action = %s AND target_doctype = %s "
				"AND target_name = %s AND reason = %s",
				(profile.INVALIDATE_ACTION, SESSION, target, reason),
			)
		)

	def cleanup_with_bystanders(self, *, cascade: bool) -> tuple[set[str], set[str], str, dict[str, object]]:
		"""Insert three bystander rows, run ``TicketResidue.cleanup`` under a ``delete_doc`` spy and return
		``(hook_rows, inserted, same_session, info)``: the hook rows (exact names) written by the deletes
		during cleanup, the bystander names, the same-session bystander and what the spy saw (which delete
		first made the Contact disappear, whether it was gone right after the customer delete, and how many
		direct Contact deletes ran). With ``cascade`` the Contact is linked to an HD Customer and the spy
		deletes it inside that customer's delete."""
		contact, _email = self.linked_caller()
		member_row = False
		if cascade:
			customer = self.tickets.hd_customer(contact)
			child = frappe.get_meta("HD Customer").get_field("contacts").options  # the member link rows
			member_row = bool(frappe.db.exists(child, {"parent": customer, "contact_name": contact}))
		session_id = session_name(self.session)
		details = {"contact": contact}

		def bystander(target: str, reason: str) -> str:
			row = boundary.log_action(
				action=profile.INVALIDATE_ACTION,
				result_code="ok",
				outcome="success",
				actor="Administrator",
				reason=reason,
				target_doctype=SESSION,
				target_name=target,
				details=details,
			)
			return str(row.name)

		frappe.db.rollback()
		frappe.set_user("Administrator")
		same_session = bystander(session_id, "contact_deleted")
		other_session = bystander(f"{session_id}-other", "contact_deleted")
		other_reason = bystander(session_id, "contact_identifying_change")
		frappe.db.commit()
		inserted = {same_session, other_session, other_reason}
		self.addCleanup(self.remove_audit_rows, inserted)  # whatever the assertions find

		real_delete_doc = frappe.delete_doc
		hook_rows: set[str] = set()
		info: dict[str, object] = {"direct_contact_deletes": 0, "member_row_before_cleanup": member_row}
		cascaded = False

		def delete_doc(doctype, *args, **kwargs):
			nonlocal cascaded
			result = real_delete_doc(doctype, *args, **kwargs)
			if cascade and doctype == "HD Customer" and not cascaded:
				cascaded = True  # the cascade: the customer delete also deletes its Contact, in the same call
				real_delete_doc("Contact", contact, ignore_permissions=True, force=True)
				info["contact_gone_after_customer_delete"] = not frappe.db.exists("Contact", contact)
			elif doctype == "Contact":
				info["direct_contact_deletes"] = int(str(info["direct_contact_deletes"])) + 1
			# the rows the Contact's on_trash hook wrote, by exact name
			new = self.session_rows(session_id, "contact_deleted") - {same_session}
			if new and "contact_removed_by" not in info:
				info["contact_removed_by"] = str(doctype)
			hook_rows.update(new)
			return result

		with patch.object(frappe, "delete_doc", side_effect=delete_doc):
			self.tickets.cleanup()
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("Contact", contact))
		self.hook_session = session_id
		return hook_rows, inserted, same_session, info

	def assert_only_hook_rows_removed(
		self, hook_rows: set[str], inserted: set[str], same_session: str
	) -> None:
		remaining = {
			str(n)
			for n in frappe.db.sql_list(
				"SELECT name FROM `tabAI Action Log` WHERE name IN %s", (tuple(hook_rows | inserted),)
			)
		}
		self.assertEqual(remaining, inserted, "the hook row goes; the three bystanders stay")
		self.assertEqual(self.session_rows(self.hook_session, "contact_deleted"), {same_session})

	def remove_audit_rows(self, rows: set[str]) -> None:
		"""Remove the audit rows this test inserted itself (by exact name; the zero-residue gate needs them gone)."""
		frappe.db.rollback()
		frappe.db.sql("DELETE FROM `tabAI Action Log` WHERE name IN %s", (tuple(rows),))
		frappe.db.commit()


class TestCreateTicket(TicketToolTestCase):
	def test_anonymous_create_is_unlinked_routed_replayed_and_conflicts(self) -> None:
		"""E2E-10/E2E-32/E2E-33, OC-3, OC-13, OC-23 (anonymous create): one unlinked ticket routed by the
		rules; a lost response is recovered by same-key replay (same ticket, same operation); a changed body
		under the same key is a conflict; the operation has exactly its one ticket.created row."""
		summary = unique("ticket")
		body = {
			"category": "billing_complaint",
			"summary": summary,
			"issue": "I was charged twice and it is still not resolved after my last call.",
		}
		key = unique("key")
		first = self.committed(self.tool("create_ticket", body, key=key))
		data = first["data"]
		self.assertEqual(set(data), {"ticket_id", "status", "priority", "team", "version"})
		self.assertEqual((data["team"], data["priority"]), ("Front Desk", "High"))  # repeat complaint (E2E-10); Council C1

		ops = operations_for(self.ai.user)
		self.assertEqual(len(ops), 1, ops)
		op = ops[0]
		self.assertEqual(
			(op.name, op.kind, op.status), (first["operation_id"], "ticket.create_ticket", "committed")
		)
		self.assertEqual((op.target_doctype, op.target_name), ("HD Ticket", data["ticket_id"]))
		self.assertEqual(
			[e.event_type for e in events_for(op.name)], list(PUBLISHED_METHODS[CREATE]["events"])
		)
		self.assertEqual(
			self.tickets.tickets_of(op.name), [data["ticket_id"]]
		)  # OC-3: reference on the ticket
		row = self.tickets.ticket_row(data["ticket_id"])
		# INTEGRATION (SEC-02b): the ticket and the journal record the real bound session, never "none".
		self.assertEqual(
			(row.ai_operation, row.ai_last_operation, row.ai_session, op.session_id),
			(op.name, op.name, session_name(self.session), session_name(self.session)),
		)
		self.assertEqual(row.subject, summary)
		self.assertIn("charged twice", row.description)
		self.assertEqual(
			(row.ticket_type, row.agent_group, row.priority), ("Complaint", "Front Desk", "High")
		)
		self.assertEqual(row.ai_category, "billing_complaint")  # S1-9: the claimed category is stored
		self.assertFalse(row.contact)  # OC-23: anonymous -> no customer link
		self.assertFalse(row.customer)
		self.assertFalse(row.raised_by)
		self.assertEqual(row.via_customer_portal, 1)
		self.assertEqual(self.tickets.open_todos(data["ticket_id"]), [])  # no native auto-assignment
		self.assertEqual(
			frappe.db.count(
				"Communication", {"reference_doctype": "HD Ticket", "reference_name": data["ticket_id"]}
			),
			0,
		)

		# E2E-32: the response was lost; the same key returns the stored result, still one ticket.
		replay = self.committed(self.tool("create_ticket", body, key=key))
		self.assertEqual(replay["operation_id"], first["operation_id"])
		self.assertEqual(replay["data"], data)
		self.assertEqual(self.tickets.tickets_of(op.name), [data["ticket_id"]])
		self.assertEqual(self.kinds(), ["ticket.create_ticket"])

		# E2E-33: same key, changed body -> conflict, no operation ID or result, nothing written.
		corr = self.residue.correlation("conflict")
		response = self.tool("create_ticket", {**body, "category": "faq"}, key=key, corr=corr)
		message = self.assertError(response, 409, "idempotency_conflict")
		self.assertNotIn("operation_id", message)
		self.assertOneDenialRow(
			corr["X-Correlation-ID"], result_code="idempotency_conflict", outcome="conflict"
		)
		self.assertEqual(self.kinds(), ["ticket.create_ticket"])

	def test_success_is_audited_with_allowed_diff(self) -> None:
		corr = self.residue.correlation("create")
		body = {"category": "faq", "summary": unique("ticket"), "issue": "What are your opening hours?"}
		message = self.committed(self.tool("create_ticket", body, corr=corr))
		data = message["data"]
		self.assertEqual((data["team"], data["priority"]), ("Front Desk", "Low"))
		row = self.assertOneDenialRow(  # the one row for this correlation ID: here the success row
			corr["X-Correlation-ID"],
			action=CREATE,
			outcome="success",
			result_code="committed",
			target_doctype="HD Ticket",
			target_name=data["ticket_id"],
			operation=message["operation_id"],
		)
		self.assertIn('"priority"', row.allowed_diff)

	def test_critical_text_overrides_the_claimed_category(self) -> None:
		body = {
			"category": "faq",
			"summary": unique("ticket"),
			"issue": "Opening hours? My father has chest pain.",
		}
		data = self.committed(self.tool("create_ticket", body))["data"]
		self.assertEqual((data["team"], data["priority"]), ("Front Desk", "Urgent"))  # Council C1: routed to Front Desk
		# S3-2: the stored category for a critical decision is the native Safety ticket type.
		self.assertEqual(self.tickets.ticket_row(data["ticket_id"]).ticket_type, "Safety")

	def test_verified_current_caller_gets_a_linked_ticket(self) -> None:
		contact, email = self.linked_caller()
		customer = self.tickets.hd_customer(contact)
		body = {"category": "booking", "summary": unique("ticket"), "issue": "Please move my appointment."}
		message = self.committed(self.tool("create_ticket", body))
		data = message["data"]
		row = self.tickets.ticket_row(data["ticket_id"])
		self.assertEqual((row.contact, row.raised_by, row.customer), (contact, email, customer))
		self.assertEqual(row.via_customer_portal, 1)
		self.assertEqual((row.agent_group, row.priority), ("Front Desk", "Medium"))
		self.assertIn("Please move my appointment.", row.description)
		self.assertEqual(
			(row.ai_operation, row.ai_last_operation), (message["operation_id"], message["operation_id"])
		)
		self.assertEqual(email_queue_count(), self.emails_before)

	def test_expired_verification_creates_an_unlinked_ticket(self) -> None:
		self.linked_caller(current=False)
		body = {"category": "booking", "summary": unique("ticket"), "issue": "Please move my appointment."}
		data = self.committed(self.tool("create_ticket", body))["data"]
		row = self.tickets.ticket_row(data["ticket_id"])
		self.assertFalse(row.contact)
		self.assertFalse(row.customer)

	def test_injected_identity_and_policy_fields_are_rejected(self) -> None:
		"""E2E-22 (tool level): the model cannot pass identity, routing or ticket fields."""
		base = {"category": "faq", "summary": unique("ticket"), "issue": "Hours?"}
		for extra in (
			{"contact": "Alex Rivera"},
			{"customer": "Demo Clinic - Patient A"},
			{"raised_by": "someone@example.test"},
			{"priority": "Urgent"},
			{"team": "Billing"},
			{"agent_group": "Billing"},
			{"ai_operation": "x"},
			{"category": "anything"},
		):
			corr = self.residue.correlation("inject")
			response = self.tool("create_ticket", {**base, **extra}, corr=corr)
			self.assertError(response, 400, "invalid_request")
			self.assertOneDenialRow(corr["X-Correlation-ID"], result_code="invalid_request")
		self.assertEqual(operations_for(self.ai.user), [])


class TestEscalate(TicketToolTestCase):
	def test_anonymous_escalation_creates_only_unlinked_tickets_never_transferred(self) -> None:
		"""OC-23 (a), OC-8, E2E-11: each request type -> a new unlinked assistance ticket; the handoff
		status is the contract's requested/queued, never transferred."""
		expected = {
			"callback": "requested",
			"message": "queued",
			"transfer_simulated": "queued",
			"warm_transfer": "requested",
		}
		for request_type, status in expected.items():
			message = self.committed(
				self.tool("escalate", {"request_type": request_type, "summary": unique("t")})
			)
			data = message["data"]
			self.assertEqual(data["handoff_status"], status)
			self.assertNotEqual(data["handoff_status"], "transferred")
			self.assertEqual("callback_ref" in data, request_type == "callback")
			row = self.tickets.ticket_row(data["ticket_id"])
			self.assertFalse(row.contact)
			self.assertFalse(row.customer)
			self.assertEqual(row.ai_handoff_status, status)
			self.assertEqual((row.agent_group, row.priority), ("Front Desk", "High"))
			events = [e.event_type for e in events_for(message["operation_id"])]
			self.assertEqual(events, list(PUBLISHED_METHODS[ESCALATE]["events"]))

	def test_verified_current_caller_new_escalation_links_ticket(self) -> None:
		contact, email = self.linked_caller()
		customer = self.tickets.hd_customer(contact)
		body = {"request_type": "callback", "summary": unique("ticket")}
		data = self.committed(self.tool("escalate", body))["data"]
		row = self.tickets.ticket_row(data["ticket_id"])
		self.assertEqual((row.contact, row.raised_by, row.customer), (contact, email, customer))
		self.assertEqual(row.ai_handoff_status, "requested")
		self.assertEqual(email_queue_count(), self.emails_before)

	def test_anonymous_escalation_of_an_existing_ticket_is_refused(self) -> None:
		"""OC-23 (b): anonymous + existing_ticket_id -> refused, nothing changed, durable denial row."""
		contact, email = self.tickets.contact()
		existing = self.tickets.ticket(contact=contact, raised_by=email)
		before = self.tickets.ticket_row(existing)
		corr = self.residue.correlation("anon-existing")
		body = {"request_type": "callback", "summary": unique("ticket"), "existing_ticket_id": existing}
		self.assertError(self.tool("escalate", body, corr=corr), 403, "policy_refused")
		self.assertOneDenialRow(corr["X-Correlation-ID"], reason="verification_required", outcome="denied")
		self.assertEqual(self.tickets.ticket_row(existing), before)
		self.assertEqual(operations_for(self.ai.user), [])

	def test_escalation_after_verification_expired_is_refused(self) -> None:
		"""OC-23 (c): the session was bound while verified, the verification expired -> refused."""
		contact, email = self.linked_caller(current=False)
		existing = self.tickets.ticket(contact=contact, raised_by=email)
		before = self.tickets.ticket_row(existing)
		corr = self.residue.correlation("expired")
		body = {"request_type": "callback", "summary": unique("ticket"), "existing_ticket_id": existing}
		self.assertError(self.tool("escalate", body, corr=corr), 403, "policy_refused")
		self.assertOneDenialRow(corr["X-Correlation-ID"], reason="verification_expired", outcome="denied")
		self.assertEqual(self.tickets.ticket_row(existing), before)
		self.assertEqual(operations_for(self.ai.user), [])

	def test_idle_expired_verification_is_not_current(self) -> None:
		"""The verification idle window is measured from the session's activity BEFORE the request (the
		binding ends an idle verification before it touches the activity, ``sessions.end_idle_verification``):
		an existing-ticket escalation is refused like an absolute expiry (OC-23) and a new ticket is unlinked.
		Only the verification window passes, not the session's."""
		quiet = shorten_verification_idle(self)
		contact, email = self.linked_caller()
		existing = self.tickets.ticket(contact=contact, raised_by=email)
		before = self.tickets.ticket_row(existing)
		quiet_for(session_name(self.session), quiet)
		corr = self.residue.correlation("idle")
		body = {"request_type": "callback", "summary": unique("ticket"), "existing_ticket_id": existing}
		self.assertError(self.tool("escalate", body, corr=corr), 403, "policy_refused")
		self.assertOneDenialRow(corr["X-Correlation-ID"], reason="verification_expired", outcome="denied")
		self.assertEqual(self.tickets.ticket_row(existing), before)
		self.assertEqual(operations_for(self.ai.user), [])

		quiet_for(session_name(self.session), quiet)  # whatever the refused request left behind
		new = {"category": "booking", "summary": unique("ticket"), "issue": "Please move my appointment."}
		data = self.committed(self.tool("create_ticket", new))["data"]
		row = self.tickets.ticket_row(data["ticket_id"])
		self.assertFalse(row.contact)
		self.assertFalse(row.customer)

	def test_replay_after_the_session_ended_is_refused_before_anything_is_returned(self) -> None:
		"""After the session ended, a same-key request of a committed escalation is refused with 401
		``session_expired`` (no stored result, no operation id), whatever the first call returned."""
		body = {"request_type": "callback", "summary": unique("ticket")}
		key = unique("key")
		first = self.committed(self.tool("escalate", body, key=key))
		self.assertEqual(self.committed(self.tool("escalate", body, key=key))["data"], first["data"])
		frappe.db.rollback()
		frappe.db.set_value(
			SESSION,
			session_name(self.session),
			{"state": "ended", "ended_at": sessions.utcnow()},
			update_modified=False,
		)
		frappe.db.commit()
		refused = self.assertError(self.tool("escalate", body, key=key), 401, "session_expired")
		self.assertNotIn("operation_id", refused)
		self.assertNotIn("data", refused)

	def test_verified_escalation_of_own_ticket_scope_and_replay_recheck(self) -> None:
		contact, email = self.linked_caller()
		own = self.tickets.ticket(contact=contact, raised_by=email)
		other_contact, other_email = self.tickets.contact()
		other = self.tickets.ticket(contact=other_contact, raised_by=other_email)
		key = unique("key")
		body = {"request_type": "warm_transfer", "summary": unique("ticket"), "existing_ticket_id": own}
		message = self.committed(self.tool("escalate", body, key=key))
		# Another contact's ticket is indistinguishable from a missing one (no existence leak).
		for target in (other, "999999999"):
			corr = self.residue.correlation("scope")
			self.assertError(
				self.tool("escalate", {**body, "existing_ticket_id": target}, corr=corr),
				404,
				"not_found",
			)
		data = dict(message["data"])
		# A live-transfer escalation also reports its operation's creation time: with the operation ID it
		# is the order the handoff picks a ticket's latest escalation by (`handoff.pending_handoff`).
		created = data.pop("operation_creation")
		self.assertEqual(data.pop("n"), 1)  # the first escalation of this call
		self.assertIsInstance(data.pop("live_recipients"), int)  # a count only, never names
		self.assertEqual(data, {"ticket_id": own, "handoff_status": "requested"})
		frappe.db.rollback()
		stored = frappe.db.get_value("AI Operation", message["operation_id"], "creation")
		self.assertEqual(created, stored.strftime("%Y-%m-%d %H:%M:%S.%f"))
		row = self.tickets.ticket_row(own)
		self.assertEqual(row.priority, "High")  # raised from Medium by the escalation rule
		self.assertEqual(
			(row.ai_last_operation, row.ai_handoff_status), (message["operation_id"], "requested")
		)
		self.assertFalse(row.ai_operation)  # set only by a creating operation
		self.assertEqual(self.tickets.ticket_row(other).priority, "Medium")
		self.assertEqual([e.event_type for e in events_for(message["operation_id"])], ["ticket.escalated"])

		# Same-key replay after the verification expired: authorization (incl. OC-23) is re-checked first.
		self.set_verification(contact, current=False)
		corr = self.residue.correlation("replay-expired")
		refused = self.assertError(self.tool("escalate", body, key=key, corr=corr), 403, "policy_refused")
		self.assertNotIn("operation_id", refused)

	def test_escalating_a_resolved_or_closed_ticket_is_refused(self) -> None:
		"""A ticket in the Resolved status category (Resolved and Closed) is not escalatable: refused with
		``ticket_not_open`` and the ticket row is left exactly as it was."""
		contact, email = self.linked_caller()
		for status in ("Resolved", "Closed"):
			existing = self.tickets.ticket(contact=contact, raised_by=email)
			frappe.db.set_value(
				"HD Ticket", existing, {"status": status, "status_category": ticket.CLOSED_CATEGORY}
			)
			frappe.db.commit()
			before = self.tickets.ticket_row(existing)
			corr = self.residue.correlation(f"closed-{status}")
			body = {"request_type": "callback", "summary": unique("ticket"), "existing_ticket_id": existing}
			self.assertError(self.tool("escalate", body, corr=corr), 403, "policy_refused")
			self.assertOneDenialRow(corr["X-Correlation-ID"], reason="ticket_not_open", outcome="denied")
			self.assertEqual(self.tickets.ticket_row(existing), before, status)

	def test_escalation_category_sets_the_stored_type_and_the_safety_flag(self) -> None:
		"""expected-records.md section 1: a new escalation stores the type of its optional category (the
		audit records ``category:<cat>``); an existing ticket's type changes only to Safety, and only with
		critical terms (the Safety + Urgent pair), never for a non-critical escalation."""
		contact, email = self.linked_caller()
		corr = self.residue.correlation("escalate-category")
		body = {"request_type": "callback", "summary": unique("t"), "category": "billing_complaint"}
		message = self.committed(self.tool("escalate", body, corr=corr))
		created = message["data"]["ticket_id"]
		row = self.tickets.ticket_row(created)
		self.assertEqual(
			(row.ticket_type, row.agent_group, row.priority), ("Complaint", "Front Desk", "High")
		)
		audit = self.assertOneDenialRow(
			corr["X-Correlation-ID"],
			action=ESCALATE,
			outcome="success",
			result_code="committed",
			target_doctype="HD Ticket",
			target_name=created,
			operation=message["operation_id"],
		)
		self.assertIn('"category:billing_complaint"', audit.allowed_diff)

		existing = self.tickets.ticket(contact=contact, raised_by=email)
		before = self.tickets.ticket_row(existing).ticket_type
		plain = {"request_type": "callback", "summary": unique("t"), "existing_ticket_id": existing}
		self.committed(self.tool("escalate", {**plain, "category": "booking"}))
		self.assertEqual(self.tickets.ticket_row(existing).ticket_type, before)  # not critical: unchanged

		urgent = {
			"request_type": "warm_transfer",
			"summary": "My son is missing at the pool.",
			"existing_ticket_id": existing,
		}
		self.committed(self.tool("escalate", urgent))
		row = self.tickets.ticket_row(existing)
		self.assertEqual((row.ticket_type, row.priority), ("Safety", "Urgent"))

	def test_escalation_records_the_request_type_as_the_handoff_type(self) -> None:
		"""``request_type`` lands in ``HD Ticket.ai_handoff_type`` on both a new and an existing ticket."""
		contact, email = self.linked_caller()
		for request_type in ("callback", "message", "transfer_simulated", "warm_transfer"):
			created = self.committed(
				self.tool("escalate", {"request_type": request_type, "summary": unique("t")})
			)["data"]
			self.assertEqual(self.tickets.ticket_row(created["ticket_id"]).ai_handoff_type, request_type)
			existing = self.tickets.ticket(contact=contact, raised_by=email)
			body = {"request_type": request_type, "summary": unique("t"), "existing_ticket_id": existing}
			self.committed(self.tool("escalate", body))
			self.assertEqual(self.tickets.ticket_row(existing).ai_handoff_type, request_type)

	def test_update_crash_after_domain_write_leaves_the_ticket_unchanged(self) -> None:
		"""OC-3 (post-verification crash for an update): ticket update, operation, event and audit commit in
		ONE transaction, so a crash after the domain write leaves nothing but the failure row."""
		contact, email = self.linked_caller()
		existing = self.tickets.ticket(contact=contact, raised_by=email)
		before = self.tickets.ticket_row(existing)

		def crash(name: str) -> None:
			if name == "domain_written":
				raise RuntimeError("injected crash")

		corr = self.residue.correlation("crash")
		body = {"request_type": "message", "summary": unique("ticket"), "existing_ticket_id": existing}
		with patch.object(journal, "_checkpoint", side_effect=crash):
			self.assertError(self.tool("escalate", body, corr=corr), 500, "internal_error")
		self.assertEqual(self.tickets.ticket_row(existing), before)
		self.assertEqual(operations_for(self.ai.user), [])
		self.assertOneDenialRow(corr["X-Correlation-ID"], result_code="internal_error", outcome="failed")


class TestAssignTicket(TicketToolTestCase):
	def routed_ticket(self) -> tuple[dict, str, str]:
		agent = self.tickets.agent()
		team = self.tickets.team([agent.user])
		body = {"category": "faq", "summary": unique("ticket"), "issue": "Hours?"}
		data = self.committed(self.tool("create_ticket", body))["data"]
		# Test setup only: route the ticket to the test team (the rules route to the four pilot teams).
		frappe.db.set_value("HD Ticket", data["ticket_id"], "agent_group", team, update_modified=False)
		frappe.db.commit()
		return data, agent.user, team

	def test_policy_routing_assigns_without_notification(self) -> None:
		data, agent, team = self.routed_ticket()
		body = {
			"ticket_id": data["ticket_id"],
			"assignee": agent,
			"team": team,
			"reason": "Policy routing",
			"expected_version": data["version"],
		}
		message = self.committed(self.tool("assign_ticket", body))
		self.assertEqual((message["data"]["assignee"], message["data"]["team"]), (agent, team))
		self.assertNotEqual(message["data"]["version"], data["version"])
		todos = self.tickets.open_todos(data["ticket_id"])
		self.assertEqual([(t.allocated_to, t.assigned_by) for t in todos], [(agent, self.ai.user)])
		row = self.tickets.ticket_row(data["ticket_id"])
		self.assertIn(agent, frappe.parse_json(row._assign))
		self.assertEqual(str(row.modified), message["data"]["version"])
		self.assertEqual(frappe.db.count("Notification Log", {"for_user": agent}), 0)
		self.assertEqual(
			[e.event_type for e in events_for(message["operation_id"])],
			list(PUBLISHED_METHODS[ASSIGN]["events"]),
		)

		# Reassignment is a management action (NOD-02): an assigned ticket is refused.
		corr = self.residue.correlation("again")
		again = {**body, "expected_version": message["data"]["version"]}
		self.assertError(self.tool("assign_ticket", again, corr=corr), 403, "policy_refused")
		self.assertOneDenialRow(corr["X-Correlation-ID"], reason="already_assigned")

	def test_nod_only_supervisor_with_leftover_hd_agent_is_refused_and_a_normal_agent_accepted(self) -> None:
		"""A Nod-only supervisor (``AI Team Supervisor``) with a leftover active ``HD Agent`` record and team
		membership is not an assignee: ``assign_ticket`` writes the ToDo directly, so ``refuse_assignment_share``
		never runs. A normal Helpdesk agent of the same team is accepted."""
		agent = self.tickets.agent()
		supervisor = self.residue.user("sup", [nod_access.SUPERVISOR_ROLE])
		frappe.get_doc(
			{"doctype": "HD Agent", "user": supervisor.user, "agent_name": "sup", "is_active": 1}
		).insert(ignore_permissions=True)
		self.tickets.agents.append(supervisor.user)  # removed with the other HD Agent fixtures
		# Helpdesk adds the Agent role on HD Agent insert (hd_agent.py set_user_roles); the leftover-record
		# case is a Nod-only supervisor without it.
		frappe.get_doc("User", supervisor.user).remove_roles("Agent")
		frappe.db.commit()
		self.assertTrue(nod_access.is_nod_only_principal(supervisor.user))
		self.assertTrue(frappe.db.get_value("HD Agent", supervisor.user, "is_active"))
		team = self.tickets.team([agent.user, supervisor.user])
		body = {"category": "faq", "summary": unique("ticket"), "issue": "Hours?"}
		data = self.committed(self.tool("create_ticket", body))["data"]
		frappe.db.set_value("HD Ticket", data["ticket_id"], "agent_group", team, update_modified=False)
		frappe.db.commit()
		assign = {
			"ticket_id": data["ticket_id"],
			"assignee": supervisor.user,
			"team": team,
			"reason": "Policy routing",
			"expected_version": data["version"],
		}
		corr = self.residue.correlation("assign-supervisor")
		self.assertError(self.tool("assign_ticket", assign, corr=corr), 403, "policy_refused")
		self.assertOneDenialRow(
			corr["X-Correlation-ID"], result_code="policy_refused", reason="assignee_not_eligible"
		)
		self.assertEqual(self.tickets.open_todos(data["ticket_id"]), [])

		accepted = self.committed(self.tool("assign_ticket", {**assign, "assignee": agent.user}))
		self.assertEqual(accepted["data"]["assignee"], agent.user)
		self.assertEqual([t.allocated_to for t in self.tickets.open_todos(data["ticket_id"])], [agent.user])

	def test_disabled_user_and_ai_role_holder_with_an_hd_agent_record_are_not_assignees(self) -> None:
		"""``management._assignee_eligible`` checks, here too (same helper rules): a disabled user and an
		``AI Receptionist`` holder are refused even with an active ``HD Agent`` record and team membership; an
		ordinary agent of the team is accepted."""
		agent = self.tickets.agent()
		disabled = self.tickets.agent("disabled")
		ai_holder = self.residue.user("ai-holder", ["Agent", AI_RECEPTIONIST], ai_with_desk_role=True)
		frappe.get_doc(
			{"doctype": "HD Agent", "user": ai_holder.user, "agent_name": "ai-holder", "is_active": 1}
		).insert(ignore_permissions=True)
		self.tickets.agents.append(ai_holder.user)
		frappe.db.set_value("User", disabled.user, "enabled", 0)
		frappe.db.commit()
		team = self.tickets.team([agent.user, disabled.user, ai_holder.user])
		body = {"category": "faq", "summary": unique("ticket"), "issue": "Hours?"}
		data = self.committed(self.tool("create_ticket", body))["data"]
		frappe.db.set_value("HD Ticket", data["ticket_id"], "agent_group", team, update_modified=False)
		frappe.db.commit()
		assign = {
			"ticket_id": data["ticket_id"],
			"team": team,
			"reason": "Policy routing",
			"expected_version": data["version"],
		}
		for label, assignee in (("disabled", disabled.user), ("ai", ai_holder.user)):
			corr = self.residue.correlation(f"assign-{label}")
			self.assertError(
				self.tool("assign_ticket", {**assign, "assignee": assignee}, corr=corr), 403, "policy_refused"
			)
			self.assertOneDenialRow(
				corr["X-Correlation-ID"], result_code="policy_refused", reason="assignee_not_eligible"
			)
		self.assertEqual(self.tickets.open_todos(data["ticket_id"]), [])

		accepted = self.committed(self.tool("assign_ticket", {**assign, "assignee": agent.user}))
		self.assertEqual(accepted["data"]["assignee"], agent.user)

	def test_ai_principal_cannot_read_assignment_todos_but_the_assignee_can(self) -> None:
		"""P3 (f): the assignment ToDo is owned by the AI principal (its owner and ``assigned_by``), which
		native ToDo permissions would let it read - for every ticket it ever assigned, outside any
		session. Every read path is closed for AI principals; the assigned agent still reads it. Over HTTP the
		closing layer is now the central request gate (403 on every path, no audit row for ``ToDo``); the
		``ToDo`` read hooks are asserted in-process in this test."""
		agent = self.tickets.agent()
		team = self.tickets.team([agent.user])
		body = {"category": "faq", "summary": unique("ticket"), "issue": "Hours?"}
		data = self.committed(self.tool("create_ticket", body))["data"]
		frappe.db.set_value("HD Ticket", data["ticket_id"], "agent_group", team, update_modified=False)
		frappe.db.commit()
		assign = {
			"ticket_id": data["ticket_id"],
			"assignee": agent.user,
			"team": team,
			"reason": unique("routing-reason"),
			"expected_version": data["version"],
		}
		self.committed(self.tool("assign_ticket", assign))
		todo = self.tickets.open_todos(data["ticket_id"])[0].name

		# Over HTTP the request gate declines every native request of an AI role holder: HTTP 403
		# ``PermissionError`` for the read AND the lists (they used to answer an empty 200). The read by name
		# names the ticket the ToDo references, so its one row names the ticket (``ToDo`` itself is not audited;
		# ``boundary._referenced_target`` reads the stored row). The lists name no record and leave no row.
		corr = self.residue.correlation("todo-read")
		denied = http("GET", f"/api/resource/ToDo/{todo}", headers={**self.ai.auth, **corr})
		self.assertEqual(denied.status, 403, denied.body)
		self.assertEqual(error_type(denied.body), "PermissionError", denied.body)
		self.assertNotIn(assign["reason"], str(denied.body))
		self.assertNotIn(todo, str(denied.body))
		self.assertOneDenialRow(
			corr["X-Correlation-ID"],
			actor=self.ai.user,
			result_code="permission_denied",
			reason="native_permission_layer",
			target_doctype="HD Ticket",
			target_name=data["ticket_id"],
		)
		for path, query in (
			("/api/resource/ToDo", {"fields": '["name","description","reference_name"]'}),
			("/api/method/frappe.client.get_list", {"doctype": "ToDo", "fields": '["name","description"]'}),
		):
			corr = self.residue.correlation("todo-list")
			listing = http("GET", path, headers={**self.ai.auth, **corr}, query=query)
			self.assertEqual(listing.status, 403, listing.body)
			self.assertEqual(error_type(listing.body), "PermissionError", listing.body)
			self.assertNotIn(todo, str(listing.body))
			self.assertNotIn(assign["reason"], str(listing.body))
			self.assertEqual(self.residue.audit_by_correlation(corr["X-Correlation-ID"]), [])
		# The guard itself, in-process as the AI principal and for the real ToDo row (``todo_has_permission``
		# reads its reference): read denied and recorded against the ticket, list condition ``1=0``, writes
		# left to the ``validate`` guard; the assignee (a Helpdesk agent) is unaffected.
		frappe.db.rollback()
		frappe.set_user(self.ai.user)
		frappe.local.ai_protected_denial = None
		try:
			self.assertFalse(ticket_guard.todo_has_permission(todo, "read", self.ai.user))
			recorded = frappe.local.ai_protected_denial
			self.assertEqual(ticket_guard.todo_permission_query_conditions(self.ai.user), "1=0")
		finally:
			frappe.set_user("Administrator")
			frappe.local.ai_protected_denial = None
			frappe.db.rollback()
		self.assertEqual(
			recorded,
			{
				"doctype": "HD Ticket",
				"name": data["ticket_id"],
				"result_code": "permission_denied",
				"reason": "native_permission_layer",
				"fields": None,
			},
		)
		self.assertTrue(ticket_guard.todo_has_permission(todo, "read", agent.user))
		self.assertIsNone(ticket_guard.todo_permission_query_conditions(agent.user))
		seen = http("GET", f"/api/resource/ToDo/{todo}", headers=agent.auth)
		self.assertEqual(seen.status, 200, seen.body)
		self.assertEqual(seen.body["data"]["allocated_to"], agent.user)

	def test_ai_role_holders_cannot_read_assignment_comments_but_the_assignee_can(self) -> None:
		agent = self.tickets.agent()
		team = self.tickets.team([agent.user])
		body = {"category": "faq", "summary": unique("ticket"), "issue": "Hours?"}
		data = self.committed(self.tool("create_ticket", body))["data"]
		frappe.db.set_value("HD Ticket", data["ticket_id"], "agent_group", team, update_modified=False)
		frappe.db.commit()
		assign = {
			"ticket_id": data["ticket_id"],
			"assignee": agent.user,
			"team": team,
			"reason": unique("comment-reason"),
			"expected_version": data["version"],
		}
		self.committed(self.tool("assign_ticket", assign))
		comment = frappe.db.get_value(
			"Comment",
			{
				"reference_doctype": "HD Ticket",
				"reference_name": data["ticket_id"],
				"comment_type": "Assigned",
			},
			"name",
		)
		self.assertIsNotNone(comment)
		trusted = self.residue.user("trusted", ["AI Trusted Runtime"])

		# Over HTTP both AI roles are declined by the request gate on every path below: HTTP 403
		# ``PermissionError`` (the lists and the count no longer answer an empty 200). ``Comment`` is not an
		# audited DocType, so a request naming no record leaves no row (the lists and the count); the two reads
		# by name name the comment, and the audit attributes them to the ticket it references
		# (``boundary._referenced_target`` reads the stored row), one row each. The ``Comment`` hooks themselves
		# are asserted in-process at the end.
		def declined(principal, method, path, *, audited=False, **kwargs):
			corr = self.residue.correlation("comment-read")
			response = http(method, path, headers={**principal.auth, **corr}, **kwargs)
			self.assertEqual(response.status, 403, response.body)
			self.assertEqual(error_type(response.body), "PermissionError", response.body)
			self.assertNotIn(comment, str(response.body))
			self.assertNotIn(assign["reason"], str(response.body))
			if not audited:
				self.assertEqual(self.residue.audit_by_correlation(corr["X-Correlation-ID"]), [])
				return
			self.assertOneDenialRow(
				corr["X-Correlation-ID"],
				actor=principal.user,
				result_code="permission_denied",
				reason="native_permission_layer",
				target_doctype="HD Ticket",
				target_name=data["ticket_id"],
			)

		for principal in (self.ai, trusted):
			for method, path, kwargs in (
				("GET", f"/api/resource/Comment/{comment}", {}),
				("GET", "/api/method/frappe.client.get", {"query": {"doctype": "Comment", "name": comment}}),
			):
				declined(principal, method, path, audited=True, **kwargs)
			for method, path, kwargs in (
				(
					"GET",
					"/api/resource/Comment",
					{"query": {"fields": '["name","content","reference_name"]'}},
				),
				(
					"GET",
					"/api/method/frappe.client.get_list",
					{"query": {"doctype": "Comment", "fields": '["name","content"]'}},
				),
				("GET", "/api/method/frappe.client.get_count", {"query": {"doctype": "Comment"}}),
				(
					"POST",
					"/api/method/frappe.desk.reportview.get",
					{"data": {"doctype": "Comment", "fields": '["name","content"]'}},
				),
			):
				declined(principal, method, path, **kwargs)

		# The ``Comment`` guard, in-process as each AI role and for the real comment (``comment_has_permission``
		# reads its reference): read denied and recorded against the ticket, list condition ``1=0``; the
		# assignee (a Helpdesk agent) is unaffected.
		for principal in (self.ai, trusted):
			frappe.db.rollback()
			frappe.set_user(principal.user)
			frappe.local.ai_protected_denial = None
			try:
				self.assertFalse(ticket_guard.comment_has_permission(comment, "read", principal.user))
				recorded = frappe.local.ai_protected_denial
				self.assertEqual(ticket_guard.comment_permission_query_conditions(principal.user), "1=0")
			finally:
				frappe.set_user("Administrator")
				frappe.local.ai_protected_denial = None
				frappe.db.rollback()
			self.assertEqual(
				recorded,
				{
					"doctype": "HD Ticket",
					"name": data["ticket_id"],
					"result_code": "permission_denied",
					"reason": "native_permission_layer",
					"fields": None,
				},
			)
		self.assertTrue(ticket_guard.comment_has_permission(comment, "read", agent.user))
		self.assertIsNone(ticket_guard.comment_permission_query_conditions(agent.user))

		seen = http("GET", f"/api/resource/Comment/{comment}", headers=agent.auth)
		self.assertEqual(seen.status, 200, seen.body)
		self.assertIn(assign["reason"], str(seen.body["data"]["content"]))

	def test_native_teams_no_decision_routes_to_are_not_routable(self) -> None:
		"""expected-records.md section 1 (C1): Billing, Clinical Escalations and Privacy Review are never a
		routing target, so assign_ticket refuses each one with team_not_routable, and nothing is assigned."""
		data, agent, _team = self.routed_ticket()
		body = {
			"ticket_id": data["ticket_id"],
			"assignee": agent,
			"team": "Front Desk",
			"reason": "Policy routing",
			"expected_version": data["version"],
		}
		for native in ticket_rules.NON_ROUTABLE_TEAMS:
			corr = self.residue.correlation("assign-native")
			response = self.tool("assign_ticket", {**body, "team": native}, corr=corr)
			self.assertError(response, 403, "policy_refused")
			self.assertOneDenialRow(
				corr["X-Correlation-ID"], result_code="policy_refused", reason="team_not_routable"
			)
		self.assertEqual(self.tickets.open_todos(data["ticket_id"]), [])

	def test_refusals_leave_the_ticket_unassigned(self) -> None:
		data, agent, team = self.routed_ticket()
		outsider = self.tickets.agent("outsider")
		native = self.tickets.ticket()
		body = {
			"ticket_id": data["ticket_id"],
			"assignee": agent,
			"team": team,
			"reason": "Policy routing",
			"expected_version": data["version"],
		}
		cases = (
			({"expected_version": "2000-01-01 00:00:00"}, 409, "version_conflict", "version_mismatch"),
			({"team": "Sales"}, 403, "policy_refused", "team_not_routed"),  # not a team of this app
			({"team": "Billing"}, 403, "policy_refused", "team_not_routable"),
			({"assignee": outsider.user}, 403, "policy_refused", "assignee_not_eligible"),
			({"approval_id": "x"}, 403, "policy_refused", "approval_path_not_available"),
			({"ticket_id": native}, 404, "not_found", "not_found"),  # not created by this principal
		)
		for change, status, code, reason in cases:
			corr = self.residue.correlation("assign-refused")
			self.assertError(self.tool("assign_ticket", {**body, **change}, corr=corr), status, code)
			self.assertOneDenialRow(corr["X-Correlation-ID"], result_code=code, reason=reason)
		self.assertEqual(self.tickets.open_todos(data["ticket_id"]), [])
		self.assertEqual(self.kinds(), ["ticket.create_ticket"])

		# Another AI principal cannot route this principal's ticket.
		other = self.residue.user("ai2", [AI_RECEPTIONIST])
		corr = self.residue.correlation("assign-other")
		response = raw_tool(other, "assign_ticket", body, corr=corr, session=self.residue.ai_session(other))
		self.assertError(response, 404, "not_found")
		# Nor can the same principal from another session (the ticket records its real session).
		corr = self.residue.correlation("assign-other-session")
		response = raw_tool(
			self.ai, "assign_ticket", body, corr=corr, session=self.residue.ai_session(self.ai)
		)
		self.assertError(response, 404, "not_found")
		self.assertOneDenialRow(corr["X-Correlation-ID"], result_code="not_found", reason="not_found")
		# Without a session the boundary refuses before the method runs (SEC-02b binding).
		corr = self.residue.correlation("assign-unbound")
		self.assertError(raw_tool(self.ai, "assign_ticket", body, corr=corr), 401, "unauthenticated")
		self.assertOneDenialRow(corr["X-Correlation-ID"], reason="ai_session_required")
		self.assertEqual(self.tickets.open_todos(data["ticket_id"]), [])


class TestToolBoundary(TicketToolTestCase):
	def test_keys_roles_administrator_and_verbs(self) -> None:
		agent = self.tickets.agent()
		admin = frappe._dict(auth=self.admin_auth())
		bodies = {
			"create_ticket": {"category": "faq", "summary": unique("ticket"), "issue": "Hours?"},
			"escalate": {"request_type": "callback", "summary": unique("ticket")},
			"assign_ticket": {
				"ticket_id": "1",
				"assignee": agent.user,
				"team": "Billing",
				"reason": "x",
				"expected_version": "x",
			},
		}
		for method, body in bodies.items():
			corr = self.residue.correlation("nokey")
			self.assertError(self.tool(method, body, idempotent=False, corr=corr), 400, "invalid_request")
			self.assertOneDenialRow(corr["X-Correlation-ID"], reason="idempotency_key_required")
			corr = self.residue.correlation("staff")
			self.assertError(raw_tool(agent, method, body, corr=corr), 403, "forbidden")
			self.assertOneDenialRow(corr["X-Correlation-ID"], actor=agent.user, reason="role_missing")
			corr = self.residue.correlation("admin")
			self.assertError(raw_tool(admin, method, body, corr=corr), 403, "forbidden")
			self.assertOneDenialRow(corr["X-Correlation-ID"], reason="administrator_not_ai_principal")
			corr = self.residue.correlation("get")
			self.assertError(self.tool(method, body, corr=corr, http_method="GET"), 405, "method_not_allowed")
		self.assertEqual(operations_for(self.ai.user), [])

	def test_outbound_backstop_refuses_email_queue_rows_inside_tool_writes(self) -> None:
		"""K3 backstop: whatever the site configuration, a ticket tool write cannot queue an email row."""
		email = frappe.get_doc({"doctype": "Email Queue", "status": "Not Sent", "message": "x"})
		for context in (ticket_guard.ai_ticket_write, ticket_guard.ai_assignment_write):
			with context(), self.assertRaises(PolicyRefused):
				email.insert(ignore_permissions=True)
		frappe.db.rollback()
		ticket_guard.refuse_outbound_during_ai_write(email)  # outside a tool write: no effect

	def test_acknowledgement_and_agent_reply_emails_enabled_still_queue_nothing(self) -> None:
		"""K3 is off on the pilot site; even with Helpdesk's acknowledgement and reply-to-agent emails
		switched on, the tools queue nothing (tearDown asserts the Email Queue count)."""
		fields = ("send_acknowledgement_email", "enable_reply_email_to_agent")
		previous = {f: frappe.db.get_single_value("HD Settings", f) for f in fields}

		def restore() -> None:
			frappe.db.rollback()
			for field, value in previous.items():
				frappe.db.set_single_value("HD Settings", field, value)
			frappe.db.commit()

		self.addCleanup(restore)
		for field in fields:
			frappe.db.set_single_value("HD Settings", field, 1)
		frappe.db.commit()
		self.committed(
			self.tool("create_ticket", {"category": "faq", "summary": unique("t"), "issue": "Hours?"})
		)
		self.committed(self.tool("escalate", {"request_type": "message", "summary": unique("t")}))
