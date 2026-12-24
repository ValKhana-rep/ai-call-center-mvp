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
with a committed save. Each ticket cleared gets one count-only ``AI Action Log`` row, in the same commit as the erasure.

Access Log (L-68): Frappe keeps the filter of an export there, past the retention above. :func:`mask_access_log`
replaces a filter that names the name or number field before the row is inserted; patch
``mask_callback_access_log_filters`` does the same for older rows.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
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
# Agent and Agent Manager; the coordinator-approved deviation from level 9 is recorded in docs/receptionist/contracts.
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
FILTER_MARKER = "[removed: a filter on the callback name or number]"  # names neither field
_NUMBER_SEPARATORS = re.compile(r"[ \-()]")
_NUMBER = re.compile(rf"\+?[0-9]{{{NUMBER_DIGITS[0]},{NUMBER_DIGITS[1]}}}")


# --- shape (the values are refused by code only: a message never repeats the value) ----------------

# Curly and modifier apostrophes are the same character to a person typing a name on a phone.
_APOSTROPHES = str.maketrans({"\u2019": "'", "\u2018": "'", "\u02bc": "'"})
# A dot followed by a common domain ending reads as a web or e-mail address ("ayla.com", "x.net").
_DOMAIN_ENDING = re.compile(r"\.(com|net|org|io|co|uk|info|biz)\b", re.IGNORECASE)


def clean_name(value: str) -> str | None:
	"""The normalised name, or ``None`` when it is not a name: 1-80 characters of letters and combining marks,
	spaces, straight apostrophes (curly ones are folded to straight), full stops and hyphens; at least one letter;
	no ``@``, no ``://``, no ``www.`` and no dot followed by a common domain ending. A dot inside a name is fine
	(``J.Smith``, ``St.John``)."""
	name = re.sub(r" +", " ", value.strip()).translate(_APOSTROPHES)
	if not 1 <= len(name) <= NAME_MAX:
		return None
	if not any(unicodedata.category(char).startswith("L") for char in name):
		return None
	for char in name:
		if char in NAME_PUNCTUATION:
			continue
		if not unicodedata.category(char).startswith(("L", "M")):
			return None
	lowered = name.lower()
	if "@" in name or "://" in lowered or "www." in lowered or _DOMAIN_ENDING.search(name):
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


# --- Access Log (L-68) ---------------------------------------------------------------------------------


def mask_access_log(doc: Any, method: str | None = None) -> None:
	"""``Access Log`` ``before_insert``: replace the WHOLE ``filters`` text by :data:`FILTER_MARKER` when it names
	``acc_callback_name`` or ``acc_callback_number``. ``filters`` may be text, a dict, a list or ``None``.

	Never raises: the deferred insert swallows errors, so a raise would drop the audit row. When the check fails,
	the text is replaced, not kept, and nothing that could hold it is logged."""
	try:
		text = str(doc.filters).casefold()  # the database compares column names without case
		named = NAME_FIELD in text or NUMBER_FIELD in text
	except Exception:
		named = True
	if named:
		doc.filters = FILTER_MARKER


# --- retention -----------------------------------------------------------------------------------------


_EXPIRED = f"""t.`{SAVED_AT_FIELD}` IS NOT NULL AND (
	t.`{SAVED_AT_FIELD}` <= %(saved_cutoff)s
	OR (
		t.status IN (SELECT s.name FROM `tabHD Ticket Status` s WHERE s.category = %(resolved)s)
		AND COALESCE(t.resolution_date, t.modified) <= %(resolved_cutoff)s
	)
)"""


def _expired_names(now: Any, name: str | None = None, lock: bool = False) -> list[str]:
	"""Tickets past their limit at ``now``. With ``name`` and ``lock``: the same condition as a LOCKING read with
	``NOWAIT`` on that one row, so the check and the lock see the same, current row (a ticket reopened after the
	listing is not returned, and a locked one raises instead of waiting)."""
	params: dict[str, Any] = {
		"saved_cutoff": add_days(now, -RETENTION_SAVED_DAYS),
		"resolved_cutoff": add_days(now, -RETENTION_RESOLVED_DAYS),
		"resolved": RESOLVED_CATEGORY,
	}
	only = ""
	if name is not None:
		params["name"] = name
		only = " AND t.name = %(name)s"
	suffix = " FOR UPDATE NOWAIT" if lock else ""
	rows = frappe.db.sql(
		f"SELECT t.name FROM `tab{TICKET}` t WHERE {_EXPIRED}{only} ORDER BY t.name{suffix}",
		params,
	)
	return [str(row[0]) for row in rows]


