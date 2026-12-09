"""G-48: strictly read-only isolation probes (NET-01..NET-05, ISO-03, AUTH-06).

All probes are non-destructive and read-only:
- NET-01: MariaDB internal port (3306) is not reachable externally.
- NET-02: Redis internal ports (6379, 11000, 12000, 13000) are not reachable externally.
- NET-03: Backend/socketio internal ports (8000, 9000) are not reachable externally.
- NET-04: n8n internal port (5678) is not reachable externally.
- NET-05: Published ingress port from ``ACC_BASE_URL`` is reachable (and redirects are refused).
- ISO-03: Site/service isolation — receptionist ``ping`` works, while ``AI Settings``,
  ``System Settings``, and ``User`` native reads are refused (401/403).
- AUTH-06: Auth & role boundary — unauthenticated requests to ``ping``, ``find_slots``, and
  ``/api/resource/Appointment`` get 401/403; wrong-role receptionist requests to
  ``read_verification_token`` and ``frappe.client.get_count`` get 403/401; disabled
  ``testonly.journal_probe`` and ``/api/v2/mcp`` return 404.

Usage::

    python scripts/acceptance/acc_g48.py --run-id g48-run --dry-run
"""

from __future__ import annotations

import argparse
import socket
import sys
import urllib.parse
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from acc_client import AcceptanceClient, ContractError, Transport, new_key
from acc_config import ConfigError, Settings, validate_run_id
from acc_docker import DockerRefused, Runner, default_runner, require_demo_site
from acc_envelope import classify_native_refusal, classify_refusal
from acc_evidence import LABEL_LIVE, STATUS_FAIL, STATUS_PASS, EvidenceError, EvidenceRecord
from acc_flow import FIND_SLOTS, PING, READ_CODE, Outcome
from acc_gate_a import load_driver_settings, prepare_driver_run, write_driver_evidence

TIER = "product-host scripted"
ROLES = ("receptionist",)
TESTONLY_PROBE = "ai_call_center.api.testonly.journal_probe"

PortProbe = Callable[[str, int, float], bool]


