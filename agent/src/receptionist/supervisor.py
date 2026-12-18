"""The call supervisor (B-prime): a resident job-level driver for one receptionist call.

The job stays in the room for the whole call. The AI model is one ``AgentSession`` that the
supervisor opens and closes; between sessions the job holds the room, the guest's identity and
the state machine (:mod:`receptionist.call_state`). Every input (a participant join or leave, a
capability request, a floor verification, a timer) is processed one at a time under a lock: the
state machine steps, then the transition's effects run in their listed order.

The supervisor never reads a secret and never logs a value: audit and log lines name events and
exception classes only. Room metadata is written only by the worker, only when the epoch changes,
latest value wins, and the epoch never goes down.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Coroutine
from typing import Any, Final, Protocol

from receptionist import call_contract as cc
from receptionist.call_state import (
    CallStateMachine,
    CallStateSettings,
    Event,
    Refused,
    Transition,
)
from receptionist.floor import FloorController, FloorPorts

logger = logging.getLogger(__name__)


class AISession(Protocol):
    async def aclose(self) -> None: ...


class SupervisorPorts(Protocol):
    """Everything the supervisor does to the outside world. The worker's adapter implements it;
    tests implement it with fakes. Names here are the only room calls the supervisor makes."""

    floor: FloorPorts

    def now_ms(self) -> int: ...

    def audit(self, name: str) -> None: ...

    async def start_ai_session(self) -> AISession: ...

    async def unpublish_ai_audio(self) -> None: ...

    async def revoke_pending_grants(self) -> None: ...

    async def remove_participant(self, identity: str, revoke_token_ts_ms: int) -> None: ...

    async def delete_room(self) -> None: ...

    async def write_metadata(self, payload: bytes) -> None: ...

    async def effect(self, name: str) -> None: ...


def disconnect_reason(livekit_name: str) -> str:
    """The state machine's reason for a LiveKit disconnect reason name."""
    return cc.DISCONNECT_REASONS.get(livekit_name, cc.REASON_REMOVED)


