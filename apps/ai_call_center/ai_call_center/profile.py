"""Verified customer profile: read and self-update of the verified Contact (SEC-02f; docs/12 §1.9).

* Every call re-checks, at call time and under the session row lock, that the bound ``AI Session`` is
  still active (same credential, same principal, neither ended nor expired) AND that its verification
  is current (:func:`ai_call_center.verification.verification_is_current`: state ``verified``, within
  the absolute and idle windows). ``sessions.validate_session(require_verified=True)`` is deliberately
  NOT used: it checks only the session state, not the verification lifetime (S11).
* The customer identity is only the session's ``verified_contact`` / ``verified_customer``; no request
  field names a Contact. An unverified, expired or invalidated verification and a verified Contact that
  no longer exists are refused identically (403 ``policy_refused``, ``verification_required``).
* ``update_profile_field`` writes ONLY through the trusted profile path of SEC-02c
  (:func:`ai_call_center.contact_guard.mark_profile_update`, inside :func:`boundary.trusted_write`), which
  lets the save change nothing but ``first_name`` (display name; ``full_name`` follows),
  ``contact_preference`` and the OC-3 reference ``ai_operation``. Optimistic concurrency (OC-3, docs/12
  §2): ``expected_version`` is the Contact's ``modified`` as returned by :func:`version_of`; the Contact row
  is locked before it is compared, so a change by anyone (including native staff edits) between the read
  and the update is a 409 ``version_conflict`` with no write.
* Verification follows the Contact (docs/12 §1 "Verification expires ... on account change"; left to
  SEC-02f by SEC-02e): a change to an identifying field of the verified Contact - e-mail addresses, phone
  numbers, ``Customer`` links (the fields verification matches on and binds) - ends every current
  verification bound to it (:func:`on_contact_update`, :func:`on_contact_child_change`,
  :func:`after_contact_rename`). Display-name and preference changes do not.
* OC-3: each committed update records its ``AI Operation`` name on the Contact (``ai_operation``) and in
  the Contact's ``Version`` row (``track_changes``, SEC-02c). :func:`verify_update` proves an update from
  that evidence; :func:`reconcile_updates` resolves ``pending``/``unknown`` operations with it (never a
  blind repeat).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import frappe
from frappe.utils import get_datetime

from ai_call_center import boundary, contact_guard, journal, sessions, verification
from ai_call_center.boundary import (
	AIRequest,
	Conflict,
	InProgress,
	InternalError,
	PolicyRefused,
	trusted_write,
)

CONTACT = contact_guard.CONTACT
UPDATE_KIND = "customer.update_profile"
UPDATE_EVENTS: tuple[str, ...] = ("customer.updated",)  # OC-13: exactly one per committed update
# Request field enum -> Contact field (the only two AI-writable fields, docs/12 §1 / §2).
FIELDS = {"display_name": "first_name", "contact_preference": "contact_preference"}
PREFERENCES = ("Phone", "Email")  # Contact.contact_preference options (seed 08_contact_protection.json)
HISTORY_LIMIT = 20
# Contact fields whose change ends a verification bound to the Contact (a subset of S5: names excluded,
# they identify nobody and the display name is customer-writable).
IDENTIFYING_FIELDS = frozenset({"email_id", "phone", "mobile_no", "email_ids", "phone_nos", "links"})
INVALIDATE_ACTION = "verification.invalidate"


class VersionConflict(Conflict):
	"""``expected_version`` is not the Contact's current version (docs/12 §2.1: 409 ``version_conflict``)."""

	code = "version_conflict"


# --- versions -------------------------------------------------------------------------------------


def version_of(modified: Any) -> str:
	"""The opaque version of a document: its ``modified`` timestamp with microseconds (Frappe stores
	``datetime(6)``), so two saves within one second still differ."""
	return get_datetime(modified).isoformat(timespec="microseconds")


# --- the verified session ---------------------------------------------------------------------------

_SESSION_COLUMNS = """name, owner, service_user, state, token_hash, verified_contact, verified_customer,
	verified_at, verification_expires_at, started_at, last_activity_at, expires_at, ended_at"""


