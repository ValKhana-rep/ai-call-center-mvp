"""The call-binding port over S1-3's reservation ledger (S1-4b, C-2).

``guest_token.admit_job`` already claimed the job's reservation (the ``on_request`` hook). This
module only reads the claimed row, so the entrypoint can bind the room to it, and settles the row
once at the end of the call. It never admits, mints or prices anything.

Refusals and failures log the event name or the exception class only: never the identity, the
room, the reservation or the job metadata.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from receptionist import guest_token
from receptionist.call_binding import CallBinding
from receptionist.guest_contract import GLOBAL_MAX_CALL_S
from receptionist.guest_ledger import DISPATCHED, MeasuredUsage

if TYPE_CHECKING:
    from receptionist.usage import UsageAggregate

logger = logging.getLogger("receptionist.guest_binding")


class GuestLedgerBinder:
    """The call-binding port over S1-3's reservation ledger (C-2). The job was claimed by
    ``guest_token.admit_job`` (on_request); this only reads the claimed row and settles it once."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock

    async def bind(self, room_name: str, job_metadata: str) -> CallBinding | None:
        """The binding for a claimed reservation of this room, or ``None`` (refused, logged)."""
        try:
            job = guest_token.guest_job_from_metadata(job_metadata)
            endpoint = guest_token.active()
            if job is None or endpoint is None:
                logger.info("call.binding_refused reason=no_reservation")
                return None
            view = await asyncio.to_thread(endpoint.ledger.call_view, job.reservation_id)
            if view is None or view.state != DISPATCHED or view.room != room_name:
                logger.info("call.binding_refused reason=not_claimed")
                return None
            return CallBinding(
                reservation_id=job.reservation_id,
                call_key=view.room,
                guest_identity=view.identity,
                limit_s=float(min(view.max_call_s, view.reserved_minutes * 60, GLOBAL_MAX_CALL_S)),
                context_ref=job.context_ref,
                minted_at=datetime.fromtimestamp(view.created_at, UTC),
                admission_kind=view.kind,
            )
        except Exception as exc:  # the class only: the text could carry a reference
            logger.warning("call binding failed (%s)", type(exc).__name__)
            return None

    async def connected(self, reservation_id: str) -> None:
        """The guest's call connected: DISPATCHED -> ACTIVE. Never raises into the call."""
        try:
            await guest_token.guest_connected(reservation_id)
        except Exception as exc:
            logger.error("guest reservation not marked active (%s)", type(exc).__name__)

    async def settle(self, reservation_id: str, aggregate: UsageAggregate) -> None:
        """Settle the reservation once. S1-3's finalize is idempotent and prices the measured
        aggregate (A-2); an aggregate that cannot be measured settles on the full reservation."""
        try:
            usage = MeasuredUsage.from_fields(aggregate.fields, aggregate.model_sessions)
            await guest_token.finish_guest(reservation_id, usage)
        except Exception as exc:
            logger.error("guest reservation not settled (%s)", type(exc).__name__)