class CallSupervisor:
    def __init__(
        self,
        ports: SupervisorPorts,
        *,
        guest_identity: str,
        settings: CallStateSettings | None = None,
    ) -> None:
        self._ports = ports
        self._guest_identity = guest_identity
        self._machine = CallStateMachine(settings)
        self._floor = FloorController(ports.floor, self._identity_for)
        self._lock = asyncio.Lock()
        self._ai: AISession | None = None
        self._recovery_seq = 0
        self._tasks: set[asyncio.Task[Any]] = set()
        self._timer: asyncio.TimerHandle | None = None
        self._admissions_closed = False
        self._meta_latest: tuple[int, bytes] | None = None
        self._meta_written = 0
        self._meta_task: asyncio.Task[None] | None = None
        self._finalizer: asyncio.Task[None] | None = None
        self._keepalive: asyncio.Task[None] | None = None
        self._done = asyncio.Event()

    # -- read-only views -----------------------------------------------------------------------

    @property
    def machine(self) -> CallStateMachine:
        return self._machine

    @property
    def ai_session(self) -> AISession | None:
        return self._ai

    @property
    def done(self) -> asyncio.Event:
        """Set when the call has ended (the end flush has run). The entrypoint awaits it."""
        return self._done

    @property
    def guest_identity(self) -> str:
        return self._guest_identity

    def admitting(self) -> bool:
        """Whether a human may still be admitted. False once recovery or an end has begun; the
        handoff runtime ANDs this into its own admission check."""
        return not self._admissions_closed and not self._machine.ended

    def escalation_allowed(self) -> bool:
        ctx = self._machine.ctx
        return (
            not self._machine.ended
            and ctx.state == cc.STATE_AI_ACTIVE
            and ctx.escalations < self._machine.settings.max_escalations
        )

    def _identity_for(self, role: str) -> str | None:
        if role == cc.ROLE_GUEST:
            return self._guest_identity
        if role == cc.ROLE_STAFF:
            return self._machine.ctx.staff.identity
        return None

    # -- inputs --------------------------------------------------------------------------------

    def _event(self, name: str, **fields: Any) -> Event:
        return Event(name=name, at_ms=self._ports.now_ms(), **fields)

    async def submit(self, event: Event | None = None) -> Transition | Refused | None:
        """Process one input (``None`` only advances the clock to now). Safe to call from any
        task; the lock keeps one transition at a time."""
        async with self._lock:
            now = event.at_ms if event is not None else self._ports.now_ms()
            await self._advance_timers(now)
            result: Transition | Refused | None = None
            if event is not None:
                result = await self._dispatch(event)
            self._rearm()
            return result

    def _spawn(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # -- timers --------------------------------------------------------------------------------

    def _rearm(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        nxt = self._machine.next_deadline()
        if nxt is None:
            return
        at, _name = nxt
        loop = asyncio.get_running_loop()
        delay = max(0, at - self._ports.now_ms()) / 1000
        self._timer = loop.call_at(loop.time() + delay, self._on_timer_handle)

    def _on_timer_handle(self) -> None:
        self._timer = None
        self._spawn(self.submit(None))

    async def _advance_timers(self, now: int) -> None:
        while True:
            nxt = self._machine.next_deadline()
            if nxt is None or nxt[0] > now:
                return
            at, name = nxt
            # A silence-check timer carries the stamp of the check it belongs to (row G11).
            check = self._machine.ctx.verify_seq if name == cc.TIMER_FLOOR_VERIFY else None
            await self._dispatch(Event(f"{cc.TIMER_EVENT_PREFIX}{name}", at_ms=at, check=check))

    # -- transitions ---------------------------------------------------------------------------

    async def _dispatch(self, event: Event) -> Transition | Refused:
        result = self._machine.step(event)
        if isinstance(result, Refused):
            self._ports.audit("event.refused")
            return result
        for name in result.audit:
            self._ports.audit(name)
        for index, effect in enumerate(result.effects):
            if effect == cc.EFFECT_AWAIT_FINALIZATION:
                # The finalization task runs the effects that follow (the end session last)
                # outside this serial queue, then reports finalization.done. Nothing after it
                # runs here.
                self._start_finalization(result.effects[index + 1 :])
                break
            try:
                await self._run_effect(effect)
            except Exception as exc:  # one failed effect never stops the rest of the call
                logger.warning("call effect failed (%s)", type(exc).__name__)
                self._ports.audit("effect.failed")
        if result.epoch_changed:
            self._publish(result)
        return result

    async def _run_effect(self, effect: str) -> None:
        head, _, arg = effect.partition(":")
        if head == "ai.session_close":
            await self._close_ai_session()
        elif head == "ai.session_start":
            self._spawn(self._start_recovery_session())
        elif head == "floor.verify_silent":
            self._spawn(self._verify_floor(arg, self._machine.ctx.verify_seq))
        elif head == "lk.revoke_publish":
            await self._floor.revoke(arg)
        elif head == "lk.grant_publish":
            # Only the microphone, only server-side, only into the staff floor (T40, T56, T70).
            await self._floor.restore(arg.partition(":")[0])
        elif head == "lk.remove_participant":
            identity = self._identity_for(arg)
            if identity is not None:
                await self._ports.remove_participant(identity, self._ports.now_ms())
        elif head == "lk.remove_participants" and arg == "non_agent":
            # The flush removes the guest and any staff participant; the room stays (E01, E06).
            for role in (cc.ROLE_GUEST, cc.ROLE_STAFF):
                identity = self._identity_for(role)
                if identity is not None:
                    await self._ports.remove_participant(identity, self._ports.now_ms())
        elif head == "lk.delete_room":
            await self._ports.delete_room()
        elif effect == cc.EFFECT_ABANDON_FINALIZATION:
            if self._finalizer is not None:
                self._finalizer.cancel()
        elif head == "worker.refuse_admissions":
            self._admissions_closed = True
        elif head == "job.shutdown":
            if self._keepalive is not None:
                self._keepalive.cancel()
            self._done.set()
        else:
            await self._ports.effect(effect)

    async def _verify_floor(self, role: str, check: int) -> None:
        ok = await self._floor.verify_silent(role, self._machine.settings.floor_verify_ms)
        if ok:
            self._spawn(
                self.submit(self._event(cc.EVENT_FLOOR_VERIFIED, party=role, check=check))
            )
        # On timeout nothing is sent: the floor_verify timer ends the call (fail closed).

    def _start_finalization(self, rest: tuple[str, ...]) -> None:
        self._finalizer = self._spawn(self._finalize(rest))

    async def _finalize(self, rest: tuple[str, ...]) -> None:
        """Run the effects after worker.await_finalization (the end session last), then report
        finalization.done. A write that exhausts its retries is logged by name only."""
        try:
            for effect in rest:
                await self._ports.effect(effect)
        except Exception as exc:
            logger.warning("finalization failed (%s)", type(exc).__name__)
            self._ports.audit("finalization.failed")
        await self.submit(self._event(cc.EVENT_FINALIZATION_DONE))

    def start_keepalive(self) -> None:
        """Start the session-bound keep-alive. The worker calls it once the AI Session starts."""
        if self._keepalive is None:
            self._keepalive = self._spawn(self._keepalive_loop())

    async def _keepalive_loop(self) -> None:
        while not self._done.is_set():
            await asyncio.sleep(cc.SESSION_KEEPALIVE_MS / 1000)
            if self._done.is_set():
                return
            try:
                await self._ports.effect(cc.EFFECT_SESSION_KEEPALIVE)
            except Exception as exc:
                logger.warning("session keep-alive failed (%s)", type(exc).__name__)
                self._ports.audit("keepalive.failed")

    async def _close_ai_session(self) -> None:
        session, self._ai = self._ai, None
        if session is not None:
            try:
                await session.aclose()
            except Exception as exc:
                logger.warning("ai session close failed (%s)", type(exc).__name__)
                self._ports.audit("ai.close_failed")
        # RoomIO.aclose does not unpublish the agent's audio track: do it here, then the floor
        # check reads the room (no local audio publication may remain).
        await self._ports.unpublish_ai_audio()

    def attach_ai_session(self, session: AISession) -> None:
        """Adopt the first session (started by the entrypoint) so it is closed on transfer."""
        self._ai = session

    async def _start_recovery_session(self) -> None:
        self._recovery_seq += 1
        seq = self._recovery_seq
        # Pending grants die before any session can speak again (invariant 5).
        try:
            await self._ports.revoke_pending_grants()
            session = await self._ports.start_ai_session()
        except Exception as exc:
            logger.warning("recovery session did not start (%s)", type(exc).__name__)
            self._ports.audit("recovery.start_failed")
            if seq == self._recovery_seq and not self._machine.ended:
                await self.submit(self._event(cc.EVENT_RECOVERY_FAILED))
            return
        if (
            seq != self._recovery_seq
            or self._machine.ended
            or self._machine.state not in cc.RECOVERY_STATES
        ):
            # A start that finished after its timeout (T66), a refusal or the call's end: it never
            # speaks.
            self._ports.audit("recovery.late_session_closed")
            try:
                await session.aclose()
            except Exception as exc:
                logger.warning("late recovery session close failed (%s)", type(exc).__name__)
            await self._ports.unpublish_ai_audio()
            return
        self._ai = session
        await self.submit(self._event(cc.EVENT_RECOVERY_READY))

    # -- participants --------------------------------------------------------------------------

    async def guest_joined(self, identity: str, sid: str) -> None:
        if identity != self._guest_identity:
            await self.unknown_participant(identity)
            return
        name = (
            cc.EVENT_CALL_CONNECTED
            if self._machine.state == cc.STATE_CONNECTING
            else cc.EVENT_GUEST_RECONNECTED
        )
        await self.submit(self._event(name, sid=sid))

    async def guest_left(self, sid: str, livekit_reason: str) -> None:
        await self.submit(
            self._event(
                cc.EVENT_GUEST_DISCONNECTED, sid=sid, reason=disconnect_reason(livekit_reason)
            )
        )

    async def staff_joined(self, identity: str, sid: str) -> None:
        admitted = self._machine.ctx.staff.identity
        if self._admissions_closed or admitted is None or identity != admitted:
            # A late or unadmitted join: the supervisor refuses it (fail closed).
            self._ports.audit("participant.refused")
            await self.unknown_participant(identity)
            return
        await self.submit(
            self._event(cc.EVENT_STAFF_RECONNECTED, sid=sid, identity=identity)
        )

    async def staff_left(self, identity: str, sid: str, livekit_reason: str) -> None:
        if identity != self._machine.ctx.staff.identity:
            return
        await self.submit(
            self._event(
                cc.EVENT_STAFF_DISCONNECTED, sid=sid, reason=disconnect_reason(livekit_reason)
            )
        )

    async def unknown_participant(self, identity: str) -> None:
        self._ports.audit("participant.removed")
        await self._ports.remove_participant(identity, self._ports.now_ms())

    async def capability(
        self, name: str, epoch: int, claims: str = "current"
    ) -> Transition | Refused | None:
        """A staff capability (cap.*). Only the verifier calls this; RPC and data packets never
        reach it. The claims are the verifier's result: current, stale or expired."""
        return await self.submit(self._event(name, epoch=epoch, claims=claims))

    # -- metadata ------------------------------------------------------------------------------

    def _publish(self, result: Transition) -> None:
        doc = {cc.META_V: cc.METADATA_VERSION, cc.META_EPOCH: result.epoch, **result.metadata}
        payload = json.dumps(doc, separators=(",", ":"), sort_keys=True).encode("utf-8")
        latest = self._meta_latest
        if latest is None or result.epoch > latest[0]:
            self._meta_latest = (result.epoch, payload)
        if self._meta_task is None or self._meta_task.done():
            self._meta_task = self._spawn(self._write_metadata())

    async def _write_metadata(self) -> None:
        while self._meta_latest is not None and self._meta_latest[0] > self._meta_written:
            epoch, payload = self._meta_latest
            try:
                await self._ports.write_metadata(payload)
            except Exception as exc:
                logger.warning("room metadata not written (%s)", type(exc).__name__)
                self._ports.audit("metadata.write_failed")
                return
            self._meta_written = epoch
