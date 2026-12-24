"""Credentials stay out of logs: provider failures are logged by class name only.

The pinned Google realtime plugin, LiveKit's own session code, and their underlying HTTP /
WebSocket client libraries can log a provider failure with the raw exception text, traceback, or
``extra=`` error payload at any level (including ``DEBUG``). The guarantee is applied both at
record creation (``logging.setLogRecordFactory``) and via :class:`RedactingFilter` /
``getMessage()`` redaction so ``extra=`` attributes added after the factory returns are also
stripped before any handler or formatter sees them. A ``logging.Filter`` on a parent logger would
not do: stdlib applies logger filters only to records created by that logger, never to child
loggers; attaching to handlers and wrapping the record's ``getMessage`` covers child loggers
and handlers added before or after installation.

No pattern matching of secrets is attempted; exception-derived text is dropped entirely.
The SDK's ``lk.pii.*`` extras are dropped from every record of the same trees (S1-4c G2).
"""

from __future__ import annotations

import logging
import re
import sys
import threading
from typing import Any, Final

from websockets.exceptions import InvalidStatus

# Logger trees whose exception text is withheld: LiveKit's session/plugin code and the
# Google / HTTP / WebSocket client libraries on the provider path.
REDACTED_TREES: Final[tuple[str, ...]] = (
    "livekit.agents",
    "livekit.plugins",
    "google_genai",
    "google.genai",
    "websockets",
    "httpx",
    "httpx2",
    "httpcore",
    "httpcore2",
    "aiohttp",
)

# Sites that put an exception into the message without exc_info and outside an ``except`` block
# (pinned livekit-agents 1.8.12 / livekit-plugins-google), so the record carries no exception:
# realtime_api.py `_main_task` ("error in task <name>: <exc>"), `aclose`
# ("error closing Gemini session: <exc>"), and agent_session.py `_on_error`
# ("AgentSession is closing due to unrecoverable error: <exc>").
EXCEPTION_MESSAGE_PREFIXES: Final[tuple[str, ...]] = (
    "error in task ",
    "AgentSession is closing due to unrecoverable error: ",
    "error closing Gemini session: ",
)
# The redacted line keeps one allowlisted stop category (quota, rate-limit, permission, model-access
# or invalid-key), so the operator's stop rule can tell them apart. It is derived from the exception
# BEFORE its details are dropped; the message text itself is never written.
_SAFE_MESSAGE: Final = "provider error logged without detail (logger=%s, error=%s, stop_reason=%s)"
# The SDK puts what was said and what tools were passed into these extras (transcripts, tool
# arguments, raw realtime messages). They are dropped, not replaced.
PII_PREFIX: Final = "lk.pii."
STOP_REASONS: Final[frozenset[str]] = frozenset(
    {"quota", "rate_limit", "permission", "model_access", "auth_invalid", "none"}
)
_MARK: Final = "_receptionist_log_redaction"

_STANDARD_RECORD_ATTRS: Final[frozenset[str]] = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
    }
)


def _in_trees(name: str) -> bool:
    return any(name == tree or name.startswith(tree + ".") for tree in REDACTED_TREES)


def _unwrap_exception(value: Any) -> BaseException | None:
    """The exception ``value`` is, or wraps via ``.error`` (four levels at most), else None."""
    cur = value
    for _ in range(4):
        if isinstance(cur, BaseException):
            return cur
        inner = getattr(cur, "error", None)
        if inner is None or inner is cur:
            return None
        cur = inner
    return None


def _unwrap_exception_class(value: Any) -> str | None:
    """Return the exception class name if ``value`` is an exception or wraps one via ``.error``."""
    exc = _unwrap_exception(value)
    return type(exc).__name__ if exc is not None else None


_AUTH_TEXT: Final = re.compile(
    r"api[ _]?key[ _]?(?:not valid|invalid)|reported as leaked|API_KEY_INVALID|UNAUTHENTICATED",
    re.IGNORECASE,
)
_QUOTA_TEXT: Final = re.compile(r"RESOURCE_EXHAUSTED|quota", re.IGNORECASE)
_RATE_TEXT: Final = re.compile(r"rate[ _-]?limit|too many requests", re.IGNORECASE)
_PERMISSION_TEXT: Final = re.compile(r"PERMISSION_DENIED", re.IGNORECASE)
_MODEL_TEXT: Final = re.compile(
    r"NOT_FOUND|is not found|not supported for bidiGenerateContent", re.IGNORECASE
)


_AUTH_WORDS: Final = frozenset({"UNAUTHENTICATED", "API_KEY_INVALID"})


