"""HTTP client for the published Frappe API, stdlib only.

* AI methods: ``/api/method/ai_call_center.api.<module>.<method>`` with Frappe token auth
  (``Authorization: token <key>:<secret>``), the bound session in ``X-AI-Session`` and, for keyed
  methods, ``Idempotency-Key``.
* Native reads (counts, read-back): ``/api/method/frappe.client.*`` with the read-only identity.

Redirects are never followed: ``Authorization`` would travel to a host the endpoint check never saw.
Any 3xx answer is a failure (reported like an unreachable site, never retried).

Dry-run mode never opens a socket: it records ``PlannedCall`` entries and returns ``dry-run``
envelopes. Tests inject a ``Transport`` so the client is exercised with no network.
"""

from __future__ import annotations

import copy
import http.cookiejar
import json
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from http.client import HTTPMessage
from typing import IO, Any, Protocol

from acc_config import Credential
from acc_envelope import Envelope, parse_count, parse_envelope

SESSION_HEADER = "X-AI-Session"
IDEMPOTENCY_HEADER = "Idempotency-Key"
METHOD_PREFIX = "/api/method/"
RESOURCE_PREFIX = "/api/resource/"
V2_DOCUMENT_PREFIX = "/api/v2/document/"
API_PREFIX = "ai_call_center.api."


@dataclass(frozen=True)
class MethodRule:
    """What the published contract says about one method the scripts call."""

    keyed: bool
    http_method: str = "POST"
    session_header: bool = True


# Mirrors ``PUBLISHED_METHODS`` in ``agent/src/receptionist/contract.py`` (docs/12 section 2.1) for
# the methods the acceptance scripts call: keyed or not, HTTP verb, session header.
# ``tests/test_acceptance_client.py`` compares this table with the contract file, so a drift in
# either place fails a test. Keyed methods are refused by the server without an
# ``Idempotency-Key``; ``call``
# refuses to send them without one, and refuses a verb that is not the contract's.
METHOD_RULES: dict[str, MethodRule] = {
    "ping": MethodRule(keyed=False, http_method="GET"),
    "testonly.journal_probe": MethodRule(keyed=True),
    "booking.find_slots": MethodRule(keyed=False, http_method="GET"),
    "booking.get_my_appointments": MethodRule(keyed=False, http_method="GET"),
    "booking.propose_booking": MethodRule(keyed=True),
    "booking.confirm_booking_choice": MethodRule(keyed=False),
    "booking.book": MethodRule(keyed=True),
    "booking.reschedule": MethodRule(keyed=True),
    "booking.cancel": MethodRule(keyed=True),
    "session.start_session": MethodRule(keyed=True, session_header=False),
    "session.end_session": MethodRule(keyed=False),
    "verification.verify_customer": MethodRule(keyed=False),
    "verification.read_verification_token": MethodRule(keyed=False, session_header=False),
    "verification.complete_verification": MethodRule(keyed=True, session_header=False),
    "ticket.create_ticket": MethodRule(keyed=True),
}


def resource_path(doctype: str, name: str | None = None) -> str:
    """``/api/resource/<doctype>[/<name>]`` with each segment percent-encoded.

    Document names carry spaces (``APMT-<customer>-NNNN``) and may carry ``/``, ``#`` or ``?``.
    Build every resource path here, from raw (not already quoted) values.
    """
    segments = [doctype] if name is None else [doctype, name]
    if not all(segments):
        raise ValueError("doctype and document name must not be empty")
    return RESOURCE_PREFIX + "/".join(urllib.parse.quote(part, safe="") for part in segments)


class ReadRefused(RuntimeError):
    """A native read answered with a status other than 200; ``http_status`` says which."""

    def __init__(self, http_status: int) -> None:
        super().__init__(f"read failed with http={http_status}")
        self.http_status = http_status


class ContractError(ValueError):
    """A script tried to send a call the published contract says is malformed."""


def new_key() -> str:
    """A fresh ``Idempotency-Key``. One per logical keyed operation; reuse only to replay it."""
    return str(uuid.uuid4())


def rule_for(method: str) -> MethodRule | None:
    """The contract rule for a full ``ai_call_center.api.<name>`` method, or ``None``."""
    if not method.startswith(API_PREFIX):
        return None
    return METHOD_RULES.get(method[len(API_PREFIX) :])


