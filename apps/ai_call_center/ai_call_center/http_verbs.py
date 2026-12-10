"""HTTP verb and document-method classification for the ACC boundary, without a Frappe site (I6b, council D1).

Frappe v16.65.0 routes the ``QUERY`` verb to the same document-method handlers as ``POST``:

* ``frappe/api/v1.py:153`` ``/resource/<doctype>/<name>/`` (POST and QUERY) -> ``execute_doc_method``;
* ``frappe/api/v2.py:326`` ``/document/<doctype>/<name>/method/<method>/`` (GET, POST and QUERY);
* ``frappe/api/v2.py:313`` ``/method/run_doc_method`` (GET, POST and QUERY).

Frappe lists ``QUERY`` in ``SAFE_HTTP_METHODS`` (``frappe/auth.py:28``) and not in ``UNSAFE_HTTP_METHODS``
(``frappe/auth.py:29``), so the cookie-session CSRF check skips it. ACC therefore classifies a QUERY *document
method* request as a write, the same as POST. A QUERY that is not a document method is a read, as Frappe maps it
(``frappe/api/v2.py:27`` ``"QUERY": "read"``). Unknown verbs fail closed as writes.

Which requests run a document method is decided by resolving the method Frappe will actually execute, in Frappe's own
order (PR #49 round 5), never by matching one URL spelling:

1. ``OPTIONS`` is answered before any dispatch (``frappe/app.py:119``).
2. A truthy ``cmd`` in the form wins on every path (``frappe/app.py:122``, ``frappe.handler.handle``): that name is the
   method, whatever the URL says.
3. Otherwise ``/api/method/<m>`` and ``/api/v1/method/<m>`` run ``<m>`` up to the first ``/`` (``api/v1.py:33``
   ``handle_rpc_call``), and ``/api/v2/method/<m>`` or ``/api/v2/method/<doctype>/<m>`` run ``<m>`` (``api/v2.py:31``).
4. The path-defined document-method routes: v1 ``/resource/<dt>/<name>/`` (POST and QUERY, ``api/v1.py:153``, or GET
   with ``run_method``, ``api/v1.py:75``) and v2 ``/document/<dt>/<name>/method/<m>/`` (``api/v2.py:326``).

The name ``run_doc_method`` has one identity however it is spelled: ``run_doc_method`` (the handler's own global,
``frappe/handler.py:280-290``), ``frappe.handler.run_doc_method`` and, through the caller's ``alias`` predicate, any
dotted name that resolves to the same function (a re-export). An unresolvable ``cmd`` fails closed (a document method).

Pinned Frappe v16.56.0 has no QUERY route at all, so this module changes nothing there.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

READ_VERBS = frozenset({"GET", "HEAD", "OPTIONS"})
WRITE_VERBS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
QUERY_VERB = "QUERY"

# One identity for the document-method runner: the handler's shorthand and dotted names (``frappe/handler.py:85``
# skips the whitelist check for exactly this function) and its deprecated alias (``handler.py:361``).
RUN_DOC_METHOD_NAMES = frozenset(
	{
		"run_doc_method",
		"frappe.handler.run_doc_method",
		"runserverobj",
		"frappe.handler.runserverobj",
	}
)

# DOTALL on every pattern: a path can carry a decoded newline, and ``.`` must not stop a match.
RPC_PATH_RE = re.compile(r"/api(?:/(v1|v2))?/method/(.*)", re.DOTALL)
# The name segment is broad on purpose: a broader match only ever classifies more requests as document methods.
V1_DOCUMENT_ROUTE_RE = re.compile(r"/api(?:/v1)?/resource/[^/]+/.+", re.DOTALL)
V2_DOCUMENT_METHOD_ROUTE_RE = re.compile(r"/api/v2/document/[^/]+/.+/method/[^/]+/?", re.DOTALL)

# The path-defined document-method shapes (the run_doc_method RPC spellings are resolved by name, not matched).
DOC_METHOD_ROUTES = (V1_DOCUMENT_ROUTE_RE, V2_DOCUMENT_METHOD_ROUTE_RE)

Alias = Callable[[str], bool]


def _is_run_doc_method(name: Any, alias: Alias | None) -> bool:
	"""``name`` is the runner: a known spelling or, through ``alias``, a name (dotted or bare: an ``override_whitelisted_methods``
	entry can map either to the runner) that resolves to the same function.
	A name that is not a string cannot be resolved: fail closed."""
	if not isinstance(name, str):
		return True
	return name in RUN_DOC_METHOD_NAMES or (alias is not None and alias(name))


def rpc_names(path: str | None, form_dict: Mapping[str, Any] | None = None) -> tuple[Any, ...]:
	"""The RPC method name(s) Frappe dispatches for the request, in Frappe's order: a truthy ``cmd`` form value wins on
	any path; otherwise the name taken from an ``/api/.../method/`` path. v1 takes the first path segment
	(``api/v1.py:36``); v2 takes ``/method/<m>`` or ``/method/<doctype>/<m>`` and every segment is returned here, which is
	broader than Frappe and so only ever includes more. Empty when the request is not an RPC call."""
	cmd = form_dict.get("cmd") if isinstance(form_dict, Mapping) else None
	if cmd:
		return (cmd,)
	match = RPC_PATH_RE.fullmatch(path or "")
	if not match:
		return ()
	version, tail = match.groups()
	if version == "v2":
		return tuple(part for part in tail.split("/") if part)
	return (tail.split("/")[0],)


def _runs_doc_method(verb: str, path: str, form_dict: Mapping[str, Any] | None, alias: Alias | None) -> bool:
	"""``verb`` is upper-case, or ``""`` for "any verb" (the path shape alone)."""
	if verb == "OPTIONS":
		return False  # answered by Frappe before any dispatch
	cmd = form_dict.get("cmd") if isinstance(form_dict, Mapping) else None
	if cmd:
		return _is_run_doc_method(cmd, alias)  # ``cmd`` wins on every path: the URL is not consulted
	if any(_is_run_doc_method(name, alias) for name in rpc_names(path)):
		return True
	if V2_DOCUMENT_METHOD_ROUTE_RE.fullmatch(path):
		return True
	if V1_DOCUMENT_ROUTE_RE.fullmatch(path):
		if verb in ("", "POST", QUERY_VERB):
			return True
		# v1 read_doc: a GET carrying ``run_method`` runs a document method (``api/v1.py:75``).
		return verb in ("GET", "HEAD") and isinstance(form_dict, Mapping) and "run_method" in form_dict
	return False


def is_doc_method_route(
	path: str | None, form_dict: Mapping[str, Any] | None = None, *, alias: Alias | None = None
) -> bool:
	"""True when ``path`` (and the form's ``cmd``, which wins) is a route that Frappe may run a document method through,
	for some verb."""
	return _runs_doc_method("", path or "", form_dict, alias)


def runs_doc_method(
	method: str | None,
	path: str | None,
	form_dict: Mapping[str, Any] | None = None,
	*,
	alias: Alias | None = None,
) -> bool:
	"""True when Frappe will run a document method for this request, whatever its verb (``OPTIONS`` never does)."""
	return _runs_doc_method((method or "").upper() or "?", path or "", form_dict, alias)


def is_query_doc_method(
	method: str | None,
	path: str | None,
	form_dict: Mapping[str, Any] | None = None,
	*,
	alias: Alias | None = None,
) -> bool:
	"""A QUERY request that runs a document method (the POST-equivalent case the boundary must treat as a write)."""
	return (method or "").upper() == QUERY_VERB and _runs_doc_method(QUERY_VERB, path or "", form_dict, alias)


def classify(method: str | None, path: str | None, form_dict: Mapping[str, Any] | None = None) -> str:
	"""``"read"`` or ``"write"``. A QUERY document method is ``"write"`` (classified as POST); other QUERY requests
	are reads; unknown verbs are writes (fail closed)."""
	verb = (method or "").upper()
	if verb in READ_VERBS:
		return "read"
	if verb in WRITE_VERBS:
		return "write"
	if verb == QUERY_VERB:
		return "write" if is_doc_method_route(path or "", form_dict) else "read"
	return "write"


def query_doc_method_needs_csrf(
	method: str | None,
	path: str | None,
	*,
	cookie_session: bool,
	form_dict: Mapping[str, Any] | None = None,
	alias: Alias | None = None,
) -> bool:
	"""A QUERY document method authenticated by a Desk cookie session must carry the session's CSRF token, as POST
	does. Token-authenticated callers (API key / OAuth: the session ``sid`` is the user name) are not cookie sessions and
	are not checked here. The caller decides ``cookie_session`` from the session, never from the ``Authorization`` header:
	Frappe ignores a header that is not ``<scheme> <token>`` and keeps the cookie session (``auth.py:645-657``)."""
	return cookie_session and is_query_doc_method(method, path, form_dict, alias=alias)
