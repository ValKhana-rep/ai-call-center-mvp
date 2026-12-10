"""Credentials stay out of logs, provider failures included (the guarantee is at the log sink).

The pinned Google realtime plugin logs a connection failure with the raw exception text and the
traceback before the app's close handler runs. These tests drive the real plugin's error paths
with no network: a synthetic marker sits in the exception the (stubbed) connection raises."""

from __future__ import annotations

import asyncio
import io
import json
import logging
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import pytest
from google.genai.errors import APIError as GenAIAPIError
from google.genai.errors import ClientError as GenAIClientError
from livekit.agents import APIConnectionError, llm
from livekit.agents.cli.log import ColoredFormatter, JsonFormatter
from livekit.agents.types import APIConnectOptions
from livekit.agents.voice.events import CloseReason
from livekit.plugins import google

from receptionist.log_redaction import install_log_redaction

MARKER = "MARK" + "ER-synthetic-provider-credential-0123"
PLUGIN_LOGGER = "livekit.plugins.google"


class Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []
        self.formatted: list[str] = []
        self.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        self.formatted.append(self.format(record))  # default formatter: includes exc_text


@pytest.fixture
def sinks() -> Iterator[list[Capture]]:
    """Handlers on the root logger, the plugin logger and a child of it."""
    factory = logging.getLogRecordFactory()
    install_log_redaction()
    handlers = [Capture(), Capture(), Capture()]
    targets = [logging.getLogger(), logging.getLogger(PLUGIN_LOGGER)]
    targets.append(logging.getLogger(PLUGIN_LOGGER + ".child"))
    levels = [t.level for t in targets]
    for target, handler in zip(targets, handlers, strict=True):
        target.addHandler(handler)
        target.setLevel(logging.DEBUG)
    try:
        yield handlers
    finally:
        for target, handler, level in zip(targets, handlers, levels, strict=True):
            target.removeHandler(handler)
            target.setLevel(level)
        logging.setLogRecordFactory(factory)


def assert_marker_absent(handlers: list[Capture]) -> None:
    for handler in handlers:
        for record in handler.records:
            parts = [record.getMessage(), str(record.msg), repr(record.args)]
            parts += [str(record.exc_text), str(record.exc_info), str(record.stack_info)]
            parts += [repr(v) for v in record.__dict__.values()]
            assert not any(MARKER in part for part in parts), record.getMessage()
        assert not any(MARKER in line for line in handler.formatted)


class FakeLive:
    """``client.aio.live``: the connection fails, or yields a session whose stream fails."""

    def __init__(self, *, connect_error: bool) -> None:
        self.connect_error = connect_error

    def connect(self, **_: Any) -> FakeLive:
        if self.connect_error:
            raise RuntimeError(f"wss://provider.invalid/live?key={MARKER}")
        return self

    async def __aenter__(self) -> FakeLive:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def receive(self) -> AsyncIterator[Any]:
        raise RuntimeError(f"stream failed key={MARKER}")
        yield  # pragma: no cover - makes this an async generator

    async def send_realtime_input(self, **_: Any) -> None:
        return None

    async def close(self) -> None:
        return None

    async def aclose(self) -> None:
        return None


async def drive(live: FakeLive, *, retries: int) -> list[llm.RealtimeModelError]:
    """Run the real plugin session until it gives up; nothing connects."""
    model = google.realtime.RealtimeModel(
        model="MARKER-model",
        api_key="MARKER-synthetic-api-key",
        vertexai=False,
        conn_options=APIConnectOptions(max_retry=retries, retry_interval=0.0),
    )
    session = model.session()
    live.live = live  # type: ignore[attr-defined]
    session._client = SimpleNamespace(aio=live)  # type: ignore[assignment]
    errors: list[llm.RealtimeModelError] = []
    session.on("error", errors.append)
    try:
        async with asyncio.timeout(10):
            while not any(not e.recoverable for e in errors):
                await asyncio.sleep(0.01)
    finally:
        await session.aclose()
        await model.aclose()
    return errors


async def test_connection_error_text_never_reaches_a_record(sinks: list[Capture]) -> None:
    errors = await drive(FakeLive(connect_error=True), retries=0)
    assert MARKER in str(errors[0].error)  # the stub really did raise the marker
    assert_marker_absent(sinks)
    redacted = [r for r in sinks[0].records if r.name == PLUGIN_LOGGER and r.levelno >= 40]
    assert redacted, "the plugin's error record is still emitted, without the provider's text"
    assert all(r.exc_info is None and r.exc_text is None for r in redacted)
    assert any("RuntimeError" in r.getMessage() for r in redacted)


