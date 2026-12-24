"""The call transcript (S1-8w): the worker half of ``transcripts.store_transcript``.

The worker keeps the call's guest and receptionist turns in memory (from the same history
snapshots the recovery uses), the state-driven markers and the staff intervals, and stores them
once through the server method before ``end_session`` (transcripts.md sections 3-5). The text is
redacted here first: the codes the caller typed (the worker never holds a code that was only
read out), then the worker rules in contract order. The server matches every issued code by hash.

Names only in every log line: audit names, exception class names, enums and integers. Never a
transcript text, an issued code, a call key, an identity or a payload. No ``repr`` shows any of
them.

Contract name: ``calls.store_transcript`` (contract docs section 4). The server method is
``ai_call_center.api.transcripts.store_transcript`` (PR #95 ``api/transcripts.py``), so
:data:`STORE_METHOD` is the server name. The server keys the write ``transcript-<call_key>`` and
accepts one transcript per session.
"""

from __future__ import annotations

import asyncio
import bisect
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Final, Literal

from livekit.agents import llm

from receptionist import call_contract as cc
from receptionist.booking import Clock, utc_now
from receptionist.call_events import RETRY_WINDOW, TERMINAL_CODES
from receptionist.call_state import Event, Transition
from receptionist.call_wiring import FIRST_SEED_PREAMBLE
from receptionist.contract import UNCERTAIN_STATUSES, CallOutcome
from receptionist.guest_context import EMAIL, NUMBER, PLACEHOLDER, SECRET, TOKEN
from receptionist.recovery import RECOVERY_PREAMBLE
from receptionist.secrets import Secret

logger = logging.getLogger("receptionist.transcript")

# The server method (contract name calls.store_transcript; F2 in the S1-8w spec).
STORE_METHOD: Final = "transcripts.store_transcript"
KEY_PREFIX: Final = "transcript-"
STAFF_MARKER: Final = "[staff segment not transcribed]"
MARKER_HOLD: Final = "[call on hold]"
MARKER_RETURNED: Final = "[returned to AI]"
MAX_SEGMENTS: Final = 2000
MAX_CHAT_CONTEXT_BYTES: Final = 20480
# A margin under the server's 320 KiB request-body cap.
MAX_REQUEST_BYTES: Final = 320 * 1024 - 4096
MAX_T_MS: Final = 86_400_000
MAX_COUNT: Final = 1_000_000
# A shorter issued code is not matched: it would redact ordinary words.
CODE_MIN_CHARS: Final = 4
CODE_MAX_CHARS: Final = 64
REDACTION_KINDS: Final = ("code", "email", "secret", "token", "booking", "card", "number")
# The session-expiry refusals of the server, plus the client's local `session_ended`: terminal.
TERMINAL: Final[frozenset[str]] = TERMINAL_CODES | {"session_ended"}
_STAFF_STATES: Final = frozenset({cc.STATE_TRANSFERRED, "staff_hold"})
MARKER_TEXT: Final = re.compile(
    r"\[(?:call on hold|returned to AI|AI recovery: [a-z_]{1,40}|call ended: [a-z_]{1,40})\]"
)
REASON: Final = re.compile(r"[a-z_]{1,40}")
# A copy of the PR #95 server patterns (the booking reference and the card digit run).
BOOKING_REF: Final = re.compile(r"\b[A-Z]{2,6}(?:-[A-Z0-9]{2,6})*-\d{3,}\b")
CARD_RUN: Final = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")
SPOKEN_RUN: Final = re.compile(
    r"(?<![A-Za-z])(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)"
    r"(?:[\s,.-]+(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)){3,}(?![A-Za-z])",
    re.IGNORECASE,
)
# Each digit and the words that say it ("oh" is a zero, as the caller says it).
_SPOKEN: Final[dict[str, tuple[str, ...]]] = {
    "0": ("zero", "oh"),
    "1": ("one",),
    "2": ("two",),
    "3": ("three",),
    "4": ("four",),
    "5": ("five",),
    "6": ("six",),
    "7": ("seven",),
    "8": ("eight",),
    "9": ("nine",),
}
_SEPARATOR: Final = r"[\s,.\-]*"
# The joined speech of adjacent turns: a turn can carry part of a code, of a card or of a digit
# run. A turn break separates like a space. The punctuation and whitespace at the edge of a turn
# ("4111 1111 1,", "is it 1234?") are not part of the joined speech: they are left out of the join
# and kept in the stored text.
_TURN_JOIN: Final = "\n"
_TURN_EDGE: Final = " \t\r\n\f\v,.:;?!-\u2026\u2013\u2014\"'\u2018\u2019\u201c\u201d"
_DIGIT: Final = re.compile(r"[0-9]")
# The characters a card or a digit run may have between its digits.
_RUN_GAP: Final = re.compile(r"[\s().-]*")
# When matches overlap, the kind that ranks highest is kept (the order ``redact_text`` runs in).
_KIND_RANK: Final[dict[str, int]] = {
    "code": 7,
    "email": 6,
    "secret": 5,
    "token": 4,
    "booking": 3,
    "card": 2,
    "number": 1,
}
# The rules of the cross-turn pass (the issued codes are matched in the joined text as well).
_CROSS_RULES: Final = frozenset({"code", "card", "number"})

