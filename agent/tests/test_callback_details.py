"""S1-4c G2 stage 1: the caller's name and callback number, the shape rules and the collection.

Pure: no LiveKit, no Frappe, no clock. The shape vectors are shared with the server test
(docs/receptionist/contracts/callback-details.vectors.json). The lines are pinned word for word
(PR-G2-LINES.md, accepted 2026-12-23).
"""

from __future__ import annotations

import dataclasses
import json
import pickle
import random
from pathlib import Path
from typing import Any

import pytest

from receptionist import callback_details as cd
from receptionist.secrets import Secret

VECTORS = (
    Path(__file__).resolve().parents[2]
    / "docs/receptionist/contracts/callback-details.vectors.json"
)
NAME = "Grace Hopper"
NUMBER = "+44 7700 900123"
NUMBER_STORED = "+447700900123"


def vectors() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(VECTORS.read_text(encoding="utf-8"))
    return data


def _state(c: cd.CallbackCollection) -> cd.State:
    return c.state


# -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("case", vectors()["name"], ids=lambda c: repr(c["input"])[:40])
def test_name_shape_matches_the_shared_vectors(case: dict[str, Any]) -> None:
    value = cd.check_name(case["input"])
    assert (value is not None) is case["ok"]
    if case["ok"]:
        assert value == case["value"]


@pytest.mark.parametrize("case", vectors()["number"], ids=lambda c: repr(c["input"])[:40])
def test_number_shape_matches_the_shared_vectors(case: dict[str, Any]) -> None:
    value = cd.check_number(case["input"])
    assert (value is not None) is case["ok"]
    if case["ok"]:
        assert value == case["value"]


def test_shape_checks_take_only_text() -> None:
    assert cd.check_name(None) is None
    assert cd.check_number(12345678) is None


# -------------------------------------------------------------------------------------------------


def test_the_lines_are_pinned_word_for_word() -> None:
    assert cd.LINE_1 == (
        "Your callback request is with the front desk team. If you like, I can note a name and a "
        "phone number for them. I can't check these, and they are only used to call you back. What "
        "name should I note?"
    )
    assert cd.LINE_1B == (
        "Nobody from the front desk can join right now. If you like, I can note a name and a phone "
        "number so that they can call you. What name should I note?"
    )
    assert cd.LINE_2 == "Thank you. And the phone number, please?"
    assert cd.LINE_3 == (
        "I have {name}, and the number {digits}. Is that right? I can't change it once it's noted."
    )
    assert cd.LINE_4 == "Of course. What should it be?"
    assert cd.LINE_5 == "Thank you, that is noted. The front desk team will call you back."
    assert cd.LINE_6 == (
        "That's fine. Your request is with the team. Is there anything else I can help with?"
    )
    assert cd.LINE_7 == (
        "I'm sorry, I couldn't note that clearly. Your request is still with the team. Is there "
        "anything else I can help with?"
    )
    assert cd.LINE_8A == (
        "I'm sorry, I couldn't save the name and number. Your request is still with the team, but "
        "I can't promise a call back."
    )


def test_line_9_and_the_message_lines_are_pinned() -> None:
    assert cd.LINE_9 == (
        "I'm sorry, I can't change what I've already noted. I can leave the team a message that it "
        "needs correcting, but then I can't promise a call back. Shall I do that?"
    )
    assert (
        cd.LINE_10 == "Thank you. I have left the team a message that the details need correcting."
    )
    assert cd.LINE_11 == "I'm sorry, I can't be sure that message reached the team."
    assert cd.LINE_8B == (
        "I'm sorry, I can't be sure the name and number were saved. Your request is still with the "
        "team, but I can't promise a call back."
    )


def test_the_no_promise_instruction_is_not_a_promise() -> None:
    assert "promise" in cd.NO_PROMISE.lower()
    assert "will call" not in cd.NO_PROMISE.lower()


# -------------------------------------------------------------------------------------------------


def test_a_fresh_collection_has_nothing_held_and_no_result() -> None:
    c = cd.CallbackCollection()
    assert _state(c) is cd.State.IDLE
    assert c.result is cd.Result.NONE
    assert c.held() == (None, None)


def test_offer_gives_line_1_and_line_1b_after_nobody_joined() -> None:
    assert cd.CallbackCollection().offer(unanswered=False).line == cd.LINE_1
    assert cd.CallbackCollection().offer(unanswered=True).line == cd.LINE_1B


