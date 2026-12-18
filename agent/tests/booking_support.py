"""Synthetic booking fixtures shared by the R5 tests (no real customers, no network)."""

from __future__ import annotations

from datetime import datetime, timedelta

from receptionist.frappe_client import FrappeClient
from receptionist.secrets import Secret
from tests.conftest import SESSION_TOKEN
from tests.contract_fake import LOCAL_TZ, FakeAppointment, FakeSessionState, FakeSite, FakeSlot

CONTACT = "CONT-SYN-0001"
OTHER_CONTACT = "CONT-SYN-0099"
DAY = "2026-12-02"
SERVICE = "sunrise-sound-bath"
ROOM_1 = "agent-pool"
OWN_APPOINTMENT = "APP-SEED-0001"
OWN_VERSION = "2026-11-30 09:00:00.000000"
OTHER_APPOINTMENT = "APP-SEED-0002"

FIND = "/api/method/ai_call_center.api.booking.find_slots"
GET_APPOINTMENTS = "/api/method/ai_call_center.api.booking.get_my_appointments"
PROPOSE = "/api/method/ai_call_center.api.booking.propose_booking"
CONFIRM = "/api/method/ai_call_center.api.booking.confirm_booking_choice"
BOOK = "/api/method/ai_call_center.api.booking.book"
RESCHEDULE = "/api/method/ai_call_center.api.booking.reschedule"
CANCEL = "/api/method/ai_call_center.api.booking.cancel"


def at(day: str, hour: int, minute: int = 0) -> datetime:
    year, month, dom = (int(part) for part in day.split("-"))
    return datetime(year, month, dom, hour, minute, tzinfo=LOCAL_TZ)


def slot(slot_id: str, day: str, hour: int, *, resource: str = ROOM_1) -> FakeSlot:
    start = at(day, hour)
    return FakeSlot(slot_id, SERVICE, resource, start, start + timedelta(minutes=30))


def seed_booking(site: FakeSite) -> None:
    """Slots on 2026-12-02 (local), the caller's own appointment on 2026-12-03 and another
    customer's appointment at 11:00."""
    for item in (
        slot("slot-20261202-0900-sunrise-sound-bath", DAY, 9),
        slot("slot-20261202-1400-sunrise-sound-bath", DAY, 14),
        slot("slot-20261202-1500-sunrise-sound-bath", DAY, 15),
        slot("slot-20261203-1000-sunrise-sound-bath", "2026-12-03", 10),
        # full: another customer holds the one place
        slot("slot-20261202-1100-sunrise-sound-bath", DAY, 11),
    ):
        site.slots[item.slot_id] = item
    site.appointments[OWN_APPOINTMENT] = FakeAppointment(
        OWN_APPOINTMENT, "slot-20261203-1000-sunrise-sound-bath", CONTACT, OWN_VERSION
    )
    site.appointments[OTHER_APPOINTMENT] = FakeAppointment(
        OTHER_APPOINTMENT,
        "slot-20261202-1100-sunrise-sound-bath",
        OTHER_CONTACT,
        "2026-11-30 09:30:00.000000",
    )


def verify(
    client: FrappeClient, site: FakeSite, *, token: str = SESSION_TOKEN, contact: str = CONTACT
) -> None:
    """Simulate R3's runtime after ``complete_verification`` (synthetic contact)."""
    site.sessions[token] = FakeSessionState(contact=contact, verified=True)
    client.session.set(Secret(token), verified_until=site.now + timedelta(minutes=15))
