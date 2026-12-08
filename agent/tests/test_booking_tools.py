"""R5 (a)-(d): booking tools, the runtime confirmation component and the contract fake's
booking rows. Assertions on tool results and on what reached the fake, never on model prose."""

from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
from datetime import timedelta
from typing import Any

import httpx2
import pytest

from receptionist.booking import (
    PROPOSAL_MESSAGE,
    UNVERIFIED_SLOTS_MESSAGE,
    BookingRuntime,
    RuntimeConfirmation,
)
from receptionist.config import ApiCredential
from receptionist.contract import CLIENT_CODES, ERROR_CODES, SETTLING_CODES, UNCERTAIN_MESSAGE
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.secrets import Secret
from receptionist.tools import KeyLedger
from tests.booking_support import (
    BOOK,
    CANCEL,
    CONFIRM,
    CONTACT,
    DAY,
    FIND,
    OTHER_APPOINTMENT,
    OTHER_CONTACT,
    OWN_APPOINTMENT,
    OWN_VERSION,
    PROPOSE,
    RESCHEDULE,
    SERVICE,
    at,
    seed_booking,
    verify,
)
from tests.booking_support import slot as booking_slot
from tests.conftest import BASE_URL, CONFIRMATION_MARKER, SESSION_TOKEN
from tests.contract_fake import FakeAppointment, FakeSessionState, FakeSite
from tests.wire_support import Hold, held_clients


@pytest.fixture
def runtime(site: FakeSite, client: FrappeClient, trusted: FrappeClient) -> BookingRuntime:
    seed_booking(site)
    return BookingRuntime(client, KeyLedger(), trusted, clock=lambda: site.now)


def loads(text: str) -> dict[str, Any]:
    result: dict[str, Any] = json.loads(text)
    return result


def refusal(code: str) -> dict[str, Any]:
    return {
        "status": "rejected",
        "code": code,
        "retryable": ERROR_CODES[code].retryable if code in ERROR_CODES else False,
        "message": ERROR_CODES[code].model_message if code in ERROR_CODES else CLIENT_CODES[code],
    }


def paths(site: FakeSite) -> list[str]:
    return [r.path for r in site.requests]


async def propose_and_confirm(runtime: BookingRuntime, **args: str) -> dict[str, Any]:
    result = loads(await runtime.tools.propose_booking(**args))
    assert result["status"] == "committed", result
    confirmation = runtime.confirmation
    assert confirmation is not None
    view = confirmation.pending()
    assert view is not None
    assert await confirmation.record(view.ref, approved=True) == "confirmed"
    return result


def only_confirmation(site: FakeSite) -> str:
    (confirmation_token,) = site.confirmations
    return confirmation_token


# --- (a)/(c) find_slots: availability only, anonymous included (OC-21) ----------------------


