"""Unit tests for the ``ticket_context`` result (FLOW-PARITY-DESIGN §2.1, O-1 = (b) + (B1)).

Covers CTX-02, CTX-10, FA-16, FA-22 and CTX-11. The module ``flow_context.py`` under
``apps/ai_call_center/ai_call_center/`` has no Frappe import, so the root suite loads it by path.
The Frappe-site tests exercise the same rules through the real reads (``test_flow_ticket_context``).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO / "apps" / "ai_call_center" / "ai_call_center" / "flow_context.py"
AS_OF = "2026-12-10T12:00:00+00:00"
PREFERENCES = ("Phone", "Email")
APPROVED = "sunrise-sound-bath"  # S3-1 catalogue code


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("flow_context", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ctx = _load()


def _served(**overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "ticket_id": "HD-TKT-0001",
        "as_of": AS_OF,
        "status_category": "Open",
        "customer_verified": True,
        "last_activity_on": "2026-12-01",
        "contact_verified": True,
        "contact_preference": "Phone",
        "preferences": PREFERENCES,
        "next_starts_at": "2026-12-14T10:30:45+00:00",
        "next_service_code": APPROVED,
        "approved_service_codes": frozenset({APPROVED}),
    }
    kwargs.update(overrides)
    result: dict[str, Any] = ctx.assemble(**kwargs)
    return result


def test_key_set_is_the_fixed_b_plus_b1_set() -> None:
    # FA-16 / CTX-11: exactly these keys, and no cross-ticket list or presence flag.
    assert ctx.KEYS == (
        "ticket_id",
        "customer_on_file",
        "contact_preference",
        "last_ticket_activity_on",
        "next_appointment",
        "as_of",
    )
    assert set(_served()) == set(ctx.KEYS)
    assert set(ctx.withheld("HD-TKT-0001", AS_OF)) == set(ctx.KEYS)


def test_served_result_carries_the_anchor_context() -> None:
    result = _served()
    assert result == {
        "ticket_id": "HD-TKT-0001",
        "customer_on_file": True,
        "contact_preference": "Phone",
        "last_ticket_activity_on": "2026-12-01",
        "next_appointment": {
            "starts_at": "2026-12-14T10:30+00:00",
            "service_code": "sunrise-sound-bath",
        },
        "as_of": AS_OF,
    }


def test_withheld_shape_has_no_context_and_no_reason() -> None:
    assert ctx.withheld("HD-TKT-0001", AS_OF) == {
        "ticket_id": "HD-TKT-0001",
        "customer_on_file": False,
        "contact_preference": None,
        "last_ticket_activity_on": None,
        "next_appointment": None,
        "as_of": AS_OF,
    }


@pytest.mark.parametrize("status", ["Resolved", "Closed"])
def test_closed_anchor_withholds_every_field(status: str) -> None:
    # §2.1 step 3 and CTX-10: a closed anchor unlocks the customer fields and the booking alike.
    assert _served(status_category=status) == ctx.withheld("HD-TKT-0001", AS_OF)


def test_unverified_customer_withholds_every_field_including_the_booking() -> None:
    # CTX-02, FA-22: a missing or ambiguous mapping gives the same withheld shape, with no booking.
    assert _served(customer_verified=False) == ctx.withheld("HD-TKT-0001", AS_OF)


def test_contact_preference_needs_a_verified_contact_and_a_known_value() -> None:
    # CTX-02: an unverified contact leaves preference null while the other fields are unchanged.
    unverified = _served(contact_verified=False)
    assert unverified["contact_preference"] is None
    assert unverified["customer_on_file"] is True
    assert unverified["next_appointment"] == _served()["next_appointment"]
    assert _served(contact_preference="Fax")["contact_preference"] is None
    assert _served(contact_preference=None)["contact_preference"] is None


def test_next_appointment_is_null_when_no_booking_is_open() -> None:
    assert _served(next_starts_at=None, next_service_code=None)["next_appointment"] is None


@pytest.mark.parametrize("code", ["followup", "", None])
def test_service_code_other_than_the_approved_one_is_null(code: str | None) -> None:
    # CTX-10: only an approved catalogue code is returned; any other value gives null.
    result = _served(next_service_code=code)
    assert result["next_appointment"] == {
        "starts_at": "2026-12-14T10:30+00:00",
        "service_code": None,
    }


def test_last_activity_is_passed_through_as_the_anchor_date() -> None:
    assert _served(last_activity_on="2026-12-06")["last_ticket_activity_on"] == "2026-12-06"


def test_unknown_status_category_is_treated_as_open() -> None:
    # Only Resolved and Closed withhold; any other category is served (§2.1 step 3, literal).
    assert _served(status_category="Paused")["customer_on_file"] is True
    assert _served(status_category=None)["customer_on_file"] is True


def test_minute_precision_drops_only_the_seconds() -> None:
    assert ctx.minute_precision("2026-12-14T10:30:45+00:00") == "2026-12-14T10:30+00:00"
    assert ctx.minute_precision("2026-12-14T23:59:59-05:00") == "2026-12-14T23:59-05:00"


@pytest.mark.parametrize("bad", ["", "2026-12-14", "2026-12-14T10:30+00:00"])
def test_minute_precision_refuses_a_value_without_seconds(bad: str) -> None:
    with pytest.raises(ValueError):
        ctx.minute_precision(bad)


@pytest.mark.parametrize("status", ["Open", "Paused", "Replied", "", None])
def test_open_statuses_are_served(status: str | None) -> None:
    # Orchestrator ruling (T19 rule, rev 3.4/3.5): "open" means not Resolved and not Closed.
    assert _served(status_category=status)["customer_on_file"] is True


@pytest.mark.parametrize("status", ["Resolved", "Closed"])
def test_only_resolved_and_closed_withhold(status: str) -> None:
    assert _served(status_category=status)["customer_on_file"] is False
    assert frozenset({"Resolved", "Closed"}) == ctx.CLOSED_STATUS_CATEGORIES


def test_ticket_context_is_absent_from_the_nod_mcp_module() -> None:
    # FA-23: nod_mcp.py names no ticket_context route, so it cannot appear in a Nod tools/list.
    source = (REPO / "apps" / "ai_call_center" / "ai_call_center" / "nod_mcp.py").read_text(
        encoding="utf-8"
    )
    assert "ticket_context" not in source
