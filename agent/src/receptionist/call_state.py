"""The receptionist call's state machine: a pure, fake-clock-testable port of the reference model
in ``docs/receptionist/contracts/tools/check-call-state.mjs`` (contract ``acc-receptionist/1``).

The rows come from ``call_state.json`` (a byte copy of the contract's vectors document), so the
table is data, not a second transcription. This module has no asyncio, no livekit and no I/O at
step time: :class:`CallStateMachine` takes events with absolute times and returns what the
supervisor must do. It reads no clock: an event's ``at_ms`` judges it, and its ``effect_ms`` (when
the caller's step takes effect) is what the new timers count from. Time never goes backwards, a
timer event is accepted only for the instant it is armed, and ``ended`` is terminal. A step that
cannot be applied returns :class:`Refused` and
leaves the state unchanged; nothing here raises for bad input.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields
from functools import cache
from pathlib import Path
from typing import Any, Final

from receptionist import call_contract as cc

TABLE_PATH: Final = Path(__file__).with_name("call_state.json")
_NO_CHANGE: Final = "="


@cache
def load_table(path: Path = TABLE_PATH) -> dict[str, Any]:
    """The contract document, parsed once. Reading it is the only I/O in this module."""
    document: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    if document.get("contract") != cc.CONTRACT:
        raise ValueError("call state table is not contract acc-receptionist/1")
    return document


@dataclass(frozen=True)
class CallStateSettings:
    """Timer and limit values in milliseconds (counts where named). Built once at start-up."""

    connect_timeout_ms: int = cc.PRODUCTION_SETTINGS["connect_timeout_ms"]
    max_call_ms: int = cc.PRODUCTION_SETTINGS["max_call_ms"]
    transition_line_max_ms: int = cc.PRODUCTION_SETTINGS["transition_line_max_ms"]
    invite_renotify_ms: int = cc.PRODUCTION_SETTINGS["invite_renotify_ms"]
    initial_hold_max_ms: int = cc.PRODUCTION_SETTINGS["initial_hold_max_ms"]
    staff_hold_soft_ms: int = cc.PRODUCTION_SETTINGS["staff_hold_soft_ms"]
    staff_hold_hard_max_ms: int = cc.PRODUCTION_SETTINGS["staff_hold_hard_max_ms"]
    recovery_reserve_ms: int = cc.PRODUCTION_SETTINGS["recovery_reserve_ms"]
    staff_grace_ms: int = cc.PRODUCTION_SETTINGS["staff_grace_ms"]
    guest_grace_ms: int = cc.PRODUCTION_SETTINGS["guest_grace_ms"]
    floor_verify_ms: int = cc.PRODUCTION_SETTINGS["floor_verify_ms"]
    recovery_start_ms: int = cc.PRODUCTION_SETTINGS["recovery_start_ms"]
    recovery_start_attempts: int = cc.PRODUCTION_SETTINGS["recovery_start_attempts"]
    max_escalations: int = cc.PRODUCTION_SETTINGS["max_escalations"]
    end_flush_ms: int = cc.PRODUCTION_SETTINGS["end_flush_ms"]
    finalize_window_ms: int = cc.PRODUCTION_SETTINGS["finalize_window_ms"]

    def __post_init__(self) -> None:
        for name, (low, high) in cc.SETTING_BOUNDS.items():
            value = getattr(self, name)
            if not low <= value <= high:
                raise ValueError(f"{name} must be between {low} and {high}")
        if self.transition_line_max_ms >= self.invite_renotify_ms:
            raise ValueError("transition_line_max_ms must be below invite_renotify_ms")

    @classmethod
    def from_mapping(cls, values: Mapping[str, object] | None = None) -> CallStateSettings:
        """Production values with the given overrides. Unknown names, non-integers (booleans
        included) and out-of-bounds values raise ``ValueError`` naming the setting only."""
        merged: dict[str, int] = dict(cc.PRODUCTION_SETTINGS)
        for name, value in (values or {}).items():
            if name not in merged:
                raise ValueError(f"unknown call state setting {name}")
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{name} must be an integer")
            merged[name] = value
        known = {f.name for f in fields(cls)}
        return cls(**{key: merged[key] for key in known})


@dataclass(frozen=True)
class Event:
    """One input to the machine. ``at_ms`` is the absolute time on the call's clock."""

    name: str
    at_ms: int
    sid: str | None = None
    identity: str | None = None
    reason: str | None = None
    live: bool | None = None
    recipients: int | None = None
    epoch: int | None = None
    party: str | None = None
    # Capability claims as verified: "current", "stale" or "expired" (cap.* events only).
    claims: str = "current"
    # The silence-check stamp this result or timer answers (floor checks only; None otherwise).
    check: int | None = None
    # A timer input that was queued before the previous input was consumed. It is accepted only
    # by a row that ignores late events (audit late_event.ignored), so it cannot end a live call.
    queued: bool = False
    # When the step takes effect, read once by the caller: the timers the row arms count from it,
    # except max_call, which counts from at_ms. None, or earlier than at_ms: at_ms.
    effect_ms: int | None = None
    # The worker put the person out itself (a failed grant): for the record only, no row reads it.
    locked_out: bool = False


