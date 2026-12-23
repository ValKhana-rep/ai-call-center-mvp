"""Shared helpers for the committing FND-02 tests (not a test module: no ``test_`` prefix).

HTTP requests go through Frappe's real WSGI ``application`` (``frappe.utils.get_test_client``),
each in its own thread with an empty ``contextvars`` context, so every request gets its own
``frappe.local`` and DB connection exactly like a gunicorn worker, and the test thread's
``frappe.local`` is never replaced. Everything a test commits is tracked by a :class:`Residue`
and removed in ``tearDown``; ``scripts/ci_frappe_site_checks.py residue`` asserts nothing is left.
"""

from __future__ import annotations

import contextvars
import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

import frappe
from frappe.core.doctype.system_settings.system_settings import clear_system_settings_cache
from frappe.core.doctype.user.user import generate_keys
from frappe.utils import get_test_client
from frappe.utils.password import update_password

PREFIX = "fnd02"  # users, notes and correlation IDs created by these tests (residue-checked)

# docs/12 §2.1 "Published method list (OC-13)", copied literally (never from production constants).
# The repository test tests/test_docs12_oc13.py fails if this literal and the docs/12 table diverge.
PUBLISHED_METHODS = {
	"ai_call_center.api.ping": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.kb.search_kb": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.operations.get_operation": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.management_read.ticket_detail": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.management_read.ticket_context": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.testonly.journal_probe": {
		"keyed": True,
		"kind": "test.journal_probe",
		"events": ("followup.requested",),
	},
	"ai_call_center.api.session.start_session": {"keyed": True, "kind": "session.start", "events": ()},
	"ai_call_center.api.session.end_session": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.verification.verify_customer": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.verification.list_test_messages": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.verification.complete_verification": {
		"keyed": True,
		"kind": "verification.complete",
		"events": (),
	},
	"ai_call_center.api.customer.get_my_profile": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.customer.update_profile_field": {
		"keyed": True,
		"kind": "customer.update_profile",
		"events": ("customer.updated",),
	},
	"ai_call_center.api.management.request_action": {
		"keyed": True,
		"kind": "management.request_action",
		"events": (),
	},
	"ai_call_center.api.management.approve_action": {
		"keyed": True,
		"kind": "management.approve_action",
		"events": (),
	},
	"ai_call_center.api.management.execute_action": {
		"keyed": True,
		"kind": "management.execute_action",
		"events": {"reassign_ticket": ("ticket.assigned",), "request_callback": ("callback.requested",)},
	},
	"ai_call_center.api.automation.delivery_callback": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.automation.get_event": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.booking.find_slots": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.booking.get_my_appointments": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.booking.propose_booking": {"keyed": True, "kind": "booking.propose", "events": ()},
	"ai_call_center.api.booking.confirm_booking_choice": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.booking.book": {
		"keyed": True,
		"kind": "booking.book",
		"events": ("appointment.booked",),
	},
	"ai_call_center.api.booking.reschedule": {
		"keyed": True,
		"kind": "booking.reschedule",
		"events": ("appointment.changed",),
	},
	"ai_call_center.api.booking.cancel": {
		"keyed": True,
		"kind": "booking.cancel",
		"events": ("appointment.cancelled",),
	},
	"ai_call_center.api.ticket.create_ticket": {
		"keyed": True,
		"kind": "ticket.create_ticket",
		"events": ("ticket.created",),
	},
	"ai_call_center.api.ticket.escalate": {
		"keyed": True,
		"kind": "ticket.escalate",
		"events": ("ticket.escalated",),
	},
	"ai_call_center.api.ticket.assign_ticket": {
		"keyed": True,
		"kind": "ticket.assign_ticket",
		"events": ("ticket.assigned",),
	},
	"ai_call_center.api.ticket.set_callback_details": {
		"keyed": True,
		"kind": "ticket.set_callback_details",
		"events": (),
	},
	"ai_call_center.api.calls.log_call": {"keyed": True, "kind": "calls.log_call", "events": ()},
	"ai_call_center.api.transcripts.store_transcript": {"keyed": True, "kind": "transcripts.store", "events": ()},
	"ai_call_center.api.calls.start_call_log": {"keyed": True, "kind": "calls.start_call_log", "events": ()},
	"ai_call_center.api.calls.end_call_log": {"keyed": True, "kind": "calls.end_call_log", "events": ()},
	"ai_call_center.api.calls.record_call_event": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.handoff.request_grant": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.handoff.release": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.handoff.list_pending": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.session.verification_state": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.handoff.validate": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.handoff.complete": {"keyed": True, "kind": "handoff.complete", "events": ()},
	"ai_call_center.api.call_panel.issue_capability": {"keyed": False, "kind": None, "events": ()},  # W8c
	# S1-9 (desk-methods.md, notifications.md)
	"ai_call_center.api.call_panel.join_view": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.call_panel.join_config": {"keyed": False, "kind": None, "events": ()},
	"ai_call_center.api.call_notify.renotify": {"keyed": True, "kind": "call_notify.renotify", "events": ()},
	"ai_call_center.api.call_notify.mark_unanswered": {
		"keyed": True,
		"kind": "call_notify.unanswered",
		"events": (),
	},
	"ai_call_center.api.calls.set_call_live": {"keyed": True, "kind": "calls.set_call_live", "events": ()},
	"ai_call_center.api.handoff.reset_after_recovery": {"keyed": True, "kind": "handoff.reset", "events": ()},
	"ai_call_center.api.ticket_ref.find_my_ticket": {"keyed": False, "kind": None, "events": ()},
}


