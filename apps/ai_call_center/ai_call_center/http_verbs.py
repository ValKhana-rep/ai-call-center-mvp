"""HTTP verb classification for the ACC boundary, without a Frappe site (I6b, council D1).

Frappe v16.65.0 routes the ``QUERY`` verb to the same document-method handlers as ``POST``:

* ``frappe/api/v1.py:153`` ``/resource/<doctype>/<name>/`` (POST and QUERY) -> ``execute_doc_method``;
* ``frappe/api/v2.py:326`` ``/document/<doctype>/<name>/method/<method>/`` (GET, POST and QUERY);
* ``frappe/api/v2.py:313`` ``/method/run_doc_method`` (GET, POST and QUERY).

Frappe lists ``QUERY`` in ``SAFE_HTTP_METHODS`` (``frappe/auth.py:28``) and not in ``UNSAFE_HTTP_METHODS``
(``frappe/auth.py:29``), so the cookie-session CSRF check skips it. ACC therefore classifies a QUERY *document
method* request as a write, the same as POST. A QUERY that is not a document method is a read, as Frappe maps it
(``frappe/api/v2.py:27`` ``"QUERY": "read"``). Unknown verbs fail closed as writes.

Pinned Frappe v16.56.0 has no QUERY route at all, so this module changes nothing there.
"""

from __future__ import annotations

import re

READ_VERBS = frozenset({"GET", "HEAD", "OPTIONS"})
WRITE_VERBS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
QUERY_VERB = "QUERY"

# Shapes that Frappe 16.65 dispatches to execute_doc_method (or run_doc_method) when called with QUERY.
# The name segment is broad on purpose: a broader match only ever classifies more requests as writes.
DOC_METHOD_ROUTES = (
	re.compile(r"/api(?:/v1)?/resource/[^/]+/.+"),
	re.compile(r"/api/v2/document/[^/]+/.+/method/[^/]+/?"),
	re.compile(r"/api(?:/v2)?/method/run_doc_method/?"),
)


def is_doc_method_route(path: str) -> bool:
	"""True when ``path`` is a route that Frappe may run a document method through."""
	return any(route.fullmatch(path or "") for route in DOC_METHOD_ROUTES)


def is_query_doc_method(method: str | None, path: str | None) -> bool:
	"""A QUERY request that runs a document method (the POST-equivalent case the boundary must treat as a write)."""
	return (method or "").upper() == QUERY_VERB and is_doc_method_route(path or "")


def classify(method: str | None, path: str | None) -> str:
	"""``"read"`` or ``"write"``. A QUERY document method is ``"write"`` (classified as POST); other QUERY requests
	are reads; unknown verbs are writes (fail closed)."""
	verb = (method or "").upper()
	if verb in READ_VERBS:
		return "read"
	if verb in WRITE_VERBS:
		return "write"
	if verb == QUERY_VERB:
		return "write" if is_doc_method_route(path or "") else "read"
	return "write"


def query_doc_method_needs_csrf(method: str | None, path: str | None, *, cookie_session: bool) -> bool:
	"""A QUERY document method authenticated by a Desk cookie session must carry the session's CSRF token, as POST
	does. Token-authenticated callers (API key / OAuth: the session ``sid`` is the user name) are not cookie sessions and
	are not checked here. The caller decides ``cookie_session`` from the session, never from the ``Authorization`` header:
	Frappe ignores a header that is not ``<scheme> <token>`` and keeps the cookie session (``auth.py:645-657``)."""
	return cookie_session and is_query_doc_method(method, path)
