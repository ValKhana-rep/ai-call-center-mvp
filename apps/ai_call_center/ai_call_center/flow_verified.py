"""Verified customer and contact relationships for the Flow assistant (FLOW-PARITY-DESIGN Revision 3.4, §2.1 steps 4.1-4.4).

These two helpers are the one definition of "verified relationship". ``ticket_context`` (management_read) and the Flow
own-scope name refusal (T19, flow_guard) both call them, so the two cannot drift (NAME-17).

* :func:`verified_customer` maps an HD Ticket's ``customer`` (HD Customer) to one ERPNext ``Customer`` through the
  Helpdesk ``erpnext_customer`` link, with a reverse-uniqueness check. Names are never compared as text.
* :func:`verified_contact` checks that a Contact's Dynamic Links to ``Customer`` are exactly the verified ERPNext
  customer. It is used only for ``contact_preference`` and for name matching.

The functions take an optional ``db`` reader with the same method names as ``frappe.db`` (``get_value``, ``exists``,
``get_all``). When it is omitted, ``frappe.db`` is used. That keeps this module free of a Frappe import, so the root
suite can test it with an in-memory reader. Every value these functions read is used only as a query key: none is
returned, logged or put in an exception, except the verified ERPNext customer name that the caller asked for.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

HD_CUSTOMER = "HD Customer"
CUSTOMER = "Customer"
CONTACT = "Contact"
DYNAMIC_LINK = "Dynamic Link"


class Reader(Protocol):
	"""The subset of ``frappe.db`` these helpers use."""

	def get_value(self, doctype: str, name: str, fieldname: str) -> Any: ...

	def exists(self, doctype: str, name: str) -> Any: ...

	def get_all(
		self, doctype: str, filters: Mapping[str, Any] | None = None, pluck: str | None = None
	) -> list[Any]: ...


def _reader(db: Reader | None) -> Reader:
	if db is not None:
		return db
	import frappe  # local import: the module stays importable without a site

	return frappe.db


def verified_customer(hd: str | None, db: Reader | None = None) -> str | None:
	"""Step 4.1-4.3: the ERPNext ``Customer`` name verified for HD Customer ``hd``, or None (withhold).

	None when ``hd`` is empty, the HD Customer has no ``erpnext_customer``, that ERPNext Customer does not exist, or
	more than one HD Customer is synced to the same ERPNext Customer (ambiguous).
	"""
	reader = _reader(db)
	if not hd:
		return None
	erp = reader.get_value(HD_CUSTOMER, hd, "erpnext_customer")
	if not erp:
		return None
	if not reader.exists(CUSTOMER, str(erp)):
		return None
	owners = reader.get_all(HD_CUSTOMER, filters={"erpnext_customer": erp}, pluck="name")
	if [str(owner) for owner in owners] != [hd]:
		return None
	return str(erp)


def verified_contact(contact: str | None, erp: str | None, db: Reader | None = None) -> bool:
	"""Step 4.4: True when Contact ``contact`` exists and its Dynamic Links to ``Customer`` are exactly ``{erp}``.

	A contact with no Customer link, a link to another customer only, or links to two customers is not verified.
	"""
	reader = _reader(db)
	if not contact or not erp:
		return False
	if not reader.exists(CONTACT, contact):
		return False
	links = reader.get_all(
		DYNAMIC_LINK,
		filters={"parenttype": CONTACT, "parent": contact, "link_doctype": CUSTOMER},
		pluck="link_name",
	)
	return {str(link) for link in links} == {erp}
