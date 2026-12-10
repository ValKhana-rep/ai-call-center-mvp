"""Contact masking for Frappe Flow tool results (I10; Gate A G-49 / R16 parity with LEAK-01).

Flow sends every tool result to the model provider. ``ticket_detail``, the ``request_action`` echo and the three ACC
reports can carry phone numbers and e-mail addresses. This module masks them on the server, in the Flow callback
response, so a result leaves ACC masked whatever the tool returned and whatever a prompt says.

Pure: no ``frappe`` import, so the root suite runs it. ``flow_guard.mask_callback_response`` (run from
``boundary.after_request``) applies :func:`mask_callback_body` to every Flow harness callback response.

* Strength: :func:`ai_call_center.call_redaction.redact_contact_strict` (L-MASK-1 separators, NFKC, format characters
  removed). It is stronger than LEAK-01's ``redact_contact``; LEAK-01 itself is unchanged.
* Structure: a JSON tool result (``content`` is ``json.dumps`` text) is masked as data, value by value, keys included,
  so an escaped non-ASCII digit or dash cannot hide a number from the matcher.
* Exact-datetime keys (B-1): the value under a ``version`` or ``expected_version`` key is an optimistic-lock datetime
  that the model must echo back (``request_action``), and it is not a contact. It is kept when it fully matches a
  datetime and replaced whole by :data:`WITHHELD` when it does not (so ``"<datetime> 876 555 0199"`` is never partly
  masked and never leaks). Any other key is masked as before.
* Subject key (C-2): the value under the exact key ``subject``, at any depth, becomes :data:`SUBJECT_WITHHELD`. The
  tools return the placeholder at the source; this is the second check behind them.
* Errors (B-2): a Flow callback error leaves as :func:`error_body` (a code and a correlation id, nothing else), never
  as the raw exception text. :func:`has_error_signal` classifies a parsed body; ``flow_guard`` adds the request signals.
* Fail closed: a body that cannot be masked, for any reason, is replaced by a fixed error body, never sent unmasked.
"""

from __future__ import annotations

import datetime
import json
import re
import unicodedata
from collections.abc import Iterable
from typing import Any

from ai_call_center import call_redaction

FAILED_CONTENT = json.dumps({"error": "flow_output_masking_failed"})
FAILED_BODY = json.dumps({"message": {"content": FAILED_CONTENT, "is_error": True}}).encode("utf-8")
_PARSE_ERRORS = (ValueError, TypeError, RecursionError)

WITHHELD = "[withheld]"
SUBJECT_WITHHELD = "[subject withheld]"
SUBJECT_KEY = "subject"
VERSION_KEYS = frozenset({"version", "expected_version"})
# An exact datetime, as Frappe stores ``modified`` (``YYYY-MM-DD HH:MM:SS`` with optional microseconds). ASCII digits only,
# and matched with ``fullmatch``: a trailing newline or any appended text does not match.
_EXACT_DATETIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?")

# Framework error fields (frappe.app / frappe.handler responses): any of these in a body marks it as an error body.
ERROR_MARKERS = frozenset({"exc", "exc_type", "_exc_source", "_server_messages", "_error_message", "_debug_messages"})
DEFAULT_ERROR_CODE = "tool_error"
_SAFE_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SAFE_CORRELATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{7,127}")


def _is_exact_datetime(item: Any) -> bool:
	"""``item`` is a datetime as Frappe stores it: the exact shape, and a real calendar date and time (so ``0876-55-50 19:90:00``,
	which has the shape, is not a datetime and is not kept: Opus review of PR #55, N-1)."""
	if not isinstance(item, str) or not _EXACT_DATETIME.fullmatch(item):
		return False
	try:
		datetime.datetime.strptime(item[:19], "%Y-%m-%d %H:%M:%S")  # noqa: DTZ007 (a check of the form, no time zone)
	except ValueError:
		return False
	return True


