"""HD Ticket / ToDo protection and the no-outbound backstop (KB-TKT: OC-7, OC-10, docs/12 §3 "KB-TKT tickets").

Reuses the FND-02 mechanisms: refusals call :func:`ai_call_center.boundary.record_denial` (one durable
``AI Action Log`` row from ``after_request``, any HTTP status) and raise
:class:`~ai_call_center.boundary.ProtectedRecordError` (403); writes by the ticket tools run inside
:func:`ai_ticket_write` / :func:`ai_assignment_write`, which nest :func:`boundary.trusted_write` and set a
per-request ``frappe.flags`` marker that no request input can set. ``HD Ticket`` is not a whole-record
protected DocType (``boundary.PROTECTED_DOCTYPES``): Helpdesk staff keep every write Helpdesk 16.1.0
allows them natively; the guard adds only:

* **AI principals** (``boundary.is_ai_principal``) get no native access to ``HD Ticket`` at all: the
  ``has_permission`` hook denies every permission type (and records the denial, so even
  ``frappe.client.bulk_update``'s HTTP 200 is audited), and the ``validate``/``on_trash``/``before_rename``
  hooks refuse writes made through ``ignore_permissions`` server paths. Their only write path is the
  ``ai_call_center.api.ticket`` methods.
* **AI fields** (``ticket_setup.AI_TICKET_FIELDS``) change only inside the tools' trusted write - for
  every user, ``Administrator`` included; a change is refused (403 + audit), never silently reset (E-10).
* **Assignment (OC-7):** Helpdesk assigns through Frappe ``ToDo`` rows whose ``on_update`` writes
  ``HD Ticket._assign`` (``frappe/desk/doctype/todo/todo.py``, ``update_in_reference``); ``ToDo`` is
  writable by the automatic ``All`` role. A ``ToDo`` insert/update/delete referencing an ``HD Ticket``
  is allowed for Helpdesk staff (``Administrator``, ``System Manager``, ``helpdesk.utils.is_agent``, never a
  restricted Nod principal, ``nod_access.is_restricted_nod_principal``, NOD-02b); for
  an AI principal only inside :func:`ai_assignment_write` (``ticket.assign_ticket``; and the approved management execution, NOD-02c); for anyone else
  only as the insert an enabled ``HD Ticket`` Assignment Rule makes itself (portal tickets keep their
  native auto-assignment). Every other one is refused and audited against the ticket.
* **No native read of assignment ToDos by AI principals (P3):** ``ToDo`` is readable by its owner and by
  ``assigned_by`` (``frappe/desk/doctype/todo/todo.py`` ``has_permission`` /
  ``get_permission_query_conditions``), and ``ticket.assign_ticket`` writes the ``ToDo`` as the AI
  principal, so without a guard that principal could list the assignment rows of EVERY ticket it ever
  assigned (ticket id, assignee, the model-written ``reason`` text) outside any session. The
  ``has_permission`` and ``permission_query_conditions`` hooks below deny AI principals every read-type
  permission on ``ToDo`` (writes stay with the guards above).
* **No outbound (K3):** an ``Email Queue`` insert while a ticket tool write is active is refused, so an
  AI ticket path can never queue an email, whatever site configuration exists.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import frappe
from frappe.utils import cint

from ai_call_center import boundary, callback_details, nod_access
from ai_call_center.ticket_setup import AI_TICKET_FIELDS

TICKET = "HD Ticket"
TICKET_FLAG = "ai_ticket_write"
ASSIGN_FLAG = "ai_assignment_write"
NOTICE_FLAG = "ai_callback_assignment_notice"
STAFF_ROLES = frozenset({"System Manager"})  # plus Helpdesk agents (helpdesk.utils.is_agent)
# Native endpoints that write a ToDo directly: an Assignment Rule never runs through them.
DIRECT_WRITE_METHODS = frozenset(
	{
		"frappe.desk.form.assign_to.add",
		"frappe.desk.form.assign_to.add_multiple",
		"frappe.client.insert",
		"frappe.client.insert_many",
		"frappe.client.save",
		"frappe.client.set_value",
		"frappe.client.bulk_update",
		"frappe.desk.form.save.savedocs",
	}
)


# --- trusted write contexts (the ticket tools only) ---------------------------------------------


@contextmanager
def _flag(name: str) -> Iterator[None]:
	depth = cint(frappe.flags.get(name))
	frappe.flags[name] = depth + 1
	try:
		with boundary.trusted_write():
			yield
	finally:
		frappe.flags[name] = depth


@contextmanager
def ai_ticket_write() -> Iterator[None]:
	"""An ``HD Ticket`` insert/update by ``ai_call_center.api.ticket`` (never request input)."""
	with _flag(TICKET_FLAG):
		yield


@contextmanager
def ai_assignment_write() -> Iterator[None]:
	"""The ``ToDo`` write of ``ticket.assign_ticket`` (implies :func:`ai_ticket_write`)."""
	with _flag(ASSIGN_FLAG), _flag(TICKET_FLAG):
		yield


@contextmanager
def ai_callback_assignment_write() -> Iterator[None]:
	"""The native Front Desk assignment of a callback (``api.ticket._assign_callback``): an assignment write whose
	assignee notice stays in-app. Frappe queues the ``Assignment`` e-mail from the Notification Log ``after_insert``
	and catches only ``OutgoingEmailError``; :func:`refuse_outbound_during_ai_write` raises exactly that inside this
	scope, so no Email Queue row is written and the callback is not aborted."""
	with _flag(NOTICE_FLAG), ai_assignment_write():
		yield


def _active(name: str) -> bool:
	return cint(frappe.flags.get(name)) > 0


def is_ticket_staff(user: str) -> bool:
	"""Helpdesk staff as Helpdesk 16.1.0 defines them (``helpdesk/utils.py:42-58``), never an AI role holder
	and never a Nod-only principal (NOD-02b; ``AI Team Supervisor`` or ``AI Operations Manager`` without a
	role that reads level 9; a dual-role ``Agent`` stays staff (R27), and an ``AI Operations Manager`` with a leftover ``HD Agent`` record is not staff (R29)): ``is_agent`` is decided
	by an active ``HD Agent`` record whatever the user's roles, so a Nod-only user that still has such a
	record (the ``Agent`` role removed afterwards) would otherwise be staff here and could assign any ticket
	through ``ToDo``."""
	if user == "Administrator":
		return True
	if not user or user == "Guest" or boundary.is_ai_role_holder(user):
		return False
	if nod_access.is_nod_only_principal(user):
		return False
	if STAFF_ROLES & set(frappe.get_roles(user)):
		return True
	from helpdesk.utils import is_agent

	return bool(is_agent(user))


def _refuse(ticket: Any, *, result_code: str, reason: str) -> None:
	boundary.record_denial(TICKET, ticket, result_code=result_code, reason=reason)
	raise boundary.ProtectedRecordError(
		"HD Ticket assignment and AI fields are changed only through the ai_call_center ticket tools."
	)


# --- HD Ticket ----------------------------------------------------------------------------------


def ticket_has_permission(
	doc: Any, ptype: str = "read", user: str | None = None, debug: bool = False
) -> bool:
	"""``has_permission`` hook: AI role holders get no native access to any ticket (controllers can only
	deny, ``frappe/permissions.py:483-500``); everyone else is left to roles and Helpdesk's own hook."""
	user = user or frappe.session.user
	if not boundary.is_ai_role_holder(user) or _active(TICKET_FLAG):
		return True
	name = doc if isinstance(doc, str) else doc.get("name")
	boundary.record_denial(TICKET, name, result_code="permission_denied", reason="native_permission_layer")
	return False