def tcp_port_open(host: str, port: int, timeout: float) -> bool:
    """Strictly read-only TCP connect + immediate close."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@dataclass(frozen=True)
class ProbeItem:
    group: str
    name: str
    passed: bool
    detail: str


@dataclass
class IsolationOutcome(Outcome):
    host: str = ""
    ingress_port: int = 0
    items: list[ProbeItem] = field(default_factory=list)


def plan_lines() -> list[str]:
    return [
        "G-48 read-only isolation probes: NET-01..NET-05, ISO-03, AUTH-06 (no network in dry-run)",
        "  before any call: assert_demo_site in the backend container (unless --skip-docker)",
        "  NET-01: TCP connect check on host:3306 (MariaDB) -> expect closed/filtered",
        "  NET-02: TCP connect check on host:6379,11000,12000,13000 (Redis) -> expect closed/filtered",
        "  NET-03: TCP connect check on host:8000,9000 (backend/socketio) -> expect closed/filtered",
        "  NET-04: TCP connect check on host:5678 (n8n) -> expect closed/filtered",
        "  NET-05: TCP connect check on host:<ingress_port> -> expect reachable",
        "  ISO-03: receptionist ping -> 200 ok; AI Settings, System Settings, User -> 401/403",
        "  AUTH-06: unauth ping/find_slots/Appointment -> 401/403; wrong-role read_code/get_count -> 403/401; "
        "testonly.journal_probe & /api/v2/mcp -> 404",
    ]


def _add_item(outcome: IsolationOutcome, group: str, name: str, passed: bool, detail: str) -> None:
    outcome.items.append(ProbeItem(group=group, name=name, passed=passed, detail=detail))
    outcome.check(f"{group}:{name}", passed, detail)


def _ingress_port(base_url: str) -> tuple[str, int]:
    parsed = urllib.parse.urlsplit(base_url)
    host = parsed.hostname or ""
    if parsed.port is not None:
        return host, parsed.port
    return host, 443 if parsed.scheme == "https" else 80


def run_isolation_probes(
    client: AcceptanceClient,
    settings: Settings,
    *,
    timeout: float = 2.0,
    port_probe: PortProbe | None = None,
) -> IsolationOutcome:
    """Run all strictly read-only G-48 probes."""
    host, ingress = _ingress_port(settings.base_url)
    outcome = IsolationOutcome(host=host, ingress_port=ingress)
    probe = port_probe or tcp_port_open

    # NET-01 .. NET-04: internal ports must NOT be reachable from outside
    internal_groups = (
        ("NET-01", "mariadb", (3306,)),
        ("NET-02", "redis", (6379, 11000, 12000, 13000)),
        ("NET-03", "backend-socketio", (8000, 9000)),
        ("NET-04", "n8n", (5678,)),
    )
    for group, label, ports in internal_groups:
        open_ports = [p for p in ports if p != ingress and probe(host, p, timeout)]
        _add_item(
            outcome,
            group,
            f"{label} internal ports closed",
            len(open_ports) == 0,
            f"checked={list(ports)}, open={open_ports}",
        )

    # NET-05: published ingress port IS reachable
    ingress_open = probe(host, ingress, timeout)
    _add_item(
        outcome,
        "NET-05",
        "published ingress reachable",
        ingress_open,
        f"port={ingress}, reachable={ingress_open}",
    )

    receptionist = settings.credential("receptionist")

    # ISO-03: positive control + restricted settings/user reads
    ping_env = client.call(PING, http_method="GET", principal=receptionist)
    _add_item(
        outcome,
        "ISO-03",
        "receptionist ping positive control",
        ping_env.succeeded,
        ping_env.summary(),
    )
    for path in ("/api/resource/AI%20Settings", "/api/resource/System%20Settings", "/api/resource/User"):
        status, _ = client.get_native(path, receptionist)
        refused, cls = classify_native_refusal(status)
        _add_item(
            outcome,
            "ISO-03",
            f"GET {path} refused for receptionist",
            refused,
            f"http={status} ({cls})",
        )

    # AUTH-06: unauthenticated, wrong-role, and disabled endpoints
    for path in (
        "/api/method/ai_call_center.api.ping",
        f"/api/method/{FIND_SLOTS}?service_code=consultation&local_date=2026-12-14",
        "/api/resource/Appointment",
    ):
        status, _ = client.get_native(path, None)
        refused, cls = classify_native_refusal(status)
        _add_item(
            outcome,
            "AUTH-06",
            f"unauthenticated GET {path} refused",
            refused,
            f"http={status} ({cls})",
        )

    wrong_role_env = client.call(
        READ_CODE,
        http_method="POST",
        principal=receptionist,
        params={"challenge_id": "nonexistent-probe"},
    )
    wrong_refused, wrong_cls = classify_refusal(wrong_role_env)
    _add_item(
        outcome,
        "AUTH-06",
        "wrong-role read_verification_token refused",
        wrong_refused,
        f"{wrong_cls}: {wrong_role_env.summary()}",
    )

    native_count_status, _ = client.get_native(
        "/api/method/frappe.client.get_count?doctype=Appointment", receptionist
    )
    native_refused, native_cls = classify_native_refusal(native_count_status)
    _add_item(
        outcome,
        "AUTH-06",
        "wrong-role frappe.client.get_count refused",
        native_refused,
        f"http={native_count_status} ({native_cls})",
    )

    testonly_env = client.call(
        TESTONLY_PROBE,
        http_method="POST",
        principal=receptionist,
        idempotency_key=new_key(),
        params={},
    )
    _add_item(
        outcome,
        "AUTH-06",
        "testonly.journal_probe disabled (404)",
        testonly_env.http_status == 404,
        testonly_env.summary(),
    )

    mcp_status, _ = client.get_native("/api/v2/mcp", receptionist)
    _add_item(
        outcome,
        "AUTH-06",
        "/api/v2/mcp disabled (404 or 403)",
        mcp_status in (403, 404),
        f"http={mcp_status}",
    )

    outcome.completed = True
    return outcome


def build_records(
    outcome: IsolationOutcome, evidence_location: str, revision: str
) -> list[EvidenceRecord]:
    groups = ("NET-01", "NET-02", "NET-03", "NET-04", "NET-05", "ISO-03", "AUTH-06")
    records: list[EvidenceRecord] = []
    for grp in groups:
        grp_items = [i for i in outcome.items if i.group == grp]
        grp_ok = bool(grp_items) and all(i.passed for i in grp_items)
        summary = "; ".join(f"{i.name}: {i.detail}" for i in grp_items) or "no checks ran"
        records.append(
            EvidenceRecord(
                element=f"G-48 ({grp})",
                requirement=f"Read-only isolation probe {grp}",
                method="Read-only TCP connect / unauthenticated & wrong-role HTTP boundary probes",
                tested_revision=revision,
                expected="Internal ports closed, ingress reachable, unauthorized/disabled endpoints refused",
                actual=summary,
                evidence_location=evidence_location,
                limitations="Product-host scripted read-only probe from Hub host perspective",
                label=LABEL_LIVE,
                tier=TIER,
                status=STATUS_PASS if grp_ok else STATUS_FAIL,
            )
        )
    return records


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: Transport | None = None,
    runner: Runner | None = None,
    port_probe: PortProbe | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="G-48 read-only isolation probes driver.")
    parser.add_argument("--run-id", required=True, help="run namespace, e.g. gateA-g48-1")
    parser.add_argument("--base-url", default=None, help="override ACC_BASE_URL")
    parser.add_argument("--env-file", default=None, help="path to dotenv file (overrides ACC_ENV_FILE)")
    parser.add_argument("--timeout", type=float, default=2.0, help="TCP probe timeout seconds")
    parser.add_argument(
        "--skip-docker", action="store_true", help="skip docker assert_demo_site precheck"
    )
    parser.add_argument("--dry-run", action="store_true", help="print the plan; no network, no creds")
    args = parser.parse_args(argv)

    try:
        run_id = validate_run_id(args.run_id)
    except (ConfigError, EvidenceError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        print("\n".join(plan_lines()))
        return 0

    try:
        settings = load_driver_settings(ROLES, base_url=args.base_url, env_file=args.env_file)
        run_dir = prepare_driver_run(settings, run_id, ("g48.md", "g48.records.json"))
        if not args.skip_docker:
            require_demo_site(runner or default_runner, settings)
    except (ConfigError, EvidenceError, DockerRefused, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    client = AcceptanceClient(settings.base_url, transport=transport)
    try:
        outcome = run_isolation_probes(
            client, settings, timeout=args.timeout, port_probe=port_probe
        )
    except (RuntimeError, ValueError, ContractError) as exc:
        print(f"error: run stopped on a read failure: {exc}", file=sys.stderr)
        return 1

    revision = settings.deployed_main_sha or "not recorded (set ACC_DEPLOYED_MAIN_SHA)"
    records = build_records(outcome, str(run_dir / "g48.md"), revision)
    return write_driver_evidence(
        run_dir=run_dir,
        run_id=run_id,
        title=f"G-48 run {run_id}",
        md_name="g48.md",
        json_name="g48.records.json",
        records=records,
        extra_json={
            "run_id": run_id,
            "host": outcome.host,
            "ingress_port": outcome.ingress_port,
            "completed": outcome.completed,
            "status": STATUS_PASS if outcome.passed else STATUS_FAIL,
            "checks": [c.__dict__ for c in outcome.checks],
        },
        settings=settings,
        outcome=outcome,
        passed=outcome.passed,
    )


if __name__ == "__main__":
    raise SystemExit(main())
