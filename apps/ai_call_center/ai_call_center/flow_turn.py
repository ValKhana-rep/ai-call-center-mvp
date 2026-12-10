"""Flow parity T20 (FLOW-PARITY-DESIGN Revision 3.5, §1.2b): the fixed per-method table of the Flow turn guard.

Pure: no ``frappe`` import, so the root suite runs it. :mod:`ai_call_center.flow_guard` (``refuse_flow_session_turn``, the
``before_request`` turn guard) resolves the Flow method a request dispatches and its arguments, then asks
:func:`turn_verdict` what that method may do on a pilot session. The table below is **closed**: it holds every method
whitelisted in Frappe v16.65.0 ``frappe/flow/api/api.py`` (commit ``314dec45``), with the parameter list of its signature.
A method that is not in it, or that cannot be determined, is refused ``flow_turn_unreadable``. TURN-02 pins the table
to the pinned Flow source, so a Frappe upgrade that adds a method or a parameter fails CI instead of being admitted.

Rules (refusal, never a rewrite; fail closed):

* ``run``: ``message`` must be a string; ``attachments`` absent, ``None`` or ``""`` is an empty list, a present value must
  decode strictly (``_parse_attachments``: a list, or a JSON string of one) to a list of strings; any non-empty list is
  ``flow_turn_attachment_refused``. The message is the typed text for T18 (contact data) and T19 (names).
* ``resume``: ``answers`` must be a JSON object (a dict, or a JSON string of one, as ``_parse_answers``), at most
  :data:`ANSWERS_MAX_DEPTH` deep and :data:`ANSWERS_MAX_BYTES` long, with leaves of str, int, float, bool, None, list or
  dict only. Every string key and string value (numbers stringified) is one typed-text leaf. ``approval_seq`` is an
  integer selector, not text.
* ``compact``: admitted with no text check when no ``message``, ``answers`` or ``attachments`` field is present and the
  session is a verified pilot session (the caller passes ``verified``). ``rewind``, ``abort`` and ``cancel_pending``:
  admitted when no content field is present.
* ``screen_result`` is refused; a non-empty ``submit_feedback`` comment is refused; ``set_model`` and
  ``create_session`` refuse any model other than the pinned one (``flow_turn_method_refused``).
* Orchestrator ruling (integrated commit 1, 2026-12-10), the five methods the Council rows do not name: ``set_prefs``,
  ``delete_session`` and ``cleanup_attachments`` carry no model input and are admitted with no text check, like
  ``set_title``; ``unshare_session`` only narrows who can open a session and is admitted; ``set_general_access`` can widen a
  session to every user, which is out of pilot scope, and is refused ``flow_turn_method_refused`` on a pilot session.

The names this module returns are reason codes only. It never logs, stores or raises typed text.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ai_call_center import call_redaction

UNREADABLE = "flow_turn_unreadable"
CONTACT_REFUSED = "flow_turn_contact_refused"
ATTACHMENT_REFUSED = "flow_turn_attachment_refused"
NAME_REFUSED = "flow_turn_name_refused"
METHOD_REFUSED = "flow_turn_method_refused"

# Audit labels (a request-chosen string is never persisted): a method outside the table, and a request that dispatches
# two different Flow API methods (for example a path and an override that disagree).
UNLISTED = "(unlisted)"
AMBIGUOUS = "(ambiguous)"

ANSWERS_MAX_DEPTH = 8  # the top-level object is depth 1
ANSWERS_MAX_BYTES = 64 * 1024
CONTENT_FIELDS = ("message", "answers", "attachments")

# Rules. ``checked`` rows are the ones whose rule can refuse; the others are admitted without reading a field.
READ = "read"  # a read-only endpoint
ADMIT = "admit"  # no model input (stages a file, stores a secret that never reaches the model, sets a title, ...)
RUN = "run"
RESUME = "resume"
COMPACT = "compact"
NO_TEXT = "no_text"
SCREEN = "screen"
FEEDBACK = "feedback"
SET_MODEL = "set_model"
CREATE = "create"
REFUSE = "refuse"  # a method that is never admitted on a pilot session

# How the guard finds the session (or agent) a method addresses.
SCOPE_SESSION = "session"
SCOPE_RUN = "run"  # submit_feedback names a Flow Run, whose session is the session
SCOPE_AGENT = "agent"  # create_session names an agent
SCOPE_NONE = "none"

_ATTACHMENT_FIELD = "attachments"
_SEQ = re.compile(r"[0-9]{1,18}")


@dataclass(frozen=True)
class Row:
	"""One whitelisted Flow API method: its parameter list (from the pinned signature) and its rule."""

	params: tuple[str, ...]
	rule: str
	scope: str = SCOPE_SESSION

	@property
	def checked(self) -> bool:
		return self.rule not in (READ, ADMIT)


@dataclass(frozen=True)
class Verdict:
	"""The table's answer: a refusal ``reason``, or None with the typed-text ``texts`` that T18 and T19 must scan."""

	reason: str | None = None
	texts: tuple[str, ...] = ()


