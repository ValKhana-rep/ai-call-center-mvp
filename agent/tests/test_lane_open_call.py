"""S1-4c PR C review P10: the real-Frappe lane's ``_open_call`` (lane/test_ah04_lane.py) still ends
the runtime when the call log end is not confirmed. The lane takes its transport as a parameter,
so this runs over the fake site in the normal suite."""

from __future__ import annotations

import pytest
from lane.test_ah04_lane import _open_call

from receptionist.call_log import CallLogNotConfirmed, CallLogWriter
from receptionist.config import ApiCredential
from tests.conftest import BASE_URL
from tests.contract_fake import FakeSite
from tests.session_support import END


async def test_open_call_still_ends_the_session_when_the_call_log_end_is_not_confirmed(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unconfirmed(self: CallLogWriter, *, disconnected: bool) -> None:
        del self, disconnected
        raise CallLogNotConfirmed()

    monkeypatch.setattr(CallLogWriter, "end", unconfirmed)
    async with _open_call(
        BASE_URL, credential, trusted_credential, site.transport(), "room-synthetic-0001"
    ) as call:
        assert await call.runtime.start()
    assert call.runtime.state == "ended"
    assert [r.path for r in site.requests].count(END) == 1