async def test_retry_warning_and_stream_errors_are_redacted_too(sinks: list[Capture]) -> None:
    # a stream that fails after connecting: one retry warning, then the final error
    await drive(FakeLive(connect_error=False), retries=1)
    assert_marker_absent(sinks)
    warnings = [r for r in sinks[0].records if r.levelno == logging.WARNING]
    assert any("RuntimeError" in r.getMessage() for r in warnings)


def test_child_logger_records_reach_every_handler_redacted(sinks: list[Capture]) -> None:
    child = logging.getLogger(PLUGIN_LOGGER + ".child")
    try:
        raise RuntimeError(MARKER)
    except RuntimeError:
        child.error("boom %s", MARKER, exc_info=True)  # a filter on the parent would not see it
    child.warning("detail: %s", RuntimeError(MARKER))
    assert_marker_absent(sinks)
    assert [len(h.records) for h in sinks] == [2, 2, 2]


def test_records_without_exception_content_pass_unchanged(
    sinks: list[Capture],
) -> None:
    log = logging.getLogger(PLUGIN_LOGGER + ".child")
    log.info("session resumed %s", "abc")
    log.warning("tool_choice none rejected a call")
    try:
        raise RuntimeError(MARKER)
    except RuntimeError:
        log.info("informational note inside a handler", exc_info=True)  # below WARNING, redacted
    try:
        raise RuntimeError("our own failure")
    except RuntimeError:
        logging.getLogger("agent").error("our own error", exc_info=True)  # outside the trees
    records = sinks[0].records
    assert [r.getMessage() for r in records[:2]] == [
        "session resumed abc",
        "tool_choice none rejected a call",
    ]
    assert records[2].exc_info is None
    assert "RuntimeError" in records[2].getMessage()
    assert MARKER not in sinks[0].formatted[2]
    assert records[3].exc_info is not None and "our own failure" in sinks[0].formatted[3]


def test_known_sites_without_exc_info_are_withheld(sinks: list[Capture]) -> None:
    logging.getLogger(PLUGIN_LOGGER).error(f"error in task gemini-realtime-recv: {MARKER}")
    logging.getLogger("livekit.agents").error(
        f"AgentSession is closing due to unrecoverable error: {MARKER}"
    )
    assert_marker_absent(sinks)
    assert len(sinks[0].records) == 2


def test_install_is_idempotent() -> None:
    factory = logging.getLogRecordFactory()
    try:
        install_log_redaction()
        once = logging.getLogRecordFactory()
        install_log_redaction()
        assert logging.getLogRecordFactory() is once
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logger = logging.getLogger("livekit.agents.idem")
        logger.addHandler(handler)
        try:
            logger.error("x %s", RuntimeError(MARKER))
        finally:
            logger.removeHandler(handler)
        assert MARKER not in stream.getvalue()
    finally:
        logging.setLogRecordFactory(factory)


@pytest.mark.parametrize("use_json", [False, True])
def test_sdk_session_close_debug_extra_redacted_with_livekit_formatters(
    use_json: bool,
) -> None:
    """Real agent_session.py ~1402 DEBUG close log with RealtimeModelError and LiveKit formatter."""
    factory = logging.getLogRecordFactory()
    root = logging.getLogger()
    root_level = root.level
    sdk_logger = logging.getLogger("livekit.agents.voice.agent_session")
    sdk_level = sdk_logger.level
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setLevel(logging.DEBUG)
    if use_json:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            ColoredFormatter(
                "%(asctime)s %(esc_levelcolor)s%(levelname)-4s%(esc_reset)s "
                "%(name)s %(message)s %(esc_gray)s%(extra)s"
            )
        )
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    sdk_logger.setLevel(logging.DEBUG)
    install_log_redaction()
    try:
        err = llm.RealtimeModelError(
            timestamp=1.0,
            label="google.realtime.RealtimeModel",
            error=APIConnectionError(
                message=f"wss://generativelanguage.googleapis.com/?key={MARKER}"
            ),
            recoverable=False,
        )
        sdk_logger.debug("session closed", extra={"reason": CloseReason.ERROR.value, "error": err})
        output = stream.getvalue()
        assert MARKER not in output
        assert "livekit.agents.voice.agent_session" in output
        assert "DEBUG" in output
        assert "APIConnectionError" in output
        assert "error" in output
        if use_json:
            payload = json.loads(output.strip())
            assert payload["reason"] == CloseReason.ERROR.value
            assert payload["error"] == "APIConnectionError"
            assert payload["level"] == "DEBUG"
    finally:
        root.removeHandler(handler)
        root.setLevel(root_level)
        sdk_logger.setLevel(sdk_level)
        logging.setLogRecordFactory(factory)


