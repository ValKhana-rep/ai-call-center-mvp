"""BOOK-03 chunk 1: proof of ERPNext 16.55.0's NATIVE pooled appointment capacity (owner decision B1).

No ``ai_call_center`` booking code is exercised here: every write goes through the native
``Appointment`` controller (``erpnext/crm/doctype/appointment/appointment.py``) via the native entry
points, so these tests record the behaviour the later BOOK-03 tools will rely on (docs/12 §3
"BOOK-03 native pooled-capacity proof").

Concurrency is real: every racer runs on its own site connection in its own thread (like separate
gunicorn workers), all racers are released together by a ``threading.Barrier`` (in-process) or are
parked behind the native capacity lock held by another connection (HTTP), and every round is
repeated. ``innodb_snapshot_isolation`` differs between the host stack (OFF, frappe_docker) and CI
(ON, the MariaDB 11.8 default), so the in-process races run under both session settings; the HTTP
race runs under the server's global setting.

Isolation contract: these tests commit. Every Appointment they create has a ``customer_name``
starting with ``BOOK03 `` and is removed in ``tearDown`` together with its Event, ToDo, Comment,
Communication, Notification Log, Version, Deleted Document and ``tabSeries`` (``APMT-BOOK03 ...`` naming
counter) rows. The Error Log diagnostics the HTTP race causes are removed by EXACT identity, never by a
predicate: ``RaceDiagnostics`` tags and records every deferred ``Error Log`` insert made BY THE RACE'S OWN
REQUEST WORKER THREADS (the threads that run its two WSGI requests; every other thread's payload passes
through untouched) and removes exactly those queue entries / rows. Appointment Booking Settings are
restored; test users are removed by ``support.Residue``. ``scripts/ci_frappe_site_checks.py residue``
asserts, COARSELY and site-wide, that nothing is left.

Thread hygiene: a Python thread cannot be killed. The threads of the HTTP race (the request workers that
run the WSGI requests, their callers, the lock holder) are drained within a bounded time (one snapshot
taken when the race body exits, see the known gaps below), and the racers of
``race()`` are joined within a bounded time. A survivor fails the test and poisons the module
(``SitePoison``), so its remaining site-backed tests fail fast; no site cleanup runs once it has been detected; the
HTTP race's two patches are NOT restored (``race()`` holds no patches of its own).

Known gaps: the HTTP race's two drain-snapshot gaps require an earlier failure (the drain takes ONE
snapshot of the registered threads when the race body exits, so on an early failure a worker adopted after
it is not drained and a registered but unstarted thread makes ``join()`` raise before the poison is set),
and a survivor failure does not stop caller-applied patches, ``tearDown``'s Email Queue check, Frappe's
class cleanups and the next ``setUpClass``, or other test modules. The plain ``http()`` calls (while a
worker is still in ``response.close()``) and the lock holder of
``test_c_capacity_read_under_native_lock_is_the_guard_primitive`` have no drain or poison and can outlive
their timed joins while the test passes. The tests assume a site with ``developer_mode`` off and do not
cover an unreachable Redis. A failing HTTP test can
print the synthetic staff API key (traceback locals; this module is not sealed). docs/12 §3 states these
limits.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import datetime
import gc
import json
import re
import threading
import time
import unittest
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from typing import Any
from unittest.mock import MagicMock, patch

import frappe
from frappe import deferred_insert as deferred_insert_module
from frappe.desk.doctype.event.event import Event
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, cint, getdate, now_datetime, to_timedelta

from ai_call_center import seeding
from ai_call_center.tests import support
from ai_call_center.tests.support import SITE, HttpTimeout, Residue, http

TAG = "BOOK03"  # customer_name prefix of every Appointment these tests create (residue-checked)
SETTINGS = "Appointment Booking Settings"
PARTY = "Demo Clinic - Patient A"  # seeded synthetic Customer (no Lead is created when party is set)
# F-EVT: an AI Operations Manager principal (the seeded mis.mgr@example.test, AI role only, split 2026-12-08) is a Nod-only, booking-blind principal:
# native assignment to it needs a share that refuse_booking_share refuses, so the pool's third member is a plain
# Sales User created for these tests (ensure_pool_sales_user). agent.one and reception.staff are Sales Users only.
POOL_SALES_USER = "pool.sales@example.test"
POOL = ("agent.one@example.test", "reception.staff@example.test", POOL_SALES_USER)
CAPACITY_ERROR = "Time slot is not available"  # literal from appointment.py:163
# Error Log title Frappe writes when the agent's assignment e-mail cannot be built because no
# outgoing Email Account exists (frappe/desk/doctype/notification_log/notification_log.py:63-67).
NOTIFICATION_EMAIL_FAILURE = "Failed to send notification email"
# An HTTP 500 of the REST/savedocs race leaves a deferred Error Log behind: ``handle_exception`` calls
# ``log_error_snapshot`` for every status >= 500 (and, under developer_mode, for any status; frappe/app.py:428-429), which calls
# ``log_error(title=str(exception), defer_insert=True)`` (frappe/utils/error.py:164-171) ->
# ``Document.deferred_insert`` (frappe/model/document.py:2257-2269) -> ``frappe.deferred_insert.deferred_insert``
# (frappe/deferred_insert.py:15-25), which RPUSHes the JSON payload onto the Redis list below. That last
# function is the single point ``RaceDiagnostics`` wraps (test-only; restored on exit unless a survivor keeps it).
ERROR_LOG_QUEUE = "insert_queue_for_Error Log"
DIAGNOSTIC_MARKER = "book03-race-"  # prefix of the unique ``reference_name`` stamped on each captured payload
# The capacity lock is ``frappe.db.get_single_value("Appointment Booking Settings", "number_of_agents",
# for_update=True)`` (erpnext appointment.py:424-428), i.e. a ``SELECT ... FROM `tabSingles` WHERE ...
# FOR UPDATE`` (frappe/database/database.py:892-922). Every fragment must appear in the statement text.
CAPACITY_LOCK_SQL_FRAGMENTS = ("tabsingles", "appointment booking settings", "number_of_agents", "for update")
HOLD_TIMEOUT = 150  # seconds the lock holder waits for the coordinator's release before it gives up
ROUNDS = 30  # rounds per isolation setting for the in-process races
HTTP_ROUNDS = 10
EDIT_ROUNDS = 10
# Bounded drains (seconds). WORKER_DRAIN exceeds ``support.HTTP_TIMEOUT`` (120), so a caller whose request
# timed out is joined too; anything still alive after it is a survivor.
WORKER_DRAIN = 150
RACE_JOIN = 180  # ``race()``: all racers must have finished within this


# ------------------------------------------------------------------------------------- thread hygiene


class WorkerSurvivedError(AssertionError):
	"""A thread of a race is still running after its bounded drain (it cannot be killed)."""


class SitePoison:
	"""Set when a race thread could not be drained. From then on no site cleanup runs (Appointment purge,
	diagnostics removal, pool restore, residue removal) and every site-backed test of this module fails fast
	in ``setUp``: the site has a live stray thread that may still commit or enqueue, and must be discarded.
	After an HTTP-race survivor only that race's two patches (the deferred-insert capture and the lock
	probe) stay in place; ``race()`` holds no patches of its own. Not held or stopped: patches applied by
	the caller around ``race()``/``http()`` (restored as the error unwinds), ``tearDown``'s Email Queue
	check, Frappe's inherited class cleanups and the next class's ``setUpClass``, other test modules."""

	def __init__(self) -> None:
		self.reason: str | None = None
		self.held: contextlib.ExitStack | None = None  # keeps the un-restored patches referenced (see below)

	def mark(self, reason: str) -> None:
		if self.reason is None:
			self.reason = reason

	def require_clean(self) -> None:
		if self.reason is not None:
			raise AssertionError(f"module poisoned by an earlier test, nothing runs against this site: {self.reason}")

	def run_cleanup(self, cleanup: Callable[[], Any]) -> bool:
		"""Run ``cleanup`` unless poisoned (a live worker may still write); True when it ran."""
		if self.reason is not None:
			return False
		cleanup()
		return True


POISON = SitePoison()


def drain_threads(threads: Sequence[threading.Thread], timeout: float) -> list[threading.Thread]:
	"""Join ``threads`` within ONE shared deadline; return those still alive."""
	deadline = time.monotonic() + timeout
	for thread in threads:
		thread.join(max(0.0, deadline - time.monotonic()))
	return [thread for thread in threads if thread.is_alive()]


def fail_on_survivors(
	survivors: Sequence[threading.Thread],
	what: str,
	*,
	poison: SitePoison | None = None,
	cause: BaseException | None = None,
) -> None:
	"""Poison the module and raise; the original failure (if any) is chained as ``__cause__``."""
	poison = poison or POISON
	names = [thread.name for thread in survivors]
	reason = (
		f"{what}: thread(s) still running after the bounded drain: {names}. A Python thread cannot be killed: "
		"the patches stay in place and no cleanup runs while they live; the remaining tests of this module "
		"fail fast; discard this site."
	)
	if cause is not None:
		reason += f" Original failure: {cause!r}"
	poison.mark(reason)
	raise WorkerSurvivedError(reason) from cause


class RaceWorkers:
	"""The threads of one race. ``adopt`` registers the ACTUAL request worker threads (the identity that scopes
	diagnostic capture and is drained); ``watch`` registers further threads that only have to be drained."""

	def __init__(self) -> None:
		self._guard = threading.Lock()
		self._adopted: list[threading.Thread] = []
		self._watched: list[threading.Thread] = []

	def adopt(self, thread: threading.Thread) -> None:
		with self._guard:
			self._adopted.append(thread)

	def watch(self, thread: threading.Thread) -> None:
		with self._guard:
			self._watched.append(thread)

	def is_current(self) -> bool:
		"""True only inside one of the adopted request worker threads (identity, not name)."""
		current = threading.current_thread()
		with self._guard:
			return any(thread is current for thread in self._adopted)

	def threads(self) -> list[threading.Thread]:
		with self._guard:
			return [*self._adopted, *self._watched]


@contextlib.contextmanager
def patches_until_drained(
	workers: RaceWorkers,
	patches: Sequence[Any],
	*,
	poison: SitePoison | None = None,
	timeout: float | None = None,
) -> Iterator[None]:
	"""Enter ``patches``; undo them only after EVERY thread registered when the body exits has finished (bounded drain).

	The drain takes ONE snapshot of the registered threads when the body exits. That is enough when the body
	reached both lock probes (both real workers are then adopted and started). On an early failure a worker
	adopted after the snapshot is not drained (the patches can then be undone and cleanup can run while it
	lives, unpoisoned), and a registered but unstarted thread makes ``join()`` raise ``RuntimeError`` before
	the poison is set and without undoing the patches; that ``RuntimeError`` replaces the body's failure as the
	raised exception (no ``__cause__``; the original is only the implicit ``__context__``). Both cases require
	an earlier failure of the body, so the test fails.

	Survivor: the patches are NOT undone (capture stays active: that is the isolation), the module is
	poisoned and ``WorkerSurvivedError`` is raised, chained to the body's own failure when there was one
	(on this path the original failure is chained, not replaced). No survivor: the patches are undone and the body's
	exception, if any, propagates unchanged."""
	poison = poison or POISON
	stack = contextlib.ExitStack()
	for entry in patches:
		stack.enter_context(entry)
	failure: BaseException | None = None
	try:
		yield
	except BaseException as exc:
		failure = exc
	survivors = drain_threads(workers.threads(), WORKER_DRAIN if timeout is None else timeout)
	if survivors:
		# The popped stack must stay referenced: collecting a generator-based patch would restore it.
		poison.held = stack.pop_all()
		fail_on_survivors(survivors, "race workers", poison=poison, cause=failure)
	stack.close()
	if failure is not None:
		raise failure


# --------------------------------------------------------------------------------------------- helpers


def isolation_settings() -> tuple[str | None, ...]:
	"""Session values of innodb_snapshot_isolation to test (both when the server supports it)."""
	supported = frappe.db.sql("SHOW SESSION VARIABLES LIKE 'innodb_snapshot_isolation'")
	return ("OFF", "ON") if supported else (None,)


def global_snapshot_isolation() -> str | None:
	row = frappe.db.sql("SHOW GLOBAL VARIABLES LIKE 'innodb_snapshot_isolation'")
	return row[0][1] if row else None


def future_slots(step_minutes: int | None = None, minutes: int | None = None) -> Iterator[datetime.datetime]:
	"""Distinct bookable slot starts (working hours, grid, advance window, not a holiday).

	S3-1: ``step_minutes`` is the start spacing and ``minutes`` the treatment length the whole slot must fit
	(both default to the native ``appointment_duration``, the pre-S3-1 behaviour).
	"""
	from erpnext.setup.doctype.holiday_list.holiday_list import is_holiday

	settings = frappe.get_cached_doc(SETTINGS)
	step = datetime.timedelta(minutes=step_minutes or cint(settings.appointment_duration))
	duration = datetime.timedelta(minutes=minutes or cint(settings.appointment_duration))
	weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
	today = getdate()
	for offset in range(1, cint(settings.advance_booking_days)):
		day = add_days(today, offset)
		if is_holiday(settings.holiday_list, day):
			continue
		for row in settings.availability_of_slots:
			if row.day_of_week != weekdays[day.weekday()]:
				continue
			start = datetime.datetime.combine(day, datetime.time()) + to_timedelta(row.from_time)
			end = datetime.datetime.combine(day, datetime.time()) + to_timedelta(row.to_time)
			while start + duration <= end:
				yield start
				start += step


def appointment(slot: datetime.datetime, label: str, **extra: Any) -> dict[str, Any]:
	return {
		"doctype": "Appointment",
		"scheduled_time": str(slot),
		"customer_name": f"{TAG} {label}",
		"customer_email": "alex.rivera@example.test",
		"appointment_with": "Customer",
		"party": PARTY,
		"status": "Open",
		**extra,
	}


def is_capacity_error(exc: BaseException) -> bool:
	return isinstance(exc, frappe.ValidationError) and CAPACITY_ERROR in str(exc)


def is_snapshot_conflict(exc: BaseException) -> bool:
	"""MariaDB ER_CHECKREAD (1020) under innodb_snapshot_isolation=ON; Frappe maps it to
	QueryDeadlockError (frappe/database/mariadb/database.py ``is_deadlocked``)."""
	return isinstance(exc, frappe.QueryDeadlockError) and "1020" in str(exc)


Outcome = tuple[bool, Any]  # (succeeded, value or exception)


def race(
	actions: list[Callable[[], Callable[[], Any]]],
	*,
	isolation: str | None = None,
	user: str = "Administrator",
) -> list[Outcome]:
	"""Run each action on its own site connection and thread; all are released together.

	An action is ``prepare() -> act``: ``prepare`` builds the document (meta warmed, no lock taken),
	then every thread waits at the barrier, calls ``act()`` and commits (or rolls back on error).

	``race()`` holds no patches of its own. A racer still alive after ``RACE_JOIN`` cannot be killed: the
	call fails with ``WorkerSurvivedError`` and poisons the module (nothing is restored or kept here).
	"""
	site, sites_path = SITE(), frappe.local.sites_path
	barrier = threading.Barrier(len(actions))
	outcomes: list[Outcome | None] = [None] * len(actions)

	def run(index: int, prepare: Callable[[], Callable[[], Any]]) -> None:
		try:
			frappe.init(site, sites_path=sites_path)
			frappe.connect()
			frappe.set_user(user)
			try:
				if isolation:
					frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {isolation}")
				act = prepare()
				barrier.wait(60)
				try:
					value = act()
					frappe.db.commit()
					outcomes[index] = (True, value)
				except Exception as exc:
					frappe.db.rollback()
					outcomes[index] = (False, exc)
			finally:
				frappe.db.rollback()
				frappe.destroy()
		except BaseException as exc:  # setup failure: surfaced below
			barrier.abort()
			outcomes[index] = (False, RuntimeError(f"racer setup failed: {exc!r}"))

	threads = [
		threading.Thread(target=run, args=(i, a), context=contextvars.Context())
		for i, a in enumerate(actions)
	]
	for thread in threads:
		thread.start()
	survivors = drain_threads(threads, RACE_JOIN)
	if survivors:  # a racer cannot be killed: no cleanup may run while it lives
		fail_on_survivors(survivors, "race() racers")
	assert all(o is not None for o in outcomes), outcomes
	return [o for o in outcomes if o is not None]


def insert_action(
	slot: datetime.datetime, label: str, *, read_first: bool = False
) -> Callable[[], Callable[[], Any]]:
	"""``read_first`` makes a consistent read before the barrier, so the transaction's read view
	predates the other racers' commits - as in a real request, which reads before it writes."""

	def prepare() -> Callable[[], Any]:
		frappe.get_meta("Appointment")
		frappe.get_meta("Event")
		doc = frappe.get_doc(appointment(slot, label))
		if read_first:
			frappe.db.sql("SELECT COUNT(*) FROM `tabAppointment`")

		def act() -> str:
			doc.insert()
			return doc.name

		return act

	return prepare


