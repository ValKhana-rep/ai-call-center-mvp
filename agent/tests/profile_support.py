"""Synthetic profile fixtures shared by the R8 profile tests (no real customers, no network)."""

from __future__ import annotations

from receptionist.frappe_client import FrappeClient
from tests.booking_support import CONTACT, OTHER_CONTACT, verify
from tests.conftest import SESSION_TOKEN
from tests.contract_fake import FakeProfile, FakeSite, FakeTicket

CUSTOMER = "Demo Clinic - Patient A"
OTHER_CUSTOMER = "Demo Clinic - Patient B"
DISPLAY_NAME = "Synthetic"
LAST_NAME = "Caller-Surname"
EMAIL_ID = "caller.synthetic@example.test"
PHONE = "+1-876-555-0100"
OTHER_EMAIL_ID = "other.synthetic@example.test"
OTHER_PHONE = "+1-876-555-0199"

GET_PROFILE = "/api/method/ai_call_center.api.customer.get_my_profile"
UPDATE_PROFILE = "/api/method/ai_call_center.api.customer.update_profile_field"


def seed_profile(site: FakeSite, *, contact_preference: str = "") -> FakeProfile:
    """Seed the verified Contact's synthetic profile plus another Contact and history rows."""
    own = site.add_profile(
        CONTACT,
        customer_id=CUSTOMER,
        display_name=DISPLAY_NAME,
        contact_preference=contact_preference,
        email_id=EMAIL_ID,
        phone=PHONE,
        last_name=LAST_NAME,
    )
    site.add_profile(
        OTHER_CONTACT,
        customer_id=OTHER_CUSTOMER,
        display_name="Other",
        contact_preference="Phone",
        email_id=OTHER_EMAIL_ID,
        phone=OTHER_PHONE,
        last_name="Other-Surname",
    )
    if not site.tickets:
        site.tickets.append(
            FakeTicket("HD-00001", "general", "Own issue", "Own summary", "Medium", CONTACT)
        )
        site.tickets.append(
            FakeTicket(
                "HD-00002", "general", "Other issue", "Other summary", "Medium", OTHER_CONTACT
            )
        )
    return own


def verify_profile(
    client: FrappeClient, site: FakeSite, *, token: str = SESSION_TOKEN, contact: str = CONTACT
) -> FakeProfile:
    prof = seed_profile(site)
    verify(client, site, token=token, contact=contact)
    return prof
