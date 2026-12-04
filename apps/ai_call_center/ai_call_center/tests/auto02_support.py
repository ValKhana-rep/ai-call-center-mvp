"""Shared helpers for the committing AUTO-02 tests (not a test module: no ``test_`` prefix).

* :class:`Receiver` is a REAL HTTP server on 127.0.0.1 in a thread of the test process (the fake
  automation endpoint); the sender under test is the production ``requests`` POST, never a mock.
* :class:`Clock` drives ``delivery._now`` so retry delays are proven without sleeping.
* :func:`sync_enqueue` runs Frappe's real ``enqueue(..., enqueue_after_commit=True)`` with
  ``is_async=False`` (RQ's synchronous queue, allowed under ``frappe.in_test``), so the job runs
  in-process when - and only when - the transaction commits.
* :class:`Auto02Residue` removes every ticket, delivery row, audit row and setting a test wrote.
* :class:`RaceErrorLogs` removes, by EXACT identity, the Error Log diagnostics of the 5xx answers that a
  test's own request threads provoke on purpose (the loser of a concurrent-write race).
Expected identities are computed here from the docs/12 §4.1 formulas, never from production code.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import hmac
import json
import socket
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import patch

import frappe
from frappe import deferred_insert as deferred_insert_module
from frappe.core.doctype.user.user import generate_keys
from frappe.deferred_insert import save_to_db
from frappe.tests.utils import FrappeTestCase
from frappe.utils import background_jobs, now_datetime
from frappe.utils.password import get_decrypted_password

from ai_call_center import delivery
from ai_call_center.tests.support import Residue, http, reset_ai_request_state

PREFIX = "auto02"  # HD Ticket subjects created by these tests (residue-checked)
SETTINGS = "AI Automation Settings"
DELIVERY = "AI Event Delivery"
TICKET = "HD Ticket"
RESOLVED = "ticket.resolved"
INJECTED_MARKER = "auto02 injected failure"  # message of the test-injected exceptions
# Frappe queues the error snapshot of every 5xx answer on this Redis list (frappe/deferred_insert.py:10,
# :15-25); ``Auto02Residue.cleanup`` flushes it with ``save_to_db`` (frappe/deferred_insert.py:28), which
# turns every queued entry of the site into a persisted Error Log row.
ERROR_LOG_QUEUE = "insert_queue_for_Error Log"
RACE_MARKER = "auto02-race-"  # prefix of the unique ``reference_name`` stamped on each captured payload


def unique(label: str) -> str:
	return f"{PREFIX}-{label}-{frappe.generate_hash(length=10)}"


# --- docs/12 §4.1 literals ------------------------------------------------------------------------


def expected_native_event_id(doctype: str, name: str, event_type: str, ordinal: int) -> str:
	raw = json.dumps(
		["native", doctype, name, event_type, ordinal], separators=(",", ":"), ensure_ascii=False
	)
	return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def expected_signature(direction: str, secret: str, timestamp: str, body: bytes) -> str:
	"""docs/12 §4.1: the signing string is ``"v1." + direction + "." + timestamp + "." + body`` with
	direction ``event`` (Frappe -> n8n) or ``callback`` (n8n -> Frappe); the two are never interchangeable."""
	signing = b"v1." + direction.encode("ascii") + b"." + timestamp.encode("ascii") + b"." + body
	return "v1=" + hmac.new(secret.encode("utf-8"), signing, hashlib.sha256).hexdigest()


EVENT_V1_KEYS = {
	"event_id",
	"event_type",
	"schema_version",
	"operation_id",
	"occurred_at",
	"correlation_id",
	"entity_type",
	"entity_id",
	"metadata",
}


# --- the fake automation endpoint ------------------------------------------------------------------


@dataclass
class Received:
	path: str
	headers: dict[str, str]  # lower-case names
	body: bytes  # exactly the bytes on the wire


class Receiver:
	"""``plan`` holds one action per incoming POST: an HTTP status code, or ``"drop"`` (close the
	connection after reading the request, without a response). Afterwards ``default`` applies."""

	def __init__(self, plan: list[Any] | None = None, default: Any = 200) -> None:
		self.requests: list[Received] = []
		self.plan = list(plan or [])
		self.default = default
		self._lock = threading.Lock()
		outer = self

		class Handler(BaseHTTPRequestHandler):
			protocol_version = "HTTP/1.1"

			def do_POST(self) -> None:
				length = int(self.headers.get("Content-Length") or 0)
				body = self.rfile.read(length)
				with outer._lock:
					outer.requests.append(
						Received(self.path, {k.lower(): v for k, v in self.headers.items()}, body)
					)
					action = outer.plan.pop(0) if outer.plan else outer.default
					number = len(outer.requests)
				if action == "drop":
					self.close_connection = True
					return
				payload = json.dumps({"execution_id": f"exec-{number}"}).encode()
				self.send_response(int(action))
				self.send_header("Content-Type", "application/json")
				self.send_header("Content-Length", str(len(payload)))
				self.end_headers()
				self.wfile.write(payload)

			def log_message(self, *args: Any) -> None:  # keep the test output clean
				return

		self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
		self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

	@property
	def url(self) -> str:
		return f"http://127.0.0.1:{self.server.server_address[1]}/webhook/{PREFIX}"

	def start(self) -> Receiver:
		self.thread.start()
		return self

	def stop(self) -> None:
		self.server.shutdown()
		self.server.server_close()

	def count(self) -> int:
		with self._lock:
			return len(self.requests)


def closed_port_url() -> str:
	"""A 127.0.0.1 URL nothing listens on (connection refused: never sent)."""
	sock = socket.socket()
	sock.bind(("127.0.0.1", 0))
	port = sock.getsockname()[1]
	sock.close()
	return f"http://127.0.0.1:{port}/webhook/{PREFIX}"


class Clock:
	def __init__(self) -> None:
		self.now: datetime = now_datetime().replace(microsecond=0)

	def advance(self, seconds: float) -> datetime:
		self.now = self.now + timedelta(seconds=seconds)
		return self.now

	def set(self, moment: datetime) -> datetime:
		self.now = moment
		return self.now

	def patch(self) -> Any:
		return patch.object(delivery, "_now", lambda: self.now)


def sync_enqueue() -> Any:
	"""Frappe's real enqueue (after-commit registration included), executed synchronously."""
	return patch.object(delivery, "enqueue", functools.partial(background_jobs.enqueue, is_async=False))


