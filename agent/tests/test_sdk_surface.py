"""Every attribute and call of ours on the SDK's JobContext, Room, participants, AgentSession and
server API exists on the pinned SDK and accepts our arguments, and every callback has a form the
SDK accepts. The list is derived from the package by ``tests.sdk_surface``: a new use is checked
without editing anything here."""

from __future__ import annotations

import textwrap

import pytest

from tests.sdk_surface import PACKAGE, scan


def test_every_use_of_the_sdk_fits_the_pinned_version() -> None:
    report = scan()
    assert report.problems == []
    # The scan still sees the parts that matter: an empty scan would pass the line above.
    assert {
        "JobContext.add_shutdown_callback()",
        "JobContext.connect()",
        "JobContext.shutdown()",
        "Room.on()",
        "LocalParticipant.register_rpc_method()",
        "LocalParticipant.unpublish_track()",
        "AgentSession.start()",
        "AgentSession.on()",
        "RoomService.delete_room()",
    } <= report.uses
    assert {
        "agent.py JobContext.add_shutdown_callback",
        "agent.py Room.on",
        "handoff.py Room.on",
        "spend.py RealtimeSession.on",
        "caller_channel.py LocalParticipant.register_rpc_method",
    } <= report.callbacks


@pytest.mark.parametrize(
    ("module", "old", "new", "problem"),
    [
        (  # the fault that stopped every real call: the object, which has no __code__
            "agent.py",
            "add_shutdown_callback(shutdown.__call__)",
            "add_shutdown_callback(shutdown)",
            "has no attribute '__code__'",
        ),
        ("agent.py", "await ctx.connect()", "await ctx.connect_room()", "no such attribute"),
        ("agent.py", "await ctx.connect()", "await ctx.connect(timeout=1)", "do not bind"),
        (
            "agent.py",
            "def on_participant_connected(",
            "async def on_participant_connected(",
            "Cannot register an async callback",
        ),
        ("agent.py", '"participant_disconnected", on', '"participant_gone", on', "has no event"),
        (
            "agent.py",
            "add_shutdown_callback(shutdown.__call__)",
            "add_shutdown_callback(make_shutdown(shutdown))",
            "cannot be told",
        ),
    ],
)
def test_the_scan_reports_a_use_that_does_not_fit(
    module: str, old: str, new: str, problem: str
) -> None:
    source = (PACKAGE / module).read_text()
    assert old in source
    problems = scan({module: source.replace(old, new)}).problems
    assert any(problem in found for found in problems), problems


FORMS_HEADER = """\
import functools
from functools import partial

from livekit.agents import JobContext


def handler(participant: object, extra: int) -> None:
    return None


async def async_handler(participant: object) -> None:
    return None


async def entry(ctx: JobContext) -> None:
"""


def _forms_problems(body: str) -> list[str]:
    """The problems the scan finds in ``body``, the inside of the entrypoint ``entry``."""
    source = FORMS_HEADER + textwrap.indent(textwrap.dedent(body), "    ")
    return [found for found in scan({"forms.py": source}).problems if found.startswith("forms.py")]


def test_the_scan_accepts_a_decorator_and_a_partial_the_sdk_takes() -> None:
    assert (
        _forms_problems(
            """\
        @ctx.room.on("participant_connected")
        def on_connected(participant: object) -> None:
            return None

        ctx.room.on("participant_connected", partial(handler, 1))
        ctx.room.on("participant_connected", functools.partial(handler, 1))
        """
        )
        == []
    )


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        (  # a decorated callback is still judged by the SDK
            '@ctx.room.on("participant_connected")\n'
            "async def on_connected(participant: object) -> None:\n    return None\n",
            "Cannot register an async callback",
        ),
        (
            '@ctx.room.on("participant_gone")\ndef on_gone(participant: object) -> None:\n'
            "    return None\n",
            "has no event 'participant_gone'",
        ),
        (
            '@ctx.room.on("participant_connected", None, None)\n'
            "def on_connected(participant: object) -> None:\n    return None\n",
            "do not bind",
        ),
        (  # the SDK is given what the lower decorator returns, which is not the function we see
            '@ctx.room.on("participant_connected")\n@to_async\n'
            "def on_connected(participant: object) -> None:\n    return None\n",
            "callback not given by position",
        ),
        (  # one argument and no decorator: still not a callback
            'ctx.room.on("participant_connected")\n',
            "callback not given by position",
        ),
        (
            'ctx.room.on("participant_connected", partial(handler))\n',
            "missing a required argument",
        ),
        (
            'ctx.room.on("participant_connected", partial(handler, 1, nope=2))\n',
            "has incorrect arguments",
        ),
        (
            'ctx.room.on("participant_connected", partial(make(), 1))\n',
            "cannot be told",
        ),
        (
            'ctx.room.on("participant_connected", partial(handler, *args))\n',
            "cannot be told",
        ),
        (  # the SDK reads __code__ of a shutdown callback: a partial has none
            "ctx.add_shutdown_callback(partial(async_handler))\n",
            "has no attribute '__code__'",
        ),
    ],
)
def test_the_scan_refuses_a_decorator_or_partial_that_does_not_fit(body: str, problem: str) -> None:
    assert any(problem in found for found in _forms_problems(body)), _forms_problems(body)
