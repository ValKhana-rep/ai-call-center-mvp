"""The call-binding seam: fail-closed admission and the call-key pattern (I6)."""

from __future__ import annotations

import logging

import pytest

from receptionist.call_binding import (
    CallBinder,
    CallBinding,
    UnboundBinder,
    admit_call,
    is_call_key,
)
from receptionist.usage import UsageAggregate

VALID_KEY = "acc-call-01arz3ndektsv4rrffq69g5fav"


def _binding(call_key: str) -> CallBinding:
    return CallBinding(
        reservation_id="res-1", call_key=call_key, guest_identity="guest-x", limit_s=600.0
    )


def test_a_key_in_the_schema_shape_is_accepted() -> None:
    assert is_call_key(VALID_KEY)


@pytest.mark.parametrize(
    "key",
    [
        "acc-call-01ARZ3NDEKTSV4RRFFQ69G5FAV",  # upper case is outside the alphabet
        "acc-call-01arz3ndektsv4rrffq69g5fa",  # 25 characters
        "acc-call-01arz3ndektsv4rrffq69g5fav0",  # 27 characters
        "acc-call-i1arz3ndektsv4rrffq69g5fav",  # i is excluded from the alphabet
        VALID_KEY + "\n",  # a trailing newline must not pass
        "acc-guest-0123456789abcdef0123456789abcdef",  # the S1-3 room name form
        "",
    ],
)
def test_keys_outside_the_schema_shape_are_refused(key: str) -> None:
    assert not is_call_key(key)


def test_a_non_string_key_is_refused() -> None:
    assert not is_call_key(None)
    assert not is_call_key(42)


def test_an_unbound_call_is_refused(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="receptionist.call_binding")
    assert admit_call(VALID_KEY, None) is None
    assert "call.refused reason=unbound" in caplog.text


def test_a_bad_key_is_refused_and_the_key_is_not_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="receptionist.call_binding")
    assert admit_call("acc-call-BAD", _binding("acc-call-BAD")) is None
    assert "call.refused reason=bad_call_key" in caplog.text
    assert "acc-call-BAD" not in caplog.text


def test_a_key_that_is_not_the_room_name_is_refused() -> None:
    other = "acc-call-0123456789abcdefghjkmnpqrs"
    assert is_call_key(other)
    assert admit_call(VALID_KEY, _binding(other)) is None


def test_a_valid_binding_for_its_room_is_admitted() -> None:
    binding = _binding(VALID_KEY)
    assert admit_call(VALID_KEY, binding) is binding


async def test_the_unbound_binder_admits_nothing_and_settles_nothing() -> None:
    binder: CallBinder = UnboundBinder()
    assert await binder.bind(VALID_KEY, "{}") is None
    await binder.settle("res-1", UsageAggregate(fields={}, model_sessions=0))


class FakeBinder:
    def __init__(self, binding: CallBinding) -> None:
        self._binding = binding

    async def bind(self, room_name: str, job_metadata: str) -> CallBinding | None:
        return self._binding if room_name == VALID_KEY else None

    async def settle(self, reservation_id: str, aggregate: UsageAggregate) -> None:
        return None

    async def connected(self, reservation_id: str) -> None:
        return None


async def test_a_fake_binder_admits_the_room_it_is_bound_to() -> None:
    binding = _binding(VALID_KEY)
    binder: CallBinder = FakeBinder(binding)
    bound = await binder.bind(VALID_KEY, "{}")
    assert admit_call(VALID_KEY, bound) == binding
    assert await binder.bind("acc-call-0123456789abcdefghjkmnpqrs", "{}") is None