def _is_aiohttp_response_error(exc: BaseException) -> bool:
    """True for an aiohttp ``ClientResponseError`` (LiveKit and HTTP calls). Its ``.code`` is a
    deprecated alias for ``.status``, an HTTP status from that call, not a provider status."""
    return any(
        cls.__module__.startswith("aiohttp") and cls.__name__ == "ClientResponseError"
        for cls in type(exc).__mro__
    )


def _status_code(exc: BaseException) -> int | None:
    """The typed status code: google-genai ``code``, or a WebSocket close code (``rcvd.code``).
    Only a rejected WebSocket handshake (the Gemini connect, websockets ``InvalidStatus``) also
    reads its HTTP status from ``.response``. An httpx or aiohttp response status (the ACC
    backend, LiveKit) is not a provider stop: an aiohttp ``ClientResponseError`` is excluded from
    the ``.code`` read (its deprecated alias for ``.status``)."""
    rcvd = getattr(exc, "rcvd", None)
    exc_code = None if _is_aiohttp_response_error(exc) else getattr(exc, "code", None)
    candidates: list[object] = [exc_code, getattr(rcvd, "code", None)]
    if isinstance(exc, InvalidStatus):
        candidates.append(exc.response.status_code)
    for candidate in candidates:
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            return candidate
    return None


def _typed_status_word(exc: BaseException) -> str:
    """The typed status word (google-genai ``status``, e.g. ``RESOURCE_EXHAUSTED``), upper-cased."""
    status = getattr(exc, "status", None)
    return status.upper() if isinstance(status, str) else ""


def _typed_reason(code: int | None, word: str) -> str:
    """The category for a typed status code or status word. A 429 that names RESOURCE_EXHAUSTED is a
    quota; any other 429 is a rate limit."""
    if code in (401, 1008) or word in _AUTH_WORDS:
        return "auth_invalid"
    if code == 429 or word == "RESOURCE_EXHAUSTED":
        return "quota" if word == "RESOURCE_EXHAUSTED" else "rate_limit"
    if code == 403 or word == "PERMISSION_DENIED":
        return "permission"
    if code == 404 or word == "NOT_FOUND":
        return "model_access"
    return "none"


def stop_reason_for(exc: BaseException | None, text: str = "") -> str:
    """One allowlisted category (or ``none``) for a provider failure.

    A typed category decides whenever the exception carries a status code or word the table maps.
    Otherwise (no typed field, or one the table does not map, such as a 1011 or a 400
    FAILED_PRECONDITION) the free text is read as well, so a quota, model-access or leaked-key
    message still stops the run. Returns only the category, never any of that text."""
    if exc is not None:
        code = _status_code(exc)
        word = _typed_status_word(exc)
        if code is not None or word:
            typed = _typed_reason(code, word)
            if typed != "none":
                return typed
    blob = " ".join(part for part in (text, str(exc) if exc is not None else "") if part)
    if _AUTH_TEXT.search(blob):
        return "auth_invalid"
    if _QUOTA_TEXT.search(blob):
        return "rate_limit" if _RATE_TEXT.search(blob) else "quota"
    if _PERMISSION_TEXT.search(blob):
        return "permission"
    if _MODEL_TEXT.search(blob):
        return "model_access"
    return "none"


def _exception_candidates(record: logging.LogRecord) -> list[BaseException]:
    """Every exception the record carries, directly or via an ``extra=`` (``.error`` unwrapped)."""
    found: list[BaseException] = []
    info = record.exc_info
    if isinstance(info, BaseException):
        found.append(info)
    elif isinstance(info, tuple) and len(info) > 1 and isinstance(info[1], BaseException):
        found.append(info[1])
    if isinstance(record.args, tuple):
        found.extend(arg for arg in record.args if isinstance(arg, BaseException))
    for key, value in list(record.__dict__.items()):
        if key in _STANDARD_RECORD_ATTRS or key.startswith("_"):
            continue
        exc = _unwrap_exception(value)
        if exc is not None:
            found.append(exc)
    return found


def _stop_reason(record: logging.LogRecord) -> str:
    """The stop category for the record, read before any detail is dropped."""
    parts = [str(record.msg)]
    if isinstance(record.args, tuple):
        parts.extend(str(arg) for arg in record.args)
    error_extra = record.__dict__.get("error")
    if isinstance(error_extra, str):
        parts.append(error_extra)
    text = " ".join(parts)
    for exc in _exception_candidates(record):
        reason = stop_reason_for(exc, text)
        if reason != "none":
            return reason
    return stop_reason_for(None, text)