def move_action(name: str, slot: datetime.datetime) -> Callable[[], Callable[[], Any]]:
	def prepare() -> Callable[[], Any]:
		doc = frappe.get_doc("Appointment", name)
		doc.scheduled_time = str(slot)

		def act() -> str:
			doc.save()
			return doc.name

		return act

	return prepare


def run_action(prepare: Callable[[], Callable[[], Any]], *, user: str = "Administrator") -> Outcome:
	"""Run one prepared action on its own connection and commit (like another worker)."""
	return race([prepare], user=user)[0]


def in_connection(fn: Callable[[], Any], *, user: str = "Administrator") -> Outcome:
	"""Run ``fn`` on its own connection and commit (like another worker)."""
	return run_action(lambda: fn, user=user)


def booked(slot: datetime.datetime) -> list[Any]:
	frappe.db.rollback()  # fresh snapshot: see what the racers committed
	return frappe.get_all(
		"Appointment",
		filters={"scheduled_time": slot, "customer_name": ["like", f"{TAG} %"]},
		fields=["name", "status", "calendar_event"],
	)


def response_exc_type(body: Any) -> str | None:
	"""``exc_type`` of a failed Frappe JSON response (frappe/utils/response.py ``report_error``, API v1)."""
	return body.get("exc_type") if isinstance(body, dict) else None


