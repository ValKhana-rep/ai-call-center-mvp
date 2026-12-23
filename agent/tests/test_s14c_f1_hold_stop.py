"""S1-4c F1 (review round 2, P8): a conversation hold's release that runs after a stop has begun
does not switch the input (or the output) on again."""

from __future__ import annotations

from receptionist.handoff import ConversationHold


class _Switch:
    def __init__(self) -> None:
        self.calls: list[bool] = []

    def set_audio_enabled(self, enabled: bool) -> None:
        self.calls.append(enabled)


class _Session:
    def __init__(self) -> None:
        self.input = _Switch()
        self.output = _Switch()

    async def interrupt(self, *, force: bool = False) -> None:
        del force  # nothing is spoken in these tests


async def test_a_release_queued_before_a_stop_does_not_switch_the_input_on_after_it() -> None:
    session = _Session()
    stopping = {"on": False}
    hold = ConversationHold(session, stopped=lambda: stopping["on"])
    hold.hold()
    stopping["on"] = True  # the stop begins while the release is still queued
    hold.release()  # the queued release runs after the stop
    assert session.input.calls == [False]  # only the hold's own switch-off
    assert session.output.calls == [False]
    assert hold.held is False


async def test_a_release_without_a_stop_gives_the_conversation_back() -> None:
    session = _Session()
    hold = ConversationHold(session, stopped=lambda: False)
    hold.hold()
    hold.release()
    assert session.input.calls == [False, True]
    assert session.output.calls == [False, True]
    assert hold.held is False
