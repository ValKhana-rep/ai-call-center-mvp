"""S3-1 agent side: the treatment catalogue, the prompt's treatment list, the table request.

A table request is a ``ticket.create_ticket`` with a dining ``request`` block
(expected-records.md §2); there is no separate dining method. Synthetic data only. The fake server
and the agent (``receptionist``) each carry a copy of the catalogue; these tests keep the copies and
the prompt in step.
"""

from __future__ import annotations

import json

import pytest

from receptionist.agent import INSTRUCTIONS
from receptionist.booking import BookingRuntime
from receptionist.contract import CallOutcome, PUBLISHED_METHODS
from receptionist.frappe_client import FrappeClient
from receptionist.service_catalogue import (
    DINING_MAX_PARTY_SIZE,
    OUTLET_CODES,
    ROOM_CAPACITY,
    ROOM_CODES,
    TREATMENT_CODES,
    TREATMENTS,
)
from receptionist.session_runtime import SessionEvidence
from receptionist.tools import KeyLedger, request_room_stay, request_table
from tests.contract_fake import DINING_MAX_PARTY_SIZE as FAKE_DINING_MAX_PARTY_SIZE
from tests.contract_fake import OUTLET_CODES as FAKE_OUTLET_CODES
from tests.contract_fake import ROOM_CAPACITY as FAKE_ROOM_CAPACITY
from tests.contract_fake import SERVICE_CODES, FakeSite


def test_agent_catalogue_matches_the_server_catalogue_copy() -> None:
    assert TREATMENT_CODES == SERVICE_CODES
    assert OUTLET_CODES == frozenset(FAKE_OUTLET_CODES)
    assert DINING_MAX_PARTY_SIZE == FAKE_DINING_MAX_PARTY_SIZE == 12
    assert ROOM_CAPACITY == FAKE_ROOM_CAPACITY
    assert ROOM_CAPACITY == {
        "driftwood-studio": 1,
        "sea-grape-suite": 2,
        "mango-walk-villa": 5,
        "blue-mahoe-house": 8,
    }
    assert ROOM_CODES == frozenset(ROOM_CAPACITY)


def test_the_dining_method_is_gone_and_a_table_request_is_a_create_ticket() -> None:
    assert "dining.request_table" not in PUBLISHED_METHODS
    assert "ticket.create_ticket" in PUBLISHED_METHODS


def test_prompt_lists_each_treatment_with_its_code_name_and_length() -> None:
    for treatment in TREATMENTS:
        line = f"{treatment.code}: {treatment.name} ({treatment.minutes} minutes)"
        assert INSTRUCTIONS.count(line) == 1, treatment.code


async def test_unknown_treatment_code_is_refused_before_any_request(
    client: FrappeClient, trusted: FrappeClient, site: FakeSite
) -> None:
    runtime = BookingRuntime(client, KeyLedger(), trusted, clock=lambda: site.now)
    result = json.loads(await runtime.tools.find_slots("consultation", "2026-12-02"))
    assert (result["status"], result["code"]) == ("rejected", "invalid_arguments")
    assert site.requests == []


async def test_table_request_is_recorded_as_a_booking_ticket_with_the_dining_block(
    client: FrappeClient, site: FakeSite
) -> None:
    result = json.loads(
        await request_table(
            client, KeyLedger(), "the-cascade", "2026-12-05", "19:30", 4, "Window seat"
        )
    )
    assert result["status"] in ("ok", "committed")
    ticket = site.tickets[-1]
    assert result["data"]["ticket_id"] == ticket.ticket_id
    assert ticket.category == "booking"
    assert ticket.summary == "Dining request"
    assert ticket.issue.startswith("Outlet: the-cascade\nTime: 2026-12-05T19:30:00-05:00\n")
    assert ticket.issue.endswith("Party size: 4\nWindow seat")


async def test_table_request_sends_only_create_ticket_with_no_dining_method(
    client: FrappeClient, site: FakeSite
) -> None:
    await request_table(client, KeyLedger(), "the-cascade", "2026-12-05", "19:30", 4)
    paths = [recorded.path for recorded in site.requests]
    assert paths and all(path.endswith("ai_call_center.api.ticket.create_ticket") for path in paths)


def test_a_table_request_is_evidenced_like_a_booking_ticket() -> None:
    evidence = SessionEvidence()
    evidence.begin("ticket.create_ticket", "k-table-1")
    evidence.observe(
        CallOutcome(
            method="ticket.create_ticket",
            status="committed",
            data={"ticket_id": "HD-00002"},
            idempotency_key="k-table-1",
        )
    )
    assert evidence.tickets == ["HD-00002"]