WriterState = Literal["pending", "stored", "skipped", "lost", "refused"]


class TranscriptNotConfirmed(RuntimeError):
    """The transcript write is not confirmed yet: the finalizer retries it. The message is fixed."""

    def __init__(self) -> None:
        super().__init__("transcript not confirmed")


def luhn_valid(digits: str) -> bool:
    """The Luhn check of a digit string (the PR #95 algorithm, without a library)."""
    total = 0
    for index, ch in enumerate(reversed(digits)):
        value = int(ch)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _is_card(run: str) -> bool:
    digits = re.sub(r"\D", "", run)
    return 13 <= len(digits) <= 19 and luhn_valid(digits)


def _code_pattern(value: str) -> re.Pattern[str]:
    """One issued code as a pattern: its digits in digit, separated and spoken forms."""
    parts: list[str] = []
    for ch in value:
        if ch in _SPOKEN:
            alternatives = (ch, *_SPOKEN[ch])
            parts.append("(?:" + "|".join(re.escape(alt) for alt in alternatives) + ")")
        else:
            parts.append(re.escape(ch))
    body = _SEPARATOR.join(parts)
    return re.compile(r"(?<![A-Za-z0-9])" + body + r"(?![A-Za-z0-9])", re.IGNORECASE)


class IssuedCodes:
    """The one-time codes the caller entered in this call."""

    def __init__(self) -> None:
        self._codes: list[Secret] = []

    def add(self, code: Secret) -> None:
        """Keep a code for redaction. Never raises: a code that cannot be kept is logged by name."""
        try:
            value = code.reveal().strip()
            if not CODE_MIN_CHARS <= len(value) <= CODE_MAX_CHARS:
                return
            if any(held.reveal() == value for held in self._codes):
                return
            self._codes.append(Secret(value))
        except Exception as exc:
            logger.warning("issued code not kept (%s)", type(exc).__name__)

    def patterns(self) -> list[re.Pattern[str]]:
        return [_code_pattern(code.reveal()) for code in self._codes]

    def __repr__(self) -> str:
        return f"IssuedCodes(count={len(self._codes)})"


def _mask(kind: str) -> Callable[[re.Match[str]], str]:
    def replace(match: re.Match[str]) -> str:
        del match
        return PLACEHOLDER.format(kind=kind)

    return replace


_REDACTED_PREFIX: Final = "[redacted:"


def _secret_replacement(match: re.Match[str]) -> str:
    # A keyword followed by "is" or "was" and then an already-redacted issued code (for example
    # "code is [redacted:code]") is left alone: the "is" is not a secret value. The secret rule
    # runs after the code rule, so without this guard it would take "is" as the value.
    value = match.group(3)
    if value.lower() in ("is", "was") and match.string[match.end() :].lstrip().startswith(
        _REDACTED_PREFIX
    ):
        return match.group(0)
    return f"{match.group(1)}{match.group(2)}{PLACEHOLDER.format(kind='secret')}"


