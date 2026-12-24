"""S1-4c G2, P-351: the four polish points of the stage 2f review (A1, A2, B4, B5).

Made-up values only.
"""

from __future__ import annotations

from typing import Any

import pytest

from receptionist import callback_details as cd
from receptionist.callback_mask import HeldValues, mask_text
from tests.callback_server_fake import CallbackSite
from tests.test_callback_tools import NAME, confirmed, make, offered, parsed

PLACE = "[redacted:code]"


def masked(tools: Any, text: str) -> str:
    names, numbers = tools.collection.masking_values()
    return mask_text(text, HeldValues(names=names, numbers=numbers))


# --- A1: a split number in a list or an object --------------------------------------------------


@pytest.mark.parametrize(
    "number",
    [
        ["07700", "900777"],
        [7700, 900777],
        list("07700900777"),
        {"prefix": "07700", "rest": "900777"},
    ],
    ids=["split_text", "split_integers", "single_digits", "object"],
)
async def test_a_split_number_of_the_wrong_type_is_masked(number: Any) -> None:
    tools = make(CallbackSite())
    await offered(tools)
    assert parsed(await tools.propose_callback_details(None, number))["status"] == (
        "invalid_arguments"
    )
    assert masked(tools, "call 07700 900777 please") == f"call {PLACE} please"


# --- A2: a spelled name and structure words --------------------------------------------------


async def test_a_spelled_name_in_a_list_is_one_name_and_single_letters_stay() -> None:
    tools = make(CallbackSite())
    await offered(tools)
    spelled: Any = ["I", "l", "s", "e"]
    await tools.propose_callback_details(spelled, None)
    assert masked(tools, "I think Ilse is here") == f"I think {PLACE} is here"
    assert masked(tools, "I said so") == "I said so"


async def test_structure_words_of_an_object_are_not_masked() -> None:
    tools = make(CallbackSite())
    await offered(tools)
    wrong: Any = {"kind": "guest", "name": "Ilse Varga"}
    await tools.propose_callback_details(wrong, None)
    text = "the guest of this kind is Varga"
    assert masked(tools, text) == f"the guest of this kind is {PLACE}"


# --- B4: the two UK forms of one number --------------------------------------------------


@pytest.mark.parametrize("again", ["07700 900777", "0044 7700 900777", "447700900777"])
async def test_the_other_uk_form_of_the_saved_number_is_not_a_correction(again: str) -> None:
    tools = make(CallbackSite())
    await confirmed(tools)
    assert parsed(await tools.confirm_callback_details())["status"] == "saved"
    reply = parsed(await tools.propose_callback_details(NAME, again))
    assert (reply["status"], reply["instruction"]) == ("saved", cd.LINE_5)


async def test_another_number_is_still_a_correction() -> None:
    tools = make(CallbackSite())
    await confirmed(tools)
    await tools.confirm_callback_details()
    reply = parsed(await tools.propose_callback_details(None, "07700 900778"))
    assert reply["status"] == "correction_offered"


# --- B5: number text without a digit ---------------------------------------------------------


@pytest.mark.parametrize("text", ["same number", "the same one", "as before"])
async def test_number_text_without_a_digit_gives_no_line_9(text: str) -> None:
    tools = make(CallbackSite())
    await confirmed(tools)
    await tools.confirm_callback_details()
    reply = parsed(await tools.propose_callback_details(None, text))
    assert (reply["status"], reply.get("reason")) == ("refused", "sent")


async def test_a_spoken_number_is_still_a_correction() -> None:
    tools = make(CallbackSite())
    await confirmed(tools)
    await tools.confirm_callback_details()
    spoken = "oh seven seven oh oh nine oh oh seven seven eight"
    reply = parsed(await tools.propose_callback_details(None, spoken))
    assert reply["status"] == "correction_offered"


async def test_number_text_without_a_digit_during_the_save_is_not_a_correction() -> None:
    tools = make(CallbackSite())
    await confirmed(tools)
    tools.collection.confirm()
    tools.collection.begin_send()
    tools.collection.note_correction(None, "same number")
    assert tools.collection.sent(cd.COMMITTED).line == cd.LINE_5