def _keyed_value(key: Any, item: Any) -> tuple[Any, int]:
	"""The masked value under one dict key, with the key rules applied: ``subject`` and the datetime keys."""
	if key == SUBJECT_KEY:
		return SUBJECT_WITHHELD, 0 if item == SUBJECT_WITHHELD else 1
	if key in VERSION_KEYS:
		if item is None:
			return None, 0  # nothing to leak: an absent version stays absent
		if _is_exact_datetime(item):
			return item, 0
		return WITHHELD, 1  # a malformed value (any type) is replaced whole, never partly masked
	return mask_value(item)


def mask_value(value: Any) -> tuple[Any, int]:
	"""Mask every string in a JSON-like value (keys too). Returns ``(masked value, replacements)``."""
	if isinstance(value, str):
		return call_redaction.redact_contact_strict(value)
	if isinstance(value, list):
		items = [mask_value(item) for item in value]
		return [masked for masked, _ in items], sum(count for _, count in items)
	if isinstance(value, dict):
		total = 0
		out: dict[Any, Any] = {}
		for key, item in value.items():
			masked_key, key_count = mask_value(key) if isinstance(key, str) else (key, 0)
			masked_item, item_count = _keyed_value(key, item)
			out[masked_key] = masked_item
			total += key_count + item_count
		return out, total
	return value, 0


def mask_content(content: Any) -> tuple[Any, int]:
	"""A tool result carried as text. A JSON object or array is masked as data and re-encoded; any other text is
	masked as text."""
	if not isinstance(content, str):
		return mask_value(content)
	try:
		parsed = json.loads(content)
	except _PARSE_ERRORS:
		return call_redaction.redact_contact_strict(content)
	if isinstance(parsed, (dict, list)):
		masked, count = mask_value(parsed)
		return json.dumps(masked, default=str), count
	return call_redaction.redact_contact_strict(content)


def _mask_message(message: dict[str, Any]) -> tuple[dict[str, Any], int]:
	total = 0
	out: dict[str, Any] = {}
	for key, value in message.items():
		masked, count = mask_content(value) if key == "content" else _keyed_value(key, value)
		out[key] = masked
		total += count
	return out, total


def mask_callback_payload(parsed: Any) -> tuple[Any, int]:
	"""The masked callback body and the number of replacements. The ``message`` of a Frappe whitelisted reply holds the
	tool result (``content``, ``is_error``, prompts); everything else in the body is masked as data too."""
	if isinstance(parsed, dict) and isinstance(parsed.get("message"), dict):
		message, count = _mask_message(parsed["message"])
		rest = {key: value for key, value in parsed.items() if key != "message"}
		rest_masked, rest_count = mask_value(rest)
		return {**rest_masked, "message": message}, count + rest_count
	return mask_value(parsed)


def mask_callback_body(body: bytes | str | None) -> tuple[bytes, int]:
	"""The masked response body (UTF-8 JSON) and the number of replacements. Fails closed to :data:`FAILED_BODY` on ANY
	exception, not only a parse error (MSK-11): a masker that raised is never a reason to send the body as it was."""
	try:
		parsed = json.loads(body or b"null")
		masked, count = mask_callback_payload(parsed)
		return json.dumps(masked, default=str).encode("utf-8"), count
	except Exception:
		return FAILED_BODY, 0


def has_error_signal(parsed: Any, status: int | None = None) -> bool:
	"""Whether a Flow callback response is an error, by what the response itself says (B-2): HTTP status 400 or more,
	``is_error`` true (top level or in ``message``), or any framework error field (:data:`ERROR_MARKERS`) at the top level or
	inside ``message``. ``flow_guard`` adds the signals that come from the request, not the body."""
	if isinstance(status, int) and not isinstance(status, bool) and status >= 400:
		return True
	containers = [parsed]
	if isinstance(parsed, dict) and isinstance(parsed.get("message"), dict):
		containers.append(parsed["message"])
	for container in containers:
		if not isinstance(container, dict):
			continue
		if container.get("is_error") or ERROR_MARKERS & container.keys():
			return True
	return False