@dataclass
class PartyState:
    present: bool = False
    sid: str | None = None
    identity: str | None = None


@dataclass
class CallContext:
    """Mutable call state. Read it; change it only through :meth:`CallStateMachine.step`."""

    now: int = 0
    state: str = "connecting"
    floor: str = cc.FLOOR_NONE
    hold: str | None = None
    agent_phase: str = "starting"
    notice: str | None = None
    epoch: int = 1
    escalations: int = 0
    invite_attempt: int = 0
    answered: bool = False
    recovery_reason: str | None = None
    recovery_origin: str | None = None
    recovery_attempt: int = 0
    verify: str = "none"
    verify_seq: int = 0
    finalized: bool = False
    flushed: bool = False
    room_deleted: bool = False
    end_reason: str | None = None
    end_by: str | None = None
    connected_at: int = 0
    rejoins: int = 0
    guest: PartyState = field(default_factory=PartyState)
    staff: PartyState = field(default_factory=PartyState)
    timers: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Transition:
    row_id: str
    effects: tuple[str, ...]
    audit: tuple[str, ...]
    epoch: int
    epoch_changed: bool
    metadata: dict[str, Any]


@dataclass(frozen=True)
class Refused:
    reason: str


Guard = Callable[["CallContext", Event, "CallStateSettings", int], bool]


def _remaining_window(ctx: CallContext, s: CallStateSettings, now: int) -> int:
    return ctx.connected_at + s.max_call_ms - s.recovery_reserve_ms - now


def _party(ctx: CallContext, name: str) -> PartyState:
    return ctx.guest if name.startswith("guest") else ctx.staff


