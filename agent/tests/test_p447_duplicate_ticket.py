"""P-447 (backlog, RED on purpose, not for a merge): a ticket write without a clear answer, repeated
after the callback window has closed, makes a second ticket.

The texts the model writes are masked before the idempotency key is made. What is hidden changes
when the window closes or a value becomes known, so the repeated text gets a new key. Keeping the
first key alone is not enough: the server answers ``idempotency_conflict`` to the same key with
another body, so the retry has to send the FIRST body again. Made-up values only.
"""

from __future__ import annotations

from typing import Any

import pytest

from receptionist.callback_window import End
from tests.test_s1_4c_g2_wiring import NUMBER, Wired, handoff, hold_ms, web_chat, wired

__all__ = ["handoff", "hold_ms", "web_chat", "wired"]


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("create_ticket", {"category": "faq", "issue": f"ring {NUMBER}", "summary": "Ring."}),
        ("escalate", {"request_type": "callback", "summary": f"ring {NUMBER}"}),
    ],
    ids=["create_ticket", "escalate"],
)
async def test_a_retried_ticket_write_makes_one_ticket(
    wired: Wired, tool: str, args: dict[str, Any]
) -> None:
    await wired.callback_ticket()
    before = len(wired.site.tickets)
    wired.site.write_status = "unknown"  # the server writes, its answer does not say so
    assert (await wired.tool(tool, **args))["status"] == "unknown"
    assert wired.call is not None
    wired.call.stop(End.DECLINED)  # the window closes: the number is no longer hidden
    wired.site.write_status = "committed"
    await wired.tool(tool, **args)
    bodies = [body for _, body, _ in wired.sent if "ring" in body]
    assert len(wired.site.tickets) - before == 1, bodies
    assert len(set(bodies)) == 1  # the retry sends the first text again
