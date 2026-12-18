"""Protected AI Call Transcript (S1-8, owner ruling T2; PACKET section 2).

Written only by ``ai_call_center.api.transcripts.store_transcript`` inside ``boundary.trusted_write()``. Reads
happen only through the form (``transcript_has_permission`` in ``api/transcripts``); the list, report, export,
print, share, assignment and automation paths are refused here or by the hooks in ``hooks.py``.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe import _
from frappe.utils import add_days, cint, now_datetime

from ai_call_center.boundary import ProtectedDocument, guard_protected_write, log_action, trusted_write
from ai_call_center.transcripts import DOCTYPE, RETENTION_CHUNK, RETENTION_DAYS


class AICallTranscript(ProtectedDocument):
	def before_validate(self) -> None:
		guard_protected_write(self, "insert" if self.is_new() else "update")

	def on_trash(self) -> None:
		guard_protected_write(self, "delete")

	def before_rename(self, old_name: str, new_name: str, merge: bool = False) -> None:
		guard_protected_write(self, "rename")
		frappe.throw(_("AI Call Transcript cannot be renamed."))

	def validate_share(self, docshare) -> None:
		# Delegates to the base refusal so every refused share is recorded for the durable audit (P9).
		super().validate_share(docshare)

	def before_print(self, *args: Any, **kwargs: Any) -> None:  # noqa: ARG002 - Frappe calls this for every print
		"""Empties both body fields (chat_context and segments) on the in-memory document only.
		No print path renders the transcript text: the default format is metadata-only, and a
		custom format never sees the body of this document."""
		self.chat_context = ""
		self.segments = ""

	@staticmethod
	def clear_old_logs(days: int = RETENTION_DAYS) -> None:
		"""LogType protocol (log_settings.py). Deletes rows older than ``days`` (never longer than 30) with
		``frappe.db.delete``, so no Deleted Document row keeps the JSON. Never raises: a failure is rolled back
		and logged without the transcript text."""
		try:
			keep_days = min(max(cint(days) or RETENTION_DAYS, 1), RETENTION_DAYS)
			cutoff = add_days(now_datetime(), -keep_days)
			deleted = 0
			while True:
				names = frappe.get_all(
					DOCTYPE,
					filters={"creation": ["<", cutoff]},
					pluck="name",
					limit=RETENTION_CHUNK,
				)
				if not names:
					break
				frappe.db.delete("DocShare", {"share_doctype": DOCTYPE, "share_name": ["in", names]})
				frappe.db.delete("Comment", {"reference_doctype": DOCTYPE, "reference_name": ["in", names]})
				frappe.db.delete(DOCTYPE, {"name": ["in", names]})
				deleted += len(names)
			frappe.db.delete("Deleted Document", {"deleted_doctype": DOCTYPE})
			frappe.db.delete("Version", {"ref_doctype": DOCTYPE})
			with trusted_write():
				log_action(
					action="transcripts.retention",
					result_code="ok",
					outcome="success",
					details={"deleted": deleted, "retention_days": keep_days},
				)
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title="AI Call Transcript retention failed")

