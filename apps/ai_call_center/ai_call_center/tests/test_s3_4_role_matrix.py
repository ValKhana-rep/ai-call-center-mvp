"""S3-4 executable role and permission matrix (CI): every cell of ``tests/data/role_matrix.json`` is evaluated as the
fixture user it names, with the code that decides access today.

Native reuse (not copied): Helpdesk ``hd_ticket.has_permission`` (hd_ticket.py:1523) and ``permission_query``
(:1565), ``helpdesk/extends/comment.py:57`` (ticket comments are agent-only), ``helpdesk.utils.is_agent`` (utils.py:45),
Frappe ``has_permission`` (doc-level for records, role-level when the cell target is ``any``) and ``get_list``
(permission query conditions). ACC: ``handoff.staff_refusal`` (handoff.py:88), ``handoff.ticket_permitted`` (:118),
``handoff.escalation_recipients`` (:383), ``nod_mcp.principal_refusal`` (:446), ``flow_guard.FLOW_PILOT_ROLES``
(:214), and the has_permission hooks in ``hooks.py`` (ticket_guard, nod_access, booking_guard, management). Fixtures:
``support.Residue.user`` (support.py:331), ``kb_tkt2_support.TicketResidue`` (agent, team, ticket, contact, hd_customer)
and ``test_book03_3_tools.BookingToolsTestCase`` for Appointment, Event and ToDo.

Principals and targets are created as Administrator (Helpdesk's ``has_permission`` allows a ticket's owner, so a guest is
never made an HD Customer Manager and no ticket is made by a guest). The session user is set for every check, and
``reset_ai_request_state`` runs after each cell so the first-denial record cannot leak into the next cell.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import frappe
from frappe.tests.utils import FrappeTestCase

from ai_call_center import boundary, handoff
from ai_call_center.flow_guard import FLOW_PILOT_ROLES
from ai_call_center.nod_mcp import principal_refusal
from ai_call_center.tests import role_matrix as rm
from ai_call_center.tests.kb_tkt2_support import TicketResidue
from ai_call_center.tests.support import PREFIX, Residue, reset_ai_request_state, unique
from ai_call_center.tests.test_book03_3_tools import BookingToolsTestCase
from ai_call_center.tests.test_boundary import BoundaryTestCase

TICKET = "HD Ticket"
TP_LOG = "TP Call Log"
CRM_LOG = "CRM Call Log"
NATIVE_PTYPES = frozenset({"read", "write", "create", "delete", "export", "print"})
TICKET_COMMENT = frozenset({"HD Ticket", "Comment"})
BOOKING = frozenset({"Appointment", "Event", "Event Participants", "ToDo"})
CONTACT_CALL = frozenset({"Contact", TP_LOG, CRM_LOG})
FLOW_ROLE = frozenset({"Flow Pilot", "Role"})
HANDOFF_ACTIONS = frozenset({"join_call", "escalation_recipient"})
AI_SURFACES = frozenset(boundary.PROTECTED_DOCTYPES)
CHILD_PARENTS = {"AI Operation Event": "AI Operation", "Event Participants": "Event"}
GROUP_SURFACES: dict[str, frozenset[str]] = {
	"ticket_comment": TICKET_COMMENT,
	"handoff": frozenset({TICKET}),
	"booking": BOOKING,
	"contact_call": CONTACT_CALL,
	"flow_role": FLOW_ROLE,
	"ai_doctype": AI_SURFACES,
	"transcript": frozenset({rm.TRANSCRIPT_DOCTYPE}),
}
MATRIX = rm.load_matrix()
DEFAULTS = MATRIX["council_defaults"]
PRINCIPALS = MATRIX["principals"]


def _doc_path() -> Path:
	"""The committed markdown view. CI copies the app into the bench, so ``$GITHUB_WORKSPACE`` comes first."""
	roots: list[Path] = []
	if os.environ.get("GITHUB_WORKSPACE"):
		roots.append(Path(os.environ["GITHUB_WORKSPACE"]))
	roots.append(Path(__file__).resolve().parents[4])
	for root in roots:
		candidate = root / "docs" / "generated" / "ROLE_MATRIX.md"
		if candidate.is_file():
			return candidate
	return roots[-1] / "docs" / "generated" / "ROLE_MATRIX.md"


DOC_PATH = _doc_path()
# Plan rows that cannot be cells yet (BUSINESS-ACCEPTANCE-PLAN.md section 3); each must appear in the deferral list.
REQUIRED_DEFERRALS = (
	"place a call",
	"priority, team or agent",
	"portal session",
	"bell",
	"list cells",
	"hd ticket ticket_a",
	"crm call log",
)


def group_of(cell: dict) -> str:
	"""The test group that evaluates a cell; ``unrouted`` fails ``test_every_cell_is_evaluated``."""
	surface, action = cell["surface"], cell["action"]
	if surface == rm.TRANSCRIPT_DOCTYPE:
		return "transcript"
	if action in HANDOFF_ACTIONS:
		return "handoff"
	if surface in FLOW_ROLE:
		return "flow_role"
	if surface in AI_SURFACES:
		return "ai_doctype"
	if surface in BOOKING:
		return "booking"
	if surface in TICKET_COMMENT:
		return "ticket_comment"
	if surface in CONTACT_CALL:
		return "contact_call"
	return "unrouted"


class Fixture:
	"""Users and records of one test: ``users`` maps a principal key to its user, ``names`` a target to a record."""

	def __init__(self) -> None:
		self.users: dict[str, str] = {}
		self.names: dict[str, str] = {}


# --- evaluation -----------------------------------------------------------------------------------


@contextmanager
def as_user(user: str) -> Iterator[None]:
	frappe.set_user(user)
	try:
		yield
	finally:
		reset_ai_request_state()
		frappe.set_user("Administrator")


def listed(doctype: str, name: str, user: str) -> bool:
	"""``name`` is in the user's ``get_list`` (the permission query conditions decide the rows)."""
	try:
		return name in frappe.get_list(doctype, filters={"name": name}, pluck="name")
	except frappe.PermissionError:
		return False