def unique(label: str) -> str:
	return f"{PREFIX}-{label}-{frappe.generate_hash(length=10)}"


HTTP_TIMEOUT = 120  # seconds ``http`` waits for the request's worker thread


@contextmanager
def website_assets_manifest() -> Iterator[None]:
	"""Let Frappe render its own HTML pages (the 403/404 error pages, website routes) on the CI test site.

	That site is built with ``bench init --skip-assets``, so ``assets/assets.json`` does not exist and
	``frappe.utils.get_assets_json()`` returns ``None``; the first ``{{ include_style('website.bundle.css') }}``
	in ``templates/includes/head.html`` then raises ``AttributeError`` (``bundled_assets.get`` on ``None``)
	while Frappe is *building the error page of an already refused request*, and ``http`` re-raises it
	instead of returning the response. The manifest only maps bundle names to hashed file names for the
	``<link>``/``<script>`` URLs, so an empty one changes nothing a test asserts on; every other part of the
	request, the refusal itself included, is untouched. Requests run in threads of this process, so the
	module-level patch reaches them."""
	with patch("frappe.utils.get_assets_json", new=dict):
		yield


def reset_ai_request_state() -> None:
	"""Clear the per-request AI boundary state on the TEST thread's ``frappe.local``.

	``http()`` runs each request in its own thread (own ``frappe.local``), so ``before_request`` never
	resets the test thread. An in-process ``@ai_method`` call (even a refused one) leaves its
	``frappe.local.ai_request`` (with its spec) in place, and the first in-process denial on a protected
	record stays in ``frappe.local.ai_protected_denial`` (``record_denial`` keeps the FIRST one). Both then
	leak into every later test of the process: a leftover request with a spec makes
	``events.on_ticket_update`` skip the native ``ticket.resolved`` event, and a leftover denial is read
	by a later test as its own. Test bases call this in ``setUp`` and again as a cleanup."""
	frappe.local.ai_request = None
	frappe.local.ai_protected_denial = None
	frappe.local.flow_correlation_id = None  # one Flow callback's id (flow_guard.gate resets it per request)


class HttpTimeout(RuntimeError):
	"""The request's worker thread was still running after ``HTTP_TIMEOUT``. A Python thread cannot be
	stopped, so the worker may still be running (and may still commit or enqueue) when this is raised."""


@dataclass
class Response:
	status: int
	body: Any
	headers: dict[str, str]
	cookies: dict[str, str] = field(default_factory=dict)

	@property
	def message(self) -> Any:
		return (self.body or {}).get("message") if isinstance(self.body, dict) else None


