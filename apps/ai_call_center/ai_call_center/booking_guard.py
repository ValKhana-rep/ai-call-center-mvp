"""Native ``Appointment`` protection and the no-outbound backstop for the booking tools (BOOK-03; OC-10,
B2, docs/12 §3 "BOOK-03 booking tools").

Reuses the FND-02 mechanisms: a refusal calls :func:`ai_call_center.boundary.record_denial` (one durable
``AI Action Log`` row from ``after_request``, whatever the HTTP status; ``Appointment`` is in
``boundary.NATIVE_AUDITED_DOCTYPES``) and raises :class:`~ai_call_center.boundary.ProtectedRecordError`
(403). The booking tools write inside :func:`ai_booking_write`, a per-request ``frappe.flags`` marker no
request input can set. ``Appointment`` is not a whole-record protected DocType: staff keep every write
ERPNext allows them natively (B2: an explicit, authorized staff booking in Desk is itself the
confirmation). The guard adds only:

* **Booking-blind principals** (``is_booking_blind``: AI role holders, ``is_ai_role_holder``, and Nod-only principals,
  ``nod_access.is_nod_only_principal``; F-EVT) get no native access to ``Appointment``, ``Event``, ``Event
  Participants``, ``ToDo``, ``Communication`` or ``Communication Link``, and no DocShare of those records: the
  ``has_permission`` hook denies every permission type (REST v1/v2, ``frappe.client.*``, Desk
  ``savedocs``, reports, MCP document tools) and the ``validate``/``on_trash``/``before_rename`` hooks
  refuse writes made through ``ignore_permissions`` server paths. Their only write path is
  ``ai_call_center.api.booking``.
* **AI fields** (``booking_setup.AI_APPOINTMENT_FIELDS``) change only inside :func:`ai_booking_write` -
  for every user, ``Administrator`` included; a change is refused (403 + audit), never silently reset
  (E-10).
* **No outbound:** an ``Email Queue`` insert while a booking write is active, or by an AI principal
  (also inside the after-commit background job that creates the agent's assignment Notification Log,
  which Frappe runs as the enqueuing user), raises ``OutgoingEmailError`` - the error Frappe itself
  raises when no outgoing account exists, which ``NotificationLog.after_insert`` already handles - so
  no AI booking can queue an e-mail, whatever site configuration exists.
"""

from __future__ import annotations

import datetime
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import frappe
import frappe.permissions
from erpnext.crm.doctype.appointment.appointment import Appointment
from frappe.desk.form.assign_to import clear as clear_assignments
from frappe.utils import cint, get_datetime

from ai_call_center import boundary
from ai_call_center.ai_principal_guard import is_user_role_row
from ai_call_center.booking_setup import AGENT_ROLE, AI_APPOINTMENT_FIELDS, APPOINTMENT

FLAG = "ai_booking_write"


@contextmanager
def ai_booking_write() -> Iterator[None]:
	"""An ``Appointment`` insert/update by ``ai_call_center.api.booking`` (never request input)."""
	depth = cint(frappe.flags.get(FLAG))
	frappe.flags[FLAG] = depth + 1
	try:
		yield
	finally:
		frappe.flags[FLAG] = depth


def booking_write_active() -> bool:
	return cint(frappe.flags.get(FLAG)) > 0


def _refuse(name: Any, *, result_code: str, reason: str) -> None:
	boundary.record_denial(APPOINTMENT, name, result_code=result_code, reason=reason)
	raise boundary.ProtectedRecordError(
		"Appointments are booked, changed and cancelled by the AI only through the ai_call_center "
		"booking tools; their AI fields are set only there."
	)


def appointment_has_permission(
	doc: Any, ptype: str = "read", user: str | None = None, debug: bool = False
) -> bool:
	"""``has_permission`` hook: booking-blind principals (:func:`is_booking_blind`) get no native access to any
	Appointment (a controller hook can only deny); everyone else is left to roles and ERPNext."""
	user = user or frappe.session.user
	if not is_booking_blind(user) or booking_write_active():
		return True
	name = doc if isinstance(doc, str) else doc.get("name")
	boundary.record_denial(
		APPOINTMENT, name, result_code="permission_denied", reason="native_permission_layer"
	)
	return False


