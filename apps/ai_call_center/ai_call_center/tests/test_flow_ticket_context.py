"""FLOW-PARITY-DESIGN §2.1 ``management_read.ticket_context`` (commit 2): the Flow route gate and the read rules.

The reads go through an in-memory ``frappe.db`` stand-in (the same approach as ``test_flow_pilot``): every call is
recorded, so the tests can assert which records were read and by which key. The scope checks are patched to the
caller's decision, because the team and permission fixtures are covered by ``test_nod02b_read_tools``. Nothing is
written to the database, so there is no residue.

Covered: the route gate (SEC-40 in-process part, CTX-12 refusal), the fixed key set (FA-16, CTX-11), the anchor-only
activity date (R34-1, CTX-01), the verified mapping and its namespaces (CTX-02, CTX-09), the closed anchor and the
booking query order (CTX-10, CTX-12), the same ``not_found`` for missing and out-of-scope tickets (CTX-03) and the
audit row (AUD-03).

The route gate is exercised with a request object placed on ``frappe.local``. An authorized Flow request is not
produced by any code path on this branch yet: the Flow transport (commit 1) mints it. Until then the method refuses
every caller.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, getdate, now_datetime

from ai_call_center import booking, boundary, flow_context, flow_verified, nod_access, nod_read_audit
from ai_call_center.api import management_read
from ai_call_center.boundary import NotFound, RouteNotSupported

TICKET = nod_access.TICKET
TICKET_ID = "HD-TKT-0001"
SIBLING_ID = "HD-TKT-0002"
OTHER_ID = "HD-TKT-0003"
CUSTOMER = "HDC-A"
ERP = "ERP-X"
CONTACT = "CON-1"


class FakeSite:
	"""An in-memory ``frappe.db`` for the methods ``ticket_context`` and the verified helpers use.

	``rows[doctype][name]`` holds a record's fields; ``links`` holds Dynamic Link rows; ``appointments`` holds
	Appointment rows. ``spy`` records ``(method, doctype, argument)`` for every read.
	"""

	def __init__(self) -> None:
		self.rows: dict[str, dict[str, dict[str, Any]]] = {}
		self.links: list[dict[str, Any]] = []
		self.appointments: list[dict[str, Any]] = []
		self.spy: list[tuple[str, str, Any]] = []

	def put(self, doctype: str, name: str, **fields: Any) -> None:
		self.rows.setdefault(doctype, {})[name] = dict(fields)

	def exists(self, doctype: str, name: Any = None) -> str | None:
		self.spy.append(("exists", doctype, name))
		return name if name in self.rows.get(doctype, {}) else None

	def get_value(
		self, doctype: str, name: str, fieldname: Any = None, as_dict: bool = False, **_: Any
	) -> Any:
		self.spy.append(("get_value", doctype, name))
		row = self.rows.get(doctype, {}).get(name)
		if isinstance(fieldname, list):
			if row is None:
				return None
			return SimpleNamespace(**{field: row.get(field) for field in fieldname})
		return None if row is None else row.get(fieldname)

	def get_all(
		self,
		doctype: str,
		filters: Any = None,
		fields: Any = None,
		pluck: str | None = None,
		order_by: str | None = None,
		limit: int | None = None,
		**_: Any,
	) -> list[Any]:
		self.spy.append(("get_all", doctype, filters))
		if doctype == flow_verified.DYNAMIC_LINK:
			matches = [
				link["link_name"]
				for link in self.links
				if link["parent"] == filters.get("parent")
				and link["parenttype"] == filters.get("parenttype")
				and link["link_doctype"] == filters.get("link_doctype")
			]
			return matches
		if doctype == flow_verified.HD_CUSTOMER:
			return [
				name
				for name, row in self.rows.get(doctype, {}).items()
				if row.get("erpnext_customer") == filters.get("erpnext_customer")
			]
		if doctype == booking.APPOINTMENT:
			return self._appointments(filters, fields or [], order_by, limit)
		return []

	def _appointments(
		self, triples: list[list[Any]], fields: list[str], order_by: str | None, limit: int | None
	) -> list[SimpleNamespace]:
		matched = []
		for row in self.appointments:
			keep = True
			for field, op, value in triples:
				if op == "=" and row.get(field) != value:
					keep = False
				if op == ">" and not row.get(field) > value:
					keep = False
			if keep:
				matched.append(row)
		if order_by and order_by.startswith("scheduled_time"):
			matched.sort(key=lambda row: row["scheduled_time"])
		if limit is not None:
			matched = matched[:limit]
		return [SimpleNamespace(**{field: row.get(field) for field in fields}) for row in matched]

	def commit(self) -> None:
		"""Nothing is staged: the fake writes nothing. FrappeTestCase's teardown calls these on ``frappe.db``."""

	def rollback(self) -> None:
		"""See :meth:`commit`."""

	def reads_of(self, doctype: str) -> list[tuple[str, str, Any]]:
		return [entry for entry in self.spy if entry[1] == doctype and entry[0] in ("get_value", "get_all")]