def ticket_permission_query_conditions(user: str | None = None, doctype: str | None = None) -> str | None:
	"""List queries (``get_list``, REST list, reports): AI role holders see no HD Ticket row at all."""
	user = user or frappe.session.user
	return "1=0" if (not _active(TICKET_FLAG) and boundary.is_ai_role_holder(user)) else None


def ticket_before_validate(doc: Any, method: str | None = None) -> None:
	"""Runs after Helpdesk's own ``before_validate`` (controller methods precede ``doc_events``): restore the
	requester fields Helpdesk sets for non-agent inserts (``customer_edit_controller.py:17-29`` overwrites
	``raised_by``; ``hd_ticket.py:318-364`` derives ``contact``/``customer``) to the unlinked insert intent
	so ``after_insert`` -> ``tag_first_ticket`` does not call ``add_tag`` -> ``check_permission('write')``."""
	intent = doc.flags.get("ai_ticket_intent")
	if intent and _active(TICKET_FLAG):
		doc.update(intent)


def _changed_ai_fields(doc: Any) -> list[str]:
	if doc.is_new():
		return [f for f in AI_TICKET_FIELDS if doc.get(f)]
	return [f for f in AI_TICKET_FIELDS if doc.has_value_changed(f)]


def ticket_validate(doc: Any, method: str | None = None) -> None:
	if _active(TICKET_FLAG):
		return
	operation = "insert" if doc.is_new() else "update"
	if boundary.is_ai_role_holder(frappe.session.user):
		_refuse(doc.name, result_code="protected_record", reason=f"ai_principal_ticket_{operation}")
	changed = _changed_ai_fields(doc)
	if changed:  # every user, Administrator included; field names only, never values
		_refuse(
			doc.name, result_code="protected_field", reason=f"protected_field_{operation}:{','.join(changed)}"
		)


