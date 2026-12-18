"""Guest chat context: sanitise, redact, cap, fence (S1-3, PACKET 2.2; T0-2 chat-context reference).

The block is built in the worker, held server-side under the reservation id and never put in a
token. The steps and their order follow ``docs/receptionist/contracts/tools/check-chat-context.mjs``
(the T0-2 reference): sanitise, redact, render, cap and shorten, fence. Deliberate differences, each
named in the S1-3 commit message: the 16 KB cap applies to the WHOLE block, fence lines included
(the brief's rule), and spoken digit runs are masked in addition to the four ``call_redaction``
rules.

The redaction rules are ported from ``apps/ai_call_center/ai_call_center/call_redaction.py``
(``RULES`` and ``redact``, lines 91-125): the worker cannot import the Frappe app.
"""

from __future__ import annotations

import re
import secrets
import threading
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, NamedTuple

from receptionist.guest_contract import (
    CHAT_FOOTER,
    CHAT_HEADER,
    CLAIM_GRACE_S,
    CONTEXT_CAP_BYTES,
    CONTEXT_REF_BYTES,
    CONTEXT_REF_PREFIX,
    ROLE_GUEST,
    ROLE_WREN,
    SHORTEN_CHARS,
    TOKEN_TTL_S,
)

PLACEHOLDER: Final = "[redacted:{kind}]"
ROLE_MARKER: Final = re.compile(
    r"^([ \t]*)(system|assistant|user|developer|model|tool|human|ai)([ \t]*:)",
    re.IGNORECASE | re.MULTILINE,
)
PROMPT_TOKENS: Final = re.compile(r"\[/?INST\]|#{3,}", re.IGNORECASE)
FENCE_CHARS: Final = re.compile(r"`{3,}")

# call_redaction.RULES, ported in order: email, secret, token, number. [0-9] stands for \d so the
# patterns match the reference (JavaScript) exactly.
EMAIL: Final = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
SECRET: Final = re.compile(
    r"\b(password|passcode|passwd|pwd|pin|otp|code|token|secret|api[ _-]?key|cvv|cvc|ssn|account)\b"
    r"(\s*(?:(?:is|was)\b|:|=)\s*|\s+)"
    r"(?!\[redacted:)(\S*[^\s.,;:!?](?:[\s-]+(?=[A-Za-z0-9]*[0-9])[A-Za-z0-9]+)*)",
    re.IGNORECASE,
)
TOKEN: Final = re.compile(
    r"(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*[A-Za-z])(?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9_-]{12,}"
)
NUMBER: Final = re.compile(r"\+?[0-9](?:[\s().-]*[0-9]){3,}")
# Added for the chat context: a run of four or more spoken digits ("four two one one"), as the
# guest reads a number aloud. "oh" is left alone; it is also an everyday word.
SPOKEN_DIGIT: Final = r"(?:zero|one|two|three|four|five|six|seven|eight|nine)"
SPOKEN_RUN: Final = re.compile(rf"\b{SPOKEN_DIGIT}(?:[ -]+{SPOKEN_DIGIT}){{3,}}\b", re.IGNORECASE)

ROLE_LABELS: Final[dict[str, str]] = {ROLE_GUEST: "Guest", ROLE_WREN: "Wren"}
_STRIPPED_CATEGORIES: Final = ("Cc", "Cf", "Co")


def sanitise(text: str) -> str:
    s = unicodedata.normalize("NFKC", text)
    s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    s = "".join(
        ch for ch in s if ch == "\n" or unicodedata.category(ch) not in _STRIPPED_CATEGORIES
    )
    # Angle brackets become look-alikes: no "<|...|>" role token and no fence can survive.
    s = s.replace("<", "\u2039").replace(">", "\u203a")
    s = FENCE_CHARS.sub(lambda m: "'" * len(m.group(0)), s)
    s = ROLE_MARKER.sub(lambda m: f"{m.group(1)}[quoted] {m.group(2)}{m.group(3)}", s)
    s = PROMPT_TOKENS.sub(lambda m: "[quoted]" if m.group(0)[0] == "[" else "#", s)
    s = re.sub(r"[ ]{2,}", " ", s)
    s = "\n".join(line.strip() for line in s.split("\n"))
    s = re.sub(r"\n{2,}", "\n", s)
    return s.strip()


def redact(text: str) -> tuple[str, int]:
    """The ported ``call_redaction.redact`` plus spoken digits. Returns (text, replacements)."""
    total = 0

    def sub(pattern: re.Pattern[str], repl: Callable[[re.Match[str]], str], value: str) -> str:
        nonlocal total

        def counted(match: re.Match[str]) -> str:
            nonlocal total
            total += 1
            return repl(match)

        return pattern.sub(counted, value)

    s = sub(EMAIL, lambda m: PLACEHOLDER.format(kind="email"), text)
    s = sub(
        SECRET,
        lambda m: f"{m.group(1)}{m.group(2)}{PLACEHOLDER.format(kind='secret')}",
        s,
    )
    s = sub(TOKEN, lambda m: PLACEHOLDER.format(kind="token"), s)
    s = sub(NUMBER, lambda m: PLACEHOLDER.format(kind="number"), s)
    s = sub(SPOKEN_RUN, lambda m: PLACEHOLDER.format(kind="number"), s)
    return s, total