GUARDS: Final[dict[str, Guard]] = {
    "cap_expired": lambda c, e, s, now: e.claims == "expired",
    "cap_claims_stale": lambda c, e, s, now: e.claims == "stale",
    "finalized": lambda c, e, s, now: c.finalized,
    "not_finalized": lambda c, e, s, now: not c.finalized,
    "flushed": lambda c, e, s, now: c.flushed and not c.room_deleted,
    "not_flushed": lambda c, e, s, now: not c.flushed,
    # A silence-check result or timer is stale when no check is pending, or when it answers an
    # older check than the one pending.
    "verify_stale": lambda c, e, s, now: c.verify == "none" or e.check != c.verify_seq,
    "cap_epoch_stale": lambda c, e, s, now: e.epoch != c.epoch,
    "sid_stale": lambda c, e, s, now: (
        e.sid is not None
        and _party_for_event(c, e).sid is not None
        and e.sid != _party_for_event(c, e).sid
    ),
    "client_initiated": lambda c, e, s, now: e.reason == cc.REASON_CLIENT_INITIATED,
    "transient": lambda c, e, s, now: e.reason in cc.TRANSIENT_REASONS,
    # A recipient count of None means the count is unknown: the invite path is used (still
    # bounded by the initial hold), so only an explicit zero is "no recipients".
    "live_with_recipients": lambda c, e, s, now: (
        e.live is True
        and (e.recipients is None or e.recipients > 0)
        and c.escalations < s.max_escalations
    ),
    "live_no_recipients": lambda c, e, s, now: (
        e.live is True and e.recipients == 0 and c.escalations < s.max_escalations
    ),
    "at_cap": lambda c, e, s, now: e.live is True and c.escalations >= s.max_escalations,
    "not_live": lambda c, e, s, now: e.live is False,
    "verify_ai": lambda c, e, s, now: c.verify == "ai",
    "verify_staff_post": lambda c, e, s, now: c.verify == "staff" and c.recovery_origin == "post",
    "verify_staff_pre": lambda c, e, s, now: c.verify == "staff" and c.recovery_origin == "pre",
    "verify_staff_hold": lambda c, e, s, now: c.verify == "staff_hold",
    "verify_done": lambda c, e, s, now: c.verify == "none",
    "verify_pending": lambda c, e, s, now: c.verify != "none",
    "floor_staff": lambda c, e, s, now: c.floor == cc.FLOOR_STAFF,
    "floor_not_staff": lambda c, e, s, now: c.floor != cc.FLOOR_STAFF,
    "hold_window_ok": lambda c, e, s, now: _remaining_window(c, s, now) > 0,
    "hold_window_exhausted": lambda c, e, s, now: _remaining_window(c, s, now) <= 0,
    "retry_left": lambda c, e, s, now: c.recovery_attempt < s.recovery_start_attempts,
    "no_retry_left": lambda c, e, s, now: c.recovery_attempt >= s.recovery_start_attempts,
    "rejoin_allowed": lambda c, e, s, now: (
        not c.staff.present
        and cc.TIMER_STAFF_GRACE in c.timers
        and e.identity is not None
        and e.identity == c.staff.identity
        and c.rejoins < 2
    ),
}


def _party_for_event(ctx: CallContext, ev: Event) -> PartyState:
    return _party(ctx, ev.name)


def _matches_from(row: Mapping[str, Any], state: str) -> bool:
    if row["from"] == "*":
        return state != cc.TERMINAL_STATE
    return state in row["from"]


def _matches_event(row: Mapping[str, Any], name: str) -> bool:
    if row["event"] == "*" or row["event"] == name:
        return True
    return row["event"] == "cap" and name.startswith(cc.EVENT_CAP_PREFIX)


def timer_deadline(name: str, ctx: CallContext, s: CallStateSettings, now: int) -> int | None:
    """The absolute deadline a row arms, or ``None`` when the timer is not armed (the soft hold
    warning only exists when it falls before the hard limit)."""
    if name == cc.TIMER_CONNECT_TIMEOUT:
        return now + s.connect_timeout_ms
    if name == cc.TIMER_MAX_CALL:
        return now + s.max_call_ms
    if name == cc.TIMER_TRANSITION_LINE:
        return now + s.transition_line_max_ms
    if name == cc.TIMER_INVITE_RENOTIFY:
        return now + s.invite_renotify_ms
    if name == cc.TIMER_INITIAL_HOLD_MAX:
        return now + s.initial_hold_max_ms
    if name == cc.TIMER_STAFF_HOLD_HARD:
        return now + min(s.staff_hold_hard_max_ms, _remaining_window(ctx, s, now))
    if name == cc.TIMER_STAFF_HOLD_SOFT:
        hard = now + min(s.staff_hold_hard_max_ms, _remaining_window(ctx, s, now))
        soft = now + s.staff_hold_soft_ms
        return soft if soft < hard else None
    if name == cc.TIMER_STAFF_GRACE:
        return now + s.staff_grace_ms
    if name == cc.TIMER_GUEST_GRACE:
        return now + s.guest_grace_ms
    if name == cc.TIMER_FLOOR_VERIFY:
        return now + s.floor_verify_ms
    if name == cc.TIMER_RECOVERY_START:
        return now + s.recovery_start_ms
    if name == cc.TIMER_END_FLUSH:
        return now + s.end_flush_ms
    if name == cc.TIMER_FINALIZE_WINDOW:
        return now + s.finalize_window_ms
    raise ValueError("unknown timer name in the contract table")


