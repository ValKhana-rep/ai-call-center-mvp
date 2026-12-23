"""S1-4c F2: the caller's RPC channel after a recovery, and the booking lines of a recovery seed.

Real ``Receptionist`` agents and ``CallerChannel``s over the contract fake, which carries the
server's rules. The route reads only which AI session the supervisor has adopted; a small fake
supervisor says so. Refusals are asserted by reply, status and code only.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast

import pytest
from livekit.agents import Agent, AgentSession, llm
from livekit.agents.llm import FunctionToolCall

from receptionist import recovery
from receptionist.agent import Receptionist
from receptionist.caller_channel import (
    RPC_CHOICE,
    RPC_CODE,
    RPC_STATE,
    STATUS_INSTRUCTIONS,
)
from receptionist.config import ApiCredential
from receptionist.model_session import ModelSession
from receptionist.recovery import RecoveryContext, RecoveryStarter, build_call_block
from tests.booking_support import CONFIRM, OWN_APPOINTMENT, OWN_VERSION, seed_booking
from tests.contract_fake import FakeSite
from tests.fake_llm import FakeLLM, FakeLLMResponse
from tests.session_support import CALLER_EMAIL, COMPLETE, Call, open_call, seed_contacts
from tests.test_caller_channel import CALLER, OTHER, SLOT_1400, SLOT_1500, FakeParticipant, wrong

UNSETTLED_LINE = "A booking, change or cancellation may already have been made"
NOT_CONFIRMED = "(not confirmed; propose it again"
CHECK_AVAILABILITY = "check availability again"
CONFIRMED = STATUS_INSTRUCTIONS["confirmed"]
VERIFIED = STATUS_INSTRUCTIONS["verified"]
NOT_ACCEPTED = STATUS_INSTRUCTIONS["not_accepted"]


class Supervisor:
    """What the caller route reads from the supervisor: the AI session it has adopted, or none."""

    def __init__(self) -> None:
        self.ai_session: Any = None

    def adopt(self, agent: Receptionist | None) -> None:
        self.ai_session = None if agent is None else SimpleNamespace(agent=agent)


@dataclass
class Rig:
    site: FakeSite
    call: Call
    sup: Supervisor
    route: Any  # receptionist.caller_channel.CallerRoute
    room: FakeParticipant
    notes: list[str]

    def new_agent(self) -> Receptionist:
        """A new AI session of this call, built the way the factory builds one."""
        return Receptionist(self.call.client, trusted=self.call.trusted, clock=self._clock)

    def _clock(self) -> Any:
        return self.site.now

    def recover(self) -> Receptionist:
        """The adopted session closes and a new one is adopted (the server state carries over)."""
        self.sup.adopt(None)
        agent = self.new_agent()
        self.sup.adopt(agent)
        return agent


@asynccontextmanager
async def rig(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> AsyncIterator[Rig]:
    from receptionist.caller_channel import AdoptedAgent, CallerRoute

    seed_contacts(site)
    seed_booking(site)
    notes: list[str] = []
    sup = Supervisor()
    async with open_call(site, credential, trusted_credential) as call:
        route = CallerRoute(
            adopted=AdoptedAgent(lambda: sup.ai_session),
            caller_identity=lambda: CALLER,
            notify=notes.append,
        )
        room = FakeParticipant()
        route.register(room)
        yield Rig(site, call, sup, route, room, notes)


def count(site: FakeSite, path: str) -> int:
    return [r.path for r in site.requests].count(path)


def gate(owner: Any, name: str) -> asyncio.Event:
    """Hold the owner's method ``name`` until the returned event is set (the reply is late)."""
    opened = asyncio.Event()
    real = getattr(owner, name)

    async def held(*args: Any, **kwargs: Any) -> Any:
        await opened.wait()
        return await real(*args, **kwargs)

    setattr(owner, name, held)
    return opened


async def settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def verify(r: Rig, agent: Receptionist) -> None:
    await agent._verification.tools.verify_customer(CALLER_EMAIL)
    code = r.site.take_inbox_code()
    assert (await r.room.invoke(RPC_CODE, {"code": code}))["result"] == "verified"


async def propose(r: Rig, agent: Receptionist, slot: str = SLOT_1400) -> str:
    await agent._booking.tools.propose_booking("book", slot_id=slot)
    choice = (await r.room.invoke(RPC_STATE))["confirmation"]
    assert choice is not None
    return str(choice["ref"])