def email_queue_count() -> int:
	frappe.db.rollback()
	return frappe.db.count("Email Queue")


# --- residue ---------------------------------------------------------------------------------------


class Auto02Residue:
	"""Tracks tickets, event rows and the settings a committing test touches, and restores them."""

	def __init__(self) -> None:
		self.tickets: list[str] = []
		self.event_ids: set[str] = set()
		self._settings: dict[str, Any] | None = None
		self._admin_key = False

	# settings
	def configure(self, url: str, secret: str | None, *, timeout: int = 5, enabled: bool = True) -> None:
		if self._settings is None:
			frappe.db.rollback()
			doc = frappe.get_single(SETTINGS)
			self._settings = {
				"enabled": doc.enabled,
				"endpoint_url": doc.endpoint_url,
				"timeout_seconds": doc.timeout_seconds,
				"secret": get_decrypted_password(SETTINGS, SETTINGS, "signing_secret", raise_exception=False),
			}
		delivery.configure(endpoint_url=url, signing_secret=secret, enabled=enabled, timeout_seconds=timeout)

	def disable_delivery(self) -> None:
		frappe.db.rollback()
		if frappe.db.get_single_value(SETTINGS, "enabled"):
			self.configure(frappe.db.get_single_value(SETTINGS, "endpoint_url") or "", None, enabled=False)

	def _restore_settings(self) -> None:
		if self._settings is None:
			return
		saved = self._settings
		frappe.db.sql(
			"DELETE FROM `__Auth` WHERE doctype = %s AND name = %s AND fieldname = 'signing_secret'",
			(SETTINGS, SETTINGS),
		)
		frappe.db.commit()
		delivery.configure(
			endpoint_url=saved["endpoint_url"] or "",
			signing_secret=saved["secret"],
			enabled=bool(saved["enabled"]) and bool(saved["endpoint_url"]),
			timeout_seconds=saved["timeout_seconds"] or 5,
		)

	# administrator credentials
	def admin_auth(self) -> dict[str, str]:
		secret = generate_keys("Administrator")["api_secret"]
		key = frappe.db.get_value("User", "Administrator", "api_key")
		frappe.db.commit()
		self._admin_key = True
		return {"Authorization": f"token {key}:{secret}"}

	# tickets
	def ticket(self, label: str = "ticket") -> str:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		doc = frappe.get_doc({"doctype": "HD Ticket", "subject": unique(label)}).insert(
			ignore_permissions=True
		)
		frappe.db.commit()
		self.tickets.append(doc.name)
		return doc.name

	def deliveries(self, ticket: str) -> list[Any]:
		frappe.db.rollback()
		rows = frappe.get_all(
			DELIVERY,
			filters={"entity_type": "HD Ticket", "entity_id": ticket},
			fields=["*"],
			order_by="transition_ordinal asc, creation asc",
		)
		self.event_ids.update(r.name for r in rows)
		return rows

	def track(self, event_id: str) -> str:
		self.event_ids.add(event_id)
		return event_id

	def cleanup(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		frappe.flags.in_import = False
		tickets = tuple(self.tickets) or ("",)
		self.event_ids.update(
			frappe.get_all(
				DELIVERY, filters={"entity_type": "HD Ticket", "entity_id": ["in", tickets]}, pluck="name"
			)
		)
		events = tuple(self.event_ids) or ("",)
		frappe.db.sql(
			"DELETE FROM `tabAI Action Log` WHERE target_doctype = %s AND target_name IN %s",
			(DELIVERY, events),
		)
		frappe.db.sql("DELETE FROM `tabAI Event Delivery` WHERE name IN %s", (events,))
		for ticket in self.tickets:
			if frappe.db.exists("HD Ticket", ticket):
				frappe.delete_doc(
					"HD Ticket", ticket, ignore_permissions=True, force=True, delete_permanently=True
				)
		frappe.db.sql(
			"DELETE FROM `tabVersion` WHERE ref_doctype = 'HD Ticket' AND docname IN %s", (tickets,)
		)
		for table in ("Comment", "Communication"):
			frappe.db.sql(
				f"DELETE FROM `tab{table}` WHERE reference_doctype = 'HD Ticket' AND reference_name IN %s",
				(tickets,),
			)
		frappe.db.sql("DELETE FROM `tabHD Ticket Activity` WHERE ticket IN %s", (tickets,))
		# Frappe's own error snapshot of the injected native-request failures (non-covered requests).
		save_to_db()
		frappe.db.sql("DELETE FROM `tabError Log` WHERE error LIKE %s", (f"%{INJECTED_MARKER}%",))
		frappe.db.commit()
		if self._admin_key:
			frappe.db.set_value("User", "Administrator", "api_key", None)
			frappe.db.delete(
				"__Auth", {"doctype": "User", "name": "Administrator", "fieldname": "api_secret"}
			)
			frappe.db.commit()
		self._restore_settings()
		frappe.clear_cache()


class RaceErrorLogs:
	"""EXACT identities of the Error Log diagnostics that a test's own request threads queue.

	A request that fails with HTTP >= 500 queues an Error Log snapshot (``frappe/app.py:428-429`` ->
	``log_error_snapshot`` -> ``log_error(defer_insert=True)`` -> ``frappe.deferred_insert.deferred_insert``,
	``frappe/utils/error.py:164-171``). The concurrent-write tests PROVOKE such a 500: under MariaDB
	``innodb_snapshot_isolation=ON`` the loser of the race gets 1020 (``QueryDeadlockError``). Left alone, the
	entry would be turned into a persisted row by the next ``save_to_db`` flush (``Auto02Residue.cleanup``).

	While ``capture()`` is active, ``frappe.deferred_insert.deferred_insert`` is wrapped. The wrapper is
	process-wide but acts ONLY when the calling thread is one adopted with ``adopt`` (the request worker threads
	of the race; pass ``adopt`` as ``http(on_worker=...)``): such an ``Error Log`` payload gets a unique
	``reference_name`` (``auto02-race-<uuid>``) and its exact JSON string is recorded, then the original runs.
	Every other call passes through unchanged. ``drop()`` removes ONLY the recorded entries (each exact string
	from the Redis list, ``LREM`` count 1, and each ``Error Log`` row carrying a recorded marker). It never
	flushes the queue and never matches by predicate.
	"""

	def __init__(self) -> None:
		self.records: list[dict[str, Any]] = []  # marker, raw (exact queued JSON), payload
		self._adopted: list[threading.Thread] = []
		self._guard = threading.Lock()

	def adopt(self, thread: threading.Thread) -> None:
		with self._guard:
			self._adopted.append(thread)

	def _is_adopted(self) -> bool:
		current = threading.current_thread()
		with self._guard:
			return any(thread is current for thread in self._adopted)

	@contextlib.contextmanager
	def capture(self) -> Iterator[None]:
		original = deferred_insert_module.deferred_insert

		def capturing(doctype: str, records: Any) -> None:
			if doctype == "Error Log" and isinstance(records, dict) and self._is_adopted():
				marker = f"{RACE_MARKER}{uuid.uuid4().hex}"
				records["reference_name"] = marker
				with self._guard:
					self.records.append(
						{"marker": marker, "raw": json.dumps(records), "payload": dict(records)}
					)
			original(doctype, records)

		with patch.object(deferred_insert_module, "deferred_insert", capturing):
			yield

	def drop(self) -> tuple[int, int]:
		"""Remove exactly the recorded diagnostics; return (queue entries removed, rows deleted)."""
		frappe.db.rollback()  # first statement: nothing uncommitted to lose
		queue_key = frappe.cache.make_key(ERROR_LOG_QUEUE)
		removed = sum(int(frappe.cache.lrem(queue_key, 1, record["raw"])) for record in self.records)
		markers = [record["marker"] for record in self.records]
		names = (
			frappe.get_all("Error Log", filters={"reference_name": ["in", markers]}, pluck="name")
			if markers
			else []
		)
		if names:
			frappe.db.delete("Error Log", {"name": ["in", names]})
		frappe.db.commit()
		return removed, len(names)


class Auto02TestCase(FrappeTestCase):
	def setUp(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		reset_ai_request_state()  # an in-process @ai_method call must not leak its request into later tests
		self.addCleanup(reset_ai_request_state)
		self.residue = Residue()
		self.auto = Auto02Residue()
		self.addCleanup(self.residue.cleanup)
		self.addCleanup(self.auto.cleanup)
		self.auto.disable_delivery()
		self.emails_before = email_queue_count()
		self.addCleanup(self.assert_no_outbound_email)

	def assert_no_outbound_email(self) -> None:
		# HARD RULE: the pilot sends no message to a person; nothing may be queued as e-mail.
		self.assertEqual(email_queue_count(), self.emails_before, "Email Queue changed")

	def staff(self):
		return self.residue.user("staff", ["Agent", "System Manager"])

	def status(self, ticket: str) -> str:
		frappe.db.rollback()
		return frappe.db.get_value(TICKET, ticket, "status")

	def resolve_set_value(
		self, principal_headers: dict, ticket: str, status: str = "Resolved", on_worker: Any = None
	):
		return http(
			"POST",
			"/api/method/frappe.client.set_value",
			headers=principal_headers,
			data={"doctype": TICKET, "name": ticket, "fieldname": "status", "value": status},
			on_worker=on_worker,
		)

	def assertOneNativeResolved(self, ticket: str, ordinal: int = 1):
		rows = self.auto.deliveries(ticket)
		self.assertEqual(len(rows), ordinal, rows)
		row = rows[-1]
		self.assertEqual(row.name, expected_native_event_id(TICKET, ticket, RESOLVED, ordinal))
		self.assertEqual(row.event_id, row.name)
		self.assertEqual(
			(row.event_type, row.origin, row.transition_ordinal, row.entity_type, row.entity_id),
			(RESOLVED, "native", ordinal, TICKET, ticket),
		)
		self.assertFalse(row.operation)
		self.assertEqual(row.delivery_status, "pending")
		body = json.loads(row.payload)
		self.assertEqual(set(body), EVENT_V1_KEYS)
		# OC-16(a): a native event has no parent AI Operation; operation_id is JSON null on the wire.
		self.assertIsNone(body["operation_id"])
		self.assertEqual(
			(body["event_id"], body["event_type"], body["schema_version"]), (row.name, RESOLVED, 1)
		)
		self.assertEqual((body["entity_type"], body["entity_id"]), (TICKET, ticket))
		self.assertIn(body["metadata"]["status"], ("Resolved", "Closed"))
		self.assertRegex(body["occurred_at"], r"[+-]\d\d:\d\d$")  # RFC 3339 with offset
		return row