@pytest.mark.parametrize("level", [logging.WARNING, logging.DEBUG])
def test_extra_error_str_redacted_at_warning_and_debug(sinks: list[Capture], level: int) -> None:
    """agent_activity.py passes extra={'error': str(e)}; redacted at WARNING and DEBUG."""
    activity_logger = logging.getLogger("livekit.agents.voice.agent_activity")
    exc = RuntimeError(f"wss://provider.invalid/ws?key={MARKER}")
    activity_logger.log(level, "failed to update chat context", extra={"error": str(exc)})
    assert_marker_absent(sinks)
    matched = [r for r in sinks[0].records if r.name == "livekit.agents.voice.agent_activity"]
    assert len(matched) == 1
    assert matched[0].levelno == level
    assert "provider error logged without detail" in matched[0].getMessage()


def test_ordinary_record_with_harmless_extras_is_unchanged() -> None:
    """Control: ordinary informational records and non-exception extras are preserved."""
    factory = logging.getLogRecordFactory()
    root = logging.getLogger()
    root_level = root.level
    sdk_logger = logging.getLogger("livekit.agents.voice.agent_session")
    sdk_level = sdk_logger.level
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    sdk_logger.setLevel(logging.DEBUG)
    install_log_redaction()
    try:
        sdk_logger.debug(
            "session closed",
            extra={"reason": CloseReason.USER_INITIATED.value, "error": None, "attempt": 1},
        )
        sdk_logger.info("state updated", extra={"room": "demo-room"})
        lines = [json.loads(line) for line in stream.getvalue().strip().splitlines()]
        assert lines[0]["message"] == "session closed"
        assert lines[0]["reason"] == CloseReason.USER_INITIATED.value
        assert lines[0]["error"] is None
        assert lines[0]["attempt"] == 1
        assert lines[1]["message"] == "state updated"
        assert lines[1]["room"] == "demo-room"
    finally:
        root.removeHandler(handler)
        root.setLevel(root_level)
        sdk_logger.setLevel(sdk_level)
        logging.setLogRecordFactory(factory)


@pytest.mark.parametrize(
    ("logger_name", "level"),
    [
        ("google_genai._api_client", logging.INFO),
        ("websockets.client", logging.ERROR),
        ("websockets.client", logging.DEBUG),
        ("httpx2", logging.INFO),
        ("aiohttp.client", logging.DEBUG),
    ],
)
def test_client_library_loggers_are_redacted_at_every_level(
    sinks: list[Capture], logger_name: str, level: int
) -> None:
    lgr = logging.getLogger(logger_name)
    try:
        raise RuntimeError(f"https://provider.invalid/?key={MARKER}")
    except RuntimeError as exc:
        lgr.log(level, "client failure: %s", exc, exc_info=True)
    assert_marker_absent(sinks)
    matched = [r for r in sinks[0].records if r.name == logger_name]
    assert len(matched) == 1
    assert "RuntimeError" in matched[0].getMessage()


