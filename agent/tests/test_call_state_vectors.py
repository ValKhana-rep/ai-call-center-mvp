"""Replays every fake-clock vector of the call-state contract through the worker's state machine.

The replay follows ``check-call-state.mjs`` (the contract's reference model) step for step: each
step's row, state, floor, epoch, notice, hold, escalation count, end reason, effects (an ordered
subsequence of the row's effects), audit names and armed timers must match, no timer may fire
before a step unless the vector lists it, and a ``timer.<name>`` step must find that timer armed
for exactly that instant. Coverage: every table row, a hang-up of each role in every state, and
each required race is exercised by some vector.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from receptionist import call_contract as cc
from receptionist.call_state import (
    CallStateMachine,
    CallStateSettings,
    Event,
    Refused,
    load_table,
)

TABLE_PATH = Path(__file__).resolve().parents[1] / "src" / "receptionist" / "call_state.json"
DOCS_PATH = Path(__file__).resolve().parents[2] / "docs" / "receptionist" / "contracts"
DOCS_VECTORS = DOCS_PATH / "call-state.vectors.json"


def _table() -> dict[str, Any]:
    table: dict[str, Any] = json.loads(TABLE_PATH.read_text(encoding="utf-8"))
    return table


def _is_subsequence(expected: list[str], actual: tuple[str, ...]) -> bool:
    remaining = iter(actual)
    return all(any(item == got for got in remaining) for item in expected)


def _replay(vector: dict[str, Any], table: dict[str, Any], failures: list[str]) -> set[str]:
    overrides = vector.get("settings", {})
    settings = CallStateSettings.from_mapping({**table["settings"]["production"], **overrides})
    machine = CallStateMachine(settings, table)
    rows_by_id = {row["id"]: row for row in table["transitions"]}
    cancelled: dict[str, int] = {}  # the deadline a timer had when a row cancelled it
    rows_hit: set[str] = set()
    for index, step in enumerate(vector["steps"], start=1):
        where = f"{vector['id']} step {index} ({step['event']} @{step['at']})"
        ctx = machine.ctx
        if step["at"] < ctx.now:
            failures.append(f"{where}: time goes backwards")
        unlisted = sorted(name for name, at in ctx.timers.items() if at < step["at"])
        if unlisted:
            failures.append(f"{where}: unlisted timer(s) would fire first: {', '.join(unlisted)}")
        queued = bool(step.get("queued"))
        timer_name: str | None = None
        if step["event"].startswith(cc.TIMER_EVENT_PREFIX):
            timer_name = step["event"][len(cc.TIMER_EVENT_PREFIX) :]
        if timer_name is not None and queued:
            # A queued timer input was cancelled at or before its deadline and must be stale.
            cut = cancelled.get(timer_name)
            if cut is None or cut > step["at"]:
                failures.append(f"{where}: queued timer {timer_name} was not cancelled in time")
            if step.get("check") != "stale":
                failures.append(f"{where}: a queued timer input must be stale")
            cancelled.pop(timer_name, None)
        elif timer_name is not None and ctx.timers.get(timer_name) != step["at"]:
            failures.append(f"{where}: timer {timer_name} armed for {ctx.timers.get(timer_name)}")
        epoch = step.get("epoch")
        if step["event"].startswith(cc.EVENT_CAP_PREFIX):
            if epoch == "current":
                epoch = ctx.epoch
            elif epoch == "stale":
                epoch = ctx.epoch - 1
        check: int | None = None
        floor_inputs = (cc.EVENT_FLOOR_VERIFIED, f"{cc.TIMER_EVENT_PREFIX}{cc.TIMER_FLOOR_VERIFY}")
        if step["event"] in floor_inputs:
            # A silence-check result or timer carries the stamp of the check it answers.
            check = ctx.verify_seq - 1 if step.get("check") == "stale" else ctx.verify_seq
        event = Event(
            name=step["event"],
            at_ms=step["at"],
            sid=step.get("sid"),
            identity=step.get("identity"),
            reason=step.get("reason"),
            live=step.get("live"),
            recipients=step.get("recipients"),
            epoch=epoch,
            claims=step.get("claims", "current"),
            check=check,
            queued=queued,
        )
        before = dict(ctx.timers)
        if timer_name is not None and not queued:
            before.pop(timer_name, None)  # the fired timer is consumed, not cancelled
        result = machine.step(event)
        if isinstance(result, Refused):
            failures.append(f"{where}: refused ({result.reason})")
            continue
        rows_hit.add(result.row_id)
        for cancel in rows_by_id[result.row_id].get("timers", {}).get("cancel", []):
            if cancel == "*":
                cancelled.update(before)
            elif cancel in before:
                cancelled[cancel] = before[cancel]
        ctx = machine.ctx
        expect = step.get("expect", {})
        if "rule" in expect and expect["rule"] != result.row_id:
            failures.append(f"{where}: rule {result.row_id}, expected {expect['rule']}")
        if "state" in expect and expect["state"] != ctx.state:
            failures.append(f"{where}: state {ctx.state}, expected {expect['state']}")
        if "floor" in expect and expect["floor"] != ctx.floor:
            failures.append(f"{where}: floor {ctx.floor}, expected {expect['floor']}")
        actual = {
            "hold": ctx.hold,
            "epoch": ctx.epoch,
            "notice": ctx.notice,
            "escalations": ctx.escalations,
            "end_reason": ctx.end_reason,
        }
        for key, value in actual.items():
            if key in expect and expect[key] != value:
                failures.append(f"{where}: {key} {value!r}, expected {expect[key]!r}")
        if "effects" in expect and not _is_subsequence(expect["effects"], result.effects):
            failures.append(f"{where}: effects {list(result.effects)} lack {expect['effects']}")
        if "audit" in expect and not _is_subsequence(expect["audit"], result.audit):
            failures.append(f"{where}: audit {list(result.audit)} lacks {expect['audit']}")
        for name, at in expect.get("timers_armed", {}).items():
            if ctx.timers.get(name) != at:
                failures.append(f"{where}: timer {name} at {ctx.timers.get(name)}, expected {at}")
        for name in expect.get("timers_absent", []):
            if name in ctx.timers:
                failures.append(f"{where}: timer {name} still armed at {ctx.timers[name]}")
    return rows_hit


def _static_failures(table: dict[str, Any]) -> list[str]:
    """The contract's static rules on the table (a port of the reference checker's rules)."""
    failures: list[str] = []
    grant = "lk.grant_publish:staff:microphone"
    final_writes = ("frappe.call_log_end", "frappe.store_transcript")
    for row in table["transitions"]:
        where = f"row {row['id']}"
        effects: list[str] = row["effects"]
        from_list = row["from"] if isinstance(row["from"], list) else []
        if grant in effects:
            if row["floor"] != "staff":
                failures.append(f"{where}: grants staff publishing outside the staff floor")
            if row["to"] == "staff_hold" or (row["to"] == "=" and "staff_hold" in from_list):
                failures.append(f"{where}: grants staff publishing during staff_hold")
        if row["to"] == cc.TERMINAL_STATE:
            if row.get("never_connected"):
                if from_list != ["connecting"]:
                    failures.append(f"{where}: never_connected applies only from connecting")
                for effect in (*final_writes, "frappe.call_log_start", "frappe.end_session"):
                    if effect in effects:
                        failures.append(f"{where}: never-connected end must not run {effect}")
                if "frappe.end_session_if_started" not in effects:
                    failures.append(f"{where}: never-connected end must close a started AI Session")
            else:
                awaits = "worker.await_finalization"
                await_index = effects.index(awaits) if awaits in effects else -1
                for effect in final_writes:
                    if effect not in effects or effects.index(effect) > await_index >= 0:
                        failures.append(f"{where}: {effect} must run before the await")
                last = len(effects) - 1
                if await_index != last - 1 or effects[last] != "frappe.end_session":
                    failures.append(f"{where}: end_session must follow await_finalization last")
        ends_connecting = "connecting" in from_list and row["to"] == cc.TERMINAL_STATE
        if ends_connecting and not row.get("never_connected"):
            failures.append(f"{where}: an end from connecting is a never-connected end")
        starts = (row.get("timers") or {}).get("start", [])
        if row["to"] == cc.TERMINAL_STATE and "finalize_window" not in starts:
            failures.append(f"{where}: an end must arm the finalize_window backstop")
        if "lk.delete_room" in effects:
            # The room is deleted only after finalization.done or the backstop, never at the flush.
            # A lost room is deleted at once: nobody may stay in it without the worker.
            lost = row["event"] == "room.lost"
            ok = (
                lost
                or (row.get("guard") == "finalized" and row["event"] == "timer.end_flush")
                or (row.get("guard") == "flushed" and row["event"] == "finalization.done")
                or row["event"] == "timer.finalize_window"
            )
            if not ok:
                failures.append(f"{where}: lk.delete_room only after finalization or the backstop")
            position = effects.index("lk.delete_room")
            if not lost and effects[position + 1 : position + 2] != ["job.shutdown"]:
                failures.append(f"{where}: job.shutdown must follow lk.delete_room")
        elif "job.shutdown" in effects:
            failures.append(f"{where}: job.shutdown without lk.delete_room")
    return failures


def _all_results() -> tuple[dict[str, Any], list[str], set[str]]:
    table = _table()
    failures: list[str] = []
    covered: set[str] = set()
    for vector in table["vectors"]:
        covered |= _replay(vector, table, failures)
    return table, failures, covered


def test_every_vector_replays_with_the_reference_results() -> None:
    _, failures, _ = _all_results()
    assert failures == []


def test_every_table_row_is_exercised_by_some_vector() -> None:
    table, _, covered = _all_results()
    uncovered = [row["id"] for row in table["transitions"] if row["id"] not in covered]
    assert uncovered == []


def test_hang_up_of_each_role_is_covered_in_every_live_state() -> None:
    table = _table()
    for state in (s for s in table["states"] if s != cc.TERMINAL_STATE):
        for role in (cc.ROLE_GUEST, cc.ROLE_STAFF):
            assert any(
                hangup["state"] == state and hangup["role"] == role
                for vector in table["vectors"]
                for hangup in vector.get("covers_hangup", [])
            ), f"no {role} hang-up vector for {state}"


def test_each_required_race_has_a_vector() -> None:
    table = _table()
    tagged = {race for vector in table["vectors"] for race in vector.get("races", [])}
    assert set(table["required_races"]) <= tagged


def test_settings_defaults_equal_the_contract_production_values() -> None:
    table = _table()
    assert table["settings"]["production"] == cc.PRODUCTION_SETTINGS
    assert CallStateSettings() == CallStateSettings.from_mapping(table["settings"]["production"])


def test_the_table_is_the_contract_document_when_that_document_is_present() -> None:
    if not DOCS_VECTORS.exists():
        pytest.skip("contract document not present in this checkout")
    assert TABLE_PATH.read_bytes() == DOCS_VECTORS.read_bytes()


def test_ended_is_terminal_and_refuses_nothing_silently() -> None:
    machine = CallStateMachine(table=load_table())
    machine.step(Event(cc.EVENT_CALL_CONNECTED, 1_000, sid="g1"))
    machine.step(Event("timer.max_call", 901_000))
    assert machine.state == cc.TERMINAL_STATE and machine.ended
    epoch = machine.ctx.epoch
    result = machine.step(Event(cc.EVENT_CAP_HANG_UP, 902_000, epoch=machine.ctx.epoch))
    assert not isinstance(result, Refused) and result.row_id == "E02"
    assert machine.state == cc.TERMINAL_STATE and machine.ctx.epoch == epoch


def test_a_time_reversal_and_an_unarmed_timer_are_refused_without_change() -> None:
    machine = CallStateMachine(table=load_table())
    machine.step(Event(cc.EVENT_CALL_CONNECTED, 5_000, sid="g1"))
    before = (machine.state, machine.ctx.epoch, dict(machine.ctx.timers))
    assert machine.step(Event(cc.EVENT_AI_LINE_DONE, 4_000)) == Refused("time_backwards")
    assert machine.step(Event("timer.staff_grace", 9_000)) == Refused("timer_not_armed")
    assert (machine.state, machine.ctx.epoch, dict(machine.ctx.timers)) == before


def test_the_epoch_moves_only_when_the_published_metadata_changes() -> None:
    machine = CallStateMachine(table=load_table())
    assert machine.ctx.epoch == 1
    first = machine.step(Event(cc.EVENT_CALL_CONNECTED, 1_000, sid="g1"))
    assert not isinstance(first, Refused) and first.epoch_changed and first.epoch == 2
    # A guest reconnect that changes no published field leaves the epoch alone.
    machine.step(Event("guest.disconnected", 2_000, sid="g1", reason="connection_timeout"))
    epoch = machine.ctx.epoch
    noop = machine.step(Event("noop.ping", 3_000))
    assert not isinstance(noop, Refused) and not noop.epoch_changed
    assert machine.ctx.epoch == epoch


def test_metadata_names_no_identity_or_secret() -> None:
    machine = CallStateMachine(table=load_table())
    machine.step(Event(cc.EVENT_CALL_CONNECTED, 1_000, sid="g1", identity="guest-SECRET"))
    text = json.dumps(machine.metadata(), sort_keys=True)
    assert "SECRET" not in text and "identity" not in text


def test_the_static_rules_hold_on_the_table() -> None:
    assert _static_failures(_table()) == []


def test_the_table_is_the_88_row_61_vector_contract() -> None:
    table = _table()
    assert len(table["transitions"]) == 88
    assert len(table["vectors"]) == 61
    assert table["settings"]["production"]["finalize_window_ms"] == 600_000