def response_doc_name(body: Any) -> str:
	"""Name of the document a successful REST (``data``) or ``savedocs`` (``docs``) response returned."""
	assert isinstance(body, dict), body
	if isinstance(body.get("data"), dict):
		return str(body["data"]["name"])
	return str(body["docs"][0]["name"])


def is_capacity_lock_statement(info: object) -> bool:
	text = " ".join(str(info or "").lower().split())
	return all(fragment in text for fragment in CAPACITY_LOCK_SQL_FRAGMENTS)


def processlist_threads(connection_ids: set[int]) -> dict[int, dict[str, Any]]:
	"""This account's threads among ``connection_ids``, from ``SHOW FULL PROCESSLIST``.

	Without the PROCESS privilege MariaDB shows only threads of the caller's own account
	(https://mariadb.com/docs/server/reference/sql-statements/administrative-sql-statements/show/show-processlist);
	every connection of these tests (site connection, lock holder, both request workers) uses the site's DB
	user. Columns: Id, User, Host, db, Command, Time, State, Info, Progress."""
	frappe.db.rollback()
	rows = frappe.db.sql("SHOW FULL PROCESSLIST")
	frappe.db.rollback()
	return {
		int(row[0]): {"command": row[4], "time_s": row[5], "state": row[6], "info": row[7]}
		for row in rows
		if int(row[0]) in connection_ids
	}


def describe_thread(thread: dict[str, Any] | None) -> str:
	if thread is None:
		return "not visible"
	info = " ".join(str(thread["info"] or "").split())
	return (
		f"command={thread['command']} state={thread['state']!r} time_s={thread['time_s']} sql={info[:150]!r}"
	)


def wait_for_capacity_lock_statements(
	request_ids: set[int], holder_id: int, timeout: float = 30.0
) -> dict[int, Any]:
	"""Poll PROCESSLIST until BOTH request connections are executing the capacity-lock statement.

	Fails loudly (no fallback) when they never are, or when the account's threads are not visible."""
	deadline = time.monotonic() + timeout
	while True:
		threads = processlist_threads(request_ids | {holder_id})
		executing = {
			cid: t
			for cid, t in threads.items()
			if cid in request_ids
			and t["command"] in ("Query", "Execute")
			and is_capacity_lock_statement(t["info"])
		}
		if len(executing) == len(request_ids):
			return threads
		if time.monotonic() > deadline:
			raise AssertionError(
				"PROCESSLIST never showed both request connections executing the capacity-lock statement "
				f"(fragments {CAPACITY_LOCK_SQL_FRAGMENTS}); a user sees only its own account's threads, so an "
				f"empty/partial result means the evidence is unavailable. Last seen: "
				f"{ {cid: describe_thread(t) for cid, t in threads.items()} } (wanted {sorted(request_ids)})"
			)
		time.sleep(0.1)


def book03_appointments() -> list[str]:
	return frappe.get_all("Appointment", filters={"customer_name": ["like", f"{TAG} %"]}, pluck="name")


def email_queue_count() -> int:
	frappe.db.rollback()
	return frappe.db.count("Email Queue")


def purge_test_appointments(since: datetime.datetime) -> None:
	"""Remove every Appointment these tests created and everything native created alongside it
	(including the "Deleted" Comment and Deleted Document rows the deletions themselves write)."""
	frappe.db.rollback()
	frappe.set_user("Administrator")
	names = book03_appointments()
	events = sorted(
		set(frappe.get_all("Event", filters={"subject": ["like", f"Appointment with {TAG} %"]}, pluck="name"))
		| {
			e
			for e in frappe.get_all("Appointment", filters={"name": ["in", names]}, pluck="calendar_event")
			if e
		}
	)
	communications = frappe.get_all(
		"Communication",
		filters={"reference_doctype": "Event", "reference_name": ["in", events or [""]]},
		pluck="name",
	)
	notification_logs = frappe.get_all(
		"Notification Log",
		filters={"document_type": "Appointment", "document_name": ["in", names or [""]]},
		pluck="name",
	)
	todos = frappe.get_all(
		"ToDo",
		filters={"reference_type": "Appointment", "reference_name": ["in", names or [""]]},
		pluck="name",
	)
	for name in names:  # Appointment.on_trash deletes its Event
		frappe.delete_doc("Appointment", name, ignore_permissions=True, force=True, delete_permanently=True)
	for event in events:
		if frappe.db.exists("Event", event):
			frappe.delete_doc("Event", event, ignore_permissions=True, force=True, delete_permanently=True)
	for communication in communications:
		if frappe.db.exists("Communication", communication):
			frappe.delete_doc(
				"Communication", communication, ignore_permissions=True, force=True, delete_permanently=True
			)
	if notification_logs:
		frappe.db.delete("Notification Log", {"name": ["in", notification_logs]})
	# Assignment-e-mail failures logged since the test started (also for rolled-back bookings, whose
	# Error Log row survives the rollback while its Notification Log does not).
	frappe.db.delete(
		"Error Log",
		{
			"method": NOTIFICATION_EMAIL_FAILURE,
			"reference_doctype": "Notification Log",
			"creation": [">=", since],
		},
	)
	if names:
		frappe.db.delete("ToDo", {"reference_type": "Appointment", "reference_name": ["in", names]})
		# A raw delete leaves the ToDos' Version rows (written when their status changed) behind.
		frappe.db.delete("Version", {"ref_doctype": "ToDo", "docname": ["in", todos or [""]]})
		frappe.db.delete("DocShare", {"share_doctype": "Appointment", "share_name": ["in", names]})
	touched = names + events + communications
	if touched:
		frappe.db.delete(
			"Comment",
			{
				"reference_doctype": ["in", ["Appointment", "Event", "Communication"]],
				"reference_name": ["in", touched],
			},
		)
		# frappe.model.delete_doc.insert_feed: a "Deleted" Comment without reference_name
		subjects = (
			[f"Appointment {n}" for n in names]
			+ [f"Event {e}" for e in events]
			+ [f"Communication {c}" for c in communications]
		)
		frappe.db.delete("Comment", {"comment_type": "Deleted", "subject": ["in", subjects]})
		frappe.db.delete(
			"Version",
			{"ref_doctype": ["in", ["Appointment", "Event", "Communication"]], "docname": ["in", touched]},
		)
		frappe.db.delete(
			"Deleted Document",
			{
				"deleted_doctype": ["in", ["Appointment", "Event", "Communication"]],
				"deleted_name": ["in", touched],
			},
		)
	# Naming counters of ``format:APMT-{customer_name}-{####}`` (frappe/model/naming.py ``getseries``).
	frappe.db.sql("DELETE FROM `tabSeries` WHERE `name` LIKE %s", (f"APMT-{TAG} %",))
	frappe.db.commit()


class RaceDiagnostics:
	"""EXACT identities of the Error Log diagnostics the HTTP race queues (no predicates, no global flush).

	While ``capture()`` is active, ``frappe.deferred_insert.deferred_insert`` (frappe/deferred_insert.py:15-25,
	the one function every deferred Error Log of the in-process requests goes through) is wrapped. The wrapper
	is process-wide, but it acts ONLY when the calling thread is one of ``workers``' adopted request worker
	threads (the threads that run the race's two WSGI requests): such an ``Error Log`` payload gets a unique
	``reference_name`` (``book03-race-<uuid>``, a Data field) and its exact JSON string is recorded, then the
	original runs. Every other call (another thread, another doctype) is passed to the original unchanged: not
	stamped, not recorded. ``drop()`` removes ONLY the recorded ones: each recorded string from the Redis list
	(``LREM``, count 1) and each ``Error Log`` row carrying a recorded marker (by name).
	``frappe.deferred_insert.save_to_db`` is never called, so unrelated queued records are untouched.
	"""

	def __init__(self) -> None:
		self.records: list[dict[str, Any]] = []  # marker, raw (exact queued JSON), payload
		self.unexpected: list[str] = []
		self._guard = threading.Lock()
		self.workers = RaceWorkers()

	@contextlib.contextmanager
	def capture(self) -> Iterator[None]:
		original = deferred_insert_module.deferred_insert

		def capturing(doctype: str, records: Any) -> None:
			if doctype == "Error Log" and self.workers.is_current():
				if isinstance(records, dict):
					marker = f"{DIAGNOSTIC_MARKER}{uuid.uuid4().hex}"
					records["reference_name"] = marker
					with self._guard:
						self.records.append(
							{"marker": marker, "raw": json.dumps(records), "payload": dict(records)}
						)
				else:
					with self._guard:
						self.unexpected.append(type(records).__name__)
			original(doctype, records)

		with patch.object(deferred_insert_module, "deferred_insert", capturing):
			yield

	def payload_path(self, record: dict[str, Any]) -> str | None:
		try:
			return str(json.loads(record["payload"]["metadata"]).get("path"))
		except Exception:  # a payload without parseable metadata has no path
			return None

	def remaining(self) -> tuple[list[str], list[str]]:
		"""(recorded payloads still queued in Redis, names of persisted rows carrying a recorded marker)."""
		raws = {record["raw"] for record in self.records}
		markers = [record["marker"] for record in self.records]
		queued = [
			bytes(entry).decode()
			for entry in frappe.cache.lrange(ERROR_LOG_QUEUE, 0, -1)
			if bytes(entry).decode() in raws
		]
		frappe.db.rollback()
		persisted = (
			frappe.get_all("Error Log", filters={"reference_name": ["in", markers]}, pluck="name")
			if markers
			else []
		)
		return queued, persisted

	def drop(self) -> tuple[int, int]:
		"""Remove exactly the recorded diagnostics; return (queue entries removed, rows deleted).

		Does nothing while the module is poisoned (a live worker may still queue or commit one)."""
		if POISON.reason is not None:
			return 0, 0
		frappe.db.rollback()  # first statement: nothing uncommitted to lose
		queue_key = frappe.cache.make_key(ERROR_LOG_QUEUE)
		removed = sum(int(frappe.cache.lrem(queue_key, 1, record["raw"])) for record in self.records)
		_, names = self.remaining()
		if names:
			frappe.db.delete("Error Log", {"name": ["in", names]})
		frappe.db.commit()
		return removed, len(names)


