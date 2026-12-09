"""Frappe-boundary checks (FB-NET-01..05, FB-ISO-01, FB-AUTH-01).

Non-destructive boundary checks against the Frappe/ERPNext deployment (note: refused HTTP probes
leave ``AI Action Log`` audit rows, so this script is not strictly zero-write):
- FB-NET-01: MariaDB internal port (3306) is not reachable from the probe vantage.
- FB-NET-02: Redis internal ports (6379, 11000, 12000, 13000) are not reachable.
- FB-NET-03: Backend/socketio internal ports (8000, 9000) are not reachable.
- FB-NET-04: n8n internal port (5678) is not reachable.
- FB-NET-05: Expected ingress port (explicit ``--ingress-port``) is reachable on ``--probe-host``.
- FB-ISO-01: Site/service isolation -- receptionist ``ping`` works, while ``AI Settings``,
  ``System Settings``, and ``User`` native reads are refused (401/403).
- FB-AUTH-01: Auth & role boundary -- unauthenticated requests to ``ping``, ``find_slots``, and
  ``/api/resource/Appointment`` get 401/403; wrong-role receptionist requests to
  ``read_verification_token`` and ``frappe.client.get_count`` get 403/401; disabled
  ``testonly.journal_probe`` (GET) returns 404; ``System Settings.enable_mcp == 0`` and
  authenticated Desk user (``staff``) gets 404 on ``/api/v2/mcp`` (403 is NOT a pass).

Usage::

    python scripts/acceptance/acc_frappe_boundary.py --run-id fb-run \\
        --probe-host 100.100.156.33 --ingress-port 8090 --dry-run
"""

from __future__ import annotations

import argparse
import socket
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from acc_client import AcceptanceClient, ContractError, Transport
from acc_config import ConfigError, Settings, validate_run_id
from acc_docker import DockerRefused, Runner, default_runner, require_demo_site
from acc_envelope import classify_native_refusal, classify_refusal
from acc_evidence import (
    LABEL_LIVE,
    STATUS_FAIL,
    STATUS_PARTIAL,
    STATUS_PASS,
    EvidenceError,
    EvidenceRecord,
)
from acc_flow import FIND_SLOTS, PING, READ_CODE, Outcome, row
from acc_gate_a import (
    aggregate_status,
    load_driver_settings,
    prepare_driver_run,
    write_driver_evidence,
)

TIER = "product-host scripted"
ROLES = ("receptionist", "readback", "staff")
TESTONLY_PROBE_PATH = "/api/method/ai_call_center.api.testonly.journal_probe"

PortProbe = Callable[[str, int, float], bool]