def actual_allowed(cell: dict, fixture: Fixture) -> bool:
	"""What the code decides for one cell, as the cell's principal, with the session user set to it."""
	user = fixture.users[cell["principal"]]
	action = cell["action"]
	name = None if cell["target"] == rm.ANY else fixture.names.get(cell["target"])
	with as_user(user):
		if action in NATIVE_PTYPES:
			surface = cell["surface"]
			# A child table has no role rows of its own; its parent decides (Frappe needs the parent DocType).
			parent = CHILD_PARENTS.get(surface)
			return bool(
				frappe.has_permission(surface, action, doc=name, user=user, parent_doctype=parent)
			)
		if action == "list":
			return listed(cell["surface"], str(name), user)
		if action == "escalation_recipient":
			return user in handoff.escalation_recipients(str(name))
		if action == "join_call":
			return handoff.staff_refusal(user, fresh=True) is None and handoff.ticket_permitted(user, str(name))
		if action == "flow_role_eligible":
			roles = set(frappe.get_roles(user))
			return (
				bool(roles & set(FLOW_PILOT_ROLES))
				and principal_refusal(user, roles, check_enabled=True) is None
				and "System Manager" not in roles
			)
		if action == "role_exists":
			return bool(frappe.db.exists("Role", name))
	raise AssertionError(f"no evaluator for action {action}")


def evaluate(test: FrappeTestCase, cells: list[dict], fixture: Fixture) -> None:
	"""Every cell against its resolved expectation; one failure at the end names every mismatch (keys only)."""
	mismatches: list[str] = []
	for cell in cells:
		expected = rm.resolve_expect(cell, DEFAULTS)
		with test.subTest(
			principal=cell["principal"], surface=cell["surface"], target=cell["target"], action=cell["action"]
		):
			got = rm.ALLOW if actual_allowed(cell, fixture) else rm.DENY
			if got != expected:
				mismatches.append(
					f"{cell['principal']}/{cell['surface']}/{cell['target']}/{cell['action']}: "
					f"expected {expected}, got {got}"
				)
	test.assertEqual(mismatches, [], "role matrix mismatches (keys only)")


# --- fixtures -------------------------------------------------------------------------------------


def restrict_tickets_by_team(test: FrappeTestCase) -> None:
	"""Helpdesk team restriction on, tickets without a team hidden (handoff01 pattern, restored in cleanup)."""
	frappe.db.rollback()
	fields = ("restrict_tickets_by_agent_group", "do_not_restrict_tickets_without_an_agent_group")
	original = {field: frappe.db.get_single_value("HD Settings", field) for field in fields}

	def restore() -> None:
		frappe.db.rollback()
		for field, value in original.items():
			frappe.db.set_single_value("HD Settings", field, value)
		frappe.db.commit()

	test.addCleanup(restore)
	frappe.db.set_single_value("HD Settings", "restrict_tickets_by_agent_group", 1)
	frappe.db.set_single_value("HD Settings", "do_not_restrict_tickets_without_an_agent_group", 0)
	frappe.db.commit()