def ticket_on_trash(doc: Any, method: str | None = None) -> None:
	if not _active(TICKET_FLAG) and boundary.is_ai_role_holder(frappe.session.user):
		_refuse(doc.name, result_code="protected_record", reason="ai_principal_ticket_delete")
	# S1-4c G1: Frappe's delete_doc serialises THIS object into Deleted Document after on_trash
	# (frappe/model/delete_doc.py add_to_deleted_document(doc), data=doc.as_json()), so the caller's name and number
	# are emptied here, in memory only, and never reach the deleted-document copy. No save, no Version row.
	for fieldname in callback_details.FIELDS:
		doc.set(fieldname, None)


def ticket_before_rename(doc: Any, method: str | None = None, *args: Any, **kwargs: Any) -> None:
	if boundary.is_ai_role_holder(frappe.session.user):
		_refuse(doc.name, result_code="protected_record", reason="ai_principal_ticket_rename")


# --- ToDo (assignment path, OC-7) -----------------------------------------------------------------


def _todo_tickets(doc: Any) -> list[str]:
	"""The HD Tickets a ToDo write touches (its current and, on update, its previous reference)."""
	tickets: list[str] = []
	versions = [doc]
	if not doc.is_new() and (before := doc.get_doc_before_save()) is not None:
		versions.append(before)
	for version in versions:
		if version.get("reference_type") == TICKET and version.get("reference_name"):
			name = str(version.reference_name)
			if name not in tickets:
				tickets.append(name)
	return tickets


def _request_method() -> str:
	request = getattr(frappe.local, "request", None)
	if request is None:
		return ""
	cmd = (getattr(frappe.local, "form_dict", None) or {}).get("cmd")
	return str(cmd or (request.path or "").rstrip("/").rpartition("/")[2])


def _direct_todo_request() -> bool:
	"""Whether the current request writes a ToDo directly (REST/Desk/client API/assign endpoint/MCP)."""
	request = getattr(frappe.local, "request", None)
	if request is None:
		return False
	path = request.path or ""
	for pattern in (boundary.RESOURCE_PATH_RE, boundary.V2_DOCUMENT_PATH_RE):
		if (match := pattern.fullmatch(path)) and match.group(1) == "ToDo":
			return True
	return path.startswith(boundary.MCP_PATH) or _request_method() in DIRECT_WRITE_METHODS


def _is_rule_assignment(doc: Any) -> bool:
	"""The insert an enabled HD Ticket Assignment Rule makes itself (``assignment_rule.py:77-101``): rule
	enabled for HD Ticket, assignee among its users, no other open assignment, not a direct write."""
	if not doc.is_new() or not doc.get("assignment_rule") or _direct_todo_request():
		return False
	if not frappe.db.exists("Assignment Rule", doc.assignment_rule):
		return False
	rule = frappe.get_cached_doc("Assignment Rule", doc.assignment_rule)
	if rule.document_type != TICKET or rule.disabled:
		return False
	users = {row.user for row in [*(rule.get("users") or []), *(rule.get("weighted_users") or [])]}
	if doc.allocated_to not in users:
		return False
	return not frappe.db.exists(
		"ToDo",
		{
			"reference_type": TICKET,
			"reference_name": doc.reference_name,
			"status": "Open",
			"name": ["!=", doc.name],
		},
	)