TABLE: dict[str, Row] = {
	"boot": Row((), READ, SCOPE_NONE),
	"is_enabled": Row((), READ, SCOPE_NONE),
	"create_session": Row(("agent", "model", "title", "approval_mode"), CREATE, SCOPE_AGENT),
	"session": Row(("session",), READ),
	"list_sessions": Row(("query", "limit", "before"), READ, SCOPE_NONE),
	"skills": Row(("session", "agent"), READ),
	"run": Row(("session", "message", "attachments"), RUN),
	"resume": Row(("session", "answers", "approval_seq"), RESUME),
	"screen_result": Row(("session", "token", "screen", "error"), SCREEN),
	"save_secret": Row(("session", "call_id", "password"), ADMIT),
	"abort": Row(("session",), NO_TEXT),
	"cancel_pending": Row(("session",), NO_TEXT),
	"rewind": Row(("session", "target_seq"), NO_TEXT),
	"compact": Row(("session",), COMPACT),
	"entries": Row(("session", "since", "path"), READ),
	"system_prompt": Row(("session",), READ),
	"set_model": Row(("session", "model"), SET_MODEL),
	"set_title": Row(("session", "title"), ADMIT),
	"set_approval_mode": Row(("session", "mode"), ADMIT),
	"set_prefs": Row(("prefs",), ADMIT, SCOPE_NONE),
	"delete_session": Row(("session",), ADMIT),
	"list_shares": Row(("session",), READ),
	"share_session": Row(("session", "user"), ADMIT),
	"unshare_session": Row(("session", "user"), ADMIT),
	"set_general_access": Row(("session", "access"), REFUSE),
	"find_users": Row(("query",), READ, SCOPE_NONE),
	"sync_session": Row(("session",), READ),
	"submit_feedback": Row(("run_name", "rating", "comment"), FEEDBACK, SCOPE_RUN),
	"attach_file": Row(("file", "model"), ADMIT, SCOPE_NONE),
	"cleanup_attachments": Row(("session", "attachments"), ADMIT),
}


def label(method: str | None) -> str:
	"""The audit label of a method: its name when it is in the table, else :data:`UNLISTED` or :data:`AMBIGUOUS`."""
	if method == AMBIGUOUS:
		return AMBIGUOUS
	return method if isinstance(method, str) and method in TABLE else UNLISTED


def turn_verdict(
	method: str, form: Mapping[str, Any], *, pinned_model: str, verified: bool = False
) -> Verdict:
	"""What the table allows for ``method`` called with ``form`` (the arguments the method receives) on a pilot session.

	``pinned_model`` is the one Flow Model name the pilot may use; ``verified`` says the guard has already recognised the
	session as a verified pilot session (admission, shared-session and principal checks passed). A method outside the
	table, or a ``form`` that is not a mapping, is refused :data:`UNREADABLE`."""
	row = TABLE.get(method)
	if row is None or not isinstance(form, Mapping):
		return Verdict(UNREADABLE)
	rule = row.rule
	if rule == RUN:
		return _run(form)
	if rule == RESUME:
		return _resume(form)
	if rule == COMPACT:
		return Verdict(UNREADABLE) if not verified or _has_content_field(form) else Verdict()
	if rule == NO_TEXT:
		return Verdict(UNREADABLE) if _has_content_field(form) else Verdict()
	if rule in (SCREEN, REFUSE):
		return Verdict(METHOD_REFUSED)
	if rule == FEEDBACK:
		return _feedback(form)
	if rule == SET_MODEL:
		return _set_model(form, pinned_model)
	if rule == CREATE:
		return _create_session(form, pinned_model)
	return Verdict()  # READ and ADMIT rows carry no field the guard reads


def _has_content_field(form: Mapping[str, Any]) -> bool:
	"""A typed-content field is present (R35-4, R35-5): a future Flow version cannot slip text through a no-text method."""
	return any(field in form for field in CONTENT_FIELDS)


# --- run ------------------------------------------------------------------------------------------------------------


def attachment_list(raw: Any) -> list[str] | None:
	"""The attachment list of a ``run`` as ``_parse_attachments`` reads it, or None when it is not readable.

	Absent, ``None`` and ``""`` are an empty list. A string must be JSON for a list; the list must hold strings only."""
	if raw is None or (isinstance(raw, str) and raw == ""):
		return []
	value: Any = raw
	if isinstance(raw, str):
		try:
			value = json.loads(raw)
		except (ValueError, RecursionError):
			return None
	if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
		return None
	return list(value)


