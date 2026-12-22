"""Azure Haven service catalogue (S3-1): spa treatments, dining outlets and the room-stay category.

The catalogue is one Python constant (the one data change a Council decision can make). Opening hours and
holidays stay native: the ``Appointment Booking Settings`` availability rows and the Holiday List. The native
``appointment_duration`` is the slot GRID step, not a treatment length; each treatment carries its own
length here. Prices are deliberately absent until the currency question is settled (plan D-01).

Names are copied verbatim from the website content (``content/site-data.mjs``, ``treatments`` and ``outlets``):
``&`` and the typographic apostrophe are kept, never ASCII-folded. They are display text only and never appear
in a slot ID.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass

import frappe
from frappe.utils import cint

from ai_call_center.boundary import InvalidRequest


@dataclass(frozen=True)
class Service:
	code: str
	name: str
	minutes: int


SPA_SERVICES: tuple[Service, ...] = (
	Service("sunrise-sound-bath", "Sunrise Sound Bath", 45),
	Service("blue-mountain-coffee-scrub", "Blue Mountain Coffee Scrub", 60),
	Service("sea-moss-body-wrap", "Sea Moss Body Wrap", 60),
	Service("bamboo-deep-tissue", "Bamboo Deep Tissue", 75),
	Service("salt-and-cedar-ritual", "Salt & Cedar Ritual", 90),
	Service("twilight-couples-massage", "Twilight Couples\u2019 Massage", 90),
)
BY_CODE: dict[str, Service] = {service.code: service for service in SPA_SERVICES}
MAX_MINUTES = 90  # the longest treatment; bounds the overlap window of the capacity query
# A staff-only choice (Appointment.staff_service_code). Never in BY_CODE, so the AI can neither offer nor book it.
# It holds a fixed 30 minutes and is otherwise treated like a row with no treatment.
OTHER_CODE = "other"
OTHER = Service("unassigned", "unassigned", 30)


def service(code: str) -> Service:
	"""The catalogue entry of ``code``; an unknown code is 400 ``service_code_unknown``."""
	found = BY_CODE.get(code)
	if found is None:
		raise InvalidRequest("service_code_unknown")
	return found


def legacy(code: str | None) -> Service:
	"""A row with no or an unknown ``ai_service_code`` (staff Desk rows, Hub ``consultation`` rows): it keeps
	the native grid duration, so it blocks only its own window and is never offered."""
	name = code or "unassigned"
	minutes = cint(frappe.get_cached_doc("Appointment Booking Settings").appointment_duration)
	return Service(name, name, minutes)


# --- rooms and dining requests (both are `ticket.create_ticket` requests, never Appointments) --------------
# Room codes and capacities are the website's suites (content/site-data.mjs `stays`: guests per room).
# The night limit is expected-records.md §2.


ROOM_CAPACITY: dict[str, int] = {
	"driftwood-studio": 1,
	"sea-grape-suite": 2,
	"mango-walk-villa": 5,
	"blue-mahoe-house": 8,
}
ROOM_CODES: frozenset[str] = frozenset(ROOM_CAPACITY)
ROOM_MAX_NIGHTS = 30


@dataclass(frozen=True)
class Outlet:
	code: str
	name: str
	hours: tuple[datetime.time, datetime.time] | None  # None: hours not published, any time is accepted


OUTLETS: tuple[Outlet, ...] = (
	Outlet("sorrel-and-sea-moss", "Sorrel & Sea Moss", None),
	Outlet("the-cascade", "The Cascade", (datetime.time(18, 0), datetime.time(22, 30))),
	Outlet("firefly-beach-kitchen", "Firefly Beach Kitchen", None),
)
OUTLET_BY_CODE: dict[str, Outlet] = {outlet.code: outlet for outlet in OUTLETS}
DINING_MAX_PARTY_SIZE = 12  # expected-records.md §2 (dining request block, 1-12)
REQUEST_CATEGORY = "booking"  # the only category that may carry a request block (expected-records.md §2)