def error_type(body: Any) -> str | None:
	"""Exception class name of a Frappe JSON error body: ``exc_type`` on the v1 API (``/api/method``,
	``/api/resource``), ``errors[0].type`` on v2 (``/api/v2/...``, MCP); ``None`` for any other body."""
	if not isinstance(body, dict):
		return None
	if isinstance(body.get("exc_type"), str):
		return body["exc_type"]
	errors = body.get("errors")
	if isinstance(errors, list) and errors and isinstance(errors[0], dict):
		kind = errors[0].get("type")
		return kind if isinstance(kind, str) else None
	return None


def http(
	method: str,
	path: str,
	*,
	headers: dict[str, str] | None = None,
	json_body: Any = None,
	data: dict[str, Any] | str | None = None,
	query: dict[str, Any] | None = None,
	content_type: str | None = None,
	on_worker: Callable[[threading.Thread], None] | None = None,
) -> Response:
	"""``on_worker`` (optional) receives the request's worker thread before it starts, so a caller can
	track and later drain the thread that actually runs the WSGI request."""
	result: dict[str, Any] = {}
	host = SITE()  # resolved in the caller's context; the request thread starts with an empty one

	def run() -> None:
		try:
			client = get_test_client(use_cookies=False)
			response = client.open(
				path,
				method=method,
				headers={"Host": host, **(headers or {})},
				json=json_body,
				data=data,
				query_string=query,
				content_type=content_type,
			)
			try:
				body: Any = response.get_json(silent=True)
				if body is None:
					body = response.get_data(as_text=True)
				cookies = {}
				for raw in response.headers.getlist("Set-Cookie"):
					name, _, rest = raw.partition("=")
					cookies[name] = rest.split(";", 1)[0]
				result["response"] = Response(response.status_code, body, dict(response.headers), cookies)
			finally:
				response.close()  # runs after-response callbacks and frappe.destroy() for this request
		except BaseException as exc:  # surfaced in the test thread
			result["error"] = exc

	thread = threading.Thread(target=run, context=contextvars.Context())
	if on_worker is not None:
		on_worker(thread)
	thread.start()
	thread.join(HTTP_TIMEOUT)
	if "error" in result:
		raise result["error"]
	if "response" not in result:
		raise HttpTimeout(
			f"{method} {path}: worker thread {thread.name!r} still running after {HTTP_TIMEOUT}s; "
			"it cannot be stopped and may still commit or enqueue"
		)
	return result["response"]


def start_http(method: str, path: str, **kwargs: Any) -> tuple[threading.Thread, dict[str, Any]]:
	"""Start a request in the background; ``box['response']`` is set when it finishes."""
	box: dict[str, Any] = {}
	SITE()  # cache the site name from the caller's context before the worker thread starts

	def run() -> None:
		try:
			box["response"] = http(method, path, **kwargs)
		except BaseException as exc:
			box["error"] = exc

	thread = threading.Thread(target=run)
	thread.start()
	return thread, box


def in_new_connection(fn: Any, *, user: str = "Administrator") -> Any:
	"""Run ``fn`` on a separate site connection (its own ``frappe.local``) and commit, like another
	worker process; the caller's transaction is untouched."""
	result: dict[str, Any] = {}
	site, sites_path = SITE(), frappe.local.sites_path

	def run() -> None:
		try:
			frappe.init(site, sites_path=sites_path)
			frappe.connect()
			frappe.set_user(user)
			try:
				result["value"] = fn()
				frappe.db.commit()
			finally:
				frappe.db.rollback()
				frappe.destroy()
		except BaseException as exc:  # surfaced in the caller's thread
			result["error"] = exc

	thread = threading.Thread(target=run, context=contextvars.Context())
	thread.start()
	thread.join(120)
	if "error" in result:
		raise result["error"]
	return result.get("value")


_SITE: list[str] = []


def SITE() -> str:
	if not _SITE:
		_SITE.append(frappe.local.site)
	return _SITE[0]


def set_enable_mcp(value: int) -> None:
	"""Switch System Settings ``enable_mcp`` so that this process reads the new value at once.

	``frappe.db.set_single_value`` clears only the Redis copy. This process's ``frappe.client_cache``
	keeps its own copy until an invalidator thread drops it a moment later, so a request sent right
	after could still read the old value. The clear runs after the commit, so the next read here
	fetches the committed value. No sleep, no retry.
	"""
	frappe.db.set_single_value("System Settings", "enable_mcp", value)
	frappe.db.commit()
	clear_system_settings_cache()


