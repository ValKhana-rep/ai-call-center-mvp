"""S3-14 Group E: signed-path refusal probes and the delivery-row check for the n8n events webhook.

Stdlib only. The module has pure checks (signing, probe construction, the Group E row check) and
one sender, ``send_probe``, which takes an injected ``Transport``. The ``probe`` command sends two
deliberately refused requests: a bad signature and a stale timestamp. Both must come back 401.

A valid, fresh, correctly signed probe is never sent. n8n would accept it with 202 and run the
router. The ``delivered`` result for ``ticket.resolved`` comes from Frappe's own delivery of a real
resolve, which the Hub-side collector reads and writes to ``rows.json``. This module never reads
the Hub and never reads response bodies. Output is names, counts and statuses only.

The signing code is a re-implementation of the app's signing (the app cannot be imported here). The
test vectors in ``tests/test_acceptance_n8n_live.py`` pin the signing string.

Exit codes: ``probe`` returns 0 when both probes answer 401, 1 when one does not, and 2 for a
usage or setting error. ``check`` returns 0 on PASS, 1 on FAIL (or refused evidence), and 2 for a
refused input file or argument.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from acc_client import Transport, urllib_transport
from acc_config import ALLOW_HTTP_VAR, ENV_FILE_VAR, is_loopback_or_tailnet, parse_env_file
from acc_evidence import (
    LABEL_LIVE,
    STATUS_FAIL,
    STATUS_PASS,
    EvidenceError,
    EvidenceRecord,
    render_markdown,
    validate_records,
    write_bundle,
)

SIGNATURE_VERSION = "v1"  # ai_call_center/delivery.py
DIRECTION_EVENT = "event"
DIRECTION_CALLBACK = "callback"
DIRECTIONS: tuple[str, ...] = (DIRECTION_EVENT, DIRECTION_CALLBACK)
SIGNATURE_HEADER = "X-AI-Signature"
TIMESTAMP_HEADER = "X-AI-Timestamp"
EVENT_ID_HEADER = "X-AI-Event-ID"
ATTEMPT_ID_HEADER = "X-AI-Attempt-ID"
MIN_HMAC_KEY_LENGTH = 32  # delivery.MIN_SECRET_LENGTH
SKEW_SECONDS = 300  # api/automation.SKEW_SECONDS and the n8n router
STALE_OFFSET_SECONDS = SKEW_SECONDS + 60
WEBHOOK_PATH = "/webhook/ai-call-center/events"  # n8n/README.md
EXPECTED_REFUSAL_STATUS = 401
PROBE_KINDS: tuple[str, ...] = ("bad_signature", "stale_timestamp")
TICKET_RESOLVED = "ticket.resolved"
FOLLOWUP_REQUESTED = "followup.requested"
CONSENT_MISSING = "consent_missing"
DELIVERED = "delivered"
DEAD_LETTER = "dead_letter"
LIFECYCLE_EVENT_PREFIX = "call."
TICKET_DOCTYPE = "HD Ticket"
URL_VAR = "ACC_N8N_EVENTS_URL"
HMAC_KEY_VAR = "ACC_N8N_HMAC_KEY"
PROBES_SCHEMA = "acc-n8n-probes/1"
ROWS_SCHEMA = "acc-group-e-rows/1"
CHECK_SCHEMA = "acc-group-e-check/1"
LIVE_TIER = "product-host scripted"
EVENT_NAME_RE = re.compile(r"^[0-9a-f]{64}$")  # api/automation.EVENT_ID_RE
_REVISION_RE = re.compile(r"[0-9a-f]{7,40}")
_STATUS_RE = re.compile(r"[a-z_]{1,32}")
GROUP_E_CHECK_ID = "Group E"
GROUP_E_ELEMENT = "Group E (signed ticket.resolved path)"
GROUP_E_REQUIREMENT = "BUSINESS-ACCEPTANCE-PLAN S3-14; docs/12 section 4.1"
GROUP_E_EXPECTED = (
    "ticket.resolved delivered; bad signature and stale timestamp refused with 401; a follow-up "
    "without consent dead-lettered with consent_missing; no lifecycle rows in AI Event Delivery"
)
GROUP_E_EVIDENCE_LOCATION = "group-e-check.json, n8n-probes.json"
GROUP_E_LIMITATIONS = (
    "Delivery rows are collected Hub-side; the probes reach the n8n webhook only (the Frappe "
    "callback 401 path is covered by auto02 CI tests)."
)
GROUP_E_METHOD = "acc_n8n_live.py check (delivery rows and signed probe statuses)"


@dataclass(frozen=True)
class Probe:
    """One refused request: the body, the headers and the status it must come back with."""

    kind: str
    body: bytes
    headers: dict[str, str]
    expected_status: int


class InputError(ValueError):
    """A rows or probes file is unreadable or not the expected shape. Names the class only."""


def signing_input(direction: str, timestamp: str, body: bytes) -> bytes:
    """The bytes that are signed: ``v1.<direction>.<timestamp>.`` followed by the body."""
    if direction not in DIRECTIONS:
        raise ValueError("unknown signing direction")
    return f"{SIGNATURE_VERSION}.{direction}.{timestamp}.".encode("ascii") + body


def sign(direction: str, hmac_key: str, timestamp: str, body: bytes) -> str:
    """The ``v1=<hex>`` signature for a body, using HMAC-SHA256 over :func:`signing_input`."""
    mac = hmac.new(
        hmac_key.encode("utf-8"),
        signing_input(direction, timestamp, body),
        hashlib.sha256,
    )
    return f"{SIGNATURE_VERSION}={mac.hexdigest()}"


def tamper(signature: str) -> str:
    """The same signature with its last hex character changed ('0' becomes '1', else '0')."""
    flipped = "1" if signature[-1] == "0" else "0"
    return signature[:-1] + flipped


def _iso_utc(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def probe_body(event_id: str, occurred_at: str) -> bytes:
    """A synthetic ``ticket.resolved`` body: compact, sort-keyed JSON with no customer data."""
    payload = {
        "schema_version": 1,
        "event_id": event_id,
        "event_type": TICKET_RESOLVED,
        "occurred_at": occurred_at,
        "metadata": {"status": "Resolved"},
    }
    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")


def build_probe(kind: str, *, hmac_key: str, now: int, event_id: str) -> Probe:
    """Build one refused probe.

    ``bad_signature`` is wrong only in its signature. ``stale_timestamp`` is correctly signed but
    older than the skew window, so a 401 can only come from the timestamp.
    """
    if kind not in PROBE_KINDS:
        raise ValueError("unknown probe kind")
    if len(hmac_key) < MIN_HMAC_KEY_LENGTH:
        raise ValueError("hmac key is too short")
    if not EVENT_NAME_RE.fullmatch(event_id):
        raise ValueError("event id is malformed")
    if not isinstance(now, int) or now <= 0:
        raise ValueError("now must be a positive integer")
    if kind == "bad_signature":
        timestamp = now
        body = probe_body(event_id, _iso_utc(timestamp))
        signature = tamper(sign(DIRECTION_EVENT, hmac_key, str(timestamp), body))
    else:
        timestamp = now - STALE_OFFSET_SECONDS
        body = probe_body(event_id, _iso_utc(timestamp))
        signature = sign(DIRECTION_EVENT, hmac_key, str(timestamp), body)
    headers = {
        "Content-Type": "application/json",
        TIMESTAMP_HEADER: str(timestamp),
        SIGNATURE_HEADER: signature,
        EVENT_ID_HEADER: event_id,
        ATTEMPT_ID_HEADER: secrets.token_hex(16),
    }
    return Probe(
        kind=kind,
        body=body,
        headers=headers,
        expected_status=EXPECTED_REFUSAL_STATUS,
    )


def _url_problem(url: str, *, allow_http: bool) -> str | None:
    """Why the events URL is refused, or ``None``. Never includes the URL itself."""
    if "?" in url or "#" in url:
        return "query or fragment present"
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        _port = parts.port  # raises ValueError when the port is malformed
    except ValueError:
        return "not a URL"
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return "user info present"
    if parts.path != WEBHOOK_PATH:
        return "path is not the events webhook"
    if not host:
        return "host missing"
    if parts.scheme == "https":
        return None
    if parts.scheme == "http" and allow_http and is_loopback_or_tailnet(host):
        return None
    return "scheme refused"


def validate_events_url(url: str, *, allow_http: bool) -> str:
    """Accept the events webhook URL, or raise ``ValueError`` naming ``URL_VAR`` (never the URL)."""
    problem = _url_problem(url, allow_http=allow_http)
    if problem is not None:
        raise ValueError(f"{URL_VAR} is refused: {problem}")
    return url


def send_probe(transport: Transport, url: str, probe: Probe, timeout: float = 10.0) -> int:
    """POST one probe and return the HTTP status. The body is discarded. ``OSError`` gives 0."""
    request = urllib.request.Request(  # noqa: S310
        url,
        data=probe.body,
        method="POST",
        headers=probe.headers,
    )
    try:
        status = transport(request, timeout)[0]
    except OSError:
        return 0
    return status


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _record_name(value: object) -> str:
    if isinstance(value, str) and EVENT_NAME_RE.fullmatch(value):
        return value
    return "invalid"


def _status_text(value: object) -> str:
    if isinstance(value, str) and _STATUS_RE.fullmatch(value):
        return value
    return "invalid"


def _require_names(names: Sequence[str]) -> None:
    if not names:
        raise ValueError("expected names must not be empty")
    for name in names:
        if not isinstance(name, str) or not EVENT_NAME_RE.fullmatch(name):
            raise ValueError("expected name is malformed")


def check_group_e(
    rows: Sequence[Mapping[str, Any]],
    probes: Mapping[str, Any],
    expect_resolved: Sequence[str],
    expect_consent_dead: Sequence[str],
) -> dict[str, Any]:
    """Check the delivery rows and the probe statuses. Scoped to the named rows only.

    ``expect_resolved`` names the ``ticket.resolved`` rows that must be delivered.
    ``expect_consent_dead`` names the ``followup.requested`` rows that must be dead-lettered with
    ``consent_missing``. Any ``call.`` row is a failure. Raises ``ValueError`` for empty or
    malformed expected names.
    """
    _require_names(expect_resolved)
    _require_names(expect_consent_dead)
    failures: list[str] = []
    well_formed: list[Mapping[str, Any]] = []
    malformed = 0
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping) or not all(
            isinstance(row.get(key), str) for key in ("name", "event_type", "delivery_status")
        ):
            failures.append(f"malformed_row:{index}")
            malformed += 1
            continue
        well_formed.append(row)
    lifecycle = 0
    for row in well_formed:
        if str(row["event_type"]).startswith(LIFECYCLE_EVENT_PREFIX):
            lifecycle += 1
            failures.append(f"lifecycle_row:{_record_name(row['name'])}")

    delivered_resolved = 0
    for name in expect_resolved:
        matches = [row for row in well_formed if row["name"] == name]
        if not matches:
            failures.append(f"resolved_row_missing:{name}")
            continue
        if len(matches) > 1:
            failures.append(f"resolved_row_duplicate:{name}")
            continue
        row = matches[0]
        if row["event_type"] != TICKET_RESOLVED:
            failures.append(f"resolved_wrong_type:{name}")
        if row.get("entity_type") != TICKET_DOCTYPE:
            failures.append(f"resolved_wrong_entity:{name}")
        if row["delivery_status"] != DELIVERED:
            failures.append(f"resolved_not_delivered:{_status_text(row['delivery_status'])}:{name}")
        else:
            delivered_resolved += 1

    probes_401 = 0
    for kind in PROBE_KINDS:
        status = probes.get(kind)
        if not _is_int(status):
            failures.append(f"probe_missing:{kind}")
        elif status != EXPECTED_REFUSAL_STATUS:
            failures.append(f"probe_status:{kind}:{status}")
        else:
            probes_401 += 1

    consent_dead = 0
    for name in expect_consent_dead:
        matches = [row for row in well_formed if row["name"] == name]
        if not matches:
            failures.append(f"consent_row_missing:{name}")
            continue
        if len(matches) > 1:
            failures.append(f"consent_row_duplicate:{name}")
            continue
        row = matches[0]
        clean = True
        if row["event_type"] != FOLLOWUP_REQUESTED:
            failures.append(f"consent_wrong_type:{name}")
            clean = False
        if row["delivery_status"] != DEAD_LETTER:
            failures.append(f"consent_not_dead:{_status_text(row['delivery_status'])}:{name}")
            clean = False
        if row.get("last_error") != CONSENT_MISSING:
            failures.append(f"consent_wrong_error:{name}")
            clean = False
        if clean:
            consent_dead += 1

    counts = {
        "rows": len(rows),
        "delivered_resolved": delivered_resolved,
        "probes_401": probes_401,
        "consent_dead": consent_dead,
        "lifecycle": lifecycle,
        "malformed": malformed,
    }
    return {
        "check": GROUP_E_CHECK_ID,
        "status": STATUS_FAIL if failures else STATUS_PASS,
        "failures": sorted(failures),
        "counts": counts,
        "missing": [],
    }


def to_records(result: Mapping[str, Any], tested_revision: str) -> list[EvidenceRecord]:
    """One Group E evidence record. Raises ``EvidenceError`` if the record is not acceptable."""
    counts = result["counts"]
    parts = [f"failures={len(result['failures'])}"]
    parts.extend(f"{key}={value}" for key, value in sorted(counts.items()))
    record = EvidenceRecord(
        element=GROUP_E_ELEMENT,
        requirement=GROUP_E_REQUIREMENT,
        method=GROUP_E_METHOD,
        tested_revision=tested_revision,
        expected=GROUP_E_EXPECTED,
        actual="; ".join(parts),
        evidence_location=GROUP_E_EVIDENCE_LOCATION,
        limitations=GROUP_E_LIMITATIONS,
        label=LABEL_LIVE,
        tier=LIVE_TIER,
        status=result["status"],
    )
    problems = validate_records([record])
    if problems:
        raise EvidenceError("; ".join(problems))
    return [record]


def _load_document(path: Path, schema: str, field: str) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise InputError("file unreadable") from exc
    try:
        data: object = json.loads(text)
    except ValueError as exc:
        raise InputError("file is not valid JSON") from exc
    if not isinstance(data, dict):
        raise InputError("top level is not an object")
    if data.get("schema") != schema:
        raise InputError("schema is not the expected one")
    if field not in data:
        raise InputError(f"{field} field is missing")
    return data


def _run_probe(
    run_dir: Path,
    source: Mapping[str, str],
    send: Transport,
    clock: Callable[[], float],
) -> int:
    settings: dict[str, str] = {}
    env_file = source.get(ENV_FILE_VAR)
    if env_file:
        try:
            settings.update(parse_env_file(Path(env_file).read_text(encoding="utf-8")))
        except OSError:
            print("env file unreadable", file=sys.stderr)
            return 2
    for name in (URL_VAR, HMAC_KEY_VAR, ALLOW_HTTP_VAR):
        if name in source:
            settings[name] = source[name]
    for name in (URL_VAR, HMAC_KEY_VAR):
        if not settings.get(name):
            print(f"missing setting: {name}", file=sys.stderr)
            return 2
    url = settings[URL_VAR]
    hmac_key = settings[HMAC_KEY_VAR]
    try:
        validate_events_url(url, allow_http=settings.get(ALLOW_HTTP_VAR) == "1")
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    now = int(clock())
    results: dict[str, int] = {}
    for kind in PROBE_KINDS:
        try:
            probe = build_probe(kind, hmac_key=hmac_key, now=now, event_id=secrets.token_hex(32))
        except ValueError as exc:
            print(f"probe refused: {exc}", file=sys.stderr)
            return 2
        results[kind] = send_probe(send, url, probe)
    payload = {"schema": PROBES_SCHEMA, "results": results}
    try:
        write_bundle(
            run_dir,
            {"n8n-probes.json": json.dumps(payload, indent=2, sort_keys=True) + "\n"},
            secret_values=[hmac_key, url],
        )
    except EvidenceError as exc:
        print(f"evidence refused: {exc}", file=sys.stderr)
        return 1
    for kind in PROBE_KINDS:
        print(f"{kind} status={results[kind]}")
    all_refused = all(results[kind] == EXPECTED_REFUSAL_STATUS for kind in PROBE_KINDS)
    return 0 if all_refused else 1


def _run_check(args: argparse.Namespace) -> int:
    try:
        rows_doc = _load_document(Path(args.rows), ROWS_SCHEMA, "rows")
        probes_doc = _load_document(Path(args.probes), PROBES_SCHEMA, "results")
    except InputError as exc:
        print(f"input refused: {exc}", file=sys.stderr)
        return 2
    rows = rows_doc["rows"]
    results = probes_doc["results"]
    if not isinstance(rows, list) or not isinstance(results, dict):
        print("input refused: rows or results have the wrong type", file=sys.stderr)
        return 2
    if not _REVISION_RE.fullmatch(args.tested_revision):
        print("input refused: tested revision is malformed", file=sys.stderr)
        return 2
    try:
        result = check_group_e(rows, results, args.expect_resolved, args.expect_consent_dead)
    except ValueError as exc:
        print(f"input refused: {exc}", file=sys.stderr)
        return 2
    try:
        records = to_records(result, args.tested_revision)
        write_bundle(
            Path(args.run_dir),
            {
                "group-e-check.json": json.dumps(
                    {"schema": CHECK_SCHEMA, **result}, indent=2, sort_keys=True
                )
                + "\n",
                "group-e-evidence.md": render_markdown(records, title="S3-14 Group E acceptance"),
            },
        )
    except EvidenceError as exc:
        print(f"evidence refused: {exc}", file=sys.stderr)
        return 1
    print(f"{GROUP_E_CHECK_ID} {result['status']} failures={len(result['failures'])}")
    return 0 if result["status"] == STATUS_PASS else 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="acc_n8n_live.py", description="S3-14 Group E checks")
    commands = parser.add_subparsers(dest="command", required=True)
    probe_cmd = commands.add_parser("probe", help="send the two refused probes")
    probe_cmd.add_argument("--run-dir", type=Path, required=True)
    check_cmd = commands.add_parser("check", help="check delivery rows and probe statuses")
    check_cmd.add_argument("--rows", type=Path, required=True)
    check_cmd.add_argument("--probes", type=Path, required=True)
    check_cmd.add_argument("--expect-resolved", nargs="+", required=True, metavar="NAME")
    check_cmd.add_argument("--expect-consent-dead", nargs="+", required=True, metavar="NAME")
    check_cmd.add_argument("--run-dir", type=Path, required=True)
    check_cmd.add_argument("--tested-revision", required=True)
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    transport: Transport | None = None,
    clock: Callable[[], float] | None = None,
) -> int:
    """Run ``probe`` or ``check``. The keyword arguments inject the environment, transport and clock
    so that tests run with no network and no real environment.
    """
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else 2
    if args.command == "check":
        return _run_check(args)
    source: Mapping[str, str] = os.environ if environ is None else environ
    send: Transport = urllib_transport if transport is None else transport
    timer: Callable[[], float] = time.time if clock is None else clock
    return _run_probe(Path(args.run_dir), source, send, timer)


if __name__ == "__main__":
    sys.exit(main())
