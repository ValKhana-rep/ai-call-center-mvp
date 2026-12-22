"""Synthetic customer verification (SEC-02e; docs/12 §1 "Synthetic verification", §1.8 "SEC-02e").

* ``verify_customer`` (conversational AI principal, bound ``AI Session``) issues a challenge for a contact
  reference (email or phone). The response is the same for an existing and a non-existing contact; the
  same work is done for both (one challenge row, one simulated delivery write).
* The SERVER generates the one-time code (6 digits; for a reference that matches no Contact an
  undeliverable 256-bit value instead, so no guess can ever match). ``AI Verification Challenge`` keeps
  only ``code_hash`` (HMAC-SHA256 keyed with ``AI Settings.pepper_secret`` over ``code_salt`` + code) and
  ``code_salt``; the contact reference is kept only as ``contact_ref_hash`` (peppered HMAC of the
  normalized reference). The code is never stored in the database, never returned to the conversational
  principal and never written to an audit row, Error Log, Version or log line.
* Delivery is SIMULATED (no SMS/email/WhatsApp in the pilot): after the challenge commits, the code is
  put into a Redis "outbox" entry (expires with the challenge) that only the trusted-runtime principal
  that owns the session can read, once (:func:`read_delivered_code`), acting as the customer's device,
  or that a human test-inbox user can read, once (:func:`take_inbox_messages`). Both pop the same entry in
  one transaction, so a code goes to whichever reads first and never to both.
* ``complete_verification`` (trusted runtime only) compares the code in constant time, enforces the
  failure budget per challenge, per session and per target contact (across challenges and sessions), and
  on success binds the verified Contact (and its Customer) to the session and rotates the session
  credential in the same transaction (S3).

Locking (MariaDB ``innodb_snapshot_isolation`` ON and OFF): a completion starts a fresh transaction whose
first statements are locking reads - the session row, then every challenge row of the target contact -
so concurrent completions for one contact (any session) and for one session serialize, and every later
consistent read happens after the locks were taken.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import frappe
from frappe.model.document import Document
from frappe.utils import cint, get_datetime, now_datetime

from ai_call_center import boundary, sessions
from ai_call_center.boundary import (
	NotFound,
	PolicyRefused,
	SessionExpired,
	Unauthenticated,
	trusted_write,
)

CHALLENGE_DOCTYPE = "AI Verification Challenge"
COMPLETE_KIND = "verification.complete"
OUTBOX_PREFIX = "ai_call_center:verification_outbox:"
CODE_DIGITS = 6
UNDELIVERABLE = ""  # outbox value for a reference that matched no Contact (nothing to deliver)
INBOX_LIMIT = 50  # newest pending challenges one inbox read looks at

# docs/12 §1 defaults; the seeded AI Settings values win (SEC-02a seed 07_ai_settings.json).
DEFAULT_CHALLENGE_TTL_MINUTES = 5
DEFAULT_FAILURE_LIMIT = 5
DEFAULT_FAILURE_WINDOW_MINUTES = 15
DEFAULT_LOCK_MINUTES = 15
DEFAULT_VERIFICATION_IDLE_MINUTES = 15
DEFAULT_VERIFICATION_ABSOLUTE_MINUTES = 30

_PHONE_SEPARATORS = re.compile(r"[\s\-().]")
_PHONE = re.compile(r"\+?\d{4,20}")
# The same separators, removed in SQL from the stored Contact Phone values.
_SQL_PHONE = "REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(phone, ' ', ''), '-', ''), '(', ''), ')', ''), '.', '')"


# --- configuration --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Budget:
	ttl: timedelta
	limit: int
	window: timedelta
	lock: timedelta
	idle: timedelta
	absolute: timedelta


def budget() -> Budget:
	settings = sessions._settings()

	def minutes(field: str, default: int) -> timedelta:
		return timedelta(minutes=sessions._minutes(settings, field, default))

	return Budget(
		ttl=minutes("challenge_ttl_minutes", DEFAULT_CHALLENGE_TTL_MINUTES),
		limit=cint(settings.get("challenge_failure_limit")) or DEFAULT_FAILURE_LIMIT,
		window=minutes("challenge_failure_window_minutes", DEFAULT_FAILURE_WINDOW_MINUTES),
		lock=minutes("challenge_lock_minutes", DEFAULT_LOCK_MINUTES),
		idle=minutes("verification_idle_minutes", DEFAULT_VERIFICATION_IDLE_MINUTES),
		absolute=minutes("verification_absolute_minutes", DEFAULT_VERIFICATION_ABSOLUTE_MINUTES),
	)


# --- hashing -----------------------------------------------------------------------------------------


def normalize_contact_ref(contact_reference: str) -> tuple[str, str]:
	"""(kind, value): ``email`` lower-cased; ``phone`` without spaces, ``-``, ``(``, ``)``, ``.``;
	anything else ``other`` (hashed for the budget, never matched to a Contact)."""
	value = (contact_reference or "").strip()
	if "@" in value:
		return "email", value.lower()
	phone = _PHONE_SEPARATORS.sub("", value)
	if _PHONE.fullmatch(phone):
		return "phone", phone
	return "other", value.lower()


def contact_ref_hash(contact_reference: str) -> str:
	"""Peppered hash of a normalized contact reference: the failure-budget key across challenges and
	sessions, computed identically whether or not a Contact matches."""
	kind, value = normalize_contact_ref(contact_reference)
	message = f"ai-verification-contact:v1:{kind}:{value}".encode()
	return hmac.new(sessions._pepper(), message, hashlib.sha256).hexdigest()


def code_hash(code: str, salt: str) -> str:
	"""Salted, peppered hash of a one-time code (the only form ever persisted)."""
	message = f"ai-verification-code:v1:{salt}:{code}".encode()
	return hmac.new(sessions._pepper(), message, hashlib.sha256).hexdigest()


def _new_code(deliverable: bool) -> str:
	if deliverable:
		return f"{secrets.randbelow(10**CODE_DIGITS):0{CODE_DIGITS}d}"
	return secrets.token_urlsafe(32)  # never delivered, never guessable


# --- contact lookup ------------------------------------------------------------------------------------


def find_contact(contact_reference: str) -> str | None:
	"""The single Contact whose email (``Contact Email.email_id``) or phone (``Contact Phone.phone``)
	matches the normalized reference; ``None`` when none or several match."""
	kind, value = normalize_contact_ref(contact_reference)
	rows: Any = ()
	if kind == "email":
		rows = frappe.db.sql(
			"""SELECT DISTINCT parent FROM `tabContact Email`
			WHERE parenttype = 'Contact' AND LOWER(email_id) = %s LIMIT 2""",
			(value,),
		)
	elif kind == "phone":
		rows = frappe.db.sql(
			f"""SELECT DISTINCT parent FROM `tabContact Phone`
			WHERE parenttype = 'Contact' AND {_SQL_PHONE} = %s LIMIT 2""",
			(value,),
		)
	return rows[0][0] if len(rows) == 1 else None


def contact_owns_reference(contact: str, reference_hash: str) -> bool:
	"""Whether ``contact`` STILL exists, still carries a delivery reference whose hash is
	``reference_hash`` (its current e-mail / phone rows, normalized like the request), and that
	reference still resolves to this Contact alone. A challenge was issued for a reference that
	identified the Contact then; an identity change since (new e-mail, deleted and re-created
	Contact, the reference moved to another Contact) ends its power to bind a session."""
	if not contact or not reference_hash or not frappe.db.exists("Contact", contact):
		return False
	owned = False
	for value in _contact_references(contact):
		if value and hmac.compare_digest(contact_ref_hash(value), reference_hash):
			owned = owned or find_contact(value) == contact
	return owned


def _contact_references(contact: str) -> list[str]:
	"""The Contact's current e-mail and phone values."""
	return frappe.db.sql_list(
		"""SELECT email_id FROM `tabContact Email` WHERE parenttype = 'Contact' AND parent = %s""",
		(contact,),
	) + frappe.db.sql_list(
		"""SELECT phone FROM `tabContact Phone` WHERE parenttype = 'Contact' AND parent = %s""",
		(contact,),
	)


