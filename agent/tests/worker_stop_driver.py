"""Driver for tests/test_worker_stop.py (P-352): fakes the call, nothing else.

The test starts the real worker command (``python -m receptionist.agent start``) through the real
entrypoint script. A ``sitecustomize.py`` written by the test imports this module and calls
:func:`install` before the worker runs, only when ``WORKER_STOP_SCENARIO`` is set. ``install`` does
two things, and nothing else:

* it replaces the registered call entrypoint (the call is the fake; the rest of the worker is real);
* once the worker runs, it starts one fake job (``AgentServer.simulate_job`` with
  ``fake_job=True``), so the SDK's job executor, drain and shutdown callbacks run as they do for a
  real call.

The worker's own code, the SDK's CLI, the signal handling, the drain, the thread executor and the
shutdown path are all real. There is no LiveKit server and no model: the test points the worker at
a closed loopback port.

Time-stamped marks are appended to the file named by ``WORKER_STOP_MARKS``:
``ready`` (the worker runs and has its job pool), ``entry_pid_<pid>`` (the process the fake call
runs in), ``entry_start``, ``entry_end`` (the fake call returned), ``callback`` (the call's shutdown
callback ran).
"""

from __future__ import annotations

import asyncio
import os
import time

from livekit.agents import AgentServer, JobContext

SCENARIO_ENV = "WORKER_STOP_SCENARIO"
MARKS_ENV = "WORKER_STOP_MARKS"
# "ends": the fake call finishes by itself after CALL_SECONDS. "never": it never finishes.
# "idle": no call at all; the worker only runs.
CALL_SECONDS = 2.0


def mark(name: str) -> None:
    with open(os.environ[MARKS_ENV], "a", encoding="utf-8") as handle:
        handle.write(f"{time.time():.6f} {name}\n")


async def _on_shutdown() -> None:
    mark("callback")


async def fake_call(ctx: JobContext) -> None:
    """The fake call. It registers the same kind of shutdown callback the real call does."""
    mark(f"entry_pid_{os.getpid()}")
    mark("entry_start")
    ctx.add_shutdown_callback(_on_shutdown)
    if os.environ[SCENARIO_ENV] == "ends":
        await asyncio.sleep(CALL_SECONDS)
        mark("entry_end")
        ctx.shutdown(reason="fake call ended")
        return
    # Never finishes. Only the drain limit, or the shutdown the drain sends, reaches it.
    await asyncio.Event().wait()


async def _launch(server: AgentServer) -> None:
    # The job pool exists once run() has set the worker up; then the worker can take a job.
    while getattr(server, "_proc_pool", None) is None:
        await asyncio.sleep(0.05)
    mark("ready")
    if os.environ[SCENARIO_ENV] != "idle":
        await server.simulate_job("worker-stop-test-room", fake_job=True)


def install() -> None:
    if SCENARIO_ENV not in os.environ:
        return
    original_run = AgentServer.run

    async def run(self: AgentServer, *, devmode: bool = False, unregistered: bool = False) -> None:
        # Private attributes, set before the SDK builds its job pool from them: the test's own
        # call entrypoint, and a health port the system chooses at the bind (production: 8081). A
        # port picked earlier can be taken by then: the worker's run then fails, it drains by
        # itself, and the first SIGTERM ends it like a second one.
        self._entrypoint_fnc = fake_call
        self._port = 0
        # gather keeps the launcher referenced; it ends once the fake job is launched.
        await asyncio.gather(
            original_run(self, devmode=devmode, unregistered=unregistered), _launch(self)
        )

    AgentServer.run = run  # type: ignore[method-assign]