def ensure_pool_sales_user() -> None:
	"""The third pool member (F-EVT): a plain Sales User, not booking-blind. Created once; idempotent."""
	if frappe.db.exists("User", POOL_SALES_USER):
		return
	frappe.get_doc(
		{
			"doctype": "User",
			"email": POOL_SALES_USER,
			"first_name": "Pool",
			"send_welcome_email": 0,
			"roles": [{"role": "Sales User"}],
		}
	).insert(ignore_permissions=True)
	frappe.db.commit()


def set_pool(users: tuple[str, ...] | list[str]) -> None:
	"""Configure the agent pool through the native settings controller (number_of_agents = len)."""
	frappe.db.rollback()
	settings = frappe.get_single(SETTINGS)
	settings.set("agent_list", [{"user": user} for user in users])
	settings.save(ignore_permissions=True)
	frappe.db.commit()
	frappe.clear_document_cache(SETTINGS, SETTINGS)


class BookingCapacityTestCase(FrappeTestCase):
	"""Committing base: restores the agent pool and purges test appointments after each test."""

	def setUp(self) -> None:
		POISON.require_clean()  # fail fast: an earlier race left a live thread on this site
		frappe.db.rollback()
		frappe.set_user("Administrator")
		ensure_pool_sales_user()
		self.started = now_datetime() - datetime.timedelta(seconds=1)
		self.original_pool = [row.user for row in frappe.get_single(SETTINGS).agent_list]
		self.email_queue_before = email_queue_count()
		self.residue = Residue()
		self.diagnostics = RaceDiagnostics()
		# Cleanup is skipped once a survivor has poisoned the module (POISON); a survivor the drain misses is a known gap.
		self.addCleanup(lambda: POISON.run_cleanup(self.residue.cleanup))
		self.addCleanup(lambda: POISON.run_cleanup(self._restore))

	def _restore(self) -> None:
		purge_test_appointments(self.started)
		self.diagnostics.drop()  # exact identities only; idempotent (the race test already dropped them)
		set_pool(self.original_pool)

	def tearDown(self) -> None:
		# No outbound message may be queued by any native path exercised here.
		self.assertEqual(email_queue_count(), self.email_queue_before, "Email Queue must stay unchanged")

	def assert_capacity_race(
		self, outcomes: list[Outcome], capacity: int, slot: datetime.datetime, isolation: str | None
	) -> tuple[int, int, int]:
		"""Shared race assertions; returns (successes, native capacity errors, snapshot conflicts)."""
		wins = [value for ok, value in outcomes if ok]
		errors = [value for ok, value in outcomes if not ok]
		capacity_errors = [e for e in errors if is_capacity_error(e)]
		conflicts = [e for e in errors if is_snapshot_conflict(e)]
		unexpected = [e for e in errors if not (is_capacity_error(e) or is_snapshot_conflict(e))]
		self.assertEqual(unexpected, [], f"only the native capacity error or a snapshot conflict: {errors}")
		rows = booked(slot)
		# The committed BOOK03 Appointment rows at the slot are exactly the winners, each Open with its own Event
		# (only these rows are asserted, not the losers' tabSeries counters or other side effects).
		self.assertLessEqual(len(wins), capacity)
		self.assertEqual(sorted(r.name for r in rows), sorted(wins))
		for row in rows:
			self.assertEqual(row.status, "Open")
			self.assertTrue(row.calendar_event and frappe.db.exists("Event", row.calendar_event))
		effective = isolation or global_snapshot_isolation()  # racers' session setting, else the server's
		if effective != "ON":
			# Snapshot isolation OFF (host stack): native serialization is exact.
			self.assertEqual(conflicts, [])
			self.assertEqual(len(wins), capacity)
			self.assertEqual(len(capacity_errors), len(outcomes) - capacity)
		else:
			self.assertGreaterEqual(len(wins), 1)
		return len(wins), len(capacity_errors), len(conflicts)

	def fill_sequentially(self, slot: datetime.datetime, capacity: int) -> None:
		"""After a race, sequential native inserts fill the slot to exactly ``capacity``, then refuse."""
		while len(booked(slot)) < capacity:
			ok, value = run_action(insert_action(slot, "fill"))
			self.assertTrue(ok, value)
		ok, value = run_action(insert_action(slot, "over"))
		self.assertFalse(ok)
		self.assertTrue(is_capacity_error(value), value)
		self.assertEqual(len(booked(slot)), capacity)


# ------------------------------------------------------------------------------------------- (a), (b)


class TestNativePooledCapacityRaces(BookingCapacityTestCase):
	def _run_races(self, capacity: int, extra: int) -> dict[str | None, list[tuple[int, int, int]]]:
		set_pool(POOL[:capacity])
		self.assertEqual(frappe.db.get_single_value(SETTINGS, "number_of_agents"), capacity)
		slots = future_slots()
		results: dict[str | None, list[tuple[int, int, int]]] = {}
		for isolation in isolation_settings():
			results[isolation] = []
			for round_no in range(ROUNDS):
				slot = next(slots)
				outcomes = race(
					[insert_action(slot, f"r{round_no}-{i}") for i in range(capacity + extra)],
					isolation=isolation,
				)
				results[isolation].append(self.assert_capacity_race(outcomes, capacity, slot, isolation))
				# Snapshot conflicts are transient: the slot still fills to exactly capacity.
				self.fill_sequentially(slot, capacity)
		print(f"\nBOOK-03 race capacity={capacity} racers={capacity + extra}: {summarize(results)}")
		return results

	def test_a_pool_of_n_with_n_plus_k_simultaneous_inserts_books_exactly_n(self) -> None:
		self._run_races(capacity=3, extra=3)

	def test_b_capacity_one_with_two_simultaneous_inserts_books_exactly_one(self) -> None:
		self._run_races(capacity=1, extra=1)

	def test_snapshot_isolation_on_turns_late_racers_into_retryable_conflicts(self) -> None:
		"""Racers whose read view predates the first winner's commit: with snapshot isolation OFF
		(host) the pool still books exactly N; with it ON (CI) the first racer wins and every later
		racer gets MariaDB 1020 (QueryDeadlockError, retryable) - no overbooking in the tested rounds."""
		capacity, extra, rounds = 3, 3, 10
		set_pool(POOL[:capacity])
		slots = future_slots()
		results: dict[str | None, list[tuple[int, int, int]]] = {}
		for isolation in isolation_settings():
			results[isolation] = []
			for round_no in range(rounds):
				slot = next(slots)
				outcomes = race(
					[
						insert_action(slot, f"s{round_no}-{i}", read_first=True)
						for i in range(capacity + extra)
					],
					isolation=isolation,
				)
				wins, capacity_errors, conflicts = self.assert_capacity_race(
					outcomes, capacity, slot, isolation
				)
				if isolation == "ON":
					self.assertEqual((wins, capacity_errors, conflicts), (1, 0, capacity + extra - 1))
				results[isolation].append((wins, capacity_errors, conflicts))
				self.fill_sequentially(slot, capacity)
		print(
			f"\nBOOK-03 read-first race capacity={capacity} racers={capacity + extra}: {summarize(results)}"
		)

	def test_half_open_overlap_window_and_independent_slots(self) -> None:
		"""Capacity 1: an overlapping start (slot + 15 min) is refused; the adjacent slot is free."""
		set_pool(POOL[:1])
		slot = next(future_slots())
		self.assertTrue(run_action(insert_action(slot, "base"))[0])
		ok, value = run_action(insert_action(slot + datetime.timedelta(minutes=15), "overlap"))
		self.assertFalse(ok)
		self.assertTrue(is_capacity_error(value), value)
		duration = cint(frappe.get_cached_doc(SETTINGS).appointment_duration)
		ok, value = run_action(insert_action(slot + datetime.timedelta(minutes=duration), "adjacent"))
		self.assertTrue(ok, value)