def customer_of(contact: str) -> str | None:
	"""The Contact's first ``Customer`` link (``Dynamic Link`` child table ``links``), if any."""
	rows = frappe.db.sql(
		"""SELECT link_name FROM `tabDynamic Link` WHERE parenttype = 'Contact' AND parent = %s
		AND link_doctype = 'Customer' ORDER BY idx LIMIT 1""",
		(contact,),
	)
	return rows[0][0] if rows else None


# --- failure budget ------------------------------------------------------------------------------------


def is_locked(rows: Iterable[Any], now: datetime, rules: Budget) -> bool:
	"""Whether ``limit`` failures fell within one ``window`` that ended less than ``lock`` ago.

	``rows`` are challenges (``modified``, ``failed_attempts``); a challenge's failures are dated at its
	``modified`` (its last failure or later): a conservative approximation, never an under-count."""
	events = sorted(
		(get_datetime(row.get("modified")), cint(row.get("failed_attempts")))
		for row in rows
		if cint(row.get("failed_attempts")) > 0
	)
	for end, _count in events:
		if now >= end + rules.lock:
			continue
		if sum(n for at, n in events if end - rules.window <= at <= end) >= rules.limit:
			return True
	return False


def _budget_rows(field: str, value: str, now: datetime, rules: Budget) -> list[Any]:
	return frappe.get_all(
		CHALLENGE_DOCTYPE,
		filters={
			field: value,
			"failed_attempts": [">", 0],
			"modified": [">=", now - rules.window - rules.lock],
		},
		fields=["modified", "failed_attempts"],
	)


