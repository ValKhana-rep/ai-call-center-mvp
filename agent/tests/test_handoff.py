"""HANDOFF-01 (agent side): validate a staff member's grant, admit exactly that identity, complete
the handoff only when that human's audio is live, and clean the session up once.

Hermetic: the contract fake plays the server (``handoff.*`` with the server's gates and refusal
codes), a fake room plays LiveKit and a fake minter signs nothing. Nothing connects to LiveKit.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from typing import Any

import httpx2
import jwt
import pytest
from livekit import api
from livekit.agents import AgentSession, llm
from livekit.agents.llm import FunctionToolCall

from receptionist.agent import INSTRUCTIONS, Receptionist
from receptionist.config import ApiCredential
from receptionist.handoff import (
    HANDOVER_LINE,
    ROOM_EVENTS,
    ROOM_TOKEN_TTL,
    STATUS_INSTRUCTIONS,
    HandoffRuntime,
    LiveKitTokenMinter,
    audio_is_live,
    completion_key,
    finish_handover,
)
from receptionist.secrets import Secret
from tests.conftest import (
    BASE_URL,
    LIVEKIT_KEY,
    LIVEKIT_SECRET,
    MARKERS,
    ROOM_TOKEN_MARKER,
    TRUSTED_KEY,
    TRUSTED_SECRET,
)
from tests.contract_fake import FakeSite
from tests.fake_llm import FakeLLM, FakeLLMResponse
from tests.handoff_support import (
    AUDIO,
    COMPLETE,
    END,
    END_LOG,
    HOLD,
    LIST_PENDING,
    OTHER_STAFF,
    REQUEST_GRANT,
    ROOM_NAME,
    STAFF_USER,
    START_LOG,
    VALIDATE,
    FakeMinter,
    FakePublication,
    FakeRemote,
    FakeRoom,
    Harness,
    add_staff,
    handoff_call,
    live_mic,
    release_grant,
    request_grant,
    staff_headers,
    staff_post,
)
from tests.session_support import connect_log, finish, open_call

TRUSTED_AUTH = f"token {TRUSTED_KEY}:{TRUSTED_SECRET}"


def count(site: FakeSite, path: str) -> int:
    return [r.path for r in site.requests].count(path)


def ticket_status(site: FakeSite, ticket_id: str) -> str | None:
    (ticket,) = [t for t in site.tickets if t.ticket_id == ticket_id]
    return ticket.handoff_status


async def ready(harness: Harness, site: FakeSite) -> tuple[str, str]:
    """An escalated ticket in this call and a staff grant for it: (ticket ID, handoff token)."""
    ticket = await harness.escalate()
    return ticket, await request_grant(site, ticket)


async def done(harness: Harness) -> None:
    await asyncio.wait_for(harness.done.wait(), 3)


# --- the happy path ----------------------------------------------------------------------------


async def test_validated_staff_with_live_audio_completes_the_handoff_exactly_once(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket, token = await ready(h, site)
        grant = await h.handoff.present(token)
        assert grant is not None and grant.identity == STAFF_USER
        assert grant.name == "Sam Synthetic"
        assert grant.room_token.reveal().startswith(ROOM_TOKEN_MARKER)
        # One identity, this call's room, a short TTL; nothing completed by merely being admitted.
        assert h.minter.minted == [
            {
                "identity": STAFF_USER,
                "name": "Sam Synthetic",
                "room": ROOM_NAME,
                "ttl": ROOM_TOKEN_TTL,
            }
        ]
        await h.settle()
        assert count(site, COMPLETE) == 0 and ticket_status(site, ticket) == "requested"

        h.room.join(STAFF_USER, live_mic())
        await done(h)

        assert site.transfers == 1 and ticket_status(site, ticket) == "transferred"
        assert h.transfers == ["transferred"] and h.handoff.transferred
        (complete,) = [r for r in site.requests if r.path == COMPLETE]
        assert complete.params == {"handoff_token": token, "participant_identity": STAFF_USER}
        assert complete.headers["authorization"] == TRUSTED_AUTH  # trusted runtime only
        (grant_row,) = site.grants.values()
        assert complete.headers["idempotency-key"] == completion_key(grant_row.grant_id)
        assert grant_row.status == "consumed" and grant_row.participant == STAFF_USER
        assert count(site, START_LOG) == 1  # started at connect
        # The end-of-call path ran once, the call log end first, with the committed evidence.
        assert count(site, END_LOG) == 1 and count(site, END) == 1
        order = [r.path for r in site.requests if r.path in (END_LOG, END)]
        assert order == [END_LOG, END]
        (end_request,) = [r for r in site.requests if r.path == END_LOG]
        assert end_request.params["staff_user"] == STAFF_USER  # from the committed completion
        (log,) = site.call_logs.values()
        assert log.outcome == "escalated" and log.ticket_id == ticket
        assert "Handoff: transferred." in log.summary
        assert "Ended by: completed human handoff." in log.summary
        assert STAFF_USER not in log.summary and token not in log.summary
        # The room's own shutdown callback closes again: nothing is sent twice.
        await finish(h.call, disconnected=True)
        assert count(site, END_LOG) == 1 and count(site, END) == 1
        assert h.notes == []  # the model is told nothing: a fixed line is spoken instead


async def test_completion_waits_for_audio_that_starts_later_and_for_the_hold(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        participant = h.room.join(STAFF_USER)  # connected, nothing published yet
        await h.settle()
        assert count(site, COMPLETE) == 0
        participant.track_publications["mic"] = live_mic()
        h.room.touch("track_subscribed")
        await asyncio.sleep(HOLD / 5)
        assert count(site, COMPLETE) == 0  # held for HOLD seconds first
        await done(h)
        assert site.transfers == 1 and ticket_status(site, ticket) == "transferred"


# --- who is admitted: validation refusals ------------------------------------------------------


async def test_presentation_refusals_are_all_none_and_mint_nothing(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket, token = await ready(h, site)
        for bad in ("", " " + token, token + "\n", "x" * 257, "no\x00ul", "unknown-token"):
            assert await h.handoff.present(bad) is None
        # Malformed values never leave the runtime; only the unknown token reached the server.
        assert count(site, VALIDATE) == 1
        # Another session's grant is indistinguishable from an unknown one.
        async with handoff_call(
            site, credential, trusted_credential, ref="room-synthetic-0002"
        ) as other:
            assert await other.handoff.present(token) is None
        # Expired.
        site.now += timedelta(minutes=6)
        assert await h.handoff.present(token) is None
        site.now -= timedelta(minutes=6)
        # Staff no longer authorized (role lost since the grant was issued).
        site.staff_authorized.discard(STAFF_USER)
        assert await h.handoff.present(token) is None
        site.staff_authorized.add(STAFF_USER)
        # Superseded by a newer grant of the same staff member for the same ticket.
        newer = await request_grant(site, ticket)
        assert await h.handoff.present(token) is None
        assert h.minter.minted == []
        assert await h.handoff.present(newer) is not None
        assert len(h.minter.minted) == 1


async def test_a_consumed_grant_and_an_ended_session_are_refused(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, close_on_transfer=False) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        await done(h)
        # Consumed server-side: the same token is refused (a direct call, not the runtime's guard).
        consumed = await h.call.trusted.call("handoff.validate", {"handoff_token": token})
        assert consumed.status == "rejected" and consumed.code == "policy_refused"
        # The runtime refuses after the handoff and after the session ended, without the server.
        calls = count(site, VALIDATE)
        assert await h.handoff.present(token) is None
        assert count(site, VALIDATE) == calls
    async with handoff_call(site, credential, trusted_credential, ref="room-synthetic-0003") as e:
        _ticket, token = await ready(e, site)
        await finish(e.call)
        calls = count(site, VALIDATE)
        assert await e.handoff.present(token) is None
        assert count(site, VALIDATE) == calls and e.minter.minted == []


async def test_presentations_are_capped_per_call(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential, max_presentations=3) as h:
        _ticket, token = await ready(h, site)
        for guess in ("guess-1", "guess-2", "guess-3"):
            assert await h.handoff.present(guess) is None
        assert await h.handoff.present(token) is None  # a valid token past the cap
        assert count(site, VALIDATE) == 3 and h.minter.minted == []


# --- who completes: identity and live audio ----------------------------------------------------


async def test_other_identities_kinds_and_unvalidated_staff_never_complete(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket, token = await ready(h, site)
        # The right identity but no validated grant: joining is not enough.
        h.room.join(STAFF_USER, live_mic())
        await h.settle()
        assert count(site, COMPLETE) == 0
        h.room.leave(STAFF_USER)
        assert await h.handoff.present(token) is not None
        # A different identity with live audio, the right identity as another participant kind
        # and a near-miss identity: none completes.
        h.room.join(OTHER_STAFF, live_mic())
        h.room.join(STAFF_USER.upper(), live_mic())
        await h.settle()
        h.room.leave(OTHER_STAFF)
        h.room.leave(STAFF_USER.upper())
        h.room.join(STAFF_USER, live_mic(), kind=4)  # PARTICIPANT_KIND_AGENT
        await h.settle()
        assert count(site, COMPLETE) == 0 and site.transfers == 0
        assert ticket_status(site, ticket) == "requested" and h.transfers == []


async def test_a_newer_presentation_replaces_the_older_admission(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket = await h.escalate()
        first = await request_grant(site, ticket, STAFF_USER)
        assert await h.handoff.present(first) is not None
        release_grant(site, first)  # the server refuses a second person while it is pending
        second = await request_grant(site, ticket, OTHER_STAFF)
        assert await h.handoff.present(second) is not None
        h.room.join(STAFF_USER, live_mic())  # the replaced admission
        await h.settle()
        assert count(site, COMPLETE) == 0
        h.room.join(OTHER_STAFF, live_mic())
        await done(h)
        (complete,) = [r for r in site.requests if r.path == COMPLETE]
        assert complete.params["participant_identity"] == OTHER_STAFF
        assert site.transfers == 1


@pytest.mark.parametrize(
    "publication",
    [
        None,  # connected, publishes nothing
        FakePublication(kind=2),  # a video track
        FakePublication(source=1),  # audio, but not the microphone source
        FakePublication(subscribed=False),  # published, the worker is not subscribed
        FakePublication(track=None),  # subscribed flag without a track object
        FakePublication(muted=True),  # published but muted
    ],
    ids=["nothing", "video", "not-microphone", "not-subscribed", "no-track", "muted"],
)
async def test_a_human_who_does_not_publish_live_audio_never_completes(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    publication: FakePublication | None,
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        tracks = [] if publication is None else [publication]
        h.room.join(STAFF_USER, *tracks)
        await h.settle()
        assert count(site, COMPLETE) == 0 and site.transfers == 0
        assert ticket_status(site, ticket) == "requested" and h.transfers == []
        assert h.notes == [] and h.removed == []  # still waiting; nothing claimed or removed


async def test_leaving_or_muting_during_the_hold_cancels_the_completion(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        mic = live_mic()
        h.room.join(STAFF_USER, mic)
        await asyncio.sleep(HOLD / 3)
        mic.muted = True
        h.room.touch("track_muted")
        await h.settle()
        assert count(site, COMPLETE) == 0
        mic.muted = False
        h.room.touch("track_unmuted")
        await asyncio.sleep(HOLD / 3)
        h.room.leave(STAFF_USER)
        await h.settle()
        assert count(site, COMPLETE) == 0 and site.transfers == 0


async def test_a_handoff_to_a_room_without_the_caller_is_never_completed(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    caller_in_room = [False]
    async with handoff_call(
        site, credential, trusted_credential, caller_present=lambda: caller_in_room[0]
    ) as h:
        ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        h.room.join(STAFF_USER, live_mic())
        await h.settle()
        assert count(site, COMPLETE) == 0 and ticket_status(site, ticket) == "requested"
        caller_in_room[0] = True  # the caller (re)joins: now the handoff may complete
        h.room.touch("participant_connected")
        await done(h)
        assert site.transfers == 1 and ticket_status(site, ticket) == "transferred"


def test_audio_is_live_requires_every_condition() -> None:
    def human(*tracks: FakePublication, identity: str = STAFF_USER, kind: int = 0) -> FakeRemote:
        return FakeRemote(identity, kind, {str(i): t for i, t in enumerate(tracks)})

    assert audio_is_live(human(live_mic()), STAFF_USER)
    assert audio_is_live(human(FakePublication(source=1), live_mic()), STAFF_USER)
    assert not audio_is_live(human(live_mic()), OTHER_STAFF)
    assert not audio_is_live(human(live_mic(), kind=4), STAFF_USER)
    assert not audio_is_live(human(), STAFF_USER)
    assert not audio_is_live(human(FakePublication(kind=AUDIO + 1)), STAFF_USER)


async def test_the_room_watcher_registers_and_removes_exactly_its_events(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        assert sorted(h.room.handlers) == sorted(ROOM_EVENTS)
        assert all(len(handlers) == 1 for handlers in h.room.handlers.values())
        h.handoff.detach()
        assert all(not handlers for handlers in h.room.handlers.values())


# --- complete refused: the AI keeps the call, nothing is claimed --------------------------------


async def test_a_refused_completion_removes_the_human_and_claims_nothing(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        site.staff_authorized.discard(STAFF_USER)  # authorization lost after the validation
        h.room.join(STAFF_USER, live_mic())
        await h.settle()
        assert count(site, COMPLETE) == 1
        assert site.transfers == 0 and ticket_status(site, ticket) == "requested"
        assert h.transfers == [] and not h.handoff.transferred
        assert h.removed == [STAFF_USER]  # the unauthorized human does not stay in the room
        assert h.notes == [STATUS_INSTRUCTIONS["refused"]]
        assert "joined" not in h.notes[0] and STAFF_USER not in h.notes[0]
        # The AI keeps handling the call: the session is still active, nothing was closed or
        # reported as a transfer, and the grant is not retried.
        assert h.call.runtime.state == "active"
        assert not h.call.runtime.evidence.human_took_over
        assert count(site, END_LOG) == 0 and count(site, END) == 0
        await h.settle()
        assert count(site, COMPLETE) == 1
        # The normal end of the call, once, reports the real handoff status (not transferred).
        await finish(h.call)
        (log,) = site.call_logs.values()
        assert "Handoff: requested." in log.summary and "transferred" not in log.summary
        assert count(site, END_LOG) == 1 and count(site, END) == 1
        (end_request,) = [r for r in site.requests if r.path == END_LOG]
        assert "staff_user" not in end_request.params  # a refused completion names no receiver


async def test_the_participant_identity_is_checked_by_the_server(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket, token = await ready(h, site)
        outcome = await h.call.trusted.call(
            "handoff.complete",
            {"handoff_token": token, "participant_identity": OTHER_STAFF},
            idempotency_key="synthetic-mismatch-key",
        )
        assert outcome.status == "rejected" and outcome.code == "policy_refused"
        assert site.transfers == 0 and ticket_status(site, ticket) == "requested"


# --- retries with one idempotency key ----------------------------------------------------------


async def test_a_lost_response_is_retried_with_the_same_key_and_commits_once(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        site.fail_after.append(httpx2.ReadTimeout("synthetic: response lost"))
        h.room.join(STAFF_USER, live_mic())
        await done(h)
        completes = [r for r in site.requests if r.path == COMPLETE]
        assert len(completes) == 2
        assert len({r.headers["idempotency-key"] for r in completes}) == 1
        assert site.transfers == 1 and ticket_status(site, ticket) == "transferred"
        assert h.transfers == ["transferred"]


async def test_an_unconfirmed_completion_is_never_claimed_and_a_later_retry_reuses_the_key(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket, token = await ready(h, site)
        assert await h.handoff.present(token) is not None
        # Every response is lost: the server commits on the first request and replays after.
        site.fail_after.extend(httpx2.ReadTimeout("synthetic: response lost") for _ in range(4))
        h.room.join(STAFF_USER, live_mic())
        await asyncio.sleep(HOLD / 2)
        h.handoff._hold = 0.5  # the next cycle's hold, so that the time between is visible
        await h.settle(0.2)
        assert h.transfers == [] and not h.handoff.transferred
        assert h.holds == [True] and h.notes == []  # P-359: still held, nothing told
        assert h.removed == []  # an uncertain answer is not a refusal: nobody is removed
        assert site.transfers == 1  # the server did commit
        assert not h.call.runtime.evidence.human_took_over  # but the runtime never saw it
        # The next cycle retries with the SAME key and receives the stored result.
        await done(h)
        completes = [r for r in site.requests if r.path == COMPLETE]
        assert len({r.headers["idempotency-key"] for r in completes}) == 1
        assert site.transfers == 1 and ticket_status(site, ticket) == "transferred"
        assert h.transfers == ["transferred"]
        (end_request,) = [r for r in site.requests if r.path == END_LOG]
        assert end_request.params["staff_user"] == STAFF_USER  # the retry committed: the receiver


def test_the_completion_key_is_stable_printable_and_within_the_header_limit() -> None:
    key = completion_key("AIHG-0001")
    assert key == completion_key("AIHG-0001") and key != completion_key("AIHG-0002")
    assert key.isascii() and key.isprintable() and 1 <= len(key) <= 128
    assert len(completion_key("G" * 140)) <= 128


# --- credentials: who may call what ------------------------------------------------------------


async def test_the_receptionist_credential_can_call_none_of_the_handoff_methods(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket, token = await ready(h, site)
        calls: tuple[tuple[str, dict[str, Any]], ...] = (
            ("handoff.list_pending", {}),
            ("handoff.validate", {"handoff_token": token}),
            ("handoff.complete", {"handoff_token": token, "participant_identity": STAFF_USER}),
        )
        for method, params in calls:
            outcome = await h.call.client.call(method, params)
            assert outcome.status == "rejected" and outcome.code == "forbidden", method
        assert site.transfers == 0 and ticket_status(site, ticket) == "requested"
        # Staff cannot use the runtime's methods; the runtime cannot issue grants; the
        # receptionist's own credential cannot issue one either.
        for path, body in (
            (VALIDATE, {"handoff_token": token}),
            (COMPLETE, {"handoff_token": token, "participant_identity": STAFF_USER}),
        ):
            reply = await staff_post(site, STAFF_USER, path, body)
            assert reply["code"] == "forbidden", path
        async with httpx2.AsyncClient(transport=site.transport(), base_url=BASE_URL) as http:
            listing = await http.get(LIST_PENDING, headers=staff_headers(STAFF_USER))
            assert listing.json()["message"]["code"] == "forbidden"
            for auth in (TRUSTED_AUTH, "token MARKER-receptionist-key:MARKER-receptionist-secret"):
                response = await http.post(
                    REQUEST_GRANT, json={"ticket_id": ticket}, headers={"Authorization": auth}
                )
                assert response.json()["message"]["code"] == "forbidden"


async def test_a_non_agent_cannot_obtain_a_grant_and_the_runtime_lists_without_the_secret(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    async with handoff_call(site, credential, trusted_credential) as h:
        ticket = await h.escalate()
        site.staff_authorized.discard(OTHER_STAFF)
        denied = await staff_post(
            site,
            OTHER_STAFF,
            REQUEST_GRANT,
            {"ticket_id": ticket, "call_key": "acc-call-x", "n": 1},
        )
        assert denied["code"] == "forbidden"
        token = await request_grant(site, ticket)
        listed = await h.call.trusted.call("handoff.list_pending")
        assert listed.succeeded
        (item,) = listed.data["items"]
        assert set(item) == {"grant_id", "ticket_id", "staff_user", "display_name", "expires_at"}
        assert item["staff_user"] == STAFF_USER and token not in json.dumps(listed.data)


# --- nothing secret reaches the model, the logs or the call log ----------------------------------


def escalate_step(trigger: str) -> FakeLLMResponse:
    arguments = {"request_type": "warm_transfer", "summary": "The caller asks for a person."}
    call = FunctionToolCall(name="escalate", arguments=json.dumps(arguments), call_id="e1")
    return FakeLLMResponse(input=trigger, content="", ttft=0, duration=0, tool_calls=[call])


async def test_no_token_credential_or_identity_reaches_the_model_logs_or_call_log(
    site: FakeSite,
    credential: ApiCredential,
    trusted_credential: ApiCredential,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    add_staff(site, STAFF_USER, OTHER_STAFF)
    handles: list[Any] = []
    script = [
        escalate_step("I need to speak to a person."),
        # The FakeLLM answers only when the exact status text reaches it.
        FakeLLMResponse(
            input=STATUS_INSTRUCTIONS["refused"],
            content="Sorry, I could not connect a colleague just now.",
            ttft=0,
            duration=0,
        ),
    ]
    async with open_call(site, credential, trusted_credential, ref=ROOM_NAME) as call:
        await connect_log(call)
        agent = Receptionist(call.client, trusted=call.trusted, clock=lambda: site.now)
        async with AgentSession[None](llm=FakeLLM(fake_responses=script)) as session:

            def notify(instructions: str) -> None:
                handles.append(session.generate_reply(instructions=instructions))

            room, minter = FakeRoom(), FakeMinter()
            transfers: list[int] = []

            async def on_transferred() -> None:
                transfers.append(1)
                await finish(call)

            async def remove(_identity: str) -> None:
                return None

            handoff = HandoffRuntime(
                call.trusted,
                call.runtime,
                room_name=ROOM_NAME,
                minter=minter,
                on_transferred=on_transferred,
                remove_participant=remove,
                notify=notify,
                warm_transfer_tickets=lambda: agent.warm_transfer_tickets,
                hold_seconds=HOLD,
                retry_seconds=0.0,
                clock=lambda: site.now,
            )
            handoff.attach(room)
            await session.start(agent)
            await session.run(user_input="I need to speak to a person.")
            ticket = site.tickets[-1].ticket_id
            # First attempt: authorization is lost, the completion is refused and the model is
            # told fixed text only.
            refused_token = await request_grant(site, ticket)
            granted = await handoff.present(refused_token)
            assert granted is not None
            site.staff_authorized.discard(STAFF_USER)
            room.join(STAFF_USER, live_mic())
            await asyncio.sleep(HOLD * 6)
            for handle in handles:
                await handle
            assert not handoff.transferred
            # Second attempt succeeds: the call is logged and ended once.
            site.staff_authorized.add(STAFF_USER)
            room.leave(STAFF_USER)
            token = await request_grant(site, ticket)
            granted = await handoff.present(token)
            assert granted is not None
            room.join(STAFF_USER, live_mic())
            await asyncio.sleep(HOLD * 6)
            for handle in handles:
                await handle
            assert transfers == [1] and handoff.transferred
            history = session.history
            dumped = json.dumps(history.to_dict(), default=str)
            await handoff.aclose()
    calls = [item for item in history.items if isinstance(item, llm.FunctionCall)]
    outputs = [item.output for item in history.items if isinstance(item, llm.FunctionCallOutput)]
    assert [c.name for c in calls] == ["escalate"]
    assert site.transfers == 1
    (log,) = site.call_logs.values()
    logged = [json.dumps(r.params) for r in site.requests if r.path == END_LOG]
    texts = [
        dumped,
        *(c.arguments for c in calls),
        *outputs,
        *logged,
        log.summary,
        *(r.getMessage() + " " + json.dumps(r.__dict__, default=str) for r in caplog.records),
        repr(agent),
        repr(handoff),
        repr(granted),
        repr(minter),
    ]
    secrets = [
        refused_token,
        token,
        granted.room_token.reveal(),
        *(g.token for g in site.grants.values()),
        *MARKERS,
        *site.issued_tokens,
    ]
    for text in texts:
        for secret in secrets:
            assert secret not in text, secret
    # The model heard the fixed refusal status and nothing about who the staff member is.
    assert "Sorry, I could not connect a colleague just now." in dumped
    assert len(handles) == 1  # exactly one status reached the model: the refusal
    for text in (dumped, log.summary, *outputs):
        assert STAFF_USER not in text and "Sam Synthetic" not in text
    # Sanity: the secrets really travelled (to the fake only).
    assert any(r.params.get("handoff_token") == token for r in site.requests if r.path == COMPLETE)


def test_the_instructions_never_let_the_model_claim_a_handoff() -> None:
    text = " ".join(INSTRUCTIONS.split())
    assert "Never say that a colleague has joined" in text
    assert "announced by the system itself, never by you" in text
    assert "Never claim a phone transfer" in text
    assert "has joined" not in HANDOVER_LINE.replace("A colleague has joined the call.", "")
    assert HANDOVER_LINE == "A colleague has joined the call. I will step away now."
    for status in STATUS_INSTRUCTIONS.values():
        assert "has joined" not in status.replace("anyone has joined", "")


# --- cleanup: call log end then end_session, exactly once, on every termination path ----------


@pytest.mark.parametrize("path", ["normal", "disconnect", "handoff", "handoff-then-disconnect"])
async def test_call_log_end_then_end_session_run_exactly_once_on_every_path(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential, path: str
) -> None:
    async with handoff_call(
        site, credential, trusted_credential, close_on_transfer=path.startswith("handoff")
    ) as h:
        ticket, token = await ready(h, site)
        if path == "normal":
            await finish(h.call)
        elif path == "disconnect":
            await finish(h.call, disconnected=True)
        else:
            assert await h.handoff.present(token) is not None
            h.room.join(STAFF_USER, live_mic())
            await done(h)
            if path == "handoff-then-disconnect":
                await finish(h.call, disconnected=True)
        await finish(h.call)
        assert count(site, END_LOG) == 1 and count(site, END) == 1
        assert [r.path for r in site.requests if r.path in (END_LOG, END)] == [END_LOG, END]
        (log,) = site.call_logs.values()
        assert log.outcome == "escalated" and log.ticket_id == ticket
        assert ("transferred" in log.summary) == path.startswith("handoff")
        # The server-side session end revoked what was left: no grant stays usable.
        assert all(g.status != "pending" for g in site.grants.values())


async def test_a_server_expired_session_sends_nothing_and_refuses_the_handoff(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential
) -> None:
    """Timeout: the server's idle/absolute expiry covers a runtime that never calls back."""
    async with handoff_call(site, credential, trusted_credential) as h:
        _ticket, token = await ready(h, site)
        site.now += timedelta(minutes=61)
        assert await h.handoff.present(token) is None
        assert h.call.client.session.ended  # the server's expiry ended the runtime's context
        await finish(h.call, disconnected=True)
        assert count(site, END_LOG) == 0 and count(site, END) == 0 and site.transfers == 0


