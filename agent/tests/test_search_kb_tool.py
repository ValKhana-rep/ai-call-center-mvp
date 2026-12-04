"""R2 (e): the ``search_kb`` worked example; assertions on tool result content, not prose."""

from __future__ import annotations

import json

import httpx2
import pytest

from receptionist.contract import ERROR_CODES
from receptionist.frappe_client import FrappeClient
from receptionist.tools import KB_NO_ANSWER, KB_RESULT_LIMIT, search_kb
from tests.contract_fake import ERRORS, Article, FakeSite


async def test_found_articles_are_returned(client: FrappeClient, site: FakeSite) -> None:
    result = json.loads(await search_kb(client, "  opening hours "))
    assert result == {
        "status": "ok",
        "answer_available": True,
        "articles": [
            {
                "title": "Opening hours",
                "excerpt": "We are open Monday to Friday from 9 am to 5 pm and closed on "
                "public holidays.",
            }
        ],
    }  # the Draft article also matches the query and is never returned
    assert site.requests[0].params == {"query": "opening hours", "limit": str(KB_RESULT_LIMIT)}


async def test_results_are_capped(client: FrappeClient, site: FakeSite) -> None:
    site.articles = [Article(f"KB-{i:04d}", f"Synthetic topic {i}", "topic") for i in range(9)]
    result = json.loads(await search_kb(client, "topic"))
    assert len(result["articles"]) == KB_RESULT_LIMIT


async def test_empty_result_cannot_answer(client: FrappeClient) -> None:
    result = json.loads(await search_kb(client, "refund policy for spaceships"))
    assert result == {"status": "ok", "answer_available": False, "message": KB_NO_ANSWER}


@pytest.mark.parametrize("code", sorted(ERRORS))
async def test_error_result_cannot_answer(client: FrappeClient, site: FakeSite, code: str) -> None:
    site.forced_error = code
    result = json.loads(await search_kb(client, "parking"))
    _, status, retryable = ERRORS[code]
    assert result == {
        "status": status,
        "code": code,
        "retryable": retryable,
        "answer_available": False,
        "message": KB_NO_ANSWER,
    }
    assert ERROR_CODES[code].model_message not in result.values()


async def test_timeout_cannot_answer(client: FrappeClient, site: FakeSite) -> None:
    site.fail_before.append(httpx2.ReadTimeout("synthetic"))
    result = json.loads(await search_kb(client, "parking"))
    assert result["answer_available"] is False
    assert (result["status"], result["code"]) == ("failed", "timeout")


@pytest.mark.parametrize("query", ["", "   ", "x" * 501])
async def test_invalid_query_is_refused_without_a_request(
    client: FrappeClient, site: FakeSite, query: str
) -> None:
    result = json.loads(await search_kb(client, query))
    assert result["answer_available"] is False
    assert (result["status"], result["code"]) == ("rejected", "invalid_arguments")
    assert site.requests == []


async def test_unapproved_revision_is_never_returned(client: FrappeClient, site: FakeSite) -> None:
    # OC-14: published but its current text is not the approved revision -> no evidence.
    result = json.loads(await search_kb(client, "holiday hours"))
    assert result == {"status": "ok", "answer_available": False, "message": KB_NO_ANSWER}
    site.articles = [
        Article("KB-0009", "Gift cards", "Approved gift card text."),
        Article("KB-0010", "Gift cards v2", "Edited gift card text.", approved=False),
    ]
    result = json.loads(await search_kb(client, "gift card"))
    assert [a["title"] for a in result["articles"]] == ["Gift cards"]
