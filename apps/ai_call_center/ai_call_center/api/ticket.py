"""Ticket tools: ``ticket.create_ticket``, ``ticket.escalate``, ``ticket.assign_ticket`` (KB-TKT, docs/12 §2,
§2.1 OC-13 and §3 "KB-TKT tickets").

Each is a keyed mutating method behind the FND-02 boundary (``boundary.ai_method``) and the idempotent
journal (``journal.run_keyed``: same key + same request -> stored result, changed request -> 409). Every
domain check runs inside the journal's ``execute`` (after the claim), so a refusal rolls the claim back
and leaves one durable denial row (P4), and a replay never re-runs domain checks.

Helpdesk 16.1.0 facts the writes are built around (pinned source, ``helpdesk@e326986``):

* A non-agent insert overwrites ``raised_by`` with the session user and sets ``via_customer_portal``
  (``helpdesk/helpdesk/doctype/hd_ticket/customer_edit_controller.py:17-29``), refuses a ``contact`` that is
  not the session user's own (``hd_ticket.py:280-297``) and a ``customer`` not linked to that contact
  (``hd_ticket.py:327-345``). The tools insert with ``ignore_permissions`` (so Frappe's permlevel reset,
  ``frappe/model/document.py:1288-1300``, is skipped) inside :func:`ticket_guard.ai_ticket_write`, without
  ``contact``/``customer``, and ``ticket_guard.ticket_before_validate`` (which runs after Helpdesk's own
  ``before_validate``) restores the requester fields to the tool's intent.
* A ticket inserted with a ``description`` creates a received ``Communication`` whose ``on_update`` saves
  the ticket again with permissions (``hd_ticket.py:185-203``, ``809-839``, ``1062-1110``); a ticket saved
  with an ``agent_group`` triggers the team's native Assignment Rule (``helpdesk/.../hd_team.py:104-107``,
  ``frappe/hooks.py:188``), which notifies - and emails - the assignee; and a ticket inserted with
  ``raised_by`` triggers ``after_insert`` -> ``tag_first_ticket`` -> ``add_tag`` ->
  ``doc.check_permission("write")``, which refuses the AI principal because it has no native write
  permission on ``HD Ticket``. The tools therefore insert unlinked (no ``raised_by``, ``contact``,
  ``customer``, ``description``, or ``agent_group``) and write those fields with one ``db_set`` in the
  same transaction, as Helpdesk itself writes the description of email tickets (``hd_ticket.py:1096-1103``).
* Assignment writes the ``ToDo`` directly (no ``assign_to.add``, whose ``notify_assignment`` emails the
  assignee, ``frappe/desk/form/assign_to.py:140-147,285-324``).
"""

from __future__ import annotations

import datetime
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import escape_html, get_datetime, now_datetime, nowdate

from ai_call_center import (
	booking,
	boundary,
	callback_details,
	journal,
	management,
	nod_access,
	profile,
	service_catalogue,
	sessions,
	ticket_guard,
	ticket_rules,
	verification,
)
from ai_call_center.boundary import (
	AI_RECEPTIONIST,
	Conflict,
	Field,
	InternalError,
	InvalidRequest,
	NotFound,
	Outcome,
	PolicyRefused,
	ai_method,
	text,
)

TICKET = "HD Ticket"
KIND_CREATE, EVENTS_CREATE = "ticket.create_ticket", ("ticket.created",)
KIND_ESCALATE, EVENTS_ESCALATE = "ticket.escalate", ("ticket.escalated",)
KIND_ASSIGN, EVENTS_ASSIGN = "ticket.assign_ticket", ("ticket.assigned",)

REQUEST_TYPES = ("callback", "message", "transfer_simulated", "warm_transfer")
# docs/12 §2 handoff_status, OC-8: a ticket tool never reports `transferred` (no live transfer happens here;
# REC-02 owns the browser handoff and its evidence).
HANDOFF_STATUS = {
	"callback": "requested",
	"message": "queued",
	"transfer_simulated": "queued",
	"warm_transfer": "requested",
}
CLOSED_CATEGORY = (
	"Resolved"  # HD Ticket Status category of Resolved and Closed (helpdesk setup/install.py:406-418)
)


class VersionConflict(Conflict):
	"""``expected_version`` is not the ticket's current version (HTTP 409)."""

	code = "version_conflict"