def budget_locked(ref_hash: str, session_name: str, now: datetime, rules: Budget) -> bool:
	"""The target-contact budget (every challenge for this reference, whatever its session) or the
	session budget is exhausted. New challenges and new sessions never reset the contact budget."""
	return is_locked(_budget_rows("contact_ref_hash", ref_hash, now, rules), now, rules) or is_locked(
		_budget_rows("session", session_name, now, rules), now, rules
	)


# --- simulated trusted delivery channel ------------------------------------------------------------------


def _outbox_key(challenge: str) -> bytes:
	return frappe.cache.make_key(f"{OUTBOX_PREFIX}{challenge}")


def _outbox_put(challenge: str, code: str, ttl_seconds: int) -> None:
	"""After commit: the simulated delivery. A failure only means the code is not delivered (as with a
	lost message); it is logged as exception type and frames only, never with the code."""
	try:
		frappe.cache.set(_outbox_key(challenge), code, ex=max(1, ttl_seconds))
	except Exception as exc:
		frappe.logger("ai_call_center.verification").error(
			f"simulated delivery failed\n{boundary.sanitized_traceback(exc)}"
		)


def _outbox_pop(challenge: str) -> str | None:
	"""Read and delete in one MULTI/EXEC transaction: at most one reader ever receives the code."""
	pipe = frappe.cache.pipeline(transaction=True)
	pipe.get(_outbox_key(challenge))
	pipe.delete(_outbox_key(challenge))
	value, _deleted = pipe.execute()
	return value.decode() if isinstance(value, bytes) else value


# --- verify_customer -------------------------------------------------------------------------------------


def issue_challenge(session: Document, contact_reference: str) -> Document:
	"""Create a challenge for the contact reference in the bound session and schedule its simulated
	delivery after commit. Refused (403 ``policy_refused``, ``verification_locked``) while the target
	contact's or the session's failure budget is locked - identically for existing and unknown contacts,
	because the budget is keyed by the reference hash, never by the Contact."""
	rules, now = budget(), now_datetime()
	ref_hash = contact_ref_hash(contact_reference)
	if budget_locked(ref_hash, session.name, now, rules):
		raise PolicyRefused("verification_locked")
	contact = find_contact(contact_reference)
	code = _new_code(deliverable=contact is not None)
	salt = secrets.token_hex(16)
	doc = frappe.get_doc(
		{
			"doctype": CHALLENGE_DOCTYPE,
			"session": session.name,
			"contact_ref_hash": ref_hash,
			"contact": contact,
			"code_hash": code_hash(code, salt),
			"code_salt": salt,
			"expires_at": now + rules.ttl,
			"failed_attempts": 0,
			"outcome": "pending",
		}
	)
	with trusted_write():
		doc.insert(ignore_permissions=True)
	delivered = code if contact else UNDELIVERABLE
	ttl_seconds = int(rules.ttl.total_seconds())
	name = str(doc.name)
	frappe.db.after_commit.add(lambda: _outbox_put(name, delivered, ttl_seconds))
	return doc


# --- trusted runtime: gated code read --------------------------------------------------------------------