def lock_verified(req: AIRequest | None, *, lock_contact: bool) -> tuple[Any, Any]:
	"""(session row, Contact row) of the request's verified session, re-checked under row locks.

	Starts a fresh transaction (the binding's activity touch is redone below) whose first statements
	are locking reads - the session row, then (``lock_contact``) the verified Contact row - so later
	consistent reads see both rows' latest committed state under MariaDB ``innodb_snapshot_isolation``
	ON and OFF, a concurrent verification change on this session serializes with this request, and a
	Contact changed between a profile read and this update is detected by its version. The row's
	``last_activity_at`` is the value BEFORE this request (the touch was rolled back), which the
	verification idle window must be measured from."""
	if req is None or not req.session_id or req.session_recheck is None:
		raise InternalError("session_not_bound")  # unreachable: session=REQUIRED binds or refuses
	frappe.db.rollback()
	contact_rows: list[Any] = []
	try:
		rows = frappe.db.sql(
			f"SELECT {_SESSION_COLUMNS} FROM `tabAI Session` WHERE name = %s FOR UPDATE",
			(req.session_id,),
			as_dict=True,
		)
		if rows and rows[0].verified_contact:
			lock = " FOR UPDATE" if lock_contact else ""
			contact_rows = frappe.db.sql(
				f"SELECT name, modified FROM `tabContact` WHERE name = %s{lock}",
				(rows[0].verified_contact,),
				as_dict=True,
			)
	except frappe.QueryTimeoutError, frappe.QueryDeadlockError:
		# A concurrent identifying staff edit of the same Contact locks the Contact row, then (its
		# invalidation hook) the session row - the opposite order. InnoDB resolves the cycle at once;
		# answered like the journal's lock waits: 409 operation_in_progress (retryable).
		raise InProgress("profile_lock_timeout") from None
	# Still the same principal, the credential the request presented, neither ended nor expired
	# (401 otherwise, exactly as the binding answers).
	req.session_recheck()
	if not rows or not verification.verification_is_current(rows[0]) or not contact_rows:
		raise PolicyRefused("verification_required")
	now = sessions.utcnow()  # AI Session timestamps are naive UTC (docs/12 §1.5)
	frappe.db.set_value(
		sessions.SESSION_DOCTYPE, rows[0].name, "last_activity_at", now, update_modified=False
	)
	frappe.local.flags.commit = True  # the activity touch persists for GET too (as in the binding)
	return rows[0], contact_rows[0]


def verification_check(contact: str) -> Callable[[Any], None]:
	"""Row check for ``AIRequest.session_checks``: the locked, PRE-touch session row is still verified,
	current (absolute and idle windows measured from the activity BEFORE this request) and bound to
	``contact``. Registered by the method, run by :func:`sessions.session_recheck` on a journal replay
	after the session's own checks (401 first) and before the activity touch persists."""

	def check(row: Any) -> None:
		if row.get("verified_contact") != contact or not verification.verification_is_current(row):
			raise PolicyRefused("verification_required")

	return check


def contact_recheck(contact: str) -> Callable[[], None]:
	"""Journal replay re-check: the verified Contact still exists (fresh locking read)."""

	def recheck() -> None:
		if not frappe.db.sql("SELECT 1 FROM `tabContact` WHERE name = %s LOCK IN SHARE MODE", (contact,)):
			raise PolicyRefused("verification_required")

	return recheck


# --- read -----------------------------------------------------------------------------------------


def history_refs(contact: str, customer: str | None) -> dict[str, list[str]]:
	"""Names only: Helpdesk tickets of the Contact and ERPNext Appointments of its Customer."""
	tickets = frappe.get_all(
		"HD Ticket",
		filters={"contact": contact},
		pluck="name",
		order_by="creation desc",
		limit=HISTORY_LIMIT,
	)
	appointments: list[Any] = []
	if customer:
		appointments = frappe.get_all(
			"Appointment",
			filters={"appointment_with": "Customer", "party": customer},
			pluck="name",
			order_by="creation desc",
			limit=HISTORY_LIMIT,
		)
	return {"tickets": [str(t) for t in tickets], "appointments": [str(a) for a in appointments]}


def profile_of(session: Any) -> dict[str, Any]:
	"""The verified Contact's own allow-listed fields - nothing else, never another Contact's data."""
	contact = frappe.db.get_value(
		CONTACT,
		session.verified_contact,
		["name", "first_name", "contact_preference", "modified"],
		as_dict=True,
	)
	if not contact:
		raise PolicyRefused("verification_required")  # identical to an unverified session
	customer = session.verified_customer or None
	return {
		"contact_id": contact.name,
		"customer_id": customer,
		"display_name": contact.first_name or "",
		"contact_preference": contact.contact_preference or "",
		"history": history_refs(contact.name, customer),
		"version": version_of(contact.modified),
	}


# --- update ---------------------------------------------------------------------------------------


def clean_value(field: str, value: str) -> str:
	"""Per-field validation of ``value`` (already stripped, 1-140 characters, by the boundary)."""
	if field == "contact_preference":
		if value not in PREFERENCES:
			raise boundary.InvalidRequest("field_choice")
	elif not value.isprintable():
		raise boundary.InvalidRequest("field_value")
	return value