def summarize(results: dict[str | None, list[tuple[int, int, int]]]) -> str:
	parts = []
	for isolation, rounds in results.items():
		wins = sum(r[0] for r in rounds)
		capacity_errors = sum(r[1] for r in rounds)
		conflicts = sum(r[2] for r in rounds)
		parts.append(
			f"snapshot_isolation={isolation}: rounds={len(rounds)} successes={wins} "
			f"capacity_errors={capacity_errors} snapshot_conflicts={conflicts}"
		)
	return "; ".join(parts)


# ----------------------------------------------------------------------------------------------- (c)


class TestEmptyAgentPool(BookingCapacityTestCase):
	def test_c_empty_agent_list_means_unlimited_natively(self) -> None:
		"""Native result: no agents → number_of_agents = 0 → no capacity check (unlimited); there is
		no native setting that refuses instead. The AI methods must refuse themselves (B3)."""
		set_pool([])
		self.assertEqual(frappe.db.get_single_value(SETTINGS, "number_of_agents"), 0)
		slot = next(future_slots())
		racers = 4
		outcomes = race([insert_action(slot, f"empty-{i}") for i in range(racers)], isolation="OFF")
		wins = [value for ok, value in outcomes if ok]
		self.assertEqual(len(wins), racers, outcomes)  # every booking of the same slot succeeds
		self.assertEqual(len(booked(slot)), racers)
		# No agent to auto-assign: no ToDo is created.
		self.assertEqual(
			frappe.db.count("ToDo", {"reference_type": "Appointment", "reference_name": ["in", wins]}), 0
		)

	def test_c_capacity_read_under_native_lock_is_the_guard_primitive(self) -> None:
		"""The smallest safe custom check (later chunk) reads ``lock_booking_capacity()``: it returns
		0 for an empty pool, and a settings change cannot commit while a booking holds that lock."""
		from erpnext.crm.doctype.appointment.appointment import lock_booking_capacity

		set_pool([])
		self.assertEqual(in_connection(lock_booking_capacity), (True, 0))
		set_pool(POOL[:2])
		self.assertEqual(in_connection(lock_booking_capacity), (True, 2))

		site, sites_path = SITE(), frappe.local.sites_path
		holding, release = threading.Event(), threading.Event()
		holder_error: list[BaseException] = []

		def hold() -> None:
			try:
				frappe.init(site, sites_path=sites_path)
				frappe.connect()
				try:
					lock_booking_capacity()
					holding.set()
					release.wait(60)
				finally:
					frappe.db.rollback()
					frappe.destroy()
			except BaseException as exc:
				holder_error.append(exc)
				holding.set()

		thread = threading.Thread(target=hold, context=contextvars.Context())
		thread.start()
		try:
			self.assertTrue(holding.wait(60))
			self.assertEqual(holder_error, [])

			def empty_pool_with_short_wait() -> None:
				frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 2")
				settings = frappe.get_single(SETTINGS)
				settings.set("agent_list", [])
				settings.save(ignore_permissions=True)

			ok, value = in_connection(empty_pool_with_short_wait)
			self.assertFalse(ok)
			self.assertIsInstance(value, frappe.QueryTimeoutError)
		finally:
			release.set()
			thread.join(60)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_single_value(SETTINGS, "number_of_agents"), 2)


# ----------------------------------------------------------------------------------------------- (d)


