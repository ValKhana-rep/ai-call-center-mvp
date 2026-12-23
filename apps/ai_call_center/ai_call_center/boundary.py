"""AI policy boundary for every ``ai_call_center`` whitelisted method (FND-02).

Specified in docs/12 §1.1 ("FND-02 boundary mechanics"). Three native Frappe hooks plus one
decorator, so the boundary holds on every dispatch route and also when the framework rejects a
request before any method body runs:

1. ``before_request`` (:func:`before_request`) classifies the request: if the effective RPC target
   (``cmd`` form key, ``/api/method/<m>``, ``/api/v1/method/<m>``, ``/api/v2/method/...``) lies in
   the ``ai_call_center.`` namespace, a :class:`AIRequest` is stored in ``frappe.local``.
2. ``auth_hooks`` (:func:`enforce`) runs after Frappe's API-key/session authentication and before
   dispatch: authentication -> AI-principal throttle -> route alias -> method/HTTP verb ->
   role authorization. Each failure raises a :class:`BoundaryError` carrying a stable code.
   An MCP ``tools/call`` of ``call_method`` naming a covered method (JSON-RPC body of
   ``/api/v2/mcp``) is classified too. Only :mod:`ai_call_center.nod_mcp` (council 2026-12-07) authorizes such a call,
   for a holder of a Nod record role and only for its allowlist. Every other MCP request, from any other caller, is
   refused by that gate before Frappe's MCP transport runs (I3, default deny); each ends as one audited refusal.
3. :func:`ai_method` wraps each covered function: its body only runs if step 2 authorized exactly
   this method for this request (any other route, e.g. MCP or a server script, is refused); it
   validates fields (unknown fields rejected) and returns the success envelope. An unexpected
   exception (in the method or in step 2) becomes a 500 ``internal_error`` whose diagnostic (allow-
   listed metadata, exception type + stack frames; no message, locals, path, Referer or payload) is
   the only ``Error Log`` record: Frappe's own error snapshot, which stores the request path, Referer
   and ``form_dict``, is skipped for every boundary error (E2E-21).
4. ``after_request`` (:func:`after_request`) runs after Frappe has rolled back a failed request:
   it rewrites every error response of a covered request into the stable error envelope and writes
   ONE durable ``AI Action Log`` row in its own committed transaction (throttled requests are only
   logged, docs/12). Covered requests that Frappe rejects inside ``init_request`` before any
   ``before_request`` hook (CSRF failure, malformed JSON body) are classified here. A refusal recorded
   on the request state is audited even when the transport answers HTTP 200 (MCP ``tools/call``).
   It also audits native denials on protected DocTypes (P9): permission-layer 403s and refusals by
   the protected controllers (:func:`guard_protected_write`), which accept writes only inside
   :func:`trusted_write` - for every user, Administrator included. A denial on an existing protected
   child row (e.g. a refused child-row delete) names its protected parent as the target. The same
   audit covers the native DocTypes in ``NATIVE_AUDITED_DOCTYPES`` (SEC-02c: ``Contact``, whose
   protected-field refusals come from :mod:`ai_call_center.contact_guard` and name the fields).
5. Desk metadata entry points that write ``_liked_by``/``_user_tags``/``_assign``/``_comments`` with
   raw ``frappe.db`` calls are wrapped through ``override_whitelisted_methods``
   (:mod:`ai_call_center.desk_guard`): refused + audited on protected DocTypes, unchanged otherwise.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import importlib
import json
import logging
import re
import traceback
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

import frappe
from frappe.mcp import protocol
from frappe.model.document import Document
from frappe.rate_limiter import rate_limit
from frappe.utils import cint, get_bench_path, now_datetime

from ai_call_center import flow_transport, http_verbs
from ai_call_center.reexports import REEXPORTS

APP_PREFIX = "ai_call_center."
AI_RECEPTIONIST = "AI Receptionist"
AI_AUTOMATION = "AI Automation"  # the n8n principal `ai-automation` (AUTO-02, docs/12 §1, §4.1)
AI_TRUSTED_RUNTIME = "AI Trusted Runtime"
# Human-only role of the simulated verification inbox; an AI principal can never hold it (ai_principal_guard).
AI_TEST_INBOX = "AI Test Inbox"
# Roles that make a user an AI principal: throttled, never treated as staff.
AI_PRINCIPAL_ROLES = frozenset({AI_RECEPTIONIST, AI_AUTOMATION})
# All three AI service roles (conversational receptionist, n8n automation principal, trusted runtime). A holder
# of any of them acts over HTTP only through the app's own methods (:func:`decline_non_app_request`); deliberately
# NOT ``AI_PRINCIPAL_ROLES``, which drives throttling and session semantics (``AI Trusted Runtime`` is neither
# throttled nor conversational). ``AI Automation`` only ever POSTs/GETs its own two ``automation.*`` methods.
AI_ROLES = frozenset({AI_RECEPTIONIST, AI_AUTOMATION, AI_TRUSTED_RUNTIME})
# Same object as :data:`AI_ROLES`, so the two names cannot drift apart.
AI_ROLE_HOLDER_ROLES = AI_ROLES
# Requested method names an AI-role holder may still call besides the app's own methods (exact match).
AI_ROLE_ALLOWED_METHODS = frozenset({"login", "logout", "ping", "frappe.auth.get_logged_user"})
# Recorded on every AI Action Log row; moves to `AI Settings.policy_version` when that DocType lands.
POLICY_VERSION = "fnd-02.2026-11-30"

CORRELATION_HEADER = "X-Correlation-ID"
CORRELATION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{7,127}")
# AI Session credential (SEC-02b, ai_call_center.sessions): ``<session name>.<secret>``, secret =
# ``secrets.token_urlsafe(32)`` (43 URL-safe base64 characters); accepted only in this request header.
SESSION_HEADER = "X-AI-Session"
CREDENTIAL_RE = re.compile(r"([A-Za-z0-9]{1,140})\.([A-Za-z0-9_-]{43})")
RATE_LIMIT_WINDOW_SECONDS = 60
DEFAULT_AI_RATE_LIMIT = 120  # requests per AI principal per window; site config `ai_call_center_rate_limit`

METHOD_PATH_RE = re.compile(r"/api(/v1|/v2)?/method/(.*)")
MCP_PATH = "/api/v2/mcp"  # Frappe v16.56.0 native MCP endpoint (frappe.api.v2 url rule "/mcp")
MCP_CALL_TOOL = "call_method"  # frappe.mcp.tools.methods.CALL_METHOD: dispatches a whitelisted method
# Our override_whitelisted_methods targets (hooks.py): native Desk methods, not covered AI methods.
DESK_GUARD_PREFIX = "ai_call_center.desk_guard."
# SEC-02d bulk User Permission wrappers (staff_sessions.WRAPPED) and the setup wizard guards (setup_guard.GUARDED,
# docs/12 §1.11): native methods, not AI methods. Without the setup guard prefix a Frappe setup wizard call
# classified as an AI endpoint (its override target starts with the app prefix) and was answered 404
# route_alias_rejected for every caller, Administrator included, before the wrapper could run.
SETUP_GUARD_PREFIX = "ai_call_center.setup_guard."
# X-11 upstream guards (Telephony fetch_applications, CRM FCRM Settings methods; docs/12 §1.11): native, not AI methods.
UPSTREAM_GUARD_PREFIX = "ai_call_center.upstream_guard."
# The upload route's override (upload_guard, docs/12 §1.11): native, not an AI method.
UPLOAD_GUARD_PREFIX = "ai_call_center.upload_guard."
NATIVE_WRAPPER_PREFIXES = (
	DESK_GUARD_PREFIX,
	"ai_call_center.staff_sessions.",
	SETUP_GUARD_PREFIX,
	UPSTREAM_GUARD_PREFIX,
	UPLOAD_GUARD_PREFIX,
)
RESOURCE_PATH_RE = re.compile(r"/api(?:/v1)?/resource/([^/]+)(?:/([^/]+))?/?.*", re.DOTALL)
V2_DOCUMENT_PATH_RE = re.compile(r"/api/v2/(?:document|doctype)/([^/]+)(?:/([^/]+))?/?.*", re.DOTALL)
# Native writes/reads on these DocTypes that Frappe's permission layer denies are audited (P9, OC-10).
PROTECTED_DOCTYPES = frozenset(
	{
		"AI Operation",
		"AI Operation Event",
		"AI Action Log",
		"AI Settings",
		"AI Session",
		"AI Verification Challenge",
		"AI Management Proposal",  # NOD-02c (docs/12 §3 "NOD-02c")
		"AI Event Delivery",  # AUTO-02 (docs/12 §4.1)
		"AI Automation Settings",
		"AI Confirmation",
		"AI Handoff Grant",  # HANDOFF-01 (docs/12 §1.10): written only by ai_call_center.handoff
		"AI Call Transcript",  # S1-8 (W9, owner ruling T2): written only by ai_call_center.api.transcripts
	}
)
# Native (upstream) DocTypes whose protected FIELDS are guarded by ai_call_center validation hooks
# and whose denials are audited like protected records (P9, OC-10). SEC-02c: Contact (contact_guard); BOOK-03: Appointment (booking_guard);
# KB-TKT: HD Article approval fields (kb_approval; writable by staff, denials audited) and HD Ticket
# (ticket_guard refuses only what it guards; its records are not trusted-write-only).
NATIVE_AUDITED_DOCTYPES: frozenset[str] = frozenset({"Contact", "Appointment", "HD Article", "HD Ticket"})
AUDITED_DOCTYPES = PROTECTED_DOCTYPES | NATIVE_AUDITED_DOCTYPES
# Folded name -> canonical name, for the document-method refusal: a DocType name that differs only in case or trailing
# space must not hide a protected doctype (MariaDB's default collation compares both loosely; defence in depth).
PROTECTED_BY_FOLDED_NAME: dict[str, str] = {name.casefold(): name for name in PROTECTED_DOCTYPES}
# Native whitelisted methods whose permission-layer 403s concern an audited DocType (their form keys
# carry no ``doctype``): dotted path -> (DocType, form key of the document name or None). SEC-02c.
NATIVE_AUDITED_METHODS: dict[str, tuple[str, str | None]] = {
	"crm.api.contact.create_new": ("Contact", "contact"),
	"crm.api.contact.set_as_primary": ("Contact", "contact"),
	"helpdesk.api.contact.create_contact": ("Contact", None),
	"helpdesk.api.contact.edit_contact": ("Contact", "name"),
}
TRANSPORT_FIELDS = frozenset({"cmd"})  # set by Frappe's v1 RPC handler itself
UNRESOLVED_METHOD = "(unresolved)"  # recorded instead of a requested name that is not a published method
# Keys of ``AIRequest.extra`` that belong to the Flow transport (T5 to T7) and never reach an audit row: the argument
# fingerprint is derived from the arguments, and the two flags are request state (names only in the audit, AUD-01).
FLOW_PRIVATE_EXTRA = frozenset({"args_fp", "dispatched", "completed"})


# --- errors -------------------------------------------------------------------------------------


class BoundaryError(Exception):
	"""A boundary outcome with a stable envelope code (docs/12 §2.1 mapping table)."""

	# Frappe's error snapshot (frappe.utils.error.log_error_snapshot, run for 5xx before after_request)
	# stores the request form_dict in Error Log; boundary errors are audited without payload instead.
	skip_error_log = True
	http_status_code = 400
	code = "invalid_request"
	status = "rejected"  # envelope status: rejected | failed
	outcome = "denied"  # AI Action Log outcome
	retryable = False

	def __init__(self, reason: str | None = None):
		super().__init__(reason or self.code)
		self.reason = reason or self.code


class InvalidRequest(BoundaryError, frappe.ValidationError):
	http_status_code = 400
	code = "invalid_request"


class Unauthenticated(BoundaryError, frappe.AuthenticationError):
	http_status_code = 401
	code = "unauthenticated"


class SessionExpired(Unauthenticated):
	code = "session_expired"


class Forbidden(BoundaryError, frappe.PermissionError):
	http_status_code = 403
	code = "forbidden"


class PolicyRefused(Forbidden):
	code = "policy_refused"


class NotFound(BoundaryError, frappe.DoesNotExistError):
	http_status_code = 404
	code = "not_found"


class RouteNotSupported(NotFound):
	code = "route_not_supported"


class MethodNotAllowed(BoundaryError, frappe.PermissionError):
	http_status_code = 405
	code = "method_not_allowed"


class Conflict(BoundaryError, frappe.ValidationError):
	http_status_code = 409
	code = "idempotency_conflict"
	outcome = "conflict"


class InProgress(Conflict):
	code = "operation_in_progress"
	retryable = True


class OperationFailed(BoundaryError, frappe.ValidationError):
	http_status_code = 422
	code = "operation_failed"
	status = "failed"
	outcome = "failed"


class RateLimited(BoundaryError, frappe.TooManyRequestsError):
	http_status_code = 429
	code = "rate_limited"
	retryable = True


class Unavailable(BoundaryError):
	http_status_code = 503
	code = "unavailable"
	status = "failed"
	outcome = "failed"
	retryable = True


class InternalError(BoundaryError):
	http_status_code = 500
	code = "internal_error"
	status = "failed"
	outcome = "failed"
	retryable = True


class NodMcpRefusal(Forbidden):
	"""A refusal by the Nod MCP allowlist (``nod_mcp.gate``, council 2026-12-07). Framed as an ``isError`` tool
	result whose text is the compact ACC envelope (``code``, ``reason``, ``correlation_id``) for a refused
	``tools/call``; a refused protocol method is raised as a JSON-RPC error by the gate instead. The audit row is
	``mcp_tool_refused``. ``throttle`` marks a 429 (logged like any throttle, not as a denial row)."""

	def __init__(
		self,
		reason: str,
		*,
		code: str = "policy_refused",
		status: int = 403,
		correlation_id: str = "",
		throttle: bool = False,
	):
		super().__init__(reason)
		self.code = code
		self.http_status_code = status
		self.correlation_id = correlation_id
		self.throttle = throttle

	def envelope(self) -> str:
		return json.dumps(
			{"code": self.code, "reason": self.reason, "correlation_id": self.correlation_id},
			sort_keys=True,
			separators=(",", ":"),
		)

	def __str__(self) -> str:
		return self.envelope()


# Framework exception class name (frappe.response exc_type / v2 errors[].type) -> boundary error.
_FRAMEWORK_ERRORS: dict[str, type[BoundaryError]] = {
	"AuthenticationError": Unauthenticated,
	"InvalidAuthorizationToken": Unauthenticated,
	"CSRFTokenError": Unauthenticated,
	"SessionExpired": SessionExpired,
	"PermissionError": Forbidden,
	"DoesNotExistError": NotFound,
	"DataError": InvalidRequest,
	"ValidationError": InvalidRequest,
	"TooManyRequestsError": RateLimited,
	"RateLimitExceededError": RateLimited,
	"SessionStopped": Unavailable,
}
_STATUS_ERRORS: dict[int, type[BoundaryError]] = {
	400: InvalidRequest,
	401: Unauthenticated,
	403: Forbidden,
	404: NotFound,
	405: MethodNotAllowed,
	409: Conflict,
	417: InvalidRequest,
	429: RateLimited,
	503: Unavailable,
}


# --- request state ------------------------------------------------------------------------------


@dataclass
class MethodSpec:
	name: str
	roles: tuple[str, ...]
	http_methods: tuple[str, ...]
	fields: dict[str, Field]
	keyed: bool = False
	test_only: bool = False
	# AI Session binding mode (SEC-02b, ai_call_center.sessions): None | required | ai_required | optional
	session: str | None = None
	# Trusted session lifecycle method (SEC-02b): refuses every conversational principal even if it also
	# holds a listed role (see :func:`authorize`), and binds only the session's starting runtime.
	runtime_only: bool = False
	# Fields that must travel in the request BODY: present in the URL query string -> 400 ``invalid_request``
	# (``secret_in_query_string``), before field validation; the value is never read, echoed or logged.
	body_only: tuple[str, ...] = ()
	# People only: refuses every AI principal (any of AI_ROLES, or the configured receptionist) even if it also
	# holds a listed role (see :func:`authorize`).
	human_only: bool = False


@dataclass
class AIRequest:
	method: str  # effective dotted RPC target
	route: str  # v1 | v2 | cmd | other | internal
	canonical: bool
	correlation_id: str
	principal: str = "Guest"
	role: str = ""
	spec: MethodSpec | None = None  # set once enforce() authorized this request
	error: BoundaryError | None = None
	diagnostic: str | None = None  # sanitized traceback of an unexpected exception (Error Log)
	extra: dict[str, Any] = field(default_factory=dict)
	session_id: str | None = None  # bound AI Session (SEC-02b): journal identity + replay recheck
	session_recheck: Callable[[], None] | None = None
	# Row checks the method registers (e.g. profile.verification_check): run by ``session_recheck`` on
	# the locked, PRE-touch session row, after its own credential/expiry checks.
	session_checks: list[Callable[[Any], None]] = field(default_factory=list)
	# Nod MCP allowlist (nod_mcp.gate): the gate authorized this MCP call (its refusals are audited separately).
	authorized: bool = False
	# Nod MCP allowlist: the idempotency key validated from the ``call_method`` arguments (never logged).
	idempotency_key: str | None = None
	# X-08: what ``ticket_detail`` returned (``nod_read_audit.note_read``): exact row count and the ticket id.
	read_audit: dict[str, Any] | None = None


REGISTRY: dict[Callable[..., Any], MethodSpec] = {}

# The published covered methods (docs/12 §2.1, OC-13). Static on purpose: ``REGISTRY`` fills only as
# API modules are imported, so a fresh worker that denies a request before ``_resolve`` would otherwise
# label a published method ``(unresolved)``. A test binds this set to ``REGISTRY`` (no drift).
PUBLISHED_METHODS: frozenset[str] = frozenset(
	{
		"ai_call_center.api.ping",
		"ai_call_center.api.kb.search_kb",
		"ai_call_center.api.operations.get_operation",  # SEC-02g
		"ai_call_center.api.management_read.ticket_detail",
		"ai_call_center.api.management_read.ticket_context",  # FLOW-PARITY §2.1 (Flow route only)
		"ai_call_center.api.testonly.journal_probe",
		"ai_call_center.api.session.start_session",  # SEC-02b
		"ai_call_center.api.session.end_session",  # SEC-02b
		"ai_call_center.api.verification.verify_customer",  # SEC-02e
		"ai_call_center.api.verification.complete_verification",  # SEC-02e
		"ai_call_center.api.verification.list_test_messages",  # BL-01 (test-inbox user, no AI principal)
		"ai_call_center.api.customer.get_my_profile",  # SEC-02f
		"ai_call_center.api.customer.update_profile_field",  # SEC-02f
		"ai_call_center.api.management.request_action",  # NOD-02c
		"ai_call_center.api.management.approve_action",  # NOD-02c
		"ai_call_center.api.management.execute_action",  # NOD-02c
		# AUTO-02 chunk d (docs/12 §4.1)
		"ai_call_center.api.automation.delivery_callback",
		"ai_call_center.api.automation.get_event",
		"ai_call_center.api.booking.find_slots",
		"ai_call_center.api.booking.get_my_appointments",
		"ai_call_center.api.booking.propose_booking",
		"ai_call_center.api.booking.confirm_booking_choice",
		"ai_call_center.api.booking.book",
		"ai_call_center.api.booking.reschedule",
		"ai_call_center.api.booking.cancel",
		"ai_call_center.api.ticket.create_ticket",
		"ai_call_center.api.ticket.escalate",
		"ai_call_center.api.ticket.assign_ticket",
		"ai_call_center.api.ticket.set_callback_details",  # S1-4c G1 (trusted runtime, bound session, keyed)
		"ai_call_center.api.calls.log_call",  # CALL-01
		"ai_call_center.api.transcripts.store_transcript",  # S1-8 (W9, runtime only, keyed)
		"ai_call_center.api.calls.start_call_log",  # S1-7 (call-logs.md §3, keyed)
		"ai_call_center.api.calls.end_call_log",  # S1-7 (call-logs.md §4, keyed)
		"ai_call_center.api.calls.record_call_event",  # S1-10 (events.md §3; unkeyed, runtime only)
		"ai_call_center.api.handoff.request_grant",  # HANDOFF-01 (staff user, own credential)
		"ai_call_center.api.handoff.release",  # P2 staff join (staff user, own credential)
		"ai_call_center.api.handoff.list_pending",  # HANDOFF-01 (trusted runtime)
		"ai_call_center.api.session.verification_state",  # S1-5 (trusted runtime)
		"ai_call_center.api.handoff.validate",  # HANDOFF-01 (trusted runtime)
		"ai_call_center.api.handoff.complete",  # HANDOFF-01 (trusted runtime, keyed)
		"ai_call_center.api.call_panel.issue_capability",  # W8c
		# S1-9 (notifications.md, desk-methods.md)
		"ai_call_center.api.call_panel.join_view",  # S1-9 Desk call panel (staff user, own session; GET)
		"ai_call_center.api.call_panel.join_config",  # S1-9 Desk call panel (staff user, own session; GET)
		"ai_call_center.api.call_notify.renotify",  # S1-9 (trusted runtime, bound session, keyed)
		"ai_call_center.api.call_notify.mark_unanswered",  # S1-9 (trusted runtime, bound session, keyed)
		"ai_call_center.api.calls.set_call_live",  # S1-9 (trusted runtime, bound session, keyed)
		"ai_call_center.api.handoff.reset_after_recovery",  # S1-9 (trusted runtime, bound session, keyed)
		"ai_call_center.api.ticket_ref.find_my_ticket",  # S3-9b (HD Customer portal role, GET, unkeyed)
	}
)


def method_label(method: str) -> str:
	"""The method name recorded in the audit row ``action``, the throttle log line and the diagnostic: the
	requested target only when it is a published covered method, never another request-chosen name.
	Independent of which API modules this worker has imported (``PUBLISHED_METHODS``, not ``REGISTRY``)."""
	return method if method in PUBLISHED_METHODS else UNRESOLVED_METHOD


def current_request() -> AIRequest | None:
	return getattr(frappe.local, "ai_request", None)


def flow_args_fp(args: dict[str, Any]) -> str:
	"""The Flow argument fingerprint (FLOW-PARITY §1.2a, R3-1): the one definition behind T5 and T7. It excludes
	``idempotency_key`` (bound separately) and the transport fields (:data:`TRANSPORT_FIELDS`). Raises on a value that is
	not JSON-serialisable; the caller refuses the call."""
	return flow_transport.flow_args_fp(args, TRANSPORT_FIELDS)


def _has_request() -> bool:
	return getattr(frappe.local, "request", None) is not None


def _credential_shaped(value: str) -> bool:
	"""A value shaped like an AI Session credential, or carrying the secret of the credential this very
	request presents: never accepted as a correlation ID (it would be echoed and persisted)."""
	if CREDENTIAL_RE.fullmatch(value):
		return True
	presented = frappe.get_request_header(SESSION_HEADER) if _has_request() else None
	match = CREDENTIAL_RE.fullmatch(presented.strip()) if presented else None
	return bool(match and (value == presented.strip() or match.group(2) in value))


def _correlation_id() -> str:
	value = frappe.get_request_header(CORRELATION_HEADER) if _has_request() else None
	if value and CORRELATION_RE.fullmatch(value) and not _credential_shaped(value):
		return value
	return uuid.uuid4().hex


# --- 1. classification (before_request) ---------------------------------------------------------


def _doctype_method_target(doctype: str, method: str) -> str | None:
	"""Mirror frappe.api.v2.handle_rpc_call for /api/v2/method/<doctype>/<method> (our DocTypes only)."""
	module = frappe.db.get_value("DocType", doctype, "module")
	if module != "AI Call Center":
		return None
	scrubbed = frappe.scrub(doctype)
	return f"ai_call_center.ai_call_center.doctype.{scrubbed}.{scrubbed}.{method}"


@dataclass(frozen=True)
class McpCall:
	"""One parsed MCP ``tools/call`` (rpc method, tool name, the method it names, its ``args``)."""

	rpc_method: str
	tool: str
	target: str
	args: Any  # not validated here (council O-N2): a covered call with malformed args is still classified and audited


def mcp_call(form_dict: Any) -> McpCall | None:
	"""Parse the JSON-RPC body (``form_dict``, parsed once by Frappe) into one :class:`McpCall`, or None when it
	is not a ``tools/call`` naming a method. Fails closed (None) on any type mismatch of the parts it reads; the
	``args`` value is returned as sent (the method's own validation and nod_mcp's dict check decide it)."""
	if not isinstance(form_dict, dict) or not isinstance(form_dict.get("method"), str):
		return None
	if form_dict["method"] != "tools/call":
		return None
	params = form_dict.get("params")
	if not isinstance(params, dict) or not isinstance(params.get("name"), str):
		return None
	arguments = params.get("arguments")
	if not isinstance(arguments, dict):
		return None
	target = arguments.get("method")
	if not isinstance(target, str) or len(target) > 512:
		return None
	return McpCall(form_dict["method"], params["name"], target, arguments.get("args", {}))


def _mcp_target(form_dict: Any) -> str | None:
	"""The method named by an MCP ``tools/call`` of ``call_method`` (Frappe already parsed the JSON-RPC
	body into ``form_dict``; anything not shaped like that is not a covered call and is left alone)."""
	call = mcp_call(form_dict)
	if call is None or call.tool != MCP_CALL_TOOL:
		return None
	return call.target


def classify(path: str, form_dict: Any) -> AIRequest | None:
	"""Return an AIRequest if this request dispatches to an ``ai_call_center.`` RPC target."""
	cmd = form_dict.get("cmd") if isinstance(form_dict, dict) else None
	target: str | None = None
	route = "other"
	canonical = False
	if cmd:
		target, route = str(cmd), "cmd"
	elif path in (MCP_PATH, f"{MCP_PATH}/"):  # Frappe's API url map has strict_slashes=False
		target, route = _mcp_target(form_dict), "mcp"
	elif match := METHOD_PATH_RE.fullmatch(path or ""):
		version, raw = match.group(1) or "", match.group(2)
		if version == "/v2":
			route = "v2"
			parts = [p for p in raw.split("/") if p]
			if len(parts) == 2:
				target = _doctype_method_target(unquote(parts[0]), parts[1])
			elif parts:
				target = parts[0]
		else:
			route = "v1"
			target = raw.split("/")[0]  # frappe.api.v1.handle_rpc_call
			canonical = raw.rstrip("/") == target
	if not target:
		return None
	effective = str(frappe.override_whitelisted_method(target))
	if not (target.startswith(APP_PREFIX) or effective.startswith(APP_PREFIX)):
		return None
	if effective.startswith(NATIVE_WRAPPER_PREFIXES):
		# Our Desk metadata guards (desk_guard), SEC-02d wrappers (staff_sessions), setup wizard guards (setup_guard),
		# upstream guards (upstream_guard) and the upload guard's overrides (upload_guard: upload_file and bulk_insert),
		# reached by native path, override or own name on any route (incl. MCP call_method): not AI methods; they refuse/
		# audit protected targets themselves (each guard checks its role itself).
		return None
	return AIRequest(
		method=target,
		route=route,
		canonical=canonical and effective == target,
		correlation_id=_correlation_id(),
	)


def before_request() -> None:
	frappe.local.ai_request = None
	frappe.local.ai_protected_denial = None
	try:
		frappe.local.ai_request = classify(frappe.request.path, frappe.local.form_dict)
		if frappe.local.ai_request is not None and frappe.local.ai_request.route != "mcp":
			# Covered requests always fail through Frappe's JSON error path (never the HTML error
			# page, e.g. for the `cmd` alias on a non-/api path); after_request rewrites the body.
			frappe.request.environ["HTTP_ACCEPT"] = "application/json"
	except Exception:
		# Fail closed: an unclassified request can still never run a covered body (ai_method).
		frappe.logger("ai_call_center.boundary").exception("request classification failed")


# --- 2. enforcement (auth_hooks: after authentication, before dispatch) ------------------------


def ai_rate_limit() -> int:
	return cint(frappe.conf.get("ai_call_center_rate_limit")) or DEFAULT_AI_RATE_LIMIT


@rate_limit(
	limit=lambda: ai_rate_limit(),
	seconds=RATE_LIMIT_WINDOW_SECONDS,
	user_based=True,
	ip_based=False,
	endpoint="ai_call_center.boundary.ai_principal",
)
def _count_ai_principal_request() -> None:
	"""Native frappe.rate_limiter counter: one shared budget per AI principal across all methods."""


def is_ai_principal(user: str) -> bool:
	return user != "Administrator" and bool(AI_PRINCIPAL_ROLES & set(frappe.get_roles(user)))


def is_ai_role_holder(user: str | None = None) -> bool:
	"""Whether ``user`` (default: the session user) holds one of :data:`AI_ROLES` (`AI Receptionist`,
	`AI Automation` or `AI Trusted Runtime`). Read per call; empty values, Guest and Administrator never do."""
	if user is None:
		user = frappe.session.user
	if not user or user in ("Guest", "Administrator"):
		return False
	return bool(AI_ROLES & set(frappe.get_roles(user)))


def _allowlisted_request(path: str, form_dict: Any) -> bool:
	"""Whether the request names one of :data:`AI_ROLE_ALLOWED_METHODS` exactly. Frappe dispatches a
	``cmd`` form key before any path, so a present ``cmd`` alone decides; otherwise only the canonical
	``/api[/v1|/v2]/method/<name>`` shape counts (no trailing slash, no extra segment)."""
	cmd = form_dict.get("cmd") if isinstance(form_dict, dict) else None
	if cmd:
		return isinstance(cmd, str) and cmd in AI_ROLE_ALLOWED_METHODS
	match = METHOD_PATH_RE.fullmatch(path or "")
	return bool(match) and match.group(2) in AI_ROLE_ALLOWED_METHODS


def decline_non_app_request(req: AIRequest | None) -> None:
	"""Central rule for the AI service roles: over HTTP they act only through the app's own methods.

	Runs first in :func:`enforce` (``auth_hooks`` run in ``frappe.auth.validate_auth`` for EVERY request,
	before the ``cmd``, ``/api``, file and website dispatch), keyed on the session user's roles, never on
	whether the route was classified. A request passes only if :func:`classify` found an ``ai_call_center.``
	RPC target named by the caller (not merely reached through ``override_whitelisted_methods``) on a
	non-MCP route - the existing guards then decide (alias, registry, HTTP verb, role, session) - or it
	names an exact :data:`AI_ROLE_ALLOWED_METHODS` entry. Everything else (any native endpoint,
	resource/document route, file or website path, the MCP transport, an unrecognised shape) is a 403
	before dispatch. Non-HTTP callers (jobs, bench console) never reach this hook."""
	user = frappe.session.user
	if not is_ai_role_holder(user):
		return
	if req is not None and req.route != "mcp" and req.method.startswith(APP_PREFIX):
		return
	if _allowlisted_request(frappe.request.path, getattr(frappe.local, "form_dict", None)):
		return
	if req is not None:
		# Classified, but on a transport that is not the app's own (MCP call_method naming a covered
		# method): after_request keeps writing its existing audit row (_mcp_refusal: ``forbidden`` /
		# ``mcp_transport_refused``), which needs the actor.
		req.principal = user
	# Frappe's own 403. Unclassified requests on an audited DocType are audited by after_request through
	# the existing native-denial helper (_audit_native_denial); any other target leaves no row.
	raise frappe.PermissionError("Not permitted")


def _user_state(user: str, fresh: bool) -> tuple[bool, set[str]]:
	"""(enabled, roles). ``fresh`` uses locking reads so a replay sees the latest committed state."""
	if not fresh:
		return bool(frappe.db.get_value("User", user, "enabled")), set(frappe.get_roles(user))
	enabled = frappe.db.sql("SELECT enabled FROM `tabUser` WHERE name = %s LOCK IN SHARE MODE", (user,))
	roles = frappe.db.sql(
		"SELECT role FROM `tabHas Role` WHERE parent = %s AND parenttype = 'User' LOCK IN SHARE MODE",
		(user,),
	)
	return bool(enabled and enabled[0][0]), {r[0] for r in roles}


def authenticate(user: str | None) -> str:
	if not user or user == "Guest":
		if frappe.local.response.get("session_expired"):
			raise SessionExpired("session_expired")
		raise Unauthenticated("no_credentials")
	return user


def authorize(user: str, spec: MethodSpec, *, fresh: bool = False) -> str:
	"""Return the role that authorizes ``user`` for ``spec`` or raise. Roles come only from the site."""
	if user == "Administrator":
		raise Forbidden("administrator_not_ai_principal")
	enabled, roles = _user_state(user, fresh)
	if not enabled:
		raise Unauthenticated("user_disabled")
	if spec.test_only and not test_methods_enabled():
		raise NotFound("test_method_disabled")
	for role in spec.roles:
		if role in roles:
			if spec.runtime_only and is_conversational(user, roles):
				raise Forbidden("conversational_principal_refused")
			if spec.human_only and (AI_ROLES & roles or is_conversational(user, roles)):
				raise Forbidden("ai_principal_refused")
			return role
	raise Forbidden("role_missing")


def is_conversational(user: str, roles: set[str]) -> bool:
	"""Whether ``user`` is (also) a conversational-model principal: it holds a role of
	``AI_PRINCIPAL_ROLES`` (the set that makes a user an AI principal: throttled, never staff) or is the
	configured receptionist service user (site config, ``sessions.configured_receptionist``). The trusted
	session lifecycle methods refuse such a user even when it also holds ``AI Trusted Runtime``: the
	conversational model's credentials must not authorize them (owner decision 2026-12-01)."""
	from ai_call_center import sessions

	return bool(AI_PRINCIPAL_ROLES & roles) or user == sessions.configured_receptionist()


