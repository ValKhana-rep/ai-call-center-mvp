"""S1-4c G2: the one message after line 9, left through the existing ``ticket.escalate``.

Part of the removable line 9 part (see ``callback_correction``). The text is fixed by the code and
carries no name, number or words of the caller. "Left" only on a real committed answer.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Final

from receptionist.frappe_client import FrappeClient
from receptionist.tools import KeyLedger, escalate

logger = logging.getLogger("receptionist.callback_tools")

MESSAGE_BUDGET_S: Final = 8.0  # the one message, every attempt included
TICKET_ID_MAX: Final = 140
SUMMARY_MAX: Final = 140
MESSAGE_CATEGORY: Final = "ambiguous"
MESSAGE_TEXT: Final = (
    "The caller says the name or number noted for the callback needs correcting. Do not rely on it."
)
MAX_SENDS: Final = 2  # the first send and one same-key retry, each one checked for a stop


def _summary(ticket_id: str) -> str:
    with_ticket = f"{MESSAGE_TEXT} Callback ticket: {ticket_id}"
    if 1 <= len(ticket_id) <= TICKET_ID_MAX and len(with_ticket) <= SUMMARY_MAX:
        return with_ticket
    return MESSAGE_TEXT


def _status_of(text: str) -> str | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    status = data.get("status") if isinstance(data, dict) else None
    return status if isinstance(status, str) else None


async def _send_once(
    frappe: FrappeClient, ledger: KeyLedger, ticket_id: str, timeout: float
) -> str | None:
    """One send, with no client retry of its own (the same key, checked by the loop)."""
    try:
        text = await asyncio.wait_for(
            escalate(
                frappe,
                ledger,
                "message",
                _summary(ticket_id),
                category=MESSAGE_CATEGORY,
                max_attempts=1,
            ),
            timeout,
        )
    except TimeoutError:
        return "unknown"
    except Exception:
        logger.warning("callback message: unexpected failure, outcome unknown")
        return "unknown"
    return _status_of(text)


async def send_message(
    frappe: FrappeClient,
    ledger: KeyLedger,
    ticket_id: str,
    *,
    budget_s: float,
    backoff_s: float,
    sleep: Callable[[float], Awaitable[object]],
    halted: Callable[[], bool],
) -> bool:
    """True when the server committed the message. Nothing more leaves once ``halted``."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget_s
    sends = 0
    while not halted():
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        sends += 1
        status = await _send_once(frappe, ledger, ticket_id, remaining)
        if status == "committed":
            return True
        if status != "unknown" or sends >= MAX_SENDS:
            break
        await sleep(min(backoff_s, max(0.0, deadline - loop.time())))
    return False
