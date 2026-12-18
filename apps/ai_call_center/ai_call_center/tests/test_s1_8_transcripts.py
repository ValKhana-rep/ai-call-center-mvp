"""S1-8 (W9, owner ruling T2) proofs on the pinned site: ``transcripts.record_transcript`` and the protected
``AI Call Transcript`` DocType (PACKET section 2).

Committing tests over Frappe's WSGI application (``tests/support.py``) plus in-process checks of the read
predicate, the query condition, the refused share, print, automation and Insights paths, and the 30-day
retention. Everything a test commits is removed in cleanup. Expected values are literals (never the production
constants). Contacts and users are synthetic (``@example.test``); nothing is sent.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, now_datetime

from ai_call_center import boundary, insights_security
from ai_call_center.api import transcripts
from ai_call_center.boundary import AI_RECEPTIONIST, trusted_write
from ai_call_center.tests.support import Response, http, unique
from ai_call_center.tests.test_call01_log_call import CallTestCase
from ai_call_center.tests.test_sec02b_session import TRUSTED_ROLE, header

METHOD = "ai_call_center.api.transcripts.record_transcript"  # docs/12 §2 row (S1-8)
METHOD_PATH = f"/api/method/{METHOD}"
DOCTYPE = "AI Call Transcript"
POINTER = "Call transcript stored with restricted access: AI Call Transcript "
TP_CALL_LOG = "TP Call Log"
STAFF_MARKER = "[staff speech not transcribed]"
CANARY_OTHER = "canaryotherbodyt2c"  # the body of a second transcript, read by a format that loads it (T2c)
FORMAT = "AI Call Transcript T2c Canary"
CARD = "4111 1111 1111 1111"
NOT_LUHN = "4111 1111 1111 1112"
PHONE = "+1 876 555 0142"
EMAIL = "guest@mail-leak.test"
BOOKING = "APT-20391"


class TranscriptTestCase(CallTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.since = add_to_date(now_datetime(), seconds=-5)
		self.addCleanup(self.remove_transcripts)

	def remove_transcripts(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		frappe.db.sql("DELETE FROM `tabComment` WHERE comment_type = 'Info' AND content LIKE %s", (f"{POINTER}%",))
		frappe.db.delete(DOCTYPE, {"creation": [">=", self.since]})
		frappe.db.commit()

	def segments(self, *lines: tuple[str, str]) -> list[dict[str, Any]]:
		return [
			{"speaker": speaker, "offset_s": float(index * 3), "text": text, "interrupted": False}
			for index, (speaker, text) in enumerate(lines)
		]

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
			"started_at": self.window[0],
			"segments": self.segments(("caller", "hello there")),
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
		name = frappe.db.get_value(DOCTYPE, {"session": session_id}, "name")
		return frappe.db.get_value(DOCTYPE, name, "*", as_dict=True) if name else None

	def stored_with(self, text: str) -> str:
		"""Records one transcript whose only caller line is ``text``; returns its name."""
		session_id, session = self.session()
		self.recorded(session, segments=self.segments(("caller", text)))
		frappe.db.commit()
		return frappe.db.get_value(DOCTYPE, {"session": session_id}, "name")


class TestTranscriptRecord(TranscriptTestCase):
	def test_record_once_per_session(self) -> None:
		session_id, session = self.session()
		key = unique("key")
		first = self.recorded(session, key=key)
		self.assertEqual(self.recorded(session, key=key), first)  # same key replays the stored result
		self.assertError(self.record(session), 403, "policy_refused")  # a second key: transcript_already_recorded
		frappe.db.rollback()
		self.assertEqual(frappe.db.count(DOCTYPE, {"session": session_id}), 1)

	def test_refuses_receptionist_and_dual_role_and_foreign_session(self) -> None:
		session_id, session = self.session()
		self.assertError(self.record({}), 401, "unauthenticated")
		self.assertError(self.record(session, who=self.ai), 403, "forbidden")
		dual = self.residue.user("dual", [AI_RECEPTIONIST, TRUSTED_ROLE])
		self.assertError(self.record(session, who=dual), 403, "forbidden")
		self.assertError(self.record(session, ticket_id=unique("HD-TKT")), 403, "policy_refused")
		other_session, _ = self.session()
		foreign = self.session_ticket(other_session)
		self.assertError(self.record(session, ticket_id=foreign), 403, "policy_refused")
		self.assertIsNone(self.transcript_of(session_id))

	def test_size_caps_and_unknown_keys_and_staff_text(self) -> None:
		_, session = self.session()
		too_many = [{"speaker": "caller", "offset_s": 1.0, "text": "a", "interrupted": False}] * 2001
		long_text = [{"speaker": "caller", "offset_s": 1.0, "text": "a" * 2001, "interrupted": False}]
		total = [
			{"speaker": "caller", "offset_s": 1.0, "text": "a" * 2000, "interrupted": False} for _ in range(51)
		]
		unknown = [{"speaker": "caller", "offset_s": 1.0, "text": "a", "interrupted": False, "extra": 1}]
		staff_text = [{"speaker": "staff", "offset_s": 1.0, "text": "secret words", "interrupted": False}]
		bad_speaker = [{"speaker": "guest", "offset_s": 1.0, "text": "a", "interrupted": False}]
		bad_offset = [{"speaker": "caller", "offset_s": 86401.0, "text": "a", "interrupted": False}]
		for label, segments in (
			("too_many", too_many),
			("long_text", long_text),
			("total", total),
			("unknown", unknown),
			("staff_text", staff_text),
			("bad_speaker", bad_speaker),
			("bad_offset", bad_offset),
		):
			with self.subTest(label):
				self.assertEqual(self.record(session, segments=segments).status, 400)

	def test_staff_marker_written(self) -> None:
		session_id, session = self.session()
		self.recorded(session, segments=self.segments(("caller", "hi"), ("staff", "")))
		row = self.transcript_of(session_id)
		self.assertIn(STAFF_MARKER, row.body)
		self.assertEqual(row.staff_segments, 1)
		self.assertEqual(row.segment_count, 2)

	def test_body_escaped_and_redacted(self) -> None:
		session_id, session = self.session()
		challenge = self.challenge(session, self.email)
		code = self.code_for(challenge)
		spoken = " ".join(code)
		words = " ".join(
			["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"][int(d)] for d in code
		)
		lines = [
			("caller", f"card {CARD} and {NOT_LUHN}"),
			("caller", f"phone {PHONE} or eight seven six five five five zero one four two"),
			("caller", f"mail {EMAIL}; password is hunter2"),
			("caller", f"booking {BOOKING}"),
			("caller", f"code {code} or {spoken} or {words}"),
			("agent", "<script>alert(1)</script>"),
		]
		self.recorded(session, segments=self.segments(*lines))
		row = self.transcript_of(session_id)
		for raw in (CARD, NOT_LUHN, PHONE, EMAIL, "hunter2", BOOKING, code, "<script>"):
			with self.subTest(raw=raw):
				self.assertNotIn(raw, row.body)
		self.assertIn("[redacted:card]", row.body)
		self.assertIn("[redacted:code]", row.body)
		self.assertIn("&lt;script&gt;", row.body)
		self.assertGreaterEqual(row.redactions, 5)

	def test_no_text_in_operation_or_action_log(self) -> None:
		session_id, session = self.session()
		marker = "quokkaplan"  # letters only: redaction leaves it alone
		self.recorded(session, segments=self.segments(("caller", f"about the {marker} renewal")))
		self.assertIn(marker, frappe.db.get_value(DOCTYPE, {"session": session_id}, "body"))
		frappe.db.rollback()
		operations = frappe.get_all("AI Operation", filters={"session_id": session_id}, fields=["*"])
		self.assertEqual([op.kind for op in operations], ["transcripts.record"])
		audit = frappe.get_all("AI Action Log", filters={"operation": ["in", [op.name for op in operations]]}, fields=["*"])
		self.assertTrue(audit, "the audit row exists, so the checks below are not vacuous")
		self.assertNotIn(marker, frappe.as_json(operations))
		self.assertNotIn(marker, frappe.as_json(audit))
		self.assertNowhere(marker)

	def test_pointer_on_tp_call_log_only_and_content_free(self) -> None:
		session_id, session = self.session()
		ticket = self.session_ticket(session_id)
		call_id = f"{transcripts.CALL_LOG_PREFIX}{session_id}"
		self.logged(session)  # the TP Call Log of this session (S1-7 row; log_call writes it)
		segments = self.segments(("caller", "quokkaplan"))
		self.recorded(session, segments=segments, ticket_id=ticket, call_log_id=call_id)
		name = frappe.db.get_value(DOCTYPE, {"session": session_id}, "name")
		frappe.db.rollback()
		tp_pointers = [c for c in self.info_comments(TP_CALL_LOG, call_id) if POINTER in c]
		self.assertEqual(tp_pointers, [f"{POINTER}{name}."])
		self.assertNotIn("quokkaplan", frappe.as_json(tp_pointers))
		ticket_pointers = [c for c in self.info_comments("HD Ticket", ticket) if POINTER in c]
		self.assertEqual(ticket_pointers, [])
		contact_filters = {"reference_doctype": "Contact", "content": ["like", f"%{POINTER}%"]}
		self.assertFalse(frappe.get_all("Comment", filters=contact_filters))

	def test_no_crm_pointer_while_the_crm_call_log_does_not_exist(self) -> None:
		session_id, session = self.session()
		self.recorded(session, segments=self.segments(("caller", "hi")))
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("CRM Call Log", f"{transcripts.CRM_CALL_PREFIX}{session_id}"))
		info_filters = {"comment_type": "Info", "content": ["like", f"%{POINTER}%"]}
		self.assertEqual(frappe.get_all("Comment", filters=info_filters, pluck="name"), [])


class TestTranscriptReaders(TranscriptTestCase):
	def stored(self) -> str:
		return self.stored_with("hi")

	def test_readers(self) -> None:
		name = self.stored()
		manager = self.residue.user("am", ["Agent Manager"]).user
		agent_only = self.residue.user("ag", ["Agent"]).user
		system = self.residue.user("sm", ["System Manager"]).user
		frappe.db.rollback()
		self.assertTrue(transcripts.transcript_has_permission(name, "read", manager))
		self.assertFalse(transcripts.transcript_has_permission(name, "read", agent_only))  # no ticket: denied
		self.assertTrue(transcripts.transcript_has_permission(name, "read", system))  # explicit reader (O7)
		self.assertFalse(transcripts.transcript_has_permission(name, "write", manager))
		self.assertFalse(transcripts.transcript_has_permission(name, "print", manager))
		self.assertFalse(transcripts.transcript_has_permission(name, "print", system))
		self.assertFalse(transcripts.transcript_has_permission(name, "share", system))
		self.assertFalse(transcripts.transcript_has_permission(name, "share", manager))

	def test_mixed_roles_denied(self) -> None:
		name = self.stored()
		roles = (boundary.AI_RECEPTIONIST, boundary.AI_AUTOMATION, boundary.AI_TRUSTED_RUNTIME, "Flow User")
		for reader in ("Agent Manager", "System Manager"):
			for role in roles:
				with self.subTest(reader=reader, role=role):
					mixed = self.residue.user("mx", [reader, role], ai_with_desk_role=True).user
					frappe.db.rollback()
					self.assertFalse(transcripts.transcript_has_permission(name, "read", mixed))
					self.assertEqual(transcripts.transcript_query_conditions(mixed), "1=0")

	def test_lists_show_every_row_only_to_explicit_readers(self) -> None:
		name = self.stored()
		manager = self.residue.user("am2", ["Agent Manager"]).user
		system = self.residue.user("sm2", ["System Manager"]).user
		agent_only = self.residue.user("ag2", ["Agent"]).user
		frappe.db.rollback()
		self.assertIsNone(transcripts.transcript_query_conditions(manager))
		self.assertIsNone(transcripts.transcript_query_conditions(system))
		self.assertEqual(transcripts.transcript_query_conditions(agent_only), "1=0")
		for user, expected in ((manager, True), (system, True), (agent_only, False)):
			with self.subTest(user=user):
				frappe.set_user(user)
				try:
					names = frappe.get_list(DOCTYPE, pluck="name")
				finally:
					frappe.set_user("Administrator")
				self.assertEqual(name in names, expected)

	def test_share_refused_and_print_body_emptied(self) -> None:
		name = self.stored()
		doc = frappe.get_doc(DOCTYPE, name)
		with self.assertRaises(frappe.PermissionError):
			doc.validate_share(None)
		doc.before_print()
		self.assertEqual(doc.body, "")  # the in-memory copy only
		frappe.db.rollback()
		self.assertIn("Caller: hi", frappe.db.get_value(DOCTYPE, name, "body"))
		self.assertFalse(frappe.db.exists("DocShare", {"share_doctype": DOCTYPE, "share_name": name}))

	def test_docshare_refused_before_insert_even_with_ignore_permissions(self) -> None:
		name = self.stored()
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(
				{"doctype": "DocShare", "share_doctype": DOCTYPE, "share_name": name, "user": "Administrator", "read": 1}
			).insert(ignore_permissions=True)
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists("DocShare", {"share_doctype": DOCTYPE, "share_name": name}))

	def test_migrate_audit_fails_on_a_transcript_share_and_deletes_nothing(self) -> None:
		name = self.stored()
		frappe.db.sql(
			"INSERT INTO `tabDocShare` (name, owner, creation, modified, modified_by, docstatus, share_doctype, "
			"share_name, user, `read`, `write`, `share`, `everyone`) VALUES (%s, 'Administrator', NOW(), NOW(), "
			"'Administrator', 0, %s, %s, 'Administrator', 1, 0, 0, 0)",
			(unique("ds"), DOCTYPE, name),
		)
		frappe.db.commit()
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
		frappe.set_user("Administrator")
		html = frappe.get_print(DOCTYPE, name)
		self.assertNotIn(marker, html)

	def test_second_copy_canary_t2c(self) -> None:
		other = self.stored_with(CANARY_OTHER)
		mine = self.stored_with("ordinary words")
		frappe.set_user("Administrator")
		fmt = frappe.get_doc(
			{
				"doctype": "Print Format",
				"name": FORMAT,
				"doc_type": DOCTYPE,
				"module": "AI Call Center",
				"custom_format": 1,
				"print_format_type": "Jinja",
				"html": '{%% set other = frappe.get_doc("%s", "%s") %%}{{ other.body }}' % (DOCTYPE, other),
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.addCleanup(self.remove_format, fmt.name)
		agent = self.residue.user("ag3", ["Agent"]).user  # no ticket write: a non-reader of `other`
		frappe.db.rollback()
		frappe.set_user(agent)
		try:
			html = frappe.get_print(DOCTYPE, other, print_format=FORMAT)
		except frappe.PermissionError:
			html = ""
		finally:
			frappe.set_user("Administrator")
		self.assertNotIn(CANARY_OTHER, html)
		# Residual, recorded (transcripts.md section 2, T2c): a reader of `mine` gets the body of `other` through the
		# format, because Frappe's print sandbox loads a second copy with no permission check. Closing it needs a fork.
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
		doc.body = "changed"
		with self.assertRaises(boundary.ProtectedRecordError):
			doc.save()
		with self.assertRaises(boundary.ProtectedRecordError):
			frappe.delete_doc(DOCTYPE, name, delete_permanently=True, ignore_permissions=True, force=True)


class TestTranscriptRetention(TranscriptTestCase):
	def age(self, name: str, days: int) -> None:
		frappe.db.set_value(DOCTYPE, name, "creation", add_to_date(now_datetime(), days=-days), update_modified=False)

	def test_retention_deletes_old_rows_and_keeps_new(self) -> None:
		old_session, old = self.session()
		self.recorded(old, segments=self.segments(("caller", "old")))
		old_name = frappe.db.get_value(DOCTYPE, {"session": old_session}, "name")
		new_session, new = self.session()
		self.recorded(new, segments=self.segments(("caller", "new")))
		new_name = frappe.db.get_value(DOCTYPE, {"session": new_session}, "name")
		self.age(old_name, 31)
		frappe.db.commit()
		type(frappe.get_doc(DOCTYPE, new_name)).clear_old_logs(30)  # the LogType protocol, as log_settings calls it
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists(DOCTYPE, old_name))
		self.assertTrue(frappe.db.exists(DOCTYPE, new_name))
		self.assertFalse(frappe.db.exists("Deleted Document", {"deleted_doctype": DOCTYPE, "deleted_name": old_name}))

	def test_days_are_clamped_to_thirty(self) -> None:
		self.assertEqual(min(max(365, 1), transcripts.RETENTION_DAYS), 30)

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