class GuardedAppointment(Appointment):
	"""ERPNext's ``Appointment`` controller (``override_doctype_class``). Agent assignment counts an agent as busy
	for the real treatment length (:meth:`get_free_agent`, :meth:`reassign_if_agent_busy`). Also, a failed
	native document permission check is recorded for the durable audit at the point of refusal, as FND-02's
	``ProtectedDocument`` does: ``frappe.client.bulk_update`` swallows the error into an HTTP 200, and
	Frappe evaluates ``has_permission`` hooks only after role permissions allow
	(``frappe/permissions.py:239``, role grants at ``:244``); this override records the role-level refusal too.

	``check_permission("print")`` and ``check_permission("email")`` also apply :func:`agent_lacks_appointment_right`
	(no share fallback). Frappe's share fallback grants ``print`` and ``email`` with a read share
	(``frappe/permissions.py`` ``false_if_not_shared``), and the legacy WeasyPrint web route
	(``frappe/utils/weasyprint_legacy.get_html``) relies on this native check alone, since ``before_print`` never fires
	on that branch. Users without ``Agent`` are unaffected."""

	def check_permission(self, permtype: str = "read", permlevel: Any = None) -> None:
		try:
			super().check_permission(permtype, permlevel)
		except frappe.PermissionError:
			boundary.record_denial(
				APPOINTMENT,
				self.get("name"),
				result_code="permission_denied",
				reason="native_permission_layer",
			)
			raise
		# Intentional: these apply to Agent sessions even with ``flags.ignore_permissions`` (the native check passes).
		if permtype == "print":
			refuse_agent_appointment_print(self.get("name"))
		elif permtype == "email":
			refuse_agent_appointment_email(self.get("name"))

	def sync_calendar_event(self) -> None:
		"""Rows with a treatment (AI or staff): set the Event's end to start plus the treatment on a move, or when
		staff change the treatment, then run the native sync. Clearing the staff treatment removes the end."""
		previous = self.get_doc_before_save()
		# "" and None are both blank, so a Desk save of a blank row is not a change.
		changed = previous is not None and (previous.get("staff_service_code") or "") != (
			self.get("staff_service_code") or ""
		)
		if self.calendar_event and (
			changed or (_has_treatment(self) and self.has_value_changed("scheduled_time"))
		):
			# Set before the native save, which re-reads the Event and validates the new start against this end.
			self._set_event_end()
		super().sync_calendar_event()

	def create_calendar_event(self) -> None:
		"""The native Event has no end. Also reached when the link was cleared, for AI and staff bookings."""
		super().create_calendar_event()
		if _has_treatment(self):
			self._set_event_end()

	def _set_event_end(self) -> None:
		"""Start plus the treatment's length; no end for a row without a treatment, as natively."""
		# Imported here: booking imports this module.
		from ai_call_center.booking import treatment_of

		end = None
		if _has_treatment(self):
			end = get_datetime(self.scheduled_time) + datetime.timedelta(minutes=treatment_of(self).minutes)
		frappe.db.set_value("Event", self.calendar_event, "ends_on", end, update_modified=False)

	def get_free_agent(self, busy_agents: set[str]) -> str | None:
		"""Busy means on an overlapping booking by treatment length (:meth:`_overlapping_agents`); ERPNext's
		own set is not added, the choice itself stays native. ERPNext's busy window is plus or minus
		``appointment_duration`` and counts every open row, Unverified included. A row's real length is its
		treatment (a blank one counts as ``appointment_duration``). So the only rows its set adds beyond ours
		are Unverified ones, and only while ``appointment_duration`` is no longer than the shortest treatment
		(30 minutes, for ``other``). Those hold no capacity but would leave a new booking unassigned while an
		agent is free."""
		return super().get_free_agent(self._overlapping_agents())

	def reassign_if_agent_busy(self) -> None:
		"""On a move, a longer treatment or a reopening, with real treatment intervals. With nobody free the
		assignment stays, as natively."""
		previous = self.get_doc_before_save()
		changed = self.has_value_changed("scheduled_time") or _is_lengthened(self, previous)
		if self.status == "Closed" or not (changed or _is_reopened(self, previous)):
			return
		current_agents = self.get_assigned_agents()
		if not current_agents:
			return
		busy = self._overlapping_agents()
		if busy.intersection(current_agents) and (agent := self.get_free_agent(busy)):
			clear_assignments(self.doctype, self.name, ignore_permissions=True)
			self.assign_agent(agent)

	def _overlapping_agents(self) -> set[str]:
		"""Agents on another open Appointment that overlaps this one by treatment length."""
		from ai_call_center import booking  # local: booking imports this module

		start = get_datetime(self.scheduled_time)
		end = start + datetime.timedelta(minutes=booking.treatment_of(self).minutes)
		return booking.busy_agents(start, end, exclude=self.name)


