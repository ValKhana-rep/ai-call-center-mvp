"""LEAK-01 (Gate A G-49): contact details in a management proposal reason are masked.

* ``call_redaction.redact_contact`` unit cases (phone numbers and e-mail addresses only);
* ``management.request_action`` masks ``reason`` before the payload, the journal fingerprint and the action hash,
  so approval and execution still bind the stored text;
* the ``mask_proposal_reason_contacts`` patch scrubs lapsed legacy rows and leaves live ones alone.

Contact values are synthetic (a ``+1 876 555 01xx`` number, ``@mail-leak.test`` addresses); nothing is sent.
Everything a test commits is removed in cleanup (the CI residue check counts proposals).
"""

from __future__ import annotations

import io
import json
import re
from contextlib import redirect_stdout
from datetime import timedelta
from typing import Any
from unittest import mock

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import now_datetime

from ai_call_center import boundary, call_redaction, journal, management
from ai_call_center.patches.v0_1 import mask_proposal_reason_contacts as patch
from ai_call_center.patches.v0_1 import mask_proposal_reason_residuals as residuals_patch
from ai_call_center.tests.support import operations_for, unique
from ai_call_center.tests.test_nod02c_management import PROPOSAL, TICKET, ManagementTestCase

PHONE = "+1 876 555 0199"
PHONE_LEAK = "876 555 0199"
EMAIL = "jo.contact@mail-leak.test"
OPERATION = "AI Operation"