def choice(values: Iterable[str], *, required: bool = True) -> Field:
	allowed = frozenset(values)

	def parse(value: Any) -> str:
		if not isinstance(value, str) or value.strip() not in allowed:
			raise InvalidRequest("field_value")
		return value.strip()

	return Field(parse, required=required)


# ===== SEC-02 session ============================================================================
# The ONLY place the ticket tools read the customer session. Every ticket tool declares
# ``session=sessions.REQUIRED``, so the boundary binds the ``X-AI-Session`` credential
# (``sessions.bind_request``: resolve under the session row lock in a fresh transaction, refuse
# ended/expired, end an idle verification, touch activity) before the body runs; an anonymous session is
# allowed (OC-21). The caller is that bound session: ``HD Ticket.ai_session`` and the journal identity
# record its name, and the verified contact counts only while ``verification.verification_is_current``
# holds. The binding ends an idle verification BEFORE it touches the activity
# (``sessions.end_idle_verification``), so the plain read in :func:`current_caller` never sees an
# idle-expired verification as current. The session row lock taken by the binding is held for the whole
# request: a concurrent end/verification change of the same session waits for it, and a request that
# waited on it re-reads the committed state after waking.
# Same-key replays: ``journal.run_keyed`` chains ``req.session_recheck`` (same principal, credential,
# neither ended nor expired; verification checks registered in ``req.session_checks`` run on the locked
# PRE-touch row) in front of the method's own re-check.


@dataclass(frozen=True)
class Caller:
	session_id: str
	verified_contact: str | None = None
	verified_customer: str | None = None  # ERPNext Customer bound at verification (SEC-02e)
	verification_current: bool = False

	@property
	def verified(self) -> bool:
		return bool(self.verified_contact) and self.verification_current


def current_caller() -> Caller:
	"""The ``AI Session`` the boundary bound to this request (SEC-02b) and its verification (SEC-02e)."""
	req = boundary.current_request()
	if req is None or not req.session_id:
		raise InternalError("session_not_bound")  # unreachable: session=REQUIRED binds or refuses
	session = frappe.get_doc(sessions.SESSION_DOCTYPE, req.session_id)
	return Caller(
		session_id=str(session.name),
		verified_contact=session.get("verified_contact") or None,
		verified_customer=session.get("verified_customer") or None,
		verification_current=verification.verification_is_current(session),
	)


# ===== end of SEC-02 session =====================================================================


def _requester_links(caller: Caller) -> dict[str, Any]:
	"""Requester link fields: a verified, current caller's contact (linked); otherwise empty (OC-23)."""
	if not caller.verified:
		return {}
	contact = caller.verified_contact
	email = frappe.db.get_value("Contact", contact, "email_id") or ""
	return {
		"raised_by": email,
		"contact": contact,
		"customer": _hd_customer(caller),
	}


def _hd_customer(caller: Caller) -> str | None:
	"""``HD Ticket.customer`` links ``HD Customer``: the one synced from the verified ERPNext Customer
	(``helpdesk/integrations/erpnext/customer.py:15-32``), else the contact's only HD Customer."""
	if caller.verified_customer:
		synced = frappe.db.get_value("HD Customer", {"erpnext_customer": caller.verified_customer})
		if synced:
			return str(synced)
	from helpdesk.utils import get_customers

	customers = get_customers(contact=caller.verified_contact)
	return str(customers[0]) if len(customers) == 1 else None


def _ticket_data(name: str) -> dict[str, Any]:
	row = frappe.db.get_value(
		TICKET, name, ["name", "status", "priority", "agent_group", "modified"], as_dict=True
	)
	return {
		"ticket_id": str(row.name),
		"status": row.status,
		"priority": row.priority,
		"team": row.agent_group or None,
		"version": str(row.modified),
	}