@dataclass
class Principal:
	user: str
	api_key: str = ""
	api_secret: str = ""

	@property
	def auth(self) -> dict[str, str]:
		return {"Authorization": f"token {self.api_key}:{self.api_secret}"}


NATIVE_MCP_REFUSED = "native_mcp_not_permitted"  # nod_mcp.NATIVE_DENIED (I3, default deny of native MCP)


def assert_native_mcp_refused(case: Any, response: Any, correlation_id: str, actor: str) -> None:
	"""I3 (docs/12 §2.5): a caller without a Nod record role is refused every native MCP request. A ``tools/call`` is an
	HTTP 200 ``isError`` tool result carrying the ACC envelope (reason ``native_mcp_not_permitted``), and it leaves
	exactly one ``mcp_tool_refused`` audit row for ``actor`` (``policy_refused``), with no covered method run."""
	case.assertEqual(response.status, 200, response.body)
	case.assertTrue(response.body["result"]["isError"], response.body)
	envelope = json.loads(response.body["result"]["content"][0]["text"])
	case.assertEqual((envelope["code"], envelope["reason"]), ("policy_refused", NATIVE_MCP_REFUSED), envelope)
	frappe.db.rollback()  # fresh snapshot: the refusal row is committed by its own transaction
	rows = frappe.get_all("AI Action Log", filters={"correlation_id": correlation_id}, fields=["*"])
	case.assertEqual(len(rows), 1, rows)
	case.assertEqual(
		(rows[0].action, rows[0].actor, rows[0].reason, rows[0].result_code),
		("mcp_tool_refused", actor, NATIVE_MCP_REFUSED, "policy_refused"),
		rows[0],
	)