def test_only_one_offer_per_call() -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    again = c.offer(unanswered=False)
    assert again.line is None and again.refused == "offer_used"


def test_after_a_no_there_is_no_offer_again() -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    assert c.decline().line == cd.LINE_6
    assert c.offer(unanswered=False).refused == "closed"


def test_decline_before_any_offer_is_refused() -> None:
    assert cd.CallbackCollection().decline().refused == "not_offered"


def test_name_then_number_then_read_back_then_confirm_in_a_new_turn() -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    assert c.propose(name=NAME).line == cd.LINE_2
    assert _state(c) is cd.State.NAME_HELD
    reply = c.propose(number=NUMBER)
    assert reply.line is None and reply.refused is None  # the read-back is spoken by the runtime
    assert _state(c) is cd.State.READ_BACK
    c.caller_turn_started()  # the caller says "yes"
    assert c.confirm().refused is None
    assert _state(c) is cd.State.CONFIRMED


def test_confirm_in_the_same_turn_as_the_read_back_is_refused() -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    c.propose(name=NAME, number=NUMBER)
    reply = c.confirm()
    assert reply.refused == "same_turn"
    assert _state(c) is cd.State.READ_BACK


def test_confirm_without_a_read_back_is_refused() -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    c.propose(name=NAME)
    c.caller_turn_started()
    assert c.confirm().refused == "no_readback"


def test_a_second_wrong_value_gives_line_7() -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    first = c.propose(name="1234")
    assert first.line is None and first.ask_again is True and first.refused == "shape"
    second = c.propose(name="ayla@example.com")
    assert second.line == cd.LINE_7
    assert c.result is cd.Result.GIVEN_UP


def test_a_wrong_number_counts_with_a_wrong_name() -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    c.propose(name=NAME)
    assert c.propose(number="123").ask_again is True
    assert c.propose(number="+44 abc").line == cd.LINE_7


def test_a_third_read_back_gives_line_7_not_a_third_read_back() -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    c.propose(name=NAME, number=NUMBER)  # read-back 1
    c.caller_turn_started()
    assert c.propose(name=NAME, number="+44 7700 900124").line is None  # read-back 2
    c.caller_turn_started()
    third = c.propose(name=NAME, number="+44 7700 900125")
    assert third.line == cd.LINE_7
    assert c.result is cd.Result.GIVEN_UP
    assert c.readbacks == 2


def test_a_correction_drops_both_values_and_needs_both_again() -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    c.propose(name=NAME, number=NUMBER)
    c.caller_turn_started()
    assert c.propose(number="12345").which == "number"  # the caller rejected the number
    assert _state(c) is cd.State.CORRECTING
    assert c.held() == (None, None)
    assert c.confirm().refused == "no_readback"  # no save on the old read-back
    c.propose(name="Ada Lovelace", number="+44 7700 900124")  # both again: a new read-back
    assert _state(c) is cd.State.READ_BACK
    held_name = c.held()[0]
    assert held_name is not None and held_name.reveal() == "Ada Lovelace"
    c.caller_turn_started()
    assert c.confirm().refused is None


def test_a_confirm_after_a_correction_in_the_same_turn_is_refused() -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    c.propose(name=NAME, number=NUMBER)
    c.caller_turn_started()
    c.propose(name="Ada Lovelace", number="+44 7700 900124")  # the new read-back
    assert c.confirm().refused == "same_turn"


def test_decline_gives_line_6_and_closes_without_a_save() -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    c.propose(name=NAME)
    assert c.decline().line == cd.LINE_6
    assert c.result is cd.Result.DECLINED
    assert c.begin_send_refused() == "closed"


# -------------------------------------------------------------------------------------------------


def _confirmed() -> cd.CallbackCollection:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    c.propose(name=NAME, number=NUMBER)
    c.caller_turn_started()
    assert c.confirm().refused is None
    return c


def test_line_5_is_given_only_after_committed() -> None:
    c = _confirmed()
    c.begin_send()
    reply = c.sent("committed")
    assert reply.line == cd.LINE_5
    assert reply.promise is True
    assert c.result is cd.Result.SAVED


@pytest.mark.parametrize("outcome", ["idempotency_conflict", "policy_refused", "invalid_request"])
def test_a_refusal_gives_line_8a_and_no_promise(outcome: str) -> None:
    c = _confirmed()
    c.begin_send()
    reply = c.sent(outcome)
    assert reply.line == cd.LINE_8A
    assert reply.promise is False
    assert c.result is cd.Result.NOT_SAVED