def _has_treatment(doc: Any) -> bool:
	return bool(doc.get("ai_service_code") or doc.get("staff_service_code"))


def agent_lacks_appointment_right(name: str | None, ptype: str, user: str | None = None) -> bool:
	"""True when ``user`` holds the Helpdesk ``Agent`` role and lacks the ``ptype`` right (``write``, ``print`` or
	``email``) on THIS Appointment (US-E1). The check is per document: Employee's write, print and email are ``if_owner``,
	so an Agent who is also an Employee keeps them on the bookings they own and loses them on the others. The share
	fallback is ignored (``ignore_share_permissions``): a read ``DocShare`` grants ``print`` and ``email`` through
	Frappe's fallback, which must not satisfy an Agent-only check. A missing or unsaved document is refused (fail
	closed). ``Administrator`` and users without ``Agent`` are never refused here."""
	user = user or frappe.session.user
	if user == "Administrator" or AGENT_ROLE not in frappe.get_roles(user):
		return False
	if not name or not frappe.db.exists(APPOINTMENT, name):
		return True
	# The pinned ``frappe.has_permission`` has no ``print_logs`` argument; the permissions module takes both.
	return not frappe.permissions.has_permission(
		APPOINTMENT,
		ptype,
		doc=name,
		user=user,
		print_logs=False,
		ignore_share_permissions=True,
	)


def _appointment_references(doc: Any) -> list[str]:
	"""The Appointment names a ``ToDo`` or ``Comment`` references: the incoming value and, on update, the stored
	(before-save) one. Checking both stops an update that clears or moves the reference from leaving the booking's
	assignment or comment behind; a loaded document (``on_trash``) carries its stored value."""
	type_field = "reference_type" if doc.doctype == "ToDo" else "reference_doctype"
	versions = [doc]
	if not doc.is_new() and (before := doc.get_doc_before_save()) is not None:
		versions.append(before)
	names: list[str] = []
	for version in versions:
		if version.get(type_field) == APPOINTMENT and version.get("reference_name"):
			names.append(str(version.get("reference_name")))
	return names


def refuse_agent_appointment_activity(doc: Any, method: str | None = None) -> None:
	"""``validate`` and ``on_trash`` of ``ToDo`` and ``Comment`` (hooks.py ``doc_events``): a user holding ``Agent`` who
	lacks write on a referenced booking may not assign it (the assignment ``ToDo`` and the ``Assigned`` comment Frappe
	writes), comment on it, or change or remove such a ``ToDo``/``Comment`` (close, re-point or delete an assignment;
	edit or delete a comment). Every referenced booking is checked, the incoming and the stored one.
	``assign_to.add`` only checks read, and ``add_comment`` inserts with ``ignore_permissions``, so the writes are
	refused here, on insert, update and delete."""
	if booking_write_active():
		return
	for name in _appointment_references(doc):
		if not agent_lacks_appointment_right(name, "write"):
			continue
		reason = (
			"agent_read_only_appointment_delete" if method == "on_trash" else "agent_read_only_appointment"
		)
		boundary.record_denial(APPOINTMENT, name, result_code="permission_denied", reason=reason)
		frappe.throw(
			f"Appointment {name} cannot be assigned, commented on, or have an assignment or comment changed or "
			"removed by a Helpdesk Agent with read-only access.",
			frappe.PermissionError,
		)


