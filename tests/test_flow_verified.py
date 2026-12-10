"""Unit tests for the shared Flow relationship helpers (FLOW-PARITY-DESIGN §2.1 steps 4.1-4.4).

``apps/ai_call_center/ai_call_center/flow_verified.py`` has no Frappe import, so this root suite
loads it by path and runs it against an in-memory reader with the ``frappe.db`` method names. The
Frappe-site tests check the same helpers against real records (``test_flow_ticket_context``).
"""

from __future__ import annotations

import importlib.util
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import Any

REPO = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO / "apps" / "ai_call_center" / "ai_call_center" / "flow_verified.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("flow_verified", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verified = _load()


class FakeDB:
    """In-memory stand-in for the three ``frappe.db`` methods the helpers use."""

    def __init__(
        self,
        hd_customers: Mapping[str, str | None] | None = None,
        customers: set[str] | None = None,
        contacts: set[str] | None = None,
        links: list[tuple[str, str, str]] | None = None,
    ) -> None:
        self.hd_customers: dict[str, str | None] = dict(hd_customers or {})
        self.customers: set[str] = set(customers or set())
        self.contacts: set[str] = set(contacts or set())
        # (contact parent, link_doctype, link_name) rows of the Dynamic Link child table
        self.links: list[tuple[str, str, str]] = list(links or [])
        self.calls: list[tuple[str, Any]] = []

    def get_value(self, doctype: str, name: str, fieldname: str) -> Any:
        self.calls.append(("get_value", (doctype, name, fieldname)))
        if doctype == verified.HD_CUSTOMER:
            return self.hd_customers.get(name)
        return None

    def exists(self, doctype: str, name: str) -> Any:
        self.calls.append(("exists", (doctype, name)))
        if doctype == verified.CUSTOMER:
            return name if name in self.customers else None
        if doctype == verified.CONTACT:
            return name if name in self.contacts else None
        return None

    def get_all(
        self, doctype: str, filters: Mapping[str, Any] | None = None, pluck: str | None = None
    ) -> list[Any]:
        self.calls.append(("get_all", (doctype, dict(filters or {}), pluck)))
        filters = dict(filters or {})
        if doctype == verified.DYNAMIC_LINK:
            return [
                link_name
                for parent, link_doctype, link_name in self.links
                if parent == filters.get("parent")
                and link_doctype == filters.get("link_doctype")
                and filters.get("parenttype") == verified.CONTACT
            ]
        if doctype == verified.HD_CUSTOMER:
            return [
                name
                for name, erp in self.hd_customers.items()
                if erp == filters.get("erpnext_customer")
            ]
        return []


# --- verified_customer (steps 4.1-4.3) ---------------------------------------------------------


def test_customer_maps_through_erpnext_customer_link() -> None:
    db = FakeDB({"HDC-A": "ERP-X"}, customers={"ERP-X"})
    assert verified.verified_customer("HDC-A", db) == "ERP-X"


def test_customer_withheld_when_no_ticket_customer() -> None:
    db = FakeDB({"HDC-A": "ERP-X"}, customers={"ERP-X"})
    assert verified.verified_customer(None, db) is None
    assert verified.verified_customer("", db) is None
    assert db.calls == []  # nothing is read for an empty customer


def test_customer_withheld_when_hd_customer_missing() -> None:
    db = FakeDB({}, customers={"ERP-X"})
    assert verified.verified_customer("HDC-GONE", db) is None


def test_customer_withheld_when_erpnext_customer_empty() -> None:
    db = FakeDB({"HDC-A": None}, customers={"ERP-X"})
    assert verified.verified_customer("HDC-A", db) is None
    db_blank = FakeDB({"HDC-A": ""}, customers={"ERP-X"})
    assert verified.verified_customer("HDC-A", db_blank) is None


def test_customer_withheld_when_erpnext_customer_deleted() -> None:
    db = FakeDB({"HDC-A": "ERP-X"}, customers=set())
    assert verified.verified_customer("HDC-A", db) is None


def test_customer_withheld_when_two_hd_customers_share_the_erpnext_customer() -> None:
    # Reverse uniqueness (step 4.3): two HD Customers synced to one ERPNext Customer is ambiguous.
    db = FakeDB({"HDC-A": "ERP-X", "HDC-B": "ERP-X"}, customers={"ERP-X"})
    assert verified.verified_customer("HDC-A", db) is None
    assert verified.verified_customer("HDC-B", db) is None


def test_customer_never_matches_by_text_equality() -> None:
    # CTX-09: an unrelated ERPNext Customer named like the HD Customer is no match.
    db = FakeDB({"HDC-A": "ERP-X"}, customers={"ERP-X", "HDC-A"})
    assert verified.verified_customer("HDC-A", db) == "ERP-X"
    unlinked = FakeDB({"HDC-A": None}, customers={"HDC-A"})
    assert verified.verified_customer("HDC-A", unlinked) is None


# --- verified_contact (step 4.4) ---------------------------------------------------------------


def test_contact_verified_when_its_customer_links_are_exactly_the_customer() -> None:
    db = FakeDB(contacts={"CON-1"}, links=[("CON-1", "Customer", "ERP-X")])
    assert verified.verified_contact("CON-1", "ERP-X", db) is True


def test_contact_ignores_links_to_other_doctypes() -> None:
    db = FakeDB(
        contacts={"CON-1"}, links=[("CON-1", "Customer", "ERP-X"), ("CON-1", "Lead", "LEAD-9")]
    )
    assert verified.verified_contact("CON-1", "ERP-X", db) is True


def test_contact_unverified_without_a_customer_link() -> None:
    db = FakeDB(contacts={"CON-1"}, links=[("CON-1", "Lead", "LEAD-9")])
    assert verified.verified_contact("CON-1", "ERP-X", db) is False


def test_contact_unverified_when_linked_only_to_another_customer() -> None:
    db = FakeDB(contacts={"CON-1"}, links=[("CON-1", "Customer", "ERP-OTHER")])
    assert verified.verified_contact("CON-1", "ERP-X", db) is False


def test_contact_unverified_when_linked_to_two_customers() -> None:
    db = FakeDB(
        contacts={"CON-1"},
        links=[("CON-1", "Customer", "ERP-X"), ("CON-1", "Customer", "ERP-OTHER")],
    )
    assert verified.verified_contact("CON-1", "ERP-X", db) is False


def test_contact_unverified_when_missing_or_unnamed() -> None:
    db = FakeDB(contacts=set(), links=[("CON-1", "Customer", "ERP-X")])
    assert verified.verified_contact("CON-1", "ERP-X", db) is False
    assert verified.verified_contact(None, "ERP-X", db) is False
    assert verified.verified_contact("", "ERP-X", db) is False
    assert verified.verified_contact("CON-1", None, db) is False
    assert verified.verified_contact("CON-1", "", db) is False


def test_contact_check_reads_only_the_contact_and_its_dynamic_links() -> None:
    db = FakeDB(contacts={"CON-1"}, links=[("CON-1", "Customer", "ERP-X")])
    verified.verified_contact("CON-1", "ERP-X", db)
    assert [kind for kind, _ in db.calls] == ["exists", "get_all"]
    assert db.calls[1][1][0] == verified.DYNAMIC_LINK
