"""LEAK-01 (Gate A G-49): contact details in a management proposal reason are masked.

* ``call_redaction.redact_contact`` unit cases (phone numbers and e-mail addresses only);
* ``management.request_action`` masks ``reason`` before the payload, the journal fingerprint and the action hash,
  so approval and execution still bind the stored text;
* the ``mask_proposal_reason_contacts`` patch scrubs lapsed legacy rows and leaves live ones alone.

Contact values are synthetic (a ``+1 876 555 01xx`` number, ``@mail-leak.test`` addresses); nothing is sent.
Everything a test commits is removed in cleanup (the CI residue check counts proposals).
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import now_datetime

from ai_call_center import boundary, call_redaction, journal, management
from ai_call_center.patches.v0_1 import mask_proposal_reason_contacts as patch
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
			"call 123456789012345": "call [redacted:phone]",  # 15 digits: the upper bound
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
			"1234567890123456 is sixteen digits",  # above the 15 digit upper bound: not a phone number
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

	def test_masking_that_lengthens_the_text_is_cut_back_to_the_500_character_limit(self) -> None:
		reason = "a 1234567 " * 50  # exactly 500 raw characters: the API limit; every 7 digit run grows to 16
		self.assertEqual(len(reason), 500)
		s = self.proposed(reason=reason)
		stored = self.proposal(s["proposal"]).reason
		self.assertEqual(len(stored), 500)
		self.assertTrue(stored.startswith("a [redacted:phone] a [redacted:phone] "))
		self.assertNotIn("1234567", stored)
		self.assertEqual(stored, management.mask_reason(reason))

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
		raw = f"callback number {PHONE}, email {EMAIL}, HD Ticket 0032"
		expired = self.legacy("expired", raw, expires_in=-30)
		executed = self.legacy("executed", "call 876-555-0148 re 0032", expires_in=-30)
		proposed_lapsed = self.legacy("proposed", f"call {PHONE}", expires_in=-5)
		approved_lapsed = self.legacy("approved", f"call {PHONE}", expires_in=-30, approval_in=-20)
		live_proposed = self.legacy("proposed", f"call {PHONE}", expires_in=10)
		live_approved = self.legacy(
			"approved", f"call {PHONE}", expires_in=-1, approval_in=4
		)  # approval still open
		clean = self.legacy("rejected", "Synthetic workload balancing", expires_in=-30)

		patch.execute()

		for legacy in (expired, executed, proposed_lapsed, approved_lapsed):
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
		logs = frappe.get_all("Error Log", filters={"reference_name": bad.name}, fields=["method", "error"])
		self.assertEqual(len(logs), 1)
		self.assertNotIn(PHONE_LEAK, json.dumps(logs, default=str))

	def _drop_error_logs(self, proposal: str) -> None:
		frappe.db.rollback()
		frappe.db.delete("Error Log", {"reference_name": proposal})
		frappe.db.commit()
