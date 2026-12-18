"""The handoff runtime's admission hooks (S1-4b): the supervisor's A01 gate before a room token is
minted, the completion floor check, the reopen after a return to the AI and the grant withdrawal.
Fakes only: the trusted client, the runtime, the minter and the room removal."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from receptionist.handoff import VALIDATE_METHOD, HandoffRuntime, RoomGrant, WarmTickets
from receptionist.secrets import Secret

NOW = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
ROOM = "acc-call-" + "0" * 26


class _Trusted:
    def __init__(self) -> None:
        self.methods: list[str] = []

    async def call(self, method: str, params: Any, idempotency_key: str | None = None) -> Any:
        self.methods.append(method)
        if method == VALIDATE_METHOD:
            data = {
                "grant_id": "grant-1",
                "ticket_id": "ticket-1",
                "staff_user": "staff-1",
                "expires_at": "2026-12-18T11:00:00+00:00",
                "display_name": "Staff One",
            }
            return SimpleNamespace(status="ok", succeeded=True, data=data)
        return SimpleNamespace(status="ok", succeeded=True, data={})


class _Runtime:
    state = "active"
    evidence = SimpleNamespace(diverged=lambda: None, unconfirmed=lambda: None)


class _Minter:
    def __init__(self) -> None:
        self.minted: list[str] = []

    def mint(self, *, identity: str, name: str, room: str, ttl: Any) -> Secret:
        self.minted.append(identity)
        return Secret("room-token")


def _runtime(
    *,
    admit: Any = None,
    may_complete: Any = lambda: True,
    removed: list[str] | None = None,
) -> tuple[HandoffRuntime, _Trusted, _Minter]:
    trusted, minter = _Trusted(), _Minter()

    async def remove(identity: str) -> None:
        if removed is not None:
            removed.append(identity)

    warm = WarmTickets()
    warm.add("ticket-1")
    handoff = HandoffRuntime(
        trusted,  # type: ignore[arg-type]
        _Runtime(),  # type: ignore[arg-type]
        room_name=ROOM,
        minter=minter,
        on_transferred=_nothing,
        remove_participant=remove,
        warm_transfer_tickets=lambda: warm,
        admit=admit,
        may_complete=may_complete,
        clock=lambda: NOW,
    )
    return handoff, trusted, minter


async def _nothing() -> None:
    return None


async def _admit_yes(identity: str) -> bool:
    return True


async def _admit_no(identity: str) -> bool:
    return False


async def test_a_refused_admission_mints_nothing_and_returns_none() -> None:
    handoff, _trusted, minter = _runtime(admit=_admit_no)
    assert await handoff.present("token-1") is None
    assert minter.minted == []


async def test_an_admitted_person_gets_one_room_token() -> None:
    seen: list[str] = []

    async def admit(identity: str) -> bool:
        seen.append(identity)
        return True

    handoff, _trusted, minter = _runtime(admit=admit)
    grant = await handoff.present("token-1")
    assert isinstance(grant, RoomGrant)
    assert seen == ["staff-1"]
    assert minter.minted == ["staff-1"]


async def test_the_completion_waits_for_the_floor_to_be_the_staff_members() -> None:
    handoff, trusted, _minter = _runtime(admit=_admit_yes, may_complete=lambda: False)
    await handoff.present("token-1")
    admission = handoff._admission
    assert admission is not None
    await handoff._complete(admission)
    assert "handoff.complete" not in trusted.methods


async def test_reopen_accepts_the_next_escalation_after_a_committed_transfer() -> None:
    handoff, _trusted, _minter = _runtime(admit=_admit_yes)
    handoff.transferred = True
    handoff.reopen()
    assert handoff.transferred is False
    assert handoff._admission is None


async def test_reopen_is_a_no_op_when_not_transferred() -> None:
    handoff, _trusted, _minter = _runtime(admit=_admit_yes)
    generation = handoff._generation
    handoff.reopen()
    assert handoff._generation == generation


async def test_withdraw_pending_removes_the_admitted_person() -> None:
    removed: list[str] = []
    handoff, _trusted, _minter = _runtime(admit=_admit_yes, removed=removed)
    await handoff.present("token-1")
    await handoff.withdraw_pending()
    assert removed == ["staff-1"]
    assert handoff._admission is None


async def test_a_generation_change_during_admit_returns_none_and_mints_nothing() -> None:
    holder: list[HandoffRuntime] = []

    async def admit(identity: str) -> bool:
        # The call returns to the AI while the supervisor answers: the admission is stale.
        holder[0].transferred = True
        holder[0].reopen()
        return True

    handoff, _trusted, minter = _runtime(admit=admit)
    holder.append(handoff)
    assert await handoff.present("token-1") is None
    assert minter.minted == []


async def test_after_a_reopen_the_warm_ticket_is_admitted_again() -> None:
    handoff, _trusted, minter = _runtime(admit=_admit_yes)
    assert isinstance(await handoff.present("token-1"), RoomGrant)
    handoff.transferred = True
    handoff.reopen()
    assert isinstance(await handoff.present("token-1"), RoomGrant)
    assert minter.minted == ["staff-1", "staff-1"]