def recheck_authorization() -> str:
	"""Re-check the current principal against the current method with fresh reads (replay, P5)."""
	req = current_request()
	if req is None or req.spec is None:
		raise Forbidden("not_authorized")
	req.role = authorize(authenticate(frappe.session.user), req.spec, fresh=True)
	return req.role


def test_methods_enabled() -> bool:
	"""Test-only methods exist only on sites that may run tests (``allow_tests``); never in production."""
	return bool(frappe.conf.get("allow_tests"))


def _resolve(method: str) -> tuple[Callable[..., Any], MethodSpec]:
	"""Only a missing/invalid target is ``unknown_method``: ``frappe.get_attr`` (v16.56.0) raises
	``AppNotInstalledError``, ``ImportError`` (``ModuleNotFoundError``), ``ValueError`` (empty module
	name) or ``AttributeError`` for those. Any other failure (e.g. a database error) propagates to
	:func:`enforce`, which answers the sanitized 500 ``internal_error``."""
	try:
		fn = frappe.get_attr(method)
	except AttributeError, ImportError, ValueError, frappe.AppNotInstalledError:
		raise NotFound("unknown_method") from None
	spec = REGISTRY.get(fn)
	if spec is None:
		raise NotFound("unknown_method")
	return fn, spec


def _is_run_doc_method_alias(name: str) -> bool:
	"""Whether an RPC name resolves, the way Frappe resolves it (``override_whitelisted_methods`` first, then
	``frappe.get_attr``; ``handler.py:59-66``), to the document-method runner: the v1 handler function or the v2 route
	function. Catches a re-export of the function under another name that the known spellings do not list. A name that
	does not resolve is not an alias (Frappe fails it too). The app is checked first: ``frappe.get_attr`` of a name of an
	uninstalled app would leave a message in the request."""
	try:
		target = frappe.override_whitelisted_method(name)
		if "." not in target:
			# The handler resolves a bare name from its own globals (`handler.py:get_attr`): only the runner's spellings.
			return target in http_verbs.RUN_DOC_METHOD_NAMES
		if target.split(".", 1)[0] not in frappe.get_installed_apps():
			return False
		resolved = frappe.get_attr(target)
		handler = importlib.import_module("frappe.handler")
		v2 = importlib.import_module("frappe.api.v2")
		return resolved is handler.run_doc_method or resolved is v2.run_doc_method
	except Exception:
		return False


