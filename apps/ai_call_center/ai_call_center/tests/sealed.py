"""Secret-sealing boundary for Frappe test code (SEC-02a, docs/12 §1.4).

Why it exists: Frappe's test runner turns on local-variable capture for every test
(``frappe/testing/result.py`` sets ``self.tb_locals = True`` in ``startTest``, lines 67 and 188 at
v16.56.0). The stdlib then renders each failure in ``unittest.result.TestResult._exc_info_to_string``
with ``traceback.TracebackException(..., capture_locals=True, compact=True)``: the message, the notes
and the ``repr`` of every local of every frame of the traceback, following ``__cause__``,
``__context__`` (unless suppressed) and exception groups. Any frame that held a secret - a test body, a
helper, ``setUp``, a cleanup callback, Frappe's own ``password.py`` - would be printed.

What it does: :func:`sealed` runs one zero-argument callable and :func:`seal` decorates a function so
that a failure inside reaches the caller only as a fresh :class:`SealedFailure` whose message is built
from safe facts alone - the failing exception's type name and its ``file:line:function`` locations
(never a message, argument or local). Every ``BaseException`` is converted (``SystemExit`` and assertion
failures included); only ``KeyboardInterrupt`` propagates unchanged, so an interrupted run still stops.
The fresh exception is raised outside any ``except`` block, ``from None``, also when the boundary is
entered while another exception is being handled. :class:`SealedTestCase` applies :func:`seal` to every
test method, ``setUp``/``tearDown``, ``setUpClass``/``tearDownClass`` (inherited ones included) and
every callback registered with ``addCleanup``/``addClassCleanup`` (and so ``enterContext``) of each
subclass.

Guarantee: a failure raised from a test method, ``setUp``/``tearDown``, ``setUpClass``/``tearDownClass``
(inherited ones included), or a cleanup callback registered with ``addCleanup``/``addClassCleanup`` (and
so ``enterContext``) as a plain function, bound method or lambda whose own representation carries no
secret, reaches the runner only as a fresh ``SealedFailure`` naming the exception type and its
``file:line:function`` locations; the original exception, its chained and grouped exceptions and their
frames are cleared and dropped, and nothing is chained (``__cause__``/``__context__`` read as ``None``).
Limits (not covered): (1) ``subTest`` blocks: a failure inside one is reported by the runner
(``addSubTest``) before the boundary can seal it; (2) cleanup callables whose representation or bound
arguments can contain a secret, such as a ``functools.partial`` with a secret argument: the wrapper
keeps the callable in a local that the runner renders, so cleanup arguments must be passed to
``addCleanup``/``addClassCleanup`` positionally or by keyword, or closed over, never bound into the
callable; (3) ``skipTest()`` inside sealed code is reported as a sealed failure, not as a skip; (4) only
what the test process's runner prints for this module is governed: other test modules, the web server's
logs and anything Frappe logs or prints to stdout are outside it. ``tests/test_sec02a_contracts.py``
uses none of the excluded forms: it calls no ``subTest``, ``skipTest``, ``functools.partial``,
``addClassCleanup`` or ``enterContext``, and every cleanup registered for it, directly or by the
``BoundaryTestCase`` and Frappe test-case code it inherits, is a lambda, a nested function, a bound
method or a module-level or built-in function, with any arguments passed to
``addCleanup``/``addClassCleanup``. This is established by reading that code, not by a test:
``test_every_test_class_here_is_sealed`` checks only that every test class and its runner entry points
are sealed.

Stdlib only, so the root suite loads this file by path and proves it without Frappe
(``tests/test_sealed_boundary.py``).
"""

import functools
import inspect
import os
import traceback
import unittest
from collections.abc import Callable
from typing import Any

SEALED_ATTR = "__ai_sealed__"
_LIFECYCLE = ("setUp", "tearDown")
_CLASS_LIFECYCLE = ("setUpClass", "tearDownClass")
_TOKEN = object()  # marks a SealedFailure built by this module (its text is then known to be safe)
_C_CAUSE = BaseException.__dict__["__cause__"]  # the interpreter's own links, bypassing the overrides
_C_CONTEXT = BaseException.__dict__["__context__"]


class SealedFailure(AssertionError):
	"""A failure inside the sealing boundary: type name and locations only; nothing is chained."""

	@property  # type: ignore[override]
	def __cause__(self) -> None:
		return None

	@__cause__.setter
	def __cause__(self, value: object) -> None:
		pass  # formatters (traceback, unittest) read the attribute, so nothing is ever chained

	@property  # type: ignore[override]
	def __context__(self) -> None:
		return None

	@__context__.setter
	def __context__(self, value: object) -> None:
		pass


