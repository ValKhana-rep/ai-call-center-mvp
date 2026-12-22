"""FLOW-PARITY-DESIGN §2.1 ``management_read.ticket_context`` (commit 2): the Flow route gate and the read rules.

The reads go through an in-memory ``frappe.db`` stand-in (the same approach as ``test_flow_pilot``): every call is
recorded, so the tests can assert which records were read and by which key. The team and permission checks are
patched to the caller's decision in :class:`TestTicketContextRead` and run for real, against patched Frappe reads
(roles, team membership, User Permission rows, permission rights), in :class:`TestScopeComposition`. Nothing is
written to the database, so there is no residue.

Covered: the route gate (SEC-40 in-process part, CTX-12 refusal), the fixed key set (FA-16, FA-17, CTX-11), the
anchor-only activity date (R34-1, CTX-01), the verified mapping and its namespaces (CTX-02, CTX-09), the closed anchor
and the booking query order (CTX-10, CTX-12), the same ``not_found`` for missing and out-of-scope tickets (CTX-03),
the scope composition (CTX-04 to CTX-06), the canary sweep (CTX-07, EGR-05 context rows), the native booking blind
(CTX-08, FA-21), the Nod MCP absence (FA-23) and the audit row (AUD-03).

The route gate is exercised with a request object placed on ``frappe.local``. An authorized Flow request is not
produced by any code path on this branch yet: the Flow transport (commit 1) mints it. Until then the method refuses
every caller.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import frappe
from frappe import permissions as frappe_permissions
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, getdate, now_datetime

from ai_call_center import (
	booking,
	booking_guard,
	boundary,
	flow_context,
	flow_verified,
	nod_access,
	nod_mcp,
	nod_read_audit,
)
from ai_call_center.api import management_read
from ai_call_center.boundary import Forbidden, NotFound, RouteNotSupported
from ai_call_center.nod_access import MANAGER_ROLE, SUPERVISOR_ROLE

TICKET = nod_access.TICKET
TICKET_ID = "HD-TKT-0001"
SIBLING_ID = "HD-TKT-0002"
OTHER_ID = "HD-TKT-0003"
CUSTOMER = "HDC-A"
ERP = "ERP-X"
CONTACT = "CON-1"
APPROVED_STATUSES_OPEN = ("Open", "Paused", "Replied", "")
CLOSED_STATUSES = ("Resolved", "Closed")

# Distinct canaries for the field-type sweep (EGR-05, CTX-07). None of them is a valid preference or service code.
CANARY_NAME = "CNRY-NAME-Q7"
CANARY_PHONE = "CNRY-PHONE-Q7"
CANARY_MAIL = "cnry-mail-q7@invalid.example"
CANARY_ADDRESS = "CNRY-ADDR-Q7 Elm Row"
CANARY_SUBJECT = "CNRY-SUBJ-Q7"
CANARIES = (CANARY_NAME, CANARY_PHONE, CANARY_MAIL, CANARY_ADDRESS, CANARY_SUBJECT)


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
		self.row_reads: list[tuple[str, str]] = []  # reads of several fields of one record (the anchor's own row, step 3)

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
			self.row_reads.append((doctype, name))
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


class _ContextCase(FrappeTestCase):
	"""The shared fixture: the fake site with the seeded records, the audit spies and ``frappe.db``. It patches no
	scope check; the subclasses decide what the team and permission checks answer."""

	def setUp(self) -> None:
		super().setUp()
		self.now = now_datetime()
		self.site = FakeSite()
		self._seed()
		self.audit = patch.object(nod_read_audit, "note_read").start()
		self.refused_audit = patch.object(nod_read_audit, "note_requested_ticket").start()
		patch.object(management_read, "require_record_reader").start()
		patch.object(frappe, "db", self.site).start()
		self.addCleanup(patch.stopall)

	def _seed(
		self, *, status: str = "Open", customer: str | None = CUSTOMER, mapped: str | None = ERP
	) -> None:
		site = self.site
		site.put(
			TICKET,
			TICKET_ID,
			customer=customer,
			contact=CONTACT,
			status_category=status,
			modified=add_to_date(self.now, days=-2),
			agent_group="Team A",
		)
		site.put(
			TICKET,
			SIBLING_ID,
			customer=CUSTOMER,
			contact=CONTACT,
			status_category="Open",
			modified=add_to_date(self.now, days=-4),
			agent_group="Team A",
		)
		site.put(
			TICKET,
			OTHER_ID,
			customer=CUSTOMER,
			contact=CONTACT,
			status_category="Open",
			modified=add_to_date(self.now, days=-4),
			agent_group="Team B",
		)
		site.put("HD Customer", CUSTOMER, erpnext_customer=mapped)
		site.put("Customer", ERP, customer_name="Synthetic Customer X")
		site.put("Contact", CONTACT, contact_preference="Phone")
		site.links.append(
			{"parent": CONTACT, "parenttype": "Contact", "link_doctype": "Customer", "link_name": ERP}
		)
		site.appointments.append(
			{
				"appointment_with": "Customer",
				"party": ERP,
				"status": "Open",
				"scheduled_time": add_to_date(self.now, days=2, hours=1, seconds=30),
				"ai_service_code": "sunrise-sound-bath",
			}
		)
		site.appointments.append(
			{
				"appointment_with": "Customer",
				"party": ERP,
				"status": "Open",
				"scheduled_time": add_to_date(self.now, days=5),
				"ai_service_code": "sunrise-sound-bath",
			}
		)
		# CTX-09: an unrelated ERPNext Customer whose name equals the HD Customer name as text, with a sooner booking.
		site.put("Customer", CUSTOMER, customer_name="Unrelated")
		site.appointments.append(
			{
				"appointment_with": "Customer",
				"party": CUSTOMER,
				"status": "Open",
				"scheduled_time": add_to_date(self.now, days=1),
				"ai_service_code": "sunrise-sound-bath",
			}
		)

	def _plant_canaries(self) -> None:
		"""EGR-05 / CTX-07: a canary in every name, contact and address field the read could reach or the sweep names."""
		site = self.site
		site.rows[TICKET][TICKET_ID].update(raised_by=CANARY_NAME, subject=CANARY_SUBJECT)
		site.rows["HD Customer"][CUSTOMER].update(
			customer_name=CANARY_NAME, email=CANARY_MAIL, phone=CANARY_PHONE
		)
		site.rows["Customer"][ERP].update(
			customer_name=CANARY_NAME,
			email_id=CANARY_MAIL,
			mobile_no=CANARY_PHONE,
			primary_address=CANARY_ADDRESS,
		)
		site.rows["Contact"][CONTACT].update(first_name=CANARY_NAME, email_id=CANARY_MAIL, phone=CANARY_PHONE)
		site.rows.setdefault("Communication", {})["COMM-1"] = {
			"content": CANARY_SUBJECT,
			"sender": CANARY_MAIL,
		}
		for appointment in site.appointments:
			appointment.update(
				customer_name=CANARY_NAME, customer_email=CANARY_MAIL, customer_phone_number=CANARY_PHONE
			)

	def _read(self, ticket_id: str = TICKET_ID) -> dict[str, Any]:
		return management_read.ticket_context_read(ticket_id)


class TestTicketContextRead(_ContextCase):
	def setUp(self) -> None:
		super().setUp()
		patch.object(nod_access, "has_any_user_permission", return_value=False).start()
		patch.object(nod_access, "ticket_in_nod_scope", return_value=True).start()
		patch.object(nod_access, "has_unrestricted_ticket_read", return_value=True).start()

	def test_served_result_has_the_fixed_key_set_and_the_verified_booking(self) -> None:
		data = self._read()
		self.assertEqual(set(data), set(flow_context.KEYS))
		self.assertTrue(data["customer_on_file"])
		self.assertEqual(data["contact_preference"], "Phone")
		self.assertEqual(data["last_ticket_activity_on"], getdate(add_to_date(self.now, days=-2)).isoformat())
		starts = data["next_appointment"]["starts_at"]
		# CTX-09: the soonest booking of ERP-X, never the equal-text customer's; minute precision.
		self.assertEqual(
			starts, add_to_date(self.now, days=2, hours=1, seconds=30).strftime("%Y-%m-%dT%H:%M") + starts[-6:]
		)
		self.assertEqual(data["next_appointment"]["service_code"], "sunrise-sound-bath")
		self.assertNotIn("appointment_id", str(data))

	def test_next_appointment_carries_only_the_starts_at_and_the_service_code(self) -> None:
		# FA-17: no id, version, party or presence flag in the booking part.
		appointment = self._read()["next_appointment"]
		self.assertEqual(set(appointment), set(flow_context.NEXT_APPOINTMENT_KEYS))
		self.assertEqual(appointment["service_code"], "sunrise-sound-bath")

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
		self.site.links.append(
			{"parent": CONTACT, "parenttype": "Contact", "link_doctype": "Customer", "link_name": "ERP-OTHER"}
		)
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

	def test_a_closed_anchor_withholds_every_field_to_the_exact_withheld_shape(self) -> None:
		# FA-17: a closed anchor gives the withheld shape for every field, the booking alike.
		self._seed(status="Resolved")
		data = self._read()
		self.assertEqual(data, flow_context.withheld(TICKET_ID, data["as_of"]))

	def test_only_resolved_and_closed_withhold_the_context(self) -> None:
		# Orchestrator ruling (T19 rule, rev 3.4/3.5): a ticket is open unless its status is Resolved or Closed.
		for status in APPROVED_STATUSES_OPEN:
			self._seed(status=status)
			with self.subTest(status=status):
				data = self._read()
				self.assertTrue(data["customer_on_file"])
				self.assertIsNotNone(data["next_appointment"])
		for status in CLOSED_STATUSES:
			self._seed(status=status)
			with self.subTest(status=status):
				self.assertFalse(self._read()["customer_on_file"])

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
		# CTX-10: an uncatalogued service code is returned as null.
		self.site.appointments[0]["ai_service_code"] = "followup"
		data = self._read()
		self.assertEqual(data["next_appointment"]["service_code"], None)

	def test_next_appointment_names_the_staff_catalogue_treatment_and_not_other(self) -> None:
		# The staff treatment is read where the AI code is blank; "other" is not a catalogue code, so it is null.
		original = dict(self.site.appointments[0])
		for staff, expected in (("salt-and-cedar-ritual", "salt-and-cedar-ritual"), ("other", None)):
			with self.subTest(staff=staff):
				self.site.appointments[0] = {**original, "ai_service_code": None, "staff_service_code": staff}
				self.assertEqual(self._read()["next_appointment"]["service_code"], expected)

	def test_audit_names_the_anchor_and_the_exact_row_count(self) -> None:
		# AUD-03: one read row for the anchor; withheld context counts zero rows.
		self._read()
		self.audit.assert_called_with(row_count=1, ticket_ids=[TICKET_ID])
		self._seed(status="Closed")
		self._read()
		self.audit.assert_called_with(row_count=0, ticket_ids=[TICKET_ID])

	def test_a_past_open_appointment_is_never_the_next_one(self) -> None:
		# §2.1 step 5: scheduled_time > now. An earlier Open booking of the verified customer is not returned.
		self.site.appointments.append(
			{
				"appointment_with": "Customer",
				"party": ERP,
				"status": "Open",
				"scheduled_time": add_to_date(self.now, days=-1),
				"ai_service_code": "sunrise-sound-bath",
			}
		)
		starts = self._read()["next_appointment"]["starts_at"]
		# The seeded future booking (now + 2 days 1 h), not the past one; compared to the minute so a run
		# late in the day does not roll the date over (the fixture adds an hour).
		expected = add_to_date(self.now, days=2, hours=1, seconds=30).strftime("%Y-%m-%dT%H:%M")
		self.assertEqual(starts, expected + starts[-6:])

	def test_canaries_never_reach_the_result_the_audit_or_an_unrelated_read(self) -> None:
		# CTX-07 / EGR-05 (context rows) / FA-16: planted names, contacts and addresses stay out of the output and the audit.
		self._plant_canaries()
		data = self._read()
		wire = json.dumps(data, default=str)
		audit_wire = str(self.audit.call_args)
		for canary in CANARIES:
			self.assertNotIn(canary, wire)
			self.assertNotIn(canary, audit_wire)
		self.assertEqual(set(data), set(flow_context.KEYS))
		self.assertEqual(self.site.reads_of("Communication"), [])

	def test_canaries_stay_out_of_the_withheld_result_too(self) -> None:
		# CTX-07 / EGR-05: a closed anchor with the same canaries planted gives the withheld shape with no canary.
		self._seed(status="Closed")
		self._plant_canaries()
		data = self._read()
		self.assertEqual(data, flow_context.withheld(TICKET_ID, data["as_of"]))
		wire = json.dumps(data, default=str)
		for canary in CANARIES:
			self.assertNotIn(canary, wire)
			self.assertNotIn(canary, str(self.audit.call_args))


class TestScopeComposition(_ContextCase):
	"""CTX-04 to CTX-06 and CTX-08: the real scope helpers run, against patched Frappe reads (roles, team membership,
	User Permission rows and HD Ticket rights). Only the reads the helpers make are replaced."""

	def setUp(self) -> None:
		super().setUp()
		self.roles: list[str] = [SUPERVISOR_ROLE]
		self.teams: list[str] = ["Team A"]
		self.user_permissions: list[str] = []
		self.perms: dict[str, Any] = {"read": 1}
		patch.object(frappe, "get_roles", side_effect=lambda user=None: list(self.roles)).start()
		patch.object(frappe, "get_all", side_effect=self._get_all).start()
		patch.object(frappe, "get_meta", return_value=None).start()
		patch.object(nod_access, "own_teams", side_effect=lambda user: list(self.teams)).start()
		patch.object(
			frappe_permissions, "get_role_permissions", side_effect=lambda *a, **k: dict(self.perms)
		).start()

	def _get_all(self, doctype: str, *args: Any, **kwargs: Any) -> list[str]:
		if doctype == "User Permission":
			return list(self.user_permissions)
		return []

	def _assert_not_found_with_no_context_read(self) -> None:
		with self.assertRaises(NotFound) as cm:
			self._read()
		self.assertEqual(cm.exception.reason, "not_found")
		# the scope check may read the ticket's team (``ticket_in_nod_scope``), but never the anchor's row (step 3)
		self.assertEqual(self.site.row_reads, [])
		self.assertEqual(self.site.reads_of(booking.APPOINTMENT), [])

	def test_a_supervisor_of_the_ticket_team_with_unrestricted_read_is_served(self) -> None:
		# Positive control: the composition serves the scope the other tests refuse.
		self.assertTrue(self._read()["customer_on_file"])

	def test_a_docshare_alone_gets_not_found(self) -> None:
		# CTX-04: a DocShare is not a Nod role and not a team member, and no scope helper consults shares.
		self.roles, self.teams, self.perms = [], [], {}
		self._assert_not_found_with_no_context_read()

	def test_a_user_permission_holder_gets_not_found(self) -> None:
		# CTX-04: any User Permission row refuses the read (X-07, fail closed).
		self.user_permissions = ["UP-1"]
		self._assert_not_found_with_no_context_read()

	def test_a_removed_unrestricted_read_gets_not_found(self) -> None:
		# CTX-04: the read right is only owner-scoped (the If Owner flag set), so the unrestricted read is gone.
		self.perms = {"read": 1, "if_owner": {"read": 1}}
		self._assert_not_found_with_no_context_read()

	def test_team_membership_revoked_between_two_calls_gets_not_found(self) -> None:
		# CTX-05: the first call is served; once the team is revoked the second call gets not_found.
		self.assertTrue(self._read()["customer_on_file"])
		self.site.row_reads.clear()  # the first call read the anchor's row; the second must not
		self.site.spy.clear()
		self.teams = []
		self._assert_not_found_with_no_context_read()

	def test_a_manager_at_the_body_gets_not_found(self) -> None:
		# CTX-06 (body): a manager holds no team scope on an individual ticket.
		self.roles = [MANAGER_ROLE]
		self._assert_not_found_with_no_context_read()

	def test_a_manager_only_owner_is_refused_at_the_gate_with_role_missing(self) -> None:
		# CTX-06 (gate): the Flow target row is the supervisor row (the method itself admits both Nod roles, so that a manager
		# reaches the body and gets not_found); a manager-only principal is refused role_missing before the body runs.
		from ai_call_center import flow_guard

		target = "ai_call_center.api.management_read.ticket_context"
		spec = boundary.REGISTRY[frappe.get_attr(target)]
		row = flow_guard.FLOW_TARGETS[target]
		self.assertEqual(row.roles, (SUPERVISOR_ROLE,))
		with patch.object(boundary, "_user_state", return_value=(True, {MANAGER_ROLE})):
			refusal = nod_mcp.target_refusal(row, spec, "manager@example.invalid", {"ticket_id": TICKET_ID})
		self.assertIsInstance(refusal, nod_mcp.TargetRefusal)
		self.assertEqual(refusal.reason, "role_missing")
		with patch.object(boundary, "_user_state", return_value=(True, {SUPERVISOR_ROLE})):
			self.assertEqual(
				nod_mcp.target_refusal(row, spec, "supervisor@example.invalid", {"ticket_id": TICKET_ID})[0],
				SUPERVISOR_ROLE,
			)

	def test_a_supervisor_native_appointment_contact_and_event_queries_return_nothing(self) -> None:
		# CTX-08 / FA-21: the native permission query condition is 1=0 for a Nod-only principal, for every booking doctype.
		self.roles = [SUPERVISOR_ROLE]
		for doctype in ("Appointment", "Contact", "Event"):
			with self.subTest(doctype=doctype):
				self.assertEqual(
					booking_guard.ai_blind_query_conditions("supervisor@example.invalid", doctype), "1=0"
				)

	def test_ticket_context_is_not_a_nod_mcp_target(self) -> None:
		# FA-23: absent from the Nod MCP target table and from every tools/list definition.
		self.assertFalse(any("ticket_context" in name for name in nod_mcp.TARGETS))
		with patch.object(nod_mcp, "_listed_reports", return_value=()):
			for held in (
				frozenset({SUPERVISOR_ROLE}),
				frozenset({MANAGER_ROLE}),
				frozenset({SUPERVISOR_ROLE, MANAGER_ROLE}),
			):
				with self.subTest(held=sorted(held)):
					self.assertNotIn("ticket_context", json.dumps(nod_mcp.call_method_definition(held)))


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
