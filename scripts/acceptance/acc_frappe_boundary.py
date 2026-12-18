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
  ``testonly.journal_probe`` (GET) returns 404; MCP posture checked per explicit ``--mcp-mode``:
  ``disabled`` (``enable_mcp == 0`` and Desk ``staff`` gets 404 on ``/api/v2/mcp``, 403 fails) or
  ``nod-allowlist`` (``enable_mcp == 1`` and ``receptionist`` is refused 403 on ``/api/v2/mcp``).

Usage::

    python scripts/acceptance/acc_frappe_boundary.py --run-id fb-run \\
        --probe-host 100.100.156.33 --ingress-port 8090 --mcp-mode nod-allowlist --dry-run
"""

from __future__ import annotations

import argparse
import socket
import sys
import urllib.parse
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from acc_client import AcceptanceClient, Transport, resource_path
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
    record_crash,
    run_then_write,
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


def _tcp_connect_with_local_addr(host: str, port: int, timeout: float) -> tuple[bool, str]:
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            addr = sock.getsockname()
            return True, str(addr[0]) if addr else ""
    except OSError:
        return False, ""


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
    observed_vantage: str = ""
    observed_local_addr: str = ""
    mcp_mode: str = ""
    skip_docker: bool = False
    live_control_ok: bool = False
    identity_no_proxy: bool = False  # True only if every HTTP request went direct
    items: list[ProbeItem] = field(default_factory=list)


def plan_lines(
    probe_host: str | None = None,
    ingress_port: int | None = None,
    vantage: str | None = None,
    mcp_mode: str | None = None,
) -> list[str]:
    host_s = probe_host or "<--probe-host>"
    port_s = str(ingress_port) if ingress_port is not None else "<--ingress-port>"
    vantage_s = vantage or "<unset>"
    observed_s = socket.gethostname()
    mode_s = mcp_mode or "<--mcp-mode>"
    return [
        "Frappe-boundary probes: FB-NET-01..05, FB-ISO-01, FB-AUTH-01 (no network in dry-run)",
        f"  operator vantage: {vantage_s}, observed vantage: {observed_s}, "
        f"target: {host_s}:{port_s}, mcp_mode: {mode_s}",
        "  before any call: assert_demo_site in the backend container (unless --skip-docker)",
        f"  endpoint binding + live-target control: {host_s}:{port_s} matches base_url & ping",
        f"  FB-NET-01: TCP connect check on {host_s}:3306 (MariaDB) -> expect closed/filtered",
        f"  FB-NET-02: TCP connect check on {host_s}:6379,11000,12000,13000 -> closed/filtered",
        f"  FB-NET-03: TCP connect check on {host_s}:8000,9000 -> expect closed/filtered",
        f"  FB-NET-04: TCP connect check on {host_s}:5678 (n8n) -> expect closed/filtered",
        f"  FB-NET-05: TCP connect check on {host_s}:{port_s} + Frappe ping -> expect reachable",
        "  FB-ISO-01: receptionist ping -> 200 ok; AI Settings, System Settings, User -> 401/403",
        "  FB-AUTH-01: unauth ping/find_slots/Appointment -> 401/403; wrong-role read_code/"
        f"get_count -> 403/401; GET testonly.journal_probe -> 404; MCP ({mode_s})",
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
    mcp_mode: str,
    control_port: int | None = None,
    vantage: str | None = None,
    timeout: float = 2.0,
    port_probe: PortProbe | None = None,
    skip_docker: bool = False,
    outcome: BoundaryOutcome | None = None,
) -> BoundaryOutcome:
    """Run all Frappe-boundary probes from an explicit host/port/vantage and MCP mode."""
    if mcp_mode not in ("disabled", "nod-allowlist"):
        raise ValueError(f"unsupported mcp_mode: {mcp_mode!r}")
    ctrl_port = control_port if control_port is not None else ingress_port
    outcome = outcome or BoundaryOutcome()
    outcome.probe_host = probe_host
    outcome.ingress_port = ingress_port
    outcome.control_port = ctrl_port
    outcome.vantage = vantage or ""
    outcome.observed_vantage = socket.gethostname()
    outcome.mcp_mode = mcp_mode
    outcome.skip_docker = skip_docker
    probe = port_probe or tcp_port_open
    # Every HTTP request goes direct, so all rows hit the same ingress as the TCP checks.
    client = client.direct()

    parsed_url = urllib.parse.urlsplit(settings.base_url)
    url_host = (parsed_url.hostname or "").lower()
    url_port = parsed_url.port or (443 if parsed_url.scheme == "https" else 80)
    endpoint_bound = url_host == probe_host.lower() and url_port == ingress_port

    receptionist = settings.credential("receptionist")
    readback = settings.credential("readback")
    staff = settings.credential("staff")

    # Frappe identity/health check against base_url (must match probe_host:ingress_port).
    ping_env = client.call(PING, http_method="GET", principal=receptionist)
    ping_route = f"(no_proxy={all(client.sent_no_proxy)})"

    # Live-target control: direct TCP connect to ingress_port MUST succeed before any "closed"
    # internal port counts as PASS (an alternate --control-port alone is not sufficient).
    if port_probe is None:
        ingress_open, local_addr = _tcp_connect_with_local_addr(probe_host, ingress_port, timeout)
        outcome.observed_local_addr = local_addr
    else:
        ingress_open = probe(probe_host, ingress_port, timeout)
    control_open = (
        ingress_open if ctrl_port == ingress_port else probe(probe_host, ctrl_port, timeout)
    )
    outcome.live_control_ok = (
        ingress_open and control_open and endpoint_bound and ping_env.succeeded
    )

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
        elif not endpoint_bound:
            _add_item(
                outcome,
                group,
                f"{label} internal ports closed",
                STATUS_FAIL,
                f"probe target {probe_host}:{ingress_port} does not match Frappe base_url "
                f"{url_host}:{url_port}; checked={list(ports)}",
            )
        elif not ingress_open or not control_open or not ping_env.succeeded:
            _add_item(
                outcome,
                group,
                f"{label} internal ports closed",
                "INDETERMINATE",
                f"INDETERMINATE: live-target control ingress={probe_host}:{ingress_port} "
                f"tcp={ingress_open}, control={probe_host}:{ctrl_port} tcp={control_open}, "
                f"ping={ping_env.succeeded}; checked={list(ports)}",
            )
        else:
            _add_item(
                outcome,
                group,
                f"{label} internal ports closed",
                STATUS_PASS,
                f"checked={list(ports)}, open=[], live_control={probe_host}:{ingress_port}",
            )

    # FB-NET-05: expected ingress port IS reachable and bound to the Frappe deployment.
    _add_item(
        outcome,
        "FB-NET-05",
        "probe target matches Frappe base_url",
        STATUS_PASS if endpoint_bound else STATUS_FAIL,
        f"probe={probe_host}:{ingress_port}, base_url={url_host}:{url_port}",
    )
    _add_item(
        outcome,
        "FB-NET-05",
        "published ingress reachable",
        STATUS_PASS if ingress_open else STATUS_FAIL,
        f"host={probe_host}, port={ingress_port}, reachable={ingress_open}",
    )
    _add_item(
        outcome,
        "FB-NET-05",
        "Frappe identity check (ping) on ingress target",
        STATUS_PASS if (endpoint_bound and ping_env.succeeded) else STATUS_FAIL,
        f"{ping_env.summary()} {ping_route}"
        if endpoint_bound
        else f"unbound target; {ping_env.summary()} {ping_route}",
    )

    # FB-ISO-01: positive control + restricted settings/user reads
    _add_item(
        outcome,
        "FB-ISO-01",
        "receptionist ping positive control",
        STATUS_PASS if ping_env.succeeded else STATUS_FAIL,
        ping_env.summary(),
    )
    for path in (
        resource_path("AI Settings"),
        resource_path("System Settings"),
        resource_path("User"),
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
        f"/api/method/{FIND_SLOTS}?service_code=sunrise-sound-bath&local_date=2026-12-14",
        resource_path("Appointment"),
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
    if mcp_mode == "disabled":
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
    else:
        mcp_cfg_on = sys_settings is not None and enable_mcp_val in (1, True, "1")
        _add_item(
            outcome,
            "FB-AUTH-01",
            "System Settings enable_mcp == 1 (nod-allowlist)",
            STATUS_PASS if mcp_cfg_on else STATUS_FAIL,
            f"enable_mcp={enable_mcp_val!r}",
        )
        mcp_status, _ = client.post_native(
            "/api/v2/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            receptionist,
        )
        _add_item(
            outcome,
            "FB-AUTH-01",
            "AI receptionist POST /api/v2/mcp refused 403 per allowlist",
            STATUS_PASS if mcp_status == 403 else STATUS_FAIL,
            f"http={mcp_status} (expected 403)",
        )

    outcome.identity_no_proxy = bool(client.sent_no_proxy) and all(client.sent_no_proxy)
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
    observed = outcome.observed_vantage or "unknown"
    vantage = outcome.vantage or "(unset)"
    limitation_parts = [
        f"Single-vantage probe from observed={observed!r} (operator label={vantage!r}; cannot "
        "prove isolation from other network vantages)",
        "refused HTTP probes leave AI Action Log audit rows",
    ]
    if outcome.skip_docker:
        limitation_parts.append(
            "--skip-docker was passed (backend container demo-site precheck skipped)"
        )
    if outcome.mcp_mode == "nod-allowlist":
        limitation_parts.append(
            "nod-allowlist mode (enable_mcp=1, docs/12 §2.5): Desk users without a Nod role "
            "are refused every native MCP request by the default-deny gate (I3, "
            "native_mcp_not_permitted; Guest and AI-role callers keep their own earlier paths)"
        )
    limitations = "; ".join(limitation_parts)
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
        if outcome.crash and status == STATUS_PASS:
            status = STATUS_PARTIAL
            missing = ("INDETERMINATE: the run crashed before all probes ran",)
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
        "--vantage", default=None, help="operator network vantage label (recorded separately)"
    )
    parser.add_argument(
        "--mcp-mode",
        choices=("disabled", "nod-allowlist"),
        default=None,
        help="MCP posture to verify (required for live runs; Hub uses nod-allowlist)",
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
        print(
            "\n".join(plan_lines(args.probe_host, args.ingress_port, args.vantage, args.mcp_mode))
        )
        return 0

    if not args.probe_host or args.ingress_port is None or not args.mcp_mode:
        print(
            "error: --probe-host, --ingress-port, and --mcp-mode are required for live runs",
            file=sys.stderr,
        )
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
    outcome = BoundaryOutcome()

    def _run() -> None:
        try:
            run_boundary_probes(
                client,
                settings,
                probe_host=args.probe_host,
                ingress_port=args.ingress_port,
                mcp_mode=args.mcp_mode,
                control_port=args.control_port,
                vantage=args.vantage,
                timeout=args.timeout,
                port_probe=port_probe,
                skip_docker=bool(args.skip_docker),
                outcome=outcome,
            )
        except Exception as exc:
            record_crash(outcome, exc)

    def _write() -> int:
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
                "observed_vantage": outcome.observed_vantage,
                "observed_local_addr": outcome.observed_local_addr,
                "mcp_mode": outcome.mcp_mode,
                "skip_docker": outcome.skip_docker,
                "live_control_ok": outcome.live_control_ok,
                "identity_no_proxy": outcome.identity_no_proxy,
                "completed": outcome.completed,
                "status": agg_status,
                "checks": [c.__dict__ for c in outcome.checks],
            },
            settings=settings,
            outcome=outcome,
            passed=bool(outcome.passed and agg_passed),
        )

    return run_then_write(outcome, _run, _write)


if __name__ == "__main__":
    raise SystemExit(main())
