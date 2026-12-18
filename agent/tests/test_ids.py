"""S1-3: the ULID generator behind acc-call-<ulid> room names (tokens.md section 1)."""

from __future__ import annotations

import re

import pytest

from receptionist.guest_contract import ROOM_PREFIX
from receptionist.ids import ULID_LEN, is_ulid, new_ulid

# The contract pattern for call keys and room names (call-token.response.schema.json).
CALL_KEY_RE = re.compile(r"^acc-call-[0-9a-hjkmnp-tv-z]{26}$")


def test_a_new_ulid_is_26_lower_case_crockford_characters() -> None:
    value = new_ulid()
    assert len(value) == ULID_LEN == 26
    assert is_ulid(value)
    assert value == value.lower()


def test_the_room_name_built_from_a_ulid_matches_the_call_key_pattern() -> None:
    room = ROOM_PREFIX + new_ulid()
    assert CALL_KEY_RE.fullmatch(room) is not None


def test_the_timestamp_is_the_first_ten_characters() -> None:
    assert new_ulid(now_ms=0, entropy=bytes(10)) == "0" * 26
    assert new_ulid(now_ms=(1 << 48) - 1, entropy=b"\xff" * 10) == "7" + "z" * 25


def test_entropy_fills_the_last_characters_in_base32() -> None:
    assert new_ulid(now_ms=0, entropy=bytes(9) + b"\x01") == "0" * 25 + "1"
    # 32 = 1 * 32 + 0: the last character is 0 and the one before it is 1.
    assert new_ulid(now_ms=0, entropy=bytes(9) + b"\x20") == "0" * 24 + "10"


def test_ulids_sort_by_creation_time() -> None:
    earlier = new_ulid(now_ms=1_000, entropy=b"\xff" * 10)
    later = new_ulid(now_ms=1_001, entropy=bytes(10))
    assert earlier < later


def test_random_suffixes_differ_between_calls() -> None:
    assert new_ulid(now_ms=5) != new_ulid(now_ms=5)


@pytest.mark.parametrize("stamp", [-1, 1 << 48])
def test_a_timestamp_outside_48_bits_is_refused(stamp: int) -> None:
    with pytest.raises(ValueError):
        new_ulid(now_ms=stamp, entropy=bytes(10))


@pytest.mark.parametrize("entropy", [b"", bytes(9), bytes(11)])
def test_entropy_must_be_exactly_ten_bytes(entropy: bytes) -> None:
    with pytest.raises(ValueError):
        new_ulid(now_ms=0, entropy=entropy)


@pytest.mark.parametrize(
    "text",
    [
        "0" * 26,
        "7" + "z" * 25,
        "0123456789abcdefghjkmnpqrstvwxyz"[:26],
    ],
)
def test_is_ulid_accepts_the_contract_alphabet(text: str) -> None:
    assert is_ulid(text)


@pytest.mark.parametrize(
    "text",
    [
        "A" * 26,  # upper case is not the contract form
        "i" * 26,  # Crockford excludes i, l, o, u
        "l" * 26,
        "o" * 26,
        "u" * 26,
        "a" * 25,
        "a" * 27,
        "",
        "acc-call-" + "a" * 26,
        "a" * 25 + "-",
    ],
)
def test_is_ulid_refuses_anything_else(text: str) -> None:
    assert not is_ulid(text)


@pytest.mark.parametrize("value", [None, 5, b"a" * 26, ["a" * 26]])
def test_is_ulid_refuses_non_strings(value: object) -> None:
    assert not is_ulid(value)