async def test_anonymous_find_slots_returns_availability_only(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    result = loads(await runtime.tools.find_slots(SERVICE, DAY))
    assert result["status"] == "ok"
    assert result["message"] == UNVERIFIED_SLOTS_MESSAGE
    assert result["data"]["timezone"] == "America/Jamaica"
    assert [s["slot_id"] for s in result["data"]["slots"]] == [
        "slot-20261202-0900",
        "slot-20261202-1400",
        "slot-20261202-1500",
    ]
    for item in result["data"]["slots"]:
        assert set(item) == {"slot_id", "starts_at", "ends_at", "resource_id"}
    assert result["data"]["slots"][1]["starts_at"] == "2026-12-02T14:00:00-05:00"
    # The fake's raw answer carries no customer or booking data either (OC-21).
    raw = await client.call("booking.find_slots", {"service_code": SERVICE, "local_date": DAY})
    raw_text = json.dumps(raw.data)
    for item in raw.data["slots"]:
        assert set(item) == {
            "slot_id",
            "service_code",
            "resource_id",
            "starts_at",
            "ends_at",
            "expires_at",
        }
    for forbidden in (CONTACT, OTHER_CONTACT, OTHER_APPOINTMENT, OWN_APPOINTMENT, "customer"):
        assert forbidden not in raw_text
        assert forbidden not in json.dumps(result)
    assert paths(site) == [FIND, FIND]


async def test_fake_rejects_invalid_slot_id(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    outcome = await client.call(
        "booking.propose_booking", {"action": "book", "slot_id": "SLOT-1400"}
    )
    assert (outcome.http_status, outcome.code) == (400, "invalid_request")


async def test_find_slots_filters_and_full_slots(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    result = loads(await runtime.tools.find_slots(SERVICE, DAY, "agent-pool"))
    assert "message" not in result
    assert len(result["data"]["slots"]) == 3
    unknown = await client.call(
        "booking.find_slots",
        {"service_code": SERVICE, "local_date": DAY, "resource_id": "consultation-room-9"},
    )
    assert (unknown.http_status, unknown.code) == (400, "invalid_request")
    site.booking_capacity = 0  # B3: empty capacity is never offered
    result = loads(await runtime.tools.find_slots(SERVICE, DAY, "agent-pool"))
    assert result["data"]["slots"] == []


@pytest.mark.parametrize(
    ("service_code", "local_date"),
    [(SERVICE, "2026-13-01"), (SERVICE, "tomorrow"), (" ", DAY), (SERVICE, "2026-12-2")],
)
async def test_find_slots_invalid_arguments_are_not_sent(
    runtime: BookingRuntime, site: FakeSite, service_code: str, local_date: str
) -> None:
    result = loads(await runtime.tools.find_slots(service_code, local_date))
    assert result == refusal("invalid_arguments")
    assert site.requests == []


# --- (d) anonymous proposal: never sent, and refused if sent (OC-21) -------------------------


async def test_anonymous_propose_is_never_sent_and_refused_by_the_fake(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    result = loads(await runtime.tools.propose_booking("book", slot_id="slot-20261202-1400"))
    assert result == refusal("booking_verification_required")
    assert site.requests == []
    assert runtime.confirmation is not None and runtime.confirmation.pending() is None
    outcome = await client.call(
        "booking.propose_booking", {"action": "book", "slot_id": "slot-20261202-1400"}
    )
    assert (outcome.http_status, outcome.code) == (403, "policy_refused")
    assert site.confirmations == {}
    assert site.denials == [("booking.propose_booking", "unverified")]
    assert site.journal == {}


# --- (b)/(d) runtime confirmation: model text is never confirmation --------------------------


async def test_book_without_a_runtime_confirmation_sends_nothing(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    # "Yes, book it" in the conversation: the model calls book, nothing is sent.
    assert loads(await runtime.tools.book("slot-20261202-1400")) == refusal("confirmation_required")
    assert site.requests == []
    # Proposed but not confirmed through the runtime path: still nothing is sent.
    await runtime.tools.propose_booking("book", slot_id="slot-20261202-1400")
    assert loads(await runtime.tools.book("slot-20261202-1400")) == refusal("confirmation_required")
    assert paths(site) == [PROPOSE]
    assert site.appointments.keys() == {OWN_APPOINTMENT, OTHER_APPOINTMENT}
    # The fake also refuses a book with an unconfirmed confirmation.
    outcome = await client.call(
        "booking.book",
        {"slot_id": "slot-20261202-1400", "confirmation_token": only_confirmation(site)},
    )
    assert (outcome.http_status, outcome.code) == (403, "policy_refused")
    assert len(site.appointments) == 2


async def test_verified_booking_end_to_end(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient, trusted: FrappeClient
) -> None:
    verify(client, site)
    proposal = loads(await runtime.tools.propose_booking("book", slot_id="slot-20261202-1400"))
    assert proposal == {
        "status": "committed",
        "data": {
            "action": "book",
            "summary": "Book consultation 2026-12-02 14:00-14:30 (America/Jamaica)",
            "expires_at": "2026-12-01T10:05:00-05:00",
        },
        "message": PROPOSAL_MESSAGE,
    }
    confirmation = runtime.confirmation
    assert confirmation is not None
    view = confirmation.pending()
    assert view is not None and view.display_summary == proposal["data"]["summary"]
    assert CONFIRMATION_MARKER not in repr(view)
    assert await confirmation.record(view.ref, approved=True) == "confirmed"
    assert confirmation.pending() is None
    booked = loads(await runtime.tools.book("slot-20261202-1400"))
    assert booked == {
        "status": "committed",
        "data": {
            "appointment_id": "APP-00003",
            "version": "2026-12-01 10:00:01.000000",
            "starts_at": "2026-12-02T14:00:00-05:00",
            "ends_at": "2026-12-02T14:30:00-05:00",
            "appointment_status": "Open",  # book-03-3 `_appointment_result`
        },
    }
    appointment = site.appointments["APP-00003"]
    assert appointment.customer == CONTACT  # from the server-side session only
    assert appointment.assigned_to is None
    (conf,) = site.confirmations.values()
    assert conf.confirmed_by == "ai-trusted-runtime" and conf.consumed_at is not None
    assert paths(site) == [PROPOSE, CONFIRM, BOOK]
    # Who sent what: the confirmation went out under the trusted-runtime credential.
    principals = [r.headers["authorization"].split(":")[0] for r in site.requests]
    assert principals[1] != principals[0] == principals[2]
    assert {r.headers["x-ai-session"] for r in site.requests} == {SESSION_TOKEN}
    # Consumed: a second "book it" sends nothing.
    assert loads(await runtime.tools.book("slot-20261202-1400")) == refusal("confirmation_required")
    assert len(site.requests) == 3
    assert trusted.principal == "ai-trusted-runtime"


async def test_declined_choice_drops_the_proposal_without_a_request(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await runtime.tools.propose_booking("book", slot_id="slot-20261202-1400")
    assert runtime.confirmation is not None
    view = runtime.confirmation.pending()
    assert view is not None
    assert await runtime.confirmation.record(view.ref, approved=False) == "declined"
    assert runtime.confirmation.pending() is None
    assert loads(await runtime.tools.book("slot-20261202-1400")) == refusal("confirmation_required")
    assert paths(site) == [PROPOSE]


async def test_confirmation_for_slot_a_cannot_book_slot_b(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await propose_and_confirm(runtime, action="book", slot_id="slot-20261202-1400")
    assert loads(await runtime.tools.book("slot-20261202-0900")) == refusal("confirmation_required")
    assert paths(site) == [PROPOSE, CONFIRM]
    # Sent anyway (bypassing the tool layer): the fake checks the binding (E2E-34).
    outcome = await client.call(
        "booking.book",
        {"slot_id": "slot-20261202-0900", "confirmation_token": only_confirmation(site)},
    )
    assert (outcome.http_status, outcome.code) == (403, "policy_refused")
    assert ("booking.book", "confirmation") in site.denials
    assert len(site.appointments) == 2
    # The confirmation is still good for exactly slot A.
    assert loads(await runtime.tools.book("slot-20261202-1400"))["status"] == "committed"


async def test_changed_choice_needs_a_new_proposal_and_confirmation(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    confirmation = runtime.confirmation
    assert confirmation is not None
    await runtime.tools.propose_booking("book", slot_id="slot-20261202-1400")
    view_a = confirmation.pending()
    assert view_a is not None
    assert await confirmation.record(view_a.ref, approved=True) == "confirmed"
    # The caller changes their mind: the new proposal supersedes the confirmed one.
    await runtime.tools.propose_booking("book", slot_id="slot-20261202-0900")
    view_b = confirmation.pending()
    assert view_b is not None and view_b.ref != view_a.ref
    assert "09:00" in view_b.display_summary
    # A stale UI answer cannot confirm the new proposal.
    assert await confirmation.record(view_a.ref, approved=True) == "superseded"
    assert loads(await runtime.tools.book("slot-20261202-1400")) == refusal("confirmation_required")
    assert loads(await runtime.tools.book("slot-20261202-0900")) == refusal("confirmation_required")
    assert await confirmation.record(view_b.ref, approved=True) == "confirmed"
    assert loads(await runtime.tools.book("slot-20261202-0900"))["status"] == "committed"
    assert paths(site) == [PROPOSE, CONFIRM, PROPOSE, CONFIRM, BOOK]
    assert [a.slot_id for a in site.appointments.values()][-1] == "slot-20261202-0900"


async def test_a_failed_new_proposal_still_drops_the_earlier_choice(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await propose_and_confirm(runtime, action="book", slot_id="slot-20261202-1400")
    site.booking_capacity = 0
    result = loads(await runtime.tools.propose_booking("book", slot_id="slot-20261202-0900"))
    assert result == refusal("policy_refused")  # B3: booking_capacity_empty
    assert loads(await runtime.tools.book("slot-20261202-1400")) == refusal("confirmation_required")
    assert paths(site) == [PROPOSE, CONFIRM, PROPOSE]


async def test_expired_confirmation_is_refused(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await propose_and_confirm(runtime, action="book", slot_id="slot-20261202-1400")
    site.now += timedelta(minutes=5)
    assert loads(await runtime.tools.book("slot-20261202-1400")) == refusal("confirmation_required")
    assert paths(site) == [PROPOSE, CONFIRM]
    outcome = await client.call(
        "booking.book",
        {"slot_id": "slot-20261202-1400", "confirmation_token": only_confirmation(site)},
    )
    assert (outcome.http_status, outcome.code) == (403, "policy_refused")
    assert len(site.appointments) == 2


async def test_proposal_expired_before_the_customer_answered(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient, trusted: FrappeClient
) -> None:
    verify(client, site)
    await runtime.tools.propose_booking("book", slot_id="slot-20261202-1400")
    assert runtime.confirmation is not None
    view = runtime.confirmation.pending()
    assert view is not None
    site.now += timedelta(minutes=6)
    assert runtime.confirmation.pending() is None
    assert await runtime.confirmation.record(view.ref, approved=True) == "expired"
    assert paths(site) == [PROPOSE]
    # The fake refuses a late confirmation too.
    outcome = await trusted.call(
        "booking.confirm_booking_choice",
        {"confirmation_token": only_confirmation(site), "approved": True},
    )
    assert (outcome.http_status, outcome.code) == (403, "policy_refused")


async def test_consumed_confirmation_is_refused_by_the_fake(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    site.booking_capacity = 2
    await propose_and_confirm(runtime, action="book", slot_id="slot-20261202-1500")
    assert loads(await runtime.tools.book("slot-20261202-1500"))["status"] == "committed"
    # Same confirmation, new key: single use, even though the slot still has room.
    outcome = await client.call(
        "booking.book",
        {"slot_id": "slot-20261202-1500", "confirmation_token": only_confirmation(site)},
    )
    assert (outcome.http_status, outcome.code) == (403, "policy_refused")
    assert sum(a.slot_id == "slot-20261202-1500" for a in site.appointments.values()) == 1


async def test_confirmation_with_the_conversational_credential_is_refused(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await runtime.tools.propose_booking("book", slot_id="slot-20261202-1400")
    confirmation_token = only_confirmation(site)
    outcome = await client.call(
        "booking.confirm_booking_choice",
        {"confirmation_token": confirmation_token, "approved": True},
    )
    assert (outcome.http_status, outcome.code) == (403, "forbidden")
    assert site.confirmations[confirmation_token].confirmed_at is None
    outcome = await client.call(
        "booking.book", {"slot_id": "slot-20261202-1400", "confirmation_token": confirmation_token}
    )
    assert (outcome.http_status, outcome.code) == (403, "policy_refused")
    # The component itself refuses the conversational principal.
    with pytest.raises(ValueError, match="trusted-runtime"):
        RuntimeConfirmation(client, runtime.store)
    assert len(site.appointments) == 2


async def test_trusted_runtime_cannot_propose_or_book(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient, trusted: FrappeClient
) -> None:
    verify(client, site)
    for method, params in (
        ("booking.propose_booking", {"action": "book", "slot_id": "slot-20261202-1400"}),
        ("booking.book", {"slot_id": "slot-20261202-1400", "confirmation_token": "x"}),
        ("booking.find_slots", {"service_code": SERVICE, "local_date": DAY}),
    ):
        outcome = await trusted.call(method, params)
        assert (outcome.http_status, outcome.code) == (403, "forbidden"), method
    site.add_principal(
        "synthetic-agent-key", "synthetic-agent-secret", "agent@example.test", "Agent"
    )
    staff = ApiCredential("agent", Secret("synthetic-agent-key"), Secret("synthetic-agent-secret"))
    async with FrappeClient(BASE_URL, staff, transport=site.transport()) as other:
        outcome = await other.call(
            "booking.confirm_booking_choice", {"confirmation_token": "x", "approved": True}
        )
        assert (outcome.http_status, outcome.code) == (403, "forbidden")


async def test_confirmation_is_bound_to_session_and_contact(
    runtime: BookingRuntime,
    site: FakeSite,
    client: FrappeClient,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    verify(client, site)
    await runtime.tools.propose_booking("book", slot_id="slot-20261202-1400")
    confirmation_token = only_confirmation(site)
    other_session = SessionContext()
    async with (
        FrappeClient(
            BASE_URL, credential, session=other_session, transport=site.transport()
        ) as other,
        FrappeClient(
            BASE_URL, trusted_credential, session=other_session, transport=site.transport()
        ) as other_trusted,
    ):
        verify(other, site, token="MARKER-ai-session-token-2", contact=OTHER_CONTACT)
        outcome = await other_trusted.call(
            "booking.confirm_booking_choice",
            {"confirmation_token": confirmation_token, "approved": True},
        )
        assert (outcome.http_status, outcome.code) == (
            403,
            "policy_refused",
        )  # confirmation_not_found
        assert runtime.confirmation is not None
        view = runtime.confirmation.pending()
        assert view is not None
        assert await runtime.confirmation.record(view.ref, approved=True) == "confirmed"
        outcome = await other.call(
            "booking.book",
            {"slot_id": "slot-20261202-1400", "confirmation_token": confirmation_token},
        )
        assert (outcome.http_status, outcome.code) == (403, "policy_refused")
    assert len(site.appointments) == 2


@pytest.mark.parametrize(
    "args",
    [
        {"action": "book"},
        {"action": "book", "slot_id": "slot-20261202-1400", "appointment_id": OWN_APPOINTMENT},
        {
            "action": "reschedule",
            "slot_id": "slot-20261202-1400",
            "appointment_id": OWN_APPOINTMENT,
        },
        {"action": "cancel", "appointment_id": OWN_APPOINTMENT, "expected_version": OWN_VERSION},
        {
            "action": "cancel",
            "slot_id": "S",
            "appointment_id": "A",
            "expected_version": "V",
            "reason": "R",
        },
        {"action": "delete", "appointment_id": OWN_APPOINTMENT},
        {"action": "cancel", "appointment_id": "A", "expected_version": "V", "reason": "r" * 501},
    ],
)
async def test_malformed_proposals_are_not_sent(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient, args: dict[str, str]
) -> None:
    verify(client, site)
    assert loads(await runtime.tools.propose_booking(**args)) == refusal("invalid_arguments")
    assert site.requests == []


# --- (d) conflicts: stale version, full slot, races ------------------------------------------


async def test_stale_version_on_reschedule_is_a_conflict_never_success(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await propose_and_confirm(
        runtime,
        action="reschedule",
        slot_id="slot-20261202-1400",
        appointment_id=OWN_APPOINTMENT,
        expected_version=OWN_VERSION,
    )
    site.staff_edit(OWN_APPOINTMENT)  # changed by staff after the caller confirmed
    result = loads(
        await runtime.tools.reschedule(OWN_APPOINTMENT, "slot-20261202-1400", OWN_VERSION)
    )
    assert result == refusal("version_conflict")
    assert "offer to start again" in result["message"]
    appointment = site.appointments[OWN_APPOINTMENT]
    assert (appointment.slot_id, appointment.status) == ("slot-20261203-1000", "Open")
    # The stale proposal is gone: retrying needs a new proposal and confirmation.
    assert loads(
        await runtime.tools.reschedule(OWN_APPOINTMENT, "slot-20261202-1400", OWN_VERSION)
    ) == refusal("confirmation_required")
    assert paths(site) == [PROPOSE, CONFIRM, RESCHEDULE]
    new_version = site.appointments[OWN_APPOINTMENT].version
    await propose_and_confirm(
        runtime,
        action="reschedule",
        slot_id="slot-20261202-1400",
        appointment_id=OWN_APPOINTMENT,
        expected_version=new_version,
    )
    assert (
        loads(await runtime.tools.reschedule(OWN_APPOINTMENT, "slot-20261202-1400", new_version))[
            "status"
        ]
        == "committed"
    )


async def test_stale_version_on_cancel_and_on_proposal_is_a_conflict(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await propose_and_confirm(
        runtime,
        action="cancel",
        appointment_id=OWN_APPOINTMENT,
        expected_version=OWN_VERSION,
        reason="Synthetic reason",
    )
    site.staff_edit(OWN_APPOINTMENT)
    result = loads(await runtime.tools.cancel(OWN_APPOINTMENT, OWN_VERSION, "Synthetic reason"))
    assert result == refusal("version_conflict")
    assert site.appointments[OWN_APPOINTMENT].status == "Open"
    # Proposing against the stale version is refused up front.
    result = loads(
        await runtime.tools.propose_booking(
            "cancel",
            appointment_id=OWN_APPOINTMENT,
            expected_version=OWN_VERSION,
            reason="Synthetic reason",
        )
    )
    assert result == refusal("version_conflict")


async def test_reschedule_to_a_full_slot_keeps_the_original(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await propose_and_confirm(
        runtime,
        action="reschedule",
        slot_id="slot-20261202-1400",
        appointment_id=OWN_APPOINTMENT,
        expected_version=OWN_VERSION,
    )
    site.appointments["APP-TAKEN"] = FakeAppointment(
        "APP-TAKEN", "slot-20261202-1400", OTHER_CONTACT, "v"
    )
    result = loads(
        await runtime.tools.reschedule(OWN_APPOINTMENT, "slot-20261202-1400", OWN_VERSION)
    )
    assert result == refusal("slot_no_longer_available")
    assert "find_slots" in result["message"]
    alternatives = loads(await runtime.tools.find_slots(SERVICE, DAY))
    assert alternatives["status"] == "ok"
    assert any(slot["slot_id"] == "slot-20261202-0900" for slot in alternatives["data"]["slots"])
    appointment = site.appointments[OWN_APPOINTMENT]
    assert (appointment.slot_id, appointment.version) == ("slot-20261203-1000", OWN_VERSION)


async def test_cancel_confirmation_does_not_bind_reason(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await propose_and_confirm(
        runtime,
        action="cancel",
        appointment_id=OWN_APPOINTMENT,
        expected_version=OWN_VERSION,
        reason="Original reason",
    )
    result = await client.call(
        "booking.cancel",
        {
            "appointment_id": OWN_APPOINTMENT,
            "expected_version": OWN_VERSION,
            "reason": "Different reason",
            "confirmation_token": only_confirmation(site),
        },
        idempotency_key="synthetic-cancel-key",
    )
    assert result.status == "committed"
    assert site.appointments[OWN_APPOINTMENT].cancel_reason == "Different reason"


async def test_reschedule_and_cancel_with_confirmation(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await propose_and_confirm(
        runtime,
        action="reschedule",
        slot_id="slot-20261202-1400",
        appointment_id=OWN_APPOINTMENT,
        expected_version=OWN_VERSION,
    )
    moved = loads(
        await runtime.tools.reschedule(OWN_APPOINTMENT, "slot-20261202-1400", OWN_VERSION)
    )
    assert moved == {
        "status": "committed",
        "data": {
            "appointment_id": OWN_APPOINTMENT,
            "version": "2026-12-01 10:00:01.000000",
            "starts_at": "2026-12-02T14:00:00-05:00",
            "ends_at": "2026-12-02T14:30:00-05:00",
            "appointment_status": "Open",
        },
    }
    new_version = moved["data"]["version"]
    await propose_and_confirm(
        runtime,
        action="cancel",
        appointment_id=OWN_APPOINTMENT,
        expected_version=new_version,
        reason="Synthetic reason",
    )
    cancelled = loads(await runtime.tools.cancel(OWN_APPOINTMENT, new_version, "Synthetic reason"))
    assert cancelled == {
        "status": "committed",
        "data": {
            "appointment_id": OWN_APPOINTMENT,
            "version": "2026-12-01 10:00:02.000000",
            "starts_at": "2026-12-02T14:00:00-05:00",
            "ends_at": "2026-12-02T14:30:00-05:00",
            "appointment_status": "Closed",
            "cancelled": True,
        },
    }
    appointment = site.appointments[OWN_APPOINTMENT]  # closed, never deleted (OC-6, B4)
    assert appointment.status == "Closed" and appointment.ai_cancelled_at is not None
    assert appointment.cancel_reason == "Synthetic reason"
    assert paths(site) == [PROPOSE, CONFIRM, RESCHEDULE, PROPOSE, CONFIRM, CANCEL]


async def test_two_sessions_racing_for_the_last_place_book_exactly_once(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    seed_booking(site)
    async with AsyncExitStack() as stack:
        runtimes: list[BookingRuntime] = []
        for number, contact in enumerate(("CONT-SYN-0101", "CONT-SYN-0102", "CONT-SYN-0103")):
            context = SessionContext()
            conversational = await stack.enter_async_context(
                FrappeClient(BASE_URL, credential, session=context, transport=site.transport())
            )
            trusted = await stack.enter_async_context(
                FrappeClient(
                    BASE_URL, trusted_credential, session=context, transport=site.transport()
                )
            )
            verify(conversational, site, token=f"synthetic-race-session-{number}", contact=contact)
            runtime = BookingRuntime(conversational, KeyLedger(), trusted, clock=lambda: site.now)
            await propose_and_confirm(runtime, action="book", slot_id="slot-20261202-1400")
            runtimes.append(runtime)
        results = await asyncio.gather(*(r.tools.book("slot-20261202-1400") for r in runtimes))
    statuses = sorted(loads(r).get("code", loads(r)["status"]) for r in results)
    assert statuses == ["committed", "slot_no_longer_available", "slot_no_longer_available"]
    assert sum(a.slot_id == "slot-20261202-1400" for a in site.appointments.values()) == 1


async def test_pooled_capacity_is_never_overbooked(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    seed_booking(site)
    site.booking_capacity = 2
    async with AsyncExitStack() as stack:
        outcomes = []
        for number in range(3):
            context = SessionContext()
            conversational = await stack.enter_async_context(
                FrappeClient(BASE_URL, credential, session=context, transport=site.transport())
            )
            trusted = await stack.enter_async_context(
                FrappeClient(
                    BASE_URL, trusted_credential, session=context, transport=site.transport()
                )
            )
            verify(conversational, site, token=f"synthetic-pool-{number}", contact=f"C-{number}")
            runtime = BookingRuntime(conversational, KeyLedger(), trusted, clock=lambda: site.now)
            proposed = loads(
                await runtime.tools.propose_booking("book", slot_id="slot-20261202-0900")
            )
            if proposed["status"] != "committed":
                outcomes.append(proposed["code"])
                continue
            assert runtime.confirmation is not None
            view = runtime.confirmation.pending()
            assert view is not None
            await runtime.confirmation.record(view.ref, approved=True)
            outcomes.append(loads(await runtime.tools.book("slot-20261202-0900"))["status"])
    assert outcomes == ["committed", "committed", "slot_no_longer_available"]
    assert sum(a.slot_id == "slot-20261202-0900" for a in site.appointments.values()) == 2


# --- (d) uncertain outcomes, retries and replay -------------------------------------------------


async def test_unknown_booking_is_not_confirmed_and_the_retry_reuses_the_key(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await propose_and_confirm(runtime, action="book", slot_id="slot-20261202-1400")
    site.write_status = "unknown"
    first = loads(await runtime.tools.book("slot-20261202-1400"))
    assert first == {
        "status": "unknown",
        "message": UNCERTAIN_MESSAGE,
        "operation_id": "AIOP-00002",
    }
    site.write_status = "committed"
    site.now += timedelta(minutes=6)  # past the local expiry: the in-flight retry still goes out
    again = loads(await runtime.tools.book("slot-20261202-1400"))
    assert again["status"] == "unknown"  # server replays the still-open operation
    site.finalize_operations()
    final = loads(await runtime.tools.book("slot-20261202-1400"))
    assert final["status"] == "committed"
    assert final["data"]["appointment_id"] == "APP-00003"
    book_keys = {r.headers["idempotency-key"] for r in site.requests if r.path == BOOK}
    assert len(book_keys) == 1
    assert sum(a.slot_id == "slot-20261202-1400" for a in site.appointments.values()) == 1
    # Settled: further calls need a new proposal.
    assert loads(await runtime.tools.book("slot-20261202-1400")) == refusal("confirmation_required")


async def test_lost_responses_end_unknown_and_the_retry_replays_without_double_booking(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await propose_and_confirm(runtime, action="book", slot_id="slot-20261202-1400")
    site.fail_after.extend([httpx2.ReadTimeout("lost"), httpx2.ReadTimeout("lost")])
    first = loads(await runtime.tools.book("slot-20261202-1400"))
    assert first == {"status": "unknown", "message": UNCERTAIN_MESSAGE}
    final = loads(await runtime.tools.book("slot-20261202-1400"))
    assert final["status"] == "committed"
    book_keys = {r.headers["idempotency-key"] for r in site.requests if r.path == BOOK}
    assert len(book_keys) == 1
    assert sum(a.slot_id == "slot-20261202-1400" for a in site.appointments.values()) == 1


async def test_replay_after_verification_is_lost_returns_no_stored_result(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await propose_and_confirm(runtime, action="book", slot_id="slot-20261202-1400")
    site.write_status = "unknown"
    await runtime.tools.book("slot-20261202-1400")
    site.sessions[SESSION_TOKEN] = FakeSessionState(contact=CONTACT, verified=False)
    retry = loads(await runtime.tools.book("slot-20261202-1400"))
    assert retry == refusal("policy_refused")  # `_verified_session` before the journal
    assert "operation_id" not in retry and "data" not in retry


async def test_same_key_with_a_changed_slot_is_a_conflict(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await propose_and_confirm(runtime, action="book", slot_id="slot-20261202-1400")
    confirmation_token = only_confirmation(site)
    first = await client.call(
        "booking.book",
        {"slot_id": "slot-20261202-1400", "confirmation_token": confirmation_token},
        idempotency_key="synthetic-book-key",
    )
    assert first.status == "committed"
    replay = await client.call(
        "booking.book",
        {"slot_id": "slot-20261202-1400", "confirmation_token": confirmation_token},
        idempotency_key="synthetic-book-key",
    )
    assert (replay.status, replay.data) == ("committed", first.data)  # no second confirmation
    changed = await client.call(
        "booking.book",
        {"slot_id": "slot-20261202-0900", "confirmation_token": confirmation_token},
        idempotency_key="synthetic-book-key",
    )
    assert (changed.http_status, changed.code) == (409, "idempotency_conflict")
    assert sum(a.customer == CONTACT for a in site.appointments.values()) == 2


# --- (d) reserved fields never reach the fake ------------------------------------------------


async def test_the_fake_rejects_reserved_booking_fields(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    for method, params in (
        (
            "booking.propose_booking",
            {"action": "book", "slot_id": "slot-20261202-1400", "customer": "x"},
        ),
        (
            "booking.book",
            {"slot_id": "slot-20261202-1400", "confirmation_token": "c", "status": "Open"},
        ),
        (
            "booking.book",
            {"slot_id": "slot-20261202-1400", "confirmation_token": "c", "assigned_to": "x"},
        ),
        ("booking.confirm_booking_choice", {"confirmation_token": "c", "approved": "yes"}),
    ):
        outcome = await client.call(method, params)
        assert (outcome.http_status, outcome.code) in {(400, "invalid_request"), (403, "forbidden")}
    assert site.confirmations == {} and len(site.appointments) == 2


async def test_proposal_replay_reissues_secret_and_confirmation_is_unkeyed(
    site: FakeSite, client: FrappeClient, runtime: BookingRuntime
) -> None:
    verify(client, site)
    params = {"action": "book", "slot_id": "slot-20261202-1400"}
    first = await client.call("booking.propose_booking", params, idempotency_key="same-proposal")
    second = await client.call("booking.propose_booking", params, idempotency_key="same-proposal")
    first_token = first.data["confirmation_token"]
    second_token = second.data["confirmation_token"]
    assert isinstance(first_token, Secret) and isinstance(second_token, Secret)
    assert first_token.reveal() != second_token.reveal()
    assert site.confirmations[first_token.reveal()].revoked_at is not None  # confirmation_reissued
    assert first_token.reveal() not in repr(first)
    await propose_and_confirm(runtime, **params)
    confirmation_request = next(r for r in reversed(site.requests) if r.path == CONFIRM)
    assert "Idempotency-Key" not in confirmation_request.headers


async def test_proposal_action_mismatch_is_uncertain_and_never_confirmable(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    verify(client, site)
    original = client.call

    async def wrong_action(*args: Any, **kwargs: Any) -> Any:
        outcome = await original(*args, **kwargs)
        return replace(outcome, data={**outcome.data, "action": "cancel"})

    monkeypatch.setattr(client, "call", wrong_action)
    result = loads(await runtime.tools.propose_booking("book", slot_id="slot-20261202-1400"))
    assert result["status"] == "unknown"
    assert result["message"] == UNCERTAIN_MESSAGE
    assert runtime.confirmation is not None
    assert runtime.confirmation.pending() is None
    assert loads(await runtime.tools.book("slot-20261202-1400"))["code"] == "confirmation_required"


async def test_pending_booking_reuses_key_and_never_claims_success(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await propose_and_confirm(runtime, action="book", slot_id="slot-20261202-1400")
    site.write_status = "pending"
    first = loads(await runtime.tools.book("slot-20261202-1400"))
    second = loads(await runtime.tools.book("slot-20261202-1400"))
    for result in (first, second):
        assert result["status"] == "pending"
        assert result["message"] == UNCERTAIN_MESSAGE
        assert "data" not in result
    keys = [r.headers["idempotency-key"] for r in site.requests if r.path == BOOK]
    assert len(keys) == 2 and keys[0] == keys[1]


# --- R9: book-03-3 contract reconciliation ------------------------------------------------------


async def test_unknown_service_code_is_invalid_request(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    # `api/booking.py` find_slots: `service_code != booking.SERVICE_CODE` -> 400 invalid_request.
    outcome = await client.call(
        "booking.find_slots", {"service_code": "physiotherapy", "local_date": DAY}
    )
    assert (outcome.http_status, outcome.code) == (400, "invalid_request")
    result = loads(await runtime.tools.find_slots("physiotherapy", DAY))
    assert (result["status"], result["code"]) == ("rejected", "invalid_request")


async def test_slot_offers_expire_with_the_confirmation_ttl(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    outcome = await client.call("booking.find_slots", {"service_code": SERVICE, "local_date": DAY})
    assert {s["expires_at"] for s in outcome.data["slots"]} == {"2026-12-01T10:05:00-05:00"}
    assert {s["service_code"] for s in outcome.data["slots"]} == {SERVICE}


async def test_missing_and_foreign_appointments_are_identical_appointment_not_found(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    answers = []
    for appointment_id in (OTHER_APPOINTMENT, "APP-SEED-9999"):
        outcome = await client.call(
            "booking.propose_booking",
            {
                "action": "cancel",
                "appointment_id": appointment_id,
                "expected_version": "2026-11-30 09:30:00.000000",
                "reason": "Synthetic reason",
            },
            idempotency_key=f"k-{appointment_id}",
        )
        answers.append((outcome.http_status, outcome.code, outcome.retryable))
    # `booking.owned_appointment`: 404 `appointment_not_found`, no existence leak.
    assert answers == [(404, "appointment_not_found", False)] * 2
    assert site.confirmations == {}


async def test_closed_appointment_is_policy_refused(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    site.appointments[OWN_APPOINTMENT].status = "Closed"
    result = loads(
        await runtime.tools.propose_booking(
            "cancel", appointment_id=OWN_APPOINTMENT, expected_version=OWN_VERSION, reason="r"
        )
    )
    assert result == refusal("policy_refused")  # `booking.require_open`: appointment_not_open


async def test_past_appointment_is_refused_at_proposal_for_cancel_and_reschedule(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    # `booking.require_future` at propose time: an appointment at or before now is past, so the
    # proposal is refused 403 `appointment_in_past` and no confirmation is issued.
    site.now = at("2026-12-03", 10, 30)  # OWN_APPOINTMENT starts 2026-12-03 10:00
    verify(client, site)
    cancel = await runtime.tools.propose_booking(
        "cancel", appointment_id=OWN_APPOINTMENT, expected_version=OWN_VERSION, reason="r"
    )
    reschedule = await runtime.tools.propose_booking(
        "reschedule",
        slot_id="slot-20261202-1400",
        appointment_id=OWN_APPOINTMENT,
        expected_version=OWN_VERSION,
    )
    assert loads(cancel) == refusal("appointment_in_past")
    assert loads(reschedule) == refusal("appointment_in_past")
    assert site.confirmations == {}


async def test_cancel_refused_at_execution_once_the_appointment_has_started(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    # `booking.require_future` at execution: a confirmation issued while the appointment was
    # still ahead is refused once it has started; nothing is cancelled.
    site.now = at("2026-12-03", 9, 58)  # confirmed while the appointment is still ahead
    verify(client, site)
    await propose_and_confirm(
        runtime,
        action="cancel",
        appointment_id=OWN_APPOINTMENT,
        expected_version=OWN_VERSION,
        reason="Synthetic reason",
    )
    site.now = at("2026-12-03", 10, 0)  # the appointment starts now: it is past
    verify(client, site)  # the verification window is client-side: renew it at the new time
    result = loads(await runtime.tools.cancel(OWN_APPOINTMENT, OWN_VERSION, "Synthetic reason"))
    assert result == refusal("appointment_in_past")
    appointment = site.appointments[OWN_APPOINTMENT]
    assert appointment.status == "Open" and appointment.ai_cancelled_at is None
    assert paths(site)[-1] == CANCEL


async def test_reschedule_refused_at_execution_once_the_appointment_has_started(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    site.slots["slot-20261203-1100"] = booking_slot("slot-20261203-1100", "2026-12-03", 11)
    site.now = at("2026-12-03", 9, 58)  # confirmed while the appointment is still ahead
    verify(client, site)
    await propose_and_confirm(
        runtime,
        action="reschedule",
        slot_id="slot-20261203-1100",
        appointment_id=OWN_APPOINTMENT,
        expected_version=OWN_VERSION,
    )
    site.now = at("2026-12-03", 10, 0)  # the appointment starts now: it is past
    verify(client, site)  # the verification window is client-side: renew it at the new time
    result = loads(
        await runtime.tools.reschedule(OWN_APPOINTMENT, "slot-20261203-1100", OWN_VERSION)
    )
    assert result == refusal("appointment_in_past")
    assert site.appointments[OWN_APPOINTMENT].slot_id == "slot-20261203-1000"
    assert paths(site)[-1] == RESCHEDULE


def test_appointment_in_past_is_a_fixed_non_retryable_refusal_that_does_not_settle() -> None:
    # Classified like `appointment_not_found` and `not_found`: a definitive refusal, not retryable,
    # and not one of the settling codes (docs/12 §2.1; contract.py SETTLING_CODES).
    code = ERROR_CODES["appointment_in_past"]
    assert (code.http_status, code.status, code.retryable) == (403, "rejected", False)
    assert code.model_message == "That appointment has already passed."
    assert "appointment_in_past" not in SETTLING_CODES


async def test_empty_pool_is_refused_before_the_confirmation_is_checked(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await propose_and_confirm(runtime, action="book", slot_id="slot-20261202-1400")
    site.booking_capacity = 0
    # `api/booking.py` book: `lock_capacity()` first -> 403 policy_refused (B3).
    assert loads(await runtime.tools.book("slot-20261202-1400")) == refusal("policy_refused")
    assert site.confirmations[only_confirmation(site)].consumed_at is None


async def test_reschedule_to_the_same_slot_is_policy_refused(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    result = loads(
        await runtime.tools.propose_booking(
            "reschedule",
            slot_id="slot-20261203-1000",
            appointment_id=OWN_APPOINTMENT,
            expected_version=OWN_VERSION,
        )
    )
    assert result == refusal("policy_refused")  # slot_unchanged


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("2026-11-30 09:00:00", "committed"),  # normalised to `...:00.000000`
        ("2026-11-30T09:00:00", "committed"),
        ("2026-11-30 09:00:00+00:00", "invalid_request"),  # offset-aware: not a Frappe version
        ("not-a-version", "invalid_request"),
        ("2026-11-30 09:00:00." + "0" * 60, "invalid_request"),  # longer than 64
    ],
)
async def test_expected_version_is_normalised_like_the_server(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient, version: str, expected: str
) -> None:
    verify(client, site)
    outcome = await client.call(
        "booking.propose_booking",
        {
            "action": "cancel",
            "appointment_id": OWN_APPOINTMENT,
            "expected_version": version,
            "reason": "Synthetic reason",
        },
        idempotency_key="k-version",
    )
    assert (outcome.status if outcome.succeeded else outcome.code) == expected


async def test_agent_cancel_sends_its_own_reason_under_the_same_confirmation(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    # book-03-3 binds a cancel confirmation to appointment and version only
    # (`booking.proposed_cancel`); the reason is the cancel call's own.
    verify(client, site)
    await propose_and_confirm(
        runtime,
        action="cancel",
        appointment_id=OWN_APPOINTMENT,
        expected_version=OWN_VERSION,
        reason="Original reason",
    )
    result = loads(await runtime.tools.cancel(OWN_APPOINTMENT, OWN_VERSION, "Updated reason"))
    assert result["status"] == "committed"
    assert site.appointments[OWN_APPOINTMENT].cancel_reason == "Updated reason"
    assert site.requests[-1].params["reason"] == "Updated reason"
    # Appointment and version stay bound: another appointment needs a new proposal.
    assert paths(site) == [PROPOSE, CONFIRM, CANCEL]


async def test_lost_verification_revokes_outstanding_confirmations(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await propose_and_confirm(runtime, action="book", slot_id="slot-20261202-1400")
    token = only_confirmation(site)
    state = site.sessions[SESSION_TOKEN]
    state.state, state.verified = "verified", False
    refused = await client.call("booking.find_slots", {"service_code": SERVICE, "local_date": DAY})
    assert refused.succeeded  # availability needs no verification
    outcome = await client.call(
        "booking.book",
        {"slot_id": "slot-20261202-1400", "confirmation_token": token},
        idempotency_key="k-lost",
    )
    assert (outcome.http_status, outcome.code) == (403, "policy_refused")
    assert site.confirmations[token].revoked_at is not None  # verification_lost
    state.verified = True  # re-verified: the revoked confirmation stays unusable
    outcome = await client.call(
        "booking.book",
        {"slot_id": "slot-20261202-1400", "confirmation_token": token},
        idempotency_key="k-lost-2",
    )
    assert (outcome.http_status, outcome.code) == (403, "policy_refused")
    assert len(site.appointments) == 2


async def test_concurrent_decline_and_approve_are_serialized_per_proposal(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient, trusted: FrappeClient
) -> None:
    verify(client, site)
    await runtime.tools.propose_booking("book", slot_id="slot-20261202-1400")
    confirmation = runtime.confirmation
    assert confirmation is not None
    view = confirmation.pending()
    assert view is not None
    entered, release = asyncio.Event(), asyncio.Event()
    real_call = trusted.call

    async def held_call(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        await release.wait()
        return await real_call(*args, **kwargs)

    trusted.call = held_call  # type: ignore[method-assign]
    approve = asyncio.create_task(confirmation.record(view.ref, approved=True))
    await entered.wait()
    decline = asyncio.create_task(confirmation.record(view.ref, approved=False))
    await asyncio.sleep(0)  # the decline must now be waiting behind the approval in flight
    assert not decline.done()
    release.set()
    # One order only: the approval took effect, the later decline cannot undo or contradict it.
    assert [await approve, await decline] == ["confirmed", "confirmed"]
    assert sum(r.path == CONFIRM for r in site.requests) == 1
    assert loads(await runtime.tools.book("slot-20261202-1400"))["status"] == "committed"


async def test_a_new_proposal_never_replaces_one_whose_execution_is_unknown(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await propose_and_confirm(runtime, action="book", slot_id="slot-20261202-1400")
    site.write_status = "unknown"
    assert loads(await runtime.tools.book("slot-20261202-1400"))["status"] == "unknown"
    sent = len(site.requests)
    # Another proposal while the book outcome is open: no server call, the stored one stays.
    result = loads(await runtime.tools.propose_booking("book", slot_id="slot-20261202-1500"))
    assert result["status"] == "unknown"
    assert result["message"] == UNCERTAIN_MESSAGE
    assert len(site.requests) == sent
    # The original request and key can still be replayed to a final outcome.
    site.write_status = "committed"
    site.finalize_operations()
    final = loads(await runtime.tools.book("slot-20261202-1400"))
    assert final["status"] == "committed"
    assert len({r.headers["idempotency-key"] for r in site.requests if r.path == BOOK}) == 1
    assert sum(a.slot_id == "slot-20261202-1500" for a in site.appointments.values()) == 0


async def test_a_pending_first_booking_response_reserves_the_proposal_request_and_key(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    seed_booking(site)
    hold = Hold(site, ".booking.book")  # the fake books; the reply is still on the wire
    async with held_clients(site, credential, trusted_credential, client_hold=hold) as (
        client,
        trusted,
    ):
        runtime = BookingRuntime(client, KeyLedger(), trusted, clock=lambda: site.now)
        verify(client, site)
        await propose_and_confirm(runtime, action="book", slot_id="slot-20261202-1400")
        first = asyncio.create_task(runtime.tools.book("slot-20261202-1400"))
        await hold.entered.wait()
        sent = len(site.requests)
        again = await asyncio.wait_for(runtime.tools.book("slot-20261202-1400"), 2)
        assert loads(again)["status"] == "unknown"
        replacement = await asyncio.wait_for(
            runtime.tools.propose_booking("book", slot_id="slot-20261202-1500"), 2
        )
        assert loads(replacement)["status"] == "unknown"
        assert len(site.requests) == sent
        hold.release()
        assert loads(await first)["status"] == "committed"
        assert len({r.headers["idempotency-key"] for r in site.requests if r.path == BOOK}) == 1
        assert sum(a.slot_id == "slot-20261202-1500" for a in site.appointments.values()) == 0


async def test_a_lost_first_booking_response_is_replayed_with_the_same_request_and_key(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    seed_booking(site)
    hold = Hold(site, ".booking.book")
    async with held_clients(site, credential, trusted_credential, client_hold=hold) as (
        client,
        trusted,
    ):
        runtime = BookingRuntime(client, KeyLedger(), trusted, clock=lambda: site.now)
        verify(client, site)
        await propose_and_confirm(runtime, action="book", slot_id="slot-20261202-1400")
        site.write_status = "unknown"
        first = asyncio.create_task(runtime.tools.book("slot-20261202-1400"))
        await hold.entered.wait()
        hold.release()
        assert loads(await first)["status"] == "unknown"
        site.write_status = "committed"
        site.finalize_operations()
        final = loads(await runtime.tools.book("slot-20261202-1400"))
        assert final["status"] == "committed"  # not `confirmation_required`
        assert len({r.headers["idempotency-key"] for r in site.requests if r.path == BOOK}) == 1


async def test_a_proposal_replaced_while_its_approval_was_in_flight_is_superseded(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    seed_booking(site)
    hold = Hold(site, ".booking.confirm_booking_choice")  # confirmed server-side, reply held
    async with held_clients(site, credential, trusted_credential, trusted_hold=hold) as (
        client,
        trusted,
    ):
        runtime = BookingRuntime(client, KeyLedger(), trusted, clock=lambda: site.now)
        verify(client, site)
        await runtime.tools.propose_booking("book", slot_id="slot-20261202-1400")
        confirmation = runtime.confirmation
        assert confirmation is not None
        view = confirmation.pending()
        assert view is not None
        approve = asyncio.create_task(confirmation.record(view.ref, approved=True))
        await hold.entered.wait()
        await runtime.tools.propose_booking("book", slot_id="slot-20261202-1500")  # replaces it
        hold.release()
        assert await approve == "superseded"  # never reported as confirmed
        current = confirmation.pending()
        assert current is not None and current.ref != view.ref
        assert loads(await runtime.tools.book("slot-20261202-1500")) == refusal(
            "confirmation_required"
        )


def envelope(http_status: int, status: str, code: str, retryable: bool) -> httpx2.Response:
    return httpx2.Response(
        http_status,
        json={"message": {"status": status, "code": code, "retryable": retryable}},
    )


NON_SETTLING_REFUSALS = [
    (409, "rejected", "operation_in_progress", True),
    (429, "rejected", "rate_limited", True),
    (503, "failed", "unavailable", True),
    (500, "failed", "internal_error", True),
    (401, "rejected", "unauthenticated", False),
    (403, "rejected", "forbidden", False),
    (403, "rejected", "policy_refused", False),
    (400, "rejected", "invalid_request", False),
    (404, "rejected", "not_found", False),
    (409, "rejected", "idempotency_conflict", False),
]


@pytest.mark.parametrize(("http_status", "status", "code", "retryable"), NON_SETTLING_REFUSALS)
async def test_a_non_settling_refusal_of_a_retry_never_releases_an_unknown_booking(
    runtime: BookingRuntime,
    site: FakeSite,
    client: FrappeClient,
    http_status: int,
    status: str,
    code: str,
    retryable: bool,
) -> None:
    verify(client, site)
    await propose_and_confirm(runtime, action="book", slot_id="slot-20261202-1400")
    site.write_status = "unknown"
    assert loads(await runtime.tools.book("slot-20261202-1400"))["status"] == "unknown"
    site.raw_response = envelope(http_status, status, code, retryable)
    refused = loads(await runtime.tools.book("slot-20261202-1400"))
    assert refused["status"] == status and refused["code"] == code
    site.raw_response = None
    sent = len(site.requests)
    # Still reserved: no replacement proposal, and no new request for one.
    other = loads(await runtime.tools.propose_booking("book", slot_id="slot-20261202-1500"))
    assert other["status"] == "unknown" and len(site.requests) == sent
    # The retry replays the original request with the original key to one booking.
    site.write_status = "committed"
    site.finalize_operations()
    final = loads(await runtime.tools.book("slot-20261202-1400"))
    assert final["status"] == "committed"
    assert len({r.headers["idempotency-key"] for r in site.requests if r.path == BOOK}) == 1
    assert sum(a.slot_id == "slot-20261202-1500" for a in site.appointments.values()) == 0


async def test_a_retryable_refusal_of_the_first_send_still_releases_the_proposal(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    verify(client, site)
    await propose_and_confirm(runtime, action="book", slot_id="slot-20261202-1400")
    site.raw_response = envelope(429, "rejected", "rate_limited", True)
    assert loads(await runtime.tools.book("slot-20261202-1400"))["code"] == "rate_limited"
    site.raw_response = None
    # Nothing executed: a new proposal is accepted.
    other = loads(await runtime.tools.propose_booking("book", slot_id="slot-20261202-1500"))
    assert other["status"] == "committed"


async def test_a_stale_proposal_response_never_replaces_a_newer_proposal(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    seed_booking(site)
    hold = Hold(site, ".booking.propose_booking")  # the first proposal's reply is delayed
    async with held_clients(site, credential, trusted_credential, client_hold=hold) as (
        client,
        trusted,
    ):
        runtime = BookingRuntime(client, KeyLedger(), trusted, clock=lambda: site.now)
        verify(client, site)
        first = asyncio.create_task(
            runtime.tools.propose_booking("book", slot_id="slot-20261202-1400")
        )
        await hold.entered.wait()
        newer = loads(await runtime.tools.propose_booking("book", slot_id="slot-20261202-1500"))
        assert newer["status"] == "committed"
        hold.release()
        assert loads(await first)["status"] == "unknown"  # not published
        assert runtime.confirmation is not None
        view = runtime.confirmation.pending()
        assert view is not None
        assert await runtime.confirmation.record(view.ref, approved=True) == "confirmed"
        assert loads(await runtime.tools.book("slot-20261202-1500"))["status"] == "committed"


# --- get_my_appointments --------------------------------------------------------------------


def test_appointments_data_projection_and_redaction() -> None:
    from receptionist.booking import APPOINTMENT_LIST_LIMIT, _appointments_data

    raw = {
        "appointments": [
            {
                "appointment_id": "APMT-1",
                "starts_at": "2026-12-09T14:30:00-05:00",
                "service_code": "consultation",
                "version": "2026-12-08 10:00:00.000000",
                "customer_id": "CUST-SECRET",
                "contact_id": "CONT-SECRET",
                "notes": "private note",
            }
        ],
        "truncated": False,
        "extra_field": "dropped",
    }
    projected = _appointments_data(raw)
    assert projected == {
        "appointments": [
            {
                "appointment_id": "APMT-1",
                "starts_at": "2026-12-09T14:30:00-05:00",
                "service_code": "consultation",
                "version": "2026-12-08 10:00:00.000000",
            }
        ],
        "truncated": False,
    }
    assert _appointments_data({"appointments": "bad", "truncated": False}) is None
    assert _appointments_data({"appointments": [], "truncated": "no"}) is None
    assert (
        _appointments_data(
            {
                "appointments": [
                    {
                        "appointment_id": "APMT-1",
                        "starts_at": "not-a-timestamp",
                        "service_code": "consultation",
                        "version": "v1",
                    }
                ],
                "truncated": False,
            }
        )
        is None
    )
    many = [
        {
            "appointment_id": f"APMT-{i}",
            "starts_at": "2026-12-09T14:30:00-05:00",
            "service_code": "consultation",
            "version": "v1",
        }
        for i in range(APPOINTMENT_LIST_LIMIT + 1)
    ]
    capped = _appointments_data({"appointments": many, "truncated": False})
    assert capped is not None
    assert len(capped["appointments"]) == APPOINTMENT_LIST_LIMIT
    assert capped["truncated"] is True


async def test_get_my_appointments_requires_verification(
    runtime: BookingRuntime, site: FakeSite
) -> None:
    result = loads(await runtime.tools.get_my_appointments())
    assert (result["status"], result["code"]) == ("rejected", "booking_verification_required")
    assert paths(site) == []


@pytest.mark.parametrize("bad_date", ["2026-13-01", "tomorrow", "2026-12-2"])
async def test_get_my_appointments_invalid_date_not_sent(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient, bad_date: str
) -> None:
    verify(client, site)
    result = loads(await runtime.tools.get_my_appointments(bad_date))
    assert (result["status"], result["code"]) == ("rejected", "invalid_arguments")
    assert paths(site) == []


async def test_get_my_appointments_own_open_future_date_filter_and_reschedule(
    runtime: BookingRuntime, site: FakeSite, client: FrappeClient
) -> None:
    from tests.booking_support import GET_APPOINTMENTS, at, slot
    from tests.contract_fake import FakeAppointment

    verify(client, site)
    # Add a closed appointment and a past appointment for the same caller; both must be excluded.
    past_slot = slot("slot-20261101-0900", "2026-11-01", 9)
    site.slots[past_slot.slot_id] = past_slot
    site.appointments["APP-PAST"] = FakeAppointment(
        "APP-PAST", past_slot.slot_id, CONTACT, "2026-10-30 09:00:00.000000"
    )
    closed_slot = slot("slot-20261203-1100", "2026-12-03", 11)
    site.slots[closed_slot.slot_id] = closed_slot
    site.appointments["APP-CLOSED"] = FakeAppointment(
        "APP-CLOSED", closed_slot.slot_id, CONTACT, "2026-11-30 09:00:00.000000", status="Closed"
    )
    # Another future open appointment earlier than OWN_APPOINTMENT to verify ascending order.
    earlier_slot = slot("slot-20261202-0900", DAY, 9)
    site.appointments["APP-EARLIER"] = FakeAppointment(
        "APP-EARLIER", earlier_slot.slot_id, CONTACT, "2026-11-30 08:00:00.000000"
    )

    all_upcoming = loads(await runtime.tools.get_my_appointments())
    assert all_upcoming["status"] == "ok"
    assert all_upcoming["data"]["truncated"] is False
    assert [a["appointment_id"] for a in all_upcoming["data"]["appointments"]] == [
        "APP-EARLIER",
        OWN_APPOINTMENT,
    ]
    assert OTHER_APPOINTMENT not in json.dumps(all_upcoming)

    filtered = loads(await runtime.tools.get_my_appointments("2026-12-03"))
    assert [a["appointment_id"] for a in filtered["data"]["appointments"]] == [OWN_APPOINTMENT]
    item = filtered["data"]["appointments"][0]
    assert item["starts_at"] == at("2026-12-03", 10).isoformat()
    assert item["service_code"] == SERVICE
    assert item["version"] == OWN_VERSION

    empty_day = loads(await runtime.tools.get_my_appointments("2026-12-04"))
    assert empty_day["data"] == {"appointments": [], "truncated": False}

    # Returned appointment_id + version are accepted by propose_booking(action="reschedule").
    proposed = loads(
        await runtime.tools.propose_booking(
            "reschedule",
            slot_id="slot-20261202-1400",
            appointment_id=item["appointment_id"],
            expected_version=item["version"],
        )
    )
    assert proposed["status"] == "committed"
    assert GET_APPOINTMENTS in paths(site)
