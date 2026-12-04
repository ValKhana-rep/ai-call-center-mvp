"""Pure parsing rules for the acceptance scripts (no network)."""

import json

import pytest

from acc_envelope import (
    EnvelopeError,
    mask_appointment_name,
    parse_count,
    parse_envelope,
)


def test_success_envelope_is_succeeded_with_data_and_operation() -> None:
    body = json.dumps(
        {
            "message": {
                "status": "committed",
                "correlation_id": "c-1",
                "operation_id": "op-1",
                "data": {"appointment_id": "APMT-X-0014", "calendar_event_id": "EV-1"},
            }
        }
    )
    envelope = parse_envelope(200, body)
    assert envelope.succeeded
    assert envelope.operation_id == "op-1"
    assert envelope.data["calendar_event_id"] == "EV-1"


def test_refusal_envelope_is_not_succeeded_and_keeps_code() -> None:
    body = json.dumps(
        {"message": {"status": "rejected", "code": "forbidden", "correlation_id": "c-2"}}
    )
    envelope = parse_envelope(403, body)
    assert not envelope.succeeded
    assert envelope.code == "forbidden"
    assert envelope.data == {}


def test_ok_status_on_non_200_is_not_success() -> None:
    body = json.dumps({"message": {"status": "ok"}})
    assert not parse_envelope(500, body).succeeded


def test_pending_is_not_success() -> None:
    body = json.dumps({"message": {"status": "pending"}})
    assert not parse_envelope(200, body).succeeded


@pytest.mark.parametrize("body", ["", "not json", "[1, 2]", json.dumps({"message": "text"})])
def test_malformed_bodies_become_unparsed(body: str) -> None:
    envelope = parse_envelope(200, body)
    assert envelope.status == "unparsed"
    assert not envelope.succeeded


def test_error_without_status_becomes_http_error() -> None:
    assert parse_envelope(500, json.dumps({"exc": "boom"})).status == "http-error"


def test_summary_never_includes_data() -> None:
    body = json.dumps(
        {"message": {"status": "ok", "data": {"session_token": "abc123456:def987654", "name": "X"}}}
    )
    summary = parse_envelope(200, body).summary()
    assert "session_token" not in summary
    assert "abc123456" not in summary


def test_parse_count_accepts_non_negative_integer() -> None:
    assert parse_count(200, json.dumps({"message": 3})) == 3
    assert parse_count(200, json.dumps({"message": 0})) == 0


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (500, json.dumps({"message": 3})),
        (200, "not json"),
        (200, json.dumps({"message": True})),
        (200, json.dumps({"message": -1})),
        (200, json.dumps({"message": "3"})),
    ],
)
def test_parse_count_rejects_bad_answers(status: int, body: str) -> None:
    with pytest.raises(EnvelopeError):
        parse_count(status, body)


def test_mask_keeps_only_the_sequence_number() -> None:
    assert mask_appointment_name("APMT-Jordan Lee-0014") == "APMT-<redacted>-0014"


def test_mask_replaces_unexpected_format_entirely() -> None:
    assert mask_appointment_name("Jordan Lee appointment") == "<redacted-appointment>"
