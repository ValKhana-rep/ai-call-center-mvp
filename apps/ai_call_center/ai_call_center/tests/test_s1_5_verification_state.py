"""S1-5 proofs on the pinned site: ``session.verification_state`` (chat-context.md §6, docs/12 §1.5).

The recovery session re-reads the caller's verification from the server before it seeds a new AI
session. The method is trusted-runtime only, bound to the session, read only, and its idle lapse
runs on the binding (``sessions.end_idle_verification``). Users are created once per class (Frappe
throttles User creation); the sessions and their state are per test.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import frappe
from frappe.utils import get_datetime

from ai_call_center import sessions
from ai_call_center.boundary import AI_RECEPTIONIST
from ai_call_center.tests.support import (
	Principal,
	Residue,
	Response,
	http,
	shorten_verification_idle,
	unique,
)
from ai_call_center.tests.test_boundary import BoundaryTestCase
from ai_call_center.tests.test_sec02b_session import (
	TRUSTED_ROLE,
	SessionTestCase,
	header,
)

STATE = "ai_call_center.api.session.verification_state"
STATE_PATH = f"/api/method/{STATE}"
DATA_KEYS = {"session_id", "verified", "was_verified", "verification_expires_at", "as_of"}


class TestSessionVerificationState(SessionTestCase):
	@classmethod
	def setUpClass(cls) -> None:
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.shared = Residue()
		cls.ai = cls.shared.user("ai", [AI_RECEPTIONIST])
		cls.runtime = cls.shared.user("rt", [TRUSTED_ROLE])

	@classmethod
	def tearDownClass(cls) -> None:
		cls.shared.cleanup()
		super().tearDownClass()

	def setUp(self) -> None:
		# The users are the class's (created once); the per-test residue is the boundary base's.
		BoundaryTestCase.setUp(self)
		self.configure_receptionist(self.ai.user)

	def verification_state(
		self, principal: Principal | None, session: dict[str, str] | None = None
	) -> Response:
		headers = {
			**(principal or self.runtime).auth,
			**(session or {}),
			**self.residue.correlation("state"),
		}
		return http("GET", STATE_PATH, headers=headers)

	@staticmethod
	def set_session(session_id: str, **values: Any) -> None:
		frappe.db.rollback()
		frappe.db.set_value(sessions.SESSION_DOCTYPE, session_id, values, update_modified=False)
		frappe.db.commit()

	def test_unverified_session_reports_not_verified(self) -> None:
		session_id, token = self.started()
		data = self.verification_state(self.runtime, header(token)).message["data"]
		self.assertEqual(data["session_id"], session_id)
		self.assertIs(data["verified"], False)
		self.assertIs(data["was_verified"], False)
		self.assertIsNone(data["verification_expires_at"])

	def test_verified_session_reports_verified(self) -> None:
		session_id, token = self.started()
		now = sessions.utcnow()
		self.set_session(
			session_id,
			state="verified",
			verified_at=now,
			verification_expires_at=now + timedelta(minutes=10),
			last_activity_at=now,
		)
		response = self.verification_state(self.runtime, header(token))
		self.assertEqual(response.status, 200, response.body)
		data = response.message["data"]
		self.assertIs(data["verified"], True)
		self.assertIs(data["was_verified"], True)
		self.assertIsInstance(data["verification_expires_at"], str)

	def test_expired_verification_reports_lapsed(self) -> None:
		session_id, token = self.started()
		now = sessions.utcnow()
		self.set_session(
			session_id,
			state="verified",
			verified_at=now - timedelta(minutes=30),
			verification_expires_at=now - timedelta(minutes=1),
			last_activity_at=now,
		)
		data = self.verification_state(self.runtime, header(token)).message["data"]
		self.assertIs(data["verified"], False)
		self.assertIs(data["was_verified"], True)
		self.assertIsNone(data["verification_expires_at"])

	def test_idle_verification_lapses_on_read(self) -> None:
		quiet = shorten_verification_idle(self)
		session_id, token = self.started()
		now = sessions.utcnow()
		self.set_session(
			session_id,
			state="verified",
			verified_at=now - timedelta(minutes=5),
			verification_expires_at=now + timedelta(minutes=10),
			last_activity_at=now - timedelta(minutes=quiet),
		)
		data = self.verification_state(self.runtime, header(token)).message["data"]
		self.assertIs(data["verified"], False)
		frappe.db.rollback()
		stored = frappe.db.get_value(
			sessions.SESSION_DOCTYPE, session_id, "verification_expires_at"
		)
		self.assertLessEqual(get_datetime(stored), sessions.utcnow())

	def test_receptionist_principal_refused(self) -> None:
		_session_id, token = self.started()
		self.assertRefused(
			self.verification_state(self.ai, header(token)),
			403,
			"forbidden",
			"role_missing",
			actor=self.ai.user,
			action=STATE,
		)

	def test_missing_session_header_refused(self) -> None:
		self.assertRefused(
			self.verification_state(self.runtime),
			401,
			"unauthenticated",
			"ai_session_required",
			action=STATE,
		)

	def test_response_keys_exact(self) -> None:
		_session_id, token = self.started()
		data = self.verification_state(self.runtime, header(token)).message["data"]
		self.assertEqual(set(data), DATA_KEYS)
		self.assertNotIn("contact", data)
		self.assertNotIn("customer", data)
