"""G: the "already removed" mark of a failed grant is reset however its step ends, so a later
removal of the same person is never skipped."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tests.test_supervisor import STAFF, FakePorts, _supervisor, _transferred


@pytest.mark.parametrize("error", [OSError, asyncio.CancelledError])
async def test_a_step_that_raises_leaves_no_removal_to_be_skipped(
    monkeypatch: pytest.MonkeyPatch, error: type[BaseException]
) -> None:
    ports = FakePorts()
    sup = _supervisor(ports)
    await _transferred(sup, ports)

    async def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise error("synthetic")

    monkeypatch.setattr(sup, "_dispatch", broken)
    with pytest.raises(error):
        await sup._drop_ungranted_staff()
    assert sup._answered_out is None
    assert (STAFF, ports.now) in ports.removed
    monkeypatch.undo()
    ports.removed.clear()
    await sup._run_guarded("lk.remove_participant:staff")
    assert [identity for identity, _ in ports.removed] == [STAFF]
    await sup.aclose()
