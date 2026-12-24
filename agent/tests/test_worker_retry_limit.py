"""The worker's connect retries (P-426): the limit the server is built with, and the pinned SDK's
retry formula that the limit's derivation relies on (tests/test_worker_stop_limits.py)."""

from __future__ import annotations

import inspect

from livekit.agents import AgentServer

from receptionist import agent


def test_the_server_gives_up_after_the_derived_number_of_tries() -> None:
    assert agent.WORKER_MAX_RETRY == 180
    assert agent.server._max_retry == agent.WORKER_MAX_RETRY


def test_the_pinned_sdk_still_pauses_and_gives_up_as_the_limit_assumes() -> None:
    source = inspect.getsource(AgentServer._connection_task)
    assert "retry_delay = min(retry_count * 2, 10)" in source
    assert "if retry_count >= self._max_retry:" in source
