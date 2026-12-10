"""Telephony P3 (worker side): the handoff listener pool and the handoff-off escalate tool.

Hermetic, like the rest of the suite: no socket is opened (the listener is a recording double of
``web.TCPSite``) and the model-facing tools are driven through their functions only.
"""

from __future__ import annotations

from typing import Any, ClassVar, cast
from unittest import mock

import pytest
from aiohttp import web
from livekit.agents import llm

from receptionist.agent import INSTRUCTIONS, LIVE_TRANSFER_RULE, Receptionist, without_live_transfer
from receptionist.config import ConfigError, HandoffSettings, load_handoff_settings
from receptionist.frappe_client import FrappeClient
from receptionist.handoff_endpoint import HandoffEndpoint
from receptionist.secrets import Secret

ORIGIN = "http://127.0.0.1:5173"
ENV: dict[str, str] = {
    "HANDOFF_ENDPOINT_ENABLED": "true",
    "HANDOFF_ENDPOINT_PORT": "8800",
    "HANDOFF_STAFF_ORIGIN": ORIGIN,
    "LIVEKIT_API_KEY": "MARKER-livekit-key",
    "LIVEKIT_API_SECRET": "MARKER-livekit-secret-synthetic-0123456789",
}


def settings(**overrides: Any) -> HandoffSettings:
    fields: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": 8800,
        "staff_origin": ORIGIN,
        "livekit_api_key": Secret("MARKER-livekit-key"),
        "livekit_api_secret": Secret("MARKER-livekit-secret-synthetic-0123456789"),
    }
    return HandoffSettings(**{**fields, **overrides})


# --- 1. the listener pool: one port per concurrent call --------------------------------------


class PoolSite:
    """Stands in for ``web.TCPSite``: a port is held from ``start`` until its runner is cleaned up,
    and a held port refuses a second bind, as a real socket would."""

    held: ClassVar[set[int]] = set()
    attempts: ClassVar[list[int]] = []

    def __init__(self, runner: Any, host: str, port: int) -> None:
        self.runner, self.host, self.port = runner, host, port

    async def start(self) -> None:
        PoolSite.attempts.append(self.port)
        if self.port in PoolSite.held:
            raise OSError("synthetic: address already in use")
        PoolSite.held.add(self.port)
        # aiohttp's runner stops every registered site on cleanup: that releases the port here too.
        registry: Any = self.runner
        registry._reg_site(self)

    async def stop(self) -> None:
        PoolSite.held.discard(self.port)


@pytest.fixture
def pool(monkeypatch: pytest.MonkeyPatch) -> Any:
    PoolSite.held, PoolSite.attempts = set(), []
    monkeypatch.setattr(web, "TCPSite", PoolSite)
    yield PoolSite
    PoolSite.held.clear()


async def test_concurrent_calls_each_get_their_own_listener_from_the_pool(pool: Any) -> None:
    first, second, third = (
        HandoffEndpoint(mock.AsyncMock(), settings(port_span=3)) for _ in range(3)
    )
    assert await first.start() is True
    assert await second.start() is True
    assert await third.start() is True
    assert [first.bound_port, second.bound_port, third.bound_port] == [8800, 8801, 8802]
    assert pool.held == {8800, 8801, 8802}

    # A fourth call finds the pool full: no listener, and the call carries on without one.
    fourth = HandoffEndpoint(mock.AsyncMock(), settings(port_span=3))
    assert await fourth.start() is False
    assert fourth.bound_port is None

    # When an earlier call ends, its port is free again for the next call.
    await first.aclose()
    assert first.bound_port is None
    assert 8800 not in pool.held
    late = HandoffEndpoint(mock.AsyncMock(), settings(port_span=3))
    assert await late.start() is True
    assert late.bound_port == 8800
    for endpoint in (second, third, late):
        await endpoint.aclose()


async def test_a_pool_of_one_is_the_single_fixed_port_as_before(pool: Any) -> None:
    holder = HandoffEndpoint(mock.AsyncMock(), settings())
    assert await holder.start() is True
    assert holder.bound_port == 8800
    other = HandoffEndpoint(mock.AsyncMock(), settings())
    assert await other.start() is False  # the same single-port behaviour as before the pool
    await holder.aclose()
    await other.aclose()


async def test_the_pool_never_binds_outside_its_range(pool: Any) -> None:
    endpoint = HandoffEndpoint(mock.AsyncMock(), settings(port=8800, port_span=2))
    assert await endpoint.start() is True
    assert pool.attempts == [8800]
    await endpoint.aclose()


@pytest.mark.parametrize("span", ["0", "33", "two", "-1"])
def test_the_pool_span_is_bounded(span: str) -> None:
    with pytest.raises(ConfigError, match="HANDOFF_ENDPOINT_PORT_SPAN"):
        load_handoff_settings({**ENV, "HANDOFF_ENDPOINT_PORT_SPAN": span})


def test_the_pool_must_stay_inside_the_port_range() -> None:
    env = {**ENV, "HANDOFF_ENDPOINT_PORT": "65535", "HANDOFF_ENDPOINT_PORT_SPAN": "2"}
    with pytest.raises(ConfigError, match="HANDOFF_ENDPOINT_PORT_SPAN"):
        load_handoff_settings(env)


def test_the_pool_span_defaults_to_one_and_is_read_when_set() -> None:
    default = load_handoff_settings(ENV)
    assert default is not None and default.port_span == 1
    wide = load_handoff_settings({**ENV, "HANDOFF_ENDPOINT_PORT_SPAN": "4"})
    assert wide is not None and wide.port_span == 4


# --- 2. call-6 defect (design §4.4): handoff off means no live-transfer offer -----------------


def _agent(*, handoff_enabled: bool) -> Receptionist:
    frappe = FrappeClient.__new__(FrappeClient)  # no network: the tools are not called here
    return Receptionist(frappe, handoff_enabled=handoff_enabled)


def _escalate_schema(agent: Receptionist) -> dict[str, Any]:
    tool = llm.ToolContext(agent.tools).function_tools["escalate"]
    if isinstance(tool, llm.RawFunctionTool):
        raw = cast(dict[str, Any], tool.info.raw_schema)
        return cast(dict[str, Any], raw["parameters"]["properties"]["request_type"])
    assert isinstance(tool, llm.FunctionTool)
    schema = llm.utils.build_legacy_openai_schema(tool)
    return cast(dict[str, Any], schema["function"]["parameters"]["properties"]["request_type"])


def test_with_handoff_off_the_model_is_not_offered_a_live_transfer() -> None:
    agent = _agent(handoff_enabled=False)
    assert "warm_transfer" not in _escalate_schema(agent)["enum"]
    assert "callback" in _escalate_schema(agent)["enum"]
    assert "warm_transfer" not in str(agent.instructions)
    assert sum(getattr(t.info, "name", None) == "escalate" for t in agent.tools) == 1


def test_with_handoff_on_the_live_transfer_stays_available() -> None:
    agent = _agent(handoff_enabled=True)
    assert "warm_transfer" in _escalate_schema(agent)["enum"]
    assert "warm_transfer" in str(agent.instructions)


def test_the_live_transfer_rule_is_in_the_instructions_so_the_swap_is_real() -> None:
    assert LIVE_TRANSFER_RULE in INSTRUCTIONS
    assert LIVE_TRANSFER_RULE not in without_live_transfer(INSTRUCTIONS)
    with pytest.raises(RuntimeError):
        without_live_transfer("no such rule here")