class TestRedactContact(FrappeTestCase):
	def test_phone_numbers_and_emails_are_masked(self) -> None:
		cases = {
			f"call {PHONE} now": "call [redacted:phone] now",
			"call 876-555-0199": "call [redacted:phone]",
			"call (876) 555 0199 today": "call [redacted:phone] today",
			"call 876.555.0199": "call [redacted:phone]",
			"call +18765550199": "call [redacted:phone]",
			"call 5550199": "call [redacted:phone]",  # 7 digits: the lower bound
			"call 123456789012345": "call [redacted:phone]",  # 15 digits
			"call 1234567890123456": "call [redacted:phone]",  # 16 digits: no upper bound, fails closed
			"call 876\u00a0555\u00a00199": "call [redacted:phone]",  # no-break space
			"call 876\u202f555\u202f0199": "call [redacted:phone]",  # narrow no-break space
			"call 876\u2013555\u20130199": "call [redacted:phone]",  # en dash
			f"mail {EMAIL}": "mail [redacted:email]",
			f"{EMAIL} / {PHONE}": "[redacted:email] / [redacted:phone]",
		}
		for text, expected in cases.items():
			with self.subTest(text):
				self.assertEqual(call_redaction.redact_contact(text)[0], expected)

	def test_the_count_is_the_number_of_replacements(self) -> None:
		self.assertEqual(
			call_redaction.redact_contact(f"{EMAIL} and {PHONE} and 5550199"),
			(
				"[redacted:email] and [redacted:phone] and [redacted:phone]",
				3,
			),
		)
		self.assertEqual(call_redaction.redact_contact("nothing to mask"), ("nothing to mask", 0))

	def test_ticket_ids_short_numbers_and_ordinary_words_are_not_masked(self) -> None:
		for text in (
			"Reassign for coverage, HD Ticket 0032 backlog",
			"Customer account manager asked",
			"Customer asked, code review pending",
			"Callback at 4 pm, ref 12345, floor 3",
			"123456 is six digits",  # below the 7 digit lower bound
			"Workload balancing after shift change",
		):
			with self.subTest(text):
				self.assertEqual(call_redaction.redact_contact(text), (text, 0))

	def test_iso_dates_are_left_alone_but_a_phone_next_to_one_is_masked(self) -> None:
		cases = {
			"expires 2026-12-01": "expires 2026-12-01",
			"(2026-12-01) fine": "(2026-12-01) fine",
			"on 2026-12-01 call 876-555-0199": "on 2026-12-01 call [redacted:phone]",
			"2026-12-01 876 555 0199": "2026-12-01 [redacted:phone]",
		}
		for text, expected in cases.items():
			with self.subTest(text):
				self.assertEqual(call_redaction.redact_contact(text)[0], expected)

	def test_masking_is_idempotent(self) -> None:
		once, _ = call_redaction.redact_contact(f"{EMAIL} {PHONE} HD Ticket 0032")
		self.assertEqual(call_redaction.redact_contact(once), (once, 0))

	def test_long_runs_and_adjacent_phones_are_masked_whole(self) -> None:
		cases = {
			"call 876 555 0199 876 555 0200": "call [redacted:phone]",  # two phones, 20 digits
			"call 876 555 0199 12345678": "call [redacted:phone]",
			"call 876-555-0199, (876) 555 0200": "call [redacted:phone], [redacted:phone]",
			"1234567890123456789012345": "[redacted:phone]",
		}
		for text, expected in cases.items():
			with self.subTest(text):
				self.assertEqual(call_redaction.redact_contact(text)[0], expected)

	def test_a_phone_and_a_date_are_masked_and_kept_in_either_order_and_an_invalid_date_is_masked(
		self,
	) -> None:
		cases = {
			"876 555 0199 (2026-12-01)": "[redacted:phone] (2026-12-01)",
			"(2026-12-01) 876 555 0199": "(2026-12-01) [redacted:phone]",
			"876 555 0199 2026-12-01": "[redacted:phone] 2026-12-01",
			"2026-12-01 876 555 0199 2026-12-02": "2026-12-01 [redacted:phone] 2026-12-02",
			"2026-12-01 - 2026-12-02": "2026-12-01 - 2026-12-02",
			"bad 2026-99-99": "bad [redacted:phone]",  # not a calendar date: 8 digits, masked as a run
			"bad 2026-13-01": "bad [redacted:phone]",
			"bad 2026-12-32": "bad [redacted:phone]",
			"2026-12-018765550199": "[redacted:phone]",  # a date glued to a phone is not a standalone date
			"876-555-2026-12-01": "[redacted:phone]",
			# a date shape that is not a calendar date is no delimiter: the whole run is masked (Sol R2 blocker 1)
			"bad 2026-02-29": "bad [redacted:phone]",  # 2026 is not a leap year
			"bad 2026-04-31": "bad [redacted:phone]",  # April has 30 days
			"leap 2024-02-29": "leap 2024-02-29",  # a real date: kept (control)
			"0876-11-22 33 44": "[redacted:phone]",  # year outside 19xx/20xx: not a date, masked as a run
			# digits attached to a real date by any supported dash join one run, ASCII and Unicode alike (Sol R3)
			"x 2026-02-28-12": "x [redacted:phone]",
			"x 12-2026-02-28": "x [redacted:phone]",
			"x 2026-02-28–12": "x [redacted:phone]",  # en dash after the date
			"x 12–2026-02-28": "x [redacted:phone]",  # en dash before the date
			"x 2026-02-28‐12": "x [redacted:phone]",  # hyphen (U+2010)
			"x 12―2026-02-28": "x [redacted:phone]",  # horizontal bar (U+2015)
			"x 2026-02-28": "x 2026-02-28",  # a standalone real date: kept (control)
			"x 2026-02-28 – 2026-03-01": "x 2026-02-28 – 2026-03-01",  # a spaced dash range: both kept
		}
		for text, expected in cases.items():
			with self.subTest(text):
				self.assertEqual(call_redaction.redact_contact(text)[0], expected)

	def test_a_ticket_id_inside_a_run_of_seven_or_more_digits_is_masked_with_it(self) -> None:
		"""No ticket exemption (Sol R2 blocker 1): over-redaction is accepted, a leak is not. A standalone ticket ID
		(under 7 digits, no adjacent digits) still survives (``test_ticket_ids_short_numbers_...``)."""
		cases = {
			"call 5550 (199)": "call [redacted:phone])",  # 7 digits with a parenthesized tail; the closing paren is outside the run
			"HD Ticket 0032 (876) 555 0199": "HD Ticket [redacted:phone]",
			"ticket 12345 (876) 555 0199 now": "ticket [redacted:phone] now",
			"HD Ticket 0032 and 876 555 0199": "HD Ticket 0032 and [redacted:phone]",  # words end a run
			"HD Ticket 0032": "HD Ticket 0032",
			"+1 (876) 555 0199": "[redacted:phone]",
		}
		for text, expected in cases.items():
			with self.subTest(text):
				self.assertEqual(call_redaction.redact_contact(text)[0], expected)

	def test_a_line_break_never_joins_two_runs(self) -> None:
		cases = {
			"876 555 0199\n876 555 0200": "[redacted:phone]\n[redacted:phone]",
			"4\n5\n6\n7\n8\n9\n0": "4\n5\n6\n7\n8\n9\n0",  # seven digits on seven lines: no run
			"ticket 0032\n(876) 555 0199": "ticket 0032\n[redacted:phone]",
		}
		for text, expected in cases.items():
			with self.subTest(text):
				self.assertEqual(call_redaction.redact_contact(text)[0], expected)

	def test_whole_address_email_matching(self) -> None:
		cases = {
			"mail jo@ex\u00e4mple.test now": "mail [redacted:email] now",  # Unicode domain label
			"mail jo@example.xn--p1ai now": "mail [redacted:email] now",  # punycode label, whole
			"mail jo@xn--bcher-kva.example now": "mail [redacted:email] now",
			"mail jo!contact@example.test": "mail [redacted:email]",  # local part punctuation, whole address
			"mail a_b+c/d=e?f'g@example.test": "mail [redacted:email]",
			"mail {jo}|x~y^z@example.test.": "mail [redacted:email].",  # sentence period stays
			"mail j\u00f6@m\u00fcnchen.de": "mail [redacted:email]",
		}
		for text, expected in cases.items():
			with self.subTest(text):
				self.assertEqual(call_redaction.redact_contact(text)[0], expected)
		# the call-summary rule is a separate matcher and still the ASCII one
		self.assertNotEqual(call_redaction.RULES[0][1], call_redaction.CONTACT_RULES[0][1])

	def test_worst_case_expansion_is_bounded_and_nothing_is_cut(self) -> None:
		for unit, kind in (("a@b.c ", "email"), ("1234567 a ", "phone")):
			with self.subTest(kind):
				raw = unit * (500 // len(unit))
				self.assertLessEqual(len(raw), management.REASON_MAX_CHARS)
				masked = management.mask_reason(raw)
				self.assertEqual(masked.count(f"[redacted:{kind}]"), 500 // len(unit))
				self.assertGreater(len(masked), management.REASON_MAX_CHARS)  # expanded, not cut back
				self.assertLess(len(masked), 4000)  # far inside a Small Text column (65,535 bytes)


class TestReasonMasking(ManagementTestCase):
	def test_reason_is_stored_masked_args_intact_and_approval_and_execution_bind_it(self) -> None:
		s = self.proposed(reason=f"customer callback number {PHONE}, email {EMAIL}")
		row = self.proposal(s["proposal"])
		masked = "customer callback number [redacted:phone], email [redacted:email]"
		self.assertEqual(row.reason, masked)
		# structured args are not masked: the assignee is an e-mail by design and reassignment depends on it
		self.assertEqual(json.loads(row.args_json), {"assignee": s["assignee"]})
		# the action hash and the journal fingerprint are over the MASKED reason, not the raw one
		self.assertEqual(row.action_hash, management._row_action_hash(row))
		payload = {
			"action": "reassign_ticket",
			"target_id": s["ticket"],
			"args": {"assignee": s["assignee"]},
			"reason": masked,
			"expected_version": row.expected_version,
		}
		fingerprint = journal.request_fingerprint(management.KIND_REQUEST, (TICKET, s["ticket"]), payload)
		self.assertEqual(
			frappe.db.get_value(OPERATION, row.request_operation, "request_fingerprint"), fingerprint
		)
		self.assertNotEqual(
			fingerprint,
			journal.request_fingerprint(
				management.KIND_REQUEST,
				(TICKET, s["ticket"]),
				{**payload, "reason": f"customer callback number {PHONE}, email {EMAIL}"},
			),
		)
		# approve and execute still succeed: the binding is over the stored text
		approve = self.approve(s["desk"], s["proposal"])
		self.assertEqual(approve.status, 200, approve.body)
		execute = self.execute(s["requester"], s["proposal"], approve.message["data"]["approval_id"])
		self.assertEqual(execute.status, 200, execute.body)
		self.assertEqual(execute.message["data"]["assignee"], s["assignee"])
		# no contact detail anywhere: proposal row, every operation of both principals, every audit row
		frappe.db.rollback()
		rows = [dict(self.proposal(s["proposal"]))]
		operations = operations_for(s["requester"].user) + operations_for(s["approver"].user)
		audit = self.residue.audit_rows()
		self.assertTrue(operations and audit)
		for label, data in (("proposal", rows), ("operations", operations), ("audit", audit)):
			text = json.dumps(data, default=str)
			for leaked in (PHONE_LEAK, "8765550199", "jo.contact", "mail-leak"):
				with self.subTest(f"{label}: {leaked}"):
					self.assertNotIn(leaked, text)

	def test_ticket_ids_and_ordinary_words_survive_in_the_stored_reason(self) -> None:
		reason = "Reassign HD Ticket 0032: account manager asked, code review at 4 pm 2026-12-01"
		s = self.proposed(reason=reason)
		self.assertEqual(self.proposal(s["proposal"]).reason, reason)

	def test_a_reason_that_is_only_a_phone_number_is_stored_as_the_placeholder(self) -> None:
		s = self.proposed(reason=PHONE)
		row = self.proposal(s["proposal"])
		self.assertEqual(row.reason, "[redacted:phone]")
		self.assertEqual(row.action_hash, management._row_action_hash(row))
		approve = self.approve(s["desk"], s["proposal"])
		self.assertEqual(approve.status, 200, approve.body)

	def test_masking_that_lengthens_the_text_keeps_the_whole_text_and_distinct_suffixes_conflict(
		self,
	) -> None:
		head = "a 1234567 " * 45  # 450 raw characters; every 7 digit run grows from 7 to 16 characters
		reason_a = head + "final note ALPHA"
		reason_b = head + "final note BETA"
		self.assertLessEqual(
			len(reason_a), management.REASON_MAX_CHARS
		)  # the raw ingress limit still applies
		requester = self.manager("requester")
		assignee = self.agent()
		ticket = self.ticket()
		key = unique("key")
		first = self.request(requester, ticket, args={"assignee": assignee}, reason=reason_a, key=key)
		self.assertEqual(first.status, 200, first.body)
		stored = self.proposal(first.message["data"]["proposal_id"]).reason
		self.assertEqual(stored, management.mask_reason(reason_a))
		self.assertGreater(len(stored), management.REASON_MAX_CHARS)  # not cut back to 500
		self.assertTrue(stored.endswith("final note ALPHA"))  # the trailing non-contact text survives
		self.assertEqual(stored.count("[redacted:phone]"), 45)
		self.assertEqual(
			re.sub(r"\[redacted:phone\]", "", stored).count("["), 0
		)  # every placeholder is whole
		self.assertNotIn("1234567", stored)
		# a distinct non-contact suffix under the same key is a different request: 409, not a replay
		other = self.request(requester, ticket, args={"assignee": assignee}, reason=reason_b, key=key)
		self.assertEqual(other.status, 409, other.body)

	def test_the_same_key_and_the_same_raw_reason_is_a_replay(self) -> None:
		requester = self.manager("requester")
		assignee = self.agent()
		ticket = self.ticket()
		key = unique("key")
		reason = f"call {PHONE}"
		first = self.request(requester, ticket, args={"assignee": assignee}, reason=reason, key=key)
		self.assertEqual(first.status, 200, first.body)
		replay = self.request(requester, ticket, args={"assignee": assignee}, reason=reason, key=key)
		self.assertEqual(replay.status, 200, replay.body)
		self.assertEqual(replay.message["operation_id"], first.message["operation_id"])
		self.assertEqual(replay.message["data"]["proposal_id"], first.message["data"]["proposal_id"])

	def test_the_same_key_with_another_raw_reason_that_masks_alike_is_also_a_replay(self) -> None:
		# Documented behaviour (review finding 6): the fingerprint is over the MASKED payload, as for call
		# summaries (api/calls.py), so two raw reasons that differ only in the masked number are one request.
		requester = self.manager("requester")
		assignee = self.agent()
		ticket = self.ticket()
		key = unique("key")
		first = self.request(
			requester, ticket, args={"assignee": assignee}, reason="call +1 876 555 0148", key=key
		)
		self.assertEqual(first.status, 200, first.body)
		replay = self.request(
			requester, ticket, args={"assignee": assignee}, reason="call +1 876 555 0177", key=key
		)
		self.assertEqual(replay.status, 200, replay.body)
		self.assertEqual(replay.message["operation_id"], first.message["operation_id"])
		# a genuinely different reason under the same key still conflicts
		other = self.request(
			requester, ticket, args={"assignee": assignee}, reason="a different reason", key=key
		)
		self.assertEqual(other.status, 409, other.body)


class TestMaskPatch(ManagementTestCase):
	"""``patches.v0_1.mask_proposal_reason_contacts`` over legacy rows inserted with raw reasons."""

	def legacy(self, status: str, reason: str, *, expires_in: int, approval_in: int | None = None) -> Any:
		"""A proposal as ``request_action`` stored it BEFORE the fix: raw reason, hash and fingerprint over it."""
		requester = self.requester_user
		ticket = self.ticket_name
		now = now_datetime()
		version = "2026-12-01 10:00:00.000000"
		payload = {
			"action": "request_callback",
			"target_id": ticket,
			"args": {},
			"reason": reason,
			"expected_version": version,
		}
		op = frappe.get_doc(
			{
				"doctype": OPERATION,
				"session_id": "none",
				"kind": management.KIND_REQUEST,
				"idempotency_key": unique("legacy"),
				"request_fingerprint": journal.request_fingerprint(
					management.KIND_REQUEST, (TICKET, ticket), payload
				),
				"status": "committed",
				"target_doctype": TICKET,
				"target_name": ticket,
			}
		)
		op.flags.ignore_links = True
		doc = frappe.get_doc(
			{
				"doctype": PROPOSAL,
				"principal_id": requester,
				"action": "request_callback",
				"status": status,
				"target_doctype": TICKET,
				"target_name": ticket,
				"args_json": "{}",
				"reason": reason,
				"expected_version": version,
				"assignment_fingerprint": "legacy-fingerprint",
				"action_hash": management.action_hash(
					principal_id=requester,
					action="request_callback",
					target_doctype=TICKET,
					target_name=ticket,
					args={},
					reason=reason,
					expected_version=version,
					assignment_fingerprint="legacy-fingerprint",
				),
				"expires_at": now + timedelta(minutes=expires_in),
				"approval_expires_at": now + timedelta(minutes=approval_in)
				if approval_in is not None
				else None,
				"policy_version": boundary.POLICY_VERSION,
			}
		)
		doc.flags.ignore_links = True
		with boundary.trusted_write():
			op.insert(ignore_permissions=True)
			doc.request_operation = op.name
			doc.insert(ignore_permissions=True)
		frappe.db.commit()
		self.proposals.add(doc.name)
		self.addCleanup(self._drop_operation, op.name)
		return frappe._dict(name=doc.name, operation=op.name, action_hash=doc.action_hash, reason=reason)

	def _drop_operation(self, name: str) -> None:
		frappe.db.rollback()
		frappe.db.delete(OPERATION, {"name": name})
		frappe.db.commit()

	def audit(self, proposal: str) -> list[Any]:
		# no rollback here: the patch's writes are uncommitted and this reads them in the same transaction
		return frappe.get_all(
			"AI Action Log",
			filters={"action": patch.AUDIT_ACTION, "target_name": proposal},
			fields=["*"],
		)

	def test_lapsed_rows_are_scrubbed_live_rows_untouched_and_a_second_run_changes_nothing(self) -> None:
		self.requester_user = self.manager("requester").user
		self.ticket_name = self.ticket()
		# an approver who still holds authority and a live session: the approved rows below differ only by clock
		for name in ("_approver_authorized", "_approver_can_write_target", "approver_session_alive"):
			self.enterContext(mock.patch.object(management, name, return_value=True))
		raw = f"callback number {PHONE}, email {EMAIL}, HD Ticket 0032"
		expired = self.legacy("expired", raw, expires_in=-30)
		executed = self.legacy("executed", "call 876-555-0148 re 0032", expires_in=-30)
		proposed_lapsed = self.legacy("proposed", f"call {PHONE}", expires_in=-5)
		approved_lapsed = self.legacy("approved", f"call {PHONE}", expires_in=-30, approval_in=-20)
		# the approval token has expired while the proposal deadline is still ahead: ``execute_action`` refuses it
		# (``approval_expires_at`` is its only clock), so it is lapsed (``lapse_reason``: approval_expired)
		approved_token_expired = self.legacy("approved", f"call {PHONE}", expires_in=10, approval_in=-1)
		live_proposed = self.legacy("proposed", f"call {PHONE}", expires_in=10)
		live_approved = self.legacy(
			"approved", f"call {PHONE}", expires_in=-1, approval_in=4
		)  # approval still open
		clean = self.legacy("rejected", "Synthetic workload balancing", expires_in=-30)

		patch.execute()

		for legacy in (expired, executed, proposed_lapsed, approved_lapsed, approved_token_expired):
			with self.subTest(legacy.name):
				row = frappe.db.get_value(PROPOSAL, legacy.name, "*", as_dict=True)
				self.assertEqual(row.reason, management.mask_reason(legacy.reason))
				self.assertNotEqual(row.reason, legacy.reason)
				# the hash is what ``approve``/``execute`` would recompute over the stored (masked) row
				self.assertEqual(row.action_hash, management._row_action_hash(row))
				self.assertNotEqual(row.action_hash, legacy.action_hash)
				# the linked request operation carries the fingerprint ``request_action`` computes today
				payload = {
					"action": "request_callback",
					"target_id": self.ticket_name,
					"args": {},
					"reason": row.reason,
					"expected_version": row.expected_version,
				}
				self.assertEqual(
					frappe.db.get_value(OPERATION, legacy.operation, "request_fingerprint"),
					journal.request_fingerprint(management.KIND_REQUEST, (TICKET, self.ticket_name), payload),
				)
				# exactly one audit row, with counts and the proposal name but no value
				rows = self.audit(legacy.name)
				self.assertEqual(len(rows), 1)
				text = json.dumps(rows[0], default=str)
				for leaked in (PHONE_LEAK, "876-555-0148", "jo.contact", "mail-leak"):
					self.assertNotIn(leaked, text)
				self.assertEqual(rows[0].result_code, "ok")
				self.assertEqual(json.loads(rows[0].details)["operation"], "replaced")
				self.assertEqual(json.loads(rows[0].details)["hash"], "recomputed")
				# no Version row holds the old reason (track_changes is off; nothing is written through a save)
				self.assertEqual(
					frappe.db.count("Version", {"ref_doctype": PROPOSAL, "docname": legacy.name}), 0
				)
		self.assertEqual(json.loads(self.audit(expired.name)[0].details)["redactions"], 2)
		self.assertEqual(
			frappe.db.sql("SELECT COUNT(*) FROM `tabVersion` WHERE data LIKE %s", (f"%{PHONE_LEAK}%",))[0][0],
			0,
		)

		# live (unexpired) rows and rows without contact details are not touched, not audited
		for untouched in (live_proposed, live_approved, clean):
			with self.subTest(untouched.name):
				row = frappe.db.get_value(PROPOSAL, untouched.name, "*", as_dict=True)
				self.assertEqual((row.reason, row.action_hash), (untouched.reason, untouched.action_hash))
				self.assertEqual(self.audit(untouched.name), [])

		# idempotent: a second run writes nothing
		before = {
			legacy.name: (
				frappe.db.get_value(PROPOSAL, legacy.name, ["reason", "action_hash"]),
				len(self.audit(legacy.name)),
			)
			for legacy in (
				expired,
				executed,
				proposed_lapsed,
				approved_lapsed,
				approved_token_expired,
				live_proposed,
				live_approved,
				clean,
			)
		}
		patch.execute()
		after = {
			name: (frappe.db.get_value(PROPOSAL, name, ["reason", "action_hash"]), len(self.audit(name)))
			for name in before
		}
		self.assertEqual(after, before)

	def test_an_operation_whose_fingerprint_is_not_the_legacy_one_is_left_alone(self) -> None:
		self.requester_user = self.manager("requester").user
		self.ticket_name = self.ticket()
		legacy = self.legacy("expired", f"call {PHONE}", expires_in=-30)
		frappe.db.set_value(
			OPERATION, legacy.operation, "request_fingerprint", "v1:" + "0" * 64, update_modified=False
		)
		patch.execute()
		self.assertEqual(
			frappe.db.get_value(OPERATION, legacy.operation, "request_fingerprint"), "v1:" + "0" * 64
		)
		self.assertEqual(json.loads(self.audit(legacy.name)[0].details)["operation"], "unlinked")
		self.assertEqual(frappe.db.get_value(PROPOSAL, legacy.name, "reason"), "call [redacted:phone]")

	def test_a_malformed_row_is_skipped_and_logged_without_blocking_the_others(self) -> None:
		"""Per-row isolation (Hydrogen impl review #2): one bad row never aborts ``bench migrate``."""
		self.requester_user = self.manager("requester").user
		self.ticket_name = self.ticket()
		bad = self.legacy("expired", f"call {PHONE}", expires_in=-30)
		good = self.legacy("expired", f"call {PHONE}", expires_in=-30)
		frappe.db.set_value(PROPOSAL, bad.name, "args_json", "{not json", update_modified=False)
		frappe.db.commit()
		self.addCleanup(self._drop_error_logs, bad.name)

		patch.execute()

		# the malformed row is rolled back to its savepoint: raw reason and hash unchanged, no audit row
		row = frappe.db.get_value(PROPOSAL, bad.name, ["reason", "action_hash"], as_dict=True)
		self.assertEqual((row.reason, row.action_hash), (bad.reason, bad.action_hash))
		self.assertEqual(self.audit(bad.name), [])
		# the next row is still scrubbed
		self.assertEqual(frappe.db.get_value(PROPOSAL, good.name, "reason"), "call [redacted:phone]")
		self.assertEqual(len(self.audit(good.name)), 1)
		# the error log names the proposal and the exception class only, never the reason
		self.assert_clean_error_log(bad.name, "JSONDecodeError")

	def assert_clean_error_log(self, proposal: str, exception: str) -> None:
		"""Exactly one Error Log row for the proposal; the WHOLE persisted row (metadata, trace id, ...) holds the
		proposal id and the exception class and no fixture contact data."""
		logs = frappe.get_all(
			"Error Log", filters={"error": ["like", f"proposal {proposal}:%"]}, fields=["*"]
		)
		self.assertEqual(len(logs), 1)
		log = logs[0]
		self.assertEqual(log.method, patch.ERROR_METHOD)
		self.assertEqual(log.error, f"proposal {proposal}: {exception}")
		self.assertEqual(
			json.loads(log.metadata), {"type": "patch", "proposal": proposal, "exception_type": exception}
		)
		self.assertFalse(log.reference_doctype or log.reference_name or log.trace_id)
		text = json.dumps(log, default=str)
		for leaked in (PHONE_LEAK, "8765550199", "876-555-0148", "jo.contact", "mail-leak"):
			self.assertNotIn(leaked, text)

	def test_a_failure_after_the_row_writes_rolls_the_whole_row_back_and_a_later_row_still_succeeds(
		self,
	) -> None:
		"""Atomicity (Sol #3, Opus #3): ``log_action`` raises AFTER the proposal and operation were written."""
		self.requester_user = self.manager("requester").user
		self.ticket_name = self.ticket()
		first = self.legacy("expired", f"call {PHONE}", expires_in=-30)
		later = self.legacy("expired", f"call {PHONE}", expires_in=-30)
		self.addCleanup(self._drop_error_logs, first.name)
		fingerprint = frappe.db.get_value(OPERATION, first.operation, "request_fingerprint")
		real = boundary.log_action

		def flaky(**kwargs: Any) -> Any:
			if kwargs["target_name"] == first.name:
				raise RuntimeError(f"boom {PHONE}")  # the message quotes a contact: it must never be logged
			return real(**kwargs)

		with mock.patch.object(patch.boundary, "log_action", side_effect=flaky):
			patch.execute()

		row = frappe.db.get_value(PROPOSAL, first.name, ["reason", "action_hash"], as_dict=True)
		self.assertEqual((row.reason, row.action_hash), (first.reason, first.action_hash))
		self.assertEqual(frappe.db.get_value(OPERATION, first.operation, "request_fingerprint"), fingerprint)
		self.assertEqual(self.audit(first.name), [])
		self.assert_clean_error_log(first.name, "RuntimeError")
		# the next row is scrubbed in full
		done = frappe.db.get_value(PROPOSAL, later.name, ["reason", "action_hash"], as_dict=True)
		self.assertEqual(done.reason, "call [redacted:phone]")
		self.assertNotEqual(done.action_hash, later.action_hash)
		self.assertEqual(len(self.audit(later.name)), 1)

	def test_a_row_whose_stored_hash_does_not_verify_is_masked_but_keeps_its_hash(self) -> None:
		"""Opus #3 / Sol #3: PII removal wins, the integrity failure stays visible, and the audit says so."""
		self.requester_user = self.manager("requester").user
		self.ticket_name = self.ticket()
		legacy = self.legacy("expired", f"call {PHONE}, email {EMAIL}", expires_in=-30)
		broken = "v1:" + "1" * 64
		frappe.db.set_value(PROPOSAL, legacy.name, "action_hash", broken, update_modified=False)
		frappe.db.commit()

		patch.execute()

		row = frappe.db.get_value(PROPOSAL, legacy.name, ["reason", "action_hash"], as_dict=True)
		self.assertEqual(row.reason, "call [redacted:phone], email [redacted:email]")
		self.assertEqual(row.action_hash, broken)  # NOT recomputed
		rows = self.audit(legacy.name)
		self.assertEqual(len(rows), 1)
		self.assertEqual((rows[0].result_code, rows[0].outcome), (patch.RESULT_HASH_MISMATCH, "conflict"))
		self.assertEqual(json.loads(rows[0].details)["hash"], "mismatch_preserved")
		text = json.dumps(rows[0], default=str)
		for leaked in (PHONE_LEAK, "jo.contact", "mail-leak", broken):
			self.assertNotIn(leaked, text)
		# the raw-reason fingerprint is still removed (it is a brute-forceable hash of the reason)
		self.assertNotEqual(
			frappe.db.get_value(OPERATION, legacy.operation, "request_fingerprint"),
			journal.request_fingerprint(
				management.KIND_REQUEST,
				(TICKET, self.ticket_name),
				{
					"action": "request_callback",
					"target_id": self.ticket_name,
					"args": {},
					"reason": legacy.reason,
					"expected_version": "2026-12-01 10:00:00.000000",
				},
			),
		)
		self.assertEqual(json.loads(rows[0].details)["operation"], "replaced")

	def test_the_residuals_patch_rescrubs_rows_the_old_masker_left_and_a_second_run_changes_nothing(self) -> None:
		"""A row stored (and already scrubbed) under the old masker still holds the five residual shapes: the new
		patch line masks it, recomputes hash and fingerprint, deletes nothing, and a second run writes nothing."""
		self.requester_user = self.manager("requester").user
		self.ticket_name = self.ticket()
		stale_reason = (
			"call 876/555/0142, 1990-12-12 34 56, jo@localhost, eight seven six five five five zero, HD Ticket 0032"
		)
		stale = self.legacy("expired", stale_reason, expires_in=-30)
		clean = self.legacy("rejected", "Synthetic workload balancing re HD Ticket 0032", expires_in=-30)
		live = self.legacy("proposed", "call 876/555/0142", expires_in=10)
		count_before = frappe.db.count(PROPOSAL)

		residuals_patch.execute()

		row = frappe.db.get_value(PROPOSAL, stale.name, "*", as_dict=True)
		self.assertEqual(row.reason, management.mask_reason(stale_reason))
		for leaked in ("876/555", "34 56", "jo@localhost", "eight seven"):
			self.assertNotIn(leaked, row.reason)
		self.assertIn("HD Ticket 0032", row.reason)
		self.assertEqual(row.action_hash, management._row_action_hash(row))
		self.assertNotEqual(row.action_hash, stale.action_hash)
		self.assertEqual(frappe.db.count(PROPOSAL), count_before)  # no row is deleted
		# the fields the masker does not cover are untouched
		self.assertEqual((row.action, row.target_name, row.args_json), ("request_callback", self.ticket_name, "{}"))
		# the audit row is the existing patch's own (counts and names, no value)
		rows = self.audit(stale.name)
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0].result_code, "ok")
		text = json.dumps(rows[0], default=str)
		for leaked in ("876/555", "34 56", "jo@localhost", "eight seven"):
			self.assertNotIn(leaked, text)
		# rows with nothing to mask and open rows that can still be approved are not touched or audited
		for untouched in (clean, live):
			with self.subTest(untouched.name):
				now = frappe.db.get_value(PROPOSAL, untouched.name, ["reason", "action_hash"], as_dict=True)
				self.assertEqual((now.reason, now.action_hash), (untouched.reason, untouched.action_hash))
				self.assertEqual(self.audit(untouched.name), [])

		after_first = (
			frappe.db.get_value(PROPOSAL, stale.name, ["reason", "action_hash"]),
			len(self.audit(stale.name)),
		)
		residuals_patch.execute()
		self.assertEqual(
			(frappe.db.get_value(PROPOSAL, stale.name, ["reason", "action_hash"]), len(self.audit(stale.name))),
			after_first,
		)
		self.assertEqual(frappe.db.count(PROPOSAL), count_before)

	def test_remaining_reports_counts_only_and_writes_nothing(self) -> None:
		"""``remaining()`` (Sol #4 / Opus #5): live and other rows that would still change, preserved mismatches."""
		self.requester_user = self.manager("requester").user
		self.ticket_name = self.ticket()
		base = patch.remaining()
		live = self.legacy("proposed", f"call {PHONE}", expires_in=10)
		lapsed = self.legacy("expired", f"call {PHONE}", expires_in=-30)
		mismatch = self.legacy("expired", "Synthetic reason without contact data", expires_in=-30)
		frappe.db.set_value(PROPOSAL, mismatch.name, "action_hash", "v1:" + "2" * 64, update_modified=False)
		frappe.db.commit()
		before = {
			n: frappe.db.get_value(PROPOSAL, n, ["reason", "action_hash"]) for n in (live.name, lapsed.name)
		}

		out = io.StringIO()
		with redirect_stdout(out):
			found = patch.remaining()
		self.assertEqual(found["live"] - base["live"], 1)
		self.assertEqual(found["other"] - base["other"], 1)
		self.assertEqual(found["hash_mismatch"] - base["hash_mismatch"], 1)
		self.assertEqual(
			found["open"] - base["open"], 1
		)  # the live proposed row (the lapsed ones are not open)
		self.assertEqual(
			found["unlinked"], base["unlinked"]
		)  # every fixture's fingerprint matches its stored row
		self.assertEqual(
			out.getvalue().strip(),
			"mask_proposal_reason_contacts remaining: "
			f"open={found['open']} live={found['live']} other={found['other']} "
			f"hash_mismatch={found['hash_mismatch']} unlinked={found['unlinked']}",
		)
		self.assertNotIn(PHONE_LEAK, out.getvalue())
		# read-only: nothing changed, nothing audited
		self.assertEqual(
			before, {n: frappe.db.get_value(PROPOSAL, n, ["reason", "action_hash"]) for n in before}
		)
		self.assertEqual(self.audit(lapsed.name), [])

		# after ``execute`` the lapsed row no longer counts; the live row still does until it lapses
		patch.execute()
		after = patch.remaining()
		self.assertEqual(after["other"], base["other"])
		self.assertEqual(after["live"] - base["live"], 1)
		self.assertEqual(after["hash_mismatch"] - base["hash_mismatch"], 1)
		self.assertEqual(after["unlinked"], base["unlinked"])  # a replaced fingerprint matches the masked row
		self.assertEqual(after["open"] - base["open"], 1)

	def test_an_unresolved_linked_fingerprint_stays_visible_in_remaining_after_the_scrub(self) -> None:
		"""Sol R2 blocker 2 / Opus #6: the patch never overwrites an unmatched fingerprint, and ``remaining()`` says so."""
		self.requester_user = self.manager("requester").user
		self.ticket_name = self.ticket()
		base = patch.remaining()
		legacy = self.legacy("expired", f"call {PHONE}", expires_in=-30)
		odd = "v1:" + "0" * 64
		frappe.db.set_value(OPERATION, legacy.operation, "request_fingerprint", odd, update_modified=False)
		frappe.db.commit()
		# before the scrub the row is both an unmasked reason and an unresolved link
		before = patch.remaining()
		self.assertEqual(before["other"] - base["other"], 1)
		self.assertEqual(before["unlinked"] - base["unlinked"], 1)

		patch.execute()

		self.assertEqual(frappe.db.get_value(OPERATION, legacy.operation, "request_fingerprint"), odd)
		self.assertEqual(json.loads(self.audit(legacy.name)[0].details)["operation"], "unlinked")
		out = io.StringIO()
		with redirect_stdout(out):
			after = patch.remaining()
		self.assertEqual(after["other"], base["other"])  # the reason is scrubbed ...
		self.assertEqual(after["live"], base["live"])
		self.assertEqual(
			after["unlinked"] - base["unlinked"], 1
		)  # ... but the unresolved link is still reported
		self.assertEqual(
			after["hash_mismatch"], base["hash_mismatch"]
		)  # the proposal's own hash was recomputed
		self.assertIn(f"unlinked={after['unlinked']}", out.getvalue())
		self.assertNotIn(PHONE_LEAK, out.getvalue())
		# a second scrub neither fixes nor hides it
		patch.execute()
		self.assertEqual(patch.remaining()["unlinked"] - base["unlinked"], 1)

	def test_a_same_key_retry_of_a_matching_pre_upgrade_committed_request_replays_after_the_patch(
		self,
	) -> None:
		"""Sol R2 blocker 2: a client retry of a pre-upgrade request (same key, same RAW reason). The request is
		made through the real API, then its stored state is rewritten to what the old code left behind: raw reason,
		raw action hash and a journal fingerprint over the RAW payload (identity key, session binding and stored
		result stay exactly as the API wrote them). The retry runs the NEW code, which masks the reason before
		fingerprinting: before the patch that is a 409, after it the rewritten fingerprint matches and it replays."""
		requester = self.manager("requester")
		assignee = self.agent()
		ticket = self.ticket()
		key = unique("key")
		reason = f"call {PHONE}"
		expected = self.version(ticket)
		args = {"assignee": assignee}
		first = self.request(requester, ticket, args=args, reason=reason, key=key, expected=expected)
		self.assertEqual(first.status, 200, first.body)
		proposal = first.message["data"]["proposal_id"]
		row = self.proposal(proposal)
		raw_payload = {
			"action": "reassign_ticket",
			"target_id": ticket,
			"args": args,
			"reason": reason,
			"expected_version": row.expected_version,
		}
		raw_fingerprint = journal.request_fingerprint(management.KIND_REQUEST, (TICKET, ticket), raw_payload)
		self.assertNotEqual(
			frappe.db.get_value(OPERATION, row.request_operation, "request_fingerprint"), raw_fingerprint
		)
		# the pre-upgrade state: raw reason, raw hash, raw fingerprint, and a proposal that has lapsed
		frappe.db.set_value(
			PROPOSAL,
			proposal,
			{
				"reason": reason,
				"action_hash": management._row_action_hash(frappe._dict(row, reason=reason)),
				"status": "expired",
			},
			update_modified=False,
		)
		frappe.db.set_value(
			OPERATION, row.request_operation, "request_fingerprint", raw_fingerprint, update_modified=False
		)
		frappe.db.commit()

		# control: the new code cannot match the raw fingerprint yet (it masks first), so the retry conflicts
		blocked = self.request(requester, ticket, args=args, reason=reason, key=key, expected=expected)
		self.assertEqual(blocked.status, 409, blocked.body)

		patch.execute()
		frappe.db.commit()  # the API runs on its own connection: make the patch visible to it
		self.assertEqual(json.loads(self.audit(proposal)[0].details)["operation"], "replaced")
		self.assertEqual(frappe.db.get_value(PROPOSAL, proposal, "reason"), "call [redacted:phone]")

		retry = self.request(requester, ticket, args=args, reason=reason, key=key, expected=expected)
		self.assertEqual(retry.status, 200, retry.body)
		self.assertEqual(retry.message["operation_id"], first.message["operation_id"])
		self.assertEqual(retry.message["data"]["proposal_id"], proposal)
		self.assertTrue(
			patch._linked(self.proposal(proposal))
		)  # the link now matches the stored (masked) row

	def _drop_error_logs(self, proposal: str) -> None:
		frappe.db.rollback()
		frappe.db.delete("Error Log", {"error": ["like", f"proposal {proposal}:%"]})
		frappe.db.commit()