def _insert_ticket(
	op: Any,
	*,
	subject: str,
	issue: str,
	decision: ticket_rules.Decision,
	caller: Caller,
	handoff: str = "",
	handoff_type: str = "",
	block: tuple[str, ...] = (),
	callback: bool = False,
) -> str:
	# S1-9 / Council C1: every AI ticket routes to Front Desk (decision.team); the claimed category and the
	# safety flag are stored on the ticket for routing reports. ``callback`` flags the owed callback (C4).
	ai_fields = {
		"ai_category": decision.category,
		"ai_critical": 1 if decision.critical else 0,
		"ai_callback": 1 if callback else 0,
	}
	doc = frappe.get_doc(
		{
			"doctype": TICKET,
			"subject": subject,
			"priority": decision.priority,
			"ticket_type": decision.ticket_type,
			"ai_operation": op.name,
			"ai_session": caller.session_id,
			"ai_last_operation": op.name,
			"ai_handoff_status": handoff,
			"ai_handoff_type": handoff_type,
			**ai_fields,
		}
	)
	# Insert unlinked (raised_by="" clears CustomerEditController's session-user default so
	# HDTicket.after_insert -> tag_first_ticket skips add_tag -> doc.check_permission("write")).
	# Description, agent_group and any verified requester links are written together via db_set.
	# Helpdesk 16.3 (customer_edit_controller.reset_read_only_fields) resets every read-only field of a non-agent
	# insert to its default, which wipes the ``ai_*`` custom fields (all read-only). ``ticket_before_validate`` restores
	# them from this intent, only while the ai_ticket_write guard is active.
	doc.flags.ai_ticket_intent = {
		"raised_by": "",
		"contact": None,
		"customer": None,
		"via_customer_portal": 1,
		"ai_operation": op.name,
		"ai_session": caller.session_id,
		"ai_last_operation": op.name,
		"ai_handoff_status": handoff,
		"ai_handoff_type": handoff_type,
		**ai_fields,
	}
	# A request block (room stay or dining) is written first, one escaped ``Label: value`` line per field, above
	# the issue text (expected-records.md §2): it is the record the claim-vs-record check reads.
	description = f"<p>{escape_html(issue)}</p>"
	if block:
		rows = "<br>".join(escape_html(line) for line in block)
		description = f"<p>{rows}</p>{description}"
	with ticket_guard.ai_ticket_write():
		doc.insert(ignore_permissions=True)
		doc.db_set(
			{
				"description": description,
				"agent_group": decision.team,
				**_requester_links(caller),
			},
			update_modified=False,
		)
	if callback:
		_assign_callback(str(doc.name))
	return str(doc.name)


def _assign_callback(name: str) -> None:
	"""Council C4: the native Front Desk callback rule (``ticket_setup.CALLBACK_RULE``) assigns the callback
	(round robin, with a ToDo). An assignment rule runs on a save, and the AI write path sets the team after
	the insert, so the rule is applied here once the ticket is complete. It runs as Administrator (a system
	action of the callback flag): the runtime has no native write on the ticket, and the rule is the only
	assigner. The ToDo write is allowed only inside ``ai_assignment_write``. The assignee's ``Assignment`` notice
	stays in-app: its e-mail is refused in this scope (``ticket_guard.ai_callback_assignment_write``), so the
	callback neither queues mail nor aborts when outgoing e-mail is configured."""
	from frappe.automation.doctype.assignment_rule.assignment_rule import apply as apply_assignment_rules

	previous = frappe.session.user
	frappe.set_user("Administrator")
	try:
		with ticket_guard.ai_callback_assignment_write():
			apply_assignment_rules(doc=frappe.get_doc(TICKET, name))
	finally:
		frappe.set_user(previous)


def _created(
	name: str, decision: ticket_rules.Decision, caller: Caller, data: dict[str, Any]
) -> journal.DomainResult:
	return journal.DomainResult(
		data=data,
		target_doctype=TICKET,
		target_name=name,
		allowed_diff={
			"priority": [None, decision.priority],
			"agent_group": [None, decision.team],
			"linked": [None, caller.verified],
			"rules": [ticket_rules.RULES_VERSION, *decision.rules],
		},
	)


# ===== request block (S3-1, expected-records.md §2) ===============================================
# ``ticket.create_ticket`` takes an optional ``request`` object, allowed only with category ``booking``. The server
# validates it against the catalogue (unknown or missing keys, out-of-range values and a dining time outside the
# outlet's hours are 400) and writes the subject and the description block itself. Validation runs
# before the journal claim, so a refused request leaves no operation row.

ROOM_STAY_KEYS = frozenset({"kind", "room_type", "check_in", "nights", "guests"})
DINING_KEYS = frozenset({"kind", "outlet", "time", "party_size"})
REQUEST_SUBJECT = {"room_stay": "Room stay request", "dining": "Dining request"}


def _site_now() -> datetime.datetime:
	"""Now in the calendar timezone (the site's system timezone, ``booking.timezone``)."""
	return datetime.datetime.now(ZoneInfo(booking.timezone()))


def _whole(value: Any, low: int, high: int) -> int:
	if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
		raise InvalidRequest("request_value_invalid")
	return value