def metadata_of(ctx: CallContext) -> dict[str, Any]:
    """The state the room metadata shows (the supervisor adds ``v`` and ``epoch``). It carries
    no identity, name, ticket or token."""
    grace: list[str] = []
    if cc.TIMER_GUEST_GRACE in ctx.timers:
        grace.append(cc.ROLE_GUEST)
    if cc.TIMER_STAFF_GRACE in ctx.timers:
        grace.append(cc.ROLE_STAFF)
    ended = ctx.state == cc.TERMINAL_STATE
    return {
        cc.META_STATE: ctx.state,
        cc.META_FLOOR: ctx.floor,
        cc.META_HOLD: ctx.hold,
        cc.META_AGENT_PHASE: ctx.agent_phase,
        cc.META_NOTICE: ctx.notice,
        cc.META_ESCALATIONS: ctx.escalations,
        cc.META_INVITE_ATTEMPT: (
            ctx.invite_attempt if ctx.state in cc.PRE_ADMISSION_STATES else None
        ),
        cc.META_RECOVERY_REASON: ctx.recovery_reason if ctx.state in cc.RECOVERY_STATES else None,
        cc.META_END: {"reason": ctx.end_reason, "by": ctx.end_by} if ended else None,
        cc.META_GRACE: grace,
        cc.META_STAFF_PRESENT: ctx.staff.present,
    }


def _apply_ctx_op(ctx: CallContext, op: str, ev: Event) -> None:
    if op == "escalations+1":
        ctx.escalations += 1
    elif op.startswith("invite_attempt="):
        ctx.invite_attempt = int(op.split("=", 1)[1])
    elif op == "answered=false":
        ctx.answered = False
    elif op == "answered=true":
        ctx.answered = True
    elif op == "recovery_attempt=0":
        ctx.recovery_attempt = 0
    elif op == "recovery_attempt+1":
        ctx.recovery_attempt += 1
    elif op.startswith("verify="):
        ctx.verify = op.split("=", 1)[1]
        if ctx.verify != "none":
            ctx.verify_seq += 1  # each silence check gets a new stamp
    elif op == "connected_at=now":
        ctx.connected_at = ctx.now
    elif op == "rejoins+1":
        ctx.rejoins += 1
    elif op == "flushed":
        ctx.flushed = True
    elif op == "finalized":
        ctx.finalized = True
    elif op == "room_deleted":
        ctx.room_deleted = True
    elif op == "guest_present":
        ctx.guest.present = True
        if ev.sid is not None:
            ctx.guest.sid = ev.sid
    elif op == "guest_absent":
        ctx.guest.present = False
    elif op == "staff_present":
        ctx.staff.present = True
        if ev.sid is not None:
            ctx.staff.sid = ev.sid
        if ev.identity is not None:
            ctx.staff.identity = ev.identity
    elif op == "staff_absent":
        ctx.staff.present = False
    else:
        raise ValueError("unknown context operation in the contract table")