def _purge_logger() -> Any:
	"""``frappe.logger`` defaults to ERROR, which would drop the WARNING lines of this job (as boundary does)."""
	logger = frappe.logger("ai_call_center.callback_details", allow_site=True)
	if not logger.isEnabledFor(logging.WARNING):
		logger.setLevel(logging.WARNING)
	return logger


class PurgeFailed(Exception):
	"""Raised when tickets were due, none was erased, and at least one failed for a reason other than a lock. The
	message carries counts and an exception class name only, and the raise sets no cause (``from None``), so no
	chained exception text reaches the stored traceback."""


def _lock_refused(exc: BaseException) -> bool:
	"""A row lock that could not be taken at once. MariaDB answers NOWAIT with error 1205 (lock wait
	timeout), which Frappe raises as QueryTimeoutError. The 3572 check (MySQL's NOWAIT code) is an extra."""
	return isinstance(exc, frappe.QueryTimeoutError) or (bool(exc.args) and exc.args[0] == 3572)


def purge() -> int:
	"""Daily job (hooks.py ``scheduler_events``): empty the three fields of every ticket past its limit.

	Follows ``management.sweep_proposals``: a fresh transaction per ticket, the expiry re-checked under the
	ticket's row lock (``NOWAIT``). For each ticket cleared, the erasure and its audit row are written in ONE
	transaction and committed together. The audit row is count-only: details ``{"tickets_cleared": 1}``, no
	ticket name, no value. A plain field update (``update_modified=False``): no ``doc.save``, so no Version
	row and no notification.

	Outcomes per due ticket: erased; no longer due (kept); locked, which covers a lock that could not be taken
	at once and a deadlock or "record has changed" (MariaDB 1213 or 1020, ``QueryDeadlockError``): that
	ticket's transaction is rolled back, a WARNING line is written, the run goes on with the next ticket, and
	the next run catches it; any other failure (rolled back alone, counted). When any other failure happened,
	one ERROR line is written with counts and the exception class name only, and if nothing was erased the job
	raises :class:`PurgeFailed`, so the scheduler marks it Failed. When tickets were due, none was erased and
	only locks or deadlocks happened, one ERROR line with counts only is written and nothing is raised.
	Returns the number of tickets erased."""
	now = now_datetime()
	due = _expired_names(now)
	cleared = failed = locked = 0
	failure = ""
	for name in due:
		frappe.db.rollback()  # fresh snapshot per ticket
		try:
			if not _expired_names(now, name=name, lock=True):
				frappe.db.rollback()  # reopened, or changed, since the listing: kept
				continue
			frappe.db.set_value(TICKET, name, {field: None for field in FIELDS}, update_modified=False)
			boundary.log_action(
				action=PURGE_ACTION,
				result_code="ok",
				outcome="success",
				reason=PURGE_REASON,
				details={"tickets_cleared": 1},
			)
			frappe.db.commit()
		except Exception as exc:
			frappe.db.rollback()  # this ticket's erasure and its audit row are undone together
			if isinstance(exc, frappe.QueryDeadlockError) or _lock_refused(exc):
				locked += 1
				_purge_logger().warning(
					{"event": "callback_details_purge_locked", "error": type(exc).__name__}
				)
				continue
			failed += 1
			failure = type(exc).__name__
			continue
		cleared += 1
	if failed:
		_purge_logger().error(
			{
				"event": "callback_details_purge_failed",
				"due": len(due),
				"cleared": cleared,
				"failed": failed,
				"error": failure,
			}
		)
		if not cleared:
			raise PurgeFailed(
				f"callback details purge: {failed} of {len(due)} due ticket(s) failed ({failure})"
			) from None
	elif locked and not cleared:
		# every due ticket that was tried is blocked: not a failed job, but it must not pass in silence
		_purge_logger().error(
			{"event": "callback_details_purge_blocked", "due": len(due), "cleared": 0, "locked": locked}
		)
	return cleared
