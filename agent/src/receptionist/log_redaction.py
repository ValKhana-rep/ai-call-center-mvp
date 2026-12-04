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
"""

from __future__ import annotations

import logging
import sys
from typing import Any, Final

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
_SAFE_MESSAGE: Final = "provider error logged without detail (logger=%s, error=%s)"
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


def _unwrap_exception_class(value: Any) -> str | None:
    """Return the exception class name if ``value`` is an exception or wraps one via ``.error``."""
    cur = value
    for _ in range(4):
        if isinstance(cur, BaseException):
            return type(cur).__name__
        inner = getattr(cur, "error", None)
        if inner is None or inner is cur:
            return None
        cur = inner
    return None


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
    """Any level, with exception content, in a covered tree: fixed text + class only."""
    if not _in_trees(record.name):
        return record
    args = record.args
    already_redacted = record.msg == _SAFE_MESSAGE and isinstance(args, tuple) and len(args) == 2
    if already_redacted and isinstance(args, tuple) and record.__dict__.get("error") == args[1]:
        return record
    extra_class = _redact_exception_extras(record)
    if already_redacted:
        if extra_class is not None:
            record.args = (record.name, extra_class)
        return record
    error_class = extra_class or _exception_class(record)
    if error_class is None:
        return record
    record.msg = _SAFE_MESSAGE
    record.args = (record.name, error_class)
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


def _attach_filter_to_existing_handlers() -> None:
    loggers: list[logging.Logger] = [logging.getLogger()]
    for entry in logging.Logger.manager.loggerDict.values():
        if isinstance(entry, logging.Logger):
            loggers.append(entry)
    for lgr in loggers:
        for handler in lgr.handlers:
            if not any(isinstance(f, RedactingFilter) for f in handler.filters):
                handler.addFilter(_SHARED_FILTER)


def install_log_redaction() -> None:
    """Install the record factory and handler filter once per process (safe to call again)."""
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
