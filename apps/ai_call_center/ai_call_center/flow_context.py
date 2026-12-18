"""The fixed ``ticket_context`` response for the Flow assistant (FLOW-PARITY-DESIGN §2.1, O-1 = (b) + (B1)).

Pure: no Frappe import, so the root suite tests the withhold rules and the key set directly. The caller
(``management_read.ticket_context_read``) performs every read and passes the results in. The caller also decides
which reads happen: the booking query runs only when the customer is verified (CTX-12), so :func:`assemble` only
formats and withholds.

Nothing returned here is a customer name, contact, phone, e-mail, address, subject, appointment id or version, or any
other ticket's id, count or flag. ``FLOW_RESULT_FIELDS[TICKET_CONTEXT]`` (T17) is :data:`KEYS`.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

TICKET_CONTEXT = "ticket_context"
KEYS: tuple[str, ...] = (
	"ticket_id",
	"customer_on_file",
	"contact_preference",
	"last_ticket_activity_on",
	"next_appointment",
	"as_of",
)
NEXT_APPOINTMENT_KEYS: tuple[str, ...] = ("starts_at", "service_code")
# A closed anchor unlocks nothing (§2.1 step 3). Any other status category is treated as open.
CLOSED_STATUS_CATEGORIES = frozenset({"Resolved", "Closed"})


def withheld(ticket_id: str, as_of: str) -> dict[str, Any]:
	"""The withheld shape: the same keys as a served result, with no context. It has no reason code."""
	return {
		"ticket_id": ticket_id,
		"customer_on_file": False,
		"contact_preference": None,
		"last_ticket_activity_on": None,
		"next_appointment": None,
		"as_of": as_of,
	}


def minute_precision(starts_at_rfc3339: str) -> str:
	"""Drop the seconds of a second-precision RFC 3339 timestamp (``...T10:30:45+00:00`` -> ``...T10:30+00:00``)."""
	if len(starts_at_rfc3339) < 19 or starts_at_rfc3339[16] != ":":
		raise ValueError("flow_context: expected an RFC 3339 timestamp with seconds")
	return starts_at_rfc3339[:16] + starts_at_rfc3339[19:]


def assemble(
	*,
	ticket_id: str,
	as_of: str,
	status_category: str | None,
	customer_verified: bool,
	last_activity_on: str | None,
	contact_verified: bool,
	contact_preference: str | None,
	preferences: Iterable[str],
	next_starts_at: str | None,
	next_service_code: str | None,
	approved_service_codes: frozenset[str],
) -> dict[str, Any]:
	"""The served or withheld result for one authorized anchor.

	``customer_verified`` is the outcome of ``flow_verified.verified_customer`` and ``contact_verified`` of
	``flow_verified.verified_contact``. A closed anchor, or an unverified customer, gives the withheld shape for
	every field (CTX-10, FA-22). ``contact_preference`` is kept only when the contact is verified and the value is in
	``preferences`` (``profile.PREFERENCES``). ``next_service_code`` is returned only when it equals
	``approved_service_codes`` (CTX-10).
	"""
	if status_category in CLOSED_STATUS_CATEGORIES or not customer_verified:
		return withheld(ticket_id, as_of)
	allowed = tuple(preferences)
	preference = contact_preference if contact_verified and contact_preference in allowed else None
	next_appointment: dict[str, Any] | None = None
	if next_starts_at is not None:
		service = next_service_code if next_service_code in approved_service_codes else None
		next_appointment = {"starts_at": minute_precision(next_starts_at), "service_code": service}
	return {
		"ticket_id": ticket_id,
		"customer_on_file": True,
		"contact_preference": preference,
		"last_ticket_activity_on": last_activity_on,
		"next_appointment": next_appointment,
		"as_of": as_of,
	}