class TestNativeEntryPointRace(BookingCapacityTestCase):
	def _race_while_lock_held(
		self, native_lock: Callable[[], int], staff: Any, slot: datetime.datetime, label: str
	) -> dict[str, Any]:
		"""One round: a third connection holds the native capacity lock; a REST insert and a Desk ``savedocs``
		for the same slot are started; PROCESSLIST must show both executing the capacity-lock statement while
		the holder still owns the row; then the holder releases and both requests are drained.

		The holder's lock is always released. The patches are undone only after the ACTUAL request worker
		threads (the ones ``support.http`` starts, tracked through ``on_worker``), their callers and the holder
		have all finished (bounded drain, also when an assertion failed in between). A survivor fails the test
		with the original failure chained, leaves the patches in place, skips the four site-changing cleanups and poisons the
		module (``patches_until_drained``)."""
		from erpnext.crm.doctype.appointment import appointment as appointment_module

		site, sites_path = SITE(), frappe.local.sites_path
		requests = (
			("POST", "/api/resource/Appointment", {"json_body": appointment(slot, f"rest-{label}")}),
			(
				"POST",
				"/api/method/frappe.desk.form.save.savedocs",
				{
					"data": {
						"doc": json.dumps(
							{
								**appointment(slot, f"desk-{label}"),
								"__islocal": 1,
								"name": "new-appointment-1",
							}
						),
						"action": "Save",
					}
				},
			),
		)
		holding, release = threading.Event(), threading.Event()
		holder_state: dict[str, Any] = {"connection": None, "error": None, "signalled": None}

		def hold() -> None:
			try:
				frappe.init(site, sites_path=sites_path)
				frappe.connect()
				try:
					holder_state["connection"] = int(frappe.db.sql("SELECT CONNECTION_ID()")[0][0])
					native_lock()
					holding.set()
					# False = timed out: the lock was dropped on its own, before the coordinator released it.
					holder_state["signalled"] = release.wait(HOLD_TIMEOUT)
				finally:
					frappe.db.rollback()
					frappe.destroy()
			except BaseException as exc:
				holder_state["error"] = exc
				holding.set()

		# The first lock call of each request, recorded before it blocks and after it returns.
		probes: dict[int, dict[str, Any]] = {}
		probe_guard = threading.Lock()

		def probing_lock() -> int:
			request = getattr(frappe.local, "request", None)
			ident = threading.get_ident()
			if request is None or ident in probes:
				return native_lock()
			probe: dict[str, Any] = {
				"path": request.path,
				"connection": int(frappe.db.sql("SELECT CONNECTION_ID()")[0][0]),
				"entered": time.monotonic(),
			}
			with probe_guard:
				probes[ident] = probe
			try:
				return native_lock()
			finally:
				probe["returned"] = time.monotonic()

		def call(box: dict[str, Any], method: str, path: str, kw: Any) -> None:
			try:
				box["response"] = http(
					method, path, headers=staff.auth, on_worker=self.diagnostics.workers.adopt, **kw
				)
			except BaseException as exc:
				box["error"] = exc

		holder = threading.Thread(target=hold, context=contextvars.Context())
		self.diagnostics.workers.watch(holder)
		holder.start()
		boxes: list[dict[str, Any]] = []
		first_seen: dict[int, Any] = {}
		again_seen: dict[int, Any] = {}
		released_at = 0.0
		first_diagnostic = len(self.diagnostics.records)
		try:
			with patches_until_drained(
				self.diagnostics.workers,
				[
					self.diagnostics.capture(),
					patch.object(appointment_module, "lock_booking_capacity", probing_lock),
				],
			):
				try:
					self.assertTrue(holding.wait(60), "the lock holder never took the capacity lock")
					self.assertIsNone(holder_state["error"], holder_state)
					for method, path, kwargs in requests:
						box: dict[str, Any] = {"path": path}
						thread = threading.Thread(target=call, args=(box, method, path, kwargs))
						self.diagnostics.workers.watch(thread)  # the caller; its WSGI worker is adopted by http()
						thread.start()
						boxes.append(box)
					# 1. both requests reached the booking controller's lock call
					deadline = time.monotonic() + 60
					while len(probes) < 2 and time.monotonic() < deadline:
						time.sleep(0.05)
					self.assertEqual(len(probes), 2, f"both requests must reach the capacity lock: {probes}")
					holder_id = holder_state["connection"]
					request_ids = {int(p["connection"]) for p in probes.values()}
					self.assertEqual(
						len(request_ids | {holder_id}), 3, f"three own connections needed: {probes}"
					)
					# 2. DB-side evidence while the holder still owns the row: both connections are EXECUTING
					#    the capacity-lock statement, and still are after a dwell (a one-row lookup that could
					#    run would have finished); the holder itself is idle in its open transaction.
					first_seen = wait_for_capacity_lock_statements(request_ids, holder_id)
					time.sleep(0.5)
					again_seen = wait_for_capacity_lock_statements(request_ids, holder_id, timeout=1.0)
					self.assertTrue(holder.is_alive() and holder_state["signalled"] is None, holder_state)
					self.assertEqual(
						{cid: t["command"] for cid, t in again_seen.items() if cid == holder_id},
						{holder_id: "Sleep"},
						f"the holder must be idle in its open transaction: {again_seen}",
					)
					for box in boxes:
						self.assertNotIn("response", box, "no request may answer while the lock is held")
						self.assertNotIn("error", box)
					released_at = time.monotonic()
					release.set()
				finally:
					release.set()  # the bounded drain (patches_until_drained) follows when this block is left
		finally:
			release.set()
		self.assertIsNone(holder_state["error"], holder_state)
		self.assertTrue(
			holder_state["signalled"] is True,
			f"the holder must still own the lock until the coordinator's release: {holder_state}",
		)
		for box in boxes:
			self.assertNotIn("error", box)
			self.assertIn("response", box)
		holder_id = holder_state["connection"]
		self.assertEqual(
			sorted(p["path"] for p in probes.values()),
			["/api/method/frappe.desk.form.save.savedocs", "/api/resource/Appointment"],
		)
		for probe in probes.values():
			self.assertLess(probe["entered"], released_at, probe)  # entered before the release ...
			self.assertGreaterEqual(probe["returned"], released_at, probe)  # ... returned only after it
		observed = (
			"; ".join(
				f"{probe['path']} conn={probe['connection']} [{describe_thread(first_seen.get(probe['connection']))}]"
				f" then [{describe_thread(again_seen.get(probe['connection']))}]"
				for probe in sorted(probes.values(), key=lambda p: p["path"])
			)
			+ f"; holder conn={holder_id} [{describe_thread(again_seen.get(holder_id))}]"
		)
		return {
			"boxes": boxes,
			"observed": observed,
			"diagnostics": self.diagnostics.records[first_diagnostic:],
		}

	def test_d_rest_vs_savedocs_parked_on_capacity_lock_commit_one_winner(self) -> None:
		"""Two native entry points (REST ``POST /api/resource/Appointment`` and Desk
		``frappe.desk.form.save.savedocs``) race for a capacity-1 slot while a third connection holds the
		native capacity lock row.

		Proven per round: (1) both requests reached the booking controller's lock call (recorded by a test-only
		wrapper: path, ``CONNECTION_ID()``, entry before the holder released, return only after); (2) DB-side
		evidence taken while the holder still owned the row: ``SHOW FULL PROCESSLIST`` showed BOTH request
		connections executing the capacity-lock statement (``SELECT ... tabSingles ... FOR UPDATE`` on
		``Appointment Booking Settings.number_of_agents``) and still executing it after a 0.5 s dwell, the holder
		idle in its open transaction, no request answered; the test fails loudly if PROCESSLIST does not show
		this. Not observed directly: a lock-wait view (``INNODB_TRX`` needs PROCESS) - "waiting on the row lock"
		is inferred from a lookup of one row still running while another transaction holds it; (3) exactly one
		HTTP 200 and one loser: the native capacity refusal (417) or, only when the global
		``innodb_snapshot_isolation`` is ``ON``, a 500 ``QueryDeadlockError`` whose recorded diagnostic shows
		MariaDB error 1020 (not 1213); under ``OFF`` only the 417 passes and any other value fails; (4) the one
		persisted row is the winner's response name; (5) the slot then fills to exactly its capacity. The Error
		Log diagnostics are removed by exact identity and none remains queued or persisted."""
		from erpnext.crm.doctype.appointment import appointment as appointment_module

		native_lock = appointment_module.lock_booking_capacity
		set_pool(POOL[:1])
		staff = self.residue.user("book03-staff", ["Sales User"])
		slots = future_slots()
		isolation = global_snapshot_isolation()
		self.assertIn(isolation, ("ON", "OFF"), "global innodb_snapshot_isolation must be ON or OFF")
		outcomes_seen: Counter[str] = Counter()
		observations: list[str] = []
		tables_seen: Counter[str] = Counter()
		try:
			for round_no in range(HTTP_ROUNDS):
				slot = next(slots)
				result = self._race_while_lock_held(native_lock, staff, slot, str(round_no))
				boxes = result["boxes"]
				observations.append(f"round {round_no}: {result['observed']}")

				# Exactly one HTTP 200 (the winner); the loser is a recognised outcome.
				winners = [b for b in boxes if b["response"].status == 200]
				losers = [b for b in boxes if b["response"].status != 200]
				summary = [(b["response"].status, response_exc_type(b["response"].body)) for b in boxes]
				self.assertEqual((len(winners), len(losers)), (1, 1), summary)
				(loser,) = losers
				status, body = loser["response"].status, json.dumps(loser["response"].body)
				exc_type = response_exc_type(loser["response"].body)
				if status == 417 and CAPACITY_ERROR in body:
					outcomes_seen["417:capacity"] += 1
				elif status == 500 and exc_type == "QueryDeadlockError":
					self.assertEqual(
						isolation, "ON", f"a 500 is possible only under isolation ON: {body[:300]}"
					)
					# MariaDB maps BOTH 1020 and 1213 to QueryDeadlockError
					# (frappe/database/mariadb/database.py:27-29): verify the code from the diagnostic recorded
					# for the loser's request (its title is str(exception)).
					diagnostics = [
						d for d in result["diagnostics"] if self.diagnostics.payload_path(d) == loser["path"]
					]
					self.assertEqual(len(diagnostics), 1, f"one diagnostic expected: {result['diagnostics']}")
					payload = diagnostics[0]["payload"]
					self.assertRegex(str(payload["method"]), r"^\W*1020\b", payload["method"])
					self.assertIn("QueryDeadlockError", str(payload["error"]))
					table = re.search(r"table '([^']+)'", str(payload["method"]))
					tables_seen[table.group(1) if table else "unparsed"] += 1
					outcomes_seen["500:QueryDeadlockError(1020)"] += 1
				else:
					self.fail(f"unrecognised loser outcome: {status} {exc_type} {body[:500]}")
				outcomes_seen["200"] += 1

				# The single persisted row is the winner's.
				winner_name = response_doc_name(winners[0]["response"].body)
				rows = booked(slot)
				self.assertEqual([r.name for r in rows], [winner_name], summary)
				self.assertEqual(rows[0].status, "Open")
				self.fill_sequentially(slot, 1)
		finally:
			removed, deleted = self.diagnostics.drop()
		queued, persisted = self.diagnostics.remaining()
		self.assertEqual(
			(queued, persisted), ([], []), "recorded diagnostics must be gone (exact identities)"
		)
		self.assertEqual(self.diagnostics.unexpected, [])
		print(
			f"\nBOOK-03 REST-vs-savedocs race (global snapshot_isolation={isolation}): rounds={HTTP_ROUNDS} "
			f"statuses={dict(outcomes_seen)} 1020_table_in_diagnostic={dict(tables_seen)}\n"
			"PROCESSLIST evidence (both request connections executing the capacity-lock statement while the "
			"holder owned the row; then again after 0.5 s):\n" + "\n".join(observations) + "\n"
			f"diagnostics captured={len(self.diagnostics.records)} removed_from_queue={removed} "
			f"rows_deleted={deleted} remaining_queued={len(queued)} remaining_persisted={len(persisted)}"
		)

	def test_d_portal_create_appointment_is_disabled_on_the_pilot_site(self) -> None:
		"""The Guest portal method refuses with the pinned disabled-booking redirect while
		``enable_appointment_portal`` is 0 (seeded).

		erpnext/www/book_appointment/index.py:23-31 (``handle_appointment_booking_disabled``, called first
		by ``create_appointment`` at :117): ``frappe.redirect_to_message`` stores the page
		"Appointment Scheduling Disabled" under ``message_id:<id>`` for 60 s and sets the response to a
		redirect to ``/message?id=<id>`` (frappe/__init__.py:1320-1348), then ``raise frappe.Redirect``
		(default status 301, frappe/exceptions.py:77-79). For an ``/api/`` request, ``handle_exception``
		answers via ``report_error(301)`` (frappe/app.py:361-370, frappe/utils/response.py:39-65), whose
		``build_response`` honours the redirect response type and keeps the 301."""
		self.assertEqual(frappe.db.get_single_value(SETTINGS, "enable_appointment_portal"), 0)
		slot = next(future_slots())
		response = http(
			"POST",
			"/api/method/erpnext.www.book_appointment.index.create_appointment",
			data={
				"date": slot.date().isoformat(),
				"time": slot.time().isoformat(),
				"tz": "UTC",
				"contact": json.dumps({"name": f"{TAG} portal", "email": "alex.rivera@example.test"}),
			},
		)
		self.assertEqual(response.status, 301, response.body)
		location = {k.lower(): v for k, v in response.headers.items()}.get("location", "")
		match = re.fullmatch(r"(?:https?://[^/]+)?/message\?id=(\w{8})", location)
		self.assertIsNotNone(match, location)
		assert match is not None
		message = frappe.cache.get_value(f"message_id:{match.group(1)}")
		self.assertIsNotNone(message, "the redirect target message must be cached for 60 s")
		self.assertEqual(message["context"]["title"], "Appointment Scheduling Disabled")
		self.assertEqual(
			message["context"]["message"], "Appointment Scheduling has been disabled for this site"
		)
		self.assertEqual(booked(slot), [])
		self.assertEqual(frappe.db.count("Appointment", {"customer_name": f"{TAG} portal"}), 0)


# ----------------------------------------------------------------------------------------------- (e)


