"""A call log that records nothing, for the test rigs that do not exercise the call log (the
call-log effects are tested in test_call_log and test_call_log_end_time)."""

from __future__ import annotations


class NoCallLog:
    def start(self) -> None:
        return None

    async def end(self, *, disconnected: bool) -> None:
        del disconnected
        return None

    async def end_at_shutdown(self, *, disconnected: bool) -> None:
        del disconnected
        return None