def _redact(
    text: str, codes: IssuedCodes
) -> tuple[str, dict[str, int], list[tuple[int, int, str]]]:
    """``redact_text``, plus what it masked as (start, end, kind) spans of the original ``text``.

    The rules run one after another, so a later match can run over an earlier placeholder (a
    secret value that holds an issued code). The spans follow every replacement back to the
    original positions; where they cover each other, the highest-ranking kind wins.
    """
    counts: dict[str, int] = {}
    # For each character of the current text: the original range it stands for, and its kind
    # when it is part of a placeholder.
    origin: list[tuple[int, int, str | None]] = [(n, n + 1, None) for n in range(len(text))]

    def run(
        pattern: re.Pattern[str],
        value: str,
        kind: str,
        repl: Callable[[re.Match[str]], str],
    ) -> str:
        edits: list[tuple[int, int, int]] = []  # (start, end, new length) in ``value``

        def counted(match: re.Match[str]) -> str:
            result = repl(match)
            if result != match.group(0):  # only a real replacement is counted
                counts[kind] = counts.get(kind, 0) + 1
                start = match.start(3) if kind == "secret" else match.start()
                edits.append((start, match.end(), len(result) - (start - match.start())))
            return result

        replaced = pattern.sub(counted, value)
        for start, end, length in reversed(edits):
            covered = origin[start:end]
            kinds = [kind, *(found for _, _, found in covered if found is not None)]
            top = max(kinds, key=_KIND_RANK.__getitem__)
            origin[start:end] = [(covered[0][0], covered[-1][1], top)] * length
        return replaced

    def card(match: re.Match[str]) -> str:
        return PLACEHOLDER.format(kind="card") if _is_card(match.group(0)) else match.group(0)

    s = text
    for pattern in codes.patterns():
        s = run(pattern, s, "code", _mask("code"))
    s = run(EMAIL, s, "email", _mask("email"))
    s = run(SECRET, s, "secret", _secret_replacement)
    s = run(TOKEN, s, "token", _mask("token"))
    s = run(BOOKING_REF, s, "booking", _mask("booking"))
    s = run(CARD_RUN, s, "card", card)
    s = run(NUMBER, s, "number", _mask("number"))
    s = run(SPOKEN_RUN, s, "number", _mask("number"))
    spans = sorted({(lo, hi, kind) for lo, hi, kind in origin if kind is not None})
    return s, counts, spans


def redact_text(text: str, codes: IssuedCodes) -> tuple[str, dict[str, int]]:
    """Redact one piece of speech, in the transcripts.md section 5 order.

    The exact codes the caller typed come first, then e-mail, secret, token, booking, card
    (Luhn checked), digit runs and spoken digit runs. Returns the text and the non-zero count of
    each kind. Pure:
    nothing is logged.
    """
    redacted, counts, _ = _redact(text, codes)
    return redacted, counts


def _crosses(start: int, end: int, joins: list[int]) -> bool:
    """True when the span [start, end) contains a turn break (``joins`` is sorted)."""
    index = bisect.bisect_left(joins, start)
    return index < len(joins) and joins[index] < end


def _card_windows(joined: str, joins: list[int]) -> list[tuple[int, int]]:
    """Every Luhn-valid 13-19 digit window of the joined digit runs that crosses a turn break.

    A run is digits separated only by ``_RUN_GAP``. Each window is tested on its own, so a greedy
    run that fails Luhn as a whole (a previous turn's "12" in front of a card) does not hide the
    card inside it.
    """
    runs: list[list[int]] = []
    for match in _DIGIT.finditer(joined):
        position = match.start()
        if runs and _RUN_GAP.fullmatch(joined, runs[-1][-1] + 1, position):
            runs[-1].append(position)
        else:
            runs.append([position])
    windows: list[tuple[int, int]] = []
    for run in runs:
        for first in range(len(run)):
            for last in range(first + 12, min(first + 19, len(run))):
                start, end = run[first], run[last] + 1
                if not _crosses(start, end, joins):
                    continue
                digits = "".join(joined[position] for position in run[first : last + 1])
                if luhn_valid(digits):
                    windows.append((start, end))
    return windows


