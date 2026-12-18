"""Offline tests for the S3-14 Group E checks (acc_n8n_live). No network, no env, tmp_path only."""

from __future__ import annotations

import ast
import json
import re
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from acc_n8n_live import (
    ATTEMPT_ID_HEADER,
    CHECK_SCHEMA,
    DIRECTION_CALLBACK,
    DIRECTION_EVENT,
    EVENT_ID_HEADER,
    HMAC_KEY_VAR,
    PROBE_KINDS,
    PROBES_SCHEMA,
    ROWS_SCHEMA,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    URL_VAR,
    build_probe,
    check_group_e,
    main,
    probe_body,
    send_probe,
    sign,
    signing_input,
    validate_events_url,
)

# The test key is an expression, never a key-shaped literal.
HMAC_FIXTURE = "a" * 40
TS = "1700000000"
NOW = 1700000000
BODY = b'{"event_id":"x"}'
# Computed independently with Node crypto.createHmac (sha256) over the signing string.
EVENT_VECTOR = "v1=9b7f657f9489fa16c64457acb4edd7b42a2901dd1788e821d04d8e85cff4c28d"
CALLBACK_VECTOR = "v1=15369939cf095d0d8aab64113d283c7f3df25a8942095dd6951d862a87280aa6"
EVENT_A = "a1" * 32
EVENT_B = "b2" * 32
EVENT_C = "c3" * 32
EVENTS_URL = "https://n8n.example.test/webhook/ai-call-center/events"
EVENTS_HOST = "n8n.example.test"