def refuse_query_doc_methods(req: AIRequest | None) -> None:
	"""I6b (council D1; PR #49 round 5): Frappe v16.65 runs document methods through several routes
	(``api/v1.py:33, 75, 153``, ``api/v2.py:31, 313, 326``, the legacy ``cmd`` form value of ``app.py:122``) and
	``QUERY`` reaches them as POST does while being CSRF-"safe" (``auth.py:28``). The method Frappe will execute is
	resolved the way Frappe resolves it (``http_verbs.runs_doc_method``: ``cmd`` wins on any path, every spelling of
	``run_doc_method`` is one identity), not by matching a URL, and then:

	* a document method that names a PROTECTED doctype anywhere (every candidate target of the request, never just the
	  first: a decoy doctype key cannot shadow the real document) is refused for every verb, and audited naming the
	  protected record;
	* a QUERY document method by a cookie session must carry the session's CSRF token, as a POST must.

	Other requests (lists, counts, reads) keep Frappe's own checks. Nothing here is more permissive than before."""
	request = frappe.request
	method = getattr(request, "method", None)
	path = getattr(request, "path", "") or ""
	form_dict = getattr(frappe.local, "form_dict", None)
	if not http_verbs.runs_doc_method(method, path, form_dict, alias=_is_run_doc_method_alias):
		return
	if protected := _protected_document_target(path, form_dict):
		# Named explicitly: the audit row (after_request) must name the protected record, never a decoy.
		record_denial(
			protected[0], protected[1], result_code="permission_denied", reason="native_permission_layer"
		)
		raise frappe.PermissionError("Not permitted")
	refuse_insights_row_doc_methods(
		path, form_dict
	)  # Option C-M: Insights row methods run as document methods
	if (method or "").upper() != http_verbs.QUERY_VERB:
		return
	# Decided from the session, not from the header: Frappe ignores an ``Authorization`` value that is not
	# ``<scheme> <token>`` and keeps the cookie session (``auth.py:645-657``), so a junk header must not hide it.
	cookie_session = _is_cookie_session()
	if not http_verbs.query_doc_method_needs_csrf(
		method, path, cookie_session=cookie_session, form_dict=form_dict, alias=_is_run_doc_method_alias
	):
		return
	expected = str((frappe.session.data or {}).get("csrf_token") or "")
	presented = str(frappe.get_request_header(CSRF_HEADER_NAME) or "")
	# Bytes, not str: compare_digest raises on non-ASCII str, and the header is client-supplied.
	if not expected or not hmac.compare_digest(expected.encode(), presented.encode()):
		raise frappe.PermissionError("Not permitted")