def _view_matches(
    texts: list[str],
    view: list[int],
    codes: IssuedCodes,
    rules: frozenset[str],
) -> list[tuple[str, list[tuple[int, int, int]]]]:
    """The sensitive runs of one view (the turns ``view``, in order), matched on the joined turns.

    Each turn is taken without its edge punctuation and whitespace (``_TURN_EDGE``) and the bodies
    are joined with a turn break. A card or number match is kept only when it contains a turn
    break: a match inside one turn is left to ``redact_text``, which sees the whole turn. Returns
    each match as its kind and its (turn, start, end) ranges in the original turn texts.
    """
    bodies = [texts[turn].strip(_TURN_EDGE) for turn in view]
    starts: list[int] = []
    position = 0
    for body in bodies:
        starts.append(position)
        position += len(body) + len(_TURN_JOIN)
    joined = _TURN_JOIN.join(bodies)
    joins = [start - len(_TURN_JOIN) for start in starts[1:]]
    spans: list[tuple[int, int, str]] = []
    if "code" in rules:
        for pattern in codes.patterns():
            spans.extend((m.start(), m.end(), "code") for m in pattern.finditer(joined))
    if "card" in rules:
        windows = _card_windows(joined, joins)
        spans.extend((start, end, "card") for start, end in windows)
    if "number" in rules:
        for pattern in (NUMBER, SPOKEN_RUN):
            for match in pattern.finditer(joined):
                if _crosses(match.start(), match.end(), joins):
                    spans.append((match.start(), match.end(), "number"))
    leads = [len(texts[turn]) - len(texts[turn].lstrip(_TURN_EDGE)) for turn in view]
    matches: list[tuple[str, list[tuple[int, int, int]]]] = []
    for span_start, span_end, kind in spans:
        ranges: list[tuple[int, int, int]] = []
        # The first body that can overlap the span, found by its start offset.
        index = bisect.bisect_right(starts, span_start) - 1
        while index < len(starts) and starts[index] < span_end:
            body, lead, start = bodies[index], leads[index], starts[index]
            lo, hi = max(span_start, start), min(span_end, start + len(body))
            if lo < hi:
                ranges.append((view[index], lead + lo - start, lead + hi - start))
            index += 1
        matches.append((kind, ranges))
    return matches


