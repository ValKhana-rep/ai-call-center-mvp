"""A static scan of the receptionist's use of the pinned SDK, for ``test_sdk_surface``.

Every module of the package is read. An expression is typed by the name it ends in (``ctx.room``,
``self._session``), by a parameter's annotation, or by an assignment from a typed expression. For
each attribute read on a typed expression the SDK class must have it; for each call our arguments
must bind to the SDK's signature; each callback must have a form the SDK accepts, checked with the
SDK's own registration code on a stand-in built from the callback's definition. A callback may be
the function under ``@room.on("event")`` or a ``functools.partial`` of one we can tell.

Not seen: an SDK object handed to a parameter with another name and no annotation; a method bound
to a name first (``on = room.on``, then ``on(...)``: the call is not checked, the attribute read
is); an SDK object inside a conditional expression (``(room if c else None).on(...)``)."""

from __future__ import annotations

import ast
import asyncio
import copy
import functools
import importlib
import inspect
import textwrap
import typing
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any

from livekit import api, rtc
from livekit.agents import Agent, AgentServer, AgentSession, JobContext
from livekit.agents.llm import realtime
from livekit.agents.voice import agent_activity, agent_session
from livekit.agents.voice.io import AgentInput, AgentOutput
from livekit.agents.voice.room_io import RoomIO
from livekit.plugins.google.realtime import realtime_api
from livekit.protocol import agent as agent_proto

import receptionist

PACKAGE = Path(receptionist.__file__).parent

# What an expression is, from the name it ends in.
NAMES: dict[str, tuple[Any, ...]] = {
    "room": (rtc.Room,),
    "_room": (rtc.Room,),
    "local_participant": (rtc.LocalParticipant,),
    "participant": (rtc.RemoteParticipant, rtc.LocalParticipant),
    "session": (AgentSession,),
    "_session": (AgentSession,),
    "room_io": (RoomIO,),
    "rt_session": (realtime.RealtimeSession,),
    "api": (api,),  # the module; ``ctx.api`` and ``_api`` are the client
    "_api": (api.LiveKitAPI,),
    "server": (AgentServer,),
}
# Classes of ours that go by one of those names; an expression of one is not an SDK object.
OUR_TYPES = {"SessionContext", "AISession", "ModelSession"}
# ``.session`` of a Frappe client is our SessionContext.
FRAPPE_SESSION = ("trusted.session", "client.session", "frappe.session")
# A name that is ours in one whole module.
OUR_NAMES = {("session_runtime.py", "session")}
_NO_HTTP: Any = SimpleNamespace()  # building the API client sends nothing
_ROOM_SERVICE = type(api.LiveKitAPI("http://livekit.invalid", "k", "s", session=_NO_HTTP).room)
# What an attribute of a typed expression is, when we go on to use it.
MEMBERS: dict[tuple[Any, str], Any] = {
    (JobContext, "room"): rtc.Room,
    (JobContext, "api"): api.LiveKitAPI,
    (JobContext, "job"): agent_proto.Job,
    (rtc.Room, "local_participant"): rtc.LocalParticipant,
    (api.LiveKitAPI, "room"): _ROOM_SERVICE,
    (AgentSession, "input"): AgentInput,
    (AgentSession, "output"): AgentOutput,
    (AgentSession, "room_io"): RoomIO,
    (AgentSession, "_room_io"): RoomIO,
    (AgentSession, "current_agent"): Agent,
    (Agent, "realtime_llm_session"): realtime.RealtimeSession,
    (RoomIO, "room"): rtc.Room,
}
ANNOTATIONS = {
    "JobContext": JobContext,
    "rtc.Room": rtc.Room,
    "AgentSession": AgentSession,
    "api.LiveKitAPI": api.LiveKitAPI,
}
_SESSION_EVENTS = getattr(agent_session, "EventTypes")  # noqa: B009 - not in __all__
# Each emitter's event names, and the modules whose ``emit`` calls give each event's arguments.
EMITTERS: dict[Any, tuple[Any, tuple[Any, ...]]] = {
    rtc.Room: (rtc.room.EventTypes, (rtc.room,)),
    AgentSession: (_SESSION_EVENTS, (agent_session, agent_activity)),
    realtime.RealtimeSession: (realtime.EventTypes, (realtime_api,)),
}
SINKS = {"on", "off", "add_shutdown_callback", "register_rpc_method", "rtc_session"}


@dataclass
class Report:
    uses: set[str] = field(default_factory=set)
    callbacks: set[str] = field(default_factory=set)
    problems: list[str] = field(default_factory=list)


