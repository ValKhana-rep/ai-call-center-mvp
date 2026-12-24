"""The call transcript (S1-8w): redaction, the buffer, the payload and the writer's outcomes.

Synthetic data only. The test code is 481516 (obviously fake); no key-shaped strings appear.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from livekit.agents import llm

from receptionist import call_contract as cc
from receptionist import guest_context
from receptionist.call_events import RETRY_WINDOW
from receptionist.call_state import Event, Transition
from receptionist.call_wiring import FIRST_SEED_PREAMBLE
from receptionist.config import ApiCredential
from receptionist.contract import CallOutcome, EnvelopeStatus
from receptionist.frappe_client import FrappeClient, SessionContext
from receptionist.recovery import RECOVERY_PREAMBLE
from receptionist.secrets import Secret
from receptionist.transcript import (
    KEY_PREFIX,
    MARKER_TEXT,
    MAX_CHAT_CONTEXT_BYTES,
    MAX_REQUEST_BYTES,
    MAX_SEGMENTS,
    STAFF_MARKER,
    STORE_METHOD,
    TERMINAL,
    CallTranscript,
    IssuedCodes,
    TranscriptNotConfirmed,
    TranscriptWriter,
    redact_text,
)
from tests.conftest import BASE_URL, SESSION_TOKEN
from tests.contract_fake import FakeSite
from tests.session_support import open_call

BASE = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
CALL_KEY = "acc-call-01jf3x8q2v7m4k9n6p5r3t2w1y"
CODE = "481516"
SIX_KEYS = {"call_key", "started_at", "ended_at", "chat_context", "segments", "redaction_counts"}


class FakeClock:
    def __init__(self) -> None:
        self.now = BASE

    def __call__(self) -> datetime:
        return self.now

    def advance(self, ms: int) -> None:
        self.now = self.now + timedelta(milliseconds=ms)


class Machine:
    """The state-machine fields the buffer reads: the state and the context reasons."""

    def __init__(self) -> None:
        self.state = cc.STATE_AI_ACTIVE
        self.ctx = SimpleNamespace(recovery_reason=None, end_reason=None)


def transition(*audit: str, row_id: str = "T00") -> Transition:
    return Transition(
        row_id=row_id, effects=(), audit=audit, epoch=1, epoch_changed=False, metadata={}
    )


def event(name: str = "x") -> Event:
    return Event(name, 0)


def connected(buffer: CallTranscript, machine: Machine) -> None:
    machine.state = cc.STATE_AI_ACTIVE
    buffer.observe(event(cc.EVENT_CALL_CONNECTED), transition("call.connected"))


def user(text: str, at: datetime) -> llm.ChatMessage:
    return llm.ChatMessage(role="user", content=[text], created_at=at.timestamp())


def assistant(text: str, at: datetime, *, interrupted: bool = False) -> llm.ChatMessage:
    return llm.ChatMessage(
        role="assistant", content=[text], created_at=at.timestamp(), interrupted=interrupted
    )


def outcome(
    status: EnvelopeStatus, code: str | None = None, *, retryable: bool = False
) -> CallOutcome:
    return CallOutcome(method=STORE_METHOD, status=status, code=code, retryable=retryable)


class Script:
    """The fake send: each call returns the next outcome, or raises the next exception."""

    def __init__(self, *steps: CallOutcome | BaseException) -> None:
        self.steps = list(steps)
        self.requests: list[tuple[str, str]] = []
        self.params: list[dict[str, Any]] = []

    async def __call__(self, params: Mapping[str, Any], key: str) -> CallOutcome:
        self.requests.append((json.dumps(params, sort_keys=True), key))
        self.params.append(dict(params))
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


def writer_for(
    buffer: CallTranscript,
    script: Script,
    *,
    codes: IssuedCodes | None = None,
    chat: str = "",
    started: bool = True,
    audits: list[str] | None = None,
    clock: FakeClock | None = None,
) -> TranscriptWriter:
    log = audits if audits is not None else []
    return TranscriptWriter(
        buffer,
        call_key=CALL_KEY,
        codes=codes or IssuedCodes(),
        chat_context=lambda: chat,
        send=script,
        session_started=lambda: started,
        audit=log.append,
        clock=clock or FakeClock(),
    )


def letters(index: int) -> str:
    """A number as letters, so the redaction rules leave the test text alone."""
    return "".join(chr(ord("a") + int(digit)) for digit in f"{index:04d}")


def issued(code: str = CODE) -> IssuedCodes:
    codes = IssuedCodes()
    codes.add(Secret(code))
    return codes


# --- redaction (transcripts.md section 5) ---------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "it is 481516",
        "4 8 1-5 1 6",
        "four eight one five one six",
        "my code is 481516",
    ],
)
def test_an_issued_code_is_redacted_first_in_digit_spaced_and_spoken_forms(text: str) -> None:
    out, counts = redact_text(text, issued())
    assert "[redacted:code]" in out
    assert CODE not in out and "four eight" not in out
    assert counts == {"code": 1}


def test_the_code_redaction_leaves_no_second_secret_mark() -> None:
    out, counts = redact_text("my code is 481516", issued())
    assert out == "my code is [redacted:code]"
    assert counts == {"code": 1}


def test_a_zero_in_the_code_matches_zero_and_oh() -> None:
    codes = IssuedCodes()
    codes.add(Secret("405060"))
    out, counts = redact_text("four oh five zero six oh", codes)
    assert out == "[redacted:code]" and counts == {"code": 1}


def test_a_number_that_was_not_issued_falls_to_the_number_rule() -> None:
    out, counts = redact_text("123456", issued())
    assert out == "[redacted:number]"
    assert counts == {"number": 1}


def test_a_code_inside_a_longer_digit_run_is_not_a_code_match() -> None:
    out, counts = redact_text("94815167", issued())
    assert "code" not in counts and counts == {"number": 1}
    assert "[redacted:number]" in out


def test_codes_shorter_than_four_characters_are_ignored() -> None:
    codes = IssuedCodes()
    codes.add(Secret("12"))
    assert repr(codes) == "IssuedCodes(count=0)"
    assert codes.patterns() == []


def test_the_worker_rules_apply_in_contract_order_and_count_each_kind() -> None:
    cases = {
        "write to jane.doe@example.com": {"email": 1},
        "password is hunter2x": {"secret": 1},
        "a9Bx7Qm2Lp4Z": {"token": 1},
        "APMT-00012": {"booking": 1},
        "4111 1111 1111 1111": {"card": 1},
        "4111 1111 1111 1112": {"number": 1},
        "oh five five five one two": {"number": 1},
    }
    for text, expected in cases.items():
        assert redact_text(text, IssuedCodes())[1] == expected, text


def test_a_long_booking_reference_is_taken_by_the_token_rule_first() -> None:
    assert redact_text("APMT-2026-00012", IssuedCodes())[1] == {"token": 1}


def test_the_floor_matches_guest_context_redact() -> None:
    inputs = [
        "Hello, my name is Jane.",
        "call me at 555 123 4567 after lunch",
        "email jane@example.com please",
        "my pin is 4821",
        "token abcdefghijk12",
        "see you Tuesday at 10 30",
    ]
    for text in inputs:
        out, counts = redact_text(text, IssuedCodes())
        reference, total = guest_context.redact(text)
        assert out == reference, text
        assert sum(counts.values()) == total, text


async def test_issued_codes_never_appear_in_a_repr_or_a_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    clock = FakeClock()
    codes = issued()
    machine = Machine()
    buffer = CallTranscript(machine=lambda: machine, clock=clock)
    connected(buffer, machine)
    buffer.capture(llm.ChatContext(items=[user(f"my code is {CODE}", clock.now)]))
    script = Script(outcome("committed"))
    writer = writer_for(buffer, script, codes=codes, clock=clock)
    await writer.store()
    assert CODE not in json.dumps(script.params)
    logged = [record.getMessage() for record in caplog.records]
    for text in (repr(codes), repr(buffer), repr(writer), *logged):
        assert CODE not in text


async def test_segments_come_from_history_with_offsets_and_seeds_are_skipped() -> None:
    clock = FakeClock()
    machine = Machine()
    buffer = CallTranscript(machine=lambda: machine, clock=clock)
    connected(buffer, machine)
    at2 = BASE + timedelta(seconds=2)
    at3 = BASE + timedelta(seconds=3)
    items: list[Any] = [
        user(f"{RECOVERY_PREAMBLE}\nprior chat", BASE),
        user(f"{FIRST_SEED_PREAMBLE}\nprior chat", BASE),
        user("hi there", at2),
        assistant("hello", at3, interrupted=True),
        llm.ChatMessage(role="system", content=["instructions"]),
    ]
    buffer.capture(llm.ChatContext(items=items))
    segments, counts = buffer.segments(IssuedCodes())
    assert segments == [
        {"kind": "guest", "t_ms": 2000, "text": "hi there"},
        {"kind": "ai", "t_ms": 3000, "text": "hello", "interrupted": True},
    ]
    assert counts == {}


def test_markers_and_staff_segments_follow_the_transitions() -> None:
    clock = FakeClock()
    machine = Machine()
    buffer = CallTranscript(machine=lambda: machine, clock=clock)
    connected(buffer, machine)
    clock.advance(1000)
    machine.state = cc.STATE_INITIAL_HOLD
    buffer.observe(event(), transition("hold.started"))
    clock.advance(1000)
    machine.state = cc.STATE_TRANSFERRED
    buffer.observe(event(), transition())
    clock.advance(1000)
    machine.state = "staff_hold"
    buffer.observe(event(), transition())
    clock.advance(1000)
    machine.state = "ai_recovery"
    machine.ctx.recovery_reason = "staff_left"
    buffer.observe(event(), transition("ai.recovered"))
    clock.advance(1000)
    machine.state = "returned_to_ai"
    buffer.observe(event(), transition("returned_to_ai"))
    clock.advance(1000)
    machine.state = cc.TERMINAL_STATE
    machine.ctx.end_reason = "guest_hangup"
    buffer.observe(event(), transition("call.ended"))
    segments, _ = buffer.segments(IssuedCodes())
    markers = [s["text"] for s in segments if s["kind"] == "marker"]
    assert markers == [
        "[call on hold]",
        "[AI recovery: staff_left]",
        "[returned to AI]",
        "[call ended: guest_hangup]",
    ]
    for text in markers:
        assert MARKER_TEXT.fullmatch(text)
    staff = [s for s in segments if s["kind"] == "staff_segment"]
    assert staff == [
        {"kind": "staff_segment", "t_start_ms": 2000, "t_end_ms": 4000, "text": STAFF_MARKER}
    ]


def test_a_bad_reason_drops_only_its_marker() -> None:
    clock = FakeClock()
    machine = Machine()
    buffer = CallTranscript(machine=lambda: machine, clock=clock)
    connected(buffer, machine)
    machine.state = cc.STATE_INITIAL_HOLD
    buffer.observe(event(), transition("hold.started"))
    machine.state = cc.TERMINAL_STATE
    machine.ctx.end_reason = "Not A Reason!"
    buffer.observe(event(), transition("call.ended"))
    segments, _ = buffer.segments(IssuedCodes())
    assert [s["text"] for s in segments] == ["[call on hold]"]


async def test_payload_has_exactly_the_server_fields_and_segment_key_sets() -> None:
    clock = FakeClock()
    machine = Machine()
    buffer = CallTranscript(machine=lambda: machine, clock=clock)
    connected(buffer, machine)
    machine.state = cc.STATE_INITIAL_HOLD
    buffer.observe(event(), transition("hold.started"))
    clock.advance(500)
    buffer.capture(llm.ChatContext(items=[user("hi", clock.now), assistant("hello", clock.now)]))
    machine.state = cc.TERMINAL_STATE
    buffer.observe(event(), transition("call.ended"))
    script = Script(outcome("committed"))
    await writer_for(buffer, script, clock=clock).store()
    (params,) = script.params
    assert set(params) == SIX_KEYS
    keys_by_kind = {
        "guest": {"kind", "t_ms", "text"},
        "ai": {"kind", "t_ms", "text", "interrupted"},
        "staff_segment": {"kind", "t_start_ms", "t_end_ms", "text"},
        "marker": {"kind", "t_ms", "text"},
    }
    for segment in params["segments"]:
        assert set(segment) == keys_by_kind[segment["kind"]]
        if segment["kind"] == "marker":
            assert MARKER_TEXT.fullmatch(segment["text"])


async def test_more_than_2000_segments_or_an_oversized_body_drops_the_oldest_speech_only() -> None:
    clock = FakeClock()
    machine = Machine()
    buffer = CallTranscript(machine=lambda: machine, clock=clock)
    connected(buffer, machine)
    machine.state = cc.STATE_INITIAL_HOLD
    buffer.observe(event(), transition("hold.started"))
    items: list[Any] = [
        user(f"{letters(index)} " + "x" * 200, BASE + timedelta(seconds=index + 1))
        for index in range(2100)
    ]
    buffer.capture(llm.ChatContext(items=items))
    script = Script(outcome("committed"))
    await writer_for(buffer, script, clock=clock).store()
    (params,) = script.params
    texts = [s["text"] for s in params["segments"]]
    assert len(params["segments"]) <= MAX_SEGMENTS
    assert "[call on hold]" in texts
    assert f"{letters(0)} " + "x" * 200 not in texts
    assert f"{letters(2099)} " + "x" * 200 in texts
    assert len(json.dumps(params, ensure_ascii=False).encode("utf-8")) <= MAX_REQUEST_BYTES


async def test_an_oversized_chat_context_is_sent_empty() -> None:
    clock = FakeClock()
    machine = Machine()
    buffer = CallTranscript(machine=lambda: machine, clock=clock)
    connected(buffer, machine)
    audits: list[str] = []
    script = Script(outcome("committed"))
    chat = "x" * (MAX_CHAT_CONTEXT_BYTES + 1)
    await writer_for(buffer, script, chat=chat, audits=audits, clock=clock).store()
    assert script.params[0]["chat_context"] == ""
    assert "transcript.chat_context_dropped" in audits


# --- the writer ---------------------------------------------------------------------------------


async def test_a_never_connected_call_sends_nothing() -> None:
    audits: list[str] = []
    script = Script()
    writer = writer_for(CallTranscript(machine=Machine), script, audits=audits)
    await writer.store()
    assert writer.state == "skipped"
    assert script.requests == []
    assert audits == ["transcript.skipped"]


async def test_a_session_that_never_started_sends_nothing() -> None:
    clock = FakeClock()
    machine = Machine()
    buffer = CallTranscript(machine=lambda: machine, clock=clock)
    connected(buffer, machine)
    script = Script()
    writer = writer_for(buffer, script, started=False, clock=clock)
    await writer.store()
    assert writer.state == "skipped" and script.requests == []


async def test_a_transient_failure_is_retried_with_the_same_key_and_body() -> None:
    clock = FakeClock()
    machine = Machine()
    buffer = CallTranscript(machine=lambda: machine, clock=clock)
    connected(buffer, machine)
    audits: list[str] = []
    script = Script(
        outcome("failed", "unavailable", retryable=True),
        outcome("unknown"),
        RuntimeError("transport"),
        outcome("committed"),
    )
    writer = writer_for(buffer, script, audits=audits, clock=clock)
    for _ in range(3):
        with pytest.raises(TranscriptNotConfirmed):
            await writer.store()
    await writer.store()
    assert writer.state == "stored"
    assert len({body for body, _ in script.requests}) == 1
    assert {key for _, key in script.requests} == {KEY_PREFIX + CALL_KEY}
    await writer.store()
    assert len(script.requests) == 4
    assert audits.count("transcript.retry") == 3 and "transcript.stored" in audits


@pytest.mark.parametrize("code", sorted(TERMINAL))
async def test_a_session_expiry_refusal_is_terminal(code: str) -> None:
    clock = FakeClock()
    machine = Machine()
    buffer = CallTranscript(machine=lambda: machine, clock=clock)
    connected(buffer, machine)
    audits: list[str] = []
    script = Script(outcome("rejected", code))
    writer = writer_for(buffer, script, audits=audits, clock=clock)
    await writer.store()
    assert writer.state == "lost" and len(script.requests) == 1
    await writer.store()
    await writer.store_at_shutdown()
    assert len(script.requests) == 1
    assert "transcript.session_gone" in audits


async def test_a_definitive_refusal_is_not_retried() -> None:
    clock = FakeClock()
    machine = Machine()
    buffer = CallTranscript(machine=lambda: machine, clock=clock)
    connected(buffer, machine)
    script = Script(outcome("rejected", "policy_refused"))
    writer = writer_for(buffer, script, clock=clock)
    await writer.store()
    await writer.store()
    assert writer.state == "refused" and len(script.requests) == 1


async def test_store_at_shutdown_makes_one_attempt_inside_the_window_only() -> None:
    clock = FakeClock()
    machine = Machine()
    buffer = CallTranscript(machine=lambda: machine, clock=clock)
    connected(buffer, machine)
    machine.state = cc.TERMINAL_STATE
    buffer.observe(event(), transition("call.ended"))  # ends the buffer at the current clock
    clock.advance(60_000)
    script = Script(outcome("failed", "unavailable", retryable=True))
    writer = writer_for(buffer, script, clock=clock)
    await writer.store_at_shutdown()
    assert len(script.requests) == 1 and writer.state == "lost"

    late = FakeClock()
    buffer_late = CallTranscript(machine=lambda: machine, clock=late)
    connected(buffer_late, machine)
    machine.state = cc.TERMINAL_STATE
    buffer_late.observe(event(), transition("call.ended"))  # ended at the connect instant
    late.advance(int(RETRY_WINDOW.total_seconds() * 1000) + 2000)  # the window has closed
    late_script = Script(outcome("committed"))
    late_writer = writer_for(buffer_late, late_script, clock=late)
    await late_writer.store_at_shutdown()
    assert late_script.requests == [] and late_writer.state == "pending"


def test_terminal_codes_are_the_contract_expiry_codes_plus_the_local_one() -> None:
    expected = {
        "session_expired",
        "ai_session_idle",
        "ai_session_expired",
        "ai_session_ended",
        "session_ended",
    }
    assert expected == TERMINAL


def test_the_transcript_reprs_show_counts_only() -> None:
    buffer = CallTranscript(machine=Machine)
    assert repr(buffer) == "CallTranscript(segments=0, connected=False)"
    assert "Secret" not in repr(IssuedCodes())


def test_a_secret_repr_stays_masked_in_the_codes() -> None:
    codes = issued()
    assert CODE not in repr(codes) and CODE not in str(codes)


async def test_the_contract_fake_stores_one_transcript_per_session(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    clock = FakeClock()
    machine = Machine()
    buffer = CallTranscript(machine=lambda: machine, clock=clock)
    connected(buffer, machine)
    buffer.capture(llm.ChatContext(items=[user("hello there", clock.now)]))
    audits: list[str] = []
    async with open_call(site, credential, trusted_credential) as call:

        async def send(params: Mapping[str, Any], key: str) -> CallOutcome:
            return await call.trusted.call(STORE_METHOD, dict(params), idempotency_key=key)

        def writer(key: str) -> TranscriptWriter:
            return TranscriptWriter(
                buffer,
                call_key=key,
                codes=IssuedCodes(),
                chat_context=lambda: "",
                send=send,
                session_started=lambda: True,
                audit=audits.append,
                clock=clock,
            )

        first = writer(CALL_KEY)
        await first.store()
        assert first.state == "stored"
        second = writer("acc-call-" + "2" * 26)
        await second.store()
        assert second.state == "refused"
    assert "transcript.refused" in audits
    assert next(iter(site.transcripts.values()))["call_key"] == CALL_KEY


# --- redaction across turns (a sensitive run split over adjacent turns) ---------------------------


def _transcript_of(turns: list[Any]) -> tuple[CallTranscript, FakeClock]:
    clock = FakeClock()
    machine = Machine()
    buffer = CallTranscript(machine=lambda: machine, clock=clock)
    connected(buffer, machine)
    buffer.capture(llm.ChatContext(items=turns))
    machine.state = cc.TERMINAL_STATE
    buffer.observe(event(), transition("call.ended"))
    return buffer, clock


async def _stored_body(buffer: CallTranscript, clock: FakeClock, codes: IssuedCodes) -> str:
    """The request body the server would store, as text (every field, in the sent order)."""
    script = Script(outcome("committed"))
    await writer_for(buffer, script, codes=codes, clock=clock).store()
    return json.dumps(script.params[-1], sort_keys=True, ensure_ascii=False)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("four eight one", "five one six"),
        ("4 8 1", "5 1 6"),
        ("my code is four eight", "one five one six"),
    ],
)
async def test_an_issued_code_split_across_adjacent_turns_is_not_stored(
    first: str, second: str
) -> None:
    buffer, clock = _transcript_of([user(first, BASE), user(second, BASE + timedelta(seconds=1))])
    body = await _stored_body(buffer, clock, issued())
    assert CODE not in body
    assert first not in body and second not in body
    assert "[redacted:code]" in body


async def test_an_issued_code_read_back_by_the_ai_across_turns_is_not_stored() -> None:
    # The code is said in two guest turns, and the AI's turn reads the whole code back.
    buffer, clock = _transcript_of(
        [
            user("it is four eight one", BASE),
            user("five one six", BASE + timedelta(seconds=1)),
            assistant("Thanks, that is four eight one five one six.", BASE + timedelta(seconds=2)),
        ]
    )
    body = await _stored_body(buffer, clock, issued())
    assert "four eight one" not in body and "five one six" not in body
    assert "481516" not in body


async def test_a_card_split_into_short_turns_is_not_stored() -> None:
    card = "4111111111111111"  # a Luhn-valid test number
    chunks = [card[index : index + 3] for index in range(0, len(card), 3)]
    turns = [user(f"my card number is {chunks[0]}", BASE)]
    turns += [user(chunk, BASE + timedelta(seconds=n)) for n, chunk in enumerate(chunks[1:], 1)]
    buffer, clock = _transcript_of(turns)
    body = await _stored_body(buffer, clock, IssuedCodes())
    assert card not in body
    assert "411111111" not in body and "11111111" not in body
    assert "[redacted:card]" in body


async def test_a_card_split_into_four_digit_turns_is_not_stored() -> None:
    card = "4111111111111111"
    chunks = [card[index : index + 4] for index in range(0, len(card), 4)]
    buffer, clock = _transcript_of(
        [user(chunk, BASE + timedelta(seconds=n)) for n, chunk in enumerate(chunks)]
    )
    body = await _stored_body(buffer, clock, IssuedCodes())
    assert card not in body
    assert "[redacted:card]" in body


async def test_a_non_sensitive_number_split_across_turns_is_kept() -> None:
    # Two digits in total are not a sensitive run: the rules keep them, in both turns.
    buffer, clock = _transcript_of(
        [user("Party of 1", BASE), user("2 children", BASE + timedelta(seconds=1))]
    )
    body = await _stored_body(buffer, clock, IssuedCodes())
    assert "Party of 1" in body and "2 children" in body
    assert "[redacted" not in body


async def test_a_long_digit_run_split_across_turns_is_not_stored() -> None:
    # Two short turns, each below the digit-run rule alone: together they are four digits.
    buffer, clock = _transcript_of([user("ref 12", BASE), user("34", BASE + timedelta(seconds=1))])
    body = await _stored_body(buffer, clock, IssuedCodes())
    assert '"text": "ref [redacted:number]"' in body
    assert '"text": "[redacted:number]"' in body


@pytest.mark.parametrize(
    ("turns", "fragments"),
    [
        (["reference 1234", "56"], ["reference 1234", "56"]),
        (["one two three four", "five six"], ["one two three four", "five six"]),
        (["my account number is 12345", "678"], ["my account number is 12345", "678"]),
        # A valid card (4111111111111111) split 13+3 after an unrelated "12".
        (["room 12", "4111 1111 1111 1", "111"], ["room 12", "4111 1111 1111 1", "111"]),
        (["the ref is two three four five", "six seven"], ["two three four five", "six seven"]),
        # Punctuation at the break does not stop the join (P2), in either direction.
        (["card 4111 1111 1111 1,", "111"], ["4111 1111 1111 1", "111"]),
        (["is it 1234?", "56"], ["1234", "56"]),
        (["my ref is 12;", "34!"], ["my ref is 12", "34!"]),
        (["ref 1234:", "- 56"], ["1234", "56"]),
    ],
)
async def test_a_number_split_across_turns_leaves_no_fragment_in_the_stored_body(
    turns: list[str], fragments: list[str]
) -> None:
    buffer, clock = _transcript_of(
        [user(text, BASE + timedelta(seconds=n)) for n, text in enumerate(turns)]
    )
    body = await _stored_body(buffer, clock, IssuedCodes())
    for fragment in fragments:
        assert fragment not in body
    assert "[redacted:" in body


async def _stored_texts(buffer: CallTranscript, clock: FakeClock, codes: IssuedCodes) -> list[str]:
    """The text of every segment the server would store, in the sent order."""
    body = await _stored_body(buffer, clock, codes)
    return [segment["text"] for segment in json.loads(body)["segments"]]


SIX = "[redacted:number]"


@pytest.mark.parametrize(
    ("first", "second", "stored"),
    [
        ("it is five six\u2026", "seven eight", [f"it is {SIX}\u2026", SIX]),
        ("it is five six", "\u2013 seven eight", [f"it is {SIX}", f"\u2013 {SIX}"]),
        ("it is five six \u2014", "seven eight", [f"it is {SIX} \u2014", SIX]),
        ('it is "five six"', "seven eight", [f'it is "{SIX}"', SIX]),
        ("it is five six", "'seven eight'", [f"it is {SIX}", f"'{SIX}'"]),
        ("it is \u2018five six\u2019", "seven eight", [f"it is \u2018{SIX}\u2019", SIX]),
        ("it is five six", "\u201cseven eight\u201d", [f"it is {SIX}", f"\u201c{SIX}\u201d"]),
    ],
)
async def test_spoken_digits_split_at_edge_punctuation_are_not_stored(
    first: str, second: str, stored: list[str]
) -> None:
    buffer, clock = _transcript_of([user(first, BASE), user(second, BASE + timedelta(seconds=1))])
    assert await _stored_texts(buffer, clock, IssuedCodes()) == stored


# Each view (all speakers, guest only, receptionist only) is matched on the original texts, so a
# mask from one view cannot hide a run from another.


@pytest.mark.parametrize(("outer", "inner"), [(user, assistant), (assistant, user)])
@pytest.mark.parametrize(
    ("between", "stored_between"),
    [
        ("\u201c56 is the room number.\u201d", "\u201c[redacted:code] is the room number.\u201d"),
        ("56 is the room number.", "[redacted:code] is the room number."),
    ],
)
async def test_a_code_split_around_the_other_speaker_is_not_stored(
    outer: Any, inner: Any, between: str, stored_between: str
) -> None:
    buffer, clock = _transcript_of(
        [
            outer("12", BASE),
            inner(between, BASE + timedelta(seconds=1)),
            outer("34", BASE + timedelta(seconds=2)),
        ]
    )
    codes = issued("1234")
    assert await _stored_texts(buffer, clock, codes) == [
        "[redacted:code]",
        stored_between,
        "[redacted:code]",
    ]
    assert buffer.segments(codes)[1] == {"code": 1}


async def test_a_card_split_around_a_receptionist_number_is_not_stored() -> None:
    buffer, clock = _transcript_of(
        [
            user("4111 1111", BASE),
            assistant("12 rooms are free", BASE + timedelta(seconds=1)),
            user("1111 1111", BASE + timedelta(seconds=2)),
        ]
    )
    assert await _stored_texts(buffer, clock, IssuedCodes()) == [
        "[redacted:card]",
        "[redacted:card] rooms are free",
        "[redacted:card]",
    ]
    assert buffer.segments(IssuedCodes())[1] == {"card": 1}


@pytest.mark.parametrize(
    ("turns", "stored"),
    [
        # A code match and a wider digit run overlap in the second turn.
        (
            [user("room 12", BASE), user("34 56 today", BASE + timedelta(seconds=1))],
            ["room [redacted:code]", "[redacted:code] today"],
        ),
        # The runs of two views overlap in the first turn.
        (
            [
                user("12", BASE),
                assistant("56 noted", BASE + timedelta(seconds=1)),
                user("34 78", BASE + timedelta(seconds=2)),
            ],
            ["[redacted:code]", "[redacted:code] noted", "[redacted:code]"],
        ),
    ],
)
async def test_overlapping_matches_in_one_turn_are_replaced_once(
    turns: list[Any], stored: list[str]
) -> None:
    buffer, clock = _transcript_of(turns)
    codes = issued("1234")
    assert await _stored_texts(buffer, clock, codes) == stored
    assert buffer.segments(codes)[1] == {"code": 1}


# Per-turn matches and cross-turn ranges: a range that cuts into a match takes all of it.

_PLACEHOLDERS = re.compile(r"\[redacted:[a-z]+\]")
TURN_LISTS = [
    ["it is blue-falcon-1234\u2026", "56"],
    ["\u201ca9Bx7Qm21234\u201d", "5678"],
    ["it is 12\u2026", "34@example.com"],
    ["12", "34 is free", "56a9Bx7Qm2Lp"],
    ["blue-falcon-1234", "56"],
    ["12", "56a9Bx7Qm2Lp"],
    ["call 555 123", "4567 today"],
    ["mail jane.doe@example.com or 12", "34"],
    ["a9Bx7Qm2Lp4Z 12", "34"],
    ["APMT-00012", "34"],
    ["ref 12", "34 for APMT-00012"],
    ["password is hunter2x 12", "34"],
    ["the password is ab-1234", "56"],
    ["my pin is 12", "34!"],
    ["4111 1111 1111 1111", "12"],
    ["four eight one", "5 1 6 7 8"],
    ["is it 12?", "- 34@example.com"],
    # An issued code inside a secret value: SECRET runs over the placeholder the code rule left.
    ["pin x-48 15 16-word"],
    ["my pin is A-four eight one five one six-Z"],
    ["pin x-48 15 16-word 12", "34"],
    # Three turns: a short middle turn, a code split three ways, and a middle turn with
    # ranges at both edges.
    ["12", "3", "4a9Bx7Qm2Lp5"],
    ["my code is 48", "15", "16, and my email 99x@a.io"],
    ["my number is 55", "51 then bob@x.io and 02", "98a9Bx7Qm2Lp"],
    # Dashes and quotes at the join that the per-turn match may include.
    ["my account is 12\u2013", "\u20133456abcdefgh"],
    ["card 4111\u2014", "\u20141111 1111 1111\u201d"],
    ["it\u2019s 12\u2019", "\u201934@example.com"],
    # P-136: a middle turn with an empty body, and an accented letter right before a masked span.
    ["12", "\u2026", "34@example.com"],
    ["it is 12", "\u00e934@example.com"],
]


def _masked(original: str, redacted: str) -> set[int]:
    """The positions of ``original`` that ``redacted`` replaced with a placeholder."""
    pieces = [re.escape(piece) for piece in _PLACEHOLDERS.split(redacted)]
    found = re.fullmatch("(.*?)".join(pieces), original, re.DOTALL)
    assert found is not None, redacted
    return {n for group in range(1, len(pieces)) for n in range(*found.span(group))}


@pytest.mark.parametrize("speakers", [(user, user, user), (user, assistant, user)])
@pytest.mark.parametrize("turns", TURN_LISTS)
def test_what_is_masked_in_a_turn_alone_is_masked_in_the_transcript(
    turns: list[str], speakers: tuple[Any, ...]
) -> None:
    buffer, _ = _transcript_of(
        [speakers[n](text, BASE + timedelta(seconds=n)) for n, text in enumerate(turns)]
    )
    codes = issued()
    segments, _ = buffer.segments(codes)
    stored = [item["text"] for item in segments if item["kind"] in ("guest", "ai")]
    for original, final in zip(turns, stored, strict=True):
        alone = _masked(original, redact_text(original, codes)[0])
        assert alone <= _masked(original, final), (original, final)


@pytest.mark.parametrize(
    ("turns", "stored", "kind"),
    [
        (
            ["it is blue-falcon-1234\u2026", "56"],
            ["it is [redacted:token]\u2026", "[redacted:token]"],
            "token",
        ),
        (["blue-falcon-1234", "56"], ["[redacted:token]", "[redacted:token]"], "token"),
        (
            ["\u201ca9Bx7Qm21234\u201d", "5678"],
            ["\u201c[redacted:token]\u201d", "[redacted:token]"],
            "token",
        ),
        (
            ["it is 12\u2026", "34@example.com"],
            ["it is [redacted:email]\u2026", "[redacted:email]"],
            "email",
        ),
        (["APMT-00012", "34"], ["[redacted:booking]", "[redacted:booking]"], "booking"),
        (
            ["the password is ab-1234", "56"],
            ["the password is [redacted:secret]", "[redacted:secret]"],
            "secret",
        ),
        (["four eight one", "5 1 6 7 8"], ["[redacted:code]", "[redacted:code]"], "code"),
        (["pin x-48 15 16-word"], ["pin [redacted:code]"], "code"),
        (["my pin is A-four eight one five one six-Z"], ["my pin is [redacted:code]"], "code"),
    ],
)
async def test_a_cross_turn_range_takes_the_whole_match_it_cuts_into(
    turns: list[str], stored: list[str], kind: str
) -> None:
    buffer, clock = _transcript_of(
        [user(text, BASE + timedelta(seconds=n)) for n, text in enumerate(turns)]
    )
    assert await _stored_texts(buffer, clock, issued()) == stored
    assert buffer.segments(issued())[1] == {kind: 1}


async def test_a_token_after_a_receptionist_number_is_masked_whole() -> None:
    buffer, clock = _transcript_of(
        [
            user("12", BASE),
            assistant("34 is free", BASE + timedelta(seconds=1)),
            user("56a9Bx7Qm2Lp", BASE + timedelta(seconds=2)),
        ]
    )
    assert await _stored_texts(buffer, clock, IssuedCodes()) == [
        "[redacted:token]",
        "[redacted:token] is free",
        "[redacted:token]",
    ]
    assert buffer.segments(IssuedCodes())[1] == {"token": 1}


async def test_a_guest_split_with_an_ai_turn_between_the_halves_is_not_stored() -> None:
    # The guest says the halves of a reference, and the receptionist speaks in between (P3).
    buffer, clock = _transcript_of(
        [
            user("my ref is 56", BASE),
            assistant("Go on.", BASE + timedelta(seconds=1)),
            user("78", BASE + timedelta(seconds=2)),
        ]
    )
    body = await _stored_body(buffer, clock, IssuedCodes())
    assert "my ref is 56" not in body and "78" not in body
    assert '"text": "my ref is [redacted:number]"' in body
    assert '"text": "[redacted:number]"' in body


async def test_a_receptionist_split_with_a_guest_turn_between_the_halves_is_not_stored() -> None:
    # The receptionist reads a reference in two turns, and the guest speaks in between (P3).
    buffer, clock = _transcript_of(
        [
            assistant("the ref is 56", BASE),
            user("thanks", BASE + timedelta(seconds=1)),
            assistant("78 is noted", BASE + timedelta(seconds=2)),
        ]
    )
    body = await _stored_body(buffer, clock, IssuedCodes())
    assert "the ref is 56" not in body and "78 is noted" not in body
    assert '"text": "the ref is [redacted:number]"' in body
    assert '"text": "[redacted:number] is noted"' in body


async def test_a_five_and_three_split_read_back_by_the_ai_is_not_stored() -> None:
    buffer, clock = _transcript_of(
        [
            user("my reference is 12345", BASE),
            user("678", BASE + timedelta(seconds=1)),
            assistant("Thanks, I have 12345 678 noted.", BASE + timedelta(seconds=2)),
        ]
    )
    body = await _stored_body(buffer, clock, IssuedCodes())
    for fragment in ("12345", "678", "12345 678"):
        assert fragment not in body


async def test_a_session_that_times_out_then_expires_is_terminal_through_the_real_client(
    credential: ApiCredential,
) -> None:
    clock = FakeClock()
    machine = Machine()
    buffer = CallTranscript(machine=lambda: machine, clock=clock)
    connected(buffer, machine)
    machine.state = cc.TERMINAL_STATE
    buffer.observe(event(), transition("call.ended"))
    sent: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        if len(sent) == 1:
            raise httpx2.ReadTimeout("synthetic timeout")
        expired = {"status": "rejected", "code": "session_expired", "retryable": False}
        return httpx2.Response(401, json={"message": expired})

    audits: list[str] = []
    async with FrappeClient(
        BASE_URL,
        credential,
        session=SessionContext(Secret(SESSION_TOKEN)),
        transport=httpx2.MockTransport(handler),
    ) as frappe:
        writer = TranscriptWriter(
            buffer,
            call_key=CALL_KEY,
            codes=IssuedCodes(),
            chat_context=lambda: "",
            send=lambda params, key: frappe.call(
                STORE_METHOD, dict(params), idempotency_key=key, max_attempts=1
            ),
            session_started=lambda: True,
            audit=audits.append,
            clock=clock,
        )
        with pytest.raises(TranscriptNotConfirmed):
            await writer.store()
        assert len(sent) == 1  # the client made one attempt: the finalizer owns the retry
        await writer.store()
        await writer.store_at_shutdown()
    assert writer.state == "lost"
    assert len(sent) == 2
    assert "transcript.session_gone" in audits


async def test_a_retryable_503_is_retried_by_the_writer_with_the_same_key(
    credential: ApiCredential,
) -> None:
    clock = FakeClock()
    machine = Machine()
    buffer = CallTranscript(machine=lambda: machine, clock=clock)
    connected(buffer, machine)
    machine.state = cc.TERMINAL_STATE
    buffer.observe(event(), transition("call.ended"))
    unavailable = {"status": "failed", "code": "unavailable", "retryable": True}
    committed = {"status": "committed", "data": {"transcript_id": "AICT-x"}}
    replies = [
        httpx2.Response(503, json={"message": unavailable}),
        httpx2.Response(200, json={"message": committed}),
    ]
    sent: list[httpx2.Request] = []
    audits: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return replies[len(sent) - 1]

    async with FrappeClient(
        BASE_URL,
        credential,
        session=SessionContext(Secret(SESSION_TOKEN)),
        transport=httpx2.MockTransport(handler),
    ) as frappe:
        writer = TranscriptWriter(
            buffer,
            call_key=CALL_KEY,
            codes=IssuedCodes(),
            chat_context=lambda: "",
            send=lambda params, key: frappe.call(
                STORE_METHOD, dict(params), idempotency_key=key, max_attempts=1
            ),
            session_started=lambda: True,
            audit=audits.append,
            clock=clock,
        )
        with pytest.raises(TranscriptNotConfirmed):
            await writer.store()
        await writer.store()
    assert writer.state == "stored"
    assert len(sent) == 2
    assert sent[0].headers["Idempotency-Key"] == sent[1].headers["Idempotency-Key"]