class TestStaffEditing(BookingCapacityTestCase):
	def test_e_staff_moving_an_appointment_into_a_full_slot_is_refused(self) -> None:
		set_pool(POOL[:1])
		staff = self.residue.user("book03-editor", ["Sales User"], keys=False)
		slots = future_slots()
		full, free = next(slots), next(slots)
		ok, first = run_action(insert_action(full, "holder"), user=staff.user)
		self.assertTrue(ok, first)
		ok, second = run_action(insert_action(free, "mover"), user=staff.user)
		self.assertTrue(ok, second)
		frappe.db.rollback()
		event = frappe.db.get_value("Appointment", second, "calendar_event")
		self.assertTrue(event)

		ok, value = run_action(move_action(second, full), user=staff.user)
		self.assertFalse(ok)
		self.assertTrue(is_capacity_error(value), value)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Appointment", second, "scheduled_time"), free)
		self.assertEqual(frappe.db.get_value("Event", event, "starts_on"), free)

		# Reopening a Closed appointment into a slot that filled meanwhile is refused too.
		def close() -> None:
			doc = frappe.get_doc("Appointment", first)
			doc.status = "Closed"
			doc.save()

		self.assertTrue(in_connection(close, user=staff.user)[0])
		ok, third = run_action(insert_action(full, "taker"), user=staff.user)
		self.assertTrue(ok, third)

		def reopen() -> None:
			doc = frappe.get_doc("Appointment", first)
			doc.status = "Open"
			doc.save()

		ok, value = in_connection(reopen, user=staff.user)
		self.assertFalse(ok)
		self.assertTrue(is_capacity_error(value), value)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Appointment", first, "status"), "Closed")

		# A successful native reschedule moves the Event with it (sync_calendar_event).
		later = next(slots)
		self.assertTrue(run_action(move_action(second, later), user=staff.user)[0])
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Event", event, "starts_on"), later)

	def test_e_concurrent_staff_move_vs_new_booking_books_exactly_one(self) -> None:
		set_pool(POOL[:1])
		staff = self.residue.user("book03-racer", ["Sales User"], keys=False)
		slots = future_slots()
		tally: dict[str | None, list[int]] = {}
		for isolation in isolation_settings():
			tally[isolation] = [0, 0]
			for round_no in range(EDIT_ROUNDS):
				target, origin = next(slots), next(slots)
				ok, name = run_action(insert_action(origin, f"m{round_no}"), user=staff.user)
				self.assertTrue(ok, name)
				outcomes = race(
					[move_action(name, target), insert_action(target, f"n{round_no}")],
					isolation=isolation,
					user=staff.user,
				)
				self.assert_capacity_race(outcomes, 1, target, isolation)
				moved, inserted = outcomes[0][0], outcomes[1][0]
				tally[isolation][0] += int(moved)
				tally[isolation][1] += int(inserted)
				frappe.db.rollback()
				expected = target if moved else origin
				self.assertEqual(frappe.db.get_value("Appointment", name, "scheduled_time"), expected)
				event = frappe.db.get_value("Appointment", name, "calendar_event")
				self.assertEqual(frappe.db.get_value("Event", event, "starts_on"), expected)
		print(f"\nBOOK-03 staff move vs insert (winner move/insert per isolation): {tally}")


# ----------------------------------------------------------------------------------------------- (f)


class TestCloseFreesCapacity(BookingCapacityTestCase):
	def test_f_close_frees_capacity_and_deletes_nothing(self) -> None:
		set_pool(POOL[:1])
		slot = next(future_slots())
		ok, name = run_action(insert_action(slot, "closer"))
		self.assertTrue(ok, name)
		frappe.db.rollback()
		event = frappe.db.get_value("Appointment", name, "calendar_event")
		todos = frappe.get_all("ToDo", filters={"reference_type": "Appointment", "reference_name": name})
		self.assertEqual(len(todos), 1)

		ok, value = run_action(insert_action(slot, "blocked"))
		self.assertFalse(ok)
		self.assertTrue(is_capacity_error(value), value)

		def counts() -> dict[str, int]:
			frappe.db.rollback()
			return {
				"Appointment": frappe.db.count("Appointment"),
				"Event": frappe.db.count("Event"),
				"ToDo": frappe.db.count("ToDo"),
				"Deleted Document": frappe.db.count("Deleted Document"),
			}

		before = counts()

		def close() -> None:
			doc = frappe.get_doc("Appointment", name)
			doc.status = "Closed"  # native cancel: Appointment.status is only Open/Unverified/Closed
			doc.save()

		self.assertTrue(in_connection(close)[0])
		self.assertEqual(counts(), before)  # no counted row deleted or created
		self.assertEqual(frappe.db.get_value("Appointment", name, "status"), "Closed")
		self.assertEqual(frappe.db.get_value("Event", event, "status"), "Closed")
		self.assertEqual(
			frappe.get_all(
				"ToDo", filters={"reference_type": "Appointment", "reference_name": name}, pluck="status"
			),
			["Closed"],
		)
		ok, value = run_action(insert_action(slot, "after-close"))
		self.assertTrue(ok, value)
		self.assertEqual(len([r for r in booked(slot) if r.status == "Open"]), 1)


# ----------------------------------------------------------------------------------------------- (g)


class TestAppointmentEventInterop(BookingCapacityTestCase):
	def test_g_event_is_created_in_the_same_transaction_and_no_email_is_queued(self) -> None:
		set_pool(POOL[:1])
		staff = self.residue.user("book03-rest", ["Sales User"])
		slot = next(future_slots())
		response = http(
			"POST", "/api/resource/Appointment", headers=staff.auth, json_body=appointment(slot, "event")
		)
		self.assertEqual(response.status, 200, response.body)
		name = response.body["data"]["name"]
		frappe.db.rollback()
		doc = frappe.get_doc("Appointment", name)
		self.assertTrue(doc.calendar_event)
		event = frappe.get_doc("Event", doc.calendar_event)
		self.assertEqual(event.starts_on, slot)
		self.assertIsNone(event.ends_on)  # native Event carries no end time
		self.assertEqual((event.status, event.event_type, event.send_reminder), ("Open", "Public", 0))
		self.assertEqual(
			[(p.reference_doctype, p.reference_docname) for p in event.event_participants],
			[("Customer", PARTY)],
		)
		self.assertEqual(event.subject, f"Appointment with {TAG} event")
		# Native auto-assignment to the pooled agent (ToDo + "Assigned" comment + Notification Log).
		self.assertEqual(
			frappe.get_all(
				"ToDo",
				filters={"reference_type": "Appointment", "reference_name": name},
				pluck="allocated_to",
			),
			[POOL[0]],
		)
		# No Lead is created when the caller sets the party.
		self.assertEqual(frappe.db.count("Lead", {"lead_name": f"{TAG} event"}), 0)
		self.assertEqual(email_queue_count(), self.email_queue_before)

	def test_g_event_failure_rolls_back_the_appointment(self) -> None:
		"""E2E-09 (native part): the Event insert runs in the Appointment's ``after_insert`` inside the
		request transaction, so an Event failure leaves neither an Appointment nor an Event."""
		set_pool(POOL[:1])
		staff = self.residue.user("book03-fail", ["Sales User"])
		slots = future_slots()
		slot = next(slots)
		events_before = frappe.db.count("Event")
		others_before = {
			doctype: frappe.db.count(doctype)
			for doctype in ("ToDo", "Notification Log", "Comment", "Communication")
		}
		other_errors = {"method": ["!=", NOTIFICATION_EMAIL_FAILURE]}
		errors_before = frappe.db.count("Error Log", other_errors)

		def failing_validate(self: Event) -> None:
			frappe.throw("BOOK03 injected Event failure")

		with patch.object(Event, "validate", failing_validate):
			response = http(
				"POST", "/api/resource/Appointment", headers=staff.auth, json_body=appointment(slot, "fail")
			)
		self.assertNotEqual(response.status, 200, response.body)
		self.assertIn("BOOK03 injected Event failure", json.dumps(response.body))
		self.assertEqual(booked(slot), [])
		self.assertEqual(frappe.db.count("Event"), events_before)
		for doctype, count in others_before.items():
			self.assertEqual(frappe.db.count(doctype), count, doctype)  # no row of the counted DocTypes survives
		self.assertEqual(frappe.db.count("Error Log", other_errors), errors_before)
		# Only the in-test synchronous assignment-e-mail failure row survives the rollback (its
		# Notification Log is gone); in production that notification is enqueued after commit.
		for row in frappe.get_all(
			"Error Log",
			filters={"method": NOTIFICATION_EMAIL_FAILURE, "creation": [">=", self.started]},
			fields=["reference_doctype", "reference_name"],
		):
			self.assertEqual(row.reference_doctype, "Notification Log")

		# Reschedule: an Event save failure in sync_calendar_event rolls the move back.
		ok, name = run_action(insert_action(slot, "resched"))
		self.assertTrue(ok, name)
		target = next(slots)
		with patch.object(Event, "validate", failing_validate):
			ok, value = run_action(move_action(name, target))
		self.assertFalse(ok)
		self.assertIn("BOOK03 injected Event failure", str(value))
		frappe.db.rollback()
		event = frappe.db.get_value("Appointment", name, "calendar_event")
		self.assertEqual(frappe.db.get_value("Appointment", name, "scheduled_time"), slot)
		self.assertEqual(frappe.db.get_value("Event", event, "starts_on"), slot)
		self.assertEqual(booked(target), [])


# ------------------------------------------------------------------------------------------- seeding