def _without_as_of(data: dict[str, Any]) -> dict[str, Any]:
	"""``as_of`` has second precision and moves between two reads; every other field is compared."""
	return {key: value for key, value in data.items() if key != "as_of"}


def _request(route: str, authorized: bool) -> boundary.AIRequest:
	req = boundary.AIRequest(
		method="ai_call_center.api.management_read.ticket_context",
		route=route,
		canonical=True,
		correlation_id="flow-ctx-test",
	)
	req.authorized = authorized
	return req


class TestFlowRouteGate(FrappeTestCase):
	def _refused(self, req: boundary.AIRequest | None) -> bool:
		with patch.object(frappe.local, "ai_request", req, create=True):
			try:
				management_read._require_flow_request()
			except RouteNotSupported:
				return True
		return False

	def test_no_request_is_refused(self) -> None:
		self.assertTrue(self._refused(None))

	def test_every_non_flow_route_is_refused(self) -> None:
		# SEC-40 / FA-23: REST v1, cmd, v2, MCP and in-process callers never reach the read.
		for route in ("v1", "v2", "cmd", "mcp", "other", "internal"):
			self.assertTrue(self._refused(_request(route, authorized=True)), route)

	def test_flow_route_without_the_authorization_mark_is_refused(self) -> None:
		self.assertTrue(self._refused(_request("flow", authorized=False)))

	def test_only_an_authorized_flow_request_passes(self) -> None:
		self.assertFalse(self._refused(_request("flow", authorized=True)))


