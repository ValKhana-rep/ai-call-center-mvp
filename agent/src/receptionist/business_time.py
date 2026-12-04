"""The business's local date and time as the receptionist's instructions state them.

Computed per call session, when that session's instructions are built, from an injectable clock
(a callable returning an aware UTC datetime). Nothing here is evaluated at import or worker
startup and cached: a worker that stays up overnight states the right date to each new call.

Standard library only (``datetime``, ``zoneinfo``). ``zoneinfo`` reads the system time zone
database; on Windows that needs the ``tzdata`` package, so a zone that cannot be loaded is
refused (fail closed) by name. Frappe stays the authority for availability and booking validity:
this text only helps the model understand what the caller means by "tomorrow".
"""

from __future__ import annotations

from datetime import datetime
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_BUSINESS_TIMEZONE: Final = "America/Jamaica"


def load_zone(name: str) -> ZoneInfo:
    """The IANA zone ``name``, or ``ValueError`` naming it (never a path, never a value other
    than the zone name)."""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError, KeyError) as exc:
        raise ValueError(
            f"time zone {name!r} could not be loaded: it is not an IANA zone name, or the system "
            "time zone database is missing (the `tzdata` package is needed on Windows)"
        ) from exc


def date_instructions(now_utc: datetime, zone_name: str) -> str:
    """The date-and-time section of the instructions for a session starting at ``now_utc``."""
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        raise ValueError("the clock must return an aware datetime")
    local = now_utc.astimezone(load_zone(zone_name))
    today = f"{local:%A}, {local.day} {local:%B %Y}"
    return (
        "# Date and time\n"
        "\n"
        f"- When this call started it was {today}, {local:%H:%M}, business time zone {zone_name}.\n"
        '- When the caller uses a relative or ambiguous date (for example "tomorrow", "next '
        'Friday" or "the 5th"), say the calendar date you understood, with the weekday, and get '
        "the caller's confirmation before you propose a booking.\n"
        "- A call can run past midnight. Rely on the dates the booking tools return, not on the "
        "date above.\n"
        "- Availability and whether a booking is valid come only from the booking tools, never "
        "from your own reasoning about dates or calendars.\n"
    )