@pytest.mark.parametrize("devmode", [False, True])
@pytest.mark.parametrize("install_first", [True, False])
def test_the_cli_handler_is_covered_in_either_install_order(
    devmode: bool, install_first: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 3 (H4): set logging up the way ``livekit-agents`` ``run_app`` does (``setup_logging``
    adds one stdout handler to the root logger), install the redaction before it (the worker
    ``main()`` order) or after it (the job entrypoint order), then log through ``livekit.agents``
    at DEBUG with an exception-bearing ``extra``: the marker never reaches the handler output."""
    from livekit.agents.cli.log import setup_logging

    root = logging.getLogger()
    factory = logging.getLogRecordFactory()
    before_handlers, before_level = list(root.handlers), root.level
    try:
        if install_first:
            install_log_redaction()
        setup_logging("DEBUG", devmode=devmode, console=False)
        install_log_redaction()  # idempotent; also what the job entrypoint does
        log = logging.getLogger("livekit.agents.voice.test")
        error = RuntimeError(MARKER)
        log.debug("closing", extra={"error": error})
        log.warning("failed: %s", error, exc_info=(RuntimeError, error, None))
        out = capsys.readouterr()
        assert MARKER not in out.out and MARKER not in out.err
        assert "RuntimeError" in out.out  # the class name survives, so the line is still useful
    finally:
        for handler in list(root.handlers):
            if handler not in before_handlers:
                root.removeHandler(handler)
        root.setLevel(before_level)
        logging.setLogRecordFactory(factory)


# ---- allowlisted stop category (the harness stop rule reads stop_reason=) ---------------------

FIXTURE = (
    Path(__file__).resolve().parent
    / "voice"
    / "harness"
    / "test"
    / "fixtures"
    / "worker-stop-records.txt"
)


class ClientError(Exception):
    """Shaped like google-genai's APIError: an HTTP ``code`` and a ``status`` word."""

    def __init__(self, code: int, status: str, message: str) -> None:
        super().__init__(f"{code} {status}. {message}")
        self.code = code
        self.status = status


class ConnectionClosedError(Exception):
    """Shaped like websockets' ConnectionClosed: the close frame is on ``rcvd``."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.rcvd = SimpleNamespace(code=code)


STOP_CASES: list[tuple[str, Any]] = [
    ("quota", lambda: ClientError(429, "RESOURCE_EXHAUSTED", f"quota for {MARKER}")),
    ("rate_limit", lambda: ClientError(429, "TOO_MANY_REQUESTS", f"Rate limit exceeded {MARKER}")),
    ("permission", lambda: ClientError(403, "PERMISSION_DENIED", f"no access {MARKER}")),
    (
        "model_access",
        lambda: ClientError(404, "NOT_FOUND", f"models/gemini-x is not found {MARKER}"),
    ),
    ("auth_invalid", lambda: ConnectionClosedError(1008, f"API key not valid {MARKER}")),
    ("none", lambda: RuntimeError(f"ordinary failure {MARKER}")),
]


def fixture_rows() -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for raw in FIXTURE.read_text(encoding="utf-8").splitlines():
        if not raw.strip() or raw.startswith("#"):
            continue
        reason, text = raw.split(" | ", 1)
        rows.append((reason, text))
    return rows


def fixture_lines() -> dict[str, str]:
    """The first fixture row for each category (the ClientError rows come first)."""
    lines: dict[str, str] = {}
    for reason, text in fixture_rows():
        lines.setdefault(reason, text)
    return lines


@pytest.mark.parametrize(("reason", "make"), STOP_CASES)
def test_stop_category_is_kept_and_the_line_matches_the_harness_fixture(
    sinks: list[Capture], reason: str, make: Any
) -> None:
    """The category is derived from the exception before its details go; the line is exact."""
    logging.getLogger(PLUGIN_LOGGER).warning("connect failed", extra={"error": make()})
    assert_marker_absent(sinks)
    emitted = [r.getMessage() for r in sinks[0].records if r.name == PLUGIN_LOGGER]
    assert emitted == [fixture_lines()[reason]]


def test_stop_category_survives_a_traceback_and_is_never_the_message_text() -> None:
    capture = Capture()
    target = logging.getLogger(PLUGIN_LOGGER + ".tb")
    target.addHandler(capture)
    target.setLevel(logging.DEBUG)
    factory = logging.getLogRecordFactory()
    install_log_redaction()
    try:
        try:
            raise ClientError(429, "RESOURCE_EXHAUSTED", MARKER)
        except ClientError:
            target.error("stream failed: %s", "detail", exc_info=True)
        assert len(capture.records) == 1
        assert capture.records[0].getMessage().endswith("stop_reason=quota)")
        assert MARKER not in capture.formatted[0]
    finally:
        target.removeHandler(capture)
        logging.setLogRecordFactory(factory)


def test_every_category_the_redaction_can_emit_is_allowlisted() -> None:
    from receptionist.log_redaction import STOP_REASONS, stop_reason_for

    for _, make in STOP_CASES:
        assert stop_reason_for(make(), "") in STOP_REASONS
    assert stop_reason_for(None, "anything at all") in STOP_REASONS
    expected = {"quota", "rate_limit", "permission", "model_access", "auth_invalid", "none"}
    assert expected == STOP_REASONS


# ---- typed handshake rejections (websockets InvalidStatus carries the HTTP status on .response) --

HANDSHAKE_FIXTURE = (
    Path(__file__).resolve().parent
    / "voice"
    / "harness"
    / "test"
    / "fixtures"
    / "worker-handshake-stop-records.txt"
)


def handshake_error(status: int) -> Exception:
    """A real websockets InvalidStatus for a rejected upgrade, built with the installed classes."""
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    return InvalidStatus(Response(status, "rejected", Headers(), b""))


def handshake_fixture() -> dict[int, tuple[str, str]]:
    """HTTP status -> (expected stop_reason, exact redacted line)."""
    out: dict[int, tuple[str, str]] = {}
    for raw in HANDSHAKE_FIXTURE.read_text(encoding="utf-8").splitlines():
        if not raw.strip() or raw.startswith("#"):
            continue
        left, text = raw.split(" | ", 1)
        status, reason = left.split()
        out[int(status)] = (reason, text)
    return out


@pytest.mark.parametrize("status", [403, 404, 429])
def test_handshake_rejection_emits_its_stop_category(sinks: list[Capture], status: int) -> None:
    """The status is read from the typed handshake response before the details are dropped."""
    from receptionist.log_redaction import stop_reason_for

    exc = handshake_error(status)
    assert stop_reason_for(exc) != "none"
    logging.getLogger(PLUGIN_LOGGER).warning("connect failed", extra={"error": exc})
    emitted = [r.getMessage() for r in sinks[0].records if r.name == PLUGIN_LOGGER]
    reason, text = handshake_fixture()[status]
    assert emitted == [text]
    assert f"stop_reason={reason})" in emitted[0]
    assert "HTTP" not in emitted[0], "the handshake text is never written"


def test_handshake_status_codes_map_to_the_expected_categories() -> None:
    from receptionist.log_redaction import stop_reason_for

    assert stop_reason_for(handshake_error(403)) == "permission"
    assert stop_reason_for(handshake_error(404)) == "model_access"
    assert stop_reason_for(handshake_error(429)) == "rate_limit"
    assert stop_reason_for(handshake_error(500)) == "none"


def test_a_mapped_typed_status_decides_over_the_free_text() -> None:
    """A typed status the table maps is the verdict, whatever the text says."""
    from receptionist.log_redaction import stop_reason_for

    assert stop_reason_for(ClientError(403, "PERMISSION_DENIED", "quota exceeded")) == "permission"
    assert stop_reason_for(RuntimeError("quota exceeded"), "") == "quota"


def test_an_unmapped_typed_status_falls_through_to_the_text() -> None:
    """A typed code or status the table does not map is not a verdict: the text is read as well,
    so a 500 that says quota stops the run, and a 500 with benign text does not."""
    from receptionist.log_redaction import stop_reason_for

    assert stop_reason_for(ClientError(500, "INTERNAL", "quota exceeded")) == "quota"
    assert stop_reason_for(ClientError(500, "INTERNAL", "ordinary failure")) == "none"


# ---- real installed google-genai errors on the Live path (typed fields the table does not map) --


def genai_error(code: int, text: str) -> BaseException:
    """A real google-genai APIError, raised the way the SDK raises a Live failure (no response)."""
    try:
        GenAIAPIError.raise_error(code, text, None)
    except GenAIAPIError as exc:
        return exc
    raise AssertionError("raise_error must raise")


LIVE_SDK_CASES: list[tuple[str, Any]] = [
    # code=1011, status=None: the quota arrives as the text.
    ("quota", lambda: genai_error(1011, f"Quota exceeded for live API requests {MARKER}")),
    ("quota", lambda: genai_error(1011, f"RESOURCE_EXHAUSTED {MARKER}")),
    # code=1007: the model is not open to bidiGenerateContent for this key.
    (
        "model_access",
        lambda: genai_error(
            1007, f"models/gemini-x is not supported for bidiGenerateContent {MARKER}"
        ),
    ),
    # a 400 FAILED_PRECONDITION whose message says the key was leaked.
    (
        "auth_invalid",
        lambda: GenAIClientError(
            400,
            {
                "error": {
                    "code": 400,
                    "status": "FAILED_PRECONDITION",
                    "message": f"API key was reported as leaked {MARKER}",
                }
            },
            None,
        ),
    ),
]


@pytest.mark.parametrize(("reason", "make"), LIVE_SDK_CASES)
def test_real_sdk_live_errors_stop_by_their_text_and_match_the_harness_fixture(
    sinks: list[Capture], reason: str, make: Any
) -> None:
    from receptionist.log_redaction import stop_reason_for

    exc = make()
    assert stop_reason_for(exc) == reason
    logging.getLogger(PLUGIN_LOGGER).warning("connect failed", extra={"error": exc})
    assert_marker_absent(sinks)
    emitted = [r.getMessage() for r in sinks[0].records if r.name == PLUGIN_LOGGER]
    line = (
        f"provider error logged without detail (logger={PLUGIN_LOGGER}, "
        f"error={type(exc).__name__}, stop_reason={reason})"
    )
    assert emitted == [line]
    assert (reason, line) in fixture_rows(), "the harness fixture carries this exact record"


@pytest.mark.parametrize("status", [403, 429])
def test_a_backend_http_status_is_never_a_provider_stop(sinks: list[Capture], status: int) -> None:
    """An ACC backend (Frappe) HTTP error carries its status on .response; only a websockets
    handshake rejection is read as a provider status. The path naming gemini changes nothing."""
    from receptionist.log_redaction import stop_reason_for

    url = "http://frappe.internal:8000/api/resource/gemini"
    request = httpx2.Request("GET", url)
    exc = httpx2.HTTPStatusError(
        f"Client error '{status}' for url '{url}'",
        request=request,
        response=httpx2.Response(status, request=request),
    )
    assert stop_reason_for(exc) == "none"
    logging.getLogger("httpx2").warning("backend call failed", extra={"error": exc})
    emitted = [r.getMessage() for r in sinks[0].records if r.name == "httpx2"]
    assert emitted == [
        "provider error logged without detail "
        "(logger=httpx2, error=HTTPStatusError, stop_reason=none)"
    ]


# ---- PR #24 review: an aiohttp ClientResponseError (LiveKit / HTTP) is not a provider stop -------


@pytest.mark.parametrize("status", [401, 403, 429])
def test_an_aiohttp_response_status_is_never_a_typed_provider_stop(
    sinks: list[Capture], status: int
) -> None:
    """aiohttp's ``.code`` is a deprecated alias for ``.status``. A 401, 403 or 429 from a
    LiveKit or other HTTP call must not be classified as auth_invalid, permission or rate_limit."""
    from types import SimpleNamespace

    from aiohttp import ClientResponseError

    from receptionist.log_redaction import stop_reason_for

    exc = ClientResponseError(
        # Stand-in: the redaction reads only real_url, so the full RequestInfo is not needed.
        request_info=cast("Any", SimpleNamespace(real_url="http://livekit.invalid/rtc/validate")),
        history=(),
        status=status,
        message="neutral",
    )
    assert isinstance(type(exc).__dict__.get("code"), property), (
        "the deprecated alias is what the fix must skip"
    )
    assert stop_reason_for(exc) == "none"
    logging.getLogger("livekit.agents.http_probe").warning("http call failed", extra={"error": exc})
    emitted = [r.getMessage() for r in sinks[0].records if r.name == "livekit.agents.http_probe"]
    assert emitted == [
        "provider error logged without detail "
        "(logger=livekit.agents.http_probe, error=ClientResponseError, stop_reason=none)"
    ]


def test_a_non_aiohttp_exception_with_a_code_attribute_is_still_typed() -> None:
    """The exclusion is for aiohttp's ClientResponseError only; other typed codes still count."""
    from receptionist.log_redaction import stop_reason_for

    class Typed(Exception):
        def __init__(self, code: int) -> None:
            super().__init__("neutral")
            self.code = code

    assert stop_reason_for(Typed(401)) == "auth_invalid"
    assert stop_reason_for(Typed(429)) == "rate_limit"


def test_installing_from_many_threads_is_safe_and_wraps_the_factory_once() -> None:
    """The THREAD job executor calls it from every job thread while loggers are being created."""
    import threading

    install_log_redaction()
    marked = logging.getLogRecordFactory()
    errors: list[BaseException] = []
    barrier = threading.Barrier(16)

    def work(n: int) -> None:
        try:
            barrier.wait()
            for i in range(30):
                logging.getLogger(f"test.install.{n}.{i}").addHandler(logging.NullHandler())
                install_log_redaction()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert logging.getLogRecordFactory() is marked  # not wrapped a second time