def _exact_keys(value: dict[str, Any], keys: frozenset[str]) -> None:
	if set(value) != keys:
		raise InvalidRequest("request_fields_invalid")


def _room_stay(value: dict[str, Any]) -> dict[str, Any]:
	_exact_keys(value, ROOM_STAY_KEYS)
	room = value["room_type"]
	if not isinstance(room, str) or room not in service_catalogue.ROOM_CODES:
		raise InvalidRequest("room_type_invalid")
	check_in = booking.parse_local_date(value["check_in"])
	if check_in < _site_now().date():
		raise InvalidRequest("check_in_in_past")
	return {
		"kind": "room_stay",
		"room_type": room,
		"check_in": check_in.isoformat(),
		"nights": _whole(value["nights"], 1, service_catalogue.ROOM_MAX_NIGHTS),
		# the guest count is limited by the room's own capacity
		"guests": _whole(value["guests"], 1, service_catalogue.ROOM_CAPACITY[room]),
	}


def _dining(value: dict[str, Any]) -> dict[str, Any]:
	_exact_keys(value, DINING_KEYS)
	outlet_code = value["outlet"]
	if not isinstance(outlet_code, str) or outlet_code not in service_catalogue.OUTLET_BY_CODE:
		raise InvalidRequest("outlet_invalid")
	outlet = service_catalogue.OUTLET_BY_CODE[outlet_code]
	raw = value["time"]
	if not isinstance(raw, str) or len(raw) > 64:
		raise InvalidRequest("time_invalid")
	try:
		moment = datetime.datetime.fromisoformat(raw)
	except ValueError:
		raise InvalidRequest("time_invalid") from None
	if moment.tzinfo is None or moment.utcoffset() is None:  # RFC3339 with an offset is required
		raise InvalidRequest("time_invalid")
	local = moment.astimezone(ZoneInfo(booking.timezone()))
	if local < _site_now():
		raise InvalidRequest("requested_time_in_past")
	if outlet.hours is not None and not outlet.hours[0] <= local.time() <= outlet.hours[1]:
		raise InvalidRequest("outside_outlet_hours")
	return {
		"kind": "dining",
		"outlet": outlet_code,
		"time": local.isoformat(timespec="seconds"),
		"party_size": _whole(value["party_size"], 1, service_catalogue.DINING_MAX_PARTY_SIZE),
	}


def _request_field() -> Field:
	def parse(value: Any) -> dict[str, Any]:
		if not isinstance(value, dict):
			raise InvalidRequest("field_type")
		kind = value.get("kind")
		if kind == "room_stay":
			return _room_stay(value)
		if kind == "dining":
			return _dining(value)
		raise InvalidRequest("request_kind_invalid")

	return Field(parse, required=False)


def _request_block(request: dict[str, Any]) -> tuple[str, ...]:
	"""The fixed ``Label: value`` lines of a validated request, in the order staff read them."""
	if request["kind"] == "room_stay":
		return (
			f"Room type: {request['room_type']}",
			f"Check-in: {request['check_in']}",
			f"Nights: {request['nights']}",
			f"Guests: {request['guests']}",
		)
	return (
		f"Outlet: {request['outlet']}",
		f"Time: {request['time']}",
		f"Party size: {request['party_size']}",
	)


@ai_method(
	roles=(AI_RECEPTIONIST,),
	methods=("POST",),
	fields={
		"category": choice(ticket_rules.CATEGORIES),
		"issue": text(1, 2000),
		"summary": text(1, 140),
		"request": _request_field(),
	},
	keyed=True,
	session=sessions.REQUIRED,  # INTEGRATION: bound X-AI-Session (anonymous allowed), as booking.*
)
def create_ticket(
	category: str, issue: str, summary: str, request: dict[str, Any] | None = None
) -> Outcome:
	"""Create one HD Ticket routed by the deterministic rules; linked to the caller's contact only when the
	caller is verified and current, otherwise unlinked (docs/12 §2, OC-23). With a ``request`` block (booking
	category only) the subject is the fixed request subject and the block leads the description (S3-1)."""
	if request is not None and category != service_catalogue.REQUEST_CATEGORY:
		raise InvalidRequest("request_requires_booking")
	caller = current_caller()
	block = _request_block(request) if request is not None else ()

	def execute(op: Any) -> journal.DomainResult:
		decision = ticket_rules.route(category, f"{summary}\n{issue}")
		subject = REQUEST_SUBJECT[request["kind"]] if request is not None else summary
		name = _insert_ticket(
			op, subject=subject, issue=issue, decision=decision, caller=caller, block=block
		)
		return _created(name, decision, caller, _ticket_data(name))

	payload: dict[str, Any] = {"category": category, "issue": issue, "summary": summary}
	if request is not None:
		payload["request"] = request
	return journal.run_keyed(
		kind=KIND_CREATE,
		payload=payload,
		execute=execute,
		events=EVENTS_CREATE,
	)