async def answer(r: Rig, ref: str, *, approved: bool = True) -> dict[str, Any]:
    return cast(dict[str, Any], await r.room.invoke(RPC_CHOICE, {"ref": ref, "approved": approved}))


class FakeAgentSession:
    """Stands in for the SDK's AgentSession: a close, a history and usage."""

    def __init__(self) -> None:
        self.history = llm.ChatContext.empty()
        self.usage = "usage"
        self.closed = False

    def on(self, event: str, handler: Any) -> None:
        return None

    async def aclose(self) -> None:
        self.closed = True


def model_session(agent: Receptionist) -> ModelSession:
    return ModelSession(cast(Any, FakeAgentSession()), lambda usage, token=None: None, agent=agent)


def record_of(agent: Receptionist) -> Callable[[], str]:
    """The booking record of one session, as the recovery starter reads it."""
    return lambda: agent.booking_record()


async def seed_of(
    monkeypatch: pytest.MonkeyPatch,
    *,
    booking: Callable[[], str] | None = None,
    note: tuple[str, str, str | None] | None = None,
) -> str:
    """The text of the recovery seed a starter builds after this call's close."""
    seeds: list[llm.ChatContext] = []

    async def fixed_status(trusted: Any) -> str:
        return "verified"

    monkeypatch.setattr(recovery, "read_verification", fixed_status)

    class Factory:
        async def start(self, seed: llm.ChatContext | None = None) -> Any:
            assert seed is not None
            seeds.append(seed)
            return SimpleNamespace(closed=False)

    context = RecoveryContext(now_ms=lambda: 0)
    if note is not None:
        context.note_escalation(*note)
    starter = RecoveryStarter(
        factory=cast(Any, Factory()),
        trusted=cast(Any, object()),
        context=context,
        reason_of=lambda: "unanswered",
        origin_of=lambda: "post",
        on_started=lambda session: None,
        booking=booking,
    )
    await starter.start()
    return str(cast(Any, seeds[0].items[0]).text_content)


async def book_cut_short(r: Rig, agent: Receptionist) -> None:
    """A booking is sent and its answer never comes: the running tool is cancelled, as the SDK
    does when the session is interrupted. The proposal stays in flight."""
    sent, never = asyncio.Event(), asyncio.Event()
    real = r.call.client.call

    async def hung(method: str, params: Any = None, **kwargs: Any) -> Any:
        if method == "booking.book":
            sent.set()
            await never.wait()
        return await real(method, params, **kwargs)

    r.call.client.call = hung  # type: ignore[method-assign]
    task = asyncio.ensure_future(agent._booking.tools.book(SLOT_1400))
    await sent.wait()
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    r.call.client.call = real  # type: ignore[method-assign]


# --- the caller's channel follows the adopted session ----------------------------------------