def _document_method_names(path: str, form_dict: Any) -> list[Any]:
	"""EVERY method name a document-method request carries, raw: the form ``method`` (v1 and v2 ``run_doc_method``,
	``runserverobj``) and ``run_method`` (the resource routes, ``api/v1.py:75``, ``api/v2.py:225``), and the segment of a
	v2 ``/document/<dt>/<dn>/method/<m>`` path, raw and percent-decoded. A key that is present with an unusable value is kept
	(the caller fails closed on it); an absent key is not a name."""
	names: list[Any] = []
	if isinstance(form_dict, dict):
		names.extend(form_dict[key] for key in ("method", "run_method") if key in form_dict)
	if http_verbs.V2_DOCUMENT_METHOD_ROUTE_RE.fullmatch(path):
		segment = path.rstrip("/").rsplit("/method/", 1)[-1]
		names.extend((segment, unquote(segment)))
	return names


def refuse_insights_row_doc_methods(path: str, form_dict: Any) -> None:
	"""Option C-M (PR #66 review round 1, F1): ``Insights Query v3.execute`` and the other row-returning controller
	methods of the Insights DocTypes are document methods, which Frappe resolves without ``override_whitelisted_methods``.
	Called only for a request that runs a document method (:func:`refuse_query_doc_methods`). Every candidate DocType of the
	request is looked at, as for the protected DocTypes, so a decoy key cannot hide the real one; nothing is imported unless
	an Insights DocType is named (``upstream_guard.check_insights_doc_methods``)."""
	candidates = _path_targets(path)
	candidates.extend(_form_targets(form_dict))
	doctypes = [doctype for doctype, _name in candidates]
	# A list, not a generator: a generator over ``doctypes`` would read the items ``extend`` appends to it, and never end.
	doctypes.extend([unquote(doctype) for doctype in doctypes if isinstance(doctype, str)])
	from ai_call_center import upstream_guard

	upstream_guard.check_insights_doc_methods(doctypes, _document_method_names(path, form_dict))


def _protected_document_target(path: str, form_dict: Any) -> tuple[str, str | None] | None:
	"""The first PROTECTED document among EVERY candidate target of the request (the path's doctype/name, ``doctype``/
	``dt``/``parent`` with ``name``/``dn``, ``doc``, ``document``, ``docs``, ``data`` as a dict, a list or a JSON string
	of either, MCP arguments), as ``(canonical doctype, name)``, else None. A protected child row reports its parent."""
	candidates = _path_targets(path)
	candidates.extend(_form_targets(form_dict))
	candidates.extend(_single_targets(form_dict))
	for doctype, name in candidates:
		canonical = _protected_name(doctype)
		if canonical:
			return _parent_target(canonical, name)
	return None


def _single_targets(form_dict: Any) -> list[tuple[str | None, str | None]]:
	"""A document argument that is a JSON STRING literal names a Single DocType: ``frappe.parse_json('"AI Settings"')`` is
	the str ``AI Settings``, and ``frappe.get_doc("AI Settings")`` loads that Single (v1 ``run_doc_method`` ``docs``,
	``handler.py:310-311``; v2 ``document``, ``api/v2.py:253-254``). A string that is not valid JSON never reaches
	``get_doc`` (``orjson.loads`` raises), so it is not a candidate. Every key a document can arrive under is read, as in
	``_form_targets``. Only a protected name matters here (a Single's name is its DocType), reported canonically."""
	if not isinstance(form_dict, dict):
		return []
	targets: list[tuple[str | None, str | None]] = []
	for key in ("doc", "document", "docs", "data"):
		value = form_dict.get(key)
		if isinstance(value, str):
			value = _json_value(value)
			if isinstance(value, str) and (canonical := _protected_name(value)):
				targets.append((canonical, canonical))
	return targets


def _protected_name(doctype: Any) -> str | None:
	"""The canonical protected DocType name of ``doctype`` (case and surrounding space folded), or None."""
	if not isinstance(doctype, str):
		return None
	return PROTECTED_BY_FOLDED_NAME.get(doctype.strip().casefold())


def _path_targets(path: str) -> list[tuple[str | None, str | None]]:
	"""The doctype/name a REST path names, raw and percent-decoded once more (a doubly encoded name is a candidate too)."""
	targets: list[tuple[str | None, str | None]] = []
	for pattern in (RESOURCE_PATH_RE, V2_DOCUMENT_PATH_RE):
		if match := pattern.fullmatch(path):
			targets.append((match.group(1), match.group(2)))
			targets.append((unquote(match.group(1)), unquote(match.group(2)) if match.group(2) else None))
	return targets


def _is_cookie_session() -> bool:
	"""Whether the request is authenticated by a login (cookie) session, judged from the session itself: a cookie
	session has a real ``sid``; API-key and OAuth authentication call ``frappe.set_user``, which sets ``sid`` to the
	user name (``frappe/__init__.py:381-391``). The same test as ``staff_sessions.enforce_pending``."""
	user = frappe.session.user or "Guest"
	sid = str(frappe.session.get("sid") or "")
	return user != "Guest" and bool(sid) and sid not in ("Guest", user)


# The Desk CSRF header (management.CSRF_HEADER). Repeated here: management imports boundary, not the reverse.
CSRF_HEADER_NAME = "X-Frappe-CSRF-Token"


