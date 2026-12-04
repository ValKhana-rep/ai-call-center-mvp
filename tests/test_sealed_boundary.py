"""Hermetic proof of the SEC-02a test sealing boundary, without Frappe.

The boundary lives in ``apps/ai_call_center/ai_call_center/tests/sealed.py`` (stdlib only; loaded
here by path). Frappe's test runner (``frappe/testing/result.py`` lines 67 and 188 at v16.56.0) sets
``self.tb_locals = True`` in ``startTest``; the stdlib's ``unittest.result.TestResult`` then formats
each error/failure in ``_exc_info_to_string``: ``_clean_tracebacks`` (walks ``__cause__`` and
``__context__``) and ``traceback.TracebackException(exctype, value, tb,
capture_locals=self.tb_locals, compact=True)`` - the repr of every local of every frame, messages,
notes, chained exceptions and exception groups. ``FrappeLikeResult`` below is exactly that
configuration (the walk is the stdlib's own, not a copy); every direct case is also formatted the
way ``traceback.format_exception`` does (a non-compact ``TracebackException``), locals captured.

A random synthetic marker (generated at import, never in source, so printed source lines cannot
contain it) is placed in inner-frame locals, arguments, messages, notes, chained ``__cause__`` and
``__context__``, an exception group, generator and context-manager frames, ``SystemExit``, an
assertion message, an exception active while the boundary is entered, ``setUp``/``tearDown``/
``setUpClass``/``tearDownClass`` and cleanup callbacks. Each runner case runs twice: unsealed, the
marker must appear (the detector works); sealed, it must not, and the report must still name the
exception type and a ``file:line:function`` location. Not covered by the boundary, so not proved
here: ``subTest`` blocks, cleanup callables whose repr or bound arguments carry a secret (e.g. a
``functools.partial``), and ``skipTest()``, which is reported as a sealed failure (``sealed.py``).
"""

import contextlib
import importlib.util
import io
import re
import secrets
import sys
import traceback
import types
import unittest
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

SEALED_PATH = (
    Path(__file__).resolve().parents[1]
    / "apps"
    / "ai_call_center"
    / "ai_call_center"
    / "tests"
    / "sealed.py"
)


