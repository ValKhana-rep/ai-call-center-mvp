"""I6b: approvals across the Frappe v16.65 SID hash migration (council D1, Sol), without a Frappe site.

Pure: :mod:`ai_call_center.approval_drain`. The scenarios model the two stored forms of a session id:

* v16.56.0 stores the raw sid, so the binding is ``hash(raw)``;
* v16.65.0 stores ``sha256(raw)`` (``frappe.sessions.hash_sid``), so the binding is ``hash(sha256(raw))``.

``binding_matches`` is what ``management.approver_session_alive`` calls on the live ``tabSessions`` rows. The SQL side
(logout deletes the row, idle expiry drops it by ``lastupdate``, revocation clears it) is exercised by the Frappe-site
test ``test_i6b_site_hardening``, which needs a bench.

Run without bench: ``python -I -m unittest ai_call_center.tests.test_i6b_approval_drain`` with ``apps/ai_call_center``
on ``sys.path``.
"""

from __future__ import annotations

import hashlib
import hmac
import unittest

from ai_call_center.approval_drain import (
	APPROVED_STATUS,
	DRAIN_REASON,
	binding_matches,
	drainable_approvals,
)

RAW = "9f2c-raw-desk-session"
PEPPER = b"site-pepper"


def _pepper_hash(value: str) -> str:
	"""Stand-in for ``management.session_hash`` (an HMAC with the site pepper)."""
	return hmac.new(PEPPER, f"session\x00{value}".encode(), hashlib.sha256).hexdigest()


def _sha256(value: str) -> str:
	"""Frappe v16.65 ``hash_sid`` for a normal sid (``frappe/sessions.py:30``)."""
	return hashlib.sha256(value.encode()).hexdigest()


class BindingAfterMigrationTests(unittest.TestCase):
	def test_new_approval_binds_to_the_stored_form_and_verifies(self) -> None:
		# After the hash migration: the approval is bound to hash(stored) and the live row stores sha256(raw).
		bound = _pepper_hash(_sha256(RAW))
		self.assertTrue(binding_matches(bound, [_sha256(RAW)], _pepper_hash))

	def test_raw_form_binding_does_not_verify_against_a_hashed_row(self) -> None:
		# A pre-migration approval bound to hash(raw) cannot verify after migration: this is why it is drained.
		old_binding = _pepper_hash(RAW)
		self.assertFalse(binding_matches(old_binding, [_sha256(RAW)], _pepper_hash))

	def test_pre_migration_raw_row_verifies_against_a_raw_binding(self) -> None:
		# v16.56.0 (no change of form): the binding and the stored row are both raw, and still verify.
		self.assertTrue(binding_matches(_pepper_hash(RAW), [RAW], _pepper_hash))

	def test_a_different_session_of_the_same_user_does_not_verify(self) -> None:
		bound = _pepper_hash(_sha256(RAW))
		other = _sha256("another-session")
		self.assertFalse(binding_matches(bound, [other], _pepper_hash))


class LifecycleTests(unittest.TestCase):
	"""The live rows that the SQL returns, after logout, idle expiry and revocation, mapped to the match result."""

	def setUp(self) -> None:
		self.bound = _pepper_hash(_sha256(RAW))

	def test_logout_removes_the_row_so_no_row_matches(self) -> None:
		# ``delete_session`` deletes the row: the live-row list is empty.
		self.assertFalse(binding_matches(self.bound, [], _pepper_hash))

	def test_idle_expiry_drops_the_row_from_the_live_window(self) -> None:
		# ``lastupdate`` is older than the threshold, so the SQL returns no row for the approver.
		self.assertFalse(binding_matches(self.bound, [], _pepper_hash))

	def test_revocation_clears_the_row(self) -> None:
		# SEC-02d ``clear_sessions`` / staff session revocation deletes the row.
		self.assertFalse(binding_matches(self.bound, [], _pepper_hash))

	def test_still_live_session_keeps_the_approval_bound(self) -> None:
		self.assertTrue(binding_matches(self.bound, [_sha256(RAW)], _pepper_hash))

	def test_a_missing_binding_fails_closed_even_with_a_live_row(self) -> None:
		self.assertFalse(binding_matches(None, [_sha256(RAW)], _pepper_hash))
		self.assertFalse(binding_matches("", [_sha256(RAW)], _pepper_hash))


class DrainPlanTests(unittest.TestCase):
	def test_only_approved_rows_are_drained(self) -> None:
		rows = [
			{"name": "PROP-1", "status": "approved"},
			{"name": "PROP-2", "status": "proposed"},
			{"name": "PROP-3", "status": "executed"},
			{"name": "PROP-4", "status": "approved"},
			{"name": "PROP-5", "status": "expired"},
		]
		self.assertEqual(drainable_approvals(rows), ["PROP-1", "PROP-4"])

	def test_no_outstanding_approval_drains_nothing(self) -> None:
		self.assertEqual(drainable_approvals([{"name": "PROP-2", "status": "proposed"}]), [])
		self.assertEqual(drainable_approvals([]), [])

	def test_rows_without_a_name_are_skipped(self) -> None:
		self.assertEqual(drainable_approvals([{"name": "", "status": APPROVED_STATUS}]), [])

	def test_drain_reason_is_stable_for_the_audit_trail(self) -> None:
		self.assertEqual(DRAIN_REASON, "approval_expired_for_session_hash_migration")


if __name__ == "__main__":
	unittest.main()