def _scoped_ticket(caller: Caller, ticket_id: str, *, lock: bool = False) -> Any:
	"""OC-23: an existing ticket is reachable only by a verified, current caller whose contact it belongs to.
	Anonymous/expired callers are refused before any lookup; another contact's ticket is indistinguishable
	from a missing one."""
	if not caller.verified_contact:
		raise PolicyRefused("verification_required")
	if not caller.verification_current:
		raise PolicyRefused("verification_expired")
	rows = frappe.db.sql(
		f"""SELECT name, status, status_category, priority, ticket_type, contact,
		ai_handoff_status, modified
		FROM `tabHD Ticket` WHERE name = %s {"FOR UPDATE" if lock else ""}""",
		(ticket_id,),
		as_dict=True,
	)
	if not rows or rows[0].contact != caller.verified_contact:
		raise NotFound("not_found")
	return rows[0]


def _own_warm_transfer(op: Any, ticket: str, request_type: str, *, session_id: str) -> int | None:
	"""S1-9, warm_transfer only: take the ticket for escalation ``n`` of this call (desk-methods.md §1) and write the
	Front Desk Alert rows in this escalation's transaction (a rolled-back escalation notifies nobody). ``n`` is the
	call's count of committed live transfers plus this one, on any ticket of the call; it is returned (``None`` for
	other request types). No realtime ping is sent here: ``calls.set_call_live`` sends the ``waiting`` pings after the
	worker's own commit (notifications.md §2). Imported here because ``ai_call_center.handoff`` imports this module."""
	op.request_type = request_type  # read back by handoff.escalation_number (the call's count)
	if request_type != "warm_transfer":
		return None
	from ai_call_center import handoff as staff_handoff

	n = staff_handoff.escalation_number(session_id) + 1  # this operation is not committed yet
	call_key = staff_handoff.call_key_of(session_id)
	staff_handoff.take_ownership(ticket, call_key, n)
	staff_handoff.notify_escalation(ticket=ticket, session_id=session_id, call_key=call_key, n=n)
	return n


