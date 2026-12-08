"""Booking domain logic for the BOOK-03 tools (docs/12 §3 "BOOK-03 booking tools"; owner decisions B1-B5).

B1: capacity is ERPNext's NATIVE pooled capacity (``Appointment Booking Settings`` agent count). Every
Appointment write goes through the native ``Appointment`` controller (``doc.insert()``/``doc.save()``), so
``Appointment.check_if_latest`` -> ``lock_booking_capacity`` (``SELECT ... FOR UPDATE`` on the
``number_of_agents`` Singles row) serializes this tool with every other writer, and the native overlap
check (``validate_available_time_slot``) stays authoritative. Custom logic is limited to what native
cannot do:

* **Empty pool (B3):** native treats an empty agent list as unlimited; :func:`lock_capacity` takes the
  same native lock FIRST and refuses when the pool is empty.
* **Conflict classification:** the native ``ValidationError("Time slot is not available")`` and a
  MariaDB snapshot conflict / deadlock / lock timeout (``QueryDeadlockError``, error 1020 under
  ``innodb_snapshot_isolation=ON``; ``QueryTimeoutError``) become the retryable 409
  ``slot_no_longer_available`` (:func:`conflicts`) - never success, never a 500, nothing written.
* **Slot grid:** only slots on the configured grid are offered and accepted (:func:`offered`), so the
  native conservative off-grid refusal never hides free capacity.
* **Party:** the tool sets ``appointment_with = Customer`` and ``party`` itself (ERPNext would otherwise
  create a Lead, ``appointment.py:165-171``, ``:288-341``); a session without a verified Customer is
  refused.

Slot IDs are ``slot-YYYYMMDD-HHMM`` in the site (calendar) timezone. They are offers, not reservations:
every proposal and write re-resolves the slot from its ID on the server (never from client-supplied
times) and re-checks it.
"""

from __future__ import annotations

import datetime
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

import frappe
from frappe.model.document import Document
from frappe.utils import cint, date_diff, get_datetime, get_system_timezone, now_datetime, to_timedelta

from ai_call_center import confirmations
from ai_call_center.booking_guard import ai_booking_write
from ai_call_center.booking_setup import APPOINTMENT
from ai_call_center.boundary import BoundaryError, Conflict, InvalidRequest, NotFound, PolicyRefused
from ai_call_center.confirmations import ProposedAction, Slot

