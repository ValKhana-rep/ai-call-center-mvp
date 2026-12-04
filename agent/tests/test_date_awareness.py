"""Worker-clock date awareness: the receptionist's instructions state the business-local date,
weekday and zone of the moment each call session starts (owner decision 2026-12-02). The clock is
injectable; nothing is computed at import or worker startup. Frappe stays the authority for
availability and booking validity, and no server API is touched."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from receptionist.agent import INSTRUCTIONS, Receptionist
from receptionist.booking import BookingTools, ProposalStore
from receptionist.business_time import DEFAULT_BUSINESS_TIMEZONE, date_instructions
from receptionist.config import ConfigError, load_business_timezone, load_settings
from receptionist.frappe_client import FrappeClient
from receptionist.tools import KeyLedger
from tests.test_config import FULL_ENV

LAST_SECOND = datetime(2026, 12, 3, 4, 59, 59, tzinfo=UTC)  # Jamaica 23:59:59 on 2 December
MIDNIGHT = datetime(2026, 12, 3, 5, 0, 0, tzinfo=UTC)  # Jamaica 00:00:00 on 3 December


def instructions_at(now: datetime, zone: str = DEFAULT_BUSINESS_TIMEZONE) -> str:
    frappe = FrappeClient.__new__(FrappeClient)
    agent = Receptionist(frappe, clock=lambda: now, business_timezone=zone)
    return str(agent.instructions)


def test_the_jamaica_calendar_day_boundary() -> None:
    before = instructions_at(LAST_SECOND)
    assert "Wednesday, 2 December 2026, 23:59" in before
    after = instructions_at(MIDNIGHT)
    assert "Thursday, 3 December 2026, 00:00" in after
    assert "Wednesday, 2 December" not in after


def test_a_worker_that_stays_up_overnight_states_each_sessions_own_date() -> None:
    # One shared, mutable clock stands for the long-lived worker process and its objects.
    now = [LAST_SECOND - timedelta(hours=2)]

    def clock() -> datetime:
        return now[0]

    frappe = FrappeClient.__new__(FrappeClient)
    evening = str(Receptionist(frappe, clock=clock).instructions)
    now[0] = MIDNIGHT + timedelta(hours=1)
    morning = str(Receptionist(frappe, clock=clock).instructions)
    assert "Wednesday, 2 December 2026, 21:59" in evening
    assert "Thursday, 3 December 2026, 01:00" in morning
    assert evening != morning
    assert "2026" not in INSTRUCTIONS  # nothing date-related sits in the module-level text


def test_the_configured_zone_is_used() -> None:
    tokyo = instructions_at(LAST_SECOND, "Asia/Tokyo")  # UTC+9: already Thursday 13:59
    assert "Thursday, 3 December 2026, 13:59" in tokyo
    assert "business time zone Asia/Tokyo" in tokyo


def test_the_instructions_name_the_weekday_date_zone_and_the_confirmation_rule() -> None:
    text = instructions_at(LAST_SECOND)
    assert "Wednesday" in text and "2 December 2026" in text
    assert "business time zone America/Jamaica" in text
    assert "relative or ambiguous date" in text
    assert "get the caller's confirmation before you propose a booking" in text
    assert "A call can run past midnight" in text
    assert "only from the booking tools" in text
    assert text.startswith(INSTRUCTIONS)  # no existing instruction is weakened or reordered


def test_the_date_text_needs_an_aware_clock() -> None:
    with pytest.raises(ValueError, match="aware"):
        date_instructions(datetime(2026, 12, 3, 5, 0, 0), DEFAULT_BUSINESS_TIMEZONE)


def test_the_zone_comes_from_configuration() -> None:
    assert load_settings(FULL_ENV).business_timezone == "America/Jamaica"
    assert load_settings(
        {**FULL_ENV, "AGENT_BUSINESS_TIMEZONE": "Europe/London"}
    ).business_timezone == ("Europe/London")
    assert load_business_timezone({}) == "America/Jamaica"


@pytest.mark.parametrize("bad", ["Not/AZone", "jamaica time", "../../etc/passwd", "UTC+5"])
def test_an_invalid_zone_fails_at_config_load_naming_it(bad: str) -> None:
    with pytest.raises(ConfigError, match="AGENT_BUSINESS_TIMEZONE") as raised:
        load_settings({**FULL_ENV, "AGENT_BUSINESS_TIMEZONE": bad})
    assert repr(bad) in str(raised.value)


def test_a_slot_reply_in_another_zone_only_warns(caplog: pytest.LogCaptureFixture) -> None:
    frappe = FrappeClient.__new__(FrappeClient)
    tools = BookingTools(frappe, KeyLedger(), ProposalStore(), business_timezone="Europe/London")
    with caplog.at_level(logging.WARNING, logger="receptionist.booking"):
        tools._check_timezone("America/Jamaica")  # a differing name: warn, nothing is blocked
        tools._check_timezone("Europe/London")  # the same name: silent
        tools._check_timezone(None)
    assert [r.getMessage() for r in caplog.records] == [
        "slot reply time zone America/Jamaica differs from the configured business time zone "
        "Europe/London"
    ]


def test_a_server_supplied_zone_is_capped_and_printable_before_it_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    frappe = FrappeClient.__new__(FrappeClient)
    tools = BookingTools(frappe, KeyLedger(), ProposalStore(), business_timezone="Europe/London")
    hostile = "Zone/" + chr(10) + chr(27) + "[31m" + "A" * 500
    with caplog.at_level(logging.WARNING, logger="receptionist.booking"):
        tools._check_timezone(hostile)
    (message,) = [r.getMessage() for r in caplog.records]
    logged = message.removeprefix("slot reply time zone ").split(" differs ")[0]
    assert logged.isprintable() and 0 < len(logged) <= 64
    assert logged.startswith("Zone/") and chr(10) not in message and chr(27) not in message


def test_the_contract_fake_is_untouched_by_the_date_work() -> None:
    fake = (Path(__file__).parent / "contract_fake.py").read_text(encoding="utf-8")
    assert "business_timezone" not in fake and "date_instructions" not in fake
