"""Durable, deduplicated outbound event identity (AUTO-02 chunk b; docs/12 §4.1, OC-12).

Every deliverable event is one ``AI Event Delivery`` row whose name is its ``event_id``. Rows are
written in the SAME transaction as the change that caused them, from ``doc_events`` hooks (hooks.py):

* **Operation events** (``AI Operation`` ``on_update``): when a keyed mutating method's operation
  commits with its ``AI Operation Event`` rows (FND-02 ``journal.finalize``), each row is mirrored
  under the same ``event_id = sha256(operation ‖ event_type)``. FND-02's DocTypes and journal are
  unchanged; a committed operation is immutable, so delivery state lives on the mirror.
* **Native events** (``HD Ticket`` ``on_update``): a staff member resolving a ticket natively (Desk,
  REST v1/v2, ``frappe.client.set_value``, the Helpdesk agent UI) has no parent ``AI Operation``.
  ``event_id = sha256(JSON ["native", doctype, name, event_type, transition_ordinal])``; it is emitted
  only on a real transition INTO the "Resolved" status category, and the primary key on
  ``event_id`` is the race backstop (two concurrent resolves cannot both commit an event).

Delivery is never attempted inside the transaction: :func:`ai_call_center.delivery.enqueue_delivery`
registers an after-commit job, so a rolled-back change sends nothing.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import get_datetime, get_system_timezone, now_datetime

from ai_call_center import boundary, delivery, sessions
from ai_call_center.boundary import trusted_write

DELIVERY_DOCTYPE = "AI Event Delivery"
EVENT_SCHEMA_VERSION = 1
TICKET_DOCTYPE = "HD Ticket"
TICKET_RESOLVED = "ticket.resolved"
RESOLVED_CATEGORY = "Resolved"  # Helpdesk `HD Ticket Status.category` ("Resolved" and "Closed")
CONSENT_AUDIT_ACTION = "automation.event"
ENTITY_ID_PURPOSE: dict[str, str] = {
	"Contact": "event.entity_id.contact.v1",
	"Appointment": "event.entity_id.appointment.v1",
}
# Allowlist, not denylist: an entity type is hashed unless it is listed here as a type whose document
# names are known to carry no personal data. A new emitter (or a typo) therefore fails closed.
# ``HD Ticket`` is the only one today (native ``ticket.resolved``; names are ``TKT-<number>`` style).
ENTITY_ID_PASS_THROUGH = frozenset({"HD Ticket"})
ENTITY_ID_DEFAULT_PURPOSE = "event.entity_id.default.v1"
# Own purpose, so a correlation pseudonym never equals an entity pseudonym built from the same text.
CORRELATION_ID_PURPOSE = "event.correlation_id.v1"


def _checkpoint(name: str) -> None:
	"""Failure-injection / concurrency seam: a no-op in production, patched by tests only."""


def native_event_id(doctype: str, name: str, event_type: str, ordinal: int) -> str:
	raw = json.dumps(
		["native", doctype, name, event_type, ordinal], separators=(",", ":"), ensure_ascii=False
	)
	return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def rfc3339(value: Any) -> str:
	"""Frappe datetimes are naive system-time values; the wire form carries the offset."""
	moment: datetime = get_datetime(value)
	if moment.tzinfo is None:
		moment = moment.replace(tzinfo=ZoneInfo(get_system_timezone()))
	return moment.isoformat()


def wire_entity_id(entity_type: str | None, entity_id: str | None) -> str | None:
	"""Opaque ``entity_id`` for outbound payloads, for every entity type except the pass-through allowlist.

	Only the types in :data:`ENTITY_ID_PASS_THROUGH` (``HD Ticket``) keep their native document name.
	``Contact`` (``{first_name}-{customer}``) and ``Appointment`` (``APMT-{customer_name}-{####}``) embed
	customer/person names in their Frappe document names, and any other type is treated the same way
	because its names are not known to be free of personal data. Keyed HMAC-SHA256 with the per-site
	pepper lets a consumer correlate events for the same record without disclosing the native name.
	``Contact`` and ``Appointment`` keep their own purpose strings; every other unlisted type uses the
	default purpose and includes the entity type in the message, so two types never share a value.
	"""
	if not entity_id or entity_type in ENTITY_ID_PASS_THROUGH:
		return entity_id
	purpose = ENTITY_ID_PURPOSE.get(entity_type or "")
	if purpose:
		message = f"{purpose}:{entity_id}"
	else:
		message = f"{ENTITY_ID_DEFAULT_PURPOSE}:{entity_type or ''}:{entity_id}"
	return hmac.new(sessions._pepper(), message.encode("utf-8"), hashlib.sha256).hexdigest()


def wire_correlation_id(correlation_id: str | None) -> str | None:
	"""Opaque ``correlation_id`` for outbound payloads, whatever the client sent.

	The journal keeps the caller's ``X-Correlation-ID`` (``boundary`` checks only its shape and that it is
	not credential-shaped, so a name-like value is accepted). That raw value stays in the internal tables
	and never reaches the automation principal. Keyed HMAC-SHA256 with the per-site pepper and its own
	purpose string: deterministic, so every event of one call carries the same value and n8n can still
	group them, but not derivable or reversible without the pepper. Unlike ``entity_id`` there is no
	pass-through: no caller-chosen value is known to be free of personal data.
	"""
	if not correlation_id:
		return correlation_id
	message = f"{CORRELATION_ID_PURPOSE}:{correlation_id}"
	return hmac.new(sessions._pepper(), message.encode("utf-8"), hashlib.sha256).hexdigest()


def build_payload(
	*,
	event_id: str,
	event_type: str,
	operation_id: str | None,
	occurred_at: Any,
	correlation_id: str | None,
	entity_type: str | None,
	entity_id: str | None,
	metadata: dict[str, Any],
) -> str:
	"""Event v1 body (docs/12 §4): exactly these nine keys; ``operation_id`` is JSON null for native
	events (OC-16(a)). ``correlation_id`` and ``entity_id`` are the opaque wire forms
	(:func:`wire_correlation_id`, :func:`wire_entity_id`); the raw values stay on the row. Canonical JSON
	(sorted keys, compact, UTF-8) - these exact bytes are signed."""
	body = {
		"event_id": event_id,
		"event_type": event_type,
		"schema_version": EVENT_SCHEMA_VERSION,
		"operation_id": operation_id,
		"occurred_at": rfc3339(occurred_at),
		"correlation_id": wire_correlation_id(correlation_id),
		"entity_type": entity_type,
		"entity_id": wire_entity_id(entity_type, entity_id),
		"metadata": metadata,
	}
	return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def record_event(
	*,
	event_id: str,
	event_type: str,
	origin: str,
	operation: str | None,
	entity_type: str | None,
	entity_id: str | None,
	occurred_at: Any,
	correlation_id: str | None,
	metadata: dict[str, Any],
	transition_ordinal: int = 0,
	audit_actor: str | None = None,
) -> Any:
	"""Insert one ``AI Event Delivery`` row in the CURRENT transaction (no commit).

	A duplicate ``event_id`` raises (primary key) and fails the caller's transaction. A follow-up
	without recorded consent (E2E-23) is stored terminal (``dead_letter`` / ``consent_missing``), is
	never enqueued, and leaves one ``AI Action Log`` row in the same transaction.
	"""
	consented = delivery.has_consent(event_type, metadata)
	doc = frappe.get_doc(
		{
			"doctype": DELIVERY_DOCTYPE,
			"event_id": event_id,
			"event_type": event_type,
			"schema_version": EVENT_SCHEMA_VERSION,
			"origin": origin,
			"operation": operation,
			"entity_type": entity_type,
			"entity_id": entity_id,
			"transition_ordinal": transition_ordinal,
			"occurred_at": occurred_at,
			"correlation_id": correlation_id,
			"payload": build_payload(
				event_id=event_id,
				event_type=event_type,
				operation_id=operation,
				occurred_at=occurred_at,
				correlation_id=correlation_id,
				entity_type=entity_type,
				entity_id=entity_id,
				metadata=metadata,
			),
			"delivery_status": "pending" if consented else "dead_letter",
			"attempts": 0,
			"last_error": None if consented else delivery.CONSENT_MISSING,
		}
	)
	with trusted_write():
		doc.insert(ignore_permissions=True)
	if consented:
		delivery.enqueue_delivery(doc.name)
	else:
		boundary.log_action(
			action=CONSENT_AUDIT_ACTION,
			actor=audit_actor,
			result_code=delivery.CONSENT_MISSING,
			outcome="denied",
			reason=delivery.CONSENT_MISSING,
			target_doctype=DELIVERY_DOCTYPE,
			target_name=doc.name,
			correlation_id=correlation_id,
			details={"event_type": event_type, "origin": origin},
		)
	return doc


def _metadata(raw: Any) -> dict[str, Any]:
	if not raw:
		return {}
	value = json.loads(raw) if isinstance(raw, str) else raw
	return dict(value) if isinstance(value, dict) else {}


# --- doc_events hooks (hooks.py) ------------------------------------------------------------------


def on_operation_update(doc: Any, method: str | None = None) -> None:
	"""``AI Operation`` ``on_update``: mirror the committed operation's event rows (same transaction)."""
	if doc.status != "committed":
		return
	for row in doc.get("events") or []:
		if not row.event_id or frappe.db.exists(DELIVERY_DOCTYPE, row.event_id):
			continue
		record_event(
			event_id=row.event_id,
			event_type=row.event_type,
			origin="operation",
			operation=doc.name,
			entity_type=row.entity_type,
			entity_id=row.entity_id,
			occurred_at=row.occurred_at or now_datetime(),
			correlation_id=row.correlation_id,
			metadata=_metadata(row.metadata),
			audit_actor=doc.principal_id,
		)


def _status_category(status: str | None) -> str | None:
	if not status:
		return None
	return frappe.db.get_value("HD Ticket Status", status, "category")


def on_ticket_update(doc: Any, method: str | None = None) -> None:
	"""``HD Ticket`` ``on_update``: one ``ticket.resolved`` event per real transition into the
	"Resolved" status category, in the same transaction as the native change (OC-12)."""
	if frappe.flags.in_import:
		return  # Data Import: documented residual (docs/12 §4.1), no event
	req = boundary.current_request()
	if req is not None and req.spec is not None:
		return  # inside an authorized ai_call_center method: its published OC-13 events govern
	if not doc.has_value_changed("status"):
		return
	previous = doc.get_doc_before_save()
	# The category is derived from `status` itself: `status_category` is a permlevel-7 fetched field
	# that Frappe may reset for users without that level, so it is not a reliable transition signal.
	if _status_category(doc.status) != RESOLVED_CATEGORY:
		return
	if previous is not None and _status_category(previous.status) == RESOLVED_CATEGORY:
		return
	ordinal = (
		frappe.db.count(
			DELIVERY_DOCTYPE,
			{
				"origin": "native",
				"entity_type": doc.doctype,
				"entity_id": doc.name,
				"event_type": TICKET_RESOLVED,
			},
		)
		+ 1
	)
	record_event(
		event_id=native_event_id(doc.doctype, doc.name, TICKET_RESOLVED, ordinal),
		event_type=TICKET_RESOLVED,
		origin="native",
		operation=None,
		entity_type=doc.doctype,
		entity_id=doc.name,
		occurred_at=now_datetime(),
		correlation_id=uuid.uuid4().hex,
		metadata={"status": doc.status},
		transition_ordinal=ordinal,
	)
	_checkpoint("native_event_recorded")
