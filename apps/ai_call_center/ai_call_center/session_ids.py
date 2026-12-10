"""Stored form of a Desk session ID, tolerant of Frappe versions (I6, Frappe v16.65.0 vs v16.56.0).

Frappe v16.56.0 keeps the raw ``sid`` the client holds in its cookie in ``tabSessions.sid`` and as the ``session``
cache key. Frappe v16.65.0 (``sessions.py:30`` ``hash_sid``, patch ``v16_0.hash_session_ids``) stores
``sha256(sid)`` instead. Every ACC lookup that keys on a session row or on the session cache must use the stored
form of the same sid, or it reads "no such session" (a mass logout, or a NOD-02c approver check that fails closed).

:func:`stored_sid` resolves Frappe's own helper when the installed Frappe has it and returns the raw sid otherwise.
It never invents a hash: a Frappe without ``hash_sid`` stores raw ids, so raw is the stored form there. ``Guest`` and
an empty value pass through unchanged, as Frappe's helper does.

The raw ``sid`` is still what the cookie and ``frappe.session.sid`` carry, so cookie comparisons stay on the raw value.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable

GUEST = "Guest"
_FRAPPE_SESSIONS_MODULE = "frappe.sessions"
_HELPER = "hash_sid"


def upstream_hash_sid() -> Callable[[str], str] | None:
	"""Frappe's ``frappe.sessions.hash_sid`` when the installed Frappe defines it (v16.65.0 and later), else None."""
	sessions = importlib.import_module(_FRAPPE_SESSIONS_MODULE)
	helper = getattr(sessions, _HELPER, None)
	return helper if callable(helper) else None


def stored_sid(sid: str) -> str:
	"""The form ``tabSessions.sid`` and the ``session`` cache key hold for the raw session id ``sid``."""
	if not sid or sid == GUEST:
		return sid
	helper = upstream_hash_sid()
	return helper(sid) if helper is not None else sid