APPOINTMENT_PRINT_REASON = "agent_read_only_appointment_print"


def refuse_agent_appointment_print(name: str | None) -> None:
	"""Refuses printing of one Appointment for a user holding ``Agent`` who lacks ``print`` on it (recorded with
	:data:`APPOINTMENT_PRINT_REASON`). Used by ``before_print`` and by the whitelisted print entry points in
	``desk_guard`` (which run before the legacy WeasyPrint renderers, not reached by ``before_print``)."""
	if not agent_lacks_appointment_right(name, "print"):
		return
	boundary.record_denial(
		APPOINTMENT, name, result_code="permission_denied", reason=APPOINTMENT_PRINT_REASON
	)
	frappe.throw(
		f"Appointment {name} cannot be printed by a Helpdesk Agent with read-only access.",
		frappe.PermissionError,
	)


APPOINTMENT_EMAIL_REASON = "agent_read_only_appointment_email"


def refuse_agent_appointment_email(name: str | None) -> None:
	"""Refuses e-mailing one Appointment for a user holding ``Agent`` who lacks ``email`` on it (recorded with
	:data:`APPOINTMENT_EMAIL_REASON`). Frappe's native e-mail gate (``communication/email.py`` ``make``) runs the share
	fallback, which a read share satisfies, so this refusal is the gate for Agent-only users. Used by the
	``communication.email.make`` wrapper in ``desk_guard`` and by :meth:`GuardedAppointment.check_permission`."""
	if not agent_lacks_appointment_right(name, "email"):
		return
	boundary.record_denial(
		APPOINTMENT, name, result_code="permission_denied", reason=APPOINTMENT_EMAIL_REASON
	)
	frappe.throw(
		f"Appointment {name} cannot be e-mailed by a Helpdesk Agent with read-only access.",
		frappe.PermissionError,
	)


APPOINTMENT_FOLLOW_REASON = "agent_read_only_appointment_follow"
# The scheduled jobs of ``frappe/desk/form/document_follow.py`` that build and e-mail the follow digests.
FOLLOW_DIGEST_JOBS = tuple(
	f"frappe.desk.form.document_follow.send_{frequency}_updates"
	for frequency in ("hourly", "daily", "weekly")
)


def refuse_agent_appointment_follow(name: str | None) -> None:
	"""Refuses an explicit follow of one Appointment by a user holding ``Agent`` who lacks ``email`` on it: a follow
	makes Frappe e-mail the booking's field changes and comments to the follower. Used by the ``follow_document`` and
	``update_follow`` wrappers in ``desk_guard``."""
	if not agent_lacks_appointment_right(name, "email"):
		return
	boundary.record_denial(
		APPOINTMENT, name, result_code="permission_denied", reason=APPOINTMENT_FOLLOW_REASON
	)
	frappe.throw(
		f"Appointment {name} cannot be followed by a Helpdesk Agent with read-only access.",
		frappe.PermissionError,
	)


def _log_removed_follows(follows: list[str]) -> None:
	"""Record names only (``Document Follow`` row names), never the follower or booking values."""
	frappe.logger("ai_call_center.booking_guard", allow_site=True).info(
		{"event": "agent_appointment_follows_removed", "follows": follows}
	)


def document_follow_on_update(doc: Any, method: str | None = None) -> None:
	"""``Document Follow`` ``on_update`` (insert and update): drops a follow of an Appointment for a follower who lacks
	``email`` on it. It removes the row and does not raise, because Frappe follows automatically inside assign, share,
	like and comment (``_follow_document``), which for staff acting on an Agent must still succeed."""
	if doc.get("ref_doctype") != APPOINTMENT:
		return
	if not agent_lacks_appointment_right(doc.get("ref_docname"), "email", doc.get("user")):
		return
	frappe.db.delete("Document Follow", {"name": doc.name})
	_log_removed_follows([doc.name])


