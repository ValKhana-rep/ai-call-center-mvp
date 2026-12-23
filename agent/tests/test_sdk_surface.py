"""Every attribute and call of ours on the SDK's JobContext, Room, participants, AgentSession and
server API exists on the pinned SDK and accepts our arguments, and every callback has a form the
SDK accepts. The list is derived from the package by ``tests.sdk_surface``: a new use is checked
without editing anything here."""

from __future__ import annotations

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