class FakeTransport:
    """Records each request and answers with a scripted status and an empty body."""

    def __init__(self, status: int) -> None:
        self.status = status
        self.requests: list[urllib.request.Request] = []

    def __call__(self, request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        self.requests.append(request)
        return self.status, ""


class RaisingTransport:
    """Simulates an unreachable host."""

    def __call__(self, request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        raise OSError("unreachable")


def _row(
    name: str,
    event_type: str,
    status: str,
    last_error: str | None = None,
    entity: str = "HD Ticket",
) -> dict[str, Any]:
    return {
        "name": name,
        "event_type": event_type,
        "delivery_status": status,
        "last_error": last_error,
        "entity_type": entity,
    }


def _good_rows() -> list[dict[str, Any]]:
    return [
        _row(EVENT_A, "ticket.resolved", "delivered"),
        _row(EVENT_B, "followup.requested", "dead_letter", "consent_missing"),
    ]


def _good_probes() -> dict[str, Any]:
    return {"bad_signature": 401, "stale_timestamp": 401}


def test_sign_event_vector() -> None:
    assert sign(DIRECTION_EVENT, HMAC_FIXTURE, TS, BODY) == EVENT_VECTOR


def test_sign_callback_vector_differs() -> None:
    signature = sign(DIRECTION_CALLBACK, HMAC_FIXTURE, TS, BODY)
    assert signature == CALLBACK_VECTOR
    assert signature != EVENT_VECTOR


def test_signing_input_pins_string() -> None:
    assert signing_input(DIRECTION_EVENT, TS, BODY) == b"v1.event.1700000000." + BODY


def test_signing_input_unknown_direction_raises() -> None:
    with pytest.raises(ValueError):
        signing_input("sideways", TS, BODY)


def test_bad_signature_probe_is_wellformed_but_wrong() -> None:
    probe = build_probe("bad_signature", hmac_key=HMAC_FIXTURE, now=NOW, event_id=EVENT_A)
    signature = probe.headers[SIGNATURE_HEADER]
    assert re.fullmatch(r"^v1=[0-9a-f]{64}$", signature)
    correct = sign(DIRECTION_EVENT, HMAC_FIXTURE, str(NOW), probe.body)
    assert signature[:-1] == correct[:-1]
    assert signature[-1] != correct[-1]
    assert probe.headers[TIMESTAMP_HEADER] == str(NOW)


def test_stale_probe_is_correctly_signed_and_stale() -> None:
    probe = build_probe("stale_timestamp", hmac_key=HMAC_FIXTURE, now=NOW, event_id=EVENT_A)
    timestamp = probe.headers[TIMESTAMP_HEADER]
    assert int(timestamp) == NOW - 360
    expected = sign(DIRECTION_EVENT, HMAC_FIXTURE, timestamp, probe.body)
    assert probe.headers[SIGNATURE_HEADER] == expected
    assert probe.expected_status == 401


def test_build_probe_refuses_short_key_and_bad_event_id() -> None:
    with pytest.raises(ValueError):
        build_probe("bad_signature", hmac_key=HMAC_FIXTURE[:31], now=NOW, event_id=EVENT_A)
    with pytest.raises(ValueError):
        build_probe("bad_signature", hmac_key=HMAC_FIXTURE, now=NOW, event_id="not-hex")
    with pytest.raises(ValueError):
        build_probe("unknown_kind", hmac_key=HMAC_FIXTURE, now=NOW, event_id=EVENT_A)
    with pytest.raises(ValueError):
        build_probe("bad_signature", hmac_key=HMAC_FIXTURE, now=0, event_id=EVENT_A)


def test_probe_body_is_synthetic_ticket_resolved() -> None:
    body = probe_body(EVENT_A, "2026-12-18T00:00:00Z")
    payload = json.loads(body)
    assert payload["event_type"] == "ticket.resolved"
    assert payload["schema_version"] == 1
    assert payload["event_id"] == EVENT_A
    assert b"@" not in body


def test_validate_events_url() -> None:
    assert validate_events_url(EVENTS_URL, allow_http=False) == EVENTS_URL
    assert validate_events_url("http://localhost/webhook/ai-call-center/events", allow_http=True)
    refused = [
        "https://n8n.example.test/other/path",
        EVENTS_URL + "?debug=1",
        "https://someone@n8n.example.test/webhook/ai-call-center/events",
        "http://n8n.example.test/webhook/ai-call-center/events",
    ]
    for url in refused:
        with pytest.raises(ValueError) as excinfo:
            validate_events_url(url, allow_http=False)
        assert url not in str(excinfo.value)
        assert EVENTS_HOST not in str(excinfo.value)
    with pytest.raises(ValueError):
        validate_events_url(
            "http://n8n.example.test/webhook/ai-call-center/events",
            allow_http=True,
        )


def test_send_probe_returns_status_and_handles_oserror() -> None:
    probe = build_probe("bad_signature", hmac_key=HMAC_FIXTURE, now=NOW, event_id=EVENT_A)
    transport = FakeTransport(401)
    assert send_probe(transport, EVENTS_URL, probe) == 401
    request = transport.requests[0]
    assert request.get_method() == "POST"
    names = {name.lower() for name, _value in request.header_items()}
    assert {
        SIGNATURE_HEADER.lower(),
        TIMESTAMP_HEADER.lower(),
        EVENT_ID_HEADER.lower(),
        ATTEMPT_ID_HEADER.lower(),
    } <= names
    assert send_probe(RaisingTransport(), EVENTS_URL, probe) == 0


def test_check_group_e_pass() -> None:
    result = check_group_e(_good_rows(), _good_probes(), [EVENT_A], [EVENT_B])
    assert result["status"] == "PASS"
    assert result["failures"] == []
    assert result["counts"] == {
        "rows": 2,
        "delivered_resolved": 1,
        "probes_401": 2,
        "consent_dead": 1,
        "lifecycle": 0,
        "malformed": 0,
    }


def test_check_group_e_resolved_not_delivered_fails() -> None:
    rows = _good_rows()
    rows[0]["delivery_status"] = "accepted"
    result = check_group_e(rows, _good_probes(), [EVENT_A], [EVENT_B])
    assert f"resolved_not_delivered:accepted:{EVENT_A}" in result["failures"]
    assert result["status"] == "FAIL"


def test_check_group_e_probe_202_fails() -> None:
    probes = _good_probes()
    probes["bad_signature"] = 202
    result = check_group_e(_good_rows(), probes, [EVENT_A], [EVENT_B])
    assert "probe_status:bad_signature:202" in result["failures"]


def test_check_group_e_probe_missing_fails() -> None:
    probes = _good_probes()
    del probes["stale_timestamp"]
    result = check_group_e(_good_rows(), probes, [EVENT_A], [EVENT_B])
    assert "probe_missing:stale_timestamp" in result["failures"]


def test_check_group_e_consent_wrong_error_fails() -> None:
    rows = _good_rows()
    rows[1]["last_error"] = "other_error"
    result = check_group_e(rows, _good_probes(), [EVENT_A], [EVENT_B])
    assert f"consent_wrong_error:{EVENT_B}" in result["failures"]


def test_check_group_e_lifecycle_row_fails() -> None:
    rows = _good_rows()
    rows.append(_row(EVENT_C, "call.started", "delivered"))
    result = check_group_e(rows, _good_probes(), [EVENT_A], [EVENT_B])
    assert f"lifecycle_row:{EVENT_C}" in result["failures"]
    assert result["counts"]["lifecycle"] == 1


def test_check_group_e_missing_expected_names_raise() -> None:
    with pytest.raises(ValueError):
        check_group_e(_good_rows(), _good_probes(), [], [EVENT_B])


def test_cli_probe_writes_statuses_only(tmp_path: Path) -> None:
    transport = FakeTransport(401)
    run_dir = tmp_path / "ev" / "probe-001"
    code = main(
        ["probe", "--run-dir", str(run_dir)],
        environ={URL_VAR: EVENTS_URL, HMAC_KEY_VAR: HMAC_FIXTURE},
        transport=transport,
        clock=lambda: 1700000000.0,
    )
    assert code == 0
    text = (run_dir / "n8n-probes.json").read_text(encoding="utf-8")
    payload = json.loads(text)
    assert payload["schema"] == PROBES_SCHEMA
    assert payload["results"] == {"bad_signature": 401, "stale_timestamp": 401}
    assert HMAC_FIXTURE not in text
    assert EVENTS_HOST not in text
    assert len(transport.requests) == len(PROBE_KINDS) == 2


def test_cli_probe_missing_setting_exit_2_names_only(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = main(
        ["probe", "--run-dir", str(tmp_path / "ev")],
        environ={URL_VAR: EVENTS_URL},
        transport=FakeTransport(401),
        clock=lambda: 1700000000.0,
    )
    assert code == 2
    err = capsys.readouterr().err
    assert HMAC_KEY_VAR in err
    assert HMAC_FIXTURE not in err
    assert EVENTS_URL not in err


def test_cli_check_end_to_end(tmp_path: Path) -> None:
    rows_path = tmp_path / "rows.json"
    rows_path.write_text(
        json.dumps({"schema": ROWS_SCHEMA, "rows": _good_rows()}),
        encoding="utf-8",
    )
    probes_path = tmp_path / "probes.json"
    probes_path.write_text(
        json.dumps({"schema": PROBES_SCHEMA, "results": _good_probes()}),
        encoding="utf-8",
    )
    run_dir = tmp_path / "ev" / "check-001"
    code = main(
        [
            "check",
            "--rows",
            str(rows_path),
            "--probes",
            str(probes_path),
            "--expect-resolved",
            EVENT_A,
            "--expect-consent-dead",
            EVENT_B,
            "--run-dir",
            str(run_dir),
            "--tested-revision",
            "abcdef1",
        ]
    )
    assert code == 0
    check_doc = json.loads((run_dir / "group-e-check.json").read_text(encoding="utf-8"))
    assert check_doc["schema"] == CHECK_SCHEMA
    assert (run_dir / "group-e-evidence.md").exists()


def test_module_has_no_app_imports() -> None:
    scripts = Path(__file__).resolve().parents[1] / "scripts/acceptance"
    for name in ("acc_n8n_live.py", "acc_flow_live.py"):
        tree = ast.parse((scripts / name).read_text(encoding="utf-8"))
        modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module)
        assert not any(module.startswith(("frappe", "ai_call_center")) for module in modules)
