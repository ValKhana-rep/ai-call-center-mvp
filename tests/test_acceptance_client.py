"""The acceptance client enforces the published contract: keyed methods always send a key."""

from __future__ import annotations

import email
import importlib.util
import io
import json
import sys
import urllib.error
import urllib.request
import urllib.response
from http.client import HTTPMessage
from pathlib import Path

import pytest

from acc_client import (
    METHOD_RULES,
    AcceptanceClient,
    ContractError,
    Transport,
    _NoRedirect,
    new_key,
    rule_for,
    transport_for_opener,
)
from acc_config import Credential
from acc_envelope import classify_native_refusal, classify_refusal, parse_envelope

CONTRACT = Path(__file__).resolve().parents[1] / "agent" / "src" / "receptionist" / "contract.py"
INBOX = "verification.list_test_messages"
START = "ai_call_center.api.session.start_session"
PING = "ai_call_center.api.ping"
CRED = Credential("receptionist", "k1", "s1")


def _ok_transport() -> Transport:
    def transport(request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        return 200, json.dumps({"message": {"status": "ok"}})

    return transport


def test_method_rules_match_the_published_contract_file() -> None:
    """Every method the scripts call is keyed (or not) exactly as agent contract.py says."""
    spec = importlib.util.spec_from_file_location("acc_contract_under_test", CONTRACT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve string annotations through it
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    published = module.PUBLISHED_METHODS
    for name, rule in METHOD_RULES.items():
        # A person reads the inbox (BL-01): the runtime contract must not carry it.
        if name == INBOX:
            assert name not in published
            assert not rule.keyed and not rule.session_header and rule.http_method == "POST"
            continue
        assert name in published, f"{name} is not a published method"
        assert published[name].keyed == rule.keyed, f"{name}: keyed differs from the contract"
        assert published[name].http_method == rule.http_method, (
            f"{name}: HTTP verb differs from the contract"
        )
        assert published[name].session_header == rule.session_header, (
            f"{name}: session header differs from the contract"
        )


def test_keyed_call_without_a_key_is_refused_before_any_request() -> None:
    sent: list[str] = []

    def transport(request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        sent.append(request.full_url)
        return 200, "{}"

    client = AcceptanceClient("https://hub.example.test", transport=transport)
    with pytest.raises(ContractError, match="keyed"):
        client.call(START, http_method="POST", principal=CRED, params={"channel": "simulated"})
    assert sent == []


def test_the_http_verb_must_be_the_contract_verb() -> None:
    sent: list[str] = []

    def transport(request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        sent.append(request.get_method())
        return 200, json.dumps({"message": {"status": "ok"}})

    client = AcceptanceClient("https://hub.example.test", transport=transport)
    with pytest.raises(ContractError, match="GET method in the contract"):
        client.call(PING, http_method="POST", principal=CRED)
    with pytest.raises(ContractError, match="POST method in the contract"):
        client.call(
            START,
            http_method="GET",
            principal=CRED,
            idempotency_key=new_key(),
        )
    assert sent == []  # refused before any request
    client.call(PING, http_method="GET", principal=CRED)
    assert sent == ["GET"]


def test_every_rule_has_a_get_or_post_verb() -> None:
    assert {rule.http_method for rule in METHOD_RULES.values()} <= {"GET", "POST"}
    assert METHOD_RULES["ping"].http_method == "GET"
    assert METHOD_RULES["booking.find_slots"].http_method == "GET"
    assert METHOD_RULES["booking.book"].http_method == "POST"


def test_keyed_call_is_refused_in_dry_run_too() -> None:
    client = AcceptanceClient("https://hub.example.test", dry_run=True)
    with pytest.raises(ContractError):
        client.call(START, http_method="POST", principal=CRED)


def test_unkeyed_method_must_not_send_a_key_and_unknown_methods_are_refused() -> None:
    client = AcceptanceClient("https://hub.example.test", transport=_ok_transport())
    with pytest.raises(ContractError, match="not keyed"):
        client.call(PING, http_method="GET", principal=CRED, idempotency_key=new_key())
    with pytest.raises(ContractError, match="not a published"):
        client.call("ai_call_center.api.nope", http_method="GET", principal=CRED)
    with pytest.raises(ContractError, match="not a published"):
        client.call("frappe.client.get_count", http_method="GET", principal=CRED)


def test_session_header_is_refused_where_the_contract_has_none() -> None:
    client = AcceptanceClient("https://hub.example.test", transport=_ok_transport())
    with pytest.raises(ContractError, match="X-AI-Session"):
        client.call(
            START,
            http_method="POST",
            principal=CRED,
            idempotency_key=new_key(),
            session_token="tok",  # noqa: S106 - test value
        )


def test_keyed_call_sends_the_header_and_keys_are_fresh() -> None:
    seen: list[str | None] = []

    def transport(request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        seen.append(request.get_header("Idempotency-key"))
        return 200, json.dumps({"message": {"status": "committed"}})

    client = AcceptanceClient("https://hub.example.test", transport=transport)
    for _ in range(2):
        client.call(START, http_method="POST", principal=CRED, idempotency_key=new_key())
    assert seen[0] and seen[1] and seen[0] != seen[1]
    assert all(call.idempotency_key for call in client.planned)


def test_rule_for_ignores_non_app_methods() -> None:
    assert rule_for("frappe.client.get_count") is None
    assert rule_for("ai_call_center.api.booking.book") is not None


def test_transport_error_is_reported_without_the_url() -> None:
    def transport(request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        raise urllib.error.URLError("secret-host.internal refused")

    client = AcceptanceClient("https://hub.example.test", transport=transport)
    envelope = client.call(PING, http_method="GET", principal=CRED)
    assert envelope.status == "transport-error"
    assert "secret-host" not in envelope.summary()


# --- refusal classification ---------------------------------------------------------------------


def _env(http: int, status: str, code: str | None = None) -> object:
    message = {"status": status, **({"code": code} if code else {})}
    return parse_envelope(http, json.dumps({"message": message}))


@pytest.mark.parametrize(
    ("http", "status", "code", "refused", "classification"),
    [
        (403, "rejected", "forbidden", True, "refused"),
        (403, "rejected", "policy_refused", True, "refused"),
        (401, "rejected", "unauthenticated", False, "other"),
        (400, "rejected", "invalid_request", False, "bad-request"),
        (500, "failed", "internal_error", False, "server-error"),
        (503, "failed", "unavailable", False, "server-error"),
        (404, "rejected", "not_found", False, "other"),
        (200, "ok", None, False, "unexpected-success"),
        (200, "committed", None, False, "unexpected-success"),
    ],
)
def test_only_an_explicit_authorization_refusal_counts_as_refused(
    http: int, status: str, code: str | None, refused: bool, classification: str
) -> None:
    result = classify_refusal(_env(http, status, code))  # type: ignore[arg-type]
    assert result == (refused, classification)


def test_transport_error_and_unparsed_body_are_not_refusals() -> None:
    client = AcceptanceClient("https://hub.example.test", dry_run=True)
    dry = client.call(PING, http_method="GET", principal=CRED)
    assert classify_refusal(dry) == (False, "transport-error")
    assert classify_refusal(parse_envelope(403, "<html>nope</html>")) == (False, "other")


@pytest.mark.parametrize(
    ("http", "refused", "classification"),
    [
        (403, True, "refused"),
        (401, True, "refused"),
        (400, False, "bad-request"),
        (417, False, "other"),
        (500, False, "server-error"),
        (0, False, "transport-error"),
        (200, False, "unexpected-success"),
    ],
)
def test_native_paths_are_refused_only_by_401_or_403(
    http: int, refused: bool, classification: str
) -> None:
    assert classify_native_refusal(http) == (refused, classification)


# --- redirects are never followed ---------------------------------------------------------------


class _Redirecting(urllib.request.BaseHandler):
    """A fake HTTP layer: the first host answers 302 to another host; no socket is opened."""

    handler_order = 100

    def __init__(self, seen: list[tuple[str, str | None]]) -> None:
        self.seen = seen

    def http_open(self, req: urllib.request.Request):  # type: ignore[no-untyped-def]
        self.seen.append((req.full_url, req.get_header("Authorization")))
        headers = email.message_from_string("Location: http://elsewhere.example.test/x\r\n\r\n")
        response = urllib.response.addinfourl(io.BytesIO(b"moved"), headers, req.full_url, code=302)
        response.msg = "Found"  # type: ignore[attr-defined]
        return response


def test_the_default_transport_does_not_follow_a_redirect_or_forward_authorization() -> None:
    seen: list[tuple[str, str | None]] = []
    opener = urllib.request.build_opener(_Redirecting(seen), _NoRedirect)
    send = transport_for_opener(opener)
    request = urllib.request.Request("http://hub.example.test/api/method/x", method="GET")
    request.add_header("Authorization", CRED.authorization_header())
    status, body = send(request, 5.0)
    assert (status, body) == (302, "moved")
    # exactly one request, to the original host: nothing was sent to the Location target
    assert [url for url, _auth in seen] == ["http://hub.example.test/api/method/x"]


def test_the_default_transport_is_built_on_a_handler_that_refuses_every_redirect() -> None:
    handler = _NoRedirect()
    request = urllib.request.Request("http://hub.example.test/a")
    for code in (301, 302, 303, 307, 308):
        assert (
            handler.redirect_request(
                request, io.BytesIO(), code, "x", HTTPMessage(), "http://elsewhere.example.test/"
            )
            is None
        )


@pytest.mark.parametrize("status", [300, 301, 302, 307, 308, 399])
def test_any_3xx_is_a_failure_for_every_call_shape_and_nothing_is_retried(status: int) -> None:
    seen: list[str] = []

    def transport(request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        seen.append(request.full_url)
        return status, ""

    client = AcceptanceClient("https://hub.example.test", transport=transport)
    answer = client.call(PING, http_method="GET", principal=CRED)
    assert answer.status == "transport-error" and not answer.succeeded and answer.http_status == 0
    with pytest.raises(RuntimeError):
        client.get_message("frappe.client.get_value", {"doctype": "Event"}, CRED)
    with pytest.raises(RuntimeError):
        client.get_count("Event", {}, CRED)
    assert client.get_native("/api/resource/Appointment", CRED) == (0, "")
    assert client.post_native("/api/resource/Appointment", {}, CRED) == (0, "")
    assert len(seen) == 5  # one request per call, no follow-up


def test_a_2xx_and_a_4xx_are_still_returned_not_treated_as_redirects() -> None:
    def transport(request: urllib.request.Request, timeout: float) -> tuple[int, str]:
        return 403, json.dumps({"message": {"status": "rejected", "code": "forbidden"}})

    client = AcceptanceClient("https://hub.example.test", transport=transport)
    answer = client.call(PING, http_method="GET", principal=CRED)
    assert answer.http_status == 403 and answer.code == "forbidden"