def _guard_todo(doc: Any, operation: str) -> None:
	tickets = _todo_tickets(doc)
	if not tickets:
		return
	if _active(ASSIGN_FLAG):
		return  # set only by the sanctioned assignment paths: ticket.assign_ticket, management.execute_action
	user = frappe.session.user
	if not boundary.is_ai_role_holder(user) and (
		is_ticket_staff(user) or (operation == "insert" and _is_rule_assignment(doc))
	):
		return
	_refuse(tickets[0], result_code="protected_assignment", reason=f"protected_assignment_{operation}")


def todo_validate(doc: Any, method: str | None = None) -> None:
	_guard_todo(doc, "insert" if doc.is_new() else "update")


def todo_on_trash(doc: Any, method: str | None = None) -> None:
	_guard_todo(doc, "delete")


WRITE_PTYPES = frozenset(
	{"create", "write", "delete", "submit", "cancel", "amend"}
)  # guarded by the validate hooks


def todo_has_permission(doc: Any, ptype: str = "read", user: str | None = None, debug: bool = False) -> bool:
	"""``has_permission`` hook of ``ToDo``: AI role holders get no read-type access to any ToDo (hooks can
	only deny). Write permission types are left to the ``validate``/``on_trash`` guards, which keep their
	own audit reasons. A denial is recorded against the referenced ticket (an audited DocType)."""
	user = user or frappe.session.user
	if ptype in WRITE_PTYPES or not boundary.is_ai_role_holder(user):
		return True
	reference = (
		frappe.db.get_value("ToDo", doc, ["reference_type", "reference_name"], as_dict=True)
		if isinstance(doc, str)
		else doc
	)
	if reference and reference.get("reference_type") == TICKET and reference.get("reference_name"):
		boundary.record_denial(
			TICKET,
			str(reference.get("reference_name")),
			result_code="permission_denied",
			reason="native_permission_layer",
		)
	return False


def todo_permission_query_conditions(user: str | None = None, doctype: str | None = None) -> str | None:
	"""List queries (``get_list``, REST list, reports): AI role holders see no ToDo row at all."""
	user = user or frappe.session.user
	return "1=0" if boundary.is_ai_role_holder(user) else None


def comment_has_permission(
	doc: Any, ptype: str = "read", user: str | None = None, debug: bool = False
) -> bool:
	"""``has_permission`` hook of ``Comment``: AI role holders get no read-type access to any Comment."""
	user = user or frappe.session.user
	if ptype in WRITE_PTYPES or not boundary.is_ai_role_holder(user):
		return True
	reference = (
		frappe.db.get_value("Comment", doc, ["reference_doctype", "reference_name"], as_dict=True)
		if isinstance(doc, str)
		else doc
	)
	if reference and reference.get("reference_doctype") == TICKET and reference.get("reference_name"):
		boundary.record_denial(
			TICKET,
			str(reference.get("reference_name")),
			result_code="permission_denied",
			reason="native_permission_layer",
		)
	return False


def comment_permission_query_conditions(user: str | None = None, doctype: str | None = None) -> str | None:
	"""List queries (``get_list``, REST list, reports): AI role holders see no Comment row at all."""
	user = user or frappe.session.user
	return "1=0" if boundary.is_ai_role_holder(user) else None


# --- no outbound messages from the ticket tools (K3) ------------------------------------------------


def refuse_outbound_during_ai_write(doc: Any, method: str | None = None) -> None:
	"""``Email Queue`` ``before_insert``: ``frappe.sendmail`` always inserts a queue row (muting only stops
	sending, ``frappe/email/doctype/email_queue/email_queue.py:176-183``), so the row itself is refused."""
	if _active(NOTICE_FLAG):
		# The callback's assignee notice is an in-app row only. OutgoingEmailError is the error Frappe's Notification
		# Log after_insert already handles as "failed to send" (booking_guard.refuse_outbound_for_ai uses it the same
		# way), so no Email Queue row is written and the assignment completes.
		raise frappe.OutgoingEmailError("Outbound e-mail is disabled for AI operations.")
	if _active(TICKET_FLAG) or _active(ASSIGN_FLAG):
		raise boundary.PolicyRefused("outbound_message_blocked")