def _run(form: Mapping[str, Any]) -> Verdict:
	message = form.get("message")
	if not isinstance(message, str):
		return Verdict(UNREADABLE)
	attachments = attachment_list(form.get(_ATTACHMENT_FIELD))
	if attachments is None:
		return Verdict(UNREADABLE)
	if attachments:
		return Verdict(ATTACHMENT_REFUSED)
	return Verdict(None, (message,))


# --- resume ---------------------------------------------------------------------------------------------------------


def _answers_object(raw: Any) -> dict[str, Any] | None:
	"""``answers`` as ``_parse_answers`` reads it (a dict, or a JSON string of one), within the size cap, else None."""
	value: Any = raw
	if isinstance(raw, str):
		if len(raw.encode("utf-8", "surrogatepass")) > ANSWERS_MAX_BYTES:
			return None
		try:
			value = json.loads(raw)
		except (ValueError, RecursionError):
			return None
	if not isinstance(value, dict):
		return None
	if not isinstance(raw, str):
		try:
			size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "surrogatepass"))
		except (TypeError, ValueError, RecursionError):
			return None
		if size > ANSWERS_MAX_BYTES:
			return None
	return value


def answer_leaves(answers: Any) -> tuple[str, ...] | None:
	"""Every typed-text leaf of ``answers`` (string keys and string values, numbers stringified), or None when a limit,
	type or shape rule fails. bool and None carry no text. Each leaf is returned once, in order of first appearance."""
	obj = _answers_object(answers)
	if obj is None:
		return None
	leaves: dict[str, None] = {}
	stack: list[tuple[Any, int]] = [(obj, 1)]
	while stack:
		node, depth = stack.pop()
		if isinstance(node, dict):
			if depth > ANSWERS_MAX_DEPTH:
				return None
			for key, item in node.items():
				if not isinstance(key, str):
					return None
				leaves.setdefault(key)
				stack.append((item, depth + 1))
		elif isinstance(node, list):
			if depth > ANSWERS_MAX_DEPTH:
				return None
			stack.extend((item, depth + 1) for item in node)
		elif isinstance(node, str):
			leaves.setdefault(node)
		elif isinstance(node, bool) or node is None:
			continue
		elif isinstance(node, int | float):
			try:
				leaves.setdefault(str(node))
			except ValueError:  # an integer beyond Python's string-conversion limit
				return None
		else:
			return None
	return tuple(leaves)


def approval_seq_readable(raw: Any) -> bool:
	"""``approval_seq`` is an integer selector (absent, an int, or digits from a form body), never text."""
	if raw is None or raw == "":
		return True
	if isinstance(raw, bool):
		return False
	if isinstance(raw, int):
		return True
	return isinstance(raw, str) and _SEQ.fullmatch(raw) is not None


def _resume(form: Mapping[str, Any]) -> Verdict:
	if "answers" not in form or not approval_seq_readable(form.get("approval_seq")):
		return Verdict(UNREADABLE)
	leaves = answer_leaves(form.get("answers"))
	if leaves is None:
		return Verdict(UNREADABLE)
	return Verdict(None, leaves)


# --- the other checked rows -----------------------------------------------------------------------------------------


def _feedback(form: Mapping[str, Any]) -> Verdict:
	"""An empty or absent ``comment`` is admitted; anything else is refused (Flow can store it as agent memory)."""
	comment = form.get("comment")
	if comment is None or (isinstance(comment, str) and not comment.strip()):
		return Verdict()
	return Verdict(METHOD_REFUSED)


def _set_model(form: Mapping[str, Any], pinned_model: str) -> Verdict:
	model = form.get("model")
	if not isinstance(model, str) or not model.strip():
		return Verdict(UNREADABLE)
	return Verdict() if model == pinned_model else Verdict(METHOD_REFUSED)


def _create_session(form: Mapping[str, Any], pinned_model: str) -> Verdict:
	"""``new_session(model=model or None)``: any falsy ``model`` means the agent's own (pinned by the cutover item)."""
	model = form.get("model")
	if not model:
		return Verdict()
	return Verdict() if isinstance(model, str) and model == pinned_model else Verdict(METHOD_REFUSED)


# --- T18: contact data in the typed text ---------------------------------------------------------------------------


def contact_refusal(texts: Sequence[str]) -> str | None:
	"""T18: :data:`CONTACT_REFUSED` when #55's strict masker replaces at least one phone, e-mail or long digit-run match
	in any of the typed-text leaves (each leaf alone, so digits of different leaves are never joined). The trigger is the
	replacement count, not a comparison of strings: normalisation or removed format characters alone do not trigger it.
	A masker that raises leaves the text unchecked, so the turn is refused :data:`UNREADABLE`."""
	for text in texts:
		try:
			_masked, count = call_redaction.redact_contact_strict(text)
		except Exception:
			return UNREADABLE
		if count > 0:
			return CONTACT_REFUSED
	return None