class Residue:
	"""Tracks everything a committing test creates and deletes it (audit rows via raw SQL, test-only)."""

	def __init__(self) -> None:
		self.users: list[str] = []
		self.correlation_prefix = unique("corr")

	def correlation(self, label: str = "c") -> dict[str, str]:
		return {"X-Correlation-ID": f"{self.correlation_prefix}-{label}-{frappe.generate_hash(length=6)}"}

	def user(
		self,
		label: str,
		roles: list[str],
		*,
		keys: bool = True,
		password: str | None = None,
		ai_with_desk_role: bool = False,
	) -> Principal:
		"""Create a committed test user. ``ai_with_desk_role=True`` builds the state the User write guard
		(``ai_principal_guard``) refuses, an AI role together with ``Agent`` / ``Agent Manager``, so a test can prove
		the downstream defence-in-depth checks that must still refuse such an account. The desk roles are then written
		as ``Has Role`` rows directly, as ``grant_employee_role`` in the E1 test does; production code has no such path."""
		email = f"{unique(label)}@example.test"
		from ai_call_center import ai_principal_guard

		deferred = [r for r in roles if ai_with_desk_role and r in ai_principal_guard.DESK_ROLES]
		doc = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "FND02",
				"last_name": label,
				"send_welcome_email": 0,
				"roles": [{"role": role} for role in roles if role not in deferred],
			}
		).insert(ignore_permissions=True)
		for role in deferred:
			frappe.get_doc(
				{
					"doctype": "Has Role",
					"parent": doc.name,
					"parenttype": "User",
					"parentfield": "roles",
					"role": role,
				}
			).db_insert()
		if deferred:
			# The insert saw only the AI role, so ``user_type`` was stored as ``Website User``. ``generate_keys`` below
			# saves again with the desk role loaded, which flips it to ``System User``; the staff-session revocation hook
			# (``staff_sessions.on_user_change``, SEC-02d) reads that as a ``user_type`` change and clears the API key and
			# secret after commit, so every keyed request of this user would be 401. Store the type the desk role implies
			# first (a plain write, no document events) so the later save is not a type change.
			doc.reload()
			doc.set_system_user()
			frappe.db.set_value("User", doc.name, "user_type", doc.user_type, update_modified=False)
			frappe.clear_cache(user=doc.name)
		self.users.append(doc.name)
		principal = Principal(doc.name)
		if keys:
			principal.api_secret = generate_keys(doc.name)["api_secret"]
			principal.api_key = frappe.db.get_value("User", doc.name, "api_key")
		if password:
			update_password(doc.name, password)
		frappe.db.commit()
		return principal

	def ai_session(self, principal: Principal) -> dict[str, str]:
		"""SEC-02b: a committed anonymous ``AI Session`` for the receptionist ``principal``; returns the
		``X-AI-Session`` header (the raw credential exists only here and in the request)."""
		from ai_call_center import sessions

		_doc, credential = sessions.start_session(
			channel="simulated", external_session_ref=unique("ref"), service_user=principal.user
		)
		frappe.db.commit()
		return {sessions.SESSION_HEADER: credential}

	def audit_rows(self, **filters: Any) -> list[Any]:
		frappe.db.rollback()  # fresh snapshot: read what other connections committed
		return frappe.get_all(
			"AI Action Log",
			filters={"correlation_id": ["like", f"{self.correlation_prefix}%"], **filters},
			fields=["*"],
			order_by="creation asc",
		)

	def audit_by_correlation(self, correlation_id: str) -> list[Any]:
		frappe.db.rollback()
		return frappe.get_all("AI Action Log", filters={"correlation_id": correlation_id}, fields=["*"])

	def cleanup(self) -> None:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		users = tuple(self.users) or ("",)
		ops = frappe.get_all("AI Operation", filters={"principal_id": ["in", users]}, pluck="name")
		if ops:
			# AUTO-02 mirrors committed operation events into AI Event Delivery (docs/12 §4.1).
			frappe.db.sql("DELETE FROM `tabAI Event Delivery` WHERE operation IN %s", (tuple(ops),))
			frappe.db.sql("DELETE FROM `tabAI Operation Event` WHERE parent IN %s", (tuple(ops),))
			frappe.db.sql("DELETE FROM `tabAI Operation` WHERE name IN %s", (tuple(ops),))
		frappe.db.sql(
			"DELETE FROM `tabAI Action Log` WHERE actor IN %s OR correlation_id LIKE %s",
			(users, f"{self.correlation_prefix}%"),
		)
		frappe.db.sql(  # SEC-02d: revocation rows (actor = the changer, e.g. Administrator) naming a test user
			"""DELETE FROM `tabAI Action Log` WHERE action = 'staff_session_revocation'
			AND target_doctype = 'User' AND target_name IN %s""",
			(users,),
		)
		frappe.db.sql(  # SEC-02e: challenges of the test users' sessions
			"""DELETE FROM `tabAI Verification Challenge` WHERE session IN (SELECT name FROM `tabAI Session`
			WHERE service_user IN %s OR owner IN %s)""",
			(users, users),
		)
		frappe.db.sql(  # HANDOFF-01: grants of the test users' sessions or issued to the test users
			"""DELETE FROM `tabAI Handoff Grant` WHERE staff_user IN %s OR session IN (SELECT name FROM
			`tabAI Session` WHERE service_user IN %s OR owner IN %s)""",
			(users, users, users),
		)
		frappe.db.sql("DELETE FROM `tabAI Session` WHERE service_user IN %s OR owner IN %s", (users, users))
		frappe.db.sql("DELETE FROM `tabNote` WHERE title LIKE %s", (f"{PREFIX}-%",))
		# Sanitized diagnostics of injected failures (boundary._log_diagnostic carries the correlation ID).
		frappe.db.sql("DELETE FROM `tabError Log` WHERE error LIKE %s", (f"%{self.correlation_prefix}%",))
		for user in self.users:
			frappe.db.delete("Sessions", {"user": user})
			for contact in frappe.get_all("Contact", filters={"email_id": user}, pluck="name"):
				frappe.delete_doc(
					"Contact", contact, ignore_permissions=True, force=True, delete_permanently=True
				)
			if frappe.db.exists("User", user):
				frappe.delete_doc("User", user, ignore_permissions=True, force=True, delete_permanently=True)
			frappe.db.delete("Version", {"ref_doctype": "User", "docname": user})
			frappe.db.delete("__Auth", {"doctype": "User", "name": user})
		frappe.db.commit()
		frappe.clear_cache()