class FakeInput:
    def __init__(self, order: list[str]) -> None:
        self.order = order

    def set_audio_enabled(self, enabled: bool) -> None:
        self.order.append(f"input:{enabled}")


class FakeSpeech:
    def __init__(self, order: list[str]) -> None:
        self.order = order

    async def wait_for_playout(self) -> None:
        self.order.append("played")


class FakeAgentSession:
    def __init__(self, *, say_fails: bool = False) -> None:
        self.order: list[str] = []
        self.said: list[tuple[str, dict[str, Any]]] = []
        self.input = FakeInput(self.order)
        self._say_fails = say_fails

    def interrupt(self, *, force: bool = False) -> asyncio.Future[None]:
        self.order.append(f"interrupt:{force}")
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        future.set_result(None)
        return future

    def say(self, text: str, **options: Any) -> FakeSpeech:
        if self._say_fails:
            raise RuntimeError("synthetic: no TTS")
        self.order.append("say")
        self.said.append((text, options))
        return FakeSpeech(self.order)

    async def aclose(self) -> None:
        self.order.append("aclose")


@pytest.mark.parametrize("say_fails", [False, True])
async def test_finish_handover_silences_the_ai_then_ends_the_call_once_and_leaves(
    site: FakeSite, credential: ApiCredential, trusted_credential: ApiCredential, say_fails: bool
) -> None:
    async with handoff_call(site, credential, trusted_credential, close_on_transfer=False) as h:
        await ready(h, site)
        session = FakeAgentSession(say_fails=say_fails)
        left: list[int] = []

        def leave() -> None:
            session.order.append("leave")
            left.append(1)

        # The finalizer ends the call log before end_session; finish_handover only ends the session.
        await h.call.writer.end(disconnected=False)
        await finish_handover(session, h.call.runtime, leave=leave)
        # The AI stops listening first, then (when it can) says the one fixed line, then closes;
        # the session runtime ends the call and the worker leaves the room last.
        expected = ["input:False", "interrupt:True"]
        if not say_fails:
            expected += ["say", "played"]
        assert session.order == [*expected, "aclose", "leave"]
        if not say_fails:
            assert session.said == [
                (HANDOVER_LINE, {"allow_interruptions": False, "add_to_chat_ctx": False})
            ]
        assert left == [1] and h.call.runtime.state == "ended"
        assert count(site, END_LOG) == 1 and count(site, END) == 1
        await finish(h.call, disconnected=True)  # the room's shutdown callback
        assert count(site, END_LOG) == 1 and count(site, END) == 1


