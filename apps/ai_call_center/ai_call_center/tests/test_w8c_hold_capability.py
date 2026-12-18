"""W8c hold capability and D-04 settings (S1-6): the Frappe issuer, over Frappe's real WSGI application.

``hold.issue_capability`` is exercised through the same fixtures as HANDOFF-01 (tests/test_handoff01_server.py):
a real escalation, a real grant, a real completion (``transferred``). The token is decoded with the test key
(a temporary file named by site config; nothing is committed) and every claim is checked. Refusals are
compared as one identical 404 body, the token is searched for in the audit and error logs, and a missing or
short key fails closed. The worker verifier is tested separately (agent/tests/test_hold_capability.py).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import tempfile
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import frappe
import jwt
from frappe.utils import cint

from ai_call_center import boundary, handoff, hold_capability, hold_capability_contract as contract, sessions
from ai_call_center.boundary import AI_AUTOMATION
from ai_call_center.tests.support import bind_csrf_token, http, unique
from ai_call_center.tests.test_handoff01_server import HandoffTestCase, without_correlation

SETTINGS = contract.SETTINGS_DOCTYPE
PATH = "/api/method/ai_call_center.api.hold.issue_capability"
KEY_BYTES = b"k" * 40  # the test key; 40 bytes is above the 32-byte floor


class TestHoldCapability(HandoffTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.restore_settings()

	# --- fixtures -------------------------------------------------------------------------------

	def restore_settings(self) -> None:
		"""Remember every D-04 value and the flag, put them back at cleanup (the site is shared)."""
		fields = [name for name, *_ in contract.D04_FIELDS] + [contract.ENABLED_FIELD]
		previous = {field: frappe.db.get_single_value(SETTINGS, field, cache=False) for field in fields}

		def put_back() -> None:
			for field, value in previous.items():
				frappe.db.set_single_value(SETTINGS, field, value)
			frappe.db.commit()

		self.addCleanup(put_back)

	def enable_hold(self) -> None:
		frappe.db.set_single_value(SETTINGS, contract.ENABLED_FIELD, 1)
		frappe.db.commit()

	def key_conf(self, content: bytes = KEY_BYTES) -> str:
		"""Point site config at a temporary key file for the duration of the test."""
		directory = tempfile.mkdtemp(prefix="acc-hold-test-")
		self.addCleanup(shutil.rmtree, directory, True)
		path = os.path.join(directory, "hold.key")
		with open(path, "wb") as handle:
			handle.write(content)
		patcher = patch.dict(frappe.conf, {contract.KEY_FILE_CONF: path})
		patcher.start()
		self.addCleanup(patcher.stop)
		return path

	def room_name(self) -> str:
		"""A fresh LiveKit room name in the contract form (``acc-call-<26 lower-case hex>``)."""
		return "acc-call-" + secrets.token_hex(13)

	def set_room(self, session: dict[str, str], room: str) -> None:
		frappe.db.set_value("AI Session", self.session_name(session), "external_session_ref", room)
		frappe.db.commit()

	def transferred(self) -> tuple[dict[str, str], str, dict[str, Any]]:
		"""A call completed by ``self.agent``: (session header, ticket, grant data)."""
		session = self.new_session()
		self.set_room(session, self.room_name())
		ticket = self.escalate(session)
		grant = self.request_grant(ticket)
		self.committed(self.complete(grant["handoff_token"], self.agent.user, session, key=unique("key")))
		return session, ticket, grant

	def issue(
		self,
		ticket: str,
		action: str = "hold",
		epoch: Any = 3,
		*,
		principal: Any = None,
		label: str = "issue",
	) -> Any:
		headers = {**(principal or self.agent).auth, **self.residue.correlation(label)}
		body = {"ticket_id": ticket, "action": action, "expected_epoch": epoch}
		return http("POST", PATH, headers=headers, json_body=body)

	def save_settings(self, **values: Any) -> None:
		"""A real controller save (validate runs), inside the app's trusted write as the seed does."""
		with boundary.trusted_write():
			doc = frappe.get_doc(SETTINGS)
			for field, value in values.items():
				doc.set(field, value)
			doc.save()
		frappe.db.commit()

	def decoded(self, token: str) -> dict[str, Any]:
		return jwt.decode(
			token,
			KEY_BYTES,
			algorithms=[contract.ALG],
			audience=contract.AUDIENCE,
			issuer=contract.ISSUER,
			options={"verify_exp": False},
		)

	# --- the happy path ---------------------------------------------------------------------------

	def test_transferred_staff_gets_capability_with_exact_claims(self) -> None:
		self.enable_hold()
		self.key_conf()
		session, ticket, grant = self.transferred()
		frappe.db.rollback()
		room = frappe.db.get_value("AI Session", self.session_name(session), "external_session_ref")

		response = self.issue(ticket, "hold", 3)
		self.assertEqual(response.status, 200, response.body)
		data = response.message["data"]
		self.assertEqual(set(data), {"capability", "action", "expires_at", "ticket_id"})
		self.assertEqual((data["action"], data["ticket_id"]), ("hold", ticket))

		token = data["capability"]
		header = jwt.get_unverified_header(token)
		self.assertEqual(header["typ"], "JWT")  # hold-capability.md section 3
		self.assertEqual(header["kid"], contract.KID)
		self.assertEqual(header["alg"], "HS256")
		claims = self.decoded(token)
		self.assertEqual(set(claims), set(contract.CLAIM_KEYS))  # exactly the contract, no extra claim
		self.assertEqual(claims["iss"], contract.ISSUER)
		self.assertEqual(claims["aud"], contract.AUDIENCE)
		self.assertEqual(claims["exp"] - claims["iat"], 60)
		self.assertEqual(claims["nbf"], claims["iat"])
		self.assertRegex(claims["jti"], r"^[A-Za-z0-9_-]{22,64}$")
		self.assertEqual(claims["kid"], contract.KID)
		self.assertEqual(claims["sub"], self.agent.user)
		self.assertEqual(claims["ticket"], ticket)
		self.assertEqual(claims["session"], self.session_name(session))
		# call_key and room are both the LiveKit room name, never the AI Session name.
		self.assertRegex(room, re.compile(contract.ROOM_PATTERN + r"\Z"))
		self.assertEqual(claims["call_key"], room)
		self.assertEqual(claims["room"], room)
		self.assertEqual(claims["session"], self.session_name(session))
		self.assertEqual(claims["identity"], self.agent.user)
		self.assertEqual(claims["claim_gen"], grant["grant_id"])
		self.assertEqual(claims["action"], "hold")
		self.assertEqual(claims["epoch"], 3)

	def test_each_action_issues(self) -> None:
		self.enable_hold()
		self.key_conf()
		_session, ticket, _grant = self.transferred()
		for action in contract.ACTIONS:
			response = self.issue(ticket, action, 2, label=f"act-{action}")
			self.assertEqual(response.status, 200, response.body)
			self.assertEqual(self.decoded(response.message["data"]["capability"])["action"], action)

	# --- I1 to I5: who and what gets a capability --------------------------------------------------

	def test_refused_roles(self) -> None:
		"""I1: unauthenticated callers, the AI roles and an Agent who also holds AI Automation are refused."""
		self.enable_hold()
		self.key_conf()
		_session, ticket, _grant = self.transferred()
		headers = self.residue.correlation("anon")
		anonymous = http(
			"POST", PATH, headers=headers, json_body={"ticket_id": ticket, "action": "hold", "expected_epoch": 3}
		)
		self.assertIn(anonymous.status, (401, 403), anonymous.body)
		self.assertNotIn("capability", json.dumps(anonymous.body))

		self.assertError(self.issue(ticket, principal=self.ai, label="ai"), 403, "forbidden")
		mixed = self.residue.user("mixed", ["Agent", AI_AUTOMATION])
		self.assertError(self.issue(ticket, principal=mixed, label="mixed"), 403, "forbidden")

	def test_csrf_cookie_post(self) -> None:
		"""I2: a cookie-session POST without the CSRF token is 401; with it the request passes the gate; GET is 405."""
		self.enable_hold()
		self.key_conf()
		_session, ticket, _grant = self.transferred()
		_user, cookie = self.login(unique("cookie"), ["Agent"])
		sid = cookie["Cookie"].removeprefix("sid=")
		token = frappe.generate_hash()
		bind_csrf_token(sid, token)
		body = {"ticket_id": ticket, "action": "hold", "expected_epoch": 3}

		missing = http("POST", PATH, headers={**cookie, **self.residue.correlation("csrf")}, json_body=body)
		self.assertError(missing, 401, "unauthenticated")

		with_token = http(
			"POST",
			PATH,
			headers={**cookie, **self.residue.correlation("csrf-ok"), "X-Frappe-CSRF-Token": token},
			json_body=body,
		)
		self.assertNotEqual(with_token.status, 401, with_token.body)

		read = http("GET", PATH, headers={**cookie, **self.residue.correlation("csrf-get")})
		self.assertEqual(read.status, 405, read.body)

	def test_ticket_without_write_permission_is_not_found(self) -> None:
		"""I3 (write permission): a staff user without native write permission on the ticket gets the same 404
		as a missing ticket. The native hook is replaced here; the refusal path is what is under test."""
		self.enable_hold()
		self.key_conf()
		_session, ticket, _grant = self.transferred()
		with patch.object(handoff, "ticket_permitted", return_value=False):
			response = self.issue(ticket, label="no-write")
		self.assertError(response, 404, "not_found")
		self.assertNotIn("capability", response.message.get("data", {}))

	def test_indistinguishable_not_found(self) -> None:
		"""I3 (not transferred), I4 (another user's grant) and I5 (ended session) give one identical 404 body."""
		self.enable_hold()
		self.key_conf()
		messages = []

		session = self.new_session()
		pending_ticket = self.escalate(session)  # I3: a pending handoff is not a transfer
		messages.append(self.assertError(self.issue(pending_ticket, label="pending"), 404, "not_found"))

		_session, ticket, _grant = self.transferred()
		other = self.tickets.agent("other")  # I4: not the staff member who consumed the grant
		messages.append(self.assertError(self.issue(ticket, principal=other, label="other"), 404, "not_found"))

		ended_session, ended_ticket, _grant2 = self.transferred()  # I5: the session is ended
		self.end(ended_session)
		messages.append(self.assertError(self.issue(ended_ticket, label="ended"), 404, "not_found"))

		bodies = [without_correlation(message) for message in messages]
		self.assertEqual(bodies[0], bodies[1])
		self.assertEqual(bodies[1], bodies[2])

	def test_flag_off_refused(self) -> None:
		self.key_conf()
		_session, ticket, _grant = self.transferred()
		self.assertError(self.issue(ticket), 403, "policy_refused")  # default: the flag is off

	def test_bad_action_and_epoch(self) -> None:
		self.enable_hold()
		self.key_conf()
		_session, ticket, _grant = self.transferred()
		self.assertError(self.issue(ticket, "bogus", 3, label="bad-action"), 400, "invalid_request")
		self.assertError(self.issue(ticket, "end_call", 3, label="unlisted-action"), 400, "invalid_request")
		self.assertError(self.issue(ticket, "", 3, label="empty-action"), 400, "invalid_request")
		self.assertError(self.issue(ticket, "hold", 0, label="epoch-zero"), 400, "invalid_request")
		self.assertError(self.issue(ticket, "hold", True, label="epoch-bool"), 400, "invalid_request")
		self.assertError(self.issue(ticket, "hold", "three", label="epoch-text"), 400, "invalid_request")

	def test_gates_run_before_action_epoch_and_flag(self) -> None:
		"""Issuer order: the staff gate, then the action and epoch checks, then the flag. A caller the staff
		gate refuses gets that one refusal for any action or epoch, and the flag is not revealed to it."""
		self.key_conf()
		_session, ticket, _grant = self.transferred()
		with patch.object(handoff, "staff_refusal", return_value="staff_not_authorized"):
			self.assertError(self.issue(ticket, "bogus", 3, label="gate-bad-action"), 403, "forbidden")
			self.assertError(self.issue(ticket, "hold", 0, label="gate-bad-epoch"), 403, "forbidden")
			self.assertError(self.issue(ticket, "hold", 3, label="gate-flag-off"), 403, "forbidden")
		self.assertError(self.issue(ticket, "bogus", 3, label="after-gate"), 400, "invalid_request")

	def test_hang_up_issues(self) -> None:
		"""Hang up is a separate capability in the contract enum: issued in transferred, verifiable by the worker."""
		self.enable_hold()
		self.key_conf()
		_session, ticket, _grant = self.transferred()
		response = self.issue(ticket, "hang_up", 2, label="hang-up")
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(self.decoded(response.message["data"]["capability"])["action"], "hang_up")

	def test_room_must_be_a_room_name(self) -> None:
		"""The room claim is the LiveKit room name in the contract form. A session whose external reference is
		not one (for example a session name or a free-text reference) gets the same 404 and no token."""
		self.enable_hold()
		self.key_conf()
		session = self.new_session()
		self.set_room(session, "not-a-room-name")
		ticket = self.escalate(session)
		grant = self.request_grant(ticket)
		self.committed(self.complete(grant["handoff_token"], self.agent.user, session, key=unique("key")))
		response = self.issue(ticket, label="bad-room")
		self.assertError(response, 404, "not_found")
		self.assertNotIn("capability", response.message.get("data", {}))

	def test_key_file_whitespace_is_normalised(self) -> None:
		"""The key file may end in a newline. The issuer strips it, so the token verifies with the bare key."""
		self.enable_hold()
		self.key_conf(KEY_BYTES + b"\r\n")
		_session, ticket, _grant = self.transferred()
		response = self.issue(ticket, "hold", 3, label="padded-key")
		self.assertEqual(response.status, 200, response.body)
		self.assertEqual(self.decoded(response.message["data"]["capability"])["action"], "hold")

	def test_issue_refreshes_idle_session(self) -> None:
		"""A staff segment with no AI request idles the session. Issuing a capability is staff activity on the
		call: it refreshes ``last_activity_at`` and the session is live again afterwards."""
		self.enable_hold()
		self.key_conf()
		session, ticket, _grant = self.transferred()
		name = self.session_name(session)
		old = sessions.utcnow() - timedelta(hours=2)
		frappe.db.set_value("AI Session", name, "last_activity_at", old, update_modified=False)
		frappe.db.commit()
		self.assertFalse(sessions.session_is_active(name))  # idle beyond the window

		response = self.issue(ticket, "hold", 3, label="touch")
		self.assertEqual(response.status, 200, response.body)
		refreshed = frappe.db.get_value("AI Session", name, "last_activity_at")
		self.assertGreater(refreshed, old)
		self.assertTrue(sessions.session_is_active(name))

	# --- secrecy ----------------------------------------------------------------------------------

	def test_token_never_logged(self) -> None:
		"""I6: the token is in the staff response only: not in the AI Action Log, not in the Error Log and
		not in any response header."""
		self.enable_hold()
		self.key_conf()
		_session, ticket, _grant = self.transferred()
		response = self.issue(ticket, "resume", 3, label="secret")
		self.assertEqual(response.status, 200, response.body)
		token = response.message["data"]["capability"]
		self.assertNotIn(token, json.dumps(dict(response.headers)))

		frappe.db.rollback()
		action_rows = frappe.get_all("AI Action Log", filters={"target_name": ticket}, fields=["*"])
		self.assertTrue(any(row.reason == "hold_capability_issued" for row in action_rows), action_rows)
		self.assertNotIn(token, json.dumps(action_rows, default=str))
		error_rows = frappe.get_all("Error Log", fields=["*"], order_by="creation desc", limit=50)
		self.assertNotIn(token, json.dumps(error_rows, default=str))

	def test_missing_or_short_key_fails_closed(self) -> None:
		"""I15: no key file, or one shorter than 32 bytes, is an internal error that echoes neither the path
		nor the key bytes, and issues no token."""
		self.enable_hold()
		_session, ticket, _grant = self.transferred()

		missing = os.path.join(tempfile.gettempdir(), "acc-hold-does-not-exist.key")
		with patch.dict(frappe.conf, {contract.KEY_FILE_CONF: missing}):
			response = self.issue(ticket, label="no-key")
		self.assertError(response, 500, "internal_error")
		self.assertNotIn("capability", response.message.get("data", {}))
		self.assertNotIn(missing, json.dumps(response.body))

		short = b"s" * 10
		self.key_conf(short)
		response = self.issue(ticket, label="short-key")
		self.assertError(response, 500, "internal_error")
		self.assertNotIn(short.decode(), json.dumps(response.body))
		self.assertNotIn("capability", response.message.get("data", {}))

	# --- D-04 settings ----------------------------------------------------------------------------

	def test_settings_bounds_and_cross_field(self) -> None:
		"""Bounds per field, then the three cross-field rules (initial > invite, soft < hard, hard < max call)."""
		with self.assertRaises(frappe.ValidationError):
			self.save_settings(session_idle_minutes=14)  # below the 15-minute idle floor
		with self.assertRaises(frappe.ValidationError):
			self.save_settings(session_absolute_minutes=32)  # below the 33-minute absolute floor
		self.save_settings(session_idle_minutes=15, session_absolute_minutes=33)  # the floors save
		with self.assertRaises(frappe.ValidationError):
			self.save_settings(call_invite_timeout_seconds=5)  # below 10
		with self.assertRaises(frappe.ValidationError):
			self.save_settings(call_max_escalations=4)  # above 3
		with self.assertRaises(frappe.ValidationError):
			self.save_settings(call_max_minutes=60)
		with self.assertRaises(frappe.ValidationError):
			self.save_settings(call_staff_grace_seconds=-1)  # negative is out of bounds, not unset
		with self.assertRaises(frappe.ValidationError):
			self.save_settings(call_initial_hold_max_seconds=30)  # not above the default invite of 30
		with self.assertRaises(frappe.ValidationError):
			self.save_settings(call_staff_hold_soft_seconds=300)  # not below the default hard limit of 300
		with self.assertRaises(frappe.ValidationError):
			self.save_settings(call_staff_hold_hard_seconds=900)  # not below the 15-minute maximum call
		self.save_settings(
			call_invite_timeout_seconds=40,
			call_initial_hold_max_seconds=150,
			call_staff_hold_soft_seconds=200,
			call_staff_hold_hard_seconds=400,
			call_max_minutes=20,
		)  # a consistent set saves

	def test_unset_fields_fall_back_to_defaults(self) -> None:
		for field, _default, _low, _high in contract.D04_FIELDS:
			frappe.db.set_single_value(SETTINGS, field, 0)
		frappe.db.set_single_value(SETTINGS, contract.ENABLED_FIELD, 0)
		frappe.db.commit()

		settings = hold_capability.d04_settings()
		self.assertEqual(
			settings,
			{
				"invite_renotify_ms": 30_000,
				"initial_hold_max_ms": 120_000,
				"staff_hold_soft_ms": 180_000,
				"staff_hold_hard_max_ms": 300_000,
				"staff_grace_ms": 15_000,
				"guest_grace_ms": 20_000,
				"max_call_ms": 900_000,
				"max_escalations": 2,
				"enabled": 0,
			},
		)
		self.assertTrue(all(isinstance(value, int) for value in settings.values()))
		self.assertEqual(hold_capability.ttl_seconds(), 60)

	def test_installer_exemption_still_holds(self) -> None:
		"""Every new Int field carries a schema default, so the installer's empty-row exemption (which compares
		Int fields with their defaults) still matches a fresh site."""
		meta = frappe.get_meta(SETTINGS)
		for field, default, _low, _high in contract.D04_FIELDS:
			df = meta.get_field(field)
			self.assertIsNotNone(df, field)
			self.assertEqual(df.fieldtype, "Int")
			self.assertEqual(cint(df.default), default, field)
		flag = meta.get_field(contract.ENABLED_FIELD)
		self.assertEqual(flag.fieldtype, "Check")
		self.assertEqual(cint(flag.default), 0)
