"""``dining.request_table`` (S3-1, Azure Haven restaurant requests; addendum A-4).

A table request is NOT an Appointment: it is a Helpdesk ticket in the booking category (Front Desk by default,
``service_catalogue.DINING_CATEGORY``), built with the same ticket path as ``ticket.create_ticket``. The outlet
hours come from the catalogue (``service_catalogue.OUTLETS``); an outlet without published hours accepts any time.
Refusals are the same structured errors the other AI tools use. A same-key replay returns the stored result.
"""

from __future__ import annotations

import datetime
import re
from typing import Any

from frappe.utils import now_datetime

from ai_call_center import journal, service_catalogue, sessions, ticket_rules
from ai_call_center.api.booking import date_field
from ai_call_center.api.ticket import _created, _insert_ticket, _ticket_data, choice, current_caller
from ai_call_center.boundary import (
	AI_RECEPTIONIST,
	Field,
	InvalidRequest,
	Outcome,
	PolicyRefused,
	ai_method,
	text,
)

KIND_REQUEST_TABLE, EVENTS_REQUEST_TABLE = "ticket.request_table", ("ticket.created",)
TIME_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")


def _local_time(value: Any) -> datetime.time:
	match = TIME_RE.fullmatch(value) if isinstance(value, str) else None
	if not match:
		raise InvalidRequest("local_time_invalid")
	return datetime.time(int(match.group(1)), int(match.group(2)))


def _time_field() -> Field:
	def parse(value: Any) -> str:
		_local_time(value)  # refuses anything but HH:MM (24-hour)
		return str(value)

	return Field(parse, required=True)


def _party_field() -> Field:
	def parse(value: Any) -> int:
		if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= service_catalogue.MAX_PARTY_SIZE:
			raise InvalidRequest("party_size_invalid")
		return value

	return Field(parse, required=True)


@ai_method(
	roles=(AI_RECEPTIONIST,),
	methods=("POST",),
	fields={
		"outlet_code": choice(service_catalogue.OUTLET_BY_CODE),
		"local_date": date_field(),
		"local_time": _time_field(),
		"party_size": _party_field(),
		"notes": text(1, 500, required=False),
	},
	keyed=True,
	session=sessions.REQUIRED,
)
def request_table(
	outlet_code: str, local_date: str, local_time: str, party_size: int, notes: str | None = None
) -> Outcome:
	"""Record a restaurant table request as a booking-category ticket (no Appointment, no Event)."""
	outlet = service_catalogue.OUTLET_BY_CODE[outlet_code]
	when = datetime.datetime.combine(datetime.date.fromisoformat(local_date), _local_time(local_time))
	caller = current_caller()
	subject = f"Table request: {outlet.name}, {local_date} {local_time}, party of {party_size}"
	issue = subject if not notes else f"{subject}\n{notes}"

	def execute(op: Any) -> journal.DomainResult:
		if when <= now_datetime():
			raise PolicyRefused("requested_time_in_past")
		if outlet.hours is not None and not outlet.hours[0] <= when.time() < outlet.hours[1]:
			raise PolicyRefused("outside_outlet_hours")
		decision = ticket_rules.route(service_catalogue.DINING_CATEGORY, f"{subject}\n{issue}")
		name = _insert_ticket(op, subject=subject, issue=issue, decision=decision, caller=caller)
		return _created(name, decision, caller, _ticket_data(name))

	return journal.run_keyed(
		kind=KIND_REQUEST_TABLE,
		payload={
			"outlet_code": outlet_code,
			"local_date": local_date,
			"local_time": local_time,
			"party_size": party_size,
			"notes": notes,
		},
		execute=execute,
		events=EVENTS_REQUEST_TABLE,
	)