def operations_for(user: str) -> list[Any]:
	frappe.db.rollback()
	return frappe.get_all("AI Operation", filters={"principal_id": user}, fields=["*"])


def events_for(operation: str) -> list[Any]:
	return frappe.get_all(
		"AI Operation Event", filters={"parent": operation, "parenttype": "AI Operation"}, fields=["*"]
	)


def notes_titled(title: str) -> int:
	frappe.db.rollback()
	return frappe.db.count("Note", {"title": title})


def dumps(value: Any) -> str:
	return json.dumps(value, sort_keys=True)


# --- verification idle window (ticket idle-expiry test) ---------------------------------------------

VERIFICATION_IDLE_TEST_MINUTES = 5  # shorter than the session idle window (seed: 15 minutes)


def shorten_verification_idle(test: Any) -> int:
	"""Set ``AI Settings.verification_idle_minutes`` to 5 for one test (restored on cleanup); returns
	the minutes of quiet that expire the verification but not the session.

	Both idle windows default to 15 minutes from ``AI Session.last_activity_at``, so without a setting
	change an idle-expired verification always comes with an idle-expired session (refused by the
	binding with 401). With 5 < session idle, 6 minutes of quiet expire only the verification."""
	from ai_call_center.boundary import trusted_write

	frappe.db.rollback()
	settings = frappe.db.get_singles_dict("AI Settings")
	session_idle = int(settings.get("session_idle_minutes") or 15)
	quiet = VERIFICATION_IDLE_TEST_MINUTES + 1
	if session_idle <= quiet:
		raise AssertionError(f"session idle window {session_idle} min would also expire")
	original = settings.get("verification_idle_minutes")

	def restore() -> None:
		frappe.db.rollback()
		with trusted_write():
			frappe.db.set_single_value("AI Settings", "verification_idle_minutes", original)
		frappe.db.commit()

	test.addCleanup(restore)
	with trusted_write():
		frappe.db.set_single_value("AI Settings", "verification_idle_minutes", VERIFICATION_IDLE_TEST_MINUTES)
	frappe.db.commit()
	return quiet


def quiet_for(session_name: str, minutes: int) -> None:
	"""Test-only clock move: the session's last activity ``minutes`` ago (committed; naive UTC like every
	``AI Session`` timestamp). Fresh transaction first: the row was committed by a request connection
	after this connection's read view (``innodb_snapshot_isolation=ON`` would raise MariaDB error 1020)."""
	from datetime import timedelta

	from ai_call_center import sessions

	frappe.db.rollback()
	frappe.db.set_value(
		"AI Session",
		session_name,
		"last_activity_at",
		sessions.utcnow() - timedelta(minutes=minutes),
		update_modified=False,
	)
	frappe.db.commit()


def cached_session(sid: str) -> Any:
	"""The Redis ``session`` entry of the raw cookie ``sid``, read from Redis rather than this process's request-local copy.

	The key is the stored form of the sid (Frappe 16.65 hashes it, 16.56 keeps it raw). ``RedisWrapper.hget`` first serves
	a request-local copy, which is dropped here so a write made by the server process is seen."""
	from ai_call_center.session_ids import stored_sid

	frappe.local.cache.pop(frappe.cache.make_key("session"), None)
	return frappe.cache.hget("session", stored_sid(sid))


def recache_session(sid: str, cached: Any) -> None:
	"""Write ``cached`` back under the stored key of ``sid`` (an in-flight request re-caching a session)."""
	from ai_call_center.session_ids import stored_sid

	frappe.cache.hset("session", stored_sid(sid), cached)


def session_data(cached: Any) -> Any:
	"""The session payload that holds ``csrf_token``: 16.65 caches it directly, 16.56 nests it under ``data``."""
	if not cached:
		return cached
	return cached["data"] if isinstance(cached.get("data"), dict) else cached


def bind_csrf_token(sid: str, token: str) -> None:
	"""What loading /desk does (``frappe.sessions.get_csrf_token``): bind a CSRF token to the cached session."""
	cached = cached_session(sid)
	session_data(cached)["csrf_token"] = token
	recache_session(sid, cached)