def redact_across(
    texts: list[str],
    views: list[list[int]],
    codes: IssuedCodes,
    rules: frozenset[str],
) -> tuple[list[str], dict[str, int]]:
    """Redact the sensitive runs that span adjacent turns (the speech of one call, in order).

    Every view (a list of turn positions) is matched with the ``rules`` ("code", "card", "number":
    the codes the caller typed, the Luhn-valid cards, the digit and spoken digit runs) on the
    original texts, before anything is masked. A turn that has such a range also takes everything
    ``redact_text`` masks in the original turn (``_redact``): replacing only the range could leave
    the rest of an e-mail, secret or token unmatched and readable. In each turn the overlapping and
    adjacent ranges of all matches are merged and replaced once. Matches that share a merged range
    are one run: it is counted once, with the kind that ranks highest. Pure.
    """
    matches = [match for view in views for match in _view_matches(texts, view, codes, rules)]
    ranges: list[list[tuple[int, int, int]]] = [[] for _ in texts]
    for index, (_, parts) in enumerate(matches):
        for turn, lo, hi in parts:
            ranges[turn].append((lo, hi, index))
    # A turn that is changed here takes all of its per-turn spans: what is left of it might no
    # longer match the rule that would have masked it.
    for turn, text in enumerate(texts):
        if not ranges[turn]:
            continue
        for start, end, kind in _redact(text, codes)[2]:
            ranges[turn].append((start, end, len(matches)))
            matches.append((kind, []))
    parent = list(range(len(matches)))

    def root(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    blocks: list[list[tuple[int, int, int]]] = []  # (start, end, a match) per turn
    for found in ranges:
        merged: list[tuple[int, int, int]] = []
        for lo, hi, index in sorted(found):
            if merged and lo <= merged[-1][1]:
                start, end, first = merged[-1]
                parent[root(index)] = root(first)
                merged[-1] = (start, max(end, hi), first)
            else:
                merged.append((lo, hi, index))
        blocks.append(merged)
    kinds: dict[int, str] = {}
    for index, (kind, _) in enumerate(matches):
        run = root(index)
        if run not in kinds or _KIND_RANK[kind] > _KIND_RANK[kinds[run]]:
            kinds[run] = kind
    counts: dict[str, int] = {}
    for kind in kinds.values():
        counts[kind] = counts.get(kind, 0) + 1
    redacted: list[str] = []
    for text, turn_blocks in zip(texts, blocks, strict=True):
        pieces: list[str] = []
        cursor = 0
        for lo, hi, index in turn_blocks:
            pieces.append(text[cursor:lo])
            pieces.append(PLACEHOLDER.format(kind=kinds[root(index)]))
            cursor = hi
        pieces.append(text[cursor:])
        redacted.append("".join(pieces))
    return redacted, counts


def _add_counts(total: dict[str, int], found: Mapping[str, int]) -> None:
    for kind, number in found.items():
        total[kind] = min(total.get(kind, 0) + number, MAX_COUNT)


class CallTranscript:
    """The call's transcript buffer (one per call). Filled from the state transitions and the
    history snapshots, read once by the writer. Nothing here is logged."""

    def __init__(self, *, machine: Callable[[], Any], clock: Clock = utc_now) -> None:
        self._machine = machine
        self._clock = clock
        self._connected_at: datetime | None = None
        self._ended_at: datetime | None = None
        self._chat: list[tuple[int, int, dict[str, Any]]] = []
        self._marks: list[tuple[int, int, dict[str, Any]]] = []
        self._staff_open: int | None = None
        self._seq = 0

    @property
    def connected_at(self) -> datetime | None:
        return self._connected_at

    @property
    def ended_at(self) -> datetime | None:
        return self._ended_at

    def _offset(self, at: datetime) -> int:
        if self._connected_at is None:
            return 0
        millis = int((at - self._connected_at).total_seconds() * 1000)
        return min(max(millis, 0), MAX_T_MS)

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def observe(self, event: Event, result: Transition) -> None:
        """One processed transition. Never raises."""
        del event
        try:
            self._observe(result)
        except Exception as exc:
            logger.warning("transcript transition not recorded (%s)", type(exc).__name__)

    def _observe(self, result: Transition) -> None:
        machine = self._machine()
        if "call.connected" in result.audit and self._connected_at is None:
            self._connected_at = self._clock()
        if self._connected_at is None:
            return  # nothing is recorded before the call connects
        now_ms = self._offset(self._clock())
        state = machine.state
        if state in _STAFF_STATES and self._staff_open is None:
            self._staff_open = now_ms
        elif state not in _STAFF_STATES and self._staff_open is not None:
            staff = {
                "kind": "staff_segment",
                "t_start_ms": self._staff_open,
                "t_end_ms": now_ms,
                "text": STAFF_MARKER,
            }
            self._marks.append((self._staff_open, self._next_seq(), staff))
            self._staff_open = None
        for name in result.audit:
            text = _marker_text(name, result, machine)
            if text is not None:
                marker = {"kind": "marker", "t_ms": now_ms, "text": text}
                self._marks.append((now_ms, self._next_seq(), marker))
        if state == cc.TERMINAL_STATE and self._ended_at is None:
            self._ended_at = self._clock()

    def capture(self, history: llm.ChatContext) -> None:
        """The guest and receptionist turns of a session's history snapshot. Never raises."""
        try:
            self._capture(history)
        except Exception as exc:
            logger.warning("transcript history not captured (%s)", type(exc).__name__)

    def _capture(self, history: llm.ChatContext) -> None:
        for item in history.items:
            if not isinstance(item, llm.ChatMessage):
                continue
            text = (item.text_content or "").strip()
            if not text:
                continue
            if item.role == "user":
                if text.startswith((RECOVERY_PREAMBLE, FIRST_SEED_PREAMBLE)):
                    continue  # a seed, not the guest's speech
                segment: dict[str, Any] = {"kind": "guest", "text": text}
            elif item.role == "assistant":
                interrupted = bool(getattr(item, "interrupted", False))
                segment = {"kind": "ai", "text": text, "interrupted": interrupted}
            else:
                continue
            at_ms = 0
            if self._connected_at is not None:
                at_ms = self._offset(datetime.fromtimestamp(item.created_at, UTC))
            segment["t_ms"] = at_ms
            self._chat.append((at_ms, self._next_seq(), segment))

    def segments(self, codes: IssuedCodes) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """The redacted segments in call order, and the redaction count of each kind."""
        marks = list(self._marks)
        if self._staff_open is not None:
            # An open staff interval is closed in this output only; the state is not changed.
            end_ms = self._offset(self._ended_at or self._clock())
            staff = {
                "kind": "staff_segment",
                "t_start_ms": self._staff_open,
                "t_end_ms": end_ms,
                "text": STAFF_MARKER,
            }
            marks.append((self._staff_open, self._seq + 1, staff))
        ordered = sorted([*self._chat, *marks], key=lambda entry: (entry[0], entry[1]))
        segments: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        speech: list[int] = []
        for _, _, segment in ordered:
            if segment["kind"] in ("guest", "ai"):
                speech.append(len(segments))
            segments.append(segment)
        # The speech turns in call order (markers and staff intervals are not speech and do not
        # separate them). A sensitive run can be split across turns, so the issued codes, the
        # cards and the digit runs that cross a turn break are matched over the joined turns:
        # all of them, the guest's turns alone and the receptionist's turns alone (a turn of the
        # other speaker between two halves does not stop the join). A masked part is no longer
        # visible to a later match, so all three views are matched on the original texts and
        # replaced once. Then each turn is redacted on its own.
        texts = [segments[index]["text"] for index in speech]
        views = [list(range(len(speech)))]
        views += [
            [position for position, index in enumerate(speech) if segments[index]["kind"] == kind]
            for kind in ("guest", "ai")
        ]
        texts, found = redact_across(texts, views, codes, _CROSS_RULES)
        _add_counts(counts, found)
        for position, text in enumerate(texts):
            redacted, found = redact_text(text, codes)
            texts[position] = redacted
            _add_counts(counts, found)
        for index, text in zip(speech, texts, strict=True):
            segments[index] = {**segments[index], "text": text}
        return segments, counts

    def __repr__(self) -> str:
        return (
            f"CallTranscript(segments={len(self._chat) + len(self._marks)}, "
            f"connected={self._connected_at is not None})"
        )


def _marker_text(name: str, result: Transition, machine: Any) -> str | None:
    if name == "hold.started":
        return MARKER_HOLD
    if name == "ai.recovered":
        reason = "no_recipients" if result.row_id == "T11" else machine.ctx.recovery_reason
        if isinstance(reason, str) and REASON.fullmatch(reason):
            return f"[AI recovery: {reason}]"
        return None
    if name == "returned_to_ai":
        return MARKER_RETURNED
    if name == "call.ended":
        reason = machine.ctx.end_reason
        if isinstance(reason, str) and REASON.fullmatch(reason):
            return f"[call ended: {reason}]"
        return None
    return None


class TranscriptWriter:
    """The transcript's client (one per call): sends the stored transcript once and retries it only
    while the outcome is uncertain. Its state and its audit names are the only record."""

    def __init__(
        self,
        transcript: CallTranscript,
        *,
        call_key: str,
        codes: IssuedCodes,
        chat_context: Callable[[], str],
        send: Callable[[Mapping[str, Any], str], Awaitable[CallOutcome]],
        session_started: Callable[[], bool],
        audit: Callable[[str], None],
        clock: Clock = utc_now,
    ) -> None:
        self._transcript = transcript
        self._call_key = call_key
        self._key = KEY_PREFIX + call_key
        self._codes = codes
        self._chat_context = chat_context
        self._send = send
        self._session_started = session_started
        self._audit = audit
        self._clock = clock
        self._state: WriterState = "pending"
        self._lock = asyncio.Lock()
        self._params: dict[str, Any] | None = None

    @property
    def state(self) -> WriterState:
        return self._state

    def __repr__(self) -> str:
        return f"TranscriptWriter(state={self._state})"

    async def store(self) -> None:
        """The effect handler, run in the finalization before end_session. Raises only to ask for
        a retry (:class:`TranscriptNotConfirmed`)."""
        async with self._lock:
            await self._attempt()

    async def store_at_shutdown(self, *, again: bool = False) -> bool:
        """One attempt at shutdown, while the write is pending and inside the retry window. Never
        raises. True: not confirmed, and still pending for the second try ``again`` announces."""
        try:
            async with self._lock:
                if self._state != "pending":
                    return False
                ended = self._transcript.ended_at
                if ended is not None and self._clock() >= ended + RETRY_WINDOW:
                    return False
                await self._attempt()
        except TranscriptNotConfirmed:
            logger.warning("transcript not confirmed at shutdown")
            if again:
                return True
            self._state = "lost"
        except Exception as exc:
            logger.warning("transcript not stored at shutdown (%s)", type(exc).__name__)
            self._state = "lost"
        return False

    def _finish(self, state: WriterState, audit_name: str) -> None:
        self._state = state
        self._audit(audit_name)

    async def _attempt(self) -> None:
        if self._state != "pending":
            return
        if self._transcript.connected_at is None:
            self._finish("skipped", "transcript.skipped")  # a never-connected call
            return
        if not self._session_started():
            self._finish("skipped", "transcript.skipped")
            return
        params = self._params if self._params is not None else self._build_params()
        self._params = params  # built once: every retry sends the same body
        try:
            outcome = await self._send(params, self._key)
        except Exception as exc:
            self._audit("transcript.retry")
            logger.warning("transcript write failed (%s)", type(exc).__name__)
            raise TranscriptNotConfirmed() from exc
        if outcome.succeeded:
            self._finish("stored", "transcript.stored")
            return
        if outcome.code in TERMINAL:
            logger.warning("transcript refused, session ended (%s)", outcome.code)
            self._finish("lost", "transcript.session_gone")
            return
        if outcome.status in UNCERTAIN_STATUSES or outcome.retryable:
            self._audit("transcript.retry")
            raise TranscriptNotConfirmed()
        logger.warning("transcript refused (%s)", outcome.code)
        self._finish("refused", "transcript.refused")

    def _build_params(self) -> dict[str, Any]:
        segments, counts = self._transcript.segments(self._codes)
        chat = self._chat_context()
        if len(chat.encode("utf-8")) > MAX_CHAT_CONTEXT_BYTES:
            chat = ""
            self._audit("transcript.chat_context_dropped")
        connected = self._transcript.connected_at
        ended = self._transcript.ended_at or self._clock()
        params: dict[str, Any] = {
            "call_key": self._call_key,
            "started_at": connected.isoformat() if connected is not None else "",
            "ended_at": ended.isoformat(),
            "chat_context": chat,
            "segments": segments,
            "redaction_counts": counts,
        }
        dropped = _trim(params)
        if dropped:
            logger.info("transcript.trimmed count=%d", dropped)
        return params


def _trim(params: dict[str, Any]) -> int:
    """Drop the oldest guest and receptionist speech until the payload fits the server's limits.
    Markers and staff segments are kept. Returns the number of segments dropped."""
    dropped = 0
    segments: list[dict[str, Any]] = params["segments"]
    while len(segments) > MAX_SEGMENTS and _drop_oldest_speech(segments):
        dropped += 1
    while _body_bytes(params) > MAX_REQUEST_BYTES and _drop_oldest_speech(segments):
        dropped += 1
    return dropped


def _drop_oldest_speech(segments: list[dict[str, Any]]) -> bool:
    for index, segment in enumerate(segments):
        if segment["kind"] in ("guest", "ai"):
            del segments[index]
            return True
    return False


def _body_bytes(params: Mapping[str, Any]) -> int:
    return len(json.dumps(params, ensure_ascii=False).encode("utf-8"))