def tcp_port_open(host: str, port: int, timeout: float) -> bool:
    """TCP connect + immediate close."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@dataclass(frozen=True)
class ProbeItem:
    group: str
    name: str
    status: str  # PASS | FAIL | INDETERMINATE | SKIPPED
    detail: str

    @property
    def passed(self) -> bool:
        return self.status == STATUS_PASS


@dataclass
class BoundaryOutcome(Outcome):
    probe_host: str = ""
    ingress_port: int = 0
    control_port: int = 0
    vantage: str = ""
    live_control_ok: bool = False
    items: list[ProbeItem] = field(default_factory=list)


def plan_lines(
    probe_host: str | None = None,
    ingress_port: int | None = None,
    vantage: str | None = None,
) -> list[str]:
    host_s = probe_host or "<--probe-host>"
    port_s = str(ingress_port) if ingress_port is not None else "<--ingress-port>"
    vantage_s = vantage or socket.gethostname()
    return [
        "Frappe-boundary probes: FB-NET-01..05, FB-ISO-01, FB-AUTH-01 (no network in dry-run)",
        f"  vantage: {vantage_s} (single-vantage check), target: {host_s}:{port_s}",
        "  before any call: assert_demo_site in the backend container (unless --skip-docker)",
        f"  live-target control: TCP connect on {host_s}:{port_s} before closed ports count",
        f"  FB-NET-01: TCP connect check on {host_s}:3306 (MariaDB) -> expect closed/filtered",
        f"  FB-NET-02: TCP connect check on {host_s}:6379,11000,12000,13000 -> closed/filtered",
        f"  FB-NET-03: TCP connect check on {host_s}:8000,9000 -> expect closed/filtered",
        f"  FB-NET-04: TCP connect check on {host_s}:5678 (n8n) -> expect closed/filtered",
        f"  FB-NET-05: TCP connect check on {host_s}:{port_s} -> expect reachable",
        "  FB-ISO-01: receptionist ping -> 200 ok; AI Settings, System Settings, User -> 401/403",
        "  FB-AUTH-01: unauth ping/find_slots/Appointment -> 401/403; wrong-role read_code/"
        "get_count -> 403/401; GET testonly.journal_probe -> 404; enable_mcp==0 & Desk /api/v2/mcp"
        " -> 404",
    ]


def _add_item(outcome: BoundaryOutcome, group: str, name: str, status: str, detail: str) -> None:
    outcome.items.append(ProbeItem(group=group, name=name, status=status, detail=detail))
    outcome.check(f"{group}:{name}", status == STATUS_PASS, detail)


def run_boundary_probes(
    client: AcceptanceClient,
    settings: Settings,
    *,
    probe_host: str,
    ingress_port: int,
    control_port: int | None = None,
    vantage: str | None = None,
    timeout: float = 2.0,
    port_probe: PortProbe | None = None,
) -> BoundaryOutcome:
    """Run all Frappe-boundary probes from an explicit host/port/vantage."""
    ctrl_port = control_port if control_port is not None else ingress_port
    outcome = BoundaryOutcome(
        probe_host=probe_host,
        ingress_port=ingress_port,
        control_port=ctrl_port,
        vantage=vantage or socket.gethostname(),
    )
    probe = port_probe or tcp_port_open

    # Live-target control must connect before any "closed" port result counts as PASS.
    control_open = probe(probe_host, ctrl_port, timeout)
    outcome.live_control_ok = control_open

    # FB-NET-01 .. FB-NET-04: internal ports must NOT be reachable (never skip ingress port).
    internal_groups = (
        ("FB-NET-01", "mariadb", (3306,)),
        ("FB-NET-02", "redis", (6379, 11000, 12000, 13000)),
        ("FB-NET-03", "backend-socketio", (8000, 9000)),
        ("FB-NET-04", "n8n", (5678,)),
    )
    for group, label, ports in internal_groups:
        open_ports = [p for p in ports if probe(probe_host, p, timeout)]
        if open_ports:
            _add_item(
                outcome,
                group,
                f"{label} internal ports closed",
                STATUS_FAIL,
                f"checked={list(ports)}, open={open_ports}",
            )
        elif not control_open:
            _add_item(
                outcome,
                group,
                f"{label} internal ports closed",
                "INDETERMINATE",
                f"INDETERMINATE: live-target control {probe_host}:{ctrl_port} did not connect; "
                f"checked={list(ports)}",
            )
        else:
            _add_item(
                outcome,
                group,
                f"{label} internal ports closed",
                STATUS_PASS,
                f"checked={list(ports)}, open=[], live_control={probe_host}:{ctrl_port}",
            )

    # FB-NET-05: expected ingress port IS reachable.
    ingress_open = (
        control_open if ingress_port == ctrl_port else probe(probe_host, ingress_port, timeout)
    )
    _add_item(
        outcome,
        "FB-NET-05",
        "published ingress reachable",
        STATUS_PASS if ingress_open else STATUS_FAIL,
        f"host={probe_host}, port={ingress_port}, reachable={ingress_open}",
    )

    receptionist = settings.credential("receptionist")
    readback = settings.credential("readback")
    staff = settings.credential("staff")

    # FB-ISO-01: positive control + restricted settings/user reads
    ping_env = client.call(PING, http_method="GET", principal=receptionist)
    _add_item(
        outcome,
        "FB-ISO-01",
        "receptionist ping positive control",
        STATUS_PASS if ping_env.succeeded else STATUS_FAIL,
        ping_env.summary(),
    )
    for path in (
        "/api/resource/AI%20Settings",
        "/api/resource/System%20Settings",
        "/api/resource/User",
    ):
        status, _ = client.get_native(path, receptionist)
        refused, cls = classify_native_refusal(status)
        _add_item(
            outcome,
            "FB-ISO-01",
            f"GET {path} refused for receptionist",
            STATUS_PASS if refused else STATUS_FAIL,
            f"http={status} ({cls})",
        )

    # FB-AUTH-01: unauthenticated, wrong-role, testonly GET, and MCP disabled (enable_mcp=0 + 404)
    for path in (
        "/api/method/ai_call_center.api.ping",
        f"/api/method/{FIND_SLOTS}?service_code=consultation&local_date=2026-12-14",
        "/api/resource/Appointment",
    ):
        status, _ = client.get_native(path, None)
        refused, cls = classify_native_refusal(status)
        _add_item(
            outcome,
            "FB-AUTH-01",
            f"unauthenticated GET {path} refused",
            STATUS_PASS if refused else STATUS_FAIL,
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
        "FB-AUTH-01",
        "wrong-role read_verification_token refused",
        STATUS_PASS if wrong_refused else STATUS_FAIL,
        f"{wrong_cls}: {wrong_role_env.summary()}",
    )

    native_count_status, _ = client.get_native(
        "/api/method/frappe.client.get_count?doctype=Appointment", receptionist
    )
    native_refused, native_cls = classify_native_refusal(native_count_status)
    _add_item(
        outcome,
        "FB-AUTH-01",
        "wrong-role frappe.client.get_count refused",
        STATUS_PASS if native_refused else STATUS_FAIL,
        f"http={native_count_status} ({native_cls})",
    )

    testonly_status, _ = client.get_native(TESTONLY_PROBE_PATH, receptionist)
    _add_item(
        outcome,
        "FB-AUTH-01",
        "GET testonly.journal_probe disabled (404)",
        STATUS_PASS if testonly_status == 404 else STATUS_FAIL,
        f"http={testonly_status}",
    )

    sys_settings = row(client, readback, "System Settings", "System Settings", ("enable_mcp",))
    enable_mcp_val = sys_settings.get("enable_mcp") if sys_settings is not None else None
    mcp_cfg_off = sys_settings is not None and enable_mcp_val in (0, False, "0")
    _add_item(
        outcome,
        "FB-AUTH-01",
        "System Settings enable_mcp == 0",
        STATUS_PASS if mcp_cfg_off else STATUS_FAIL,
        f"enable_mcp={enable_mcp_val!r}",
    )

    mcp_status, _ = client.get_native("/api/v2/mcp", staff)
    _add_item(
        outcome,
        "FB-AUTH-01",
        "authenticated Desk user GET /api/v2/mcp returns 404",
        STATUS_PASS if mcp_status == 404 else STATUS_FAIL,
        f"http={mcp_status} (403 is not a pass)",
    )

    outcome.completed = True
    return outcome


def build_records(
    outcome: BoundaryOutcome, evidence_location: str, revision: str
) -> list[EvidenceRecord]:
    groups = (
        "FB-NET-01",
        "FB-NET-02",
        "FB-NET-03",
        "FB-NET-04",
        "FB-NET-05",
        "FB-ISO-01",
        "FB-AUTH-01",
    )
    vantage = outcome.vantage or "unknown"
    limitations = (
        f"Single-vantage probe from {vantage!r} only (cannot prove isolation from other network "
        "vantages); refused HTTP probes leave AI Action Log audit rows"
    )
    records: list[EvidenceRecord] = []
    for grp in groups:
        grp_items = [i for i in outcome.items if i.group == grp]
        summary = "; ".join(f"{i.name}: {i.detail}" for i in grp_items) or "no checks ran"
        if not grp_items or any(i.status == STATUS_FAIL for i in grp_items):
            status = STATUS_FAIL
            missing: tuple[str, ...] = ()
        elif any(i.status in ("INDETERMINATE", "SKIPPED") for i in grp_items):
            status = STATUS_PARTIAL
            missing = tuple(
                f"{i.status}: {i.name} ({i.detail})"
                for i in grp_items
                if i.status in ("INDETERMINATE", "SKIPPED")
            )
        else:
            status = STATUS_PASS
            missing = ()
        records.append(
            EvidenceRecord(
                element=grp,
                requirement=f"Frappe deployment boundary probe {grp}",
                method="TCP port probe with live-target control + HTTP boundary probes",
                tested_revision=revision,
                expected=(
                    "Internal ports closed, ingress reachable, unauthorized/disabled refused"
                ),
                actual=summary,
                evidence_location=evidence_location,
                limitations=limitations,
                label=LABEL_LIVE,
                tier=TIER,
                status=status,
                missing=missing,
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
    parser = argparse.ArgumentParser(description="Frappe-boundary probes driver.")
    parser.add_argument("--run-id", required=True, help="run namespace, e.g. gateA-fb-1")
    parser.add_argument(
        "--probe-host", default=None, help="explicit target host/IP for port checks"
    )
    parser.add_argument(
        "--ingress-port", type=int, default=None, help="explicit expected ingress port"
    )
    parser.add_argument(
        "--control-port",
        type=int,
        default=None,
        help="known-open live-target control port (defaults to --ingress-port)",
    )
    parser.add_argument(
        "--vantage", default=None, help="network vantage hostname/label (defaults to hostname)"
    )
    parser.add_argument("--base-url", default=None, help="override ACC_BASE_URL")
    parser.add_argument(
        "--env-file", default=None, help="path to dotenv file (overrides ACC_ENV_FILE)"
    )
    parser.add_argument("--timeout", type=float, default=2.0, help="TCP probe timeout seconds")
    parser.add_argument(
        "--skip-docker", action="store_true", help="skip docker assert_demo_site precheck"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the plan; no network, no creds"
    )
    args = parser.parse_args(argv)

    try:
        run_id = validate_run_id(args.run_id)
    except (ConfigError, EvidenceError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        print("\n".join(plan_lines(args.probe_host, args.ingress_port, args.vantage)))
        return 0

    if not args.probe_host or args.ingress_port is None:
        print("error: --probe-host and --ingress-port are required for live runs", file=sys.stderr)
        return 2

    try:
        settings = load_driver_settings(ROLES, base_url=args.base_url, env_file=args.env_file)
        run_dir = prepare_driver_run(
            settings, run_id, ("frappe_boundary.md", "frappe_boundary.records.json")
        )
        if not args.skip_docker:
            require_demo_site(runner or default_runner, settings)
    except (ConfigError, EvidenceError, DockerRefused, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    client = AcceptanceClient(settings.base_url, transport=transport)
    try:
        outcome = run_boundary_probes(
            client,
            settings,
            probe_host=args.probe_host,
            ingress_port=args.ingress_port,
            control_port=args.control_port,
            vantage=args.vantage,
            timeout=args.timeout,
            port_probe=port_probe,
        )
    except (RuntimeError, ValueError, ContractError) as exc:
        print(f"error: run stopped on a read failure: {exc}", file=sys.stderr)
        return 1

    revision = settings.deployed_main_sha or "not recorded (set ACC_DEPLOYED_MAIN_SHA)"
    records = build_records(outcome, str(run_dir / "frappe_boundary.md"), revision)
    agg_passed, agg_status = aggregate_status(records)
    return write_driver_evidence(
        run_dir=run_dir,
        run_id=run_id,
        title=f"Frappe boundary run {run_id}",
        md_name="frappe_boundary.md",
        json_name="frappe_boundary.records.json",
        records=records,
        extra_json={
            "run_id": run_id,
            "probe_host": outcome.probe_host,
            "ingress_port": outcome.ingress_port,
            "control_port": outcome.control_port,
            "vantage": outcome.vantage,
            "live_control_ok": outcome.live_control_ok,
            "completed": outcome.completed,
            "status": agg_status,
            "checks": [c.__dict__ for c in outcome.checks],
        },
        settings=settings,
        outcome=outcome,
        passed=bool(outcome.passed and agg_passed),
    )


if __name__ == "__main__":
    raise SystemExit(main())