class CallStateMachine:
    """The call's state. One instance per call; :meth:`step` is the only mutator."""

    def __init__(
        self,
        settings: CallStateSettings | None = None,
        table: Mapping[str, Any] | None = None,
    ) -> None:
        self._settings = settings or CallStateSettings()
        self._table: Mapping[str, Any] = table if table is not None else load_table()
        self._rows: tuple[Mapping[str, Any], ...] = tuple(self._table["transitions"])
        self._ctx = CallContext(
            timers={cc.TIMER_CONNECT_TIMEOUT: self._settings.connect_timeout_ms}
        )

    @property
    def ctx(self) -> CallContext:
        return self._ctx

    @property
    def settings(self) -> CallStateSettings:
        return self._settings

    @property
    def state(self) -> str:
        return self._ctx.state

    @property
    def ended(self) -> bool:
        return self._ctx.state == cc.TERMINAL_STATE

    def metadata(self) -> dict[str, Any]:
        return metadata_of(self._ctx)

    def next_deadline(self) -> tuple[int, str] | None:
        """The earliest armed timer as ``(deadline_ms, name)``, ties broken by name."""
        if not self._ctx.timers:
            return None
        at, name = min((deadline, name) for name, deadline in self._ctx.timers.items())
        return at, name

    def due(self, now_ms: int) -> list[str]:
        """Timers whose deadline is at or before ``now_ms``, earliest first."""
        return [
            name
            for at, name in sorted((at, name) for name, at in self._ctx.timers.items())
            if at <= now_ms
        ]

    def drop_timer(self, name: str) -> None:
        """Disarm a timer whose own event the machine refused: left armed, it stays due for ever."""
        self._ctx.timers.pop(name, None)

    def restart_timer(self, name: str, now_ms: int) -> None:
        """Count an armed timer again from ``now_ms``; one that is not armed stays so."""
        at = timer_deadline(name, self._ctx, self._settings, now_ms)
        if name in self._ctx.timers and at is not None:
            self._ctx.timers[name] = at

    def step(self, ev: Event) -> Transition | Refused:
        ctx = self._ctx
        if ev.at_ms < ctx.now:
            return Refused("time_backwards")
        timer_name: str | None = None
        if ev.name.startswith(cc.TIMER_EVENT_PREFIX):
            timer_name = ev.name[len(cc.TIMER_EVENT_PREFIX) :]
            if not ev.queued and ctx.timers.get(timer_name) != ev.at_ms:
                return Refused("timer_not_armed")
        # Find the row first, against the event time, so a refusal changes nothing.
        row = next(
            (
                r
                for r in self._rows
                if _matches_from(r, ctx.state)
                and _matches_event(r, ev.name)
                and (r["guard"] is None or GUARDS[r["guard"]](ctx, ev, self._settings, ev.at_ms))
            ),
            None,
        )
        if row is None:
            return Refused("no_row")
        if ev.queued and "late_event.ignored" not in (row.get("audit") or ()):
            return Refused("timer_not_armed")
        ctx.now = ev.at_ms
        if timer_name is not None and not ev.queued:
            del ctx.timers[timer_name]
        before = metadata_of(ctx)
        self._apply(row, ev)
        after = metadata_of(ctx)
        changed = after != before
        if changed:
            ctx.epoch += 1
        return Transition(
            row_id=row["id"],
            effects=tuple(row.get("effects") or ()),
            audit=tuple(row.get("audit") or ()),
            epoch=ctx.epoch,
            epoch_changed=changed,
            metadata=after,
        )

    def _apply(self, row: Mapping[str, Any], ev: Event) -> None:
        ctx = self._ctx
        if row["to"] != _NO_CHANGE:
            ctx.state = row["to"]
        if row["floor"] != _NO_CHANGE:
            ctx.floor = row["floor"]
        if row["hold"] != _NO_CHANGE:
            ctx.hold = row["hold"]
        if row["agent_phase"] != _NO_CHANGE:
            ctx.agent_phase = row["agent_phase"]
        if row["notice"] != _NO_CHANGE:
            ctx.notice = row["notice"]
        if row.get("recovery_reason"):
            ctx.recovery_reason = row["recovery_reason"]
            ctx.recovery_origin = row.get("recovery_origin")
        if row.get("end_reason"):
            ctx.end_reason = row["end_reason"]
            ctx.end_by = row.get("end_by")
        for op in row.get("ctx") or ():
            _apply_ctx_op(ctx, op, ev)
        timers = row.get("timers") or {}
        for name in timers.get("cancel") or ():
            if name == "*":
                ctx.timers.clear()
            else:
                ctx.timers.pop(name, None)
        # ctx.now stays the event's time (inputs are ordered and judged by it). The new timers
        # count from the effect, so a wait never eats them. max_call does not: the call may never
        # outlast its reservation because of a wait (call-state.md section 3).
        effect = ctx.now if ev.effect_ms is None else max(ev.effect_ms, ctx.now)
        for name in timers.get("start") or ():
            base = ctx.now if name == cc.TIMER_MAX_CALL else effect
            at = timer_deadline(name, ctx, self._settings, base)
            if at is not None:
                ctx.timers[name] = at


def settings_for_table(table: Mapping[str, Any]) -> CallStateSettings:
    """The contract document's own production values (the vectors use these)."""
    return CallStateSettings.from_mapping(table["settings"]["production"])