def staff_with_agent(residue: Residue, tickets: TicketResidue, label: str, role: str) -> str:
	"""A desk user with a Helpdesk role and an active HD Agent record (``is_agent`` follows the record)."""
	principal = residue.user(label, [role])
	frappe.set_user("Administrator")
	frappe.get_doc(
		{"doctype": "HD Agent", "user": principal.user, "agent_name": label, "is_active": 1}
	).insert(ignore_permissions=True)
	frappe.db.commit()
	tickets.agents.append(principal.user)
	return principal.user


def guest_contact(tickets: TicketResidue, user: str) -> str:
	frappe.set_user("Administrator")
	doc = frappe.get_doc(
		{
			"doctype": "Contact",
			"first_name": unique("guest"),
			"email_ids": [{"email_id": user, "is_primary": 1}],
		}
	).insert(ignore_permissions=True)
	frappe.db.commit()
	tickets.contacts.append(doc.name)
	return str(doc.name)


def team_ticket(tickets: TicketResidue, team: str, contact: str | None, raised_by: str) -> str:
	"""A ticket made by Administrator (no assignment runs), then given its team and its raiser."""
	name = tickets.ticket(contact=contact)
	frappe.db.set_value(TICKET, name, {"agent_group": team, "raised_by": raised_by or None})
	frappe.db.commit()
	return name


def comment_on(ticket: str) -> str:
	frappe.set_user("Administrator")
	doc = frappe.get_doc(
		{
			"doctype": "Comment",
			"comment_type": "Comment",
			"reference_doctype": TICKET,
			"reference_name": ticket,
			"content": unique("note"),
		}
	).insert(ignore_permissions=True)
	frappe.db.commit()
	return str(doc.name)


def call_log(doctype: str, label: str) -> str:
	frappe.set_user("Administrator")
	fields = {"doctype": doctype, "id": unique(label), "from": "+1 555 010 0101", "to": "+1 555 010 0102"}
	fields.update({"status": "Completed", "type": "Incoming"})
	if doctype == TP_LOG:
		fields["telephony_medium"] = "Manual"
	doc = frappe.get_doc(fields).insert(ignore_permissions=True)
	frappe.db.commit()
	return str(doc.name)


def remove_call_logs() -> None:
	"""Both call logs created by the matrix (id prefix), removed as Administrator."""
	frappe.db.rollback()
	frappe.set_user("Administrator")
	for doctype in (TP_LOG, CRM_LOG):
		for name in frappe.get_all(doctype, filters={"id": ["like", f"{PREFIX}-%"]}, pluck="name"):
			frappe.delete_doc(doctype, name, ignore_permissions=True, force=True, delete_permanently=True)
	frappe.db.commit()


def remove_transcripts() -> None:
	"""The matrix transcript (call key prefix), deleted past the guarded controller."""
	frappe.db.rollback()
	frappe.set_user("Administrator")
	names = frappe.get_all(
		rm.TRANSCRIPT_DOCTYPE, filters={"call_key": ["like", f"{PREFIX}-%"]}, pluck="name"
	)
	for name in names:
		frappe.db.delete("DocShare", {"share_doctype": rm.TRANSCRIPT_DOCTYPE, "share_name": name})
		frappe.db.delete(rm.TRANSCRIPT_DOCTYPE, {"name": name})
	frappe.db.commit()


def transcript_for(ticket: str) -> str:
	"""One AI Call Transcript of the ticket, written in ``boundary.trusted_write`` as S1-8 does."""
	frappe.set_user("Administrator")
	doc = frappe.get_doc(
		{
			"doctype": rm.TRANSCRIPT_DOCTYPE,
			"ai_session": unique("session"),
			"call_key": unique("call"),
			"ticket": ticket,
			"segment_count": 0,
			"segments": "[]",
		}
	)
	with boundary.trusted_write():
		doc.insert(ignore_permissions=True)
	frappe.db.commit()
	return str(doc.name)


