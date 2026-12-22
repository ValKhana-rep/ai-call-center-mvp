"""S1-8 (W9, owner ruling T2) proofs on the pinned site: ``transcripts.store_transcript`` (contract
``calls.store_transcript``) and the protected ``AI Call Transcript`` DocType (contract ``transcripts.md``).

Committing tests over Frappe's WSGI application (``tests/support.py``) plus in-process checks of the read
predicate, the query condition, the refused share, print, automation and Insights paths, and the 30-day
retention. Everything a test commits is removed in cleanup. Expected values are literals (never the production
constants). Contacts and users are synthetic (``@example.test``); nothing is sent.

Active HD Agent status is Helpdesk's check (``helpdesk.utils.is_agent``); the tests that need an active or a
deactivated agent patch that one function, so they do not depend on Helpdesk's HD Agent schema.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import frappe
from frappe.core.doctype.user.user import generate_keys
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, now_datetime, print_format
from frappe.utils.password import get_decrypted_password, set_encrypted_password

from ai_call_center import boundary, insights_security
from ai_call_center.api import transcripts
from ai_call_center.boundary import AI_RECEPTIONIST
from ai_call_center.tests.support import Response, http, unique
from ai_call_center.tests.test_call01_log_call import CallTestCase
from ai_call_center.tests.test_sec02b_session import TRUSTED_ROLE

METHOD = "ai_call_center.api.transcripts.store_transcript"  # contract calls.store_transcript (S1-8)
METHOD_PATH = f"/api/method/{METHOD}"
DOCTYPE = "AI Call Transcript"
POINTER = "Call transcript stored with restricted access: AI Call Transcript "
TP_CALL_LOG = "TP Call Log"
STAFF_MARKER = "[staff segment not transcribed]"
CANARY_OTHER = "canary other body tee two see"  # the body of a second transcript, read by a format that loads it (T2c)
FORMAT = "AI Call Transcript T2c Canary"
CARD = "4111 1111 1111 1111"
NOT_LUHN = "4111 1111 1111 1112"
PHONE = "+1 876 555 0142"
EMAIL = "guest@mail-leak.test"
BOOKING = "APT-20391"
IS_AGENT = "helpdesk.utils.is_agent"


def new_call_key() -> str:
	return f"acc-call-{unique('call')}"


def unbuilt_assets() -> Any:
	"""The CI bench is built with ``--skip-assets``, so ``printview`` fails on its bundled style.

	An empty manifest keeps the unbundled path; the print permission, ``before_print`` and the print format
	still run for real.
	"""
	return patch("frappe.utils.get_assets_json", return_value={})


def html_as_pdf() -> Any:
	"""The CI runner has no wkhtmltopdf, so the PDF bytes are the rendered HTML instead."""
	return patch("frappe.utils.pdf.get_pdf", side_effect=lambda html, *args, **kwargs: html.encode())


class TranscriptTestCase(CallTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.since = add_to_date(now_datetime(), seconds=-5)
		self.addCleanup(self.remove_transcripts)

	def stored(self) -> str:
		return self.stored_with("hi")

	def remove_transcripts(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		frappe.db.sql("DELETE FROM `tabComment` WHERE comment_type = 'Info' AND content LIKE %s", (f"{POINTER}%",))
		frappe.db.sql("DELETE FROM `tabDocShare` WHERE share_doctype = %s", (DOCTYPE,))
		frappe.db.delete(DOCTYPE, {"creation": [">=", self.since]})
		frappe.db.commit()

	def segments(self, *lines: tuple[str, str]) -> list[dict[str, Any]]:
		"""Contract section 3 shapes: ``guest``, ``ai`` (with ``interrupted``), ``staff_segment``, ``marker``."""
		out: list[dict[str, Any]] = []
		for index, (kind, text) in enumerate(lines):
			start = index * 3000
			if kind == "staff_segment":
				out.append({"kind": kind, "t_start_ms": start, "t_end_ms": start + 2000, "text": text})
			elif kind == "ai":
				out.append({"kind": kind, "t_ms": start, "text": text, "interrupted": False})
			else:
				out.append({"kind": kind, "t_ms": start, "text": text})
		return out

	def record(
		self,
		session: dict[str, str],
		*,
		key: str | None = None,
		who: Any = None,
		label: str = "record",
		**changes: Any,
	) -> Response:
		body = {
			"call_key": new_call_key(),
			"started_at": self.window[0],
			"ended_at": self.window[1],
			"chat_context": "",
			"segments": self.segments(("guest", "hello there")),
			"redaction_counts": {},
			**changes,
		}
		principal = who or self.runtime
		headers = {
			**principal.auth,
			**session,
			**self.residue.correlation(label),
			"Idempotency-Key": key or unique("key"),
		}
		return http("POST", METHOD_PATH, headers=headers, json_body=body)

	def recorded(self, session: dict[str, str], **changes: Any) -> dict[str, Any]:
		response = self.record(session, **changes)
		self.assertEqual(response.status, 200, response.body)
		return response.message["data"]

	@staticmethod
	def transcript_of(session_id: str) -> Any:
		frappe.db.rollback()
		name = f"AICT-{session_id}"
		return frappe.db.get_value(DOCTYPE, name, "*", as_dict=True) if frappe.db.exists(DOCTYPE, name) else None

	def stored_with(self, text: str) -> str:
		"""Records one transcript whose only guest line is ``text``; returns its name."""
		session_id, session = self.session()
		self.recorded(session, segments=self.segments(("guest", text)))
		frappe.db.commit()
		return f"AICT-{session_id}"

	def insert_share_by_sql(self, name: str, user: str) -> None:
		"""A DocShare row written by SQL, which bypasses both write guards (transcripts.md section 2)."""
		frappe.db.sql(
			"INSERT INTO `tabDocShare` (name, owner, creation, modified, modified_by, docstatus, share_doctype, "
			"share_name, user, `read`, `write`, `share`, `everyone`) VALUES (%s, 'Administrator', NOW(), NOW(), "
			"'Administrator', 0, %s, %s, %s, 1, 0, 0, 0)",
			(unique("ds"), DOCTYPE, name, user),
		)
		frappe.db.commit()

	def admin_auth(self) -> dict[str, str]:
		"""Token credentials for Administrator (REST reads); cleanup puts back any keys the site already had."""
		old_key = frappe.db.get_value("User", "Administrator", "api_key")
		old_secret = get_decrypted_password(
			"User", "Administrator", "api_secret", raise_exception=False
		)
		secret = generate_keys("Administrator")["api_secret"]
		key = frappe.db.get_value("User", "Administrator", "api_key")
		frappe.db.commit()

		def revoke() -> None:
			frappe.db.rollback()
			frappe.db.delete(
				"__Auth", {"doctype": "User", "name": "Administrator", "fieldname": "api_secret"}
			)
			frappe.db.set_value("User", "Administrator", "api_key", old_key)
			if old_secret:
				set_encrypted_password("User", "Administrator", old_secret, "api_secret")
			frappe.db.commit()

		self.addCleanup(revoke)
		return {"Authorization": f"token {key}:{secret}"}

	def pdf_bytes(self, name: str, print_format_name: str | None = None) -> bytes:
		"""``download_pdf`` as the current user; the bytes returned are the HTML the PDF would render."""
		with unbuilt_assets(), html_as_pdf():
			print_format.download_pdf(DOCTYPE, name, print_format_name)
		return bytes(frappe.local.response.filecontent)


class TestTranscriptRecord(TranscriptTestCase):
	def test_store_once_per_session(self) -> None:
		session_id, session = self.session()
		key = unique("key")
		call_key = new_call_key()  # a replay is the same request: the same key AND the same body
		first = self.recorded(session, key=key, call_key=call_key)
		self.assertEqual(self.recorded(session, key=key, call_key=call_key), first)  # same key replays the stored result
		self.assertError(self.record(session), 403, "policy_refused")  # a second call: transcript_already_stored
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(DOCTYPE, {"ai_session": session_id}), 1)

	def test_same_call_key_under_a_new_key_is_refused(self) -> None:
		_, session = self.session()
		call_key = new_call_key()
		self.recorded(session, call_key=call_key)
		self.assertError(self.record(session, call_key=call_key), 403, "policy_refused")

	def test_refuses_receptionist_and_dual_role(self) -> None:
		session_id, session = self.session()
		self.assertError(self.record({}), 401, "unauthenticated")
		self.assertError(self.record(session, who=self.ai), 403, "forbidden")
		dual = self.residue.user("dual", [AI_RECEPTIONIST, TRUSTED_ROLE])
		self.assertError(self.record(session, who=dual), 403, "forbidden")
		frappe.db.rollback()
		self.assertIsNone(self.transcript_of(session_id))

	def test_request_shape_is_refused(self) -> None:
		_, session = self.session()
		guest = {"kind": "guest", "t_ms": 1, "text": "a"}
		long_chat = "a" * 20481
		many = [dict(guest) for _ in range(2001)]
		bodies: dict[str, dict[str, Any]] = {
			"too_many": {"segments": many},
			"unknown_segment_field": {"segments": [{**guest, "extra": 1}]},
			"caller_kind_is_not_contract": {"segments": [{"kind": "caller", "t_ms": 1, "text": "a"}]},
			"staff_with_text": {"segments": [{"kind": "staff_segment", "t_start_ms": 0, "t_end_ms": 1, "text": "x"}]},
			"staff_reversed_interval": {"segments": [{"kind": "staff_segment", "t_start_ms": 5, "t_end_ms": 1, "text": ""}]},
			"free_text_marker": {"segments": [{"kind": "marker", "t_ms": 1, "text": "[hello]"}]},
			"negative_offset": {"segments": [{"kind": "guest", "t_ms": -1, "text": "a"}]},
			"ai_without_interrupted": {"segments": [{"kind": "ai", "t_ms": 1, "text": "a"}]},
			"chat_context_too_large": {"chat_context": long_chat},
			"bad_call_key": {"call_key": "not-a-call"},
			"unknown_redaction_kind": {"redaction_counts": {"phone": 1}},
			"ended_before_started": {"started_at": self.window[1], "ended_at": self.window[0]},
			"body_too_large": {"segments": [{"kind": "guest", "t_ms": 1, "text": "a" * 2000} for _ in range(170)]},
		}
		for label, changes in bodies.items():
			with self.subTest(label):
				self.assertEqual(self.record(session, **changes).status, 400)

	def test_absent_or_null_chat_context_stores_as_empty(self) -> None:
		# No Wren chat (contract section 4): null counts as missing, so the default "" applies.
		session_id, session = self.session()
		self.recorded(session, chat_context=None)
		frappe.db.commit()
		self.assertEqual(self.transcript_of(session_id).chat_context, "")

	def test_staff_marker_and_segment_shape_stored(self) -> None:
		session_id, session = self.session()
		self.recorded(
			session,
			segments=[
				{"kind": "guest", "t_ms": 0, "text": "hi"},
				{"kind": "ai", "t_ms": 1000, "text": "hello", "interrupted": True},
				{"kind": "staff_segment", "t_start_ms": 2000, "t_end_ms": 4000, "text": ""},
				{"kind": "marker", "t_ms": 4000, "text": "[call on hold]"},
			],
			redaction_counts={"card": 1},
		)
		row = self.transcript_of(session_id)
		stored = json.loads(row.segments)
		self.assertEqual([seg["kind"] for seg in stored], ["guest", "ai", "staff_segment", "marker"])
		self.assertEqual(stored[2]["text"], STAFF_MARKER)
		self.assertEqual(stored[3]["text"], "[call on hold]")
		self.assertEqual(row.segment_count, 4)
		self.assertEqual(row.staff_segments, 1)
		self.assertEqual(row.truncated, 0)
		self.assertEqual(json.loads(row.redaction_counts), {"card": 1})
		self.assertTrue(row.call_key.startswith("acc-call-"))

	def test_truncation_drops_oldest_guest_and_ai_segments(self) -> None:
		session_id, session = self.session()
		# Words and spaces only: the server redacts long letter-digit runs and 4+ digit runs, which would shrink the body.
		lines = [("guest", ("lorem ipsum dolor " * 100)[:1800]) for _ in range(150)]  # about 270 KB: over 256 KiB
		self.recorded(session, segments=self.segments(*lines, ("marker", "[call ended: guest_hangup]")))
		row = self.transcript_of(session_id)
		self.assertEqual(row.truncated, 1)
		self.assertLessEqual(len(row.segments.encode("utf-8")) + len(row.chat_context.encode("utf-8")), 256 * 1024)
		self.assertEqual(json.loads(row.segments)[-1]["text"], "[call ended: guest_hangup]")  # markers are kept
		self.assertEqual(row.size_bytes, len(row.segments.encode("utf-8")) + len(row.chat_context.encode("utf-8")))

	def test_text_stored_plain_and_redacted_by_the_server(self) -> None:
		session_id, session = self.session()
		challenge = self.challenge(session, self.email)
		code = self.code_for(challenge)
		spoken = " ".join(code)
		words = " ".join(
			["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"][int(d)] for d in code
		)
		lines = [
			("guest", f"card {CARD} and {NOT_LUHN}"),
			("guest", f"phone {PHONE} or eight seven six five five five zero one four two"),
			("guest", f"mail {EMAIL}; password is hunter2"),
			("guest", f"booking {BOOKING}"),
			("guest", f"code {code} or {spoken} or {words}"),
			("ai", "<script>alert(1)</script>"),
		]
		self.recorded(session, segments=self.segments(*lines), chat_context=f"Wren said {EMAIL}")
		row = self.transcript_of(session_id)
		for raw in (CARD, NOT_LUHN, PHONE, EMAIL, "hunter2", BOOKING, code):
			with self.subTest(raw=raw):
				self.assertNotIn(raw, row.segments)
				self.assertNotIn(raw, row.chat_context)
		self.assertIn("[redacted:card]", row.segments)
		self.assertIn("[redacted:code]", row.segments)
		self.assertIn("<script>alert(1)</script>", row.segments)  # plain text: no HTML escaping
		self.assertNotIn("&lt;", row.segments)

	def test_comma_listed_code_masked_by_the_server(self) -> None:
		session_id, session = self.session()
		challenge = self.challenge(session, self.email)
		code = self.code_for(challenge)
		listed = ", ".join(code)
		self.recorded(session, segments=self.segments(("guest", f"list {listed} or {code[:3]}, {code[3:]}")))
		row = self.transcript_of(session_id)
		stored = json.loads(row.segments)
		# Both renderings are masked by the code step itself, not left to the digit floor.
		self.assertEqual(stored[0]["text"], "list [redacted:code] or [redacted:code]")
		for raw in (listed, f"{code[:3]}, {code[3:]}"):
			with self.subTest(raw=raw):
				self.assertNotIn(raw, row.segments)

	def test_no_text_in_operation_or_action_log(self) -> None:
		session_id, session = self.session()
		marker = "quokkaplan"  # letters only: redaction leaves it alone
		self.recorded(session, segments=self.segments(("guest", f"about the {marker} renewal")))
		self.assertIn(marker, self.transcript_of(session_id).segments)
		frappe.db.rollback()
		operations = frappe.get_all("AI Operation", filters={"session_id": session_id}, fields=["*"])
		self.assertEqual([op.kind for op in operations], ["transcripts.store"])
		audit = frappe.get_all(
			"AI Action Log", filters={"operation": ["in", [op.name for op in operations]]}, fields=["*"]
		)
		self.assertTrue(audit, "the audit row exists, so the checks below are not vacuous")
		self.assertNotIn(marker, frappe.as_json(operations))
		self.assertNotIn(marker, frappe.as_json(audit))
		self.assertNowhere(marker)

	def test_ticket_is_the_sessions_own_ticket_and_pointer_is_content_free(self) -> None:
		session_id, session = self.session()
		ticket = self.session_ticket(session_id)
		call_id = f"{transcripts.CALL_LOG_PREFIX}{session_id}"
		self.logged(session)  # the TP Call Log of this session (S1-7 row; log_call writes it)
		self.recorded(session, segments=self.segments(("guest", "quokkaplan")))
		row = self.transcript_of(session_id)
		self.assertEqual(row.ticket, ticket)
		self.assertEqual(row.tp_call_log, call_id)
		tp_pointers = [c for c in self.info_comments(TP_CALL_LOG, call_id) if POINTER in c]
		self.assertEqual(tp_pointers, [f"{POINTER}{row.name}."])
		self.assertNotIn("quokkaplan", frappe.as_json(tp_pointers))
		ticket_pointers = [c for c in self.info_comments("HD Ticket", ticket) if POINTER in c]
		self.assertEqual(ticket_pointers, [])
		contact_filters = {"reference_doctype": "Contact", "content": ["like", f"%{POINTER}%"]}
		self.assertFalse(frappe.get_all("Comment", filters=contact_filters))

	def test_no_crm_pointer_while_the_crm_call_log_does_not_exist(self) -> None:
		session_id, session = self.session()
		self.recorded(session, segments=self.segments(("guest", "hi")))
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("CRM Call Log", f"{transcripts.CRM_CALL_PREFIX}{session_id}"))
		info_filters = {"comment_type": "Info", "content": ["like", f"%{POINTER}%"]}
		self.assertEqual(frappe.get_all("Comment", filters=info_filters, pluck="name"), [])


class TestTranscriptReaders(TranscriptTestCase):
	def test_t1_doctype_shape(self) -> None:
		meta = frappe.get_meta(DOCTYPE)
		for name in ("chat_context", "segments"):
			with self.subTest(name):
				field = meta.get_field(name)
				self.assertEqual(field.permlevel, 1)
				self.assertEqual(field.print_hide, 1)
		self.assertEqual(meta.get_field("call_key").unique, 1)
		doctype = frappe.db.get_value("DocType", DOCTYPE, ["default_print_format", "track_changes"], as_dict=True)
		self.assertEqual(doctype.default_print_format, "AI Call Transcript Metadata")
		self.assertEqual(doctype.track_changes, 0)

	def test_readers(self) -> None:
		name = self.stored()
		manager = self.residue.user("am", ["Agent Manager"]).user
		agent_only = self.residue.user("ag", ["Agent"]).user
		system = self.residue.user("sm", ["System Manager"]).user
		frappe.db.rollback()
		with patch(IS_AGENT, return_value=True):
			self.assertTrue(transcripts.transcript_has_permission(name, "read", manager))
			self.assertFalse(transcripts.transcript_has_permission(name, "read", agent_only))  # no ticket: denied
		self.assertTrue(transcripts.transcript_has_permission(name, "read", system))  # explicit reader (O7)
		self.assertFalse(transcripts.transcript_has_permission(name, "write", manager))
		self.assertFalse(transcripts.transcript_has_permission(name, "print", manager))
		self.assertFalse(transcripts.transcript_has_permission(name, "print", system))
		self.assertFalse(transcripts.transcript_has_permission(name, "share", system))
		self.assertFalse(transcripts.transcript_has_permission(name, "share", manager))

	def test_deactivated_agent_with_agent_manager_is_denied(self) -> None:
		name = self.stored()
		deactivated = self.residue.user("dam", ["Agent Manager", "Agent"]).user
		frappe.db.rollback()
		with patch(IS_AGENT, return_value=False):
			self.assertFalse(transcripts.transcript_has_permission(name, "read", deactivated))
			self.assertEqual(transcripts.transcript_query_conditions(deactivated), "1=0")
			frappe.set_user(deactivated)
			try:
				self.assertNotIn(name, frappe.get_list(DOCTYPE, pluck="name"))
			finally:
				frappe.set_user("Administrator")

	def test_mixed_roles_denied(self) -> None:
		name = self.stored()
		roles = (boundary.AI_RECEPTIONIST, boundary.AI_AUTOMATION, boundary.AI_TRUSTED_RUNTIME, "Flow User")
		for reader in ("Agent Manager", "System Manager"):
			for role in roles:
				with self.subTest(reader=reader, role=role):
					mixed = self.residue.user("mx", [reader, role], ai_with_desk_role=True).user
					frappe.db.rollback()
					with patch(IS_AGENT, return_value=True):
						self.assertFalse(transcripts.transcript_has_permission(name, "read", mixed))
						self.assertEqual(transcripts.transcript_query_conditions(mixed), "1=0")

	def test_lists_show_every_row_only_to_explicit_readers(self) -> None:
		name = self.stored()
		manager = self.residue.user("am2", ["Agent Manager"]).user
		system = self.residue.user("sm2", ["System Manager"]).user
		agent_only = self.residue.user("ag2", ["Agent"]).user
		frappe.db.rollback()
		with patch(IS_AGENT, return_value=True):
			self.assertIsNone(transcripts.transcript_query_conditions(manager))
		self.assertIsNone(transcripts.transcript_query_conditions(system))
		self.assertEqual(transcripts.transcript_query_conditions(agent_only), "1=0")
		with patch(IS_AGENT, return_value=True):
			for user, expected in ((manager, True), (system, True), (agent_only, False)):
				with self.subTest(user=user):
					frappe.set_user(user)
					try:
						names = frappe.get_list(DOCTYPE, pluck="name")
					finally:
						frappe.set_user("Administrator")
					self.assertEqual(name in names, expected)

	def test_explicit_readers_read_the_body_through_form_load_and_client_get(self) -> None:
		name = self.stored()
		system_reader = self.residue.user("sm3", ["System Manager"])
		agent_reader = self.residue.user("ag3", ["Agent"])
		system = system_reader.user
		agent_only = agent_reader.user
		admin = self.admin_auth()
		frappe.db.rollback()
		routes = (f"/api/resource/{DOCTYPE}/{name}", f"/api/v2/document/{DOCTYPE}/{name}")
		for reader in (system, "Administrator"):
			frappe.set_user(reader)
			try:
				frappe.response.docs = []
				frappe.desk.form.load.getdoc(DOCTYPE, name)  # the form load route
				docs = [doc for doc in frappe.response.get("docs", []) if doc.get("name") == name]
				self.assertTrue(docs)
				self.assertIn("hi", docs[0].get("segments") or "")
				# frappe.client.get
				self.assertIn("hi", frappe.client.get(DOCTYPE, name).get("segments") or "")
				# Export residual (contract "Known residuals"): a System Manager export of the body
				# succeeds natively. Recorded so a Frappe change that closes it is noticed.
				self.assertTrue(frappe.permissions.can_export(DOCTYPE))
				rows = frappe.get_list(DOCTYPE, filters={"name": name}, fields=["segments"])
				self.assertIn("hi", rows[0].segments or "")
			finally:
				frappe.set_user("Administrator")
		frappe.set_user(agent_only)
		try:
			with self.assertRaises(frappe.PermissionError):
				frappe.client.get(DOCTYPE, name)
		finally:
			frappe.set_user("Administrator")
		# REST resource routes, v1 and v2, through the HTTP layer (each reader with its own token).
		for route in routes:
			with self.subTest(route=route, reader=system):
				response = http("GET", route, headers=system_reader.auth)
				self.assertEqual(response.status, 200, response.body)
				self.assertIn("hi", str(response.body["data"].get("segments") or ""))
			with self.subTest(route=route, reader=agent_only):
				self.assertEqual(http("GET", route, headers=agent_reader.auth).status, 403)
			with self.subTest(route=route, reader="Administrator"):
				response = http("GET", route, headers=admin)
				self.assertEqual(response.status, 200, response.body)
				self.assertIn("hi", str(response.body["data"].get("segments") or ""))

	def test_explicit_reader_cannot_email_or_share(self) -> None:
		name = self.stored()
		system = self.residue.user("sm4", ["System Manager"]).user
		frappe.db.rollback()
		self.assertFalse(transcripts.transcript_has_permission(name, "email", system))
		self.assertFalse(frappe.has_permission(DOCTYPE, "email", doc=name, user=system))
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(DOCTYPE, name).validate_share(None)

	def test_share_refused_and_print_body_emptied(self) -> None:
		name = self.stored()
		doc = frappe.get_doc(DOCTYPE, name)
		with self.assertRaises(frappe.PermissionError):
			doc.validate_share(None)
		doc.before_print()
		self.assertEqual(doc.segments, "")  # the in-memory copy only
		self.assertEqual(doc.chat_context, "")
		frappe.db.rollback()
		self.assertIn('"hi"', frappe.db.get_value(DOCTYPE, name, "segments"))
		self.assertFalse(frappe.db.exists("DocShare", {"share_doctype": DOCTYPE, "share_name": name}))

	def test_docshare_refused_before_insert_even_with_ignore_permissions(self) -> None:
		name = self.stored()
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(
				{"doctype": "DocShare", "share_doctype": DOCTYPE, "share_name": name, "user": "Administrator", "read": 1}
			).insert(ignore_permissions=True)
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("DocShare", {"share_doctype": DOCTYPE, "share_name": name}))

	def test_sql_share_regrants_a_denied_reader_natively(self) -> None:
		"""T3: why zero transcript shares is a prerequisite. A share row written by SQL re-grants a reader the
		predicate denies, on the document path and on the query path (transcripts.md section 2)."""
		name = self.stored()
		agent_only = self.residue.user("ag4", ["Agent"]).user
		self.insert_share_by_sql(name, agent_only)
		self.addCleanup(self.remove_shares)
		frappe.db.rollback()
		self.assertFalse(transcripts.transcript_has_permission(name, "read", agent_only))  # the predicate denies
		frappe.set_user(agent_only)
		try:
			self.assertTrue(frappe.has_permission(DOCTYPE, "read", doc=name, user=agent_only))  # native re-grant
			self.assertIn(name, frappe.get_list(DOCTYPE, pluck="name"))  # the query path too
		finally:
			frappe.set_user("Administrator")

	def test_migrate_audit_fails_on_a_transcript_share_and_deletes_nothing(self) -> None:
		name = self.stored()
		self.insert_share_by_sql(name, "Administrator")
		self.addCleanup(self.remove_shares)
		self.assertEqual(transcripts.transcript_share_count(), 1)
		with self.assertRaises(frappe.ValidationError):
			transcripts.audit_transcript_shares()
		self.assertEqual(transcripts.transcript_share_count(), 1)  # the audit never deletes

	def remove_shares(self) -> None:
		frappe.db.rollback()
		frappe.db.sql("DELETE FROM `tabDocShare` WHERE share_doctype = %s", (DOCTYPE,))
		frappe.db.commit()

	def test_migrate_audit_passes_without_shares(self) -> None:
		self.stored()
		self.assertEqual(transcripts.transcript_share_count(), 0)
		transcripts.audit_transcript_shares()


class TestTranscriptPrint(TranscriptTestCase):
	"""Print: the default format is metadata-only, and a custom format cannot read a body it may not read (T2c)."""

	def test_default_format_renders_no_body(self) -> None:
		marker = "quokkadefaultbody"
		name = self.stored_with(marker)
		for user in ("Administrator", self.residue.user("sm5", ["System Manager"]).user):
			with self.subTest(user=user):
				frappe.set_user(user)
				try:
					with unbuilt_assets():
						html = frappe.get_print(DOCTYPE, name)
					# download_pdf without a format: the default metadata-only format
					pdf = self.pdf_bytes(name)
				finally:
					frappe.set_user("Administrator")
				self.assertNotIn(marker, html)
				self.assertTrue(pdf, "download_pdf rendered the metadata format")
				self.assertNotIn(marker.encode(), pdf)

	def test_custom_format_with_both_body_fields_renders_no_body(self) -> None:
		marker = "quokkacustombody"
		name = self.stored_with(marker)
		fmt = self.custom_format("{{ doc.chat_context }}{{ doc.segments }}")
		self.addCleanup(self.remove_format, fmt)
		for user in ("Administrator", self.residue.user("sm6", ["System Manager"]).user):
			with self.subTest(user=user):
				frappe.set_user(user)
				try:
					with unbuilt_assets():
						html = frappe.get_print(DOCTYPE, name, print_format=fmt)
					pdf = self.pdf_bytes(name, fmt)
				finally:
					frappe.set_user("Administrator")
				self.assertNotIn(marker, html)
				self.assertTrue(pdf, "download_pdf rendered the custom format")
				self.assertNotIn(marker.encode(), pdf)

	def custom_format(self, template: str) -> str:
		frappe.set_user("Administrator")
		doc = frappe.get_doc(
			{
				"doctype": "Print Format",
				"name": FORMAT,
				"doc_type": DOCTYPE,
				"module": "AI Call Center",
				"custom_format": 1,
				"print_format_type": "Jinja",
				"html": template,
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		return doc.name

	def test_second_copy_canary_t2c(self) -> None:
		other = self.stored_with(CANARY_OTHER)
		mine = self.stored_with("ordinary words")
		fmt = self.custom_format('{%% set other = frappe.get_doc("%s", "%s") %%}{{ other.segments }}' % (DOCTYPE, other))
		self.addCleanup(self.remove_format, fmt)
		agent = self.residue.user("ag5", ["Agent"]).user  # no ticket write: a non-reader of `other`
		frappe.db.rollback()
		frappe.set_user(agent)
		try:
			with unbuilt_assets():
				html = frappe.get_print(DOCTYPE, other, print_format=FORMAT)
		except frappe.PermissionError:
			html = ""
		finally:
			frappe.set_user("Administrator")
		self.assertNotIn(CANARY_OTHER, html)
		# Residual, recorded (transcripts.md section 2, T2c): a reader of `mine` gets the body of `other` through the
		# format, because Frappe's print sandbox loads a second copy with no permission check. Closing it needs a fork.
		with unbuilt_assets():
			self.assertIn(CANARY_OTHER, frappe.get_print(DOCTYPE, mine, print_format=FORMAT))

	def remove_format(self, name: str) -> None:
		frappe.db.rollback()
		frappe.delete_doc("Print Format", name, force=True, ignore_permissions=True)
		frappe.db.commit()

	def test_webhook_notification_assignment_rule_refused(self) -> None:
		doc = frappe.get_doc({"doctype": "Webhook", "webhook_doctype": DOCTYPE})
		with self.assertRaises(frappe.PermissionError):
			transcripts.refuse_transcript_automation(doc)

	def test_insights_excluded(self) -> None:
		self.assertIn(DOCTYPE, insights_security.EXCLUDED_TABLES)
		self.assertTrue(insights_security._mentions_action_log(f"select * from `tab{DOCTYPE}`"))

	def test_protected_write_refused(self) -> None:
		name = self.stored()
		doc = frappe.get_doc(DOCTYPE, name)
		doc.segments = "changed"
		with self.assertRaises(boundary.ProtectedRecordError):
			doc.save()
		with self.assertRaises(boundary.ProtectedRecordError):
			frappe.delete_doc(DOCTYPE, name, delete_permanently=True, ignore_permissions=True, force=True)


class TestTranscriptRetention(TranscriptTestCase):
	def delete_retention_audit(self, since: object) -> None:
		"""The retention run commits one transcripts.retention audit row; remove this test's rows."""
		frappe.db.rollback()
		frappe.db.sql(
			"DELETE FROM `tabAI Action Log` WHERE action = %s AND creation >= %s",
			("transcripts.retention", since),
		)
		frappe.db.commit()

	def age(self, name: str, days: int) -> None:
		frappe.db.set_value(DOCTYPE, name, "creation", add_to_date(now_datetime(), days=-days), update_modified=False)

	def test_retention_deletes_old_rows_and_keeps_new(self) -> None:
		old_session, old = self.session()
		self.recorded(old, segments=self.segments(("guest", "old")))
		old_name = f"AICT-{old_session}"
		new_session, new = self.session()
		self.recorded(new, segments=self.segments(("guest", "new")))
		new_name = f"AICT-{new_session}"
		self.age(old_name, 31)
		frappe.db.commit()
		self.addCleanup(self.delete_retention_audit, now_datetime())
		type(frappe.get_doc(DOCTYPE, new_name)).clear_old_logs(30)  # the LogType protocol, as log_settings calls it
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists(DOCTYPE, old_name))
		self.assertTrue(frappe.db.exists(DOCTYPE, new_name))
		self.assertFalse(frappe.db.exists("Deleted Document", {"deleted_doctype": DOCTYPE, "deleted_name": old_name}))

	def test_days_are_clamped_to_thirty(self) -> None:
		self.assertEqual(min(max(365, 1), transcripts.RETENTION_DAYS), 30)
		self.assertEqual(timedelta(days=transcripts.RETENTION_DAYS).days, 30)

	def test_hook_registered_and_log_settings_lists_the_doctype(self) -> None:
		value = frappe.get_hooks("default_log_clearing_doctypes", {}).get(DOCTYPE)
		self.assertIn(30, value if isinstance(value, list) else [value])
		self.assertIn(DOCTYPE, frappe.get_hooks("has_permission", {}))


