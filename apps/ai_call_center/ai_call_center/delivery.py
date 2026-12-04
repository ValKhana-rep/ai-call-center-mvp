"""Signed after-commit delivery of ``AI Event Delivery`` rows (AUTO-02 chunk c; docs/12 §4, §4.1).

"Delivery" is one HTTP POST of the event's v1 JSON to the automation endpoint (n8n) configured in
the seed-only ``AI Automation Settings``. Nothing here sends a message to a person (no e-mail, SMS
or WhatsApp). Frappe's native ``Webhook`` is not used (docs/12 §4.1 records why).

* **After commit:** :func:`enqueue_delivery` registers ``frappe.enqueue(...,
  enqueue_after_commit=True)``; a rolled-back transaction discards the job (Frappe resets
  ``after_commit`` on rollback), so it never POSTs.
* **Attempt:** :func:`deliver` leases the row in its own committed transaction (``pending`` /
  due ``retry_wait`` -> ``leased``, attempt number + 1, new ``attempt_id``), POSTs, then records the
  outcome in another transaction, conditional on the row still holding that lease.
* **Signature:** ``X-AI-Signature: v1=<hex HMAC-SHA256(secret, "v1.event." + X-AI-Timestamp + "." + body)>``
  over the exact raw body bytes; ``X-AI-Timestamp`` is Unix seconds. The signing string is
  direction-specific: ``v1.event.`` for this outbound delivery, ``v1.callback.`` for n8n's callback
  (docs/12 §4.1), so one direction's signed message is never valid in the other.
* **Outcomes:** 2xx -> ``accepted`` (acceptance is not delivery); known transient failure (connection
  refused/connect timeout, 408/425/429/5xx) -> ``retry_wait`` after 10 s, 60 s, 5 min, 15 min, 60 min,
  ``dead_letter`` after the 6th attempt; other 4xx/3xx or an unusable URL -> ``dead_letter``; a lost
  connection or read timeout after the request was sent -> ``unknown`` (never blindly re-sent).
* **Scheduler** (:func:`run_scheduled`, every minute): expired lease -> ``unknown``; reconcile
  ``accepted`` rows older than 2 minutes and ``unknown`` rows through :func:`execution_status`;
  then attempt every due ``pending``/``retry_wait`` row.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import frappe
import requests
from frappe.utils import cint, get_datetime, now_datetime
from frappe.utils.background_jobs import enqueue
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

from ai_call_center import boundary
from ai_call_center.boundary import trusted_write

DELIVERY_DOCTYPE = "AI Event Delivery"
SETTINGS_DOCTYPE = "AI Automation Settings"
DELIVER_JOB = "ai_call_center.delivery.deliver"

RETRY_DELAYS_SECONDS = (10, 60, 300, 900, 3600)  # after attempts 1..5 (docs/12 §4)
MAX_ATTEMPTS = 6  # including the initial attempt
LEASE_SECONDS = 60
RECONCILE_AFTER_SECONDS = 120
CONNECT_TIMEOUT_SECONDS = 3
DEFAULT_READ_TIMEOUT_SECONDS = 5
BATCH_LIMIT = 50
MIN_SECRET_LENGTH = 32

SIGNATURE_VERSION = "v1"
DIRECTION_EVENT = "event"  # Frappe -> n8n: signing string "v1.event." + timestamp + "." + body
DIRECTION_CALLBACK = "callback"  # n8n -> Frappe: signing string "v1.callback." + timestamp + "." + body
DIRECTIONS = frozenset({DIRECTION_EVENT, DIRECTION_CALLBACK})
SIGNATURE_HEADER = "X-AI-Signature"
TIMESTAMP_HEADER = "X-AI-Timestamp"
EVENT_ID_HEADER = "X-AI-Event-ID"
ATTEMPT_ID_HEADER = "X-AI-Attempt-ID"
USER_AGENT = "ai-call-center-delivery/1"

TRANSIENT_HTTP_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
CLAIMABLE_STATES = ("pending", "retry_wait")
MANUAL_RETRY_FROM = frozenset({"dead_letter", "unknown", "retry_wait"})
MANUAL_RETRY_ROLES = frozenset({"System Manager"})

# E2E-23: these event types are delivered only with consent recorded by the emitting method.
CONSENT_REQUIRED_EVENT_TYPES = frozenset({"followup.requested"})
CONSENT_MISSING = "consent_missing"

DELIVERY_AUDIT_ACTION = "automation.delivery"
MANUAL_RETRY_AUDIT_ACTION = "automation.manual_retry"
EXECUTION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,139}")


# --- seams: tests drive the clock and fake the reconcile lookup ------------------------------------


def _now() -> datetime:
	return now_datetime()


def _unix_time() -> int:
	return int(time.time())


def execution_status(row: Any) -> str | None:
	"""n8n execution status of an ``accepted``/``unknown`` row: ``"delivered"``, ``"failed"`` or ``None``
	(inconclusive). The pilot ships no n8n API client (no new dependency), so this answers ``None``:
	an unconfirmed acceptance becomes ``unknown`` after 2 minutes and waits for the signed callback
	(chunk d) or an authorized manual decision. Read-only by contract; tests replace it."""
	return None


def has_consent(event_type: str, metadata: dict[str, Any]) -> bool:
	"""Consent rule (E2E-23): a consent-gated event is deliverable only if the emitting method recorded
	``metadata.consent is True`` (from the verified customer's contact preference)."""
	return event_type not in CONSENT_REQUIRED_EVENT_TYPES or metadata.get("consent") is True


# --- configuration ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Endpoint:
	url: str
	secret: str
	read_timeout: int

	def __repr__(self) -> str:  # never render the secret (logs, tracebacks of callers)
		return "Endpoint(<redacted>)"


def endpoint() -> Endpoint | None:
	"""The enabled endpoint, or ``None`` when delivery is disabled or incompletely configured."""
	doc = frappe.get_single(SETTINGS_DOCTYPE)
	if not cint(doc.enabled) or not doc.endpoint_url:
		return None
	secret = doc.get_password("signing_secret", raise_exception=False)
	if not secret:
		return None
	return Endpoint(doc.endpoint_url, secret, cint(doc.timeout_seconds) or DEFAULT_READ_TIMEOUT_SECONDS)


def configure(
	*,
	endpoint_url: str,
	signing_secret: str | None,
	enabled: bool = True,
	timeout_seconds: int = DEFAULT_READ_TIMEOUT_SECONDS,
) -> None:
	"""Seed/deploy-time configuration (bench console or a deploy step); the only writer of the Single.

	``signing_secret=None`` keeps the stored secret. Commits."""
	if signing_secret is not None and len(signing_secret) < MIN_SECRET_LENGTH:
		raise boundary.InvalidRequest("signing_secret_too_short")
	doc = frappe.get_single(SETTINGS_DOCTYPE)
	doc.enabled = 1 if enabled else 0
	doc.endpoint_url = endpoint_url or None
	doc.timeout_seconds = timeout_seconds
	if signing_secret is not None:
		doc.signing_secret = signing_secret
	with trusted_write():
		doc.save(ignore_permissions=True)
	frappe.db.commit()


def delivery_enabled() -> bool:
	return bool(cint(frappe.db.get_single_value(SETTINGS_DOCTYPE, "enabled")))


# --- signing ---------------------------------------------------------------------------------------


def signing_input(direction: str, timestamp: str, body: bytes) -> bytes:
	if direction not in DIRECTIONS:
		raise ValueError("unknown signing direction")
	return f"{SIGNATURE_VERSION}.{direction}.{timestamp}.".encode("ascii") + body


def sign(direction: str, secret: str, timestamp: str, body: bytes) -> str:
	digest = hmac.new(
		secret.encode("utf-8"), signing_input(direction, timestamp, body), hashlib.sha256
	).hexdigest()
	return f"{SIGNATURE_VERSION}={digest}"


def signature_matches(direction: str, secret: str, timestamp: str, body: bytes, presented: str) -> bool:
	"""Constant-time check of a presented ``X-AI-Signature`` against :func:`sign` over the exact bytes
	for ``direction`` (inbound callbacks use ``DIRECTION_CALLBACK``, AUTO-02 chunk d). Compared as
	UTF-8 bytes: ``hmac.compare_digest`` rejects non-ASCII ``str`` with ``TypeError``, which must not
	become an unexpected error."""
	expected = sign(direction, secret, timestamp, body).encode("ascii")
	return hmac.compare_digest(expected, presented.encode("utf-8", errors="replace"))


def signing_secret() -> str | None:
	"""The per-environment signing secret (``__Auth``) or ``None`` when none is configured. Shared by
	outbound delivery and the inbound callback (docs/12 §4.1). Never log or return it to a caller."""
	return frappe.get_single(SETTINGS_DOCTYPE).get_password("signing_secret", raise_exception=False) or None


# --- enqueue (after commit) ------------------------------------------------------------------------


def enqueue_delivery(event_id: str) -> None:
	"""Register one delivery job that Frappe pushes to the queue only when the CURRENT transaction
	commits; a rollback discards it. Disabled delivery leaves the row ``pending`` (nothing sent)."""
	if not delivery_enabled():
		return
	enqueue(DELIVER_JOB, queue="short", timeout=60, enqueue_after_commit=True, event_id=event_id)


# --- one attempt -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Attempt:
	event_id: str
	attempt_id: str
	number: int
	body: bytes


def _lock(event_id: str) -> Any | None:
	"""Fresh transaction whose first statement locks the CURRENT row (also required under MariaDB
	``innodb_snapshot_isolation=ON``, as in ``journal.reconcile``)."""
	frappe.db.rollback()
	if not frappe.db.sql(f"SELECT name FROM `tab{DELIVERY_DOCTYPE}` WHERE name = %s FOR UPDATE", (event_id,)):
		frappe.db.rollback()
		return None
	return frappe.get_doc(DELIVERY_DOCTYPE, event_id)


def _save(doc: Any) -> None:
	with trusted_write():
		doc.save(ignore_permissions=True)


def _audit(doc: Any, *, action: str, result_code: str, outcome: str, reason: str, **details: Any) -> None:
	boundary.log_action(
		action=action,
		result_code=result_code,
		outcome=outcome,
		reason=reason,
		target_doctype=DELIVERY_DOCTYPE,
		target_name=doc.name,
		correlation_id=doc.correlation_id,
		details={"event_type": doc.event_type, "attempts": cint(doc.attempts), **details},
	)


def _dead_letter(doc: Any, code: str) -> None:
	doc.delivery_status = "dead_letter"
	doc.last_error = code
	doc.next_retry_at = None
	_save(doc)
	_audit(doc, action=DELIVERY_AUDIT_ACTION, result_code="dead_letter", outcome="failed", reason=code)


def _retry_or_dead_letter(doc: Any, code: str, now: datetime) -> None:
	attempts = cint(doc.attempts)
	if attempts >= MAX_ATTEMPTS:
		_dead_letter(doc, code)
		return
	doc.delivery_status = "retry_wait"
	doc.last_error = code
	doc.next_retry_at = now + timedelta(seconds=RETRY_DELAYS_SECONDS[max(attempts, 1) - 1])
	_save(doc)


def _claim(event_id: str) -> Attempt | None:
	doc = _lock(event_id)
	if doc is None:
		return None
	now = _now()
	due = not doc.next_retry_at or get_datetime(doc.next_retry_at) <= now
	if doc.delivery_status not in CLAIMABLE_STATES or not due:
		frappe.db.rollback()
		return None
	metadata = (json.loads(doc.payload or "{}") or {}).get("metadata") or {}
	if not has_consent(doc.event_type, metadata):  # defence in depth: never sent without consent
		_dead_letter(doc, CONSENT_MISSING)
		frappe.db.commit()
		return None
	doc.delivery_status = "leased"
	doc.attempts = cint(doc.attempts) + 1
	doc.attempt_id = uuid.uuid4().hex
	# The previous attempt's n8n execution belongs to that attempt only: clear it in the same locked
	# row + transaction as the new attempt_id, so the new attempt's callback (whose execution_id n8n
	# assigns afresh) is not refused as execution_mismatch. A late callback of the OLD attempt still
	# names the old attempt_id and is refused by apply_callback (attempt_not_active).
	doc.execution_id = None
	doc.lease_until = now + timedelta(seconds=LEASE_SECONDS)
	doc.next_retry_at = None
	_save(doc)
	frappe.db.commit()  # the lease is durable before anything leaves the process
	return Attempt(doc.name, doc.attempt_id, cint(doc.attempts), (doc.payload or "").encode("utf-8"))


def _never_sent(exc: requests.exceptions.ConnectionError) -> bool:
	reason = exc.args[0] if exc.args else None
	reason = getattr(reason, "reason", reason)  # urllib3 MaxRetryError wraps the cause
	return isinstance(reason, NewConnectionError | ConnectTimeoutError)


def _execution_id(response: requests.Response) -> str | None:
	try:
		body = response.json()
	except ValueError:
		return None
	if not isinstance(body, dict):
		return None
	value = body.get("execution_id", body.get("executionId"))
	value = str(value) if isinstance(value, str | int) else None
	return value if value and EXECUTION_ID_RE.fullmatch(value) else None


def _post(target: Endpoint, attempt: Attempt) -> tuple[str, str | None, str | None]:
	"""One POST. Returns (outcome, error_code, execution_id); outcome is accepted | transient |
	permanent | ambiguous. Exceptions are mapped to fixed codes - their messages are never stored."""
	timestamp = str(_unix_time())
	headers = {
		"Content-Type": "application/json",
		"User-Agent": USER_AGENT,
		TIMESTAMP_HEADER: timestamp,
		SIGNATURE_HEADER: sign(DIRECTION_EVENT, target.secret, timestamp, attempt.body),
		EVENT_ID_HEADER: attempt.event_id,
		ATTEMPT_ID_HEADER: attempt.attempt_id,
	}
	if urlsplit(target.url).scheme not in ("http", "https"):
		return "permanent", "endpoint_invalid", None
	try:
		response = requests.post(
			target.url,
			data=attempt.body,
			headers=headers,
			timeout=(CONNECT_TIMEOUT_SECONDS, target.read_timeout),
			allow_redirects=False,
		)
	except requests.exceptions.ConnectTimeout:
		return "transient", "connect_timeout", None
	except requests.exceptions.ReadTimeout:
		return "ambiguous", "read_timeout", None
	except requests.exceptions.ConnectionError as exc:
		if _never_sent(exc):
			return "transient", "connection_refused", None
		return "ambiguous", "connection_lost", None
	except requests.exceptions.RequestException:
		return "permanent", "endpoint_invalid", None
	try:
		status = response.status_code
		if 200 <= status < 300:
			return "accepted", None, _execution_id(response)
		if status in TRANSIENT_HTTP_STATUSES:
			return "transient", f"http_{status}", None
		return "permanent", f"http_{status}", None
	finally:
		response.close()


def _record_outcome(attempt: Attempt, outcome: str, code: str | None, execution_id: str | None) -> str:
	doc = _lock(attempt.event_id)
	if doc is None:
		return "missing"
	if doc.delivery_status != "leased" or doc.attempt_id != attempt.attempt_id:
		frappe.db.rollback()  # the lease expired and was taken over; never overwrite that state
		return doc.delivery_status
	now = _now()
	doc.lease_until = None
	if outcome == "accepted":
		doc.delivery_status = "accepted"
		doc.accepted_at = now
		doc.execution_id = execution_id
		doc.last_error = None
		_save(doc)
	elif outcome == "transient":
		_retry_or_dead_letter(doc, code or "transient_failure", now)
	elif outcome == "permanent":
		_dead_letter(doc, code or "permanent_failure")
	else:
		doc.delivery_status = "unknown"
		doc.last_error = code or "outcome_unknown"
		_save(doc)
	frappe.db.commit()
	return doc.delivery_status


def _attempt(event_id: str, target: Endpoint) -> str | None:
	attempt = _claim(event_id)
	if attempt is None:
		return None
	outcome, code, execution_id = _post(target, attempt)
	return _record_outcome(attempt, outcome, code, execution_id)


def _log_unexpected(event_id: str, exc: BaseException) -> None:
	frappe.db.rollback()
	# Exception type + frames only (no message, no locals): nothing request- or secret-derived.
	frappe.logger("ai_call_center.delivery", allow_site=True).error(
		f"delivery attempt failed event_id={event_id}\n{boundary.sanitized_traceback(exc)}"
	)


def deliver(event_id: str) -> str | None:
	"""Background job (after commit): one delivery attempt. Never raises - Frappe's job wrapper would
	store the exception message in ``Error Log``. A row left ``leased`` by a crash expires to
	``unknown`` and is reconciled, never blindly re-sent."""
	try:
		target = endpoint()
		if target is None:
			return None
		return _attempt(event_id, target)
	except Exception as exc:
		_log_unexpected(event_id, exc)
		return None


# --- scheduler (every minute) ----------------------------------------------------------------------


def expire_leases(now: datetime) -> list[str]:
	expired: list[str] = []
	frappe.db.rollback()
	names = frappe.get_all(
		DELIVERY_DOCTYPE,
		filters={"delivery_status": "leased", "lease_until": ["<", now]},
		pluck="name",
		limit_page_length=BATCH_LIMIT,
	)
	for name in names:
		doc = _lock(name)
		if doc is None or doc.delivery_status != "leased" or get_datetime(doc.lease_until) >= now:
			frappe.db.rollback()
			continue
		doc.delivery_status = "unknown"
		doc.lease_until = None
		doc.last_error = "lease_expired"
		_save(doc)
		frappe.db.commit()
		expired.append(name)
	return expired


def reconcile(now: datetime) -> dict[str, str]:
	"""``accepted`` rows without a callback for 2 minutes, and ``unknown`` rows: ask
	:func:`execution_status` (read-only), then transition the CURRENT row in a fresh transaction."""
	results: dict[str, str] = {}
	frappe.db.rollback()
	cutoff = now - timedelta(seconds=RECONCILE_AFTER_SECONDS)
	accepted = frappe.get_all(
		DELIVERY_DOCTYPE,
		filters={"delivery_status": "accepted", "accepted_at": ["<=", cutoff]},
		pluck="name",
		limit_page_length=BATCH_LIMIT,
	)
	unknown = frappe.get_all(
		DELIVERY_DOCTYPE, filters={"delivery_status": "unknown"}, pluck="name", limit_page_length=BATCH_LIMIT
	)
	for name in [*accepted, *unknown]:
		frappe.db.rollback()
		snapshot = frappe.db.get_value(
			DELIVERY_DOCTYPE, name, ["name", "delivery_status", "execution_id", "attempt_id"], as_dict=True
		)
		if not snapshot:
			continue
		verdict = execution_status(snapshot)
		doc = _lock(name)
		if (
			doc is None
			or doc.delivery_status != snapshot.delivery_status
			or doc.attempt_id != snapshot.attempt_id
		):
			frappe.db.rollback()  # moved meanwhile (a callback or a new attempt); never regress it
			continue
		if verdict == "delivered":
			doc.delivery_status = "delivered"
			doc.completion_at = now
			doc.last_error = None
			_save(doc)
		elif verdict == "failed":
			_retry_or_dead_letter(doc, "execution_failed", now)
		elif doc.delivery_status == "accepted":
			doc.delivery_status = "unknown"
			doc.last_error = "unconfirmed"
			_save(doc)
		else:
			frappe.db.rollback()  # still inconclusive: stays unknown
			results[name] = "unknown"
			continue
		frappe.db.commit()
		results[name] = doc.delivery_status
	return results


def due_events(now: datetime) -> list[str]:
	frappe.db.rollback()
	rows = frappe.db.sql(
		f"""SELECT name FROM `tab{DELIVERY_DOCTYPE}`
		WHERE delivery_status IN ('pending', 'retry_wait') AND (next_retry_at IS NULL OR next_retry_at <= %s)
		ORDER BY creation ASC LIMIT {BATCH_LIMIT}""",
		(now,),
	)
	return [row[0] for row in rows]


def run_scheduled() -> dict[str, Any]:
	"""``scheduler_events`` cron ``* * * * *``: lease expiry, 2-minute reconcile, due attempts."""
	target = endpoint()
	if target is None:
		return {}
	now = _now()
	summary: dict[str, Any] = {"expired": expire_leases(now), "reconciled": reconcile(now), "attempted": {}}
	for name in due_events(now):
		try:
			summary["attempted"][name] = _attempt(name, target)
		except Exception as exc:
			_log_unexpected(name, exc)
	return summary


# --- authorized manual retry -----------------------------------------------------------------------


def manual_retry(event_id: str, reason: str) -> Any:
	"""Authorized retry (docs/12 §4): same ``event_id``, a new attempt number and ``attempt_id`` on the
	next attempt, the reason recorded in ``AI Action Log``. Never for a confirmed (``delivered``) or
	in-flight (``accepted``/``leased``) delivery, and never for a follow-up without consent.
	Server-side only (bench console / a later Desk action); runs in the caller's transaction."""
	user = frappe.session.user
	if not user or user == "Guest" or not MANUAL_RETRY_ROLES & set(frappe.get_roles(user)):
		raise boundary.Forbidden("manual_retry_not_permitted")
	reason = (reason or "").strip()
	if not 1 <= len(reason) <= 500:
		raise boundary.InvalidRequest("reason_required")
	frappe.db.sql(f"SELECT name FROM `tab{DELIVERY_DOCTYPE}` WHERE name = %s FOR UPDATE", (event_id,))
	if not frappe.db.exists(DELIVERY_DOCTYPE, event_id):
		raise boundary.NotFound("event_not_found")
	doc = frappe.get_doc(DELIVERY_DOCTYPE, event_id)
	if doc.last_error == CONSENT_MISSING:
		raise boundary.PolicyRefused(CONSENT_MISSING)
	if doc.delivery_status not in MANUAL_RETRY_FROM:
		raise boundary.Conflict("not_retryable")
	previous = doc.delivery_status
	doc.delivery_status = "retry_wait"
	doc.next_retry_at = _now()
	_save(doc)
	_audit(
		doc,
		action=MANUAL_RETRY_AUDIT_ACTION,
		result_code="retry_scheduled",
		outcome="success",
		reason="manual_retry",
		previous_status=previous,
		manual_reason=reason,
	)
	enqueue_delivery(event_id)
	return doc


# --- inbound callback (AUTO-02 chunk d; docs/12 §4.1) ----------------------------------------------

CALLBACK_OUTCOMES = ("delivered", "retryable_failure", "permanent_failure", "unknown")
# States in which an attempt has been sent and its outcome is not yet known: the only states a
# callback may move. Every other state is either terminal or not (yet) on the wire.
CALLBACK_FROM = frozenset({"leased", "accepted", "unknown"})
# The state(s) a callback outcome produces; a callback whose result is already the current state for
# the same active attempt is an idempotent duplicate (replay), never a second transition.
CALLBACK_RESULTS: dict[str, frozenset[str]] = {
	"delivered": frozenset({"delivered"}),
	"retryable_failure": frozenset({"retry_wait", "dead_letter"}),
	"permanent_failure": frozenset({"dead_letter"}),
	"unknown": frozenset({"unknown"}),
}


class CallbackRejected(Exception):
	"""The callback does not match the active attempt or would be an illegal (stale) transition.
	``reason`` is a fixed code; the message never carries request values."""

	def __init__(self, reason: str):
		super().__init__(reason)
		self.reason = reason


@dataclass(frozen=True)
class CallbackResult:
	applied: bool  # False: idempotent duplicate, nothing changed
	previous_status: str
	delivery_status: str


def apply_callback(*, event_id: str, attempt_id: str, execution_id: str, outcome: str) -> CallbackResult:
	"""Apply one verified callback to the event's delivery state - bookkeeping only: it creates no
	event, enqueues no job and never writes the source record.

	Starts a FRESH transaction whose first statement locks the current row (``_lock``; required under
	MariaDB ``innodb_snapshot_isolation=ON``) and leaves the transition uncommitted: the caller (the
	request) commits it together with its audit row. Concurrent duplicates serialize on the row lock;
	the second one sees the first one's result and is reported as a duplicate."""
	if outcome not in CALLBACK_OUTCOMES:
		raise CallbackRejected("invalid_outcome")
	doc = _lock(event_id)
	# Unknown event and non-active attempt are deliberately the same answer (no existence signal).
	if doc is None or not doc.attempt_id or not hmac.compare_digest(str(doc.attempt_id), attempt_id):
		raise CallbackRejected("attempt_not_active")
	if doc.execution_id and doc.execution_id != execution_id:
		raise CallbackRejected("execution_mismatch")
	previous = doc.delivery_status
	if previous not in CALLBACK_FROM or (outcome == "unknown" and previous == "unknown"):
		if previous in CALLBACK_RESULTS[outcome]:
			return CallbackResult(False, previous, previous)
		raise CallbackRejected("stale_transition")
	now = _now()
	doc.lease_until = None
	if not doc.execution_id:
		doc.execution_id = execution_id
	if outcome == "delivered":
		doc.delivery_status = "delivered"
		doc.completion_at = now
		doc.last_error = None
		doc.next_retry_at = None
		_save(doc)
	elif outcome == "retryable_failure":
		_retry_or_dead_letter(doc, "callback_retryable_failure", now)
	elif outcome == "permanent_failure":
		_dead_letter(doc, "callback_permanent_failure")
	else:
		doc.delivery_status = "unknown"
		doc.last_error = "callback_unknown"
		_save(doc)
	return CallbackResult(True, previous, doc.delivery_status)
