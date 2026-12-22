"""S1-4c G1 (PR G, owner decision 2026-12-22): the caller's name and callback number, unverified caller.

The AI may take both for a requested callback only (``api.ticket.set_callback_details``, runtime role
``AI Trusted Runtime``). The values are saved in three ``HD Ticket`` fields (``ticket_setup``:
``acc_callback_name``, ``acc_callback_number``, ``acc_callback_details_at``; permission level 8) by a direct
field write under the ticket row lock, so no ``doc.save`` runs: no Version row, no assignment, mail or ping,
and no Contact, Customer or Lead lookup.

Raw values exist ONLY in those three fields. The journal payload and its fingerprint carry :func:`digest`
(a peppered HMAC with the existing ``AI Settings.pepper_secret``, never a new secret). Results, diffs, audit
rows and error codes carry booleans, codes or counts.

Retention (:func:`purge`, daily scheduler job): the fields are emptied 30 days after saving, or 7 days after
the ticket is resolved, whichever is first. "Resolved" means the ticket's ``status`` belongs to an
``HD Ticket Status`` of category ``Resolved`` (Helpdesk's category for Resolved and Closed, the same rule as
``api.ticket.CLOSED_CATEGORY``). Its time is ``resolution_date`` (Helpdesk's field), or ``modified`` when
that is empty. The job selects by these conditions, not by the day it runs, so a missed run is caught by
the next one. A reopened ticket does not get its values back: ``set_callback_details`` refuses a ticket
with a committed save. One count-only ``AI Action Log`` row is written per run that clears a ticket.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import unicodedata
from typing import Any

import frappe
from frappe.utils import add_days, now_datetime

from ai_call_center import boundary, sessions
from ai_call_center.boundary import Field, InvalidRequest

TICKET = "HD Ticket"
NAME_FIELD = "acc_callback_name"
NUMBER_FIELD = "acc_callback_number"
SAVED_AT_FIELD = "acc_callback_details_at"
FIELDS = (NAME_FIELD, NUMBER_FIELD, SAVED_AT_FIELD)
# Permission level of the three fields (HD Ticket). Level 8 is read and written natively only by System Manager,
# Agent and Agent Manager; the owner-approved deviation from level 9 is recorded in docs/receptionist/contracts.
LEVEL = 8
KIND = "ticket.set_callback_details"
PURGE_ACTION = "ticket.callback_details_purge"
PURGE_REASON = "retention"
RETENTION_SAVED_DAYS = 30
RETENTION_RESOLVED_DAYS = 7
RESOLVED_CATEGORY = "Resolved"  # HD Ticket Status.category of Resolved and Closed (Helpdesk)
NAME_MAX = 80
NUMBER_DIGITS = (7, 15)
NAME_PUNCTUATION = frozenset({"'", ".", "-", " "})
_NUMBER_SEPARATORS = re.compile(r"[ \-()]")
_NUMBER = re.compile(rf"\+?[0-9]{{{NUMBER_DIGITS[0]},{NUMBER_DIGITS[1]}}}")
# Web or e-mail shaped text is not a name: a dot between two letters reads as a domain.
_DOMAIN_LIKE = re.compile(r"[A-Za-z]\.[A-Za-z]{2,}")


# --- shape (the values are refused by code only: a message never repeats the value) ----------------


def clean_name(value: str) -> str | None:
	"""The normalised name, or ``None`` when it is not a name: 1-80 characters of letters and combining marks,
	spaces, apostrophes, full stops and hyphens; no digits, ``@`` or web address."""
	name = re.sub(r" +", " ", value.strip())
	if not 1 <= len(name) <= NAME_MAX:
		return None
	for char in name:
		if char in NAME_PUNCTUATION:
			continue
		if not unicodedata.category(char).startswith(("L", "M")):
			return None
	lowered = name.lower()
	if "@" in name or "://" in lowered or "www." in lowered or _DOMAIN_LIKE.search(name):
		return None
	return name


def clean_number(value: str) -> str | None:
	"""The normalised number: an optional leading ``+`` and 7-15 digits; spaces, hyphens and brackets are
	dropped first. ``None`` when it does not have that shape."""
	number = _NUMBER_SEPARATORS.sub("", value.strip())
	return number if _NUMBER.fullmatch(number) else None


def name_field() -> Field:
	def parse(value: Any) -> str:
		if not isinstance(value, str):
			raise InvalidRequest("field_type")
		cleaned = clean_name(value)
		if cleaned is None:
			raise InvalidRequest("name_invalid")
		return cleaned

	return Field(parse, required=True)


def number_field() -> Field:
	def parse(value: Any) -> str:
		if not isinstance(value, str):
			raise InvalidRequest("field_type")
		cleaned = clean_number(value)
		if cleaned is None:
			raise InvalidRequest("number_invalid")
		return cleaned

	return Field(parse, required=True)


# --- digests (the only form of the values that a journal row may carry) --------------------------------


def digest(field: str, value: str) -> str:
	"""Peppered HMAC-SHA256 of one normalised value, domain-separated by field name (the existing pepper)."""
	message = f"ai-callback-detail:v1:{field}:{value}".encode()
	return hmac.new(sessions._pepper(), message, hashlib.sha256).hexdigest()


# --- retention -----------------------------------------------------------------------------------------


def _expired_names(now: Any) -> list[str]:
	saved_cutoff = add_days(now, -RETENTION_SAVED_DAYS)
	resolved_cutoff = add_days(now, -RETENTION_RESOLVED_DAYS)
	rows = frappe.db.sql(
		f"""SELECT t.name FROM `tab{TICKET}` t
		WHERE t.`{SAVED_AT_FIELD}` IS NOT NULL AND (
			t.`{SAVED_AT_FIELD}` <= %(saved_cutoff)s
			OR (
				t.status IN (SELECT s.name FROM `tabHD Ticket Status` s WHERE s.category = %(resolved)s)
				AND COALESCE(t.resolution_date, t.modified) <= %(resolved_cutoff)s
			)
		)
		ORDER BY t.name""",
		{"saved_cutoff": saved_cutoff, "resolved_cutoff": resolved_cutoff, "resolved": RESOLVED_CATEGORY},
	)
	return [str(row[0]) for row in rows]


def purge() -> int:
	"""Daily job (hooks.py ``scheduler_events``): empty the three fields of every ticket past its limit.

	A plain field update (``update_modified=False``): no ``doc.save``, so no Version row and no notification.
	Returns the number of tickets cleared; the audit row holds that count and nothing else."""
	now = now_datetime()
	names = _expired_names(now)
	for name in names:
		frappe.db.set_value(
			TICKET,
			name,
			{field: None for field in FIELDS},
			update_modified=False,
		)
	if names:
		boundary.log_action(
			action=PURGE_ACTION,
			result_code="ok",
			outcome="success",
			reason=PURGE_REASON,
			details={"tickets_cleared": len(names)},
		)
	return len(names)