@pytest.mark.parametrize(
    ("outlet", "day", "clock", "party"),
    [
        ("unknown-outlet", "2026-12-05", "19:30", 4),
        ("the-cascade", "2026-13-01", "19:30", 4),
        ("the-cascade", "2026-12-05", "7:30pm", 4),
        ("the-cascade", "2026-12-05", "24:00", 4),
        ("the-cascade", "2026-12-05", "19:30", 0),
        ("the-cascade", "2026-12-05", "19:30", DINING_MAX_PARTY_SIZE + 1),
        ("the-cascade", "2026-12-05", "19:30", True),
    ],
)
async def test_malformed_table_requests_are_not_sent(
    client: FrappeClient, site: FakeSite, outlet: str, day: str, clock: str, party: int
) -> None:
    result = json.loads(await request_table(client, KeyLedger(), outlet, day, clock, party))
    assert (result["status"], result["code"]) == ("rejected", "invalid_arguments")
    assert site.requests == []


async def test_room_stay_is_recorded_as_a_booking_ticket_with_the_room_block(
    client: FrappeClient, site: FakeSite
) -> None:
    result = json.loads(
        await request_room_stay(
            client, KeyLedger(), "sea-grape-suite", "2026-12-05", 2, 2, "Late arrival"
        )
    )
    assert result["status"] in ("ok", "committed")
    ticket = site.tickets[-1]
    assert result["data"]["ticket_id"] == ticket.ticket_id
    assert ticket.category == "booking"
    assert ticket.summary == "Room stay request"
    assert ticket.issue == (
        "Room type: sea-grape-suite\nCheck-in: 2026-12-05\nNights: 2\nGuests: 2\nLate arrival"
    )


async def test_room_stay_sends_only_create_ticket_with_no_appointment(
    client: FrappeClient, site: FakeSite
) -> None:
    await request_room_stay(client, KeyLedger(), "blue-mahoe-house", "2026-12-05", 3, 8)
    paths = [recorded.path for recorded in site.requests]
    assert paths and all(path.endswith("ai_call_center.api.ticket.create_ticket") for path in paths)


def test_a_room_stay_is_evidenced_like_a_booking_ticket() -> None:
    evidence = SessionEvidence()
    evidence.begin("ticket.create_ticket", "k-room-1")
    evidence.observe(
        CallOutcome(
            method="ticket.create_ticket",
            status="committed",
            data={"ticket_id": "HD-00003"},
            idempotency_key="k-room-1",
        )
    )
    assert evidence.tickets == ["HD-00003"]


@pytest.mark.parametrize(
    ("room", "day", "nights", "guests"),
    [
        ("unknown-suite", "2026-12-05", 2, 2),
        ("sea-grape-suite", "2026-13-01", 2, 2),
        ("sea-grape-suite", "5 December", 2, 2),
        ("sea-grape-suite", "2026-12-05", 0, 2),
        ("sea-grape-suite", "2026-12-05", 31, 2),
        ("sea-grape-suite", "2026-12-05", 2, 0),
        ("driftwood-studio", "2026-12-05", 1, 2),
        ("sea-grape-suite", "2026-12-05", 2, 3),
        ("mango-walk-villa", "2026-12-05", 2, 6),
        ("blue-mahoe-house", "2026-12-05", 2, 9),
        ("sea-grape-suite", "2026-12-05", 2, True),
    ],
)
async def test_malformed_or_over_capacity_room_stays_are_not_sent(
    client: FrappeClient, site: FakeSite, room: str, day: str, nights: int, guests: int
) -> None:
    result = json.loads(await request_room_stay(client, KeyLedger(), room, day, nights, guests))
    assert (result["status"], result["code"]) == ("rejected", "invalid_arguments")
    assert site.requests == []


async def test_the_fake_refuses_guests_over_the_room_capacity_like_the_server(
    client: FrappeClient, site: FakeSite
) -> None:
    request = {
        "kind": "room_stay",
        "room_type": "sea-grape-suite",
        "check_in": "2026-12-05",
        "nights": 2,
        "guests": 3,
    }
    outcome = await client.call(
        "ticket.create_ticket",
        {"category": "booking", "issue": "i", "summary": "s", "request": request},
        idempotency_key="rs-over-capacity",
    )
    assert (outcome.http_status, outcome.code) == (400, "invalid_request")
    assert site.tickets == []