class _Outcome:
	__slots__ = ("ok", "text", "value")

	def __init__(self, ok: bool, value: Any, text: str) -> None:
		self.ok, self.value, self.text = ok, value, text

	def __repr__(self) -> str:  # never renders the value
		return f"<sealed outcome ok={self.ok}>"


def _locations(tb: Any) -> list[str]:
	frames = traceback.StackSummary.extract(traceback.walk_tb(tb), lookup_lines=False)
	return [f"{os.path.basename(frame.filename)}:{frame.lineno}:{frame.name}" for frame in frames]


def _describe(exc: BaseException) -> str:
	where = " > ".join(_locations(exc.__traceback__)) or "?"
	if type(exc) is SealedFailure and getattr(exc, "_ai_sealed_token", None) is _TOKEN:
		return f"{exc.args[0]} [via {where}]"  # an inner boundary's safe text
	return f"{type(exc).__name__} inside a sealed region (message, values and locals withheld) at {where}"


def _scrub(exc: BaseException) -> None:
	"""Clear the frames of ``exc`` and of every exception chained or grouped under it."""
	pending: list[BaseException] = [exc]
	seen: set[int] = set()
	while pending:
		current = pending.pop()
		if id(current) in seen:
			continue
		seen.add(id(current))
		for linked in (_C_CAUSE.__get__(current), _C_CONTEXT.__get__(current)):
			if linked is not None:
				pending.append(linked)
		if isinstance(current, BaseExceptionGroup):
			pending.extend(current.exceptions)
		traceback.clear_frames(current.__traceback__)  # still-executing frames are skipped
		current.__traceback__ = None


def _attempt(call: Callable[[], Any]) -> _Outcome:
	"""Run ``call``; never raises except ``KeyboardInterrupt``. On failure only safe text survives."""
	try:
		return _Outcome(True, call(), "")
	except KeyboardInterrupt:
		raise
	except BaseException as exc:
		text = _describe(exc)
		_scrub(exc)
		del exc
	return _Outcome(False, None, text)


def _unwrap(outcome: _Outcome) -> Any:
	if outcome.ok:
		return outcome.value
	text = outcome.text
	del outcome
	failure = SealedFailure(text)
	failure._ai_sealed_token = _TOKEN  # type: ignore[attr-defined]
	raise failure from None


def sealed(call: Callable[[], Any]) -> Any:
	"""``call()`` inside the boundary; returns its result or raises a :class:`SealedFailure`."""
	outcome = _attempt(call)
	del call  # e.g. a functools.partial, whose repr would render its arguments
	return _unwrap(outcome)


def seal(fn: Callable[..., Any]) -> Callable[..., Any]:
	"""Decorate ``fn`` so every call runs inside the boundary (idempotent)."""
	if getattr(fn, SEALED_ATTR, False):
		return fn
	if inspect.isgeneratorfunction(fn) or inspect.iscoroutinefunction(fn) or inspect.isasyncgenfunction(fn):
		raise TypeError(f"cannot seal {fn!r}: its body would run after the boundary returned")

	@functools.wraps(fn)
	def sealed_call(*args: Any, **kwargs: Any) -> Any:
		outcome = _attempt(functools.partial(fn, *args, **kwargs))
		del args, kwargs  # the arguments never stay in this frame's locals
		return _unwrap(outcome)

	setattr(sealed_call, SEALED_ATTR, True)
	return sealed_call


def is_sealed(fn: object) -> bool:
	return bool(getattr(fn, SEALED_ATTR, False))


class SealedTestCase(unittest.TestCase):
	"""Base for test classes whose code may hold a secret: test methods, lifecycle methods and cleanup
	callbacks are sealed (guarantee and limits: module docstring)."""

	def __init_subclass__(cls, **kwargs: Any) -> None:
		super().__init_subclass__(**kwargs)
		for name in dir(cls):
			static = inspect.getattr_static(cls, name)
			if name in _CLASS_LIFECYCLE and isinstance(static, classmethod):
				if not is_sealed(static.__func__):
					setattr(cls, name, classmethod(seal(static.__func__)))
			elif (name in _LIFECYCLE or name.startswith("test")) and inspect.isfunction(static):
				if not is_sealed(static):
					setattr(cls, name, seal(static))

	def addCleanup(self, function: Callable[..., Any], /, *args: Any, **kwargs: Any) -> None:
		super().addCleanup(seal(function), *args, **kwargs)

	@classmethod
	def addClassCleanup(cls, function: Callable[..., Any], /, *args: Any, **kwargs: Any) -> None:
		super().addClassCleanup(seal(function), *args, **kwargs)