def remove_agent_appointment_follows() -> int:
	"""Deletes every Appointment follow whose follower lacks ``email`` on that booking: rows from before the guard, or
	left behind by a later role change."""
	rows = frappe.get_all(
		"Document Follow",
		filters={"ref_doctype": APPOINTMENT},
		fields=["name", "ref_docname", "user"],
	)
	names = [row.name for row in rows if agent_lacks_appointment_right(row.ref_docname, "email", row.user)]
	if names:
		frappe.db.delete("Document Follow", {"name": ["in", names]})
		_log_removed_follows(names)
	return len(names)


def apply_agent_follow_cleanup() -> None:
	"""The ``after_install`` / ``after_migrate`` entry (hooks.py): :func:`remove_agent_appointment_follows`, committed."""
	remove_agent_appointment_follows()
	frappe.db.commit()


def before_follow_digest_job(kwargs: dict[str, Any] | None = None) -> None:
	"""``before_job`` hook: runs :func:`remove_agent_appointment_follows` before a follow digest job, so the digest is
	built without those follows. A failure here fails the job, and no digest is sent."""
	if (kwargs or {}).get("job_type") in FOLLOW_DIGEST_JOBS:
		remove_agent_appointment_follows()


def appointment_before_print(doc: Any, method: str | None = None, *args: Any, **kwargs: Any) -> None:
	"""``before_print`` doc event (defence in depth): the HTML print view and the Jinja PDF path run it after Frappe's own
	permission check and before any HTML is rendered (``frappe/www/printview.py`` ``get_rendered_template``). Frappe's
	print check accepts ``read`` OR ``print``, so a user with Agent and read but no print right on the booking would
	otherwise render it. The legacy WeasyPrint paths do not run this event; ``desk_guard`` refuses them first."""
	refuse_agent_appointment_print(doc.get("name"))


def _changed_ai_fields(doc: Any) -> list[str]:
	if doc.is_new():
		return [f for f in AI_APPOINTMENT_FIELDS if doc.get(f)]
	return [f for f in AI_APPOINTMENT_FIELDS if doc.has_value_changed(f)]


def appointment_validate(doc: Any, method: str | None = None) -> None:
	if booking_write_active():
		return
	operation = "insert" if doc.is_new() else "update"
	if is_ai_role_holder(frappe.session.user):
		_refuse(doc.name, result_code="protected_record", reason=f"ai_principal_appointment_{operation}")
	changed = _changed_ai_fields(doc)
	if changed:  # every user, Administrator included; field names only, never values
		_refuse(
			doc.name, result_code="protected_field", reason=f"protected_field_{operation}:{','.join(changed)}"
		)
	if doc.get("ai_service_code") and doc.get("staff_service_code"):  # the treatment of an AI booking is fixed
		_refuse(
			doc.name, result_code="protected_field", reason=f"protected_field_{operation}:staff_service_code"
		)
	_staff_capacity_check(doc)
	_warn_past_closing(doc)


def _is_reopened(doc: Any, previous: Any) -> bool:
	"""A saved row that goes from a status holding no capacity (:data:`booking.NON_COUNTING`) to one that does."""
	from ai_call_center import booking  # local: booking imports this module

	return (
		previous is not None
		and previous.get("status") in booking.NON_COUNTING
		and doc.get("status") not in booking.NON_COUNTING
	)


def _is_lengthened(doc: Any, previous: Any) -> bool:
	"""A saved row whose treatment now takes longer than before the save."""
	from ai_call_center import booking  # local: booking imports this module

	return previous is not None and booking.treatment_of(doc).minutes > booking.treatment_of(previous).minutes