@pytest.mark.parametrize("outcome", ["timeout", "server_error", "unknown", "something_new"])
def test_an_unclear_outcome_gives_line_8b_and_no_promise(outcome: str) -> None:
    c = _confirmed()
    c.begin_send()
    reply = c.sent(outcome)
    assert reply.line == cd.LINE_8B
    assert reply.promise is False
    assert c.result is cd.Result.NOT_SAVED


# stage 2f: internal_error and unavailable left this list: a failure can leave the write, so they are
# 8b (test_callback_stage2e)
@pytest.mark.parametrize("outcome", ["rate_limited"])
def test_a_retryable_refusal_with_nothing_sent_before_is_8a(outcome: str) -> None:
    c = _confirmed()
    c.begin_send()
    assert c.sent(outcome, maybe_landed=False).line == cd.LINE_8A


@pytest.mark.parametrize("outcome", ["rate_limited", "internal_error", "unavailable"])
def test_a_retryable_refusal_after_an_earlier_attempt_is_8b(outcome: str) -> None:
    c = _confirmed()
    c.begin_send()
    assert c.sent(outcome, maybe_landed=True).line == cd.LINE_8B


def test_operation_in_progress_is_retried_with_the_same_key_then_bounded() -> None:
    c = _confirmed()
    c.begin_send()
    for _ in range(cd.MAX_RETRIES):
        reply = c.sent("operation_in_progress")
        assert reply.retry is True and reply.line is None
        assert _state(c) is cd.State.SENDING
    last = c.sent("operation_in_progress")
    assert last.line == cd.LINE_8B and last.promise is False
    assert c.result is cd.Result.NOT_SAVED


def test_a_correction_after_the_request_left_gets_no_line_and_no_value() -> None:
    c = _confirmed()
    c.begin_send()
    reply = c.propose(name="Ada Lovelace")  # sent, no answer yet: the model waits, nothing is said
    assert reply.line is None and reply.refused == "sent"
    assert c.propose(name="Ada Lovelace").refused == "sent"


def test_a_save_after_a_saved_result_is_refused_not_repeated() -> None:
    c = _confirmed()
    c.begin_send()
    c.sent("committed")
    assert c.begin_send_refused() == "closed"
    # The first correction after line 5 gets line 9 (once); no value is held and nothing is saved.
    assert c.propose(name="Ada Lovelace").line == cd.LINE_9
    assert c.propose(name="Ada Lovelace").refused == "sent"
    late = c.propose(name="Ada Lovelace")
    assert late.line is None and late.refused == "sent"


def test_the_correction_after_a_save_is_line_9_once_and_never_line_8() -> None:
    c = _confirmed()
    c.begin_send()
    c.sent("committed")
    assert c.propose(name="Ada Lovelace").line == cd.LINE_9
    assert c.propose(name="Ada Lovelace").line is None
    assert c.result is cd.Result.SAVED


def test_a_correction_after_a_refused_save_gets_no_line_9() -> None:
    c = _confirmed()
    c.begin_send()
    c.sent("policy_refused")
    reply = c.propose(name="Ada Lovelace")
    assert reply.line is None and reply.refused == "sent"


def test_the_message_needs_a_new_caller_turn_after_line_9() -> None:
    c = _confirmed()
    c.begin_send()
    c.sent("committed")
    c.propose(name="Ada Lovelace")  # line 9 is asked now
    assert c.confirm_message().refused == "same_turn"
    c.caller_turn_started()
    assert c.confirm_message().refused is None


def test_no_message_without_line_9_or_after_a_save_that_was_not_committed() -> None:
    c = _confirmed()
    c.begin_send()
    c.sent("committed")
    assert c.confirm_message().refused == "no_offer"
    d = _confirmed()
    d.begin_send()
    d.sent("timeout")
    d.caller_turn_started()
    assert d.confirm_message().refused == "closed"


def test_the_message_is_sent_once_per_call_and_its_result_gives_line_10_or_11() -> None:
    c = _confirmed()
    c.begin_send()
    c.sent("committed")
    c.propose(name="Ada Lovelace")
    c.caller_turn_started()
    assert c.confirm_message().refused is None
    done = c.message_done(left=True)
    assert done.line == cd.LINE_10 and done.promise is False
    with pytest.raises(cd.CollectionError):
        c.message_done(left=True)  # a second answer for the one message is refused
    assert c.confirm_message().refused == "message_done"
    assert c.propose(name="Ada Lovelace").refused == "sent"