@ai_method(
	roles=(AI_RECEPTIONIST,),
	methods=("POST",),
	fields={
		"request_type": choice(REQUEST_TYPES),
		"summary": text(1, 140),
		"existing_ticket_id": text(1, 140, required=False),
		"category": choice(ticket_rules.CATEGORIES, required=False),
	},
	keyed=True,
	session=sessions.REQUIRED,  # INTEGRATION: bound X-AI-Session (anonymous allowed), as booking.*
)
def escalate(
	request_type: str, summary: str, existing_ticket_id: str | None, category: str | None
) -> Outcome:
	"""Request human assistance. Without ``existing_ticket_id``: a new assistance ticket (unlinked for an
	anonymous caller). With it: verified, current caller and own ticket only (OC-23). The handoff status is
	``requested`` or ``queued``, never ``transferred``. ``category`` (default ``ambiguous``) sets the stored
	type of a new ticket; on an existing ticket the type changes only to ``Safety`` (critical terms)."""
	caller = current_caller()
	handoff = HANDOFF_STATUS[request_type]
	claimed = category or ticket_rules.DEFAULT_ESCALATION_CATEGORY
	payload = {
		"request_type": request_type,
		"summary": summary,
		"existing_ticket_id": existing_ticket_id,
		"category": claimed,
	}

	def result(op: Any, name: str, n: int | None) -> dict[str, Any]:
		data: dict[str, Any] = {"ticket_id": name, "handoff_status": handoff}
		if request_type == "warm_transfer":
			# The operation's creation time with its name (returned as ``operation_id``) is the order the
			# handoff picks a ticket's latest escalation by, so a worker holding several calls can rank them
			# by the server's order, not by when it processed each response.
			data["operation_creation"] = get_datetime(op.creation).strftime("%Y-%m-%d %H:%M:%S.%f")
			data["n"] = n  # the call's escalation number: the worker builds every key of this escalation from it
		if request_type == "callback":
			data["callback_ref"] = f"CB-{op.name}"
		if request_type == "warm_transfer":
			# Integer count only, never names (desk-methods.md §1): the worker recovers at once when it is 0 (S1-9).
			from ai_call_center import handoff as staff_handoff

			data["live_recipients"] = len(staff_handoff.escalation_recipients(name))
		return data

	def execute_new(op: Any) -> journal.DomainResult:
		decision = ticket_rules.route_escalation(claimed, summary)
		name = _insert_ticket(
			op,
			subject=summary,
			issue=summary,
			decision=decision,
			caller=caller,
			handoff=handoff,
			handoff_type=request_type,
			callback=request_type == "callback",
		)
		n = _own_warm_transfer(op, name, request_type, session_id=caller.session_id)
		return _created(name, decision, caller, result(op, name, n))

	def execute_existing(op: Any) -> journal.DomainResult:
		row = _scoped_ticket(caller, str(existing_ticket_id), lock=True)
		if row.status_category == CLOSED_CATEGORY:
			raise PolicyRefused("ticket_not_open")
		decision = ticket_rules.route_escalation(claimed, summary)
		priority = ticket_rules.max_priority(row.priority or "Low", decision.priority)
		# Council C1: an escalated ticket is owned by Front Desk; a callback is flagged for its native rule (C4).
		team_before = frappe.db.get_value(TICKET, row.name, "agent_group")
		fields: dict[str, Any] = {
			"priority": priority,
			"agent_group": ticket_rules.FRONT_DESK,
			"ai_last_operation": op.name,
			"ai_handoff_status": handoff,
			"ai_handoff_type": request_type,
		}
		diff: dict[str, Any] = {
			"priority": [row.priority, priority],
			"agent_group": [team_before, ticket_rules.FRONT_DESK],
			"ai_handoff_status": [row.ai_handoff_status, handoff],
			"rules": [ticket_rules.RULES_VERSION, *decision.rules],
		}
		# The safety flag is the pair Safety + Urgent (expected-records.md section 1); never lowered.
		if decision.critical:
			fields["ticket_type"] = ticket_rules.CRITICAL_TICKET_TYPE
			fields["ai_critical"] = 1
			diff["ticket_type"] = [row.ticket_type, ticket_rules.CRITICAL_TICKET_TYPE]
		if request_type == "callback":
			fields["ai_callback"] = 1
		with ticket_guard.ai_ticket_write():
			frappe.db.set_value(TICKET, row.name, fields)
		if request_type == "callback":
			_assign_callback(str(row.name))
		n = _own_warm_transfer(op, str(row.name), request_type, session_id=caller.session_id)
		return journal.DomainResult(
			data=result(op, str(row.name), n),
			target_doctype=TICKET,
			target_name=str(row.name),
			allowed_diff=diff,
		)

	if existing_ticket_id and caller.verified_contact:
		# A same-key replay re-checks the verification on the locked PRE-touch session row (docs/12 §1.9).
		req = boundary.current_request()
		if req is not None:
			req.session_checks.append(profile.verification_check(caller.verified_contact))

	def recheck_existing() -> None:
		_scoped_ticket(current_caller(), str(existing_ticket_id))  # still the caller's own ticket (OC-23)

	return journal.run_keyed(
		kind=KIND_ESCALATE,
		payload=payload,
		execute=execute_existing if existing_ticket_id else execute_new,
		target=(TICKET, existing_ticket_id) if existing_ticket_id else None,
		events=EVENTS_ESCALATE,
		recheck=recheck_existing if existing_ticket_id else None,
	)


def _routed_ticket(caller: Caller, ticket_id: str, *, lock: bool = False) -> Any:
	"""Policy-owned routing: only a ticket created by an AI ticket operation of this principal in this
	session; any other ticket is indistinguishable from a missing one."""
	rows = frappe.db.sql(
		f"""SELECT name, agent_group, modified, ai_operation
		FROM `tabHD Ticket` WHERE name = %s {"FOR UPDATE" if lock else ""}""",
		(ticket_id,),
		as_dict=True,
	)
	if not rows or not rows[0].ai_operation:
		raise NotFound("not_found")
	owner = frappe.db.get_value(
		"AI Operation", rows[0].ai_operation, ["principal_id", "session_id"], as_dict=True
	)
	if not owner or owner.principal_id != frappe.session.user or owner.session_id != caller.session_id:
		raise NotFound("not_found")
	return rows[0]