def _staff_capacity_check(doc: Any) -> None:
	"""Every non-AI writer (Desk staff, Administrator, System Manager): the exact treatment-interval check that
	``booking.require_free`` runs for AI bookings, so a Desk save cannot overlap a running treatment. Runs only
	on an insert, a ``scheduled_time`` change, a longer treatment, or a status change from a non-counting status to a
	counting one.
	Other edits, and closing a row, are never refused, so an existing overlap stays editable and closable. The
	capacity lock is already held here: ``check_if_latest`` takes it before ``validate`` on insert and update
	(ERPNext ``appointment.py:49-53``; Frappe ``document.py:717``, ``:827`` before ``:725``, ``:833``).
	A row whose resulting status is Closed holds no capacity, so it is never checked, even when ``scheduled_time``
	changes in the same save."""
	from ai_call_center import booking  # local: booking imports this module

	if doc.get("status") == "Closed":
		return
	new = doc.is_new()
	previous = None if new else doc.get_doc_before_save()
	reopened = _is_reopened(doc, previous)
	minutes = booking.treatment_of(doc).minutes
	lengthened = _is_lengthened(doc, previous)
	if not (new or reopened or lengthened or doc.has_value_changed("scheduled_time")):
		return
	start = get_datetime(doc.get("scheduled_time"))
	end = start + datetime.timedelta(minutes=minutes)
	agents = booking.lock_capacity(refuse_empty=False)  # idempotent under the held lock; the locked count
	booking.require_free_interval(start, end, agents, exclude=None if new else doc.name)


def _warn_past_closing(doc: Any) -> None:
	"""A staff treatment that runs past closing time warns and saves (owner decision). Checked when a booking with a
	staff treatment is new, moved or given another treatment, and is not Closed."""
	from ai_call_center import booking  # local: booking imports this module

	if doc.get("status") == "Closed" or not doc.get("staff_service_code"):
		return
	if not (doc.is_new() or any(map(doc.has_value_changed, ("scheduled_time", "staff_service_code")))):
		return
	start = get_datetime(doc.get("scheduled_time"))
	end = start + datetime.timedelta(minutes=booking.treatment_of(doc).minutes)
	closing = booking.closing_time(start)
	if closing and end > closing:
		frappe.msgprint(
			frappe._("This treatment ends at {0}, after closing time {1}.").format(
				f"{end:%H:%M}", f"{closing:%H:%M}"
			),
			title=frappe._("Past closing time"),
			indicator="orange",
		)


# Records the Appointment controller creates for a booking (R1, round 4 G1/G2): the Public calendar Event and
# its participant row (the customer's e-mail), the assignment ToDo and the Communication Event.after_insert
# makes. docs/12 "Side records of a booking" lists every other table and how it is protected.
AI_BLIND_DOCTYPES = ("Event", "Event Participants", "ToDo", "Communication", "Communication Link")


def is_ai_role_holder(user: str | None = None) -> bool:
	"""Holder of any AI role (``boundary.AI_ROLES``, AI Automation too); never ``Administrator``."""
	user = user or frappe.session.user
	return user != "Administrator" and bool(boundary.AI_ROLES & set(frappe.get_roles(user)))


def is_booking_blind(user: str | None = None) -> bool:
	"""The principals kept away from booking records (F-EVT): every AI role holder, and every Nod-only principal
	(``nod_access.is_nod_only_principal``: a Nod record role and no role that reads the protected HD Ticket level).
	A Nod-only principal is a Desk user, so Frappe's own rules would let it read the customer's calendar Event
	and participant e-mail; it has no calendar purpose. ``Administrator`` never is one."""
	# Imported here, not at module level: keeps the Nod module out of this module's import graph.
	from ai_call_center.nod_access import is_nod_only_principal

	user = user or frappe.session.user
	return is_ai_role_holder(user) or is_nod_only_principal(user)