def test_a_message_that_could_not_be_left_gives_line_11_and_no_second_message() -> None:
    c = _confirmed()
    c.begin_send()
    c.sent("committed")
    c.propose(name="Ada Lovelace")
    c.caller_turn_started()
    c.confirm_message()
    reply = c.message_done(left=False)
    assert reply.line == cd.LINE_11 and reply.promise is False
    assert c.confirm_message().refused == "message_done"


def test_message_done_needs_a_message_that_is_sending() -> None:
    c = _confirmed()
    c.begin_send()
    c.sent("committed")
    with pytest.raises(cd.CollectionError):
        c.message_done(left=True)


def test_a_refused_shape_says_which_value_is_not_usable() -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    assert c.propose(name="1234").which == "name"  # the first wrong value says which
    d = cd.CallbackCollection()
    d.offer(unanswered=False)
    d.propose(name=NAME)
    assert d.propose(number="123").which == "number"
    assert d.propose(number="+44 abc").line == cd.LINE_7  # the second wrong value gives line 7


def test_begin_send_needs_a_confirmed_collection() -> None:
    c = cd.CallbackCollection()
    with pytest.raises(cd.CollectionError):
        c.begin_send()


def test_the_result_of_a_send_never_comes_twice() -> None:
    c = _confirmed()
    c.begin_send()
    c.sent("committed")
    assert c.sent("committed").line is None  # a late second answer says nothing


# -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "build",
    [
        lambda: cd.CallbackCollection(),
        lambda: _offered(),
        lambda: _name_held(),
        lambda: _read_back(),
        lambda: _correcting(),
        lambda: _confirmed(),
    ],
    ids=["idle", "offered", "name", "read_back", "correcting", "confirmed"],
)
def test_stop_wins_in_every_state_and_no_line_is_given(build: Any) -> None:
    c = build()
    reply = c.stop()
    assert reply.line is None
    assert _state(c) is cd.State.CLOSED
    assert c.result is cd.Result.STOPPED
    assert c.propose(name=NAME, number=NUMBER).refused == "closed"
    assert c.confirm().refused is not None
    with pytest.raises(cd.CollectionError):
        c.begin_send()


def test_stop_during_a_send_stops_the_retries_and_speaks_nothing() -> None:
    c = _confirmed()
    c.begin_send()
    assert c.stop().line is None
    late = c.sent("operation_in_progress")
    assert late.retry is False and late.line is None


# -------------------------------------------------------------------------------------------------


def test_recovery_before_a_send_allows_one_more_offer_and_carries_no_values() -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    c.propose(name=NAME)
    c.recovered()
    assert _state(c) is cd.State.IDLE
    assert c.held() == (None, None)  # the new session holds nothing
    names, numbers = c.masking_values()  # but the earlier turns can still be masked
    assert [v.reveal() for v in names] == [NAME]
    assert numbers == []  # no number was held in this test
    assert c.offer(unanswered=True).line == cd.LINE_1B
    assert c.offer(unanswered=True).refused == "offer_used"


def test_recovery_after_a_send_allows_no_offer() -> None:
    c = _confirmed()
    c.begin_send()
    c.recovered()
    assert c.offer(unanswered=False).refused == "closed"


def test_recovery_after_a_decline_allows_no_offer() -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    c.decline()
    c.recovered()
    assert c.offer(unanswered=False).refused == "closed"
    assert _state(c) is cd.State.CLOSED


def _offered() -> cd.CallbackCollection:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    return c


def _name_held() -> cd.CallbackCollection:
    c = _offered()
    c.propose(name=NAME)
    return c


def _read_back() -> cd.CallbackCollection:
    c = _offered()
    c.propose(name=NAME, number=NUMBER)
    return c


def _correcting() -> cd.CallbackCollection:
    c = _read_back()
    c.caller_turn_started()
    c.propose(number="12345")  # the caller rejected the number: CORRECTING
    return c


# -------------------------------------------------------------------------------------------------


def test_the_held_values_are_secret_and_show_nothing() -> None:
    c = _read_back()
    name, number = c.held()
    assert isinstance(name, Secret) and isinstance(number, Secret)
    for surface in (repr(c), str(c), f"{c}", repr(name), str(number), f"{number}"):
        assert "Grace" not in surface and "Hopper" not in surface
        assert "7700" not in surface and "900123" not in surface