def _eligible_assignee(assignee: str, team: str) -> bool:
	"""An enabled, active Helpdesk agent (``HD Agent.is_active``) who is a member of the routed team, not a
	machine principal (``management.REFUSED_ROLES``), and not a Nod-only principal (a holder of a Nod record
	role without protected-level read is never an assignee, even with a leftover active ``HD Agent`` record;
	same rule as ``ticket_guard.is_ticket_staff``)."""
	enabled, roles = management._user_roles(assignee)
	if not enabled or management.REFUSED_ROLES & roles:
		return False
	if not frappe.db.get_value("HD Agent", assignee, "is_active"):
		return False
	if nod_access.is_nod_only_principal(assignee):
		return False
	return bool(
		frappe.db.exists("HD Team Member", {"parenttype": "HD Team", "parent": team, "user": assignee})
	)


@ai_method(
	roles=(AI_RECEPTIONIST,),
	methods=("POST",),
	fields={
		"ticket_id": text(1, 140),
		"assignee": text(3, 140),
		"team": text(1, 140),
		"reason": text(1, 500),
		"expected_version": text(1, 64),
		"approval_id": text(1, 140, required=False),
	},
	keyed=True,
	session=sessions.REQUIRED,  # INTEGRATION: bound X-AI-Session (anonymous allowed), as booking.*
)
def assign_ticket(
	ticket_id: str, assignee: str, team: str, reason: str, expected_version: str, approval_id: str | None
) -> Outcome:
	"""Policy-owned routing: assign an unassigned ticket this principal created to an active agent of its
	routed team. Reassignment and approved management execution are NOD-02 (``approval_id`` refused)."""
	caller = current_caller()
	payload = {
		"ticket_id": ticket_id,
		"assignee": assignee,
		"team": team,
		"reason": reason,
		"expected_version": expected_version,
		"approval_id": approval_id,
	}

	def execute(op: Any) -> journal.DomainResult:
		if approval_id:
			raise PolicyRefused("approval_path_not_available")
		row = _routed_ticket(caller, ticket_id, lock=True)
		if str(row.modified) != expected_version:
			raise VersionConflict("version_mismatch")
		# C1 (expected-records.md section 1): these native teams are never a routing target.
		if team in ticket_rules.NON_ROUTABLE_TEAMS:
			raise PolicyRefused("team_not_routable")
		if team != row.agent_group:
			raise PolicyRefused("team_not_routed")
		if not _eligible_assignee(assignee, team):
			raise PolicyRefused("assignee_not_eligible")
		if frappe.db.exists(
			"ToDo", {"reference_type": TICKET, "reference_name": str(row.name), "status": "Open"}
		):
			raise PolicyRefused("already_assigned")
		with ticket_guard.ai_assignment_write():
			frappe.get_doc(
				{
					"doctype": "ToDo",
					"allocated_to": assignee,
					"reference_type": TICKET,
					"reference_name": str(row.name),
					"description": escape_html(reason),
					"assigned_by": frappe.session.user,
					"status": "Open",
					"priority": "Medium",
					"date": nowdate(),
				}
			).insert(ignore_permissions=True)
			frappe.db.set_value(TICKET, row.name, "ai_last_operation", op.name)  # bumps the version
		version = str(frappe.db.get_value(TICKET, row.name, "modified"))
		return journal.DomainResult(
			data={"ticket_id": str(row.name), "assignee": assignee, "team": team, "version": version},
			target_doctype=TICKET,
			target_name=str(row.name),
			allowed_diff={"_assign": [None, [assignee]]},
		)

	def recheck() -> None:
		_routed_ticket(current_caller(), ticket_id)  # session itself: chained by the journal

	return journal.run_keyed(
		kind=KIND_ASSIGN,
		payload=payload,
		execute=execute,
		target=(TICKET, ticket_id),
		events=EVENTS_ASSIGN,
		recheck=recheck,
	)


# ===== S1-4c G1: caller's name and callback number (PR G, owner decision 2026-12-22) ==============
# Runtime-only (AI Trusted Runtime; a conversational principal is refused by the boundary). Values are
# written by a direct field write under the ticket row lock (as set_call_live does): no doc.save, so no
# Version row and no assignment, mail or ping. The raw values never reach the journal: the payload carries
# their HMAC digests, and results and diffs carry booleans. Constants and the digest: callback_details.py.