SETTINGS = "Appointment Booking Settings"
CUSTOMER = "Customer"
# The pilot's one bookable service on the native pool (docs/12 §3 "BOOK-03 booking tools"; defaults).
SERVICE_CODE = "consultation"
RESOURCE_ID = "agent-pool"
APPOINTMENT_LIST_LIMIT = 20
SLOT_ID_RE = re.compile(r"slot-(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
CAPACITY_ERROR = "Time slot is not available"  # erpnext/crm/doctype/appointment/appointment.py:163


class VersionConflict(Conflict):
	"""409: ``expected_version`` is not the appointment's current ``modified`` (compare-and-set)."""

	code = "version_conflict"


class SlotUnavailable(Conflict):
	"""409, retryable: the slot is full, no longer offered, or lost a concurrent race (call
	``find_slots`` again for alternatives)."""

	code = "slot_no_longer_available"
	retryable = True


class AppointmentInPast(PolicyRefused):
	"""403 ``rejected``, not retryable: the appointment's ``scheduled_time`` is at or before the site-local
	business clock, so the AI tools no longer reschedule or cancel it (owner decision 2026-12-02)."""

	code = "appointment_in_past"


# --- time ----------------------------------------------------------------------------------------


def timezone() -> str:
	"""The calendar timezone: the site's system timezone (``scheduled_time`` is naive site-local)."""
	return str(get_system_timezone())


def aware(moment: datetime.datetime) -> datetime.datetime:
	return moment.replace(tzinfo=ZoneInfo(timezone()))


def rfc3339(moment: datetime.datetime) -> str:
	return aware(moment).isoformat(timespec="seconds")


def settings() -> Any:
	return frappe.get_cached_doc(SETTINGS)


def duration() -> datetime.timedelta:
	return datetime.timedelta(minutes=cint(settings().appointment_duration))


def parse_slot_id(value: Any) -> datetime.datetime:
	"""``slot-YYYYMMDD-HHMM`` -> naive site-local start; anything else is 400 ``slot_id_invalid``."""
	match = SLOT_ID_RE.fullmatch(value) if isinstance(value, str) else None
	if not match:
		raise InvalidRequest("slot_id_invalid")
	try:
		return datetime.datetime(*(int(part) for part in match.groups()))
	except ValueError:
		raise InvalidRequest("slot_id_invalid") from None


def parse_local_date(value: Any) -> datetime.date:
	if not isinstance(value, str) or not DATE_RE.fullmatch(value):
		raise InvalidRequest("local_date_invalid")
	try:
		return datetime.date.fromisoformat(value)
	except ValueError:
		raise InvalidRequest("local_date_invalid") from None


def slot_id_for(start: datetime.datetime) -> str:
	return f"slot-{start:%Y%m%d-%H%M}"


@dataclass(frozen=True)
class ResolvedSlot:
	"""A slot resolved on the server from its ID (never from client-supplied times)."""

	slot_id: str
	start: datetime.datetime  # naive, site-local
	end: datetime.datetime

	def for_confirmation(self) -> Slot:
		return Slot(self.slot_id, aware(self.start), aware(self.end), RESOURCE_ID)

	def as_offer(self, expires_at: datetime.datetime) -> dict[str, Any]:
		return {
			"slot_id": self.slot_id,
			"service_code": SERVICE_CODE,
			"resource_id": RESOURCE_ID,
			"starts_at": rfc3339(self.start),
			"ends_at": rfc3339(self.end),
			"expires_at": rfc3339(expires_at),
		}


# --- the configured slot grid -----------------------------------------------------------------------


def grid_starts(day: datetime.date) -> list[datetime.datetime]:
	"""Slot starts of ``day`` on the configured grid: each availability row of the weekday, from its
	``from_time`` in steps of the appointment duration, ending within the row."""
	step = duration()
	if step <= datetime.timedelta(0):
		return []
	midnight = datetime.datetime.combine(day, datetime.time())
	starts: set[datetime.datetime] = set()
	for row in settings().availability_of_slots:
		if row.day_of_week != WEEKDAYS[day.weekday()]:
			continue
		start, end = midnight + to_timedelta(row.from_time), midnight + to_timedelta(row.to_time)
		while start + step <= end:
			starts.add(start)
			start += step
	return sorted(starts)


def offered(start: datetime.datetime, now: datetime.datetime | None = None) -> bool:
	"""Whether ``start`` is a slot the tools may offer now: scheduling enabled, in the future, within
	the advance window, not a holiday and on the configured grid (the native ``validate_schedule``
	rules, ``appointment.py:67-141``, plus the grid)."""
	from erpnext.setup.doctype.holiday_list.holiday_list import is_holiday

	config = settings()
	now = now or now_datetime()
	if not cint(config.enable_scheduling) or start <= now:
		return False
	advance = cint(config.advance_booking_days)
	if advance and date_diff(start, now) > advance:
		return False
	if not config.holiday_list or is_holiday(config.holiday_list, start.date()):
		return False
	return start in grid_starts(start.date())


def resolve_slot(slot_id: str) -> ResolvedSlot:
	start = parse_slot_id(slot_id)
	if not offered(start):
		raise SlotUnavailable("slot_not_offered")
	return ResolvedSlot(slot_id_for(start), start, start + duration())


# --- capacity (native) ---------------------------------------------------------------------------------


def capacity() -> int:
	"""Current native capacity (non-locking read; availability display only)."""
	return cint(frappe.db.get_single_value(SETTINGS, "number_of_agents", cache=False))


def lock_capacity(*, refuse_empty: bool = True) -> int:
	"""Take the native capacity lock (the same ``FOR UPDATE`` row every Appointment write locks first,
	``appointment.py:49-53``, ``:424-428``) and, for book/reschedule, refuse an empty pool (B3): natively
	an empty agent list means unlimited bookings."""
	from erpnext.crm.doctype.appointment.appointment import lock_booking_capacity

	agents = cint(lock_booking_capacity())
	if refuse_empty and agents <= 0:
		raise PolicyRefused("booking_capacity_empty")
	return agents


def booked(start: datetime.datetime, *, exclude: str | None = None, for_update: bool = False) -> int:
	"""Open appointments overlapping ``start`` (the native count, ``appointment.py:440-462``)."""
	from erpnext.crm.doctype.appointment.appointment import count_overlapping_appointments

	minutes = cint(settings().appointment_duration)
	return count_overlapping_appointments(start, minutes, exclude_appointment=exclude, for_update=for_update)


def available_slots(day: datetime.date) -> list[ResolvedSlot]:
	"""Free offered slots of ``day`` (availability only: no customer, booking or agent data). An empty
	pool offers nothing (B3)."""
	agents = capacity()
	if agents <= 0:
		return []
	now = now_datetime()
	step = duration()
	return [
		ResolvedSlot(slot_id_for(start), start, start + step)
		for start in grid_starts(day)
		if offered(start, now) and booked(start) < agents
	]


def require_free(slot: ResolvedSlot, agents: int, *, exclude: str | None = None) -> None:
	"""Structured pre-check under the capacity lock; the native check still runs and stays authoritative."""
	if booked(slot.start, exclude=exclude, for_update=True) >= agents:
		raise SlotUnavailable("slot_capacity_full")


def require_available(slot: ResolvedSlot, *, exclude: str | None = None) -> None:
	"""Proposal-time check (no lock): refuse an empty pool or a slot that is already full."""
	agents = capacity()
	if agents <= 0:
		raise PolicyRefused("booking_capacity_empty")
	if booked(slot.start, exclude=exclude) >= agents:
		raise SlotUnavailable("slot_capacity_full")


def _is_capacity_error(exc: BaseException) -> bool:
	message = str(exc)
	return CAPACITY_ERROR in message or frappe._(CAPACITY_ERROR) in message


@contextmanager
def conflicts() -> Iterator[None]:
	"""Map the native capacity refusal and database concurrency conflicts to the retryable 409
	``slot_no_longer_available``. The request then rolls back completely (claim, confirmation
	consumption and any partial Appointment/Event/ToDo rows)."""
	try:
		yield
	except BoundaryError:
		raise
	except frappe.QueryDeadlockError, frappe.QueryTimeoutError:
		frappe.clear_messages()
		raise SlotUnavailable("booking_concurrent_conflict") from None
	except frappe.ValidationError as exc:
		if not _is_capacity_error(exc):
			raise
		frappe.clear_messages()
		raise SlotUnavailable("slot_capacity_full") from None


# --- the verified customer and their appointments ----------------------------------------------------


def session_party(session: Document) -> tuple[str, str]:
	"""(verified Contact, verified Customer) of a verified session; no Customer -> refused (the tool
	never lets ERPNext create a Lead)."""
	contact, customer = session.get("verified_contact"), session.get("verified_customer")
	if not contact:
		raise PolicyRefused("verification_required")
	if not customer or not frappe.db.exists(CUSTOMER, customer):
		raise PolicyRefused("customer_not_linked")
	return str(contact), str(customer)


def _customer_email(contact: str, customer: str) -> str:
	email = frappe.db.get_value("Contact", contact, "email_id") or frappe.db.get_value(
		CUSTOMER, customer, "email_id"
	)
	if not email:
		raise PolicyRefused("customer_email_missing")  # Appointment.customer_email is mandatory
	return str(email)


def owned_appointment(name: str, customer: str, *, for_update: bool = False) -> Document:
	"""The verified customer's own appointment; a missing and another customer's appointment are refused
	identically (404 ``appointment_not_found``, no existence leak)."""
	row = frappe.db.get_value(
		APPOINTMENT, name, ["name", "appointment_with", "party"], as_dict=True, for_update=for_update
	)
	if not row or row.appointment_with != CUSTOMER or row.party != customer:
		raise NotFound("appointment_not_found")
	return frappe.get_doc(APPOINTMENT, row.name)


def require_open(doc: Document) -> None:
	if doc.status != "Open":
		raise PolicyRefused("appointment_not_open")


def require_future(doc: Document) -> None:
	"""The appointment has not started: ``scheduled_time`` (naive site-local) is strictly after
	``now_datetime()`` (the same site-local business clock as the slot checks). An appointment at or before
	now - including one that has just started - is past. Checked at propose time and again at execution,
	after ownership and ``Open`` status, so a confirmation issued earlier is refused once the time passed."""
	if get_datetime(doc.scheduled_time) <= now_datetime():
		raise AppointmentInPast("appointment_in_past")


def version_of(doc: Document) -> str:
	return confirmations.normalise_version(get_datetime(doc.modified))


def check_version(doc: Document, expected_version: str) -> str:
	"""Compare-and-set on ``modified`` (docs/12 §2 ``expected_version``)."""
	current = version_of(doc)
	if confirmations.normalise_version(expected_version) != current:
		raise VersionConflict("version_mismatch")
	return current


def current_slot(doc: Document) -> ResolvedSlot:
	start = get_datetime(doc.scheduled_time)
	return ResolvedSlot(slot_id_for(start), start, start + duration())


def upcoming_appointments(
	customer: str,
	*,
	date: datetime.date | None = None,
	limit: int | None = None,
) -> tuple[list[dict[str, Any]], bool]:
	"""The verified customer's upcoming Open appointments, ordered soonest first."""
	page_limit = APPOINTMENT_LIST_LIMIT if limit is None else limit
	filters: list[Any] = [
		["appointment_with", "=", CUSTOMER],
		["party", "=", customer],
		["status", "=", "Open"],
		["scheduled_time", ">", now_datetime()],
	]
	if date is not None:
		day_start = datetime.datetime.combine(date, datetime.time.min)
		try:
			day_end = day_start + datetime.timedelta(days=1)
		except OverflowError:
			raise InvalidRequest("local_date_invalid") from None
		filters.append(["scheduled_time", ">=", day_start])
		filters.append(["scheduled_time", "<", day_end])
	rows = frappe.get_all(
		APPOINTMENT,
		filters=filters,
		fields=["name", "scheduled_time", "ai_service_code", "modified"],
		order_by="scheduled_time asc",
		limit_page_length=page_limit + 1,
	)
	truncated = len(rows) > page_limit
	items = [
		{
			"appointment_id": str(row.name),
			"starts_at": rfc3339(get_datetime(row.scheduled_time)),
			"service_code": str(row.ai_service_code or SERVICE_CODE),
			"version": confirmations.normalise_version(get_datetime(row.modified)),
		}
		for row in rows[:page_limit]
	]
	return items, truncated


# --- proposed actions (always built from server-resolved data) ----------------------------------------


def proposed_book(slot: ResolvedSlot) -> ProposedAction:
	return ProposedAction("book", service_code=SERVICE_CODE, slot=slot.for_confirmation())


def proposed_reschedule(doc: Document, slot: ResolvedSlot) -> ProposedAction:
	return ProposedAction(
		"reschedule",
		service_code=SERVICE_CODE,
		slot=slot.for_confirmation(),
		target_appointment=doc.name,
		expected_version=version_of(doc),
	)


def proposed_cancel(doc: Document) -> ProposedAction:
	return ProposedAction("cancel", target_appointment=doc.name, expected_version=version_of(doc))


def summary(action: str, slot: ResolvedSlot) -> str:
	"""Display text of a proposal: action, service and local time only (no customer data)."""
	verb = {"book": "Book", "reschedule": "Move the appointment to", "cancel": "Cancel the appointment on"}
	return f"{verb[action]} {SERVICE_CODE} {slot.start:%Y-%m-%d %H:%M}-{slot.end:%H:%M} ({timezone()})"


# --- native writes (through the Appointment controller) ------------------------------------------------


def insert_appointment(slot: ResolvedSlot, *, contact: str, customer: str, operation: str) -> Document:
	doc = frappe.get_doc(
		{
			"doctype": APPOINTMENT,
			"scheduled_time": slot.start,
			"status": "Open",
			"customer_name": frappe.db.get_value(CUSTOMER, customer, "customer_name") or customer,
			"customer_email": _customer_email(contact, customer),
			"appointment_with": CUSTOMER,
			"party": customer,
			"ai_service_code": SERVICE_CODE,
			"ai_resource": RESOURCE_ID,
			"ai_operation": operation,
			"ai_last_operation": operation,
		}
	)
	with ai_booking_write():
		doc.insert(ignore_permissions=True)  # native controller: capacity lock, overlap check, Event
	return doc


def move_appointment(doc: Document, slot: ResolvedSlot, *, operation: str) -> Document:
	doc.scheduled_time = slot.start
	doc.ai_last_operation = operation
	with ai_booking_write():
		doc.save(ignore_permissions=True)  # native: capacity re-check, Event moved (appointment.py:261-267)
	return doc


def cancel_appointment(doc: Document, *, reason: str, operation: str) -> Document:
	"""Cancel = native status ``Closed`` (B5): frees the capacity; the Appointment, its Event and ToDo
	stay (closed natively, ``appointment.py:269-286``); ``ai_cancelled_at`` marks it cancelled (OC-6)."""
	doc.status = "Closed"
	doc.ai_cancelled_at = now_datetime()
	doc.ai_cancel_reason = reason
	doc.ai_last_operation = operation
	with ai_booking_write():
		doc.save(ignore_permissions=True)
	return doc