class TestTicketContextRead(FrappeTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.now = now_datetime()
		self.site = FakeSite()
		self._seed()
		self.audit = patch.object(nod_read_audit, "note_read").start()
		self.refused_audit = patch.object(nod_read_audit, "note_requested_ticket").start()
		patch.object(management_read, "require_record_reader").start()
		patch.object(nod_access, "has_any_user_permission", return_value=False).start()
		patch.object(nod_access, "ticket_in_nod_scope", return_value=True).start()
		patch.object(nod_access, "has_unrestricted_ticket_read", return_value=True).start()
		patch.object(frappe, "db", self.site).start()
		self.addCleanup(patch.stopall)

	def _seed(self, *, status: str = "Open", customer: str | None = CUSTOMER, mapped: str | None = ERP) -> None:
		site = self.site
		site.put(TICKET, TICKET_ID, customer=customer, contact=CONTACT, status_category=status,
			modified=add_to_date(self.now, days=-2), agent_group="Team A")
		site.put(TICKET, SIBLING_ID, customer=CUSTOMER, contact=CONTACT, status_category="Open",
			modified=add_to_date(self.now, days=-4), agent_group="Team A")
		site.put(TICKET, OTHER_ID, customer=CUSTOMER, contact=CONTACT, status_category="Open",
			modified=add_to_date(self.now, days=-4), agent_group="Team B")
		site.put("HD Customer", CUSTOMER, erpnext_customer=mapped)
		site.put("Customer", ERP, customer_name="Synthetic Customer X")
		site.put("Contact", CONTACT, contact_preference="Phone")
		site.links.append({"parent": CONTACT, "parenttype": "Contact", "link_doctype": "Customer", "link_name": ERP})
		site.appointments.append({"appointment_with": "Customer", "party": ERP, "status": "Open",
			"scheduled_time": add_to_date(self.now, days=2, hours=1, seconds=30), "ai_service_code": "consultation"})
		site.appointments.append({"appointment_with": "Customer", "party": ERP, "status": "Open",
			"scheduled_time": add_to_date(self.now, days=5), "ai_service_code": "consultation"})
		# CTX-09: an unrelated ERPNext Customer whose name equals the HD Customer name as text, with a sooner booking.
		site.put("Customer", CUSTOMER, customer_name="Unrelated")
		site.appointments.append({"appointment_with": "Customer", "party": CUSTOMER, "status": "Open",
			"scheduled_time": add_to_date(self.now, days=1), "ai_service_code": "consultation"})

	def _read(self, ticket_id: str = TICKET_ID) -> dict[str, Any]:
		return management_read.ticket_context_read(ticket_id)

	def test_served_result_has_the_fixed_key_set_and_the_verified_booking(self) -> None:
		data = self._read()
		self.assertEqual(set(data), set(flow_context.KEYS))
		self.assertTrue(data["customer_on_file"])
		self.assertEqual(data["contact_preference"], "Phone")
		self.assertEqual(data["last_ticket_activity_on"], getdate(add_to_date(self.now, days=-2)).isoformat())
		starts = data["next_appointment"]["starts_at"]
		# CTX-09: the soonest booking of ERP-X, never the equal-text customer's; minute precision.
		self.assertEqual(starts, add_to_date(self.now, days=2, hours=1).strftime("%Y-%m-%dT%H:%M") + starts[-6:])
		self.assertEqual(data["next_appointment"]["service_code"], "consultation")
		self.assertNotIn("appointment_id", str(data))

	def test_only_the_anchor_is_read_from_hd_ticket(self) -> None:
		# CTX-11 / R34-1: after the scope check, one HD Ticket read by name, and no HD Ticket query by customer.
		self._read()
		self.assertEqual(
			[entry for entry in self.site.reads_of(TICKET) if entry[0] == "get_all"],
			[],
		)
		self.assertEqual(
			[entry[2] for entry in self.site.reads_of(TICKET) if entry[0] == "get_value"],
			[TICKET_ID],
		)

	def test_sibling_edits_never_change_the_activity_date_but_an_anchor_edit_does(self) -> None:
		before = _without_as_of(self._read())
		self.site.rows[TICKET][SIBLING_ID]["modified"] = add_to_date(self.now, hours=-1)
		self.assertEqual(_without_as_of(self._read()), before)
		moved = add_to_date(self.now, hours=-1)
		self.site.rows[TICKET][TICKET_ID]["modified"] = moved
		self.assertEqual(self._read()["last_ticket_activity_on"], getdate(moved).isoformat())
		self.assertNotEqual(_without_as_of(self._read()), before)

	def test_contact_linked_to_two_customers_drops_only_the_preference(self) -> None:
		# CTX-02: the contact is not verified, so its preference is null; the other fields are unchanged.
		baseline = self._read()
		self.site.links.append({"parent": CONTACT, "parenttype": "Contact", "link_doctype": "Customer",
			"link_name": "ERP-OTHER"})
		data = self._read()
		self.assertIsNone(data["contact_preference"])
		self.assertTrue(data["customer_on_file"])
		self.assertEqual(data["next_appointment"], baseline["next_appointment"])

	def test_closed_anchor_withholds_everything_and_reads_no_booking(self) -> None:
		# CTX-10 / CTX-12: a closed ticket unlocks nothing and the Appointment query is never issued.
		self._seed(status="Closed")
		data = self._read()
		self.assertFalse(data["customer_on_file"])
		self.assertIsNone(data["next_appointment"])
		self.assertEqual(self.site.reads_of(booking.APPOINTMENT), [])

	def test_missing_or_ambiguous_mapping_withholds_and_reads_no_booking(self) -> None:
		# CTX-02 / CTX-09 / CTX-12: no verified customer means no booking query.
		self._seed(mapped=None)
		data = self._read()
		self.assertFalse(data["customer_on_file"])
		self.assertIsNone(data["contact_preference"])
		self.assertEqual(self.site.reads_of(booking.APPOINTMENT), [])

	def test_ticket_without_a_customer_is_withheld(self) -> None:
		# FA-22: a ticket with no customer gives the withheld shape.
		self._seed(customer=None)
		data = self._read()
		self.assertFalse(data["customer_on_file"])
		self.assertIsNone(data["last_ticket_activity_on"])

	def test_missing_and_out_of_scope_tickets_give_the_same_not_found(self) -> None:
		# CTX-03: a guessed ticket and an out-of-scope one are indistinguishable.
		with self.assertRaises(NotFound) as missing:
			self._read("HD-TKT-9999")
		with patch.object(nod_access, "ticket_in_nod_scope", return_value=False):
			with self.assertRaises(NotFound) as out_of_scope:
				self._read(TICKET_ID)
		self.assertEqual(str(missing.exception), str(out_of_scope.exception))
		self.assertEqual(self.site.reads_of(booking.APPOINTMENT), [])

	def test_other_service_code_is_returned_as_null(self) -> None:
		# CTX-10: only booking.SERVICE_CODE is returned.
		self.site.appointments[0]["ai_service_code"] = "followup"
		data = self._read()
		self.assertEqual(data["next_appointment"]["service_code"], None)

	def test_audit_names_the_anchor_and_the_exact_row_count(self) -> None:
		# AUD-03: one read row for the anchor; withheld context counts zero rows.
		self._read()
		self.audit.assert_called_with(row_count=1, ticket_ids=[TICKET_ID])
		self._seed(status="Closed")
		self._read()
		self.audit.assert_called_with(row_count=0, ticket_ids=[TICKET_ID])

	def test_a_past_open_appointment_is_never_the_next_one(self) -> None:
		# §2.1 step 5: scheduled_time > now. An earlier Open booking of the verified customer is not returned.
		self.site.appointments.append({"appointment_with": "Customer", "party": ERP, "status": "Open",
			"scheduled_time": add_to_date(self.now, days=-1), "ai_service_code": "consultation"})
		starts = self._read()["next_appointment"]["starts_at"]
		self.assertTrue(starts.startswith(add_to_date(self.now, days=2).strftime("%Y-%m-%d")))