def _ever_verified(session_id: str) -> bool:
	"""A session verified at any time: ``AI Session.verified_at`` stays set after the verification ends."""
	return bool(frappe.db.get_value("AI Session", session_id, "verified_at"))


def _callback_details_saved(ticket_id: str) -> bool:
	"""A committed save of the details exists for this ticket, in any session: one save per ticket, ever (so a
	reopened ticket, whose values the cleanup emptied, never gets them back)."""
	return bool(
		frappe.db.exists(
			"AI Operation",
			{
				"kind": callback_details.KIND,
				"target_doctype": TICKET,
				"target_name": ticket_id,
				"status": "committed",
			},
		)
	)


@ai_method(
	roles=(sessions.AI_TRUSTED_RUNTIME,),
	methods=("POST",),
	fields={
		"ticket_id": text(1, 140),
		"name": callback_details.name_field(),
		"number": callback_details.number_field(),
	},
	keyed=True,
	session=sessions.REQUIRED,  # the bound X-AI-Session of the runtime that started it (runtime_only)
	runtime_only=True,
	body_only=("name", "number"),  # the values never travel in the URL (query string -> ingress access log)
)
def set_callback_details(ticket_id: str, name: str, number: str) -> Outcome:
	"""Save the caller's name and number on a requested callback of this session (S1-4c G1).

	Refused (policy; no value in any reason): a ticket outside the session; a session that was ever
	verified; a ticket that is not a requested callback or is resolved; a second save with any values.
	Keyed: the same key and the same values replay the stored result. Shape checks (1-80 letters, marks,
	spaces, ' . -; 7-15 digits with an optional ``+``) run before the claim and refuse with
	``name_invalid`` or ``number_invalid``."""
	from ai_call_center import handoff  # local: handoff imports api.ticket (module cycle)
	from ai_call_center.api.calls import _ticket_in_session  # local: calls imports this module's helpers

	req = boundary.current_request()
	if req is None or not req.session_id:
		raise InternalError("session_not_bound")  # unreachable: session=REQUIRED binds or refuses
	session_id = str(req.session_id)
	if not _ticket_in_session(session_id, ticket_id):
		raise PolicyRefused("ticket_out_of_scope")
	payload = {
		"ticket_id": ticket_id,
		"name": callback_details.digest(callback_details.NAME_FIELD, name),
		"number": callback_details.digest(callback_details.NUMBER_FIELD, number),
	}

	def execute(op: Any) -> journal.DomainResult:
		if _ever_verified(session_id):
			raise PolicyRefused("session_verified")
		# The gate fields are read IN the locking read: an ordinary read after the lock can answer from this
		# transaction's older snapshot (innodb_snapshot_isolation OFF), for example after staff resolved the
		# ticket while this request waited. Same row and same place in the lock order as
		# handoff.lock_ticket_row.
		rows = handoff._lock_row(
			f"""SELECT status, ai_callback, ai_handoff_type, ai_handoff_status, acc_callback_details_at
			FROM `tab{TICKET}` WHERE name = %s FOR UPDATE""",
			ticket_id,
		)
		if not rows:
			raise NotFound("not_found")
		row = rows[0]
		if frappe.db.get_value("HD Ticket Status", row.status, "category") == CLOSED_CATEGORY:
			raise PolicyRefused("ticket_not_open")
		requested = (
			int(row.ai_callback or 0) == 1
			and row.ai_handoff_type == "callback"
			and row.ai_handoff_status == "requested"
		)
		if not requested:
			raise PolicyRefused("not_requested_callback")
		if row.acc_callback_details_at or _callback_details_saved(ticket_id):
			raise PolicyRefused("callback_details_already_saved")
		with ticket_guard.ai_ticket_write():
			frappe.db.set_value(
				TICKET,
				ticket_id,
				{
					callback_details.NAME_FIELD: name,
					callback_details.NUMBER_FIELD: number,
					callback_details.SAVED_AT_FIELD: now_datetime(),
					"ai_last_operation": op.name,
				},
				update_modified=False,
			)
		return journal.DomainResult(
			data={"ticket_id": ticket_id, "saved": True},
			target_doctype=TICKET,
			target_name=ticket_id,
			allowed_diff={"callback_details": [False, True]},  # booleans only: never the values
		)

	return journal.run_keyed(
		kind=callback_details.KIND,
		payload=payload,
		execute=execute,
		target=(TICKET, ticket_id),
		events=(),
	)