class Transport(Protocol):
    """Sends one prepared request and returns ``(http_status, body_text)``."""

    def __call__(self, request: urllib.request.Request, timeout: float) -> tuple[int, str]: ...


class RedirectRefused(OSError):
    """The site answered with a 3xx. Redirects are never followed: ``Authorization`` would travel
    with the follow-up request, to a host the endpoint check never saw."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: urllib then raises ``HTTPError`` for the 3xx answer itself."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


def transport_for_opener(opener: urllib.request.OpenerDirector) -> Transport:
    """A transport over ``opener`` that returns the status and body of 2xx, 3xx, 4xx and 5xx."""

    def send(request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        try:
            with opener.open(request, timeout=timeout) as response:
                return int(response.status), response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")

    return send


# The default transport: an opener whose redirect handler follows nothing.
urllib_transport: Transport = transport_for_opener(urllib.request.build_opener(_NoRedirect))
# No-proxy transport: ignores HTTP_PROXY/HTTPS_PROXY env vars so TCP & HTTP hit the same host.
urllib_no_proxy_transport: Transport = transport_for_opener(
    urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
)


def cookie_session_opener() -> urllib.request.OpenerDirector:
    """A fresh opener with its own in-memory cookie jar, no proxy and no redirect following.

    For password-session probes (acc_role_probe). The jar lives only in memory and is never saved.
    """
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar), _NoRedirect
    )


def cookie_session_transport() -> Transport:
    """``transport_for_opener`` over a fresh :func:`cookie_session_opener`."""
    return transport_for_opener(cookie_session_opener())


@dataclass(frozen=True)
class PlannedCall:
    """A call as it would be sent. Headers are summarised, never recorded in full."""

    http_method: str
    method: str
    principal: str
    session_header: bool
    idempotency_key: bool
    parameter_names: tuple[str, ...] = field(default=())


class AcceptanceClient:
    """Calls the published API and returns parsed ``Envelope`` values."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 20.0,
        dry_run: bool = False,
        transport: Transport | None = None,
        no_proxy_transport: Transport | None = None,
    ) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("base_url must be an http(s) URL")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.dry_run = dry_run
        self._transport: Transport = transport or urllib_transport
        self._no_proxy_transport: Transport = (
            no_proxy_transport or transport or urllib_no_proxy_transport
        )
        self._always_no_proxy = False
        # One entry per request sent: True when it took the no-proxy route.
        self.sent_no_proxy: list[bool] = []
        self.planned: list[PlannedCall] = []

    def direct(self) -> AcceptanceClient:
        """A copy whose every request takes the no-proxy route."""
        clone = copy.copy(self)
        clone._always_no_proxy = True
        clone.sent_no_proxy = []
        return clone

    def _send(
        self, request: urllib.request.Request, timeout: float, *, no_proxy: bool = False
    ) -> tuple[int, str]:
        """Send one request. Any 3xx is a failure (``RedirectRefused``, an ``OSError``), so every
        caller treats it like an unreachable site; a redirect is never followed or retried."""
        direct = no_proxy or self._always_no_proxy
        self.sent_no_proxy.append(direct)
        send_fn = self._no_proxy_transport if direct else self._transport
        status, body = send_fn(request, timeout)
        if 300 <= status < 400:
            raise RedirectRefused("the site answered with a redirect")
        return status, body

    def call(
        self,
        method: str,
        *,
        http_method: str,
        principal: Credential | None,
        session_token: str | None = None,
        idempotency_key: str | None = None,
        params: Mapping[str, Any] | None = None,
        timeout: float | None = None,
        no_proxy: bool = False,
    ) -> Envelope:
        """Call ``/api/method/<method>``. GET sends ``params`` as query, POST as a JSON body."""
        verb = http_method.upper()
        if verb not in ("GET", "POST"):
            raise ValueError("http_method must be GET or POST")
        rule = rule_for(method)
        if rule is None:
            raise ContractError(f"{method} is not a published method known to the scripts")
        if verb != rule.http_method:
            raise ContractError(
                f"{method} is a {rule.http_method} method in the contract, not {verb}"
            )
        if rule.keyed and not idempotency_key:
            raise ContractError(f"{method} is keyed and needs an Idempotency-Key")
        if not rule.keyed and idempotency_key:
            raise ContractError(f"{method} is not keyed and must not send an Idempotency-Key")
        if session_token is not None and not rule.session_header:
            raise ContractError(f"{method} takes no X-AI-Session header")
        values: dict[str, Any] = dict(params or {})
        self.planned.append(
            PlannedCall(
                http_method=verb,
                method=method,
                principal=principal.label if principal else "none",
                session_header=session_token is not None,
                idempotency_key=idempotency_key is not None,
                parameter_names=tuple(sorted(values)),
            )
        )
        if self.dry_run:
            return Envelope(http_status=0, status="dry-run")

        url = f"{self.base_url}{METHOD_PREFIX}{method}"
        data: bytes | None = None
        if verb == "GET":
            if values:
                url = f"{url}?{urllib.parse.urlencode(_encode_params(values))}"
        else:
            data = json.dumps(values).encode("utf-8")
        request = urllib.request.Request(url, data=data, method=verb)  # noqa: S310
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if principal is not None:
            request.add_header("Authorization", principal.authorization_header())
        if session_token is not None:
            request.add_header(SESSION_HEADER, session_token)
        if idempotency_key is not None:
            request.add_header(IDEMPOTENCY_HEADER, idempotency_key)

        try:
            status, body = self._send(request, timeout or self.timeout, no_proxy=no_proxy)
        except (urllib.error.URLError, TimeoutError, OSError):
            # Never echo the exception text: it can include the request URL.
            return Envelope(http_status=0, status="transport-error")
        return parse_envelope(status, body)

    def get_message(
        self,
        method: str,
        params: Mapping[str, Any],
        principal: Credential,
    ) -> object:
        """Native read that returns the ``message`` value of a Frappe answer (any JSON type)."""
        self.planned.append(
            PlannedCall("GET", method, principal.label, False, False, tuple(sorted(params)))
        )
        if self.dry_run:
            return None
        query = urllib.parse.urlencode(_encode_params(params))
        url = f"{self.base_url}{METHOD_PREFIX}{method}?{query}"
        request = urllib.request.Request(url, method="GET")  # noqa: S310
        request.add_header("Accept", "application/json")
        request.add_header("Authorization", principal.authorization_header())
        try:
            status, body = self._send(request, self.timeout)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError("read could not reach the site") from exc
        if status != 200:
            raise ReadRefused(status)
        payload: object = json.loads(body)
        return payload.get("message") if isinstance(payload, dict) else None

    def get_document_list(
        self,
        doctype: str,
        params: Mapping[str, Any],
        principal: Credential,
    ) -> object:
        """``GET /api/v2/document/<doctype>`` (read-only list); returns the ``data`` value.

        Unlike ``frappe.client.get_list`` this path never saves user settings (no write on a cold
        cache): ``frappe/api/v2.py`` ``document_list`` builds the query itself.
        """
        if not doctype:
            raise ValueError("doctype must not be empty")
        path = V2_DOCUMENT_PREFIX + urllib.parse.quote(doctype, safe="")
        self.planned.append(
            PlannedCall("GET", path, principal.label, False, False, tuple(sorted(params)))
        )
        if self.dry_run:
            return None
        query = urllib.parse.urlencode(_encode_params(params))
        url = f"{self.base_url}{path}?{query}"
        request = urllib.request.Request(url, method="GET")  # noqa: S310
        request.add_header("Accept", "application/json")
        request.add_header("Authorization", principal.authorization_header())
        try:
            status, body = self._send(request, self.timeout)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError("read could not reach the site") from exc
        if status != 200:
            raise ReadRefused(status)
        payload: object = json.loads(body)
        return payload.get("data") if isinstance(payload, dict) else None

    def get_native(self, path: str, principal: Credential | None) -> tuple[int, str]:
        """Raw native GET with the given identity. ``path`` is already encoded: build resource
        paths with :func:`resource_path`."""
        label = principal.label if principal else "none"
        self.planned.append(PlannedCall("GET", path, label, False, False, ()))
        if self.dry_run:
            return 0, ""
        request = urllib.request.Request(f"{self.base_url}{path}", method="GET")  # noqa: S310
        request.add_header("Accept", "application/json")
        if principal is not None:
            request.add_header("Authorization", principal.authorization_header())
        try:
            return self._send(request, self.timeout)
        except (urllib.error.URLError, TimeoutError, OSError):
            return 0, ""

    def put_native(
        self, path: str, body: Mapping[str, Any], principal: Credential
    ) -> tuple[int, str]:
        """Raw native PUT with a JSON body (for permitted staff resource updates)."""
        self.planned.append(
            PlannedCall("PUT", path, principal.label, False, False, tuple(sorted(body)))
        )
        if self.dry_run:
            return 0, ""
        request = urllib.request.Request(  # noqa: S310
            f"{self.base_url}{path}", data=json.dumps(dict(body)).encode("utf-8"), method="PUT"
        )
        request.add_header("Accept", "application/json")
        request.add_header("Content-Type", "application/json")
        request.add_header("Authorization", principal.authorization_header())
        try:
            return self._send(request, self.timeout)
        except (urllib.error.URLError, TimeoutError, OSError):
            return 0, ""

    def post_native(
        self, path: str, body: Mapping[str, Any], principal: Credential
    ) -> tuple[int, str]:
        """Raw native POST with a JSON body. Used only to prove a write path is refused."""
        self.planned.append(
            PlannedCall("POST", path, principal.label, False, False, tuple(sorted(body)))
        )
        if self.dry_run:
            return 0, ""
        request = urllib.request.Request(  # noqa: S310
            f"{self.base_url}{path}", data=json.dumps(dict(body)).encode("utf-8"), method="POST"
        )
        request.add_header("Accept", "application/json")
        request.add_header("Content-Type", "application/json")
        request.add_header("Authorization", principal.authorization_header())
        try:
            return self._send(request, self.timeout)
        except (urllib.error.URLError, TimeoutError, OSError):
            return 0, ""

    def get_count(
        self, doctype: str, filters: Mapping[str, Any] | list[Any], principal: Credential
    ) -> int:
        """Native count through ``frappe.client.get_count``. Returns the integer."""
        params = {
            "doctype": doctype,
            "filters": json.dumps(filters if isinstance(filters, list) else dict(filters)),
        }
        method = "frappe.client.get_count"
        self.planned.append(
            PlannedCall("GET", method, principal.label, False, False, ("doctype", "filters"))
        )
        if self.dry_run:
            return 0
        url = f"{self.base_url}{METHOD_PREFIX}{method}?{urllib.parse.urlencode(params)}"
        request = urllib.request.Request(url, method="GET")  # noqa: S310
        request.add_header("Accept", "application/json")
        request.add_header("Authorization", principal.authorization_header())
        try:
            status, body = self._send(request, self.timeout)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError("count request could not reach the site") from exc
        return parse_count(status, body)

    def list_names(
        self, doctype: str, filters: Mapping[str, Any] | list[Any], principal: Credential
    ) -> list[str]:
        """Record names matching ``filters`` through ``frappe.client.get_list`` (read-only).

        Fails closed: a listing that reaches the page limit is refused, because a truncated list
        could hide the one row that attribution needs."""
        limit = 1000
        rows = self.get_message(
            "frappe.client.get_list",
            {
                "doctype": doctype,
                "fields": ["name"],
                "filters": filters,
                "limit_page_length": limit,
                "order_by": "name asc",
            },
            principal,
        )
        if not isinstance(rows, list) or not all(
            isinstance(r, dict) and isinstance(r.get("name"), str) for r in rows
        ):
            raise RuntimeError("name listing returned an unexpected shape")
        if len(rows) >= limit:
            raise RuntimeError("name listing reached the page limit; refusing a truncated list")
        return [str(r["name"]) for r in rows]


def _encode_params(values: Mapping[str, Any]) -> dict[str, str]:
    encoded: dict[str, str] = {}
    for key, value in values.items():
        if isinstance(value, bool):
            encoded[key] = "true" if value else "false"
        elif isinstance(value, (dict, list)):
            encoded[key] = json.dumps(value)
        else:
            encoded[key] = str(value)
    return encoded