@functools.cache
def _instance_names(cls: type) -> frozenset[str]:
    """Attributes an SDK class sets on ``self``, which ``dir`` of the class does not list. Read
    once per class: the SDK's source is parsed once per process."""
    names: set[str] = set()
    for base in cls.__mro__:
        names |= set(getattr(base, "__annotations__", {}))
        if not base.__module__.startswith("livekit"):
            continue
        for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(base)))):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.ctx, ast.Store)
                and isinstance(node.value, ast.Name)
                and node.value.id == "self"
            ):
                names.add(node.attr)
    return frozenset(names)


def _has(cls: Any, name: str) -> bool:
    if inspect.ismodule(cls):
        return hasattr(cls, name)
    descriptor = getattr(cls, "DESCRIPTOR", None)
    if descriptor is not None and name in descriptor.fields_by_name:
        return True
    return hasattr(cls, name) or name in _instance_names(cls)


@functools.cache
def _emitted(modules: tuple[Any, ...]) -> MappingProxyType[str, int]:
    """The largest argument count of each event's ``emit`` calls; read-only, as it is cached."""
    arity: dict[str, int] = {}
    for module in modules:
        for node in ast.walk(ast.parse(inspect.getsource(module))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "emit"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                name = node.args[0].value
                arity[name] = max(arity.get(name, 0), len(node.args) - 1)
    return MappingProxyType(arity)


def _decorated(call: ast.Call, module: _Module) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    """The function ``call`` decorates, when ``call`` is ``@obj.on("event")`` and nothing more.
    It must be the lowest decorator: above another one, the SDK is given that one's result."""
    parent = module.parents.get(call)
    if not isinstance(parent, ast.FunctionDef | ast.AsyncFunctionDef):
        return None
    if not parent.decorator_list or parent.decorator_list[-1] is not call:
        return None
    if len(call.args) != 1 or call.keywords:
        return None
    return parent


def _stub(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> Any:
    """A function with the definition's kind and parameters and an empty body."""
    args = copy.deepcopy(node.args)
    for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
        if arg is not None:
            arg.annotation = None
    args.defaults = [ast.Constant(None) for _ in args.defaults]
    args.kw_defaults = [None if d is None else ast.Constant(None) for d in args.kw_defaults]
    kind = ast.AsyncFunctionDef if isinstance(node, ast.AsyncFunctionDef) else ast.FunctionDef
    stub = kind(name="stub", args=args, body=[ast.Pass()], decorator_list=[], type_params=[])
    scope: dict[str, Any] = {}
    module = ast.fix_missing_locations(ast.Module(body=[stub], type_ignores=[]))
    exec(compile(module, "<stub>", "exec"), scope)  # noqa: S102 - our own parameter list
    return scope["stub"]


class _Module:
    def __init__(self, name: str, source: str, classes: dict[str, ast.ClassDef]) -> None:
        self.name = name
        self.tree = ast.parse(source)
        self.classes = classes
        self.parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(self.tree):
            for child in ast.iter_child_nodes(parent):
                self.parents[child] = parent
        # The tree does not change during a scan: each scope is walked once, each name found once.
        self._walks: dict[ast.AST, list[ast.AST]] = {}
        self._found: dict[tuple[ast.AST, str], tuple[str, Any] | None] = {}
        self._imports: dict[str, Any] = {}

    def scopes(self, node: ast.AST) -> list[ast.AST]:
        """The enclosing functions, classes and module, innermost first."""
        found: list[ast.AST] = []
        while node in self.parents:
            node = self.parents[node]
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Module):
                found.append(node)
        return found

    def local(self, node: ast.AST, name: str) -> tuple[str, Any] | None:
        """What ``name`` is where ``node`` stands: its definition, assignment, loop or parameter."""
        for scope in self.scopes(node):
            if isinstance(scope, ast.ClassDef):
                continue
            if (scope, name) not in self._found:
                self._found[scope, name] = self._in_scope(scope, name)
            if (found := self._found[scope, name]) is not None:
                return found
        return None

    def _walk(self, scope: ast.AST) -> list[ast.AST]:
        if scope not in self._walks:
            self._walks[scope] = list(ast.walk(scope))
        return self._walks[scope]

    def _in_scope(self, scope: ast.AST, name: str) -> tuple[str, Any] | None:
        if isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef):
            every = [*scope.args.posonlyargs, *scope.args.args, *scope.args.kwonlyargs]
            for arg in every:
                if arg.arg == name:
                    return ("param", arg.annotation)
        for item in self._walk(scope):
            if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef) and item.name == name:
                return ("def", item)
            if isinstance(item, ast.Assign):
                for target in item.targets:
                    if isinstance(target, ast.Name) and target.id == name:
                        return ("value", item.value)
            if (
                isinstance(item, ast.AnnAssign)
                and item.value is not None
                and ast.unparse(item.target) == name
            ):
                return ("value", item.value)
            if isinstance(item, ast.For) and ast.unparse(item.target) == name:
                return ("loop", item.iter)
        return None

    def imported(self, name: str) -> Any:
        """The object ``name`` is imported as, or None."""
        if name not in self._imports:
            self._imports[name] = self._import(name)
        return self._imports[name]

    def _import(self, name: str) -> Any:
        for item in self._walk(self.tree):
            if isinstance(item, ast.ImportFrom) and item.module:
                for alias in item.names:
                    if (alias.asname or alias.name) == name:
                        return getattr(importlib.import_module(item.module), alias.name, None)
        return None

    def ours(self, node: ast.Attribute) -> bool:
        """``self.x`` that ``__init__`` makes from one of ``OUR_TYPES``."""
        if ast.unparse(node.value) != "self":
            return False
        owner = next((s for s in self.scopes(node) if isinstance(s, ast.ClassDef)), None)
        init = self._class_method(owner.name, "__init__") if owner is not None else None
        if init is None:
            return False
        for item in ast.walk(init):
            if isinstance(item, ast.Assign | ast.AnnAssign) and item.value is not None:
                targets = item.targets if isinstance(item, ast.Assign) else [item.target]
                if ast.unparse(node) in [ast.unparse(t) for t in targets]:
                    named = [n.id for n in ast.walk(item.value) if isinstance(n, ast.Name)]
                    for arg in [*init.args.args, *init.args.kwonlyargs]:
                        if arg.arg in named and arg.annotation is not None:
                            named.append(ast.unparse(arg.annotation).split(" | ")[0])
                    return bool(OUR_TYPES & set(named))
        return False

    def types(self, node: ast.expr, seen: frozenset[str] = frozenset()) -> tuple[Any, ...]:
        """The SDK classes ``node`` may be; empty when it is not an SDK object we know."""
        text = ast.unparse(node)
        if text.endswith(FRAPPE_SESSION) or text in seen:
            return ()
        seen = seen | {text}
        if isinstance(node, ast.Attribute):
            if self.ours(node):
                return ()
            owners = self.types(node.value, seen)
            typed = tuple(MEMBERS[o, node.attr] for o in owners if (o, node.attr) in MEMBERS)
            if typed:
                return typed
            return NAMES[node.attr] if node.attr in NAMES and node.attr != "api" else ()
        if not isinstance(node, ast.Name) or (self.name, node.id) in OUR_NAMES:
            return ()
        found = self.local(node, node.id)
        if found is not None:
            kind, value = found
            if kind == "param" and value is not None:
                annotation = ast.unparse(value).split(" | ")[0].split("[")[0]
                if annotation in ANNOTATIONS:
                    return (ANNOTATIONS[annotation],)
                if annotation.strip("'\"") in OUR_TYPES:
                    return ()
                if node.id == "ctx":
                    return ()  # our state machine's context
            if kind == "value":
                typed = self.types(value, seen)
                # An alias of one of ours is ours, whatever it is named.
                ours = isinstance(value, ast.Attribute) and (
                    ast.unparse(value).endswith(FRAPPE_SESSION) or self.ours(value)
                )
                if typed or ours:
                    return typed
            if kind == "loop" and isinstance(value, ast.Tuple):
                return tuple(t for item in value.elts for t in self.types(item, seen))
        elif inspect.ismodule(module := self.imported(node.id)):
            return (module,) if module.__name__.startswith("livekit") else ()
        return NAMES.get(node.id, ())

    def form(self, node: ast.expr) -> Any:
        """A stand-in for the callback ``node``, or None when it cannot be told."""
        if isinstance(node, ast.Lambda):
            return _stub(node)
        if isinstance(node, ast.Call) and self._is_partial(node.func):
            return self._partial(node)
        owner = next((s for s in self.scopes(node) if isinstance(s, ast.ClassDef)), None)
        if isinstance(node, ast.Call):  # a factory method that returns a nested function
            method = self._method(node.func, owner)
            if method is None:
                return None
            nested = {
                n.name: n
                for n in ast.walk(method)
                if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n is not method
            }
            for item in ast.walk(method):
                if isinstance(item, ast.Return) and isinstance(item.value, ast.Name):
                    returned = item.value.id
                    return _stub(nested[returned]) if returned in nested else None
            return None
        if isinstance(node, ast.Attribute):
            method = self._method(node, owner)
            if method is None:
                return None
            cls = type("Stub", (), {node.attr: _stub(method)})
            return getattr(cls(), node.attr)
        if not isinstance(node, ast.Name):
            return None
        found = self.local(node, node.id)
        if found is None:
            function = self.imported(node.id)
            if not inspect.isfunction(function):
                return None
            source = textwrap.dedent(inspect.getsource(function))
            found = ("def", ast.parse(source).body[0])
        kind, value = found
        if kind == "def":
            return _stub(typing.cast(ast.FunctionDef, value))
        if kind == "value" and isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
            call = self._class_method(value.func.id, "__call__")
            if call is not None:  # an instance of one of our classes, passed as it is
                return type(value.func.id, (), {"__call__": _stub(call)})()
        return None

    def _is_partial(self, func: ast.expr) -> bool:
        """Whether ``func`` is ``functools.partial``, as this module imports it."""
        if isinstance(func, ast.Name):
            return func.id == "partial" and self.imported("partial") is functools.partial
        if ast.unparse(func) == "functools.partial":
            return any(
                isinstance(item, ast.Import)
                and any(a.name == "functools" and a.asname is None for a in item.names)
                for item in ast.walk(self.tree)
            )
        return False

    def _partial(self, node: ast.Call) -> Any:
        """A real ``functools.partial`` of a callback we can tell, with stand-ins for its arguments:
        the same number of positional arguments and the same keyword names."""
        keywords = {k.arg: object() for k in node.keywords if k.arg is not None}
        if not node.args or len(keywords) != len(node.keywords):
            return None  # the arguments are not known
        if any(isinstance(a, ast.Starred) for a in node.args):
            return None
        inner = self.form(node.args[0])
        if inner is None:
            return None
        return functools.partial(inner, *[object()] * (len(node.args) - 1), **keywords)

    def _class_method(self, cls: str, name: str) -> Any:
        for item in self.classes[cls].body if cls in self.classes else []:
            if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef) and item.name == name:
                return item
        return None

    def _method(self, node: ast.expr, owner: ast.ClassDef | None) -> Any:
        """The definition behind ``self.m`` or ``instance.m``."""
        if not isinstance(node, ast.Attribute) or not isinstance(node.value, ast.Name):
            return None
        if node.value.id == "self" and owner is not None:
            return self._class_method(owner.name, node.attr)
        found = self.local(node, node.value.id)
        if found and found[0] == "value" and isinstance(found[1], ast.Call):
            return self._class_method(ast.unparse(found[1].func), node.attr)
        return None

    def events(self, node: ast.expr) -> list[str]:
        """The event names ``node`` stands for: a literal, or a loop over literals."""
        if isinstance(node, ast.Constant):
            return [node.value] if isinstance(node.value, str) else []
        if isinstance(node, ast.Name):
            found = self.local(node, node.id)
            if found and found[0] == "loop":
                items = found[1]
                if isinstance(items, ast.Name):
                    bound = self.local(node, items.id)
                    items = bound[1] if bound and bound[0] == "value" else items
                if isinstance(items, ast.Tuple | ast.List):
                    return [e for item in items.elts for e in self.events(item)]
        return []