def apply_update(contact: str, field: str, value: str, *, operation: str, correlation_id: str) -> Any:
	"""Write one allow-listed field through the trusted profile path of SEC-02c and record the OC-3
	reference. The Contact row is already locked by the caller."""
	doc = frappe.get_doc(CONTACT, contact)
	contact_guard.mark_profile_update(doc, correlation_id)  # only PROFILE_FIELDS may change (SEC-02c)
	doc.set(FIELDS[field], value)
	doc.ai_operation = operation
	with trusted_write():
		# ignore_permissions: the AI principal holds no native Contact write; the profile flag (not
		# the permission bypass) decides what may change. ignore_version=False: always a Version row
		# (actor, before/after, correlation id), also under Frappe's test default (frappe.in_test).
		doc.save(ignore_permissions=True, ignore_version=False)
	return doc


def update_result(doc: Any, field: str) -> dict[str, Any]:
	return {
		"contact_id": doc.name,
		"field": field,
		"updated_value": doc.get(FIELDS[field]) or "",
		"version": version_of(doc.modified),
	}


# --- OC-3: evidence and reconciliation ----------------------------------------------------------


def _version_rows(contact: str, operation: str) -> list[Any]:
	"""Version rows of ``contact`` whose diff set ``ai_operation`` to ``operation``."""
	rows = frappe.get_all(
		"Version",
		filters={"ref_doctype": CONTACT, "docname": contact, "data": ["like", f"%{operation}%"]},
		fields=["name", "data"],
		order_by="creation asc",
	)
	found = []
	for row in rows:
		changed = (json.loads(row.data or "{}") or {}).get("changed") or []
		if any(c and c[0] == "ai_operation" and c[-1] == operation for c in changed):
			found.append(row)
	return found


def verify_update(external_ref: str) -> tuple[str, journal.DomainResult] | None:
	"""``journal.reconcile`` verify for :data:`UPDATE_KIND` (read-only). Proven committed when the target
	Contact carries the operation's reference (``ai_operation``) or a ``Version`` row of it records that
	reference; otherwise ``None`` (inconclusive -> ``unknown``, never a blind repeat)."""
	op = frappe.db.get_value(
		"AI Operation", {"external_ref": external_ref}, ["name", "target_name"], as_dict=True
	)
	if not op or not op.target_name:
		return None
	contact = frappe.db.get_value(CONTACT, op.target_name, ["name", "ai_operation", "modified"], as_dict=True)
	versions = _version_rows(op.target_name, op.name)
	if not versions and not (contact and contact.ai_operation == op.name):
		return None
	data: dict[str, Any] = {
		"contact_id": op.target_name,
		"field": None,
		"updated_value": None,
		"version": None,
	}
	for row in versions[-1:]:
		for change in json.loads(row.data).get("changed") or []:
			for field, contact_field in FIELDS.items():
				if change and change[0] == contact_field:
					data["field"], data["updated_value"] = field, change[-1]
	if contact and contact.ai_operation == op.name:
		data["version"] = version_of(contact.modified)  # else superseded later: re-read the profile
	return "committed", journal.DomainResult(
		data=data,
		target_doctype=CONTACT,
		target_name=op.target_name,
		allowed_diff={"field": data["field"], "reconciled": True},
	)


def reconcile_updates() -> list[str]:
	"""Resolve every pending/unknown profile-update operation from the Contact evidence (OC-3).

	Profile updates are local single-transaction writes (claim, Contact save and finalization commit
	together), so a request never leaves one pending; this resolves operations left ``pending`` by an
	interrupted outside-transaction path (``journal.claim_external``) - proven -> committed with its one
	``customer.updated`` row, otherwise ``unknown``."""
	return journal.reconcile(UPDATE_KIND, verify_update, events=UPDATE_EVENTS)


# --- verification follows the Contact (doc_events) -------------------------------------------------


def invalidate_verifications(contact: str | None, *, reason: str) -> list[str]:
	"""End every current verification bound to ``contact`` (its ``verification_expires_at`` becomes
	now; the session itself stays usable anonymously). One success audit row per session; runs in
	the caller's transaction, so a refused or failed Contact write invalidates nothing."""
	if not contact:
		return []
	now = sessions.utcnow()  # AI Session timestamps are naive UTC (docs/12 §1.5)
	names = frappe.db.sql_list(
		"""SELECT name FROM `tabAI Session` WHERE verified_contact = %s AND state = 'verified'
		AND verification_expires_at > %s FOR UPDATE""",
		(contact, now),
	)
	if not names:
		return []
	frappe.db.sql(
		"UPDATE `tabAI Session` SET verification_expires_at = %s WHERE name IN %s",
		(now, tuple(names)),
	)
	for name in names:
		boundary.log_action(
			action=INVALIDATE_ACTION,
			result_code="ok",
			outcome="success",
			reason=reason,
			target_doctype=sessions.SESSION_DOCTYPE,
			target_name=name,
			details={"contact": contact},
		)
	return names


