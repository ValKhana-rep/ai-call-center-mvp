"""Azure Haven service catalogue as the agent sees it (S3-1).

This mirrors the server's ``ai_call_center/service_catalogue.py``, which is authoritative: the
server refuses any code it does not know. The agent keeps its own copy so it can refuse a bad
code or table request before a round trip, and so the prompt's treatment list has one place to
be checked against. Names and lengths are display text only; a slot ID carries only the code.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True)
class Treatment:
    code: str
    name: str
    minutes: int


TREATMENTS: Final[tuple[Treatment, ...]] = (
    Treatment("sunrise-sound-bath", "Sunrise Sound Bath", 45),
    Treatment("blue-mountain-coffee-scrub", "Blue Mountain Coffee Scrub", 60),
    Treatment("sea-moss-body-wrap", "Sea Moss Body Wrap", 60),
    Treatment("bamboo-deep-tissue", "Bamboo Deep Tissue", 75),
    Treatment("salt-and-cedar-ritual", "Salt & Cedar Ritual", 90),
    Treatment("twilight-couples-massage", "Twilight Couples\u2019 Massage", 90),
)
TREATMENT_CODES: Final[frozenset[str]] = frozenset(treatment.code for treatment in TREATMENTS)

# Dining (server ``service_catalogue.OUTLETS``): codes only here; the names are in the prompt.
OUTLET_CODES: Final[frozenset[str]] = frozenset(
    {"sorrel-and-sea-moss", "the-cascade", "firefly-beach-kitchen"}
)
MAX_PARTY_SIZE: Final = 20  # server ``service_catalogue.MAX_PARTY_SIZE`` (Pending Council)
TABLE_NOTES_MAX: Final = 500  # server ``text(1, 500)`` for the table request notes

LOCAL_DATE_RE: Final = re.compile(r"\d{4}-\d{2}-\d{2}")
LOCAL_TIME_RE: Final = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