async def test_the_code_reaches_the_newest_session_after_one_and_two_recoveries(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with rig(site, credential, trusted_credential) as r:
        old = r.recover()
        await old._verification.tools.verify_customer(CALLER_EMAIL)
        old_calls: list[str] = []
        real_submit = old.verification_entry.submit  # type: ignore[union-attr]

        async def spy(code: str) -> str:
            old_calls.append(code)
            return await real_submit(code)

        old.verification_entry.submit = spy  # type: ignore[union-attr,method-assign]
        middle = r.recover()
        await middle._verification.tools.verify_customer(CALLER_EMAIL)
        newest = r.recover()
        await newest._verification.tools.verify_customer(CALLER_EMAIL)
        code = site.take_inbox_code()
        assert (await r.room.invoke(RPC_CODE, {"code": code}))["result"] == "verified"
        assert old_calls == []  # the old session's entry is never called
        assert count(site, COMPLETE) == 1


async def test_the_yes_reaches_the_newest_proposal_once_after_one_and_two_recoveries(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with rig(site, credential, trusted_credential) as r:
        first = r.recover()
        await verify(r, first)
        second = r.recover()
        ref = await propose(r, second)
        assert (await answer(r, ref))["result"] == "confirmed"
        assert (await answer(r, ref))["result"] == "confirmed"  # duplicate: not sent again
        third = r.recover()
        ref_three = await propose(r, third, SLOT_1500)
        assert (await answer(r, ref_three))["result"] == "confirmed"
        assert count(site, CONFIRM) == 2
        assert r.notes == [VERIFIED, CONFIRMED, CONFIRMED]


async def test_the_old_proposal_ref_is_refused_after_a_recovery_with_no_server_call(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with rig(site, credential, trusted_credential) as r:
        old = r.recover()
        await verify(r, old)
        old_ref = await propose(r, old)
        r.recover()
        told, sent = list(r.notes), len(site.requests)
        assert await answer(r, old_ref) == {"result": "superseded"}
        assert count(site, CONFIRM) == 0
        assert len(site.requests) == sent and r.notes == told


@pytest.mark.parametrize(
    "moment", ["staff live", "staff on hold", "recovery starting", "after the end"]
)
async def test_with_no_adopted_session_nothing_is_pending_and_no_server_call_is_made(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    moment: str,
) -> None:
    async with rig(site, credential, trusted_credential) as r:
        old = r.recover()
        await verify(r, old)
        ref = await propose(r, old)
        r.sup.adopt(None)  # staff have the call, or it is on hold, starting or has ended
        told, sent = list(r.notes), len(site.requests)
        assert await r.room.invoke(RPC_STATE) == {
            "result": "ok",
            "verification": None,
            "confirmation": None,
        }, moment
        assert await r.room.invoke(RPC_CODE, {"code": "123456"}) == {"result": "no_challenge"}
        assert await r.room.invoke(RPC_CHOICE, {"ref": ref, "approved": True}) == {
            "result": "superseded"
        }
        assert len(site.requests) == sent and r.notes == told


async def test_a_session_still_starting_or_closed_late_never_answers(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with rig(site, credential, trusted_credential) as r:
        starting = r.new_agent()  # built by the factory, not yet adopted
        await starting._verification.tools.verify_customer(CALLER_EMAIL)
        code = site.take_inbox_code()
        sent = len(site.requests)
        assert await r.room.invoke(RPC_STATE) == {
            "result": "ok",
            "verification": None,
            "confirmation": None,
        }
        assert await r.room.invoke(RPC_CODE, {"code": code}) == {"result": "no_challenge"}
        assert len(site.requests) == sent
        r.sup.adopt(starting)  # the start is done: the same session now answers
        assert (await r.room.invoke(RPC_STATE))["verification"] is not None
        assert await r.room.invoke(RPC_CODE, {"code": code}) == {"result": "verified"}
        assert r.notes == [VERIFIED]
        r.sup.adopt(None)  # closed late: nothing answers again
        assert await r.room.invoke(RPC_CODE, {"code": code}) == {"result": "no_challenge"}


@pytest.mark.parametrize("correct", [False, True])
async def test_a_code_sent_before_the_close_is_never_told_as_rejected_to_the_new_session(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    correct: bool,
) -> None:
    async with rig(site, credential, trusted_credential) as r:
        old = r.recover()
        await old._verification.tools.verify_customer(CALLER_EMAIL)
        code = site.take_inbox_code()
        held = gate(old.verification_entry, "submit")
        request = asyncio.ensure_future(
            r.room.invoke(RPC_CODE, {"code": code if correct else wrong(code)})
        )
        await settle()
        r.recover()  # the old session closes; the new one has its own challenge
        await r.sup.ai_session.agent._verification.tools.verify_customer(CALLER_EMAIL)
        held.set()
        result = await request
        assert result["result"] == ("verified" if correct else "rejected")
        # The new session may hear that the call is verified; never a rejection it did not ask for.
        assert r.notes == ([VERIFIED] if correct else [])
        assert NOT_ACCEPTED not in r.notes


async def test_a_yes_sent_before_the_close_is_never_told_as_confirmed_to_the_new_session(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with rig(site, credential, trusted_credential) as r:
        old = r.recover()
        await verify(r, old)
        ref = await propose(r, old)
        told = list(r.notes)
        held = gate(old.customer_confirmation, "record")
        request = asyncio.ensure_future(answer(r, ref))
        await settle()
        new = r.recover()
        held.set()
        assert await request == {"result": "confirmed"}  # the server recorded the old choice
        assert count(site, CONFIRM) == 1
        assert r.notes == told  # the new session holds no such proposal, so it is not told
        assert new.customer_confirmation is not None
        assert new.customer_confirmation.pending() is None


async def test_another_participant_is_refused_before_and_after_a_recovery(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with rig(site, credential, trusted_credential) as r:
        r.recover()
        sent = len(site.requests)
        for _ in range(2):  # before the recovery, then after it
            for method, payload in (
                (RPC_STATE, ""),
                (RPC_CODE, {"code": "123456"}),
                (RPC_CHOICE, {"ref": "x", "approved": True}),
            ):
                assert await r.room.invoke(method, payload, identity=OTHER) == {
                    "result": "forbidden"
                }
            r.recover()
        assert len(site.requests) == sent
        assert r.notes == []


async def test_two_answers_at_once_across_a_recovery_announce_at_most_one(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with rig(site, credential, trusted_credential) as r:
        old = r.recover()
        await verify(r, old)
        ref = await propose(r, old)
        held = gate(old.customer_confirmation, "record")
        first = asyncio.ensure_future(answer(r, ref))
        second = asyncio.ensure_future(answer(r, ref))
        await settle()
        r.recover()
        held.set()
        results = await asyncio.gather(first, second)
        assert [res["result"] for res in results] == ["confirmed", "confirmed"]
        assert r.notes.count(CONFIRMED) <= 1
        assert count(site, CONFIRM) == 1


async def test_the_code_the_ref_and_the_token_are_in_no_log_no_status_and_no_seed(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.DEBUG)
    canary = "MARKER-canary-code-123456"
    async with rig(site, credential, trusted_credential) as r:
        old = r.recover()
        await old._verification.tools.verify_customer(CALLER_EMAIL)
        assert (await r.room.invoke(RPC_CODE, {"code": canary}))["result"] == "rejected"
        await verify(r, old)
        ref = await propose(r, old)
        assert (await answer(r, ref))["result"] == "confirmed"
        seed = await seed_of(monkeypatch, booking=lambda: "none")
    text = " ".join(rec.getMessage() for rec in caplog.records)
    for secret in (canary, ref):
        assert secret not in text and secret not in json.dumps(r.notes) and secret not in seed


async def test_the_first_session_without_a_recovery_answers_exactly_as_before(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with rig(site, credential, trusted_credential) as r:
        only = r.recover()
        direct = only.caller_channel(lambda: CALLER)
        assert direct is not None
        for method, payload in (
            (RPC_STATE, ""),
            (RPC_CODE, {"code": "123456"}),
            (RPC_CHOICE, {"ref": "r", "approved": True}),
        ):
            via_route = await r.route.handle(method, CALLER, json.dumps(payload))
            assert via_route == await direct.handle(method, CALLER, json.dumps(payload))
        await only._verification.tools.verify_customer(CALLER_EMAIL)
        via_route = await r.route.handle(RPC_STATE, CALLER, "")
        assert via_route == await direct.handle(RPC_STATE, CALLER, "")


# --- the recovered AI and bookings whose outcome is not known --------------------------------

MADE_LINE = "A booking, change or cancellation was made earlier in this call"


async def test_a_booking_unsettled_at_the_close_is_looked_up_before_any_proposal(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with rig(site, credential, trusted_credential) as r:
        agent = r.recover()
        await verify(r, agent)
        ref = await propose(r, agent)
        assert (await answer(r, ref))["result"] == "confirmed"
        await book_cut_short(r, agent)
        ms = model_session(agent)
        assert ms.booking_record() == "unsettled"  # not read before the close
        await ms.aclose()
        assert ms.booking_record() == "unsettled"  # the answer was lost: the outcome is not known
        seed = await seed_of(monkeypatch, booking=record_of(agent))
        assert UNSETTLED_LINE in seed
        assert NOT_CONFIRMED not in seed  # never "not confirmed; propose it again"
        assert SLOT_1400 not in seed and OWN_APPOINTMENT not in seed


async def test_a_booking_committed_before_the_close_gets_the_made_line(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replaces the round-0 test that expected today's "not confirmed" line after a settled
    booking (round 1, B2): a committed booking was made, whatever the proposal store still holds."""
    async with rig(site, credential, trusted_credential) as r:
        agent = r.recover()
        await verify(r, agent)
        ref = await propose(r, agent)
        assert (await answer(r, ref))["result"] == "confirmed"
        await agent._booking.tools.book(SLOT_1400)  # committed: the server answered with it
        ms = model_session(agent)
        await ms.aclose()
        assert ms.booking_record() == "made"
        seed = await seed_of(
            monkeypatch,
            note=("warm_transfer", "Wants to rebook", "book"),
            booking=record_of(agent),
        )
        assert MADE_LINE in seed
        assert NOT_CONFIRMED not in seed and "propose it again" not in seed
        assert SLOT_1400 not in seed


async def test_a_booking_committed_while_a_real_agent_session_closes_gets_the_made_line(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 1, B2: the SDK waits for a running tool, it does not cancel it. A real, started
    AgentSession whose model calls ``book`` is closed while the server still holds the booking:
    the close does not end before the tool does, the booking commits, and the seed says that a
    booking was made, never that nothing was."""
    async with rig(site, credential, trusted_credential) as r:
        agent = r.recover()
        await verify(r, agent)
        ref = await propose(r, agent)
        assert (await answer(r, ref))["result"] == "confirmed"
        sent, release = asyncio.Event(), asyncio.Event()
        real = r.call.client.call

        async def held(method: str, params: Any = None, **kwargs: Any) -> Any:
            if method == "booking.book":
                sent.set()
                await release.wait()
            return await real(method, params, **kwargs)

        r.call.client.call = held  # type: ignore[method-assign]
        script = FakeLLMResponse(
            input="book it",
            content="",
            ttft=0,
            duration=0,
            tool_calls=[
                FunctionToolCall(
                    name="book", arguments=json.dumps({"slot_id": SLOT_1400}), call_id="call-1"
                )
            ],
        )
        session: AgentSession[None] = AgentSession(llm=FakeLLM(fake_responses=[script]))
        await session.start(agent)
        run: Any = session.run(user_input="book it")  # the model calls the tool
        await asyncio.wait_for(sent.wait(), 5)
        ms = ModelSession(session, lambda usage, token=None: None, agent=agent)
        closing = asyncio.ensure_future(ms.aclose())
        done, _ = await asyncio.wait({closing}, timeout=0.2)
        assert not done  # the SDK waits for the running tool
        assert ms.booking_record() == "unsettled"
        release.set()  # the server commits the booking while the session closes
        await asyncio.wait_for(closing, 5)
        with suppress(Exception):
            await run
        r.call.client.call = real  # type: ignore[method-assign]
        assert ms.booking_record() == "made"
        seed = await seed_of(monkeypatch, booking=record_of(agent))
        assert MADE_LINE in seed and NOT_CONFIRMED not in seed


async def test_a_close_that_raised_or_was_cancelled_leaves_the_outcome_open(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
) -> None:
    class RaisingSession(FakeAgentSession):
        async def aclose(self) -> None:
            raise RuntimeError("MARKER-close")

    class HangingSession(FakeAgentSession):
        async def aclose(self) -> None:
            await asyncio.Event().wait()

    async with rig(site, credential, trusted_credential) as r:
        agent = r.recover()
        raised = ModelSession(cast(Any, RaisingSession()), lambda u, t=None: None, agent=agent)
        with pytest.raises(RuntimeError):
            await raised.aclose()
        assert raised.booking_record() == "unsettled"
        hung = ModelSession(cast(Any, HangingSession()), lambda u, t=None: None, agent=agent)
        task = asyncio.ensure_future(hung.aclose())
        await asyncio.sleep(0)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        assert hung.booking_record() == "unsettled"


async def test_a_start_that_raised_is_kept_and_its_bookings_read_as_unsettled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 1, item 7: a start that raised may have left the SDK session running, so it stays in
    the factory's list and reads as unsettled (its close never finished)."""
    from receptionist import model_session as model_session_module
    from receptionist.model_session import ModelSessionFactory

    async def failing_start(session: Any, agent: Any, room: Any, **kwargs: Any) -> None:
        raise RuntimeError("MARKER-start")

    monkeypatch.setattr(model_session_module, "AgentSession", lambda **options: FakeAgentSession())
    monkeypatch.setattr(model_session_module, "start_session", failing_start)
    factory = ModelSessionFactory(
        room=cast(Any, object()),
        guest_identity=CALLER,
        new_model=object,
        make_agent=lambda model, seed: Agent(instructions="test"),
        session_options={},
        attach_usage=lambda session: None,
        on_close=lambda event, session: None,
        usage_sink=lambda usage, token=None: None,
    )
    with pytest.raises(RuntimeError):
        await factory.start()
    assert len(factory.started) == 1 and factory.starts == 0
    assert factory.started[0].booking_record() == "unsettled"


@pytest.mark.parametrize("kind", ["cancel", "reschedule"])
async def test_a_change_or_cancellation_unsettled_at_the_close_gets_the_same_line(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    async with rig(site, credential, trusted_credential) as r:
        agent = r.recover()
        await verify(r, agent)
        if kind == "cancel":
            await agent._booking.tools.propose_booking(
                "cancel",
                appointment_id=OWN_APPOINTMENT,
                expected_version=OWN_VERSION,
                reason="plans changed",
            )
        else:
            await agent._booking.tools.propose_booking(
                "reschedule",
                appointment_id=OWN_APPOINTMENT,
                slot_id=SLOT_1500,
                expected_version=OWN_VERSION,
            )
        ref = (await r.room.invoke(RPC_STATE))["confirmation"]["ref"]
        assert (await answer(r, ref))["result"] == "confirmed"
        sent, never = asyncio.Event(), asyncio.Event()
        real = r.call.client.call

        async def hung(method: str, params: Any = None, **kwargs: Any) -> Any:
            if method.startswith("booking."):
                sent.set()
                await never.wait()
            return await real(method, params, **kwargs)

        r.call.client.call = hung  # type: ignore[method-assign]
        if kind == "cancel":
            task = asyncio.ensure_future(
                agent._booking.tools.cancel(OWN_APPOINTMENT, OWN_VERSION, "plans changed")
            )
        else:
            task = asyncio.ensure_future(
                agent._booking.tools.reschedule(OWN_APPOINTMENT, SLOT_1500, OWN_VERSION)
            )
        await sent.wait()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        r.call.client.call = real  # type: ignore[method-assign]
        ms = model_session(agent)
        await ms.aclose()
        seed = await seed_of(monkeypatch, booking=record_of(agent))
        assert UNSETTLED_LINE in seed and NOT_CONFIRMED not in seed


async def test_a_store_that_cannot_be_read_gets_the_same_line(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with rig(site, credential, trusted_credential) as r:
        agent = r.recover()
        await verify(r, agent)
        ms = model_session(agent)
        await ms.aclose()

        def broken() -> Any:
            raise RuntimeError("MARKER-store")

        monkeypatch.setattr(agent._booking.store, "current", broken)
        assert ms.booking_record() == "unsettled"
        seed = await seed_of(monkeypatch, booking=record_of(agent))
        assert UNSETTLED_LINE in seed and NOT_CONFIRMED not in seed


async def test_the_seed_tells_the_recovered_ai_to_check_availability_and_holds_no_ref(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with rig(site, credential, trusted_credential) as r:
        agent = r.recover()
        await verify(r, agent)
        ref = await propose(r, agent)
    seed = await seed_of(
        monkeypatch,
        note=("warm_transfer", "Wants to rebook", "book"),
        booking=lambda: "none",
    )
    assert CHECK_AVAILABILITY in seed.lower()
    assert "propose it again" in seed
    assert ref not in seed and "confirmation" not in seed and "token" not in seed.lower()


async def test_the_preamble_keeps_committed_bookings_and_drops_only_the_offer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 1, B3: an unconfirmed offer is gone; bookings already made still stand, and the seed
    says how to look them up. It must not contradict the booking lines."""
    seed = await seed_of(monkeypatch, booking=lambda: "made")
    assert "An offer that was not confirmed is gone" in seed
    assert "still stand" in seed and "get_my_appointments" in seed
    assert "carries over" not in seed and "Nothing booked" not in seed


def test_the_unsettled_booking_line_names_no_slot_appointment_token_or_ref() -> None:
    block, _kept = build_call_block(None, "unanswered", [], None, booking="unsettled")
    line = block.split("\n")[3]
    assert line.startswith(UNSETTLED_LINE)
    assert "slot" not in line and "APP-" not in line and "token" not in line


def test_the_made_booking_line_names_no_slot_appointment_token_or_ref() -> None:
    block, _kept = build_call_block(None, "unanswered", [], None, booking="made")
    line = block.split("\n")[3]
    assert line.startswith(MADE_LINE)
    assert "slot" not in line and "APP-" not in line and "token" not in line


async def test_two_answers_at_once_without_a_recovery_announce_at_most_one(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    """Round 1, item 4: one channel per session keeps one answer lock. Two requests for one
    proposal with no recovery between them are announced once."""
    async with rig(site, credential, trusted_credential) as r:
        agent = r.recover()
        await verify(r, agent)
        ref = await propose(r, agent)
        held = gate(agent.customer_confirmation, "record")
        first = asyncio.ensure_future(answer(r, ref))
        second = asyncio.ensure_future(answer(r, ref))
        await settle()
        held.set()
        results = await asyncio.gather(first, second)
        assert [res["result"] for res in results] == ["confirmed", "confirmed"]
        assert r.notes.count(CONFIRMED) == 1
        assert count(site, CONFIRM) == 1