ENDED_FLAG = "ai_verifications_ended"


def _end_for_identifying_change(doc: Any) -> None:
	before = doc.get_doc_before_save()
	if before is None or doc.flags.get(ENDED_FLAG) is before:
		return  # an insert (no session can be bound to a new Contact), or already done for this save
	if contact_guard.sensitive_changes(doc, before) & IDENTIFYING_FIELDS:
		doc.flags[ENDED_FLAG] = before  # each save loads a fresh before-image, so a stale marker never matches
		invalidate_verifications(doc.name, reason="contact_identifying_change")


def on_contact_before_save(doc: Any, method: str | None = None) -> None:
	"""``Contact`` before_save (after ``validate``, so the guard has already refused unauthorized callers):
	end verification BEFORE the writes, in the same transaction. ``frappe.client.bulk_update`` swallows a
	database error raised mid-save without a rollback and the request then commits, so the partial writes
	stand while ``on_update`` never runs; invalidating here keeps verification from surviving them. Lock
	order is unchanged: the Contact row is already locked by the before-image load (``for_update``), then
	the session rows."""
	if doc.doctype == CONTACT:
		_end_for_identifying_change(doc)


def on_contact_update(doc: Any, method: str | None = None) -> None:
	"""``Contact`` on_update: the same invalidation as :func:`on_contact_before_save`, idempotent (flag),
	kept for saves that skip validation (``ignore_validate`` also skips ``before_save``)."""
	if doc.doctype == CONTACT:
		_end_for_identifying_change(doc)


def fail_pending_challenges(contact: str | None) -> None:
	"""Mark the pending challenges whose Contact name snapshot is ``contact`` ``failed`` (the snapshot is
	a Data field: a deleted, renamed or merged Contact's name may later belong to another Contact)."""
	if contact:
		frappe.db.sql(
			f"UPDATE `tab{verification.CHALLENGE_DOCTYPE}` SET outcome = 'failed' "
			"WHERE contact = %s AND outcome = 'pending'",
			(contact,),
		)


def on_contact_trash(doc: Any, method: str | None = None) -> None:
	"""``Contact`` on_trash: a Contact deleted (and possibly re-created under the same name) is not the
	person a challenge or a verified session was bound to: end every verification bound to its name and
	fail its pending challenges. Runs in the delete's transaction, so a failed delete changes nothing."""
	if doc.doctype != CONTACT:
		return
	invalidate_verifications(doc.name, reason="contact_deleted")
	fail_pending_challenges(doc.name)


def on_contact_child_change(doc: Any, method: str | None = None) -> None:
	"""``Contact Email`` / ``Contact Phone`` / ``Dynamic Link`` on_update and on_trash of a row written
	directly (REST on the child DocType; a parent save runs no child hooks): conservatively, any such
	write - for ``Dynamic Link`` only a Customer link - ends verification of the parent Contact, and,
	when the row moved (``parent`` / ``parenttype`` changed), of the Contact it left as well."""
	if doc.doctype not in contact_guard.CHILD_TABLES:
		return
	before = doc.get_doc_before_save() if method != "on_trash" else None
	if doc.doctype == "Dynamic Link":
		previous = before.get("link_doctype") if before is not None else None
		if contact_guard.CUSTOMER not in (doc.get("link_doctype"), previous):
			return
	parents = {
		source.get("parent")
		for source in (doc, before)
		if source is not None and source.get("parenttype") == CONTACT and source.get("parent")
	}
	for parent in sorted(parents):
		invalidate_verifications(parent, reason="contact_identifying_change")


def after_contact_rename(doc: Any, method: str | None = None, *args: Any, **kwargs: Any) -> None:
	"""``Contact`` after_rename (Frappe passes ``old, new, merge``): the verified name snapshot no
	longer exists; end verification bound to it and fail its pending challenges (including those of the
	renamed Contact itself: the challenge keeps the old name) so a later Contact under that name is never
	used."""
	if doc.doctype != CONTACT:
		return
	old = args[0] if args else kwargs.get("old")
	invalidate_verifications(old, reason="contact_renamed")
	fail_pending_challenges(old)