def ai_blind_has_permission(
	doc: Any, ptype: str = "read", user: str | None = None, debug: bool = False
) -> bool:
	"""``has_permission`` hook of :data:`AI_BLIND_DOCTYPES`: the Appointment controller creates a Public
	calendar ``Event`` (subject: the customer's name), a participant row, an assignment ``ToDo`` and a
	``Communication`` for each booking, which Frappe's own rules let any logged-in user (or the owning AI
	principal) read. Booking-blind principals (:func:`is_booking_blind`) get no native access to any of them;
	the booking tools never read them through a permission check. A hook can only deny; staff are unaffected."""
	user = user or frappe.session.user
	if booking_write_active() or not is_booking_blind(user):
		return True
	if _is_ticket_todo(doc):
		# An HD Ticket assignment ToDo is not a booking record. A write is left to ticket_guard (the ToDo
		# validate/on_trash guards), which refuses it with its own protected_assignment_* audit row. Reads stay
		# denied here, and todo_has_permission still denies the AI role holders' reads.
		from ai_call_center.ticket_guard import WRITE_PTYPES

		return ptype in WRITE_PTYPES
	return False


def _is_ticket_todo(doc: Any) -> bool:
	"""Whether ``doc`` is a ``ToDo`` document that references an ``HD Ticket``. A bare name is treated as not
	one (the deny stays in force): this hook is registered for several DocTypes and cannot tell which."""
	if isinstance(doc, str) or getattr(doc, "doctype", None) != "ToDo":
		return False
	return doc.get("reference_type") == "HD Ticket"