def enforce() -> None:
	req = current_request()
	if _has_request():
		decline_non_app_request(req)  # before every early return below
		from ai_call_center import flow_guard, nod_mcp

		nod_mcp.gate()  # Nod MCP allowlist (council 2026-12-07): before the early return below
		flow_guard.refuse_guest_flow_api()  # I2b C11: the guest Flow API is refused for every caller
		flow_guard.gate()  # I2 / R4 C1, C13, C14: Frappe Flow tool callbacks (no-op for every other request)
		refuse_query_doc_methods(req)  # I6b: QUERY document methods are writes (POST rule)
	if req is None:
		return
	if req.route == "mcp":
		# Frappe's MCP transport runs its own checks and answers in JSON-RPC framing; raising here
		# would replace that framing. The request is never authorized (req.spec stays None), so a
		# dispatched covered body is refused by ai_method and after_request audits every outcome.
		req.principal = frappe.session.user or "Guest"
		return
	try:
		req.principal = authenticate(frappe.session.user)
		if is_ai_principal(req.principal):
			try:
				_count_ai_principal_request()
			except frappe.RateLimitExceededError:
				raise RateLimited("ai_principal_rate_limit") from None
		if not req.canonical:
			raise RouteNotSupported("route_alias_rejected")
		_fn, spec = _resolve(req.method)
		if spec.test_only and not test_methods_enabled():
			raise NotFound("test_method_disabled")
		if frappe.request.method not in spec.http_methods:
			raise MethodNotAllowed("http_method_not_allowed")
		req.role = authorize(req.principal, spec)
		_bind_session(req, spec)
		req.spec = spec
	except BoundaryError as error:
		req.error = error
		raise
	except Exception as exc:
		if getattr(exc, "http_status_code", 500) < 500:
			raise  # framework 4xx keep their native mapping (as in ai_method)
		# Unexpected pre-dispatch failure (e.g. Redis down in the throttle): same as in ai_method.
		raise _unexpected_failure(req, exc) from None


def _unexpected_failure(req: AIRequest, exc: BaseException) -> InternalError:
	"""Turn an unexpected exception of a covered request into a 500 ``internal_error``. Frappe's error
	snapshot (request path, Referer, form_dict, exception message) is skipped for every BoundaryError;
	after_request records only the sanitized diagnostic (:func:`_log_diagnostic`) and the audit row."""
	req.error = InternalError("unhandled_exception")
	req.diagnostic = sanitized_traceback(exc)
	return req.error


# --- 3. the decorator ---------------------------------------------------------------------------


@dataclass
class Field:
	parse: Callable[[Any], Any]
	required: bool = False
	default: Any = None


def text(min_len: int, max_len: int, *, required: bool = True) -> Field:
	def parse(value: Any) -> str:
		if not isinstance(value, str):
			raise InvalidRequest("field_type")
		value = value.strip()
		if not min_len <= len(value) <= max_len:
			raise InvalidRequest("field_length")
		return value

	return Field(parse, required=required)


def integer(low: int, high: int, default: int) -> Field:
	def parse(value: Any) -> int:
		if isinstance(value, bool):
			raise InvalidRequest("field_type")
		try:
			number = int(value)
		except TypeError, ValueError:
			raise InvalidRequest("field_type") from None
		if not low <= number <= high:
			raise InvalidRequest("field_range")
		return number

	return Field(parse, default=default)


def offset_cursor() -> Field:
	"""Opaque cursor (urlsafe base64 of ``{"o": <offset>}``)."""

	def parse(value: Any) -> int:
		if not isinstance(value, str) or len(value) > 200:
			raise InvalidRequest("invalid_cursor")
		try:
			offset = json.loads(base64.urlsafe_b64decode(value.encode()).decode())["o"]
		except binascii.Error, ValueError, KeyError, TypeError, UnicodeDecodeError:
			raise InvalidRequest("invalid_cursor") from None
		if not isinstance(offset, int) or isinstance(offset, bool) or not 0 <= offset <= 100_000:
			raise InvalidRequest("invalid_cursor")
		return offset

	return Field(parse, default=0)


def encode_cursor(offset: int) -> str:
	return base64.urlsafe_b64encode(json.dumps({"o": offset}).encode()).decode()


def _refuse_query_string_fields(spec: MethodSpec) -> None:
	"""A ``body_only`` field in the URL query string is refused: the query string reaches ingress access
	logs, and Frappe merges it into ``form_dict``. HTTP requests only (an in-process call has no URL)."""
	args = getattr(getattr(frappe.local, "request", None), "args", None)
	if args is not None and any(name in args for name in spec.body_only):
		raise InvalidRequest("secret_in_query_string")


def _validate_fields(kwargs: dict[str, Any], fields: dict[str, Field]) -> dict[str, Any]:
	unknown = set(kwargs) - set(fields) - TRANSPORT_FIELDS
	if unknown:
		raise InvalidRequest("unknown_field")
	cleaned: dict[str, Any] = {}
	for name, spec in fields.items():
		value = kwargs.get(name)
		if value is None or value == "":
			if spec.required:
				raise InvalidRequest("missing_field")
			cleaned[name] = spec.default
		else:
			cleaned[name] = spec.parse(value)
	return cleaned


@dataclass
class Outcome:
	"""What a covered method body may return instead of a plain ``data`` dict."""

	status: str  # ok | committed | pending | unknown
	data: dict[str, Any]
	operation_id: str | None = None
	http_status: int = 200


def _authorized_request(spec: MethodSpec) -> AIRequest:
	if _has_request():
		req = current_request()
		if req is not None and req.spec is spec:
			if req.route == "flow":
				_use_flow_authorization(req)
			return req
		# Reached through a route the boundary did not authorize (MCP tool call, server script,
		# nested call, ...): refuse and let after_request write the durable audit row.
		if req is None:
			req = AIRequest(
				method=spec.name,
				route="other",
				canonical=False,
				correlation_id=_correlation_id(),
				principal=frappe.session.user or "Guest",
			)
			frappe.local.ai_request = req
		req.error = RouteNotSupported("route_not_authorized")
		raise req.error
	# A Flow background tool job has no request, so it would take this in-process path. It is refused here (I2b C3).
	from ai_call_center import flow_guard

	flow_guard.refuse_flow_job(spec.name)
	# In-process call (bench console, tests): same authentication/authorization, no HTTP concerns.
	req = AIRequest(method=spec.name, route="internal", canonical=True, correlation_id=_correlation_id())
	frappe.local.ai_request = req
	req.principal = authenticate(frappe.session.user)
	req.role = authorize(req.principal, spec)
	_bind_session(req, spec)
	req.spec = spec
	return req


def _use_flow_authorization(req: AIRequest) -> None:
	"""T6 (FLOW-PARITY §1.2): a ``flow`` authorization (minted only by ``flow_guard.gate``, T5) is used once, by the
	principal it was minted for. It must be authorized, ``frappe.session.user`` must equal the principal (Flow's
	``tool_callback`` has set the session owner by the time the method runs), and it must not have been dispatched already.
	Anything else is ``route_not_authorized``. The first use marks it dispatched (single use, SEC-25)."""
	if not req.authorized or frappe.session.user != req.principal or req.extra.get("dispatched"):
		req.error = RouteNotSupported("route_not_authorized")
		raise req.error
	req.extra["dispatched"] = True


def _bind_flow_arguments(req: AIRequest, kwargs: dict[str, Any]) -> None:
	"""T7 (FLOW-PARITY §1.2, §1.2a): on a ``flow`` request, in this order and before the query-string and field checks:
	(1) pop ``idempotency_key``; (2) refuse unless it equals the key the gate validated (both None for an unkeyed row, and
	for a keyed row the validated ``given`` must equal ``req.idempotency_key``); (3) refuse unless the fingerprint of the
	remaining kwargs equals the gate's. Every refusal is ``route_not_authorized``, and the method body does not run."""
	given = kwargs.pop("idempotency_key", None)
	expected = req.idempotency_key
	if expected is None:
		bound = given is None
	else:
		from ai_call_center import journal

		try:
			bound = journal.validate_idempotency_key(given) == expected
		except BoundaryError:
			bound = False
	if bound:
		try:
			bound = flow_args_fp(kwargs) == req.extra.get("args_fp")
		except TypeError, ValueError, RecursionError:
			bound = False
	if not bound:
		raise RouteNotSupported("route_not_authorized")


def _bind_session(req: AIRequest, spec: MethodSpec) -> None:
	"""AI Session binding (SEC-02b): after role authorization, before the method is authorized."""
	if spec.session:
		from ai_call_center import sessions

		sessions.bind_request(req, spec.session, owner_only=spec.runtime_only)


def _commit_inside_boundary() -> None:
	"""Commit-time redaction (SEC-02b): commit a covered request's transaction INSIDE the decorator.

	Frappe v16.56.0 commits in ``frappe.app.sync_database``, which runs in the ``else`` branch of
	``application``'s try statement: a failure there is not handled by ``handle_exception`` and leaves
	the WSGI app with an exception carrying its message. Committing here turns such a failure into the
	boundary's 500 ``internal_error`` (audited, sanitized diagnostic only), whatever its ``Exception`` subclass:
	the decorator maps every exception raised here, framework 4xx and ``BoundaryError`` included, to it
	(a commit failure is never a client error). What it leaves behind depends
	on where it happens: before the SQL COMMIT the request's staged writes roll back; after the SQL
	COMMIT (an exception raised by ``commit()`` after it; Frappe 16.65 logs an ``after_commit`` callback that raises
	instead of raising it, ``database.py:1244-1258``) its committed writes remain, including any success
	audit row the method wrote. Delivering the 500 envelope needs Frappe's following rollback to finish,
	and the ``internal_error`` audit row needs its own transaction to commit (docs/12 §1.5, which also
	states the counts observed in the injected ``start_session`` tests). Frappe's own commit afterwards
	normally finds nothing to write; an exception escaping that later commit, after this function
	returned, is not enveloped by the boundary (no additional failure row). In-process calls (no HTTP
	request) never commit here."""
	if not _has_request():
		return
	from frappe.auth import UNSAFE_HTTP_METHODS

	if frappe.request.method in UNSAFE_HTTP_METHODS or frappe.local.flags.commit:
		frappe.db.commit()