def _owned_session(session_name: str | None, principal: str) -> Any:
	if not session_name:
		return None
	row = frappe.db.get_value(
		sessions.SESSION_DOCTYPE,
		session_name,
		["name", "owner", "state", "started_at", "last_activity_at", "expires_at"],
		as_dict=True,
	)
	return row if row and row.owner == principal else None


def read_delivered_code(challenge_id: str) -> str:
	"""The simulated device's inbox for the trusted runtime that owns the challenge's session: the code,
	once. Unknown, foreign, expired, consumed, undeliverable or already-read challenges, and challenges
	of an ended or expired session, all answer 404 ``not_found`` (``no_message``)."""
	principal = frappe.session.user
	row = frappe.db.get_value(
		CHALLENGE_DOCTYPE, challenge_id, ["name", "session", "outcome", "expires_at"], as_dict=True
	)
	now = now_datetime()
	session = _owned_session(row.session if row else None, principal)
	if not row or session is None or row.outcome != "pending" or now >= get_datetime(row.expires_at):
		raise NotFound("no_message")
	if sessions._expiry_reason(session, sessions._settings(), sessions.utcnow()):
		raise NotFound("no_message")
	code = _outbox_pop(str(row.name))
	if not code:
		raise NotFound("no_message")
	return code


# --- simulated test inbox -----------------------------------------------------------------------------------


def mask_reference(value: str) -> str:
	"""A hint that does not disclose the address: first letter and domain of an e-mail, last 2 digits of a phone."""
	kind, normalized = normalize_contact_ref(value)
	if kind == "email":
		local, _, domain = normalized.rpartition("@")
		return f"{local[:1]}***@{domain}"
	return f"***{normalized[-2:]}" if kind == "phone" else "***"


def _contact_hint(contact: str, reference_hash: str) -> str:
	"""The masked form of the reference the challenge was issued for (``***`` if the Contact no longer has it)."""
	for value in _contact_references(contact):
		if value and hmac.compare_digest(contact_ref_hash(value), reference_hash):
			return mask_reference(value)
	return "***"


def take_inbox_messages() -> list[dict[str, Any]]:
	"""The simulated customer inbox for a human tester: every pending, unread message, newest first. Reading
	consumes the outbox entry (the same one :func:`read_delivered_code` pops), so each code is returned once.
	Challenges that are undeliverable, expired, not pending, already read, or of an ended or expired session
	are left out. The caller authorizes (``api.verification.list_test_messages``)."""
	rows = frappe.get_all(
		CHALLENGE_DOCTYPE,
		filters={"outcome": "pending", "contact": ["is", "set"], "expires_at": [">", now_datetime()]},
		fields=["name", "session", "contact", "contact_ref_hash", "expires_at"],
		order_by="creation desc",
		limit=INBOX_LIMIT,
	)
	settings, utc = sessions._settings(), sessions.utcnow()
	messages = []
	for row in rows:
		session = frappe.db.get_value(
			sessions.SESSION_DOCTYPE,
			row.session,
			["name", "state", "started_at", "last_activity_at", "expires_at"],
			as_dict=True,
		)
		if not session or sessions._expiry_reason(session, settings, utc):
			continue
		hint = _contact_hint(row.contact, row.contact_ref_hash)  # before the pop: nothing fails after it
		code = _outbox_pop(str(row.name))
		if code:
			message = {"challenge_id": str(row.name), "contact_hint": hint, "code": code}
			messages.append({**message, "expires_at": row.expires_at})
	return messages


# --- complete_verification ---------------------------------------------------------------------------------


@dataclass
class Target:
	challenge: Any  # locked challenge row
	session: Any  # locked session row