def _accepts(callback: Any, count: int) -> None:
    inspect.signature(callback).bind(*[object()] * count)


def _register(owner: Any, method: str, call: ast.Call, module: _Module) -> list[str]:
    """Each callback of one registration, given to the SDK; returns what is wrong."""
    if method == "rtc_session":
        given = [(k.value, "on_request") for k in call.keywords if k.arg == "on_request"]
        parent = module.parents[call]
        if isinstance(parent, ast.AsyncFunctionDef | ast.FunctionDef):
            given.append((ast.Name(parent.name), "entrypoint"))
            module.parents[given[-1][0]] = module.tree
        problems = []
        for node, label in given:
            callback = module.form(node)
            if not inspect.iscoroutinefunction(callback):
                problems.append(f"{label} is not an async function")
                continue
            _accepts(callback, 1)
        return problems
    position = 0 if method == "add_shutdown_callback" else 1
    decorated = _decorated(call, module) if method == "on" else None
    if decorated is not None:
        callback = _stub(decorated)
    else:
        if len(call.args) <= position:
            return ["callback not given by position"]
        node = call.args[position]
        callback = module.form(node)
        if callback is None:
            return [f"callback {ast.unparse(node)!r} cannot be told; teach sdk_surface its form"]
    try:
        if method == "add_shutdown_callback":
            context = SimpleNamespace(_shutdown_callbacks=[])
            JobContext.add_shutdown_callback(context, callback)  # type: ignore[arg-type]
            (registered,) = context._shutdown_callbacks
            run = registered("reason")  # as the job runner calls it
            if not inspect.iscoroutine(run):
                return ["shutdown callback does not give a coroutine"]
            asyncio.run(run)
            return []
        if method == "register_rpc_method":
            if not inspect.iscoroutinefunction(callback):
                return ["RPC handler is not an async function"]
            _accepts(callback, 1)
            return []
        events = module.events(call.args[0])
        if not events:
            return ["event names cannot be told"]
        known, modules = EMITTERS[owner]
        arity = _emitted(modules)
        for event in events:
            if event not in typing.get_args(known) or event not in arity:
                return [f"{owner.__name__} has no event {event!r}"]
            rtc.EventEmitter[str]().on(event, callback)  # refuses an async function
            positional = [
                p
                for p in inspect.signature(callback).parameters.values()
                if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
            ]
            _accepts(callback, min(arity[event], len(positional)))  # as emit calls it
    except Exception as exc:
        return [f"{type(exc).__name__}: {exc}"]
    return []