def build_fixture(test: BoundaryTestCase) -> Fixture:
	residue = test.residue
	tickets = TicketResidue(residue)
	test.addCleanup(tickets.cleanup)
	test.addCleanup(remove_call_logs)
	restrict_tickets_by_team(test)
	fixture = Fixture()
	users = fixture.users
	users["guest_a"] = residue.user("guest-a", ["HD Customer"], keys=False).user
	users["guest_b"] = residue.user("guest-b", ["HD Customer"], keys=False).user
	users["d05"] = tickets.agent("d05").user
	users["agent_other"] = tickets.agent("agent-other").user
	users["agent_manager"] = staff_with_agent(residue, tickets, "agent-manager", "Agent Manager")
	users["supervisor"] = residue.user("supervisor", ["AI Team Supervisor"]).user
	users["mis_mgr"] = residue.user("mis-mgr", ["AI Operations Manager"]).user
	users["sales"] = residue.user("sales", ["Sales User"]).user
	users["sysmgr"] = residue.user("sysmgr", ["System Manager"]).user
	users["administrator"] = "Administrator"  # O7: Administrator is a transcript reader; it is never a fixture user
	users["ai_receptionist"] = residue.user("ai-receptionist", [boundary.AI_RECEPTIONIST]).user
	users["ai_runtime"] = residue.user("ai-runtime", [boundary.AI_TRUSTED_RUNTIME]).user
	users["ai_automation"] = residue.user("ai-automation", [boundary.AI_AUTOMATION]).user
	users["sysmgr_ai"] = residue.user("sysmgr-ai", ["System Manager", boundary.AI_AUTOMATION]).user
	fd = tickets.team([users["d05"], users["agent_manager"], users["supervisor"]])  # Front Desk
	other = tickets.team([users["agent_other"]])
	contact_a = guest_contact(tickets, users["guest_a"])
	contact_b = guest_contact(tickets, users["guest_b"])
	tickets.hd_customer(contact_a)
	tickets.hd_customer(contact_b)
	names = fixture.names
	names["ticket_a"] = team_ticket(tickets, fd, contact_a, users["guest_a"])
	names["ticket_b"] = team_ticket(tickets, fd, contact_b, users["guest_b"])
	names["ticket_other"] = team_ticket(tickets, other, None, "")
	names["comment_a"] = comment_on(names["ticket_a"])
	names["comment_b"] = comment_on(names["ticket_b"])
	names["contact_b"] = contact_b
	names["tp_call_log"] = call_log(TP_LOG, "tp")
	names["crm_call_log"] = call_log(CRM_LOG, "crm")
	names["acc_flow_pilot_role"] = "ACC Flow Pilot"
	if frappe.db.exists("DocType", rm.TRANSCRIPT_DOCTYPE):
		test.addCleanup(remove_transcripts)  # LIFO: runs before the ticket cleanup it links
		names[rm.TRANSCRIPT_RECORD] = transcript_for(names["ticket_a"])
	return fixture


# --- tests: documents and structure (no fixtures) -------------------------------------------------


class TestMatrixDocuments(FrappeTestCase):
	def test_matrix_is_well_formed(self) -> None:
		problems = rm.well_formed_problems(MATRIX, rm.all_cells())
		self.assertEqual(problems, [])

	def test_markdown_view_matches_matrix(self) -> None:
		text = DOC_PATH.read_text(encoding="utf-8")
		self.assertEqual(text, rm.render_markdown(MATRIX, rm.load_cells()), "run scripts/render_role_matrix.mjs")
		self.assertNotIn("](", text)  # the view carries no links (check_md_links)

	def test_ai_doctypes_cover_protected_set(self) -> None:
		covered = {cell["surface"] for cell in rm.all_cells() if cell["surface"] in AI_SURFACES}
		self.assertEqual(covered, set(boundary.PROTECTED_DOCTYPES))

	def test_deferral_list_is_present(self) -> None:
		"""Plan rows that cannot be cells are listed as deferred, with the task that owns them, in the rendered doc."""
		deferred = MATRIX.get("deferred", [])
		self.assertTrue(deferred, "the deferral list is empty")
		for entry in deferred:
			self.assertTrue(entry.get("item") and entry.get("deferred_to"), "every deferral names an item and a task")
		items = " ".join(entry["item"].lower() for entry in deferred)
		for phrase in REQUIRED_DEFERRALS:
			self.assertIn(phrase, items, f"deferral list lacks '{phrase}'")
		text = DOC_PATH.read_text(encoding="utf-8")
		self.assertIn("## Deferred to later tasks", text)
		for entry in deferred:
			self.assertIn(f"| {entry['item']} | {entry['deferred_to']} |", text)

	def test_every_cell_is_evaluated(self) -> None:
		cells = rm.all_cells()
		unrouted = [f"{c['principal']}/{c['surface']}/{c['action']}" for c in cells if group_of(c) == "unrouted"]
		self.assertEqual(unrouted, [])
		surfaces = {cell["surface"] for cell in cells}
		covered = set().union(*GROUP_SURFACES.values())
		self.assertEqual(surfaces - covered, set())
		self.assertEqual(covered - {rm.TRANSCRIPT_DOCTYPE}, surfaces - {rm.TRANSCRIPT_DOCTYPE})


