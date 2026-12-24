"""The synthetic-recipient rule of deploy/refresh/postcheck.py (P-130), with a stub frappe.

Accepted: an address whose exact domain, the text after the last "@", is example.com or example.test
(RFC 2606 and RFC 6761 reserved names), in any letter case. Refused: a longer domain that only ends
in those names (example.com.evil.org, notexample.com, sub.example.com) and any address without "@".
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from typing import Any

import pytest

POSTCHECK = Path(__file__).resolve().parent.parent / "deploy" / "refresh" / "postcheck.py"
USER_CHECK = "synthetic recipients only: user e-mails"
CONTACT_CHECK = "synthetic recipients only: contact e-mails"


def _load(monkeypatch: pytest.MonkeyPatch, users: list[str], contacts: list[str]) -> Any:
    fake = types.ModuleType("frappe")

    def get_all(doctype: str, filters: Any = None, pluck: Any = None, **_: Any) -> list[str]:
        if doctype == "User":
            return list(users)
        if doctype == "Contact Email":
            return list(contacts)
        return []

    setattr(fake, "get_all", get_all)  # noqa: B010 - stub module, attributes set dynamically
    setattr(fake, "conf", {})  # noqa: B010
    monkeypatch.setitem(sys.modules, "frappe", fake)
    monkeypatch.setenv("SITE", "demo-clinic.localhost")
    spec = importlib.util.spec_from_file_location("postcheck_recipients_under_test", POSTCHECK)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _state() -> dict[str, Any]:
    """Every key runtime_checks reads, with values that pass all the other flag checks."""
    return {
        "time_zone": "America/Jamaica",
        "pause_scheduler": False,
        "mute_emails": 1,
        "outgoing_email_accounts": [],
        "allow_tests": False,
        "developer_mode": False,
        "server_script_enabled": False,
        "delivery_enabled": 0,
        "demo_user_present": True,
    }


def _recipient_results(
    monkeypatch: pytest.MonkeyPatch, users: list[str], contacts: list[str]
) -> dict[str, bool]:
    pc = _load(monkeypatch, users, contacts)
    pc.CHECKS.clear()
    pc.runtime_checks(_state())
    return {c["check"]: c["ok"] for c in pc.CHECKS}


@pytest.mark.parametrize(
    "address",
    [
        "ops@example.test",
        "Ops@EXAMPLE.TEST",
        "demo-fx-1@example.test",
        "a.b+tag@example.com",
        "x@Example.Com",
    ],
)
def test_reserved_example_domains_are_accepted(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    pc = _load(monkeypatch, [], [])
    assert pc.is_synthetic_address(address) is True


@pytest.mark.parametrize(
    "address",
    [
        "ops@example.com.evil.org",
        "ops@notexample.com",
        "ops@sub.example.com",
        "ops@example.test.evil.org",
        "ops@evil.example",
        "ops@example.test@evil.org",
        "example.test",
        "example.com",
        "@example.test",
        "",
    ],
)
def test_lookalike_and_unreserved_addresses_are_refused(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    pc = _load(monkeypatch, [], [])
    assert pc.is_synthetic_address(address) is False


def test_recipient_checks_pass_when_every_user_and_contact_is_synthetic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    results = _recipient_results(
        monkeypatch,
        users=["ops@example.test", "Manager@Example.COM"],
        contacts=["demo-fx-7@example.com"],
    )
    assert results[USER_CHECK] is True
    assert results[CONTACT_CHECK] is True


@pytest.mark.parametrize(
    "lookalike", ["ops@example.com.evil.org", "ops@notexample.com", "ops@sub.example.com"]
)
def test_a_lookalike_user_fails_the_user_check(
    monkeypatch: pytest.MonkeyPatch, lookalike: str
) -> None:
    results = _recipient_results(monkeypatch, users=["ops@example.test", lookalike], contacts=[])
    assert results[USER_CHECK] is False


@pytest.mark.parametrize(
    "lookalike", ["ops@example.com.evil.org", "ops@notexample.com", "ops@sub.example.com"]
)
def test_a_lookalike_contact_fails_the_contact_check(
    monkeypatch: pytest.MonkeyPatch, lookalike: str
) -> None:
    results = _recipient_results(monkeypatch, users=[], contacts=["ops@example.test", lookalike])
    assert results[CONTACT_CHECK] is False