def lock_for_completion(challenge_id: str) -> Target:
	"""Ownership check, then a fresh transaction whose first statements lock the session row and every
	challenge row of the target contact (the same order as ``verify_customer``, which holds the session
	row lock from binding when it inserts). Nothing has been written in the request before this.

	Unknown challenge and a challenge of a session the caller does not own: identical refusal
	(403 ``policy_refused``, ``challenge_invalid``)."""
	principal = frappe.session.user
	row = frappe.db.get_value(
		CHALLENGE_DOCTYPE, challenge_id, ["name", "session", "contact_ref_hash"], as_dict=True
	)
	if not row or _owned_session(row.session, principal) is None:
		raise PolicyRefused("challenge_invalid")
	# ``session`` and ``contact_ref_hash`` never change after insert, so reading them unlocked is safe.
	frappe.db.rollback()
	session_rows = frappe.db.sql(
		"""SELECT name, owner, service_user, state, token_hash, started_at, last_activity_at, expires_at,
		verified_contact, verified_customer, verified_at FROM `tabAI Session` WHERE name = %s FOR UPDATE""",
		(row.session,),
		as_dict=True,
	)
	frappe.db.sql(
		f"SELECT name FROM `tab{CHALLENGE_DOCTYPE}` WHERE contact_ref_hash = %s FOR UPDATE",
		(row.contact_ref_hash,),
	)
	challenges = frappe.db.sql(
		f"""SELECT name, session, contact_ref_hash, contact, code_hash, code_salt, expires_at,
		failed_attempts, consumed_at, outcome FROM `tab{CHALLENGE_DOCTYPE}` WHERE name = %s FOR UPDATE""",
		(row.name,),
		as_dict=True,
	)
	if not session_rows or not challenges or session_rows[0].owner != principal:
		raise PolicyRefused("challenge_invalid")
	return Target(challenge=challenges[0], session=session_rows[0])


def check_attempt(target: Target, verification_token: str) -> tuple[str, str | None]:
	"""Evaluate one attempt; return (contact, customer) on success.

	Refused without evaluating the code: session ended/expired (401 ``session_expired``); challenge
	consumed, failed or expired, or the budget locked (403 ``policy_refused``). A wrong code (or any code
	for a reference that matched no Contact) increments the challenge's ``failed_attempts`` (``failed``
	at the limit) and COMMITS that before refusing with ``verification_failed``: the request's rollback
	must not undo the budget."""
	rules, now = budget(), now_datetime()
	reason = sessions._expiry_reason(target.session, sessions._settings(), sessions.utcnow())
	if reason:
		raise SessionExpired(reason)
	challenge = target.challenge
	if challenge.outcome == "verified" or challenge.consumed_at:
		raise PolicyRefused("challenge_consumed")
	if challenge.outcome != "pending":
		raise PolicyRefused("challenge_failed")
	if now >= get_datetime(challenge.expires_at):
		raise PolicyRefused("challenge_expired")
	if budget_locked(challenge.contact_ref_hash, challenge.session, now, rules):
		raise PolicyRefused("verification_locked")
	matches = hmac.compare_digest(
		code_hash(verification_token, challenge.code_salt), challenge.code_hash or ""
	)
	contact = challenge.contact
	if contact and not contact_owns_reference(contact, challenge.contact_ref_hash):
		contact = None  # identity changed since issuance: the generic failure below (budget counted)
	if matches and contact:
		# One session = one verified person (R5-1). Evaluated only for a correct code of a resolved Contact,
		# so it answers nobody who does not already hold that contact's code (no existence oracle) and
		# counts nothing against the failure budget; ``target.session`` is the row locked by
		# ``lock_for_completion``, so two contacts completing at once are serialized and the second sees the
		# first's binding. Nothing is written here: the first person's credential is not touched.
		bound = target.session.get("verified_contact")
		if bound and bound != contact:
			raise PolicyRefused("session_contact_locked")
		return contact, customer_of(contact)
	failed = cint(challenge.failed_attempts) + 1
	frappe.db.set_value(
		CHALLENGE_DOCTYPE,
		challenge.name,
		{"failed_attempts": failed, "outcome": "failed" if failed >= rules.limit else "pending"},
	)
	frappe.db.commit()
	raise PolicyRefused("verification_failed")


def complete_challenge(target: Target, contact: str, customer: str | None) -> tuple[Document, str]:
	"""Bind the verified Contact/Customer to the session, consume the challenge and rotate the session
	credential - one transaction (the journal's). Returns the session and the new raw credential; the
	previous credential stops working when this transaction commits (S3)."""
	rules, now, utc = budget(), now_datetime(), sessions.utcnow()
	session = frappe.get_doc(sessions.SESSION_DOCTYPE, target.session.name)
	session.state = "verified"
	session.verified_contact = contact
	session.verified_customer = customer
	# Session timestamps are naive UTC (sessions.utcnow, docs/12 §1.5); the challenge keeps site time.
	# ``verified_at`` is the completion's marker: strictly increasing per session (the session row is
	# locked), whatever the clock does, so exactly one completion matches the session's current value.
	previous = target.session.get("verified_at")
	stamp = utc if not previous or utc > get_datetime(previous) else get_datetime(previous) + timedelta(microseconds=1)
	session.verified_at = stamp
	session.verification_expires_at = utc + rules.absolute
	session.last_activity_at = utc
	credential = sessions.rotate_credential(session)  # one save: verified fields + new hash and salt
	frappe.db.set_value(CHALLENGE_DOCTYPE, target.challenge.name, {"consumed_at": now, "outcome": "verified"})
	return session, credential


