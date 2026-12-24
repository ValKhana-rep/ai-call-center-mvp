"""S1-4c PR C review B1: an unconfirmed handoff completion is flagged in the stored call summary
before the summary is frozen, on the shutdown path (the real CallShutdown) and on the normal
finalization path (the call log end). A failure of the flag never stops the log or end_session."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from receptionist.call_wiring import CallShutdown
from receptionist.config import ApiCredential
from receptionist.keepalive import SilenceKeepalive
from receptionist.session_runtime import HANDOFF_UNCONFIRMED_TEXT
from tests.contract_fake import FakeSite
from tests.handoff_support import END, END_LOG, Harness, handoff_call
from tests.test_handoff import done
from tests.test_review_round2 import paused_completion


class Idle:
    """A stand-in for a shutdown step this test does not exercise."""

    async def aclose(self) -> None:
        return None

    async def flush(self, *, once: bool = False) -> None:
        return None

    async def store_at_shutdown(self, **_: Any) -> None:
        return None

    async def settle(self, *args: Any) -> None:
        return None

    def emit(self) -> None:
        return None


def real_shutdown(
    h: Harness, *, disconnected: bool = False, transcript: Any = None
) -> CallShutdown:
    """agent.py's CallShutdown with the real call log, handoff and runtime. Only the steps these
    tests do not exercise (supervisor, usage, transcript, lifecycle, clients) are stubs."""
    idle = Idle()
    return CallShutdown(
        supervisor=SimpleNamespace(
            aclose=idle.aclose,
            machine=SimpleNamespace(
                ctx=SimpleNamespace(end_reason="guest_hangup" if disconnected else None)
            ),
        ),
        usage_ledger=idle,
        binder=None,
        binding=SimpleNamespace(reservation_id="res"),  # type: ignore[arg-type]
        lifecycle=idle,  # type: ignore[arg-type]
        runtime=h.call.runtime,
        trusted=idle,
        frappe=idle,
        handoff=lambda: h.handoff,
        endpoint=lambda: None,
        silence=SilenceKeepalive(),
        transcript=transcript if transcript is not None else idle,
        call_log=h.call.writer,
    )


def logged_summary(site: FakeSite) -> str:
    (params,) = [r.params for r in site.requests if r.path == END_LOG]
    return str(params["summary"])


async def test_the_real_shutdown_flags_a_completion_in_flight_before_the_summary(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        await paused_completion(h, site)  # the completion is sent and not yet answered
        await real_shutdown(h)()
        assert HANDOFF_UNCONFIRMED_TEXT in logged_summary(site)
        assert count_paths(site, END) == 1  # end_session ran too


async def test_the_normal_call_log_end_flags_a_completion_in_flight(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        await paused_completion(h, site)
        await h.call.writer.end(disconnected=False)  # what the frappe.call_log_end effect runs
        assert HANDOFF_UNCONFIRMED_TEXT in logged_summary(site)


async def test_the_flag_is_idempotent(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        await paused_completion(h, site)
        h.handoff.finalize_evidence()
        h.handoff.finalize_evidence()
        await h.call.writer.end(disconnected=False)
        assert logged_summary(site).count(HANDOFF_UNCONFIRMED_TEXT) == 1


async def test_a_failing_flag_neither_stops_the_log_nor_end_session(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        await paused_completion(h, site)

        def broken() -> None:
            raise RuntimeError("synthetic: evidence flag failed")

        h.handoff.finalize_evidence = broken  # type: ignore[method-assign]
        await real_shutdown(h)()
        del h.handoff.finalize_evidence  # the teardown's own aclose must not raise into the test
        assert count_paths(site, END_LOG) == 1 and count_paths(site, END) == 1


def count_paths(site: FakeSite, path: str) -> int:
    return [r.path for r in site.requests].count(path)


async def test_a_completion_that_commits_during_the_transcript_write_is_not_flagged(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    # S1-4c PR C review R2-2: the flag is set right before the summary is frozen, so a completion
    # that commits while the shutdown is still writing the transcript is reported as transferred.
    async with handoff_call(site, credential, trusted_credential, close_on_transfer=False) as h:
        gated, _pub = await paused_completion(h, site)

        class SlowTranscript:
            async def store_at_shutdown(self, **_: Any) -> None:
                gated.gate.set()  # the reply arrives during the transcript write
                await done(h)  # the completion commits: the handoff is transferred

        await real_shutdown(h, transcript=SlowTranscript())()
        assert h.handoff.transferred
    summary = logged_summary(site)
    assert "Handoff: transferred." in summary
    assert HANDOFF_UNCONFIRMED_TEXT not in summary


async def test_a_completion_still_uncertain_at_the_freeze_is_flagged(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, close_on_transfer=False) as h:
        await paused_completion(h, site)

        class SlowTranscript:
            async def store_at_shutdown(self, **_: Any) -> None:
                await asyncio.sleep(0)  # the completion is still in flight at the freeze

        await real_shutdown(h, transcript=SlowTranscript())()
    assert HANDOFF_UNCONFIRMED_TEXT in logged_summary(site)
