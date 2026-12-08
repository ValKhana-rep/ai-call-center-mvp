"""Desk launcher URLs (Gate B technical prep): Nod and the staff join page open in a SEPARATE window.

Owner decision 2026-12-06: Nod is never embedded in Desk; a button opens it in its own window. The
URLs come from site config (``acc_nod_launch_url``, ``acc_staff_join_url``, and the optional
``acc_nod_launch_schemes`` list for a desktop custom protocol). They must never carry a credential:
this module refuses userinfo, fragments and any query parameter whose name looks like a secret, so a
handoff token, API key or session id can never be placed in a launch link by configuration.

This module imports nothing from Frappe, so the root test suite exercises it directly. The Desk boot
hook (:mod:`ai_call_center.desk_boot`) is the only caller in the app.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import parse_qsl, urlsplit

CONF_NOD_URL = "acc_nod_launch_url"
CONF_NOD_SCHEMES = "acc_nod_launch_schemes"
CONF_STAFF_JOIN_URL = "acc_staff_join_url"

MAX_URL_LENGTH = 2048
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]{1,31}$")
# Schemes that run code, read local files or load page content: never a launch target.
FORBIDDEN_SCHEMES = frozenset({"javascript", "data", "file", "blob", "vbscript", "about", "ftp"})
# A query parameter whose NAME suggests a credential is refused whatever its value.
SECRET_PARAM_RE = re.compile(r"(?i)(token|secret|passw|pwd|pass|key|grant|handoff|session|sid|auth|cred)")


class LaunchUrlError(ValueError):
	"""A configured launch URL was refused. The message is a rule code; it never echoes the value."""


def _custom_schemes(raw: Any) -> frozenset[str]:
	if raw is None or raw == "":
		return frozenset()
	if not isinstance(raw, (list, tuple)):
		raise LaunchUrlError("schemes_not_a_list")
	schemes: set[str] = set()
	for item in raw:
		if not isinstance(item, str):
			raise LaunchUrlError("scheme_not_a_string")
		scheme = item.strip().lower()
		if not SCHEME_RE.match(scheme) or scheme in FORBIDDEN_SCHEMES or scheme in ("http", "https"):
			raise LaunchUrlError("scheme_not_allowed")
		schemes.add(scheme)
	return frozenset(schemes)


def validate_launch_url(raw: object, *, custom_schemes: Iterable[str] = ()) -> str:
	"""Return the launch URL unchanged when it is safe to open in a separate window, else raise.

	Accepted: ``https://<host>...``; ``http://127.0.0.1`` or ``http://localhost`` (a loopback address is
	a secure context for browsers); or a custom scheme listed in ``custom_schemes`` (a desktop protocol).
	Refused: any other scheme, userinfo (``user:pass@``), a fragment, a control or whitespace character,
	a query parameter whose name looks like a credential, or a URL longer than ``MAX_URL_LENGTH``.
	"""
	if not isinstance(raw, str):
		raise LaunchUrlError("not_a_string")
	url = raw.strip()
	if not url or len(url) > MAX_URL_LENGTH:
		raise LaunchUrlError("length")
	if any(ord(ch) < 33 or ord(ch) == 127 for ch in url):
		raise LaunchUrlError("whitespace_or_control")
	try:
		parts = urlsplit(url)
		hostname = parts.hostname
		_ = parts.port  # raises ValueError for a malformed port
	except ValueError:
		raise LaunchUrlError("malformed") from None
	scheme = parts.scheme.lower()
	if not SCHEME_RE.match(scheme) or scheme in FORBIDDEN_SCHEMES:
		raise LaunchUrlError("scheme_not_allowed")
	if "@" in parts.netloc or parts.username is not None or parts.password is not None:
		raise LaunchUrlError("credentials_in_url")
	if parts.fragment:
		raise LaunchUrlError("fragment_not_allowed")
	for name, _value in parse_qsl(parts.query, keep_blank_values=True):
		if SECRET_PARAM_RE.search(name):
			raise LaunchUrlError("secret_parameter")
	if scheme == "https":
		if not hostname:
			raise LaunchUrlError("host_missing")
	elif scheme == "http":
		if hostname not in LOOPBACK_HOSTS:
			raise LaunchUrlError("http_requires_loopback")
	elif scheme in _custom_schemes(list(custom_schemes)):
		pass  # a configured desktop protocol, e.g. the Nod app's own scheme
	else:
		raise LaunchUrlError("scheme_not_allowed")
	return url


def desk_launchers(conf: Mapping[str, Any]) -> dict[str, Any]:
	"""The launch targets Desk may show, from site config. Missing or refused entries are ``None``.

	Returns ``{"nod": str | None, "staff_join": str | None, "problems": [rule codes]}``. A refused value
	disables only its own button and is reported by rule code, so one bad setting cannot break Desk.
	"""
	problems: list[str] = []
	schemes_raw = conf.get(CONF_NOD_SCHEMES)
	try:
		schemes = _custom_schemes(schemes_raw)
	except LaunchUrlError as exc:
		problems.append(f"{CONF_NOD_SCHEMES}:{exc}")
		schemes = frozenset()
	targets: dict[str, str | None] = {}
	for key, conf_key, allowed in (
		("nod", CONF_NOD_URL, schemes),
		("staff_join", CONF_STAFF_JOIN_URL, frozenset()),
	):
		raw = conf.get(conf_key)
		if raw in (None, ""):
			targets[key] = None
			continue
		try:
			targets[key] = validate_launch_url(raw, custom_schemes=allowed)
		except LaunchUrlError as exc:
			targets[key] = None
			problems.append(f"{conf_key}:{exc}")
	return {"nod": targets["nod"], "staff_join": targets["staff_join"], "problems": problems}