def completion_marker(moment: Any) -> str:
	"""The full-precision text form of a ``verified_at`` stamp (``datetime(6)`` end to end); kept in the
	operation's stored result as ``verification_marker`` (a key ``get_operation`` never shows, and the
	method strips from its response)."""
	return get_datetime(moment).isoformat(timespec="microseconds")


def completion_recheck(session_name: str, principal: str) -> Callable[[], None]:
	"""Journal replay re-check (OC-1): the session still exists, is owned by ``principal`` (the trusted
	runtime that started it) and is neither ended nor expired. A locking read (fresh state)."""

	def recheck() -> None:
		rows = frappe.db.sql(
			"""SELECT name, owner, state, started_at, last_activity_at, expires_at FROM `tabAI Session`
			WHERE name = %s LOCK IN SHARE MODE""",
			(session_name,),
			as_dict=True,
		)
		if not rows or rows[0].owner != principal:
			raise Unauthenticated("ai_session_invalid")
		reason = sessions._expiry_reason(rows[0], sessions._settings(), sessions.utcnow())
		if reason:
			raise SessionExpired(reason)

	return recheck


def reissue_verified_credential(session_name: str, *, operation: str | None = None, marker: str | None = None) -> str:
	"""Same-key replay of a committed ``complete_verification`` (OC-2, S3): a FRESH credential.

	The journal already re-checked authorization, the session and the request identity. Here, in a
	fresh transaction whose first statement locks the session row, authorization is re-checked again;
	only the owning principal of a session whose verification is still current is served, and the
	previous credential is overwritten in the same transaction. Otherwise 403 ``policy_refused``
	(``verification_not_recoverable``)."""
	frappe.db.rollback()  # fresh transaction: the row lock below is its first statement
	rows = frappe.db.sql(
		"""SELECT name, owner, state, started_at, last_activity_at, expires_at, verified_at,
		verification_expires_at FROM `tabAI Session` WHERE name = %s FOR UPDATE""",
		(session_name,),
		as_dict=True,
	)
	boundary.recheck_authorization()
	if not rows or rows[0].owner != frappe.session.user or not verification_is_current(rows[0]):
		raise PolicyRefused("verification_not_recoverable")
	# Only the completion that created the session's CURRENT verification may be replayed into a fresh
	# credential: its stored marker must equal the session's ``verified_at``. A completion stored before
	# markers existed has none and fails closed.
	if not marker or not rows[0].verified_at or marker != completion_marker(rows[0].verified_at):
		raise PolicyRefused("verification_not_recoverable")
	credential = sessions.rotate_credential(frappe.get_doc(sessions.SESSION_DOCTYPE, session_name))
	req = boundary.current_request()
	boundary.log_action(
		action=req.method if req else COMPLETE_KIND,
		role=req.role if req else "",
		result_code="committed",
		outcome="success",
		reason="credential_reissued",
		target_doctype=sessions.SESSION_DOCTYPE,
		target_name=session_name,
		operation=operation,
		correlation_id=req.correlation_id if req else None,
	)
	return credential


def verification_is_current(session: Any) -> bool:
	"""Verified, the session neither ended nor expired, and the verification within its absolute
	(``verification_expires_at``) and idle (``verification_idle_minutes`` since the session's last
	activity) windows. Ending the session ends the verification."""
	if session.get("state") != "verified":
		return False
	now = sessions.utcnow()  # session timestamps are naive UTC (docs/12 §1.5)
	if sessions._expiry_reason(session, sessions._settings(), now):
		return False
	expires = session.get("verification_expires_at")
	if not expires or now >= get_datetime(expires):
		return False
	last = session.get("last_activity_at") or session.get("verified_at")
	return bool(last) and now - get_datetime(last) < budget().idle