def ai_method(
	*,
	roles: Iterable[str],
	methods: Iterable[str] = ("GET",),
	fields: dict[str, Field] | None = None,
	keyed: bool = False,
	test_only: bool = False,
	session: str | None = None,
	runtime_only: bool = False,
	body_only: Iterable[str] = (),
	human_only: bool = False,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
	"""Whitelist ``fn`` behind the AI boundary. Covered methods must use this, never bare whitelist."""

	def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
		spec = MethodSpec(
			name=f"{fn.__module__}.{fn.__qualname__}",
			roles=tuple(roles),
			http_methods=tuple(m.upper() for m in methods),
			fields=dict(fields or {}),
			keyed=keyed,
			test_only=test_only,
			session=session,
			runtime_only=runtime_only,
			body_only=tuple(body_only),
			human_only=human_only,
		)
		if unknown := sorted(set(spec.body_only) - set(spec.fields)):
			# a typo here would silently disable the query-string refusal: fail at import instead
			raise ValueError(f"{spec.name}: body_only names are not declared fields: {unknown}")

		# No functools.wraps: Frappe must see the (**kwargs) signature so that unknown fields
		# reach us and are rejected instead of being silently dropped by frappe.get_newargs.
		def wrapper(**kwargs: Any) -> dict[str, Any]:
			try:
				req = _authorized_request(spec)
				if req.route == "mcp" and req.idempotency_key is not None:
					# Nod MCP (nod_mcp.gate): the key travels in call_method's arguments and is consumed here,
					# before field validation; the journal reads it from the request (journal.idempotency_key_from_request).
					kwargs.pop("idempotency_key", None)
				elif req.route == "flow":
					# Flow (T7): the authorized arguments are the arguments that run (FLOW-PARITY §1.2a).
					_bind_flow_arguments(req, kwargs)
				_refuse_query_string_fields(spec)
				result = fn(**_validate_fields(kwargs, spec.fields))
			except BoundaryError as error:
				if (current := current_request()) is not None:
					current.error = error  # exact code/reason for after_request's envelope + audit
				raise
			except Exception as exc:
				current = current_request()
				if not _has_request() or current is None or getattr(exc, "http_status_code", 500) < 500:
					if current is not None and current.route == "flow" and current.error is None:
						# Flow (T7, B-2): main re-raises a framework 4xx without recording it. Record a signal with no
						# message, so the callback response is replaced by the code-only error body.
						current.error = BoundaryError("method_error")
					raise  # framework 4xx keep their native mapping; in-process callers see the original
				raise _unexpected_failure(current, exc) from None
			try:
				_commit_inside_boundary()
			except Exception as exc:  # any Exception subclass: a 500 (conditions: docs/12 §1.5)
				current = current_request()
				if current is None:
					raise  # in-process: _commit_inside_boundary never commits, nothing to envelope
				raise _unexpected_failure(current, exc) from None
			if req.route == "flow":
				req.extra["completed"] = (
					True  # T7: the body ran and its transaction committed (B-2 reads this)
				)
			if not isinstance(result, Outcome):
				result = Outcome(status="ok", data=result or {})
			if result.http_status != 200 and _has_request():
				frappe.local.response.http_status_code = result.http_status
			envelope: dict[str, Any] = {"status": result.status, "correlation_id": req.correlation_id}
			if result.operation_id:
				envelope["operation_id"] = result.operation_id
			envelope["data"] = result.data
			return envelope

		wrapper.__name__ = fn.__name__
		wrapper.__qualname__ = fn.__qualname__
		wrapper.__module__ = fn.__module__
		wrapper.__doc__ = fn.__doc__
		whitelisted = frappe.whitelist(methods=list(spec.http_methods))(wrapper)
		REGISTRY[whitelisted] = spec
		return whitelisted

	return decorator


# --- protected records: trusted server-side write path (docs/12 §1.2) ----------------------------


class ProtectedRecordError(frappe.PermissionError):
	"""A write to a protected AI DocType outside the app's trusted server-side write path (HTTP 403)."""


@contextmanager
def trusted_write() -> Iterator[None]:
	"""Mark the app's own journal/audit writes. ``frappe.flags`` is per request and never request input."""
	depth = cint(frappe.flags.get("ai_trusted_write"))
	frappe.flags.ai_trusted_write = depth + 1
	try:
		yield
	finally:
		frappe.flags.ai_trusted_write = depth


def _record_protected_denial(doc: Any, *, result_code: str, reason: str) -> None:
	"""Remember the request's first denial on a protected record; ``after_request`` audits it durably
	whatever the HTTP status (``bulk_update`` and MCP tool calls answer 200 with the error inside)."""
	if doc.get("parenttype") in PROTECTED_DOCTYPES:  # a child row reports its protected parent
		record_denial(doc.parenttype, doc.get("parent"), result_code=result_code, reason=reason)
	else:
		record_denial(doc.doctype, doc.get("name"), result_code=result_code, reason=reason)


def record_denial(
	doctype: str, name: Any, *, result_code: str, reason: str, fields: Iterable[str] | None = None
) -> None:
	"""``fields``: the refused field NAMES (protected-field guards, e.g. Contact), never values."""
	if getattr(frappe.local, "ai_protected_denial", None):
		return
	frappe.local.ai_protected_denial = {
		"doctype": doctype,
		"name": name if isinstance(name, str) else None,
		"result_code": result_code,
		"reason": reason,
		"fields": sorted(fields) if fields else None,
	}


def guard_protected_write(doc: Any, operation: str) -> None:
	"""Called by the protected controllers: refuse insert/update/delete outside :func:`trusted_write`.

	Applies to every user, Administrator included (who has document permissions independent of the
	role table). The refusal is recorded on ``frappe.local`` and audited durably by ``after_request``.
	"""
	if cint(frappe.flags.get("ai_trusted_write")) > 0:
		return
	_record_protected_denial(doc, result_code="protected_record", reason=f"protected_record_{operation}")
	raise ProtectedRecordError(
		f"{doc.doctype} is written only by the ai_call_center server-side journal and audit path."
	)


class ProtectedDocument(Document):
	"""Base controller of the protected AI DocTypes: native permission-layer denials are recorded for
	the durable audit (P9) even where the caller swallows the error (``frappe.client.bulk_update``)."""

	def check_permission(self, permtype: str = "read", permlevel: Any = None) -> None:
		try:
			super().check_permission(permtype, permlevel)
		except frappe.PermissionError:
			_record_protected_denial(self, result_code="permission_denied", reason="native_permission_layer")
			raise

	def validate_share(self, docshare: Any) -> None:
		"""Refuse every ``DocShare`` of a protected record, for every user including Administrator.

		Frappe v16.56.0 honours a DocShare for the recipient's read (``frappe.permissions``) and
		``DocShare.validate`` calls this controller hook (``core/doctype/docshare/docshare.py``) after its
		own share-permission check, which Administrator always passes. No path is exempt, not even
		``trusted_write()``: protected records are never shared."""
		_record_protected_denial(self, result_code="protected_record", reason="protected_record_share")
		raise ProtectedRecordError(f"{self.doctype} records cannot be shared.")


# --- 4. envelope + durable audit (after_request) -----------------------------------------------


def actor_type_for(user: str) -> str:
	"""Audit actor type derived from the principal's User type (e.g. "system_user")."""
	if not user or user == "Guest":
		return "guest"
	return frappe.scrub(frappe.db.get_value("User", user, "user_type") or "unknown")


def log_action(
	*,
	action: str,
	result_code: str,
	outcome: str,
	actor: str | None = None,
	role: str = "",
	reason: str = "",
	target_doctype: str | None = None,
	target_name: str | None = None,
	operation: str | None = None,
	allowed_diff: dict[str, Any] | None = None,
	correlation_id: str | None = None,
	details: dict[str, Any] | None = None,
) -> Any:
	"""Insert one append-only AI Action Log row in the CURRENT transaction (caller decides commit)."""
	actor = actor or frappe.session.user or "Guest"
	doc = frappe.get_doc(
		{
			"doctype": "AI Action Log",
			"actor": actor,
			"actor_type": actor_type_for(actor),
			"role": role,
			"action": action,
			"target_doctype": target_doctype,
			"target_name": target_name,
			"operation": operation,
			"policy_version": POLICY_VERSION,
			"reason": reason,
			"allowed_diff": json.dumps(allowed_diff, sort_keys=True, default=str) if allowed_diff else None,
			"result_code": result_code,
			"outcome": outcome,
			"correlation_id": correlation_id,
			"timestamp": now_datetime(),
			"details": json.dumps(details, sort_keys=True, default=str) if details else None,
		}
	)
	with trusted_write():
		return doc.insert(ignore_permissions=True)


def _framework_error(status: int, req: AIRequest) -> BoundaryError:
	response = frappe.local.response
	exc_type = response.get("exc_type")
	if not exc_type and response.get("errors"):
		exc_type = (response.get("errors") or [{}])[0].get("type")
	cls = _FRAMEWORK_ERRORS.get(exc_type or "") or _STATUS_ERRORS.get(status) or InternalError
	if cls is Unauthenticated or (cls is Forbidden and req.principal in ("", "Guest")):
		if response.get("session_expired"):
			return SessionExpired("session_expired")
		return Unauthenticated("credential_rejected")  # invalid, revoked or disabled: never says which
	if cls is SessionExpired:
		return SessionExpired("session_expired")
	return cls(f"framework_{exc_type or status}")


def _write_envelope(response: Any, error: BoundaryError, correlation_id: str) -> None:
	body = {
		"message": {
			"status": error.status,
			"code": error.code,
			"correlation_id": correlation_id,
			"retryable": error.retryable,
		}
	}
	response.status_code = error.http_status_code
	response.set_data(json.dumps(body))
	response.headers["Content-Type"] = "application/json; charset=utf-8"
	if error.http_status_code == 429:
		response.headers["Retry-After"] = str(RATE_LIMIT_WINDOW_SECONDS)


def sanitized_traceback(exc: BaseException) -> str:
	"""Exception type and stack frames (file, line, function) only: no message, locals or payload."""
	bench = get_bench_path() + "/"
	frames = "".join(
		f'  File "{frame.filename.replace(bench, "")}", line {frame.lineno}, in {frame.name}\n'
		for frame in traceback.extract_tb(exc.__traceback__)
	)
	return f"Traceback (sanitized):\n{frames}{type(exc).__module__}.{type(exc).__qualname__}"


def _log_diagnostic(req: AIRequest, details: dict[str, Any]) -> None:
	"""One ``Error Log`` row with allow-listed fields only (E2E-21).

	Not ``frappe.log_error``: its ``get_error_metadata`` (v16.56.0) copies the request ``path``,
	``referrer`` (Referer header) and ``form_dict`` (query string + body) into ``metadata``. Here every
	Error Log field is set explicitly: ``method`` (title), ``error`` (correlation id, method, sanitized
	traceback), ``metadata`` (the allow-list below), ``trace_id`` (Frappe's server-generated monitor
	id); ``reference_doctype``/``reference_name``/``fingerprint`` stay empty."""
	from frappe.monitor import get_trace_id

	method = method_label(req.method)
	metadata = {
		"type": "http_request",
		"correlation_id": req.correlation_id,
		"method": method,
		"route": req.route,
		"http_method": details.get("http_method"),
		"http_status": details.get("http_status"),
		"exception_type": (req.diagnostic or "").rsplit("\n", 1)[-1],
		"user": req.principal or "Guest",
	}
	frappe.get_doc(
		{
			"doctype": "Error Log",
			"method": f"ai_call_center: unhandled exception in {method}"[:140],
			"error": f"correlation_id: {req.correlation_id}\nmethod: {method}\n{req.diagnostic}",
			"metadata": frappe.as_json(metadata),
			"trace_id": get_trace_id(),
		}
	).insert(ignore_permissions=True)


def _commit_audit(write: Callable[[], Any]) -> bool:
	"""Write an audit row in its own transaction (the failed request was already rolled back); return
	whether that transaction committed."""
	try:
		frappe.db.rollback()
		write()
		frappe.db.commit()
		return True
	except Exception as exc:
		frappe.db.rollback()
		# Type + frames only: an exception message may quote request values (E2E-21).
		frappe.logger("ai_call_center.boundary").error(
			f"durable audit write failed\n{sanitized_traceback(exc)}"
		)
		return False


def throttle_logger() -> Any:
	"""``frappe.logger`` defaults to ERROR; this logger must keep WARNING lines (bench + site log files)."""
	logger = frappe.logger("ai_call_center.boundary", allow_site=True)
	if not logger.isEnabledFor(logging.WARNING):
		logger.setLevel(logging.WARNING)
	return logger


def observe_throttle(req: AIRequest) -> None:
	"""Throttle exception (docs/12 §1.2): each rejection is a site-log line, not an AI Action Log row."""
	throttle_logger().warning(
		{
			"event": "ai_rate_limited",
			"principal": req.principal,
			"method": method_label(req.method),
			"correlation_id": req.correlation_id,
		}
	)


def _classify_rejected_early(response: Any, request: Any) -> AIRequest | None:
	"""Classify a request Frappe rejected inside ``init_request`` before ``before_request`` ran.

	``CSRFTokenError`` (HTTPRequest) and ``DataError`` (malformed JSON in ``make_form_dict``) are raised
	before any ``before_request`` hook, so no request state exists; ``form_dict`` may be unset/empty.
	"""
	if response is None or response.status_code < 400 or request is None:
		return None
	try:
		form_dict = getattr(frappe.local, "form_dict", None) or dict(getattr(request, "args", None) or {})
		req = classify(getattr(request, "path", "") or "", form_dict)
	except Exception:
		frappe.logger("ai_call_center.boundary").exception("late request classification failed")
		return None
	if req is not None:
		frappe.local.ai_request = req
	return req


def after_request(response: Any = None, request: Any = None) -> None:
	try:
		from ai_call_center import flow_guard, nod_mcp

		flow_guard.mask_callback_response(response)  # I10 / G-49: Flow tool results leave with contacts masked
		nod_mcp.shape_tools_list(response)  # a gated principal's tools/list: call_method alone (council 2026-12-08)
		flow_guard.audit_report_read(response)  # I2b: one names-only success row for a report served to Flow
		_after_request(response, request)
	except Exception as exc:
		# Frappe would log this with exc_info (message included); keep type + frames only, and never
		# leave a covered error response in Frappe's native (payload-describing) format.
		frappe.logger("ai_call_center.boundary").error(f"after_request failed\n{sanitized_traceback(exc)}")
		req = current_request()
		if req is not None and req.route not in ("other", "mcp", "flow") and response is not None:
			if response.status_code >= 400:
				_write_envelope(response, InternalError("after_request_failed"), req.correlation_id)


def _after_request(response: Any, request: Any) -> None:
	req = current_request() or _classify_rejected_early(response, request)
	if req is None:
		_audit_native_denial(response, request)
		return
	if response is None:
		return
	response.headers[CORRELATION_HEADER] = req.correlation_id
	if req.route == "mcp" and req.error is None and not req.authorized:
		# A covered MCP call the Nod allowlist did not authorize is never dispatched: refused by the transport
		# before tool dispatch (its own status), or not dispatched at all (tool-argument error, notification) -
		# always audited.
		req.error = _mcp_refusal(response.status_code)
	elif req.route == "mcp" and req.authorized and req.error is None and _native_tool_refused(response):
		# A call the Nod allowlist authorized (a report) that Frappe's own permission layer refused inside the tool
		# result: answered HTTP 200 by the transport, audited as a refusal (nod_mcp).
		req.error = NodMcpRefusal(
			"native_refused", code="forbidden", status=403, correlation_id=req.correlation_id
		)
		# council S5/O-L1: the tool text may be raw framework or database exception text; the client gets only the
		# compact ACC envelope (HTTP 200 and the JSON-RPC framing are kept).
		_envelope_tool_result(response, req.error)
	if (
		req.route == "flow"
		and req.error is None
		and req.extra.get("dispatched")
		and not req.extra.get("completed")
	):
		# Flow (T9, B-2): the method was dispatched and never completed, whatever HTTP status Flow answered with.
		req.error = InternalError("flow_call_not_completed")
	if response.status_code < 400 and req.error is None:
		# X-08: a successful Nod read writes one row; a non-read success writes none
		_audit_nod_read(req, response)
		return
	if req.error is None and response.status_code >= 500 and response.status_code != 503:
		req.error = InternalError("unhandled_exception")
	error = req.error or _framework_error(response.status_code, req)
	# MCP/JSON-RPC keeps its own protocol framing and status (a refused tool call is an HTTP 200 tool
	# result, a pre-dispatch refusal a JSON-RPC error); the refusal is still audited below.
	# ``flow`` keeps the callback framing: ``flow_guard.mask_callback_response`` already built the one code-only error body (T9).
	if req.route not in ("other", "mcp", "flow") and response.status_code >= 400:
		_write_envelope(response, error, req.correlation_id)
	if isinstance(error, RateLimited) or getattr(error, "throttle", False):
		observe_throttle(req)
		return
	details = {
		"route": req.route,
		"http_method": getattr(request, "method", None),
		"http_status": error.http_status_code,
		**{k: v for k, v in req.extra.items() if k not in FLOW_PRIVATE_EXTRA},
	}
	if response.status_code != error.http_status_code:
		details["transport_status"] = response.status_code

	def write() -> None:
		log_action(
			action="mcp_tool_refused" if isinstance(error, NodMcpRefusal) else method_label(req.method)[:140],
			actor=req.principal or "Guest",
			role=req.role,
			result_code=error.code,
			outcome=error.outcome,
			reason=error.reason,
			correlation_id=req.correlation_id,
			details=details,
		)

	audited = _commit_audit(write)
	if req.diagnostic and audited:
		# Own transaction, only once the audit row is committed: a failed Error Log insert cannot undo
		# it, and a request whose audit row failed leaves no diagnostic either.
		_commit_audit(lambda: _log_diagnostic(req, details))


def _audit_nod_read(req: AIRequest, response: Any) -> None:
	"""X-08: the success row of a Nod read. ``nod_read_audit.audit_success`` never raises, so the response is kept."""
	try:
		from ai_call_center import nod_read_audit

		nod_read_audit.audit_success(req, response)
	except Exception as exc:
		frappe.logger("ai_call_center.boundary").error(f"nod read audit failed\n{sanitized_traceback(exc)}")


def _native_tool_refused(response: Any) -> bool:
	"""Whether the MCP transport answered a tool call with an ``isError`` tool result (HTTP 200)."""
	try:
		body = json.loads(response.get_data(as_text=True) or "null")
	except ValueError, TypeError:
		return False
	result = body.get("result") if isinstance(body, dict) else None
	return isinstance(result, dict) and result.get("isError") is True


def _envelope_tool_result(response: Any, error: BoundaryError) -> None:
	"""Replace an ``isError`` tool result's content with the compact ACC envelope (council S5/O-L1). The result is
	rebuilt by Frappe's own protocol helper for the negotiated version, so the latest revision keeps ``resultType`` and
	the server metadata, and the JSON-RPC ``jsonrpc`` and ``id`` members are kept. Only ``content`` and
	``structuredContent`` are replaced or dropped (they may carry the raw exception). Best effort: a body that is not
	a JSON-RPC result is left as the transport sent it."""
	try:
		body = json.loads(response.get_data(as_text=True) or "null")
	except ValueError, TypeError:
		return
	if not isinstance(body, dict) or not isinstance(body.get("result"), dict):
		return
	result = {
		key: value for key, value in body["result"].items() if key not in ("content", "structuredContent")
	}
	result["content"] = [{"type": "text", "text": error.envelope()}]
	result["isError"] = True
	# The transport's own rule: the negotiated revision is the MCP-Protocol-Version header (else the legacy revision).
	version = frappe.get_request_header("MCP-Protocol-Version") or ""
	if version not in protocol.SUPPORTED_VERSIONS:
		version = protocol.LEGACY_VERSION
	response.set_data(json.dumps(protocol.result_envelope(body.get("id"), result, version)))


def _mcp_refusal(status: int) -> BoundaryError:
	if status < 400:
		return RouteNotSupported("route_not_authorized")
	cls = _STATUS_ERRORS.get(status) or (InvalidRequest if status < 500 else InternalError)
	return cls("mcp_transport_refused")


# --- P9: native permission-layer denials on protected DocTypes ----------------------------------


def _json_value(value: Any) -> Any:
	if isinstance(value, str):
		try:
			return json.loads(value)
		except ValueError:
			return None
	return value


def _doc_target(doc: Any) -> tuple[str | None, str | None]:
	"""(doctype, name) of one native client-API document; a child row reports its protected parent."""
	if not isinstance(doc, dict) or not isinstance(doc.get("doctype"), str):
		return None, None
	if doc["doctype"] not in AUDITED_DOCTYPES and doc.get("parenttype") in AUDITED_DOCTYPES:
		parent = doc.get("parent")
		return doc["parenttype"], parent if isinstance(parent, str) else None
	name = doc.get("name") or doc.get("docname")
	return doc["doctype"], name if isinstance(name, str) else None


def _documents(value: Any) -> list[Any]:
	"""The documents a client-API argument carries: a dict, or a list of them, or a JSON string of either
	(``frappe.parse_json`` accepts all of them). No cap: every entry is a candidate target, so a flood of decoys cannot
	push the real document out of view."""
	value = _json_value(value)
	if isinstance(value, list):
		return value
	return [value] if isinstance(value, dict) else []


def _form_targets(form_dict: Any) -> list[tuple[str | None, str | None]]:
	"""EVERY candidate target in the request shapes of Frappe's native client API, in a fixed order: ``doctype``/``dt``/
	``parent`` each with each of ``name``/``dn`` (v1 ``run_doc_method`` reads ``dt``/``dn``), ``doc``
	(``insert``/``save``/``savedocs``), ``document`` (v2 ``/method/run_doc_method``, ``api/v2.py:246``), ``docs`` (v1
	``run_doc_method``: one document; ``insert_many``, ``bulk_update``: lists) and ``data``, each as a dict, a list or a
	JSON string of either, and the MCP argument shapes. Callers that attribute ONE target take the first audited one;
	the document-method refusal looks at all of them (``_protected_document_target``)."""
	if not isinstance(form_dict, dict):
		return []
	targets: list[tuple[str | None, str | None]] = []
	names = [n for n in (form_dict.get("name"), form_dict.get("dn")) if isinstance(n, str) and n]
	for key in ("doctype", "dt", "parent"):
		if isinstance(form_dict.get(key), str):
			targets.extend((form_dict[key], name) for name in names or [None])
	for key in ("doc", "document", "docs", "data"):
		targets.extend(_doc_target(doc) for doc in _documents(form_dict.get(key)))
	targets.append(_mcp_document_target(form_dict))
	# MCP document tools (JSON-RPC ``tools/call``): ``params.arguments`` carries doctype/name (KB-TKT).
	params = form_dict.get("params")
	arguments = params.get("arguments") if isinstance(params, dict) else None
	if isinstance(arguments, dict) and isinstance(arguments.get("doctype"), str):
		name = arguments.get("name")
		targets.append((arguments["doctype"], name if isinstance(name, str) else None))
	return [t for t in targets if t[0]]


def _mcp_document_target(form_dict: dict[str, Any]) -> tuple[str | None, str | None]:
	"""The document named by an MCP ``tools/call`` of a native document tool (``frappe/mcp/tools/
	documents.py``: ``doctype`` + ``name`` arguments), so a refused MCP document request is audited."""
	if form_dict.get("method") != "tools/call" or not isinstance(form_dict.get("params"), dict):
		return None, None
	arguments = form_dict["params"].get("arguments")
	if not isinstance(arguments, dict) or not isinstance(arguments.get("doctype"), str):
		return None, None
	name = arguments.get("name")
	return arguments["doctype"], name if isinstance(name, str) else None


def _native_target(request: Any) -> tuple[str | None, str | None]:
	"""The first protected target of a native request (resource path first, then form shapes)."""
	path = getattr(request, "path", "") or ""
	for pattern in (RESOURCE_PATH_RE, V2_DOCUMENT_PATH_RE):
		if match := pattern.fullmatch(path):
			return unquote(match.group(1)), unquote(match.group(2)) if match.group(2) else None
	form_dict = getattr(frappe.local, "form_dict", None)
	if (match := METHOD_PATH_RE.fullmatch(path)) and isinstance(form_dict, dict):
		if audited := NATIVE_AUDITED_METHODS.get(match.group(2).split("/")[0]):
			name = form_dict.get(audited[1]) if audited[1] else None
			return audited[0], name if isinstance(name, str) else None
	targets = _form_targets(form_dict)
	protected = [t for t in targets if t[0] in AUDITED_DOCTYPES]
	return (protected or targets or [(None, None)])[0]


def _parent_target(doctype: str | None, name: str | None) -> tuple[str | None, str | None]:
	"""An existing protected child row reports its protected parent (e.g. a refused child-row delete:
	``frappe.client.delete_doc`` checks the parent, and Frappe's ``handle_does_not_exist_error`` turns
	the resulting DoesNotExistError into a 403 because child DocTypes have no doctype-level read).
	Rows of native child DocTypes (e.g. ``Contact Email``) report an audited parent the same way."""
	if doctype in PROTECTED_DOCTYPES and name and frappe.get_meta(doctype).istable:
		row = frappe.db.get_value(doctype, name, ["parenttype", "parent"])
		if row and row[0] in PROTECTED_DOCTYPES:
			return row[0], row[1]
	elif doctype and name and frappe.db.get_value("DocType", doctype, "istable"):
		row = frappe.db.get_value(doctype, name, ["parenttype", "parent"])
		if row and row[0] in NATIVE_AUDITED_DOCTYPES:
			return row[0], row[1]
	return doctype, name


# ToDo and Comment name the record they reference in their own fields. Their own DocTypes are not audited, so a
# denial of either is attributed to the referenced record when that record is audited (the refusal is unchanged).
REFERENCE_FIELDS: dict[str, tuple[str, str]] = {
	"ToDo": ("reference_type", "reference_name"),
	"Comment": ("reference_doctype", "reference_name"),
}
# Native RPC methods whose ``doc`` argument (a JSON string or a dict) is the document they write -> whether it may
# name an existing row (v16.56.0): ``frappe.client.insert`` always creates; ``frappe.client.save`` and
# ``frappe.desk.form.save.savedocs`` run ``Document.save()``, which inserts a new document and updates an
# existing one. ``insert_many`` takes a list: not attributed.
DOC_RPC_METHODS: dict[str, bool] = {
	"frappe.client.insert": False,
	"frappe.client.save": True,
	"frappe.desk.form.save.savedocs": True,
}
# The Desk comment box (``frappe.desk.form.utils.add_comment``, v16.56.0): it creates a ``Comment`` from its own
# ``reference_doctype`` / ``reference_name`` form args and ignores every other argument. Reachable as ``/api/method/``
# or the legacy ``cmd`` field (``_rpc_method``).
ADD_COMMENT_METHOD = "frappe.desk.form.utils.add_comment"
# Every dotted name that dispatches it: the canonical one and its upstream re-exports, which share its wrapper.
ADD_COMMENT_METHODS = frozenset({ADD_COMMENT_METHOD, *REEXPORTS["ai_call_center.desk_guard.add_comment"]})
# The REST create routes (v16.56.0 ``api/v1.py`` and ``api/v2.py``: POST on the bare collection only; both rules are
# registered with ``strict_slashes=False``, so one optional trailing slash is the same route).
V1_CREATE_PATH_RE = re.compile(r"/api(?:/v1)?/resource/([^/]+)/?")
V2_CREATE_PATH_RE = re.compile(r"/api/v2/document/([^/]+)/?")


def _rpc_method(form_dict: dict[str, Any], path: str) -> str | None:
	"""The method an ``/api`` request really calls: the legacy ``cmd`` form field wins over the URL route
	(``frappe/app.py`` dispatches ``form_dict.cmd`` before ``frappe.api.handle``), else the ``/api/method/`` path."""
	cmd = form_dict.get("cmd")
	if cmd:
		return cmd if isinstance(cmd, str) else None
	match = METHOD_PATH_RE.fullmatch(path)
	return match.group(2).split("/")[0] if match else None


def _created_document(request: Any) -> dict[str, Any] | None:
	"""The document a native REST create would insert, read the way Frappe reads it (v16.56.0): a v1
	``POST /api/resource/<doctype>`` takes ``data`` (a JSON string or a dict, else the raw body) before the
	top-level fields (``api/v1.py`` ``get_request_form_data``); a v2 ``POST /api/v2/document/<doctype>`` takes the
	top-level fields only. None for any other request (a v2 ``doctype`` path creates nothing) or a malformed one."""
	form_dict = getattr(frappe.local, "form_dict", None)
	path = getattr(request, "path", "") or ""
	if not isinstance(form_dict, dict) or getattr(request, "method", None) != "POST" or form_dict.get("cmd"):
		return None
	if V2_CREATE_PATH_RE.fullmatch(path):
		return form_dict
	if V1_CREATE_PATH_RE.fullmatch(path):
		try:
			data = form_dict.get("data")
			if data is None:
				data = frappe.safe_decode(request.get_data())
			parsed = frappe.parse_json(data)
		except ValueError, TypeError:
			parsed = form_dict
		return parsed if isinstance(parsed, dict) else None
	return None


def _resolve_reference(
	doctype: str | None, name: str | None, request: Any
) -> tuple[tuple[str, str] | None, bool]:
	"""``(audited record or None, recognized)``. ``recognized`` is True when the effective document was resolved
	for a ToDo/Comment (a REST create's body, the ``doc`` of ``frappe.client.insert`` / ``save`` / ``savedocs``,
	the form args of ``frappe.desk.form.utils.add_comment``, or the stored row of a save of an existing one): Frappe
	reads only that document and ignores every outer argument, so a recognized request without an audited reference
	names nothing and the caller must NOT fall
	back to the outer ``doctype``/``name`` (a decoy). An unhandled shape returns ``(None, False)`` and keeps the
	caller's fallback. A REST create reads the reference from the document it
	would insert (``_created_document``). ``frappe.client.insert``, ``frappe.client.save`` and ``savedocs`` (the
	effective method, ``_rpc_method``) read the target from their own ``doc`` and ignore every other argument: a
	save naming an existing row uses that row's STORED reference (the submitted one cannot redirect it); a new
	document (no name, a ``new-...`` placeholder or an unknown name) and an insert use the submitted one. GET/PUT/
	DELETE by name read the stored row. A request naming no audited record (a list read, ``insert_many``, a
	create without a reference) names nothing. Only for an authenticated session: a Guest request is checked
	first and adds no parsing, lookup or audit row. Never raises on malformed input."""
	if frappe.session.user in (None, "", "Guest"):
		return None, False
	form_dict = getattr(frappe.local, "form_dict", None)
	document: dict[str, Any] | None = None
	method = (
		_rpc_method(form_dict, getattr(request, "path", "") or "") if isinstance(form_dict, dict) else None
	)
	if method in ADD_COMMENT_METHODS and isinstance(form_dict, dict):
		# Always a new Comment, whose reference is the form args (no stored row, no outer fallback).
		document = {
			"doctype": "Comment",
			"reference_doctype": form_dict.get("reference_doctype"),
			"reference_name": form_dict.get("reference_name"),
		}
		doctype, name = "Comment", None
	elif method in DOC_RPC_METHODS and isinstance(form_dict, dict):
		document = _json_value(form_dict.get("doc"))
		if not isinstance(document, dict) or not isinstance(document.get("doctype"), str):
			return None, False
		doctype = document["doctype"]
		saved = document.get("name") if DOC_RPC_METHODS[method] else None
		name = saved if isinstance(saved, str) and not saved.startswith("new-") else None
	fields = REFERENCE_FIELDS.get(doctype or "")
	if fields is None or doctype is None:
		return None, False
	if document is None:
		document = _created_document(request)
	row = frappe.db.get_value(doctype, name, list(fields)) if name else None
	if row:
		ref: tuple[Any, Any] | None = (row[0], row[1])
	elif document is not None:
		ref = (document.get(fields[0]), document.get(fields[1]))
	else:
		return None, False
	recognized = document is not None
	if ref and isinstance(ref[0], str) and ref[0] in AUDITED_DOCTYPES and isinstance(ref[1], str) and ref[1]:
		return (ref[0], ref[1]), recognized
	return None, recognized


def _referenced_target(doctype: str | None, name: str | None, request: Any) -> tuple[str, str] | None:
	"""The audited record a ToDo/Comment request names (see ``_resolve_reference``), or None."""
	return _resolve_reference(doctype, name, request)[0]


def _audit_native_denial(response: Any, request: Any) -> None:
	if response is None:
		return
	# A protected record refused a write outside the trusted path or failed a document permission
	# check (any status: bulk_update and MCP tool calls answer 200 with the error inside the body).
	refused = getattr(frappe.local, "ai_protected_denial", None)
	fields = None
	if refused:
		doctype, name = refused["doctype"], refused["name"]
		reason, result_code = refused["reason"], refused["result_code"]
		fields = refused.get("fields")
	elif response.status_code == 403:
		doctype, name = _parent_target(*_native_target(request))
		referenced, recognized = _resolve_reference(doctype, name, request)
		if referenced:
			doctype, name = referenced
		elif recognized:
			# A recognized ToDo/Comment document request with no audited reference names nothing: the outer
			# ``doctype``/``name`` arguments are ignored by Frappe and must not attribute it (a decoy).
			return
		reason, result_code = "native_permission_layer", "permission_denied"
	else:
		return
	if doctype not in AUDITED_DOCTYPES:
		return
	details = {
		"http_method": getattr(request, "method", None),
		"path": (getattr(request, "path", "") or "")[:200],
		"http_status": response.status_code,
	}
	if fields:
		details["fields"] = fields  # field NAMES only (protected-field guards), never values
	user = frappe.session.user or "Guest"
	correlation_id = _correlation_id()
	_commit_audit(
		lambda: log_action(
			action="native_request",
			actor=user,
			result_code=result_code,
			outcome="denied",
			reason=reason,
			target_doctype=doctype,
			target_name=(name or "")[:140] or None,
			correlation_id=correlation_id,
			details=details,
		)
	)
