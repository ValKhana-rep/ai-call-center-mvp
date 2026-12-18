"""AUTO-02 chunk e: offline contract tests for the n8n workflow exports and compose.n8n.yaml.

These prove the committed FILES conform (and that mutated copies are rejected). They do not run n8n:
import, activation, execution and the E2E-13/E2E-23/E2E-36 live proofs are host steps
(n8n/README.md).
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

import pytest

from tests import n8n_contract as c

Mutation = Callable[[dict[str, Any]], None]


@pytest.fixture(scope="module")
def router() -> dict[str, Any]:
    return c.load(c.ROUTER)


@pytest.fixture(scope="module")
def error_wf() -> dict[str, Any]:
    return c.load(c.ERROR_CALLBACK)


@pytest.fixture(scope="module")
def event_types() -> list[str]:
    return c.doctype_event_types()


def named(wf: dict[str, Any], name: str) -> dict[str, Any]:
    found = c.node(wf, name)
    assert found is not None, name
    return found


def relink(wf: dict[str, Any], src: str, output: int, dst: str) -> None:
    outputs = wf["connections"].setdefault(src, {"main": []})["main"]
    while len(outputs) <= output:
        outputs.append([])
    outputs[output] = [{"node": dst, "type": "main", "index": 0}]


def add_node(wf: dict[str, Any], name: str, kind: str, **params: Any) -> None:
    wf["nodes"].append(
        {"name": name, "type": kind, "typeVersion": 1, "position": [0, 0], "parameters": params}
    )


def rule_index(wf: dict[str, Any], event_type: str) -> int:
    rules = named(wf, "Route event type")["parameters"]["rules"]["values"]
    return [r["outputKey"] for r in rules].index(event_type)


# --- the committed files conform ---


def test_doctype_lists_the_eleven_docs12_event_types(event_types: list[str]) -> None:
    assert len(event_types) == 11  # S1-10 C5: interaction.completed removed
    assert set(event_types) >= c.NOTIFY_TYPES


def test_router_conforms(router: dict[str, Any], event_types: list[str]) -> None:
    assert c.check_router(router, event_types) == []


def test_error_workflow_conforms(error_wf: dict[str, Any]) -> None:
    assert c.check_error_workflow(error_wf) == []


def test_router_names_the_error_workflow(router: dict[str, Any], error_wf: dict[str, Any]) -> None:
    assert router["settings"]["errorWorkflow"] == error_wf["id"]
    assert router["active"] is False
    assert error_wf["active"] is False  # activated on the host only


def test_switch_routes_exactly_the_doctype_event_types(
    router: dict[str, Any], event_types: list[str]
) -> None:
    rules = named(router, "Route event type")["parameters"]["rules"]["values"]
    assert [r["outputKey"] for r in rules] == event_types


def test_compose_conforms() -> None:
    source = c.COMPOSE.read_text(encoding="utf-8")
    assert c.registered_n8n_image().startswith("n8nio/n8n:2.48.4@sha256:63bdcf")
    assert c.check_compose(source, image=c.registered_n8n_image()) == []


def test_no_workflow_references_the_undefined_cryptoapi_credential() -> None:
    # n8n-nodes-base 2.48.4 defines the Crypto credential as "crypto" (field hmacSecret);
    # "cryptoApi" is not a credential type, so a binding to it would never resolve.
    for path in sorted((c.ROOT / "n8n" / "workflows").glob("*.json")):
        assert "cryptoApi" not in path.read_text(encoding="utf-8"), path.name


def test_deploy_readme_names_the_external_network() -> None:
    readme = (c.ROOT / "deploy" / "README.md").read_text(encoding="utf-8")
    assert "docker network inspect frappe_default" in readme
    assert c.EXTERNAL_NETWORK == "frappe_default"


# --- mutated workflow copies are rejected ---


def _crypto_secret(wf: dict[str, Any]) -> None:
    named(wf, "Compute HMAC")["parameters"]["secret"] = "synthetic-not-a-secret"  # noqa: S105


def _crypto_wrong_credential(wf: dict[str, Any]) -> None:
    named(wf, "Compute HMAC")["credentials"] = {"cryptoApi": {"id": "x", "name": "x"}}


def _auth_header(wf: dict[str, Any]) -> None:
    params = named(wf, "Send callback")["parameters"]["headerParameters"]["parameters"]
    params.append({"name": "Authorization", "value": "={{ $json.key }}"})


def _inline_credential(wf: dict[str, Any]) -> None:
    named(wf, "Send callback")["credentials"]["httpHeaderAuth"]["data"] = {"value": "x"}


def _token_literal(wf: dict[str, Any]) -> None:
    named(wf, "Build callback")["parameters"]["note"] = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7"


def _raw_body_off(wf: dict[str, Any]) -> None:
    named(wf, "Webhook")["parameters"]["options"]["rawBody"] = False


def _respond_immediately(wf: dict[str, Any]) -> None:
    named(wf, "Webhook")["parameters"]["responseMode"] = "onReceived"


def _skip_header_gate(wf: dict[str, Any]) -> None:
    relink(wf, "Webhook", 0, "Raw body text")


def _header_false_accepts(wf: dict[str, Any]) -> None:
    relink(wf, "Validate headers", 1, "Parse event")


def _signature_false_accepts(wf: dict[str, Any]) -> None:
    relink(wf, "Signature valid?", 1, "Parse event")


def _body_false_accepts(wf: dict[str, Any]) -> None:
    relink(wf, "Body matches headers?", 1, "Parse event")


def _body_gate_skipped(wf: dict[str, Any]) -> None:
    relink(wf, "Signature valid?", 0, "Parse event")


def _body_gate_ignores_header(wf: dict[str, Any]) -> None:
    condition = named(wf, "Body matches headers?")["parameters"]["conditions"]["conditions"][0]
    condition["leftValue"] = condition["leftValue"].replace(
        " && b.event_id === $('Webhook').item.json.headers['x-ai-event-id']", ""
    )


def _body_gate_ignores_event_type(wf: dict[str, Any]) -> None:
    condition = named(wf, "Body matches headers?")["parameters"]["conditions"]["conditions"][0]
    condition["leftValue"] = condition["leftValue"].replace(
        "typeof b.event_type === 'string' && b.event_type !== '' && ", ""
    )
    assert "typeof b.event_type" not in condition["leftValue"]


def _body_gate_ignores_schema_version(wf: dict[str, Any]) -> None:
    condition = named(wf, "Body matches headers?")["parameters"]["conditions"]["conditions"][0]
    condition["leftValue"] = condition["leftValue"].replace(" && b.schema_version === 1", "")
    assert "schema_version" not in condition["leftValue"]


def _body_gate_accepts_outcome(wf: dict[str, Any]) -> None:
    condition = named(wf, "Body matches headers?")["parameters"]["conditions"]["conditions"][0]
    condition["leftValue"] = condition["leftValue"].replace(" && !('outcome' in b)", "")
    assert "outcome" not in condition["leftValue"]


def _verify_with_callback_string(wf: dict[str, Any]) -> None:
    node_ = named(wf, "Compute HMAC")["parameters"]
    node_["value"] = node_["value"].replace("'v1.event.'", "'v1.callback.'")


def _sign_with_event_string(wf: dict[str, Any]) -> None:
    node_ = named(wf, "Sign callback")["parameters"]
    node_["value"] = node_["value"].replace("'v1.callback.'", "'v1.event.'")


def _sign_with_shared_string(wf: dict[str, Any]) -> None:
    node_ = named(wf, "Sign callback")["parameters"]
    node_["value"] = node_["value"].replace("'v1.callback.'", "'v1.'")


def _no_skew_window(wf: dict[str, Any]) -> None:
    conditions = named(wf, "Validate headers")["parameters"]["conditions"]["conditions"]
    conditions[:] = [x for x in conditions if "<= 300" not in x["leftValue"]]


def _side_effect_before_accept(wf: dict[str, Any]) -> None:
    relink(wf, "Parse event", 0, "Record execution")


def _plain_comparison(wf: dict[str, Any]) -> None:
    named(wf, "Compare signature")["parameters"]["jsCode"] = (
        "return { json: { signatureValid: $json.expectedSignature === $json.presented } };"
    )


def _second_code_node(wf: dict[str, Any]) -> None:
    add_node(wf, "Extra code", "n8n-nodes-base.code", jsCode="return $input.all();")


def _email_node(wf: dict[str, Any]) -> None:
    add_node(wf, "Send mail", "n8n-nodes-base.emailSend", toEmail="x@example.test")


def _erpnext_node(wf: dict[str, Any]) -> None:
    add_node(wf, "Write ticket", "n8n-nodes-base.erpNext", resource="document")


def _drop_rule(wf: dict[str, Any]) -> None:
    named(wf, "Route event type")["parameters"]["rules"]["values"].pop()


def _extra_rule(wf: dict[str, Any]) -> None:
    rules = named(wf, "Route event type")["parameters"]["rules"]["values"]
    extra = copy.deepcopy(rules[0])
    extra["conditions"]["conditions"][0]["rightValue"] = "ticket.deleted"
    extra["outputKey"] = "ticket.deleted"
    rules.append(extra)


def _no_fallback(wf: dict[str, Any]) -> None:
    named(wf, "Route event type")["parameters"]["options"].pop("fallbackOutput")


def _fallback_delivers(wf: dict[str, Any]) -> None:
    fallback = len(named(wf, "Route event type")["parameters"]["rules"]["values"])
    relink(wf, "Route event type", fallback, "Outcome delivered")


def _bypass_consent(wf: dict[str, Any]) -> None:
    relink(wf, "Route event type", rule_index(wf, "followup.requested"), "Simulated notification")


def _weak_consent(wf: dict[str, Any]) -> None:
    condition = named(wf, "Consent recorded?")["parameters"]["conditions"]["conditions"][0]
    condition["leftValue"] = "={{ $('Parse event').item.json.event.metadata?.consent != null }}"


def _no_consent_notifies(wf: dict[str, Any]) -> None:
    relink(wf, "Consent recorded?", 1, "Simulated notification")


def _ack_type_notifies(wf: dict[str, Any]) -> None:
    relink(wf, "Route event type", rule_index(wf, "ticket.resolved"), "Simulated notification")


def _callback_url(wf: dict[str, Any]) -> None:
    named(wf, "Send callback")["parameters"]["url"] = "http://frontend:8080/api/resource/HD Ticket"


def _callback_redirects(wf: dict[str, Any]) -> None:
    options = named(wf, "Send callback")["parameters"]["options"]
    options["redirect"]["redirect"]["followRedirects"] = True


def _callback_json_body(wf: dict[str, Any]) -> None:
    params = named(wf, "Send callback")["parameters"]
    params["contentType"] = "json"
    params["body"] = "={{ JSON.parse($json.callbackBody) }}"


def _callback_unbounded_retries(wf: dict[str, Any]) -> None:
    named(wf, "Send callback")["maxTries"] = 50


def _callback_unsigned(wf: dict[str, Any]) -> None:
    relink(wf, "Build callback", 0, "Send callback")


ROUTER_MUTATIONS: dict[str, Mutation] = {
    "inline crypto secret": _crypto_secret,
    "HMAC key bound to cryptoApi": _crypto_wrong_credential,
    "inline Authorization header": _auth_header,
    "inline credential data": _inline_credential,
    "token-like literal": _token_literal,
    "raw body disabled": _raw_body_off,
    "respond before validation": _respond_immediately,
    "header gate skipped": _skip_header_gate,
    "header gate false branch accepts": _header_false_accepts,
    "signature gate false branch accepts": _signature_false_accepts,
    "body gate false branch accepts": _body_false_accepts,
    "body gate skipped": _body_gate_skipped,
    "body gate ignores X-AI-Event-ID": _body_gate_ignores_header,
    "body gate ignores event_type": _body_gate_ignores_event_type,
    "body gate ignores schema_version": _body_gate_ignores_schema_version,
    "body gate accepts a callback-shaped body (outcome key)": _body_gate_accepts_outcome,
    "event verification uses the callback string": _verify_with_callback_string,
    "callback signed with the event string": _sign_with_event_string,
    "callback signed with the shared v1. string": _sign_with_shared_string,
    "no 300 s skew window": _no_skew_window,
    "side effect before the 202": _side_effect_before_accept,
    "non-constant-time comparison": _plain_comparison,
    "second Code node": _second_code_node,
    "e-mail node": _email_node,
    "ERPNext write node": _erpnext_node,
    "event type missing from the switch": _drop_rule,
    "event type not in the DocType": _extra_rule,
    "no fallback output": _no_fallback,
    "fallback reports delivered": _fallback_delivers,
    "follow-up bypasses consent": _bypass_consent,
    "consent not strictly true": _weak_consent,
    "no-consent branch notifies": _no_consent_notifies,
    "acknowledge-only type notifies": _ack_type_notifies,
    "callback to a non-canonical URL": _callback_url,
    "callback follows redirects": _callback_redirects,
    "callback body re-serialized": _callback_json_body,
    "unbounded callback retries": _callback_unbounded_retries,
    "callback not signed over its body": _callback_unsigned,
}


@pytest.mark.parametrize("mutation", ROUTER_MUTATIONS.values(), ids=ROUTER_MUTATIONS.keys())
def test_mutated_router_is_rejected(
    router: dict[str, Any], event_types: list[str], mutation: Mutation
) -> None:
    mutated = copy.deepcopy(router)
    mutation(mutated)
    assert c.check_router(mutated, event_types) != []


def _error_outcome(wf: dict[str, Any]) -> None:
    body = named(wf, "Build callback")["parameters"]["assignments"]["assignments"][1]
    body["value"] = body["value"].replace("retryable_failure", "delivered")


def _error_no_lookup(wf: dict[str, Any]) -> None:
    relink(wf, "Error Trigger", 0, "Build callback")


def _error_code_node(wf: dict[str, Any]) -> None:
    add_node(wf, "Format", "n8n-nodes-base.code", jsCode="return $input.all();")


def _error_signed_with_event_string(wf: dict[str, Any]) -> None:
    _sign_with_event_string(wf)


ERROR_MUTATIONS: dict[str, Mutation] = {
    "signed with the event string": _error_signed_with_event_string,
    "reports delivered": _error_outcome,
    "no execution lookup": _error_no_lookup,
    "Code node": _error_code_node,
    "redirects": _callback_redirects,
    "inline Authorization header": _auth_header,
}


@pytest.mark.parametrize("mutation", ERROR_MUTATIONS.values(), ids=ERROR_MUTATIONS.keys())
def test_mutated_error_workflow_is_rejected(error_wf: dict[str, Any], mutation: Mutation) -> None:
    mutated = copy.deepcopy(error_wf)
    mutation(mutated)
    assert c.check_error_workflow(mutated) != []


# --- mutated compose copies are rejected ---

COMPOSE_MUTATIONS: dict[str, tuple[str, str]] = {
    "all interfaces": ('"127.0.0.1:${N8N_PORT:-5678}:5678"', '"0.0.0.0:${N8N_PORT:-5678}:5678"'),
    "implicit interface": ('"127.0.0.1:${N8N_PORT:-5678}:5678"', '"${N8N_PORT:-5678}:5678"'),
    "other digest": ("@sha256:63bdcf", "@sha256:00bdcf"),
    "other tag": ("n8nio/n8n:2.48.4@", "n8nio/n8n:2.48.5@"),
    "encryption key optional": (
        "${N8N_ENCRYPTION_KEY:?N8N_ENCRYPTION_KEY must be set}",
        "${N8N_ENCRYPTION_KEY:-}",
    ),
    "network not external": ("    external: true\n", ""),
    "other network": ("name: frappe_default", "name: n8n_default"),
    "every builtin allowed": (
        "NODE_FUNCTION_ALLOW_BUILTIN=crypto",
        "NODE_FUNCTION_ALLOW_BUILTIN=*",
    ),
    "no pruning": ("EXECUTIONS_DATA_PRUNE=true", "EXECUTIONS_DATA_PRUNE=false"),
    "no healthcheck": ("    healthcheck:\n", "    x-healthcheck:\n"),
    "no webhook url": ("- WEBHOOK_URL=", "- X_WEBHOOK_URL="),
}


@pytest.mark.parametrize("change", COMPOSE_MUTATIONS.values(), ids=COMPOSE_MUTATIONS.keys())
def test_mutated_compose_is_rejected(change: tuple[str, str]) -> None:
    source = c.COMPOSE.read_text(encoding="utf-8")
    old, new = change
    assert old in source
    assert c.check_compose(source.replace(old, new), image=c.registered_n8n_image()) != []