def _bind(owner: Any, name: str, call: ast.Call) -> str | None:
    if any(isinstance(a, ast.Starred) for a in call.args) or any(
        k.arg is None for k in call.keywords
    ):
        return "star arguments cannot be checked"
    static = inspect.getattr_static(owner, name, None)
    target = getattr(owner, name, None)
    if not callable(target):
        return "is called but is not a method of the class"
    args = [object()] * len(call.args)
    if inspect.isfunction(static) and not inspect.ismodule(owner):
        args = [object(), *args]  # self
    try:
        inspect.signature(target).bind(*args, **{k.arg: object() for k in call.keywords if k.arg})
    except TypeError as exc:
        return f"arguments do not bind: {exc}"
    return None


def scan(sources: dict[str, str] | None = None) -> Report:
    """Check the package; ``sources`` replaces modules by name (for the guard's own tests)."""
    texts = {p.name: p.read_text() for p in sorted(PACKAGE.glob("*.py"))} | (sources or {})
    classes = {
        node.name: node
        for text in texts.values()
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.ClassDef)
    }
    report = Report()
    for name, text in texts.items():
        module = _Module(name, text, classes)
        for node in ast.walk(module.tree):
            _check(module, node, report)
    return report


def _check(module: _Module, node: ast.AST, report: Report) -> None:
    called = False
    if isinstance(node, ast.Attribute):
        base, attr = node.value, node.attr
        parent = module.parents.get(node)
        called = isinstance(parent, ast.Call) and parent.func is node
    elif (
        isinstance(node, ast.Call)
        and ast.unparse(node.func) == "getattr"
        and isinstance(node.args[1], ast.Constant)
    ):
        base, attr = node.args[0], str(node.args[1].value)
    else:
        return
    owners = module.types(base)
    if not owners:
        if isinstance(base, ast.Name) and base.id == "ctx" and module.local(base, "ctx") is None:
            report.problems.append(f"{module.name}:{base.lineno} ctx of unknown type")
        return
    where = f"{module.name}:{node.lineno} {ast.unparse(base)}.{attr}"
    having = [o for o in owners if _has(o, attr)]
    if not having:
        report.problems.append(f"{where}: {owners[0].__name__} has no such attribute")
        return
    owner = having[0]
    label = f"{owner.__name__.rsplit('.', 1)[-1]}.{attr}"
    report.uses.add(label + ("()" if called else ""))
    if not called:
        return
    call = typing.cast(ast.Call, module.parents[node])
    if (problem := _bind(owner, attr, call)) is not None:
        report.problems.append(f"{where}: {problem}")
    if attr in SINKS:
        report.callbacks.add(f"{module.name} {label}")
        report.problems += [f"{where}: {p}" for p in _register(owner, attr, call, module)]
    elif any(isinstance(a, ast.Lambda) for a in [*call.args, *(k.value for k in call.keywords)]):
        report.problems.append(f"{where}: a callback to a method sdk_surface does not know")
