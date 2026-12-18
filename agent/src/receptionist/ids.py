"""ULID identifiers for guest calls (S1-3, contract tokens.md section 1 and call-logs.md section 2).

A ULID is 128 bits: a 48-bit millisecond timestamp, then 80 random bits, written as 26 characters
of Crockford base32. The contract spells it in lower case, so the room name ``acc-call-<ulid>``
matches ``^acc-call-[0-9a-hjkmnp-tv-z]{26}$`` (call-token.response.schema.json). Randomness comes
from ``secrets``; the timestamp is the wall clock, so ids sort by creation time.
"""

from __future__ import annotations

import re
import secrets
import time
from typing import Final

ULID_LEN: Final = 26
_ALPHABET: Final = "0123456789abcdefghjkmnpqrstvwxyz"  # Crockford, lower case: no i, l, o, u
_TIME_BITS: Final = 48
_RANDOM_BYTES: Final = 10  # 80 bits
_ULID_RE: Final = re.compile(r"[0-9a-hjkmnp-tv-z]{26}")


def new_ulid(now_ms: int | None = None, entropy: bytes | None = None) -> str:
    """A new ULID as 26 lower-case characters.

    ``now_ms`` and ``entropy`` are for tests only; production passes neither. ``entropy`` must be
    exactly 10 bytes when given.
    """
    stamp = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    if not 0 <= stamp < (1 << _TIME_BITS):
        raise ValueError("ULID timestamp out of range")
    rand = secrets.token_bytes(_RANDOM_BYTES) if entropy is None else entropy
    if len(rand) != _RANDOM_BYTES:
        raise ValueError("ULID entropy must be 10 bytes")
    value = (stamp << (8 * _RANDOM_BYTES)) | int.from_bytes(rand, "big")
    chars: list[str] = []
    for _ in range(ULID_LEN):
        chars.append(_ALPHABET[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def is_ulid(text: object) -> bool:
    """True when ``text`` is a string of exactly the 26 lower-case ULID characters."""
    return isinstance(text, str) and _ULID_RE.fullmatch(text) is not None