# --- the room token: library evidence ----------------------------------------------------------


def test_the_minted_room_token_is_one_identity_one_room_no_publish_and_short_lived() -> None:
    minter = LiveKitTokenMinter(Secret(LIVEKIT_KEY), Secret(LIVEKIT_SECRET))
    token = minter.mint(
        identity=STAFF_USER, name="Sam Synthetic", room=ROOM_NAME, ttl=ROOM_TOKEN_TTL
    )
    claims = api.TokenVerifier(LIVEKIT_KEY, LIVEKIT_SECRET).verify(token.reveal())
    assert claims.identity == STAFF_USER and claims.name == "Sam Synthetic"
    video = claims.video
    assert video is not None and video.room_join is True and video.room == ROOM_NAME
    # S1-3 (Sol finding 1): no publish until the worker grants the microphone (tokens.md 3)
    assert video.can_publish is False and video.can_subscribe is True
    assert video.can_publish_data is False  # no RPC to the caller channel
    assert video.can_publish_sources == []
    assert not (video.room_admin or video.room_create or video.room_list or video.room_record)
    assert not video.hidden and not video.agent and not video.can_update_own_metadata
    assert not claims.sip and not claims.agent_endpoint and not claims.room_config
    raw = jwt.decode(token.reveal(), options={"verify_signature": False})
    assert raw["exp"] - raw["nbf"] == int(ROOM_TOKEN_TTL.total_seconds()) == 300
    assert raw["iss"] == LIVEKIT_KEY and raw["sub"] == STAFF_USER
    with pytest.raises(Exception, match=r"(?i)signature"):
        api.TokenVerifier(LIVEKIT_KEY, "another-secret-value-for-the-test").verify(token.reveal())
    # Nothing prints the credentials or the token.
    assert LIVEKIT_SECRET not in repr(minter) and token.reveal() not in repr(token) + str(token)
    assert LIVEKIT_SECRET not in token.reveal()