class TestBookingSeed(BookingCapacityTestCase):
	def _seed_record(self) -> dict[str, Any]:
		path = seeding.SEED_DIR / "03_appointment_booking_settings.json"
		(record,) = json.loads(path.read_text(encoding="utf-8"))
		return record

	def test_seed_refills_only_an_empty_pool_and_is_idempotent(self) -> None:
		record = self._seed_record()
		seeded = [row["user"] for row in record["agent_list"]]

		set_pool(POOL[1:2])  # an operator-configured pool is not overwritten by this call (asserted below)
		seeding._insert_if_missing(record)
		frappe.db.commit()
		frappe.clear_document_cache(SETTINGS, SETTINGS)
		self.assertEqual([r.user for r in frappe.get_single(SETTINGS).agent_list], list(POOL[1:2]))

		set_pool([])  # an empty pool is refilled from the synthetic seed ...
		for _ in range(2):  # ... and seeding twice changes nothing more
			seeding._insert_if_missing(record)
			frappe.db.commit()
			frappe.clear_document_cache(SETTINGS, SETTINGS)
			settings = frappe.get_single(SETTINGS)
			self.assertEqual([r.user for r in settings.agent_list], seeded)
			self.assertEqual(settings.number_of_agents, len(seeded))
		self.assertEqual(seeded, [POOL[0]])


# ------------------------------------------------------------------- thread hygiene and capture scope


class TestRaceThreadHygiene(unittest.TestCase):
	"""Hermetic proofs (no site, no database, no Redis) of the survivor behaviour for threads that are
	registered and started before the drain (patches kept, cleanup skipped, poison, a ``race()`` survivor,
	``HttpTimeout``) and of diagnostic capture being limited to the race's own request workers. They do
	not exercise the drain's snapshot gaps (a worker adopted late, a registered but unstarted thread)."""

	def _blocked_worker(self) -> tuple[threading.Thread, threading.Event]:
		release = threading.Event()
		worker = threading.Thread(target=release.wait, args=(60,), name="synthetic-wsgi-worker")
		self.addCleanup(worker.join, 10)  # LIFO: runs after ``release.set`` below, so the process ends cleanly
		self.addCleanup(release.set)
		return worker, release

	@staticmethod
	def _patch_probe(events: list[str]) -> Any:
		"""A generator-based context manager like ``capture()``: collecting it unexited would run ``exit``."""

		@contextlib.contextmanager
		def probe() -> Iterator[None]:
			events.append("enter")
			try:
				yield
			finally:
				events.append("exit")

		return probe()

	def test_survivor_keeps_patches_skips_cleanup_and_poisons(self) -> None:
		worker, release = self._blocked_worker()
		workers, poison, events = RaceWorkers(), SitePoison(), []
		workers.adopt(worker)
		worker.start()
		with self.assertRaises(WorkerSurvivedError) as caught:
			with patches_until_drained(workers, [self._patch_probe(events)], poison=poison, timeout=0.2):
				events.append("body")
		gc.collect()
		self.assertEqual(events, ["enter", "body"], "the patch must not be restored while the worker lives")
		self.assertTrue(worker.is_alive())
		self.assertIn("synthetic-wsgi-worker", str(caught.exception))
		self.assertEqual(poison.reason, str(caught.exception))
		ran: list[int] = []
		self.assertFalse(poison.run_cleanup(lambda: ran.append(1)))
		self.assertEqual(ran, [], "no cleanup may run while the worker lives")
		with self.assertRaisesRegex(AssertionError, "module poisoned"):
			poison.require_clean()
		release.set()  # let the synthetic worker end so the test process finishes cleanly
		worker.join(10)
		self.assertFalse(worker.is_alive())

	def test_survivor_failure_chains_the_original_failure(self) -> None:
		worker, _ = self._blocked_worker()
		workers, poison = RaceWorkers(), SitePoison()
		workers.adopt(worker)
		worker.start()
		original = ValueError("the race's own assertion failed")
		with self.assertRaises(WorkerSurvivedError) as caught:
			with patches_until_drained(workers, [], poison=poison, timeout=0.2):
				raise original
		self.assertIs(caught.exception.__cause__, original)
		self.assertIn("the race's own assertion failed", str(caught.exception))

	def test_drained_workers_restore_patches_and_the_original_failure_propagates(self) -> None:
		worker = threading.Thread(target=lambda: None)
		workers, poison, events = RaceWorkers(), SitePoison(), []
		workers.adopt(worker)
		worker.start()
		original = ValueError("kept as is")
		with self.assertRaises(ValueError) as caught:
			with patches_until_drained(workers, [self._patch_probe(events)], poison=poison, timeout=5):
				raise original
		self.assertIs(caught.exception, original)
		self.assertEqual(events, ["enter", "exit"])
		self.assertIsNone(poison.reason)
		poison.require_clean()
		self.assertTrue(poison.run_cleanup(lambda: None))

	def test_http_timeout_is_a_named_error_and_the_worker_is_tracked(self) -> None:
		release = threading.Event()
		self.addCleanup(release.set)

		class BlockedClient:
			def open(self, *args: Any, **kwargs: Any) -> Any:
				release.wait(60)
				raise RuntimeError("released")

		workers = RaceWorkers()
		with (
			patch.object(support, "HTTP_TIMEOUT", 0.2),
			patch.object(support, "SITE", lambda: "synthetic.test"),
			patch.object(support, "get_test_client", lambda use_cookies=False: BlockedClient()),
		):
			with self.assertRaises(HttpTimeout):
				support.http("GET", "/synthetic", on_worker=workers.adopt)
		(worker,) = workers.threads()
		self.assertTrue(worker.is_alive(), "the real worker outlives the timed-out call")
		release.set()
		worker.join(10)
		self.assertFalse(worker.is_alive())

	def test_capture_stamps_only_the_race_workers_payloads(self) -> None:
		delivered: list[tuple[str, Any]] = []
		diagnostics = RaceDiagnostics()
		foreign = {"method": "unrelated", "error": "boom", "reference_name": "keep-me"}
		foreign_before = copy.deepcopy(foreign)
		foreign_list = ["not-a-dict"]
		other_doctype = {"method": "x"}
		mine = {"method": "race", "error": "boom"}

		def enqueue(doctype: str, payload: Any) -> None:
			deferred_insert_module.deferred_insert(doctype, payload)  # the module attribute, as Frappe's callers use it

		with patch.object(deferred_insert_module, "deferred_insert", lambda d, r: delivered.append((d, r))):
			with diagnostics.capture():
				race_worker = threading.Thread(target=enqueue, args=("Error Log", mine))
				diagnostics.workers.adopt(race_worker)
				unrelated = threading.Thread(target=enqueue, args=("Error Log", foreign))
				unrelated_list = threading.Thread(target=enqueue, args=("Error Log", foreign_list))
				for thread in (race_worker, unrelated, unrelated_list):
					thread.start()
					thread.join(10)
				enqueue("Error Log", dict(foreign))  # the calling (test) thread is not a race worker either
				enqueue("Email Queue", other_doctype)
		self.assertEqual(len(delivered), 5, "every payload still reaches the original function")
		self.assertEqual(foreign, foreign_before, "an unrelated payload is not stamped")
		self.assertEqual(foreign_list, ["not-a-dict"])
		self.assertEqual(other_doctype, {"method": "x"})
		self.assertEqual(len(diagnostics.records), 1, "only the race worker's payload is recorded")
		(record,) = diagnostics.records
		self.assertTrue(record["marker"].startswith(DIAGNOSTIC_MARKER))
		self.assertEqual(mine["reference_name"], record["marker"])
		removal_set = {entry["raw"] for entry in diagnostics.records}  # what ``drop()`` removes from the queue
		self.assertEqual(removal_set, {json.dumps(mine)})
		self.assertNotIn(json.dumps(foreign_before), removal_set)
		self.assertEqual(diagnostics.unexpected, [], "an unrelated non-dict payload is not even counted")

	def test_race_helper_fails_on_a_surviving_racer_and_poisons(self) -> None:
		release, started = threading.Event(), threading.Event()
		racers: list[threading.Thread] = []
		poison = SitePoison()
		self.addCleanup(release.set)

		def prepare() -> Callable[[], Any]:
			def act() -> None:
				racers.append(threading.current_thread())
				started.set()
				release.wait(60)

			return act

		with patch.dict(globals(), {"POISON": poison, "RACE_JOIN": 0.3, "SITE": lambda: "synthetic.test"}):
			with (
				patch.object(frappe, "init"),
				patch.object(frappe, "connect"),
				patch.object(frappe, "set_user"),
				patch.object(frappe, "destroy"),
				patch.object(frappe, "db", MagicMock()),
				patch.object(frappe, "local", MagicMock()),
			):
				with self.assertRaises(WorkerSurvivedError):
					race([prepare])
				self.assertTrue(started.is_set())
				self.assertTrue(racers[0].is_alive(), "the racer outlives race(): it cannot be killed")
				self.assertIn("race() racers", poison.reason or "")
				release.set()
				racers[0].join(10)
				self.assertFalse(racers[0].is_alive())