def _exception_class(record: logging.LogRecord) -> str | None:
    """The class name of the exception the record carries or is logged under, else ``None``."""
    info = record.exc_info
    if isinstance(info, BaseException):
        return type(info).__name__
    if isinstance(info, tuple) and info and info[0] is not None:
        return str(getattr(info[0], "__name__", "Exception"))
    for arg in record.args if isinstance(record.args, tuple) else ():
        if isinstance(arg, BaseException):
            return type(arg).__name__
    if record.exc_text or record.stack_info:
        return "Exception"
    current = sys.exc_info()[0]  # logged while an exception is being handled
    if current is not None:
        return current.__name__
    if isinstance(record.msg, str) and record.msg.startswith(EXCEPTION_MESSAGE_PREFIXES):
        return "unspecified"
    return None


def _redact_exception_extras(record: logging.LogRecord) -> str | None:
    """Strip exception-carrying ``extra=`` attributes on ``record``, returning the class name."""
    first_class: str | None = None
    for key, value in list(record.__dict__.items()):
        if key in _STANDARD_RECORD_ATTRS or key.startswith("_"):
            continue
        if key == "error":
            if value is None:
                continue
            cls_name = _unwrap_exception_class(value)
            if cls_name is None:
                current = sys.exc_info()[0]
                cls_name = current.__name__ if current is not None else "unspecified"
            record.__dict__[key] = cls_name
            if first_class is None:
                first_class = cls_name
            continue
        cls_name = _unwrap_exception_class(value)
        if cls_name is not None:
            record.__dict__[key] = cls_name
            if first_class is None:
                first_class = cls_name
    return first_class


def redact_record(record: logging.LogRecord) -> logging.LogRecord:
    """Any level, with exception content, in a covered tree: fixed text, class and stop category."""
    if not _in_trees(record.name):
        return record
    for key in [key for key in record.__dict__ if key.startswith(PII_PREFIX)]:
        record.__dict__.pop(key, None)  # another thread may handle the same record
    args = record.args
    already_redacted = record.msg == _SAFE_MESSAGE and isinstance(args, tuple) and len(args) == 3
    if already_redacted and isinstance(args, tuple) and record.__dict__.get("error") == args[1]:
        return record
    # Read the category first: _redact_exception_extras swaps the exception objects for class names.
    reason = args[2] if already_redacted and isinstance(args, tuple) else _stop_reason(record)
    extra_class = _redact_exception_extras(record)
    if already_redacted:
        if extra_class is not None:
            record.args = (record.name, extra_class, reason)
        return record
    error_class = extra_class or _exception_class(record)
    if error_class is None:
        return record
    record.msg = _SAFE_MESSAGE
    record.args = (record.name, error_class, reason)
    record.exc_info = None
    record.exc_text = None
    record.stack_info = None
    return record


class RedactingFilter(logging.Filter):
    """Handler filter that redacts exception-derived text and ``extra=`` error attributes."""

    def filter(self, record: logging.LogRecord) -> bool:
        redact_record(record)
        return True


_SHARED_FILTER: Final = RedactingFilter()


class _RedactingLogRecord(logging.LogRecord):
    """LogRecord subclass that redacts ``extra=`` attributes before formatting."""

    def getMessage(self) -> str:
        redact_record(self)
        return super().getMessage()


_INSTALL_LOCK: Final = threading.RLock()


def _attach_filter_to_existing_handlers() -> None:
    loggers: list[logging.Logger] = [logging.getLogger()]
    registered: list[Any] = []
    for _ in range(5):  # another thread may create a logger while the registry is copied
        try:
            registered = list(logging.Logger.manager.loggerDict.values())
            break
        except RuntimeError:
            continue
    loggers.extend(entry for entry in registered if isinstance(entry, logging.Logger))
    for lgr in loggers:
        for handler in lgr.handlers:
            if not any(isinstance(f, RedactingFilter) for f in handler.filters):
                handler.addFilter(_SHARED_FILTER)


def install_log_redaction() -> None:
    """Install the record factory and handler filter once per process (safe to call again, and
    from several job threads at once: the whole installation runs under one lock)."""
    with _INSTALL_LOCK:
        _install()


def _install() -> None:
    _attach_filter_to_existing_handlers()
    previous = logging.getLogRecordFactory()
    if getattr(previous, _MARK, False):
        return

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        if _in_trees(record.name):
            if type(record) is logging.LogRecord:
                record.__class__ = _RedactingLogRecord
            redact_record(record)
        return record

    setattr(factory, _MARK, True)
    logging.setLogRecordFactory(factory)