# --- tests: evaluated cells -----------------------------------------------------------------------


class TestRoleMatrix(BoundaryTestCase):
	def setUp(self) -> None:
		super().setUp()
		self.fixture = build_fixture(self)

	def cells(self, group: str) -> list[dict]:
		return [cell for cell in rm.all_cells() if group_of(cell) == group]

	def test_ticket_comment_cells(self) -> None:
		"""Two-guest isolation (guest A and guest B), Desk ticket and comment visibility, team membership."""
		cells = self.cells("ticket_comment")
		self.assertTrue(cells)
		evaluate(self, cells, self.fixture)

	def test_contact_and_call_log_cells(self) -> None:
		evaluate(self, self.cells("contact_call"), self.fixture)

	def test_ai_doctype_cells(self) -> None:
		"""Every DocType in ``boundary.PROTECTED_DOCTYPES``, against the AI principals, staff and Sales."""
		evaluate(self, self.cells("ai_doctype"), self.fixture)

	def test_handoff_cells(self) -> None:
		"""Join and escalation recipients for a ticket, from the team (``handoff.py`` gates)."""
		evaluate(self, self.cells("handoff"), self.fixture)

	def test_flow_and_role_cells(self) -> None:
		"""Flow pilot eligibility (``FLOW_PILOT_ROLES``) and the ``ACC Flow Pilot`` role (Council key)."""
		evaluate(self, self.cells("flow_role"), self.fixture)

	def test_transcript_hook(self) -> None:
		"""S1-8 hook (A-7): once the AI Call Transcript DocType exists its rows must exist and must pass."""
		if frappe.db.exists("DocType", rm.TRANSCRIPT_DOCTYPE):
			self.assertTrue(rm.TRANSCRIPT_ROWS, "AI Call Transcript exists but TRANSCRIPT_ROWS is empty (S1-8)")
			missing = sorted(
				{cell["target"] for cell in self.cells("transcript") if cell["target"] != rm.ANY}
				- set(self.fixture.names)
			)
			self.assertEqual(missing, [], "S1-8 must create the records these targets name")
			evaluate(self, self.cells("transcript"), self.fixture)


class TestRoleMatrixBooking(BookingToolsTestCase):
	"""Appointment, Event and ToDo need a committed booking: one Appointment made through the BOOK-03 tools."""

	def setUp(self) -> None:
		super().setUp()
		self.fixture = build_fixture(self)
		booked = self.book_ok(self.verified_session(), next(self.slots))
		appointment = str(booked["appointment_id"])
		frappe.db.rollback()  # end the snapshot begun before the booking committed; the lookups below read it fresh
		event = frappe.db.get_value("Appointment", appointment, "calendar_event")
		todo = frappe.db.get_value(
			"ToDo", {"reference_type": "Appointment", "reference_name": appointment}, "name"
		)
		participant = frappe.db.get_value(
			"Event Participants", {"parent": event, "parenttype": "Event"}, "name"
		)
		self.assertTrue(event, "the booking must create its Event")
		self.assertTrue(participant, "the booking Event must name its customer as a participant")
		self.assertTrue(todo, "the booking must assign a ToDo to the Appointment")
		self.fixture.names.update(
			appointment=appointment, event=str(event), event_participant=str(participant), todo=str(todo)
		)

	def test_booking_cells(self) -> None:
		"""Appointment, Event (Public; L-21 closed: a guest reads only their own) and its participant row, ToDo, for a guest, D-05, a staff user outside the team and AI principals."""
		cells = [cell for cell in rm.all_cells() if group_of(cell) == "booking"]
		self.assertTrue(cells)
		evaluate(self, cells, self.fixture)