@dataclass
class _Line:
    """One turn of the block under construction: its rendered line, and whether it is still kept."""

    role: str
    text: str
    line: str
    kept: bool = True


def _render(role: str, text: str) -> str:
    return f"{ROLE_LABELS[role]}: {text.replace(chr(10), chr(10) + '  ')}"


def _shorten(text: str) -> str:
    flat = re.sub(r"\n+", " ", text)
    return f"Guest (earlier, shortened): {flat[:SHORTEN_CHARS]}\u2026"


def _block(body: str) -> str:
    return f"{CHAT_HEADER}\n{body}\n{CHAT_FOOTER}"


def build_context_block(history: Sequence[Mapping[str, str]]) -> str:
    """The fenced chat block for one guest call, or ``""`` when no turn has content.

    ``history`` items are ``{"role": "guest" | "wren", "text": str}`` and must already be validated
    (the endpoint checks the shape and the size limits). The block, fence lines included, is at most
    CONTEXT_CAP_BYTES bytes: the oldest Wren turns are omitted and the oldest
    guest turns are shortened
    first, then the oldest lines are dropped. The marker says how many were changed. No model is
    called, so the result is deterministic."""
    turns: list[dict[str, str]] = []
    for item in history:
        clean = sanitise(item["text"])
        if not clean:
            continue
        redacted, _count = redact(clean)
        turns.append({"role": item["role"], "text": redacted})
    if not turns:
        return ""

    lines = [_Line(t["role"], t["text"], _render(t["role"], t["text"])) for t in turns]
    shortened = 0
    omitted = 0

    def body() -> str:
        parts: list[str] = []
        if shortened + omitted > 0:
            parts.append(
                f"[Earlier chat shortened: {shortened} guest turns shortened, "
                f"{omitted} turns omitted]"
            )
        parts.extend(line.line for line in lines if line.kept)
        return "\n".join(parts)

    def size() -> int:
        return len(_block(body()).encode("utf-8"))

    # Phase 1: oldest first, omit Wren turns and shorten long guest turns until the block fits.
    for line in lines:
        if size() <= CONTEXT_CAP_BYTES:
            break
        if line.role != ROLE_GUEST:
            line.kept = False
            omitted += 1
        elif len(line.text) > SHORTEN_CHARS:
            line.line = _shorten(line.text)
            shortened += 1
    # Phase 2: still too large, drop the oldest remaining lines.
    for line in lines:
        if size() <= CONTEXT_CAP_BYTES:
            break
        if not line.kept:
            continue
        line.kept = False
        omitted += 1
        if line.line.startswith("Guest (earlier, shortened)"):
            shortened -= 1
    if not any(line.kept for line in lines) and shortened + omitted == 0:
        return ""
    return _block(body())


class _Item(NamedTuple):
    expires: float
    reservation_id: str
    room: str
    block: str


class ContextStore:
    """Server-held chat blocks, each under an opaque ``ctx-`` reference bound to one reservation and
    one room (tokens.md section 4). A block is handed out once and dropped after a TTL.

    A single in-process dict behind a lock: the worker and its listener share one process (the
    thread job executor, ``agent.select_job_executor``), so no other store is needed."""

    def __init__(
        self,
        *,
        ttl_s: float = TOKEN_TTL_S + CLAIM_GRACE_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl_s
        self._clock = clock
        self._items: dict[str, _Item] = {}
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return "ContextStore()"  # never the contents

    def _prune(self, now: float) -> None:
        for key in [k for k, item in self._items.items() if item.expires <= now]:
            del self._items[key]

    def put(self, reservation_id: str, room: str, block: str) -> str:
        """Store one block and return its new opaque reference."""
        reference = CONTEXT_REF_PREFIX + secrets.token_urlsafe(CONTEXT_REF_BYTES)
        with self._lock:
            now = self._clock()
            self._prune(now)
            self._items[reference] = _Item(now + self._ttl, reservation_id, room, block)
        return reference

    def bound(self, reference: str, reservation_id: str, room: str) -> bool:
        """True when the reference is live and bound to this reservation and this room."""
        with self._lock:
            self._prune(self._clock())
            item = self._items.get(reference)
        return item is not None and item.reservation_id == reservation_id and item.room == room

    def take(self, reference: str, reservation_id: str, room: str) -> str | None:
        """The block for a bound reference, removed: a second take returns ``None``. A reference
        bound to another reservation or room is left in place and yields ``None``."""
        with self._lock:
            self._prune(self._clock())
            item = self._items.get(reference)
            if item is None or item.reservation_id != reservation_id or item.room != room:
                return None
            del self._items[reference]
        return item.block