def ai_blind_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""``permission_query_conditions`` (list, report view, ``get_list``, search): a booking-blind principal sees
	no row; the condition is ANDed with the native one."""
	user = user or frappe.session.user
	return "1=0" if (not booking_write_active() and is_booking_blind(user)) else ""


# F-EVT: a DocShare grants read past every ``has_permission`` hook (``frappe/permissions.py``
# ``false_if_not_shared``) and adds the shared rows to list queries (``frappe/database/query.py``), so no hook
# can deny a share-granted read. The share is refused when it is created. ``Appointment`` is included: its
# customer name and e-mail are the booking's, the same data as the side records.
SHARE_BLIND_DOCTYPES = (*AI_BLIND_DOCTYPES, "Appointment")
# The DocShare rights (``frappe/core/doctype/docshare/docshare.json``): a share that grants none of them is being revoked.
SHARE_RIGHTS = ("read", "write", "share", "submit")


def refuse_booking_share(doc: Any, method: str | None = None) -> None:
	"""``DocShare`` ``validate`` (hooks.py ``doc_events``): refuses a share of a booking record to a
	booking-blind principal, and every ``everyone`` share of one (it reaches those principals too). Frappe's
	``add_docshare`` saves the share with ``ignore_permissions``, which still runs this hook. Only granting is
	refused: ``frappe.share.set_permission(..., value=0)`` saves the share with its rights cleared before deleting
	it, and that revocation must go through. Shares that already exist are not removed here."""
	if doc.get("share_doctype") not in SHARE_BLIND_DOCTYPES:
		return
	if not any(cint(doc.get(right)) for right in SHARE_RIGHTS):
		return
	if cint(doc.get("everyone")) or (doc.get("user") and is_booking_blind(doc.user)):
		frappe.throw(
			f"{doc.share_doctype} {doc.share_name} cannot be shared with {doc.user or 'everyone'}: booking "
			"records are not shared with Nod-only principals or AI principals.",
			frappe.PermissionError,
		)


def _delete_share(name: str) -> None:
	frappe.delete_doc("DocShare", name, ignore_permissions=True, flags={"ignore_share_permission": True})


def remove_blind_booking_shares() -> dict[str, int]:
	"""Idempotent ``after_install`` / ``after_migrate`` cleanup (F-EVT, S2), modelled on
	``nod_access.remove_assignment_derived_shares``. A share created before :func:`refuse_booking_share` existed
	grants read past every ``has_permission`` hook, so it is deleted here: every ``DocShare`` of a booking record
	(``SHARE_BLIND_DOCTYPES``) that is ``everyone``-wide or granted to a booking-blind principal. A share granted
	to any other user (staff) is kept. Returns and logs counts only."""
	blind: dict[str, bool] = {}
	removed = 0
	shares = frappe.get_all(
		"DocShare",
		filters={"share_doctype": ["in", list(SHARE_BLIND_DOCTYPES)]},
		fields=["name", "user", "everyone"],
	)
	for share in shares:
		if cint(share.everyone):
			drop = True
		elif share.user:
			if share.user not in blind:
				blind[share.user] = is_booking_blind(share.user)
			drop = blind[share.user]
		else:
			drop = False
		if drop:
			_delete_share(share.name)
			removed += 1
	logger = frappe.logger("ai_call_center.booking_guard", allow_site=True)
	logger.info({"event": "blind_booking_shares_removed", "shares_removed": removed})
	return {"shares_removed": removed}


def apply_blind_share_cleanup() -> None:
	"""The ``after_install`` / ``after_migrate`` entry (hooks.py): :func:`remove_blind_booking_shares`, committed."""
	remove_blind_booking_shares()
	frappe.db.commit()


def _purge_blind_shares_of(user: str | None) -> int:
	"""Deletes the booking-record shares of ``user`` when that user is booking-blind now (a role just granted or
	kept). Staff are never touched. Roles are re-read: the role change may be the one this call is reacting to."""
	if not user or user in ("Administrator", "Guest"):
		return 0
	frappe.clear_cache(user=user)
	if not is_booking_blind(user):
		return 0
	names = frappe.get_all(
		"DocShare",
		filters={"user": user, "share_doctype": ["in", list(SHARE_BLIND_DOCTYPES)]},
		pluck="name",
	)
	for name in names:
		_delete_share(name)
	return len(names)


def on_booking_blind_role_change(doc: Any, method: str | None = None, *args: Any, **kwargs: Any) -> None:
	"""Role transition (F-EVT, S2): ``Has Role`` after_insert / on_update / after_delete and ``User`` on_update.
	A user who has become booking-blind (a Nod record role added, or the last non-staff role removed) loses the
	shares of the booking records it already held. ``Has Role`` is purged on ``after_delete``, not ``on_trash``:
	Frappe runs ``on_trash`` before the row is deleted, so the role set would still include the removed role. A
	row moved to another ``parent`` on ``on_update`` also re-evaluates the former parent. It never raises: a failure
	is logged (exception type only) and the role change goes through."""
	try:
		if doc.doctype != "Has Role":
			_purge_blind_shares_of(doc.get("name"))
			return
		if not is_user_role_row(doc):
			return
		_purge_blind_shares_of(doc.get("parent"))
		if method == "on_update":
			before = doc.get_doc_before_save()
			former = before.get("parent") if before else None
			if former and former != doc.get("parent"):
				_purge_blind_shares_of(former)
	except Exception as exc:
		frappe.logger("ai_call_center.booking_guard", allow_site=True).error(
			f"booking-blind share purge failed: {type(exc).__name__}"
		)


def event_before_insert(doc: Any, method: str | None = None) -> None:
	"""A calendar ``Event`` created inside a booking write never sends reminders, whatever the site's
	``Appointment Booking Settings.email_reminders`` says (ERPNext copies it onto the Event)."""
	if booking_write_active():
		doc.send_reminder = 0


def appointment_on_trash(doc: Any, method: str | None = None) -> None:
	if is_ai_role_holder(frappe.session.user):
		_refuse(doc.name, result_code="protected_record", reason="ai_principal_appointment_delete")


def appointment_before_rename(doc: Any, method: str | None = None, *args: Any, **kwargs: Any) -> None:
	if is_ai_role_holder(frappe.session.user):
		_refuse(doc.name, result_code="protected_record", reason="ai_principal_appointment_rename")


def refuse_outbound_for_ai(doc: Any, method: str | None = None) -> None:
	"""``Email Queue`` ``before_insert``: ``frappe.sendmail`` always inserts a queue row (muting only stops
	sending), so the row itself is refused for booking writes and AI principals."""
	if booking_write_active() or boundary.is_ai_principal(frappe.session.user or "Guest"):
		raise frappe.OutgoingEmailError("Outbound e-mail is disabled for AI operations.")