def _load() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("sec02a_sealed_boundary", SEALED_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


boundary = _load()
SealedFailure: type[AssertionError] = boundary.SealedFailure
SealedTestCase: type[unittest.TestCase] = boundary.SealedTestCase
sealed: Callable[[Callable[[], Any]], Any] = boundary.sealed

MARKER = "synthetic-" + secrets.token_hex(12)
LOCATION_RE = re.compile(r"test_sealed_boundary\.py:\d+:\w+")
Namespace = dict[str, Any]


# --- failing code that holds the marker -----------------------------------------------------------


def _local_in_inner_frame() -> None:
    def inner() -> None:
        held = MARKER
        raise ValueError(f"boom {len(held)}")

    inner()


def _argument() -> None:
    def use(token: str) -> None:
        raise ValueError("boom")

    use(MARKER)


def _message() -> None:
    raise ValueError(MARKER)


def _assertion_message() -> None:
    unittest.TestCase().assertEqual(MARKER, "expected")


def _notes() -> None:
    exc = ValueError("boom")
    exc.add_note(MARKER)
    raise exc


def _explicit_cause() -> None:
    def inner() -> None:
        held = MARKER
        raise KeyError(len(held))

    try:
        inner()
    except KeyError as exc:
        raise RuntimeError("wrapped") from exc


def _implicit_context() -> None:
    def inner() -> None:
        held = MARKER
        raise KeyError(len(held))

    try:
        inner()
    except KeyError:
        raise RuntimeError("during handling")  # noqa: B904 - implicit __context__ on purpose


def _exception_group() -> None:
    raise ExceptionGroup("group", [ValueError(MARKER)])


def _generator_frame() -> None:
    def generate() -> Iterator[int]:
        held = MARKER
        yield len(held)
        raise ValueError("boom")

    list(generate())


def _context_manager_frame() -> None:
    @contextlib.contextmanager
    def holding() -> Iterator[None]:
        held = MARKER
        yield
        raise ValueError(f"exit {len(held)}")

    with holding():
        pass


def _system_exit() -> None:
    held = MARKER
    raise SystemExit(held)


def _raise_with_argument(token: str) -> None:
    raise ValueError("boom")


class _FailingExit:
    def __enter__(self) -> "_FailingExit":
        return self

    def __exit__(self, *exc: object) -> None:
        held = MARKER
        raise ValueError(f"exit {len(held)}")


def _handling_then(body: Callable[[], None]) -> None:
    """``body`` runs while an exception carrying the marker is being handled."""
    try:
        raise ValueError(MARKER)
    except ValueError:
        body()


BODIES: dict[str, tuple[Callable[[], None], str]] = {
    "inner frame local": (_local_in_inner_frame, "ValueError"),
    "argument": (_argument, "ValueError"),
    "exception message": (_message, "ValueError"),
    "assertion message": (_assertion_message, "AssertionError"),
    "exception note": (_notes, "ValueError"),
    "chained __cause__": (_explicit_cause, "RuntimeError"),
    "chained __context__": (_implicit_context, "RuntimeError"),
    "raised while another is handled": (
        lambda: _handling_then(_local_in_inner_frame),
        "ValueError",
    ),
    "exception group": (_exception_group, "ExceptionGroup"),
    "generator frame": (_generator_frame, "ValueError"),
    "context manager frame": (_context_manager_frame, "ValueError"),
    "SystemExit": (_system_exit, "SystemExit"),
}


# --- Frappe's runner configuration ----------------------------------------------------------------


class FrappeLikeResult(unittest.TextTestResult):
    """As frappe/testing/result.py ``TestResult``/``FrappeTestResult``: ``tb_locals`` per test."""

    def startTest(self, test: unittest.TestCase) -> None:
        self.tb_locals = True
        super().startTest(test)


def _run(case: type[unittest.TestCase]) -> tuple[unittest.TestResult, str]:
    """Run ``case`` the way Frappe's runner does and return the result and everything it printed."""
    stream = io.StringIO()
    runner = unittest.TextTestRunner(
        stream=stream,
        resultclass=FrappeLikeResult,  # type: ignore[arg-type]  # typeshed: TextTestResult[Any]
        verbosity=2,
        tb_locals=True,
    )
    result = runner.run(unittest.defaultTestLoader.loadTestsFromTestCase(case))
    reported = "\n".join(text for _, text in [*result.errors, *result.failures])
    return result, stream.getvalue() + reported


def _case(base: type[unittest.TestCase], namespace: Namespace) -> type[unittest.TestCase]:
    return type("Case", (base,), {"__module__": __name__, **namespace})


def _passing(self: unittest.TestCase) -> None:
    pass


def _in_test_body(body: Callable[[], None]) -> Namespace:
    def test_it(self: unittest.TestCase) -> None:
        body()

    return {"test_it": test_it}


def _in_set_up(body: Callable[[], None]) -> Namespace:
    def setUp(self: unittest.TestCase) -> None:
        body()

    return {"setUp": setUp, "test_it": _passing}


def _in_tear_down(body: Callable[[], None]) -> Namespace:
    def tearDown(self: unittest.TestCase) -> None:
        body()

    return {"tearDown": tearDown, "test_it": _passing}


def _in_set_up_class(body: Callable[[], None]) -> Namespace:
    def setUpClass(cls: type[unittest.TestCase]) -> None:
        body()

    return {"setUpClass": classmethod(setUpClass), "test_it": _passing}


def _in_tear_down_class(body: Callable[[], None]) -> Namespace:
    def tearDownClass(cls: type[unittest.TestCase]) -> None:
        body()

    return {"tearDownClass": classmethod(tearDownClass), "test_it": _passing}


def _in_cleanup(body: Callable[[], None]) -> Namespace:
    def test_it(self: unittest.TestCase) -> None:
        self.addCleanup(body)

    return {"test_it": test_it}


def _in_class_cleanup(body: Callable[[], None]) -> Namespace:
    def setUpClass(cls: type[unittest.TestCase]) -> None:
        cls.addClassCleanup(body)

    return {"setUpClass": classmethod(setUpClass), "test_it": _passing}


def _cleanup_argument(self: unittest.TestCase) -> None:
    self.addCleanup(_raise_with_argument, MARKER)


def _enter_context(self: unittest.TestCase) -> None:
    self.enterContext(_FailingExit())


PLACEMENTS: dict[str, Callable[[Callable[[], None]], Namespace]] = {
    "test body": _in_test_body,
    "setUp": _in_set_up,
    "tearDown": _in_tear_down,
    "setUpClass": _in_set_up_class,
    "tearDownClass": _in_tear_down_class,
    "addCleanup callback": _in_cleanup,
    "addClassCleanup callback": _in_class_cleanup,
}
RUNNER_CASES: list[tuple[str, Namespace, str]] = [
    (f"{placement}: {body_name}", factory(body), expected)
    for placement, factory in PLACEMENTS.items()
    for body_name, (body, expected) in BODIES.items()
]
RUNNER_CASES += [
    ("addCleanup argument", {"test_it": _cleanup_argument}, "ValueError"),
    ("enterContext exit", {"test_it": _enter_context}, "ValueError"),
]
RUNNER_PARAMS = [pytest.param(ns, expected, id=name) for name, ns, expected in RUNNER_CASES]


def _assert_sealed_report(result: unittest.TestResult, output: str, expected: str) -> None:
    assert result.errors or result.failures, output
    assert MARKER not in output
    assert "SealedFailure" in output
    assert f"{expected} inside a sealed region" in output
    assert LOCATION_RE.search(output), output


@pytest.mark.parametrize(("namespace", "expected"), RUNNER_PARAMS)
def test_unsealed_runner_output_shows_the_marker(namespace: Namespace, expected: str) -> None:
    """Detector check: without the boundary, Frappe's runner configuration prints the marker (or,
    for ``SystemExit`` at class level, which the stdlib does not catch there, the run aborts with
    it)."""
    try:
        result, output = _run(_case(unittest.TestCase, namespace))
    except SystemExit as exc:
        assert expected == "SystemExit"
        assert MARKER in str(exc)
        return
    assert result.errors or result.failures
    assert MARKER in output


@pytest.mark.parametrize(("namespace", "expected"), RUNNER_PARAMS)
def test_sealed_runner_output_never_shows_the_marker(namespace: Namespace, expected: str) -> None:
    result, output = _run(_case(SealedTestCase, namespace))
    _assert_sealed_report(result, output, expected)


def test_unsealed_test_entering_the_boundary_while_handling_prints_nothing_chained() -> None:
    """An unsealed test calls ``sealed()`` inside a handler for an exception carrying the marker:
    the sealed failure chains nothing, so the runner prints neither that exception nor the
    marker."""

    def test_it(self: unittest.TestCase) -> None:
        _handling_then(lambda: sealed(_local_in_inner_frame))

    result, output = _run(_case(unittest.TestCase, {"test_it": test_it}))
    _assert_sealed_report(result, output, "ValueError")


# --- direct checks on the raised SealedFailure ----------------------------------------------------


def _formatted(exc: BaseException) -> str:
    """What ``traceback.format_exception`` prints (it has no ``capture_locals`` parameter; it
    builds a non-compact ``TracebackException``), here with locals captured, plus the runner's
    compact form."""
    return "".join(
        line
        for compact in (False, True)
        for line in traceback.TracebackException.from_exception(
            exc, capture_locals=True, compact=compact
        ).format()
    )


def _assert_safe(exc: BaseException, expected: str) -> None:
    assert type(exc) is SealedFailure
    assert exc.__cause__ is None
    assert exc.__context__ is None
    assert exc.__suppress_context__
    assert not getattr(exc, "__notes__", None)
    assert MARKER not in _formatted(exc)
    assert MARKER not in repr(exc.args)
    assert f"{expected} inside a sealed region" in str(exc)
    assert LOCATION_RE.search(str(exc)), str(exc)
    for frame, _ in traceback.walk_tb(exc.__traceback__):
        assert MARKER not in repr(frame.f_locals)


BODY_PARAMS = [pytest.param(body, expected, id=name) for name, (body, expected) in BODIES.items()]


@pytest.mark.parametrize(("body", "expected"), BODY_PARAMS)
def test_sealed_call_converts_and_formats_safely(body: Callable[[], None], expected: str) -> None:
    with pytest.raises(SealedFailure) as info:
        sealed(body)
    _assert_safe(info.value, expected)


@pytest.mark.parametrize(("body", "expected"), BODY_PARAMS)
def test_sealed_call_inside_a_handler_chains_nothing(
    body: Callable[[], None], expected: str
) -> None:
    with pytest.raises(SealedFailure) as info:
        _handling_then(lambda: sealed(body))
    _assert_safe(info.value, expected)


def test_seal_decorator_drops_arguments() -> None:
    with pytest.raises(SealedFailure) as info:
        boundary.seal(_raise_with_argument)(MARKER)
    _assert_safe(info.value, "ValueError")


def test_system_exit_is_converted_and_named() -> None:
    with pytest.raises(SealedFailure) as info:
        sealed(_system_exit)
    _assert_safe(info.value, "SystemExit")
    assert re.search(r"test_sealed_boundary\.py:\d+:_system_exit", str(info.value))


def test_keyboard_interrupt_propagates_unchanged() -> None:
    interrupt = KeyboardInterrupt()

    def interrupted() -> None:
        raise interrupt

    with pytest.raises(KeyboardInterrupt) as info:
        sealed(interrupted)
    assert info.value is interrupt


def test_frames_inside_the_boundary_are_cleared() -> None:
    frames: list[types.FrameType] = []

    def failing() -> None:
        held = MARKER
        frames.append(sys._getframe())
        raise ValueError(len(held))

    with pytest.raises(SealedFailure):
        sealed(failing)
    assert "held" not in frames[0].f_locals


def test_nested_boundaries_keep_the_inner_safe_text() -> None:
    def outer() -> None:
        sealed(_message)

    with pytest.raises(SealedFailure) as info:
        sealed(outer)
    _assert_safe(info.value, "ValueError")
    assert re.search(r"test_sealed_boundary\.py:\d+:_message", str(info.value))
    assert "[via " in str(info.value)


def test_a_forged_sealed_failure_message_is_not_trusted() -> None:
    def forged() -> None:
        raise SealedFailure(MARKER)

    with pytest.raises(SealedFailure) as info:
        sealed(forged)
    _assert_safe(info.value, "SealedFailure")


def test_success_returns_the_value() -> None:
    assert sealed(lambda: 42) == 42
    assert boundary.seal(lambda a, b: a + b)(2, 3) == 5


def test_generator_and_coroutine_functions_are_refused() -> None:
    def generate() -> Iterator[int]:
        yield 1

    async def coroutine() -> None:
        return None

    for fn in (generate, coroutine):
        with pytest.raises(TypeError):
            boundary.seal(fn)


def test_sealed_test_case_seals_every_runner_entry_point() -> None:
    class Base(unittest.TestCase):
        def setUp(self) -> None:
            pass

        @classmethod
        def setUpClass(cls) -> None:
            pass

    case: Any = type("Case", (SealedTestCase, Base), {"test_a": _passing})
    for name in ("test_a", "setUp", "tearDown"):
        assert boundary.is_sealed(getattr(case, name)), name
    for name in ("setUpClass", "tearDownClass"):
        assert boundary.is_sealed(getattr(case, name).__func__), name
    sub: Any = type("Sub", (case,), {"test_b": _passing})
    assert boundary.is_sealed(sub.test_b)
    assert sub.test_a is case.test_a  # sealed once, not re-wrapped
    instance = sub("test_b")
    instance.addCleanup(lambda: None)
    assert boundary.is_sealed(instance._cleanups[-1][0])