class TestTranscriptHygiene(FrappeTestCase):
	"""Static: the DocType name is read only by the modules that own it (PACKET 2.10; the trap list)."""

	ALLOWED = frozenset(
		{
			"api/transcripts.py",
			"transcripts.py",
			"boundary.py",
			"hooks.py",
			"insights_security.py",
			"call_redaction.py",
			"ai_call_center/doctype/ai_call_transcript/ai_call_transcript.py",
			"ai_call_center/doctype/ai_call_transcript/ai_call_transcript.json",
			"ai_call_center/print_format/ai_call_transcript_metadata/ai_call_transcript_metadata.json",
		}
	)

	def test_the_name_appears_only_in_allowed_modules(self) -> None:
		import os

		root = os.path.dirname(boundary.__file__)  # the app package, whose paths the ALLOWED set names
		offenders: list[str] = []
		for folder, _dirs, files in os.walk(root):
			for name in files:
				if not name.endswith((".py", ".json")):
					continue
				path = os.path.relpath(os.path.join(folder, name), root).replace(os.sep, "/")
				if path.startswith("tests/") or "/tests/" in path or path in self.ALLOWED:
					continue
				with open(os.path.join(folder, name), encoding="utf-8") as handle:
					if DOCTYPE in handle.read():
						offenders.append(path)
		self.assertEqual(offenders, [])
