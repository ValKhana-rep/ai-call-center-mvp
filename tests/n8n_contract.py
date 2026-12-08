"""Offline contract checks for the AUTO-02 chunk e n8n deliverables (not a test module).

Each ``check_*`` function returns a list of violations (empty = conforms), so the tests can prove
both that the committed files conform and that mutated copies are rejected. These checks read the
exported workflow JSON and the Compose file only; they do not run n8n (live proof is on the host).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
ROUTER = ROOT / "n8n" / "workflows" / "ai-call-center-event-router.json"
ERROR_CALLBACK = ROOT / "n8n" / "workflows" / "ai-call-center-error-callback.json"
COMPOSE = ROOT / "deploy" / "compose" / "compose.n8n.yaml"
REGISTER = ROOT / "docs" / "10_UPSTREAM_AND_LICENSE_REGISTER.md"
DOCTYPE = (
    ROOT
    / "apps/ai_call_center/ai_call_center/ai_call_center/doctype"
    / "ai_event_delivery/ai_event_delivery.json"
)

# docs/12 §2 / §4.1 literals
CALLBACK_PATH = "/api/method/ai_call_center.api.automation.delivery_callback"
WEBHOOK_PATH = "ai-call-center/events"
NOTIFY_TYPES = frozenset(
    {
        "ticket.escalated",
        "callback.requested",
        "followup.requested",
        "appointment.booked",
        "appointment.changed",
        "appointment.cancelled",
    }
)
CONSENT_TYPE = "followup.requested"
EXTERNAL_NETWORK = "frappe_default"

ALLOWED_NODE_TYPES = frozenset(
    {
        "n8n-nodes-base.webhook",
        "n8n-nodes-base.if",
        "n8n-nodes-base.extractFromFile",
        "n8n-nodes-base.crypto",
        "n8n-nodes-base.code",
        "n8n-nodes-base.set",
        "n8n-nodes-base.respondToWebhook",
        "n8n-nodes-base.dataTable",
        "n8n-nodes-base.switch",
        "n8n-nodes-base.httpRequest",
        "n8n-nodes-base.errorTrigger",
    }
)
# Messaging / record-writing integrations that must never appear (named for a clear failure).
FORBIDDEN_NODE_TYPES = frozenset(
    {
        "n8n-nodes-base.emailSend",
        "n8n-nodes-base.gmail",
        "n8n-nodes-base.microsoftOutlook",
        "n8n-nodes-base.sendGrid",
        "n8n-nodes-base.mailgun",
        "n8n-nodes-base.twilio",
        "n8n-nodes-base.whatsApp",
        "n8n-nodes-base.slack",
        "n8n-nodes-base.telegram",
        "n8n-nodes-base.discord",
        "n8n-nodes-base.microsoftTeams",
        "n8n-nodes-base.vonage",
        "n8n-nodes-base.erpNext",
    }
)
CREDENTIAL_TYPES = frozenset({"crypto", "httpHeaderAuth"})
SECRET_KEYS = frozenset({"secret", "password", "apikey", "api_key", "token", "privatekey", "data"})
LONG_TOKEN = re.compile(r"[A-Za-z0-9+/=_-]{32,}")
AUTH_PREFIX = re.compile(r"\b(token|bearer|basic)\s+[A-Za-z0-9]", re.IGNORECASE)

Workflow = dict[str, Any]
Edge = tuple[str, int, str]


def load(path: Path) -> Workflow:
    data: Workflow = json.loads(path.read_text(encoding="utf-8"))
    return data


def doctype_event_types() -> list[str]:
    doc = json.loads(DOCTYPE.read_text(encoding="utf-8"))
    field = next(f for f in doc["fields"] if f["fieldname"] == "event_type")
    return [t for t in str(field["options"]).split("\n") if t]


# --- graph helpers --------------------------------------------------------------------------------


def nodes(wf: Workflow, kind: str | None = None) -> list[dict[str, Any]]:
    return [n for n in wf.get("nodes", []) if kind is None or n.get("type") == kind]


def node(wf: Workflow, name: str) -> dict[str, Any] | None:
    return next((n for n in wf.get("nodes", []) if n.get("name") == name), None)


def edges(wf: Workflow) -> list[Edge]:
    out: list[Edge] = []
    for src, kinds in wf.get("connections", {}).items():
        for index, targets in enumerate(kinds.get("main", [])):
            for target in targets or []:
                out.append((src, index, target["node"]))
    return out


def targets(wf: Workflow, src: str, output: int) -> list[str]:
    return [d for s, i, d in edges(wf) if s == src and i == output]


def reachable(wf: Workflow, start: str, *, without: frozenset[str] = frozenset()) -> set[str]:
    seen: set[str] = set()
    stack = [start]
    graph = edges(wf)
    while stack:
        current = stack.pop()
        if current in seen or current in without:
            continue
        seen.add(current)
        stack.extend(dst for src, _i, dst in graph if src == current)
    return seen


def paths(wf: Workflow, start: str, goal: str) -> Iterator[list[Edge]]:
    """Every acyclic path from ``start`` to ``goal`` as a list of edges."""
    graph = edges(wf)

    def walk(current: str, trail: list[Edge], visited: set[str]) -> Iterator[list[Edge]]:
        if current == goal:
            yield trail
            return
        for edge in graph:
            if edge[0] == current and edge[2] not in visited:
                yield from walk(edge[2], [*trail, edge], visited | {edge[2]})

    yield from walk(start, [], {start})


def text(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def response_code(n: dict[str, Any]) -> Any:
    return n.get("parameters", {}).get("options", {}).get("responseCode")


def _leaves(value: Any, key: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _leaves(v, str(k))
    elif isinstance(value, list):
        for v in value:
            yield from _leaves(v, key)
    else:
        yield key, value


def _token_like(key: str, value: str) -> bool:
    """A long key-like literal (letters AND digits, no spaces); node/condition ids are exempt."""
    return (
        key != "id"
        and bool(LONG_TOKEN.fullmatch(value))
        and bool(re.search(r"[0-9]", value))
        and bool(re.search(r"[A-Za-z]", value))
    )


def _gate(wf: Workflow, needle: str) -> str | None:
    for n in nodes(wf, "n8n-nodes-base.if"):
        if needle in text(n.get("parameters", {}).get("conditions")):
            return str(n["name"])
    return None


# --- workflow checks ------------------------------------------------------------------------------


def check_no_secrets(wf: Workflow) -> list[str]:
    errors: list[str] = []
    if wf.get("pinData"):
        errors.append("pinData must be empty (no captured payloads)")
    for n in nodes(wf):
        for ctype, ref in (n.get("credentials") or {}).items():
            if ctype not in CREDENTIAL_TYPES:
                errors.append(f"{n['name']}: unexpected credential type {ctype}")
            if not isinstance(ref, dict) or set(ref) - {"id", "name"} or not ref.get("name"):
                errors.append(f"{n['name']}: credential {ctype} must be a reference (id/name only)")
        for key, value in _leaves(n.get("parameters", {})):
            if key.lower() in SECRET_KEYS:
                errors.append(f"{n['name']}: inline secret-like parameter {key!r}")
            if isinstance(value, str) and (_token_like(key, value) or AUTH_PREFIX.search(value)):
                errors.append(f"{n['name']}: credential-like literal in parameter {key!r}")
        for header in n.get("parameters", {}).get("headerParameters", {}).get("parameters", []):
            if str(header.get("name", "")).lower() in ("authorization", "cookie", "x-api-key"):
                errors.append(f"{n['name']}: inline {header['name']} header (use a credential)")
    return errors


def check_node_types(wf: Workflow, *, max_code_nodes: int) -> list[str]:
    errors: list[str] = []
    for n in nodes(wf):
        kind = n.get("type")
        if kind in FORBIDDEN_NODE_TYPES:
            errors.append(f"{n['name']}: forbidden node type {kind}")
        elif kind not in ALLOWED_NODE_TYPES:
            errors.append(f"{n['name']}: node type {kind} is not allow-listed")
    if len(nodes(wf, "n8n-nodes-base.code")) > max_code_nodes:
        errors.append(f"more than {max_code_nodes} Code node(s)")
    return errors


def check_webhook(wf: Workflow) -> list[str]:
    hooks = nodes(wf, "n8n-nodes-base.webhook")
    if len(hooks) != 1:
        return ["exactly one Webhook node required"]
    p = hooks[0].get("parameters", {})
    errors = []
    if p.get("httpMethod") != "POST":
        errors.append("webhook must accept POST only")
    if p.get("path") != WEBHOOK_PATH:
        errors.append(f"webhook path must be {WEBHOOK_PATH}")
    if p.get("responseMode") != "responseNode":
        errors.append("webhook must answer from a Respond to Webhook node (responseNode)")
    if p.get("options", {}).get("rawBody") is not True:
        errors.append("webhook must keep the raw body (options.rawBody true)")
    return errors


def check_authentication_before_accept(wf: Workflow) -> list[str]:
    """Header/timestamp validation, the HMAC, the constant-time comparison and the body check
    (``event_type`` present, ``schema_version`` 1, no ``outcome`` key, ``event_id`` equal to
    ``X-AI-Event-ID``) precede the 202; every failure
    answers 401 (or 400 for the body check); no side-effect node is reachable without the 202."""
    errors: list[str] = []
    hook = nodes(wf, "n8n-nodes-base.webhook")
    responders = nodes(wf, "n8n-nodes-base.respondToWebhook")
    accepts = [n["name"] for n in responders if response_code(n) == 202]
    rejects = {n["name"] for n in responders if response_code(n) in (400, 401)}
    headers = _gate(wf, "x-ai-timestamp")
    signature = _gate(wf, "signatureValid")
    body = _gate(wf, "event_type")
    if not hook or len(accepts) != 1 or not rejects or not headers or not signature or not body:
        return [
            "webhook, one 202 response, a 401 response, header, signature and body gates required"
        ]
    body_text = text(node(wf, body))
    for needle in (
        "event_type",
        "b.schema_version === 1",
        "!('outcome' in b)",
        "x-ai-event-id",
        "b.event_id ===",
    ):
        if needle not in body_text:
            errors.append(f"the body gate must check {needle}")
    header_text = text(node(wf, headers))
    for needle in ("x-ai-signature", "x-ai-attempt-id", "<= 300"):
        if needle not in header_text:
            errors.append(f"header validation must check {needle}")
    start, accept = str(hook[0]["name"]), accepts[0]
    code = {n["name"] for n in nodes(wf, "n8n-nodes-base.code") if "timingSafeEqual" in text(n)}
    hmac = {n["name"] for n in nodes(wf, "n8n-nodes-base.crypto")}
    found = False
    for trail in paths(wf, start, accept):
        found = True
        taken = {(s, i) for s, i, _d in trail}
        visited = {d for _s, _i, d in trail}
        if (headers, 0) not in taken:
            errors.append("a path to the 202 bypasses the header/timestamp gate's true branch")
        if (signature, 0) not in taken:
            errors.append("a path to the 202 bypasses the signature gate's true branch")
        if (body, 0) not in taken:
            errors.append("a path to the 202 bypasses the body gate's true branch")
        if not visited & code or not visited & hmac:
            errors.append("a path to the 202 skips the HMAC or the constant-time comparison")
    if not found:
        errors.append("the 202 response is not reachable from the webhook")
    for gate in (headers, signature, body):
        failure = set(targets(wf, gate, 1))
        if not failure or not failure <= rejects:
            errors.append(f"{gate}: the false branch must answer 401 only")
    side_effects = {
        n["name"]
        for n in nodes(wf)
        if n.get("type") in ("n8n-nodes-base.dataTable", "n8n-nodes-base.httpRequest")
    }
    early = reachable(wf, start, without=frozenset({accept})) & side_effects
    if early:
        errors.append(f"side effects reachable before the 202: {sorted(early)}")
    return errors


def check_signature_comparison(wf: Workflow) -> list[str]:
    errors: list[str] = []
    code = nodes(wf, "n8n-nodes-base.code")
    if len(code) != 1:
        return ["exactly one Code node (the constant-time comparison) is required"]
    js = str(code[0].get("parameters", {}).get("jsCode", ""))
    if "require('crypto')" not in js or "timingSafeEqual(" not in js:
        errors.append("the Code node must use crypto.timingSafeEqual")
    if "expected.length === presented.length" not in js:
        errors.append("the Code node must compare lengths before timingSafeEqual")
    if re.search(r"secret|credential", js, re.IGNORECASE) or len(js.strip().splitlines()) > 8:
        errors.append("the Code node must stay minimal and never see the secret")
    for n in nodes(wf, "n8n-nodes-base.crypto"):
        p = n.get("parameters", {})
        if (p.get("action"), p.get("type"), p.get("encoding")) != ("hmac", "SHA256", "hex"):
            errors.append(f"{n['name']}: must be HMAC-SHA256 hex")
        if "crypto" not in (n.get("credentials") or {}):
            errors.append(f"{n['name']}: the key must come from the crypto credential (hmacSecret)")
        # Direction-specific signing strings (docs/12 §4.1): what verifies inbound events is never
        # what signs callbacks, so a captured callback cannot be replayed into this webhook.
        prefix = "v1.callback." if "$json.callbackBody" in str(p.get("value", "")) else "v1.event."
        if not str(p.get("value", "")).startswith(f"={{{{ '{prefix}' + "):
            errors.append(f"{n['name']}: the signing string must start with '{prefix}'")
    return errors


def check_event_switch(wf: Workflow, event_types: list[str]) -> list[str]:
    switches = nodes(wf, "n8n-nodes-base.switch")
    if len(switches) != 1:
        return ["exactly one Switch node required"]
    sw = switches[0]
    rules = sw.get("parameters", {}).get("rules", {}).get("values", [])
    conditions = [c for r in rules for c in r.get("conditions", {}).get("conditions", [])]
    routed = [c.get("rightValue") for c in conditions]
    errors = []
    if sorted(routed) != sorted(event_types) or len(conditions) != len(rules):
        errors.append(f"switch rules {sorted(routed)} != DocType event types {sorted(event_types)}")
    for c in conditions:
        exact = c.get("operator", {}).get("operation") == "equals"
        if ".event.event_type" not in str(c.get("leftValue")) or not exact:
            errors.append("every rule must be an exact match on event.event_type")
    if sw.get("parameters", {}).get("options", {}).get("fallbackOutput") != "extra":
        errors.append("switch needs a fallback output")
    fallback = [node(wf, d) for d in targets(wf, sw["name"], len(rules))]
    first = fallback[0] if len(fallback) == 1 else None
    if (
        not first
        or "unknown_event_type" not in text(first)
        or "permanent_failure" not in text(first)
    ):
        errors.append("the fallback must report permanent_failure unknown_event_type")
    return errors


def check_routing_and_consent(wf: Workflow, event_types: list[str]) -> list[str]:
    errors: list[str] = []
    sw = nodes(wf, "n8n-nodes-base.switch")
    notify = [
        n["name"]
        for n in nodes(wf, "n8n-nodes-base.dataTable")
        if "simulated_notifications" in text(n)
    ]
    if len(sw) != 1 or len(notify) != 1:
        return ["one Switch and exactly one simulated-notification Data Table node required"]
    name = sw[0]["name"]
    rules = sw[0].get("parameters", {}).get("rules", {}).get("values", [])
    consent = _gate(wf, "metadata?.consent === true")
    for index, rule in enumerate(rules):
        event_type = rule.get("outputKey")
        if event_type not in event_types:
            continue
        starts = targets(wf, name, index)
        reach: set[str] = set()
        for start in starts:
            reach |= reachable(wf, start)
        if event_type in NOTIFY_TYPES and notify[0] not in reach:
            errors.append(f"{event_type} must write a simulated notification")
        if event_type not in NOTIFY_TYPES and notify[0] in reach:
            errors.append(f"{event_type} must acknowledge only")
        if event_type != CONSENT_TYPE:
            continue
        if not consent or starts != [consent]:
            errors.append("followup.requested must go through the consent check first")
            continue
        false_reach: set[str] = set()
        for start in targets(wf, consent, 1):
            false_reach |= reachable(wf, start)
        if targets(wf, consent, 0) != notify or notify[0] in false_reach:
            errors.append("only consent === true may reach the simulated notification")
    if consent and [s for s, _i, d in edges(wf) if d == consent] != [name]:
        errors.append("the consent check must only be fed by the followup.requested route")
    return errors


def check_callbacks(wf: Workflow, *, outcome: str | None = None) -> list[str]:
    errors: list[str] = []
    requests = nodes(wf, "n8n-nodes-base.httpRequest")
    if not requests:
        return ["a signed callback HTTP Request node is required"]
    for n in requests:
        p = n.get("parameters", {})
        label = n["name"]
        if p.get("method") != "POST" or not str(p.get("url", "")).endswith(CALLBACK_PATH):
            errors.append(f"{label}: must POST to {CALLBACK_PATH}")
        if (p.get("contentType"), p.get("rawContentType")) != ("raw", "application/json"):
            errors.append(f"{label}: body must be raw application/json")
        if p.get("body") != "={{ $json.callbackBody }}":
            errors.append(f"{label}: body must be exactly the signed callbackBody string")
        redirect = p.get("options", {}).get("redirect", {}).get("redirect", {})
        if redirect.get("followRedirects") is not False:
            errors.append(f"{label}: redirects must be disabled")
        auth = (p.get("authentication"), p.get("genericAuthType"))
        if auth != ("genericCredentialType", "httpHeaderAuth") or "httpHeaderAuth" not in (
            n.get("credentials") or {}
        ):
            errors.append(f"{label}: the API key must come from the httpHeaderAuth credential")
        names = {h.get("name") for h in p.get("headerParameters", {}).get("parameters", [])}
        if names != {"X-AI-Timestamp", "X-AI-Signature"}:
            errors.append(f"{label}: must send exactly X-AI-Timestamp and X-AI-Signature")
        tries = n.get("maxTries")
        if n.get("retryOnFail") is not True or not isinstance(tries, int) or not 1 < tries <= 5:
            errors.append(f"{label}: retries must be enabled and bounded (2-5 tries)")
        if not p.get("options", {}).get("timeout"):
            errors.append(f"{label}: a request timeout is required")
        feeders = [node(wf, s) for s, _i, d in edges(wf) if d == label]
        signer = feeders[0] if len(feeders) == 1 else None
        if (
            not signer
            or signer.get("type") != "n8n-nodes-base.crypto"
            or "$json.callbackBody" not in str(signer.get("parameters", {}).get("value"))
        ):
            errors.append(f"{label}: must be fed by the HMAC over the same callbackBody")
        elif not str(signer.get("parameters", {}).get("value", "")).startswith(
            "={{ 'v1.callback.' + "
        ):
            errors.append(
                f"{label}: the callback must be signed with the 'v1.callback.' signing string"
            )
    if outcome is not None and f"outcome: '{outcome}'" not in text(wf):
        errors.append(f"callback must report outcome {outcome}")
    return errors


def check_router(wf: Workflow, event_types: list[str]) -> list[str]:
    return [
        *check_no_secrets(wf),
        *check_node_types(wf, max_code_nodes=1),
        *check_webhook(wf),
        *check_authentication_before_accept(wf),
        *check_signature_comparison(wf),
        *check_event_switch(wf, event_types),
        *check_routing_and_consent(wf, event_types),
        *check_callbacks(wf),
    ]


def check_error_workflow(wf: Workflow) -> list[str]:
    errors = [*check_no_secrets(wf), *check_node_types(wf, max_code_nodes=0)]
    errors += check_callbacks(wf, outcome="retryable_failure")
    triggers = nodes(wf, "n8n-nodes-base.errorTrigger")
    lookups = [n for n in nodes(wf, "n8n-nodes-base.dataTable") if "$json.execution.id" in text(n)]
    if len(triggers) != 1 or len(lookups) != 1:
        errors.append("Error Trigger and one lookup by execution id are required")
    elif targets(wf, triggers[0]["name"], 0) != [lookups[0]["name"]]:
        errors.append("the Error Trigger must feed the execution lookup")
    return errors


# --- compose (a minimal block reader for this one file; no YAML dependency) ---


def compose_block(source: str, *keys: str) -> list[str]:
    """Stripped lines nested under the key path ``keys`` (indentation-based), comments dropped."""
    lines = [ln for ln in source.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    start, indent = 0, -1
    for key in keys:
        if start >= len(lines):
            return []
        child = len(lines[start]) - len(lines[start].lstrip())  # direct children's indentation
        for index in range(start, len(lines)):
            line = lines[index]
            depth = len(line) - len(line.lstrip())
            if depth <= indent:
                return []
            if depth == child and line.strip() == f"{key}:":
                start, indent = index + 1, depth
                break
        else:
            return []
    block = []
    for line in lines[start:]:
        if len(line) - len(line.lstrip()) <= indent:
            break
        block.append(line.strip())
    return block


def registered_n8n_image() -> str:
    match = re.search(r"`(n8nio/n8n:[^`]+)`", REGISTER.read_text(encoding="utf-8"))
    return match.group(1) if match else ""


def check_compose(source: str, *, image: str) -> list[str]:
    errors: list[str] = []
    service = compose_block(source, "services", "n8n")
    if "@sha256:" not in image or f"image: {image}" not in service:
        errors.append("n8n image must equal the digest-pinned docs/10 value")
    ports = compose_block(source, "services", "n8n", "ports")
    if not ports or any(not p.strip("- \"'").startswith("127.0.0.1:") for p in ports):
        errors.append("every published port must bind 127.0.0.1 only")
    if compose_block(source, "services", "n8n", "networks") != ["- frappe"]:
        errors.append("n8n must join only the external Frappe network")
    network = compose_block(source, "networks", "frappe")
    if sorted(network) != sorted([f"name: {EXTERNAL_NETWORK}", "external: true"]):
        errors.append(f"network 'frappe' must be the external {EXTERNAL_NETWORK}")
    env = compose_block(source, "services", "n8n", "environment")
    required = {
        "- N8N_ENCRYPTION_KEY=${N8N_ENCRYPTION_KEY:?N8N_ENCRYPTION_KEY must be set}",
        "- NODE_FUNCTION_ALLOW_BUILTIN=crypto",
        "- EXECUTIONS_DATA_PRUNE=true",
    }
    errors.extend(f"environment must contain {entry}" for entry in sorted(required - set(env)))
    if not any(e.startswith("- WEBHOOK_URL=") for e in env):
        errors.append("environment must set WEBHOOK_URL")
    if not any(e.startswith("- EXECUTIONS_DATA_MAX_AGE=") for e in env):
        errors.append("environment must bound execution age")
    healthcheck = compose_block(source, "services", "n8n", "healthcheck")
    if not any(e.startswith("test:") for e in healthcheck):
        errors.append("a healthcheck is required")
    return errors