def test_values_do_not_pickle() -> None:
    c = _read_back()
    name, _ = c.held()
    with pytest.raises(TypeError):
        pickle.dumps(name)
    with pytest.raises(TypeError):
        pickle.dumps(c)


def test_refusals_and_errors_never_show_a_value() -> None:
    c = _read_back()
    reply = c.confirm()  # same turn: refused
    assert reply.refused == "same_turn"
    assert NAME not in repr(reply) and NUMBER not in repr(reply)
    bad = cd.CallbackCollection()
    bad.offer(unanswered=False)
    shown = bad.propose(name="ayla@example.com")
    assert "ayla" not in repr(shown) and "example" not in repr(shown)
    with pytest.raises(cd.CollectionError) as caught:
        cd.CallbackCollection().begin_send()
    assert NAME not in str(caught.value) and "Grace" not in repr(caught.value)


def test_replies_are_plain_data_and_hold_no_value() -> None:
    reply = cd.Reply(line=cd.LINE_5, promise=True)
    assert "Grace" not in repr(reply) and "7700" not in repr(reply)
    assert dataclasses.asdict(reply) == {
        "line": cd.LINE_5,
        "promise": True,
        "ask_again": False,
        "retry": False,
        "refused": None,
        "which": None,
    }


# -------------------------------------------------------------------------------------------------

ACTIONS = (
    "offer",
    "propose_good",
    "propose_bad",
    "turn",
    "correction",
    "confirm",
    "decline",
    "stop",
)


@pytest.mark.parametrize("seed", range(300))
def test_random_sequences_keep_the_rules(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 (seeded, test data only)
    c = cd.CallbackCollection()
    sends = 0
    for _ in range(rng.randint(1, 25)):
        action = rng.choice(ACTIONS)
        if action == "offer":
            c.offer(unanswered=rng.random() < 0.5)
        elif action == "propose_good":
            c.propose(name=rng.choice([NAME, "Ada Lovelace"]), number=rng.choice([NUMBER, None]))
        elif action == "propose_bad":
            c.propose(name=rng.choice(["1234", "a@b.co"]))
        elif action == "turn":
            c.caller_turn_started()
        elif action == "correction":
            c.propose(name="Ada Lovelace")
        elif action == "confirm":
            if c.confirm().refused is None:
                c.begin_send()
                sends += 1
                c.sent(rng.choice(["committed", "timeout", "policy_refused"]))
        elif action == "decline":
            c.decline()
        else:
            c.stop()
        # one offer at most, ever (the recovery allowance is not used in this sequence)
        assert c.offers_made <= 1
        # line 5 is only ever a result of a committed send, and at most one send is made
        assert sends <= 1
        if c.result is cd.Result.SAVED:
            assert sends == 1
        # once no, a give-up or a not-saved result is reached, no offer is ever made again
        if c.result in (cd.Result.DECLINED, cd.Result.GIVEN_UP, cd.Result.NOT_SAVED):
            assert c.offer(unanswered=False).refused == "closed"


def test_a_correction_keeps_the_old_values_for_the_mask() -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    c.propose(name=NAME, number=NUMBER)
    c.caller_turn_started()
    c.propose(name="Ada Lovelace", number="+44 7700 900124")
    names, numbers = c.masking_values()
    assert [v.reveal() for v in names] == [NAME, "Ada Lovelace"]
    assert [v.reveal() for v in numbers] == [NUMBER_STORED, "+447700900124"]


def test_asdict_over_a_holder_of_a_value_shows_no_value() -> None:
    @dataclasses.dataclass
    class Holder:
        name: Secret

    holder = Holder(name=Secret(NAME))
    assert "Grace" not in repr(holder)
    with pytest.raises(TypeError) as caught:
        dataclasses.asdict(holder)
    assert NAME not in str(caught.value) and "Grace" not in repr(caught.value)


def test_decline_drops_the_held_values_and_keeps_them_for_the_mask() -> None:
    c = cd.CallbackCollection()
    c.offer(unanswered=False)
    c.propose(name=NAME, number=NUMBER)
    reply = c.decline()
    assert reply.line == cd.LINE_6
    assert c.held() == (None, None)
    names, numbers = c.masking_values()
    assert [v.reveal() for v in names] == [NAME]
    assert [v.reveal() for v in numbers] == [NUMBER_STORED]
    assert c.propose(name="Ada Lovelace").refused == "closed"
    assert c.offer(unanswered=False).refused == "closed"