def error_body(code: Any = None, correlation_id: Any = None) -> bytes:
	"""The one code-only error body of a Flow callback (B-2), built from scratch, in one wire format::

	    {"message": {"content": "{\"code\":\"<code>\",\"correlation_id\":\"<id>\"}", "is_error": true}}

	No other key. A ``code`` that is not a short snake_case token becomes :data:`DEFAULT_ERROR_CODE`, and a correlation id
	that is not a plain identifier becomes empty, so neither can carry text from an exception."""
	safe_code = code if isinstance(code, str) and _SAFE_CODE.fullmatch(code) else DEFAULT_ERROR_CODE
	safe_id = correlation_id if isinstance(correlation_id, str) and _SAFE_CORRELATION.fullmatch(correlation_id) else ""
	content = json.dumps({"code": safe_code, "correlation_id": safe_id}, separators=(",", ":"))
	return json.dumps({"message": {"content": content, "is_error": True}}, separators=(",", ":")).encode("utf-8")


# --- own-scope name matching (T19, FLOW-PARITY-DESIGN §2.3 Option 1R) ------------------------------------------------
# A pure matcher over names the caller already may know (built by ``flow_names``). It never rewrites: the caller refuses
# the turn on a match. Normalisation is the masker's (NFKC, format characters removed), then casefold and accent stripping.
# What it matches, and what it cannot (misspellings, nicknames, initials, other scripts, lowercase single names, names of
# fewer than 3 letters), is stated in §2.3; the tests record each as a residual.

NAME_MIN_LETTERS = 3  # a single name token needs at least this many letters
NAME_MAX_NGRAM = 4  # a full name is matched as at most four consecutive words (longer names: their first four)
_NAME_TOKEN = re.compile(r"[^\W_]+")


def _name_prepared(text: str) -> str:
	"""``text`` with every Unicode format character (category Cf) removed and NFKC-normalised (the masker's rule)."""
	kept = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
	return unicodedata.normalize("NFKC", kept)


def _name_fold(token: str) -> str:
	"""Casefolded token without accents (``José`` = ``jose``)."""
	decomposed = unicodedata.normalize("NFKD", token.casefold())
	return unicodedata.normalize("NFC", "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn"))


def name_tokens(text: str) -> list[tuple[str, bool]]:
	"""The words of ``text`` as ``(folded word, typed with an initial capital)``, in order."""
	return [
		(_name_fold(match.group(0)), match.group(0)[:1].isupper())
		for match in _NAME_TOKEN.finditer(_name_prepared(text))
	]


class NameMatcher:
	"""A set of normalised names and the one question ``matches(text)``.

	* A name of two or more words is matched as a run of those words in the text, in any case (word-bounded: ``Ann`` is not
	  in ``Annual``). Above :data:`NAME_MAX_NGRAM` words a name is keyed by its first four.
	* Every word of a name that has 3 or more letters is also matched alone, but only when the text types it with an
	  initial capital (``Smith``, ``SMITH``; not ``smith``).
	* An empty matcher matches nothing."""

	__slots__ = ("_full", "_single", "_sizes")

	def __init__(self, names: Iterable[str] = ()) -> None:
		full: set[tuple[str, ...]] = set()
		single: set[str] = set()
		for name in names:
			words = [word for word, _capital in name_tokens(name)]
			if not words:
				continue
			if len(words) > 1:
				full.add(tuple(words[:NAME_MAX_NGRAM]))
			single.update(word for word in words if word.isalpha() and len(word) >= NAME_MIN_LETTERS)
		self._full = frozenset(full)
		self._single = frozenset(single)
		self._sizes = tuple(sorted({len(key) for key in full}))

	def __bool__(self) -> bool:
		return bool(self._full or self._single)

	def matches(self, text: str) -> bool:
		words = name_tokens(text)
		if not words:
			return False
		if self._single and any(capital and word in self._single for word, capital in words):
			return True
		if self._full:
			folded = [word for word, _capital in words]
			for size in self._sizes:
				for start in range(len(folded) - size + 1):
					if tuple(folded[start : start + size]) in self._full:
						return True
		return False
