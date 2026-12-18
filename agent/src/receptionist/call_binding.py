"""The call-binding seam: how a room is tied to a reserved call, and how its usage is settled.

S1-3 owns the reservation ledger. This module defines only the port that ledger adapts to (C-2):
``CallBinder.bind`` admits a room to a reservation, and ``CallBinder.settle`` receives the one
usage aggregate of that call (A-2). Nothing here imports S1-3.

Fail closed: a missing binding, a call key outside the schema pattern, or a call key that is not
the room name refuses the call. Refusals log the event name only, never the key, the identity or
the job metadata.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from receptionist.usage import UsageAggregate

logger = logging.getLogger("receptionist.call_binding")

# Same pattern as room-metadata.schema.json (call_key). fullmatch, so a trailing newline fails.
CALL_KEY_PATTERN = re.compile(r"acc-call-[0-9a-hjkmnp-tv-z]{26}")


def is_call_key(key: object) -> bool:
    return isinstance(key, str) and CALL_KEY_PATTERN.fullmatch(key) is not None


@dataclass(frozen=True)
class CallBinding:
    reservation_id: str
    call_key: str
    guest_identity: str
    limit_s: float
    context_ref: str | None = None  # S1-3 chat-context reference (dispatch metadata)
    minted_at: datetime | None = None  # the reservation's mint time: `at` of call.requested
    admission_kind: str = "none"  # events.md: protocol | rerun | canary | none


class CallBinder(Protocol):
    """The settle port. The S1-3 ledger adapts to this; the entrypoint depends only on this."""

    async def bind(self, room_name: str, job_metadata: str) -> CallBinding | None: ...

    async def settle(self, reservation_id: str, aggregate: UsageAggregate) -> None: ...

    async def connected(self, reservation_id: str) -> None: ...


class UnboundBinder:
    """The default until S1-3 is wired: no room is admitted, and settle has nothing to settle."""

    async def bind(self, room_name: str, job_metadata: str) -> CallBinding | None:
        return None

    async def settle(self, reservation_id: str, aggregate: UsageAggregate) -> None:
        logger.info("ledger.settle_unbound")

    async def connected(self, reservation_id: str) -> None:
        return None


def admit_call(room_name: str, binding: CallBinding | None) -> CallBinding | None:
    """The binding if the call may proceed, otherwise None (refused, event name logged)."""
    if binding is None:
        logger.info("call.refused reason=unbound")
        return None
    if not is_call_key(binding.call_key):
        logger.info("call.refused reason=bad_call_key")
        return None
    if binding.call_key != room_name:
        logger.info("call.refused reason=room_mismatch")
        return None
    return binding
