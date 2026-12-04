"""Environment manifest and health evidence (the register row ``NFR-09``; docs/08 evidence bundle).

Collects, for one run namespace:

* revisions: the deployed ``main`` SHA and the ``agent`` SHA as the operator records them (env vars,
  because the host is the only place the deployed value can be read), the local checkout HEAD
  (labelled
  as local, not as deployed), and the pinned component versions from ``deploy/pins.json``;
* configuration readable through the read-only identity: ``System Settings.time_zone``,
``enable_mcp``
  and the number of outgoing Email Accounts (the outbound-mail control);
* health: the receptionist ``ping`` and ``docker stats`` memory of EVERY running container on the
  host (``docker stats`` has no project filter, so this is not limited to the Compose project; only
  container names and memory/CPU figures are recorded).

It never reads site configuration files: ``bench show-config`` can expose secrets (docs/15) and
``bench get-config`` does not exist on the pinned Frappe 16.56.0. ``developer_mode``,
``allow_tests``,
``mute_emails`` and the scheduler state are therefore NOT collected here; they are evidenced by the
same-run host refresh postcheck (the operator's evidence of that run), and the row lists them as not
proven. Nod and n8n versions are not pinned in ``deploy/pins.json``, so they are not recorded.

Before any credential is sent the site must prove it is the marked, allowlisted demo site (see
``acc_docker.require_demo_site``).

The NFR-09 row states the truth: a failed health read (ping, docker stats, host memory) or a failed
configuration read is reported as ``FAIL`` and exits 1; otherwise the row is ``PARTIAL`` and lists
every item that was not collected. It is never reported as a full pass while items are missing.

Nothing is written unless ``--run-id`` is given. The bundle goes to ``<evidence root>/<run-id>/``.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from acc_client import AcceptanceClient, Transport
from acc_config import (
    ENV_FILE_VAR,
    ConfigError,
    Credential,
    Settings,
    load_settings,
    validate_docker_name,
    validate_run_id,
)
from acc_docker import DockerRefused, require_demo_site
from acc_evidence import (
    LABEL_LIVE,
    STATUS_FAIL,
    STATUS_PARTIAL,
    STATUS_PASS,
    EvidenceError,
    EvidenceRecord,
    prepare_run_dir,
    render_json,
    render_markdown,
    validate_records,
    write_bundle,
)

TIER = "product-host scripted"
ROLES = ("receptionist", "readback")
PING = "ai_call_center.api.ping"
# Not read by this script (no ``bench get-config`` on pinned Frappe 16.56.0; no config dump). The
# operator's same-run host refresh postcheck evidences them.
NOT_COLLECTED = (
    "developer_mode (host refresh postcheck evidence of the same run)",
    "allow_tests (host refresh postcheck evidence of the same run)",
    "mute_emails (host refresh postcheck evidence of the same run)",
    "scheduler state (host refresh postcheck evidence of the same run)",
    "enable_frappe_logger",
    "server_script_enabled",
)
NOT_PINNED = ("n8n", "Nod (per instance)", "LiveKit agents (agent/ uv lock)")
PINNED_NAMES = ("frappe", "erpnext", "helpdesk", "crm", "telephony")
# The ``System Settings`` fields this script requests. Only these are kept from the answer: an
# unexpected extra field (a misconfigured read identity, a changed endpoint) is never recorded.
SETTINGS_FIELDS = ("time_zone", "enable_mcp")

Capture = Callable[[list[str], float], tuple[int, str]]


def default_capture(argv: list[str], timeout: float) -> tuple[int, str]:
    """Run one command without a shell and return (exit code, stdout). Missing tools give 127."""
    try:
        completed = subprocess.run(  # noqa: S603 - argv list, no shell
            argv, check=False, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        return 124, ""
    except FileNotFoundError:
        return 127, ""
    return completed.returncode, completed.stdout


def pinned_components(pins_text: str) -> dict[str, dict[str, str]]:
    """Read name, version and commit for the pinned sources. Skip unknown or bad entries."""
    try:
        data: object = json.loads(pins_text)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    sources = data.get("sources")
    if not isinstance(sources, list):
        return {}
    found: dict[str, dict[str, str]] = {}
    for entry in sources:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if isinstance(name, str) and name in PINNED_NAMES:
            found[name] = {
                "version": str(entry.get("version", "")),
                "commit_sha": str(entry.get("commit_sha", "")),
            }
    bench = data.get("bench")
    if isinstance(bench, dict) and isinstance(bench.get("version"), str):
        found["bench"] = {"version": str(bench["version"]), "commit_sha": ""}
    return found


def parse_docker_stats(text: str) -> list[dict[str, str]]:
    """Parse ``docker stats --format '{{.Name}}|{{.MemUsage}}|{{.CPUPerc}}'`` lines."""
    rows: list[dict[str, str]] = []
    for line in text.splitlines():
        parts = line.split("|")
        if len(parts) != 3:
            continue
        name, mem, cpu = (part.strip() for part in parts)
        if name:
            rows.append({"container": name, "memory": mem, "cpu": cpu})
    return rows


def collect(
    client: AcceptanceClient,
    settings: Settings,
    repo_root: Path,
    capture: Capture,
) -> dict[str, object]:
    """Gather the manifest. Each entry records its own source or why it is missing.

    ``manifest["summary"]`` counts items collected OK, failed, and not collected. Not-collected
    items (including ``UNSUPPORTED`` / ``NOT APPLICABLE`` ones) are never counted as passes.
    """
    receptionist = settings.credential("receptionist")
    readback = settings.credential("readback")
    manifest: dict[str, object] = {}
    ok: list[str] = []
    failed: list[str] = []
    skipped: list[str] = []

    manifest["revisions"] = {
        "deployed_main_sha": settings.deployed_main_sha
        or "not recorded (set ACC_DEPLOYED_MAIN_SHA)",
        "agent_sha": settings.agent_sha or "not recorded (set ACC_AGENT_SHA)",
        "local_checkout_head": _local_head(repo_root, capture),
    }

    (ok if settings.deployed_main_sha else skipped).append("deployed_main_sha")
    (ok if settings.agent_sha else skipped).append("agent_sha")

    pins_path = repo_root / "deploy" / "pins.json"
    pins = pinned_components(pins_path.read_text(encoding="utf-8")) if pins_path.exists() else {}
    manifest["pinned_components"] = pins or "deploy/pins.json not readable"
    (ok if pins else failed).append("pinned_components")
    manifest["not_pinned_in_repo"] = list(NOT_PINNED)

    configuration = _configuration(client, readback)
    manifest["configuration"] = configuration
    for name, value in configuration.items():
        bad = isinstance(value, str) and value.startswith("not recorded")
        (failed if bad else ok).append(name)

    uncollected = list(NOT_COLLECTED)
    skipped.extend(uncollected)
    manifest["not_collected_by_script"] = uncollected

    ping = client.call(PING, http_method="GET", principal=receptionist)
    manifest["service_health"] = {"ping": ping.summary(), "ok": ping.succeeded}
    (ok if ping.succeeded else failed).append("service_health.ping")
    code, stats = capture(
        ["docker", "stats", "--no-stream", "--format", "{{.Name}}|{{.MemUsage}}|{{.CPUPerc}}"], 60.0
    )
    rows = parse_docker_stats(stats) if code == 0 else []
    manifest["container_memory"] = rows if code == 0 else f"not collected (docker exit={code})"
    (ok if code == 0 and rows else failed).append("container_memory")
    free_code, free_out = capture(["free", "-m"], 15.0)
    manifest["host_memory_mib"] = (
        free_out.strip() if free_code == 0 else f"not collected (exit={free_code})"
    )
    (ok if free_code == 0 else failed).append("host_memory_mib")
    manifest["summary"] = {
        "collected_ok": sorted(ok),
        "failed": sorted(failed),
        "not_collected": sorted(skipped),
    }
    return manifest


def _local_head(repo_root: Path, capture: Capture) -> str:
    code, out = capture(["git", "-C", str(repo_root), "rev-parse", "HEAD"], 15.0)
    head = out.strip()
    if code == 0 and len(head) == 40:
        return f"{head} (local checkout; not verified as deployed)"
    return "not recorded (git unavailable)"


def _configuration(client: AcceptanceClient, readback: Credential) -> dict[str, object]:
    """Read the settings the read-only identity may see. Failures are recorded, not raised."""
    result: dict[str, object] = {}
    try:
        message = client.get_message(
            "frappe.client.get_value",
            {
                "doctype": "System Settings",
                "fieldname": list(SETTINGS_FIELDS),
                "filters": "System Settings",
            },
            readback,
        )
        kept = (
            {name: message[name] for name in SETTINGS_FIELDS if name in message}
            if isinstance(message, dict)
            else {}
        )
        result["system_settings"] = kept or "not recorded"
    except (RuntimeError, ValueError) as exc:
        result["system_settings"] = f"not recorded ({exc})"
    try:
        result["outgoing_email_accounts_enabled"] = client.get_count(
            "Email Account", {"enable_outgoing": 1}, readback
        )
    except (RuntimeError, ValueError) as exc:
        result["outgoing_email_accounts_enabled"] = f"not recorded ({exc})"
    return result


def health_failures(manifest: dict[str, object]) -> list[str]:
    """Names of items that were read and failed. Not-collected items are not failures here."""
    summary = manifest.get("summary")
    failed = summary.get("failed") if isinstance(summary, dict) else None
    return [str(item) for item in failed] if isinstance(failed, list) else ["summary missing"]


def build_records(manifest: dict[str, object], location: str) -> list[EvidenceRecord]:
    """One register row for the environment manifest (NFR-09). It reports failures as failures."""
    revisions = manifest.get("revisions")
    deployed = revisions.get("deployed_main_sha") if isinstance(revisions, dict) else "unknown"
    raw_summary = manifest.get("summary")
    summary = raw_summary if isinstance(raw_summary, dict) else {}
    collected = summary.get("collected_ok")
    skipped = summary.get("not_collected")
    ok_count = len(collected) if isinstance(collected, list) else 0
    skipped_count = (len(skipped) if isinstance(skipped, list) else 0) + len(NOT_PINNED)
    failures = health_failures(manifest)
    not_proven = (
        *(str(item) for item in (skipped if isinstance(skipped, list) else [])),
        *NOT_PINNED,
    )
    if failures:
        status = STATUS_FAIL
        actual = (
            f"Collected with FAILURES: {', '.join(failures)}; {ok_count} items collected, "
            f"{skipped_count} not collected or not recorded (not counted as passes)"
        )
    else:
        status = STATUS_PARTIAL if not_proven else STATUS_PASS
        actual = (
            f"{ok_count} items collected, no failures; {skipped_count} not collected or not "
            "recorded (not counted as passes)"
        )
    return [
        EvidenceRecord(
            element="NFR-09 (environment manifest)",
            requirement="Environment manifest, capacity and reset evidence",
            method="Scripted manifest: revisions, pinned versions, config, health, memory",
            tested_revision=str(deployed),
            expected="Manifest records revisions, pinned versions, configuration and memory",
            actual=actual,
            evidence_location=location,
            limitations=(
                "developer_mode, allow_tests, mute_emails and the scheduler are not read here: "
                "bench get-config does not exist on pinned Frappe 16.56.0 and bench show-config "
                "can expose secrets. They are evidenced by the same-run host refresh postcheck. "
                "Nod and n8n are not pinned in the repo. Local checkout HEAD is not the deployed "
                "revision."
            ),
            label=LABEL_LIVE,
            tier=TIER,
            status=status,
            missing=() if status in (STATUS_FAIL, STATUS_PASS) else not_proven,
        )
    ]


def main(
    argv: list[str] | None = None,
    *,
    transport: Transport | None = None,
    capture: Capture | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        description="Collect the environment manifest and health evidence."
    )
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--dry-run", action="store_true", help="print what would be collected")
    args = parser.parse_args(argv)
    try:
        run_id = validate_run_id(args.run_id)
    except (ConfigError, EvidenceError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.dry_run:
        print("\n".join(_plan(run_id)))
        return 0
    try:
        env_file = os.environ.get(ENV_FILE_VAR)
        env_text = Path(env_file).read_text(encoding="utf-8") if env_file else None
        settings = load_settings(os.environ, env_file_text=env_text, roles=ROLES)
        names = ("manifest.json", "collect.md", "collect.records.json")
        run_dir = prepare_run_dir(settings.evidence_root / run_id, names)
        validate_docker_name(settings.site, "ACC_SITE")
        require_demo_site(capture or default_capture, settings)  # before any credential is sent
    except (ConfigError, EvidenceError, DockerRefused, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    client = AcceptanceClient(settings.base_url, transport=transport)
    manifest = collect(client, settings, args.repo, capture or default_capture)
    records = build_records(manifest, str(run_dir / "collect.md"))
    problems = validate_records(records)
    if problems:
        print("error: " + "; ".join(problems), file=sys.stderr)
        return 2
    manifest_json = json.dumps(manifest, indent=2, sort_keys=True, default=str) + "\n"
    files = {
        "manifest.json": manifest_json,
        "collect.md": render_markdown(records, title=f"Environment manifest {run_id}"),
        "collect.records.json": render_json(records, {"run_id": run_id}),
    }
    secrets = [value for cred in settings.credentials.values() for value in cred.secret_values()]
    try:
        write_bundle(run_dir, files, secret_values=secrets)
    except EvidenceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    failures = health_failures(manifest)
    print(
        json.dumps(
            {
                "run_id": run_id,
                "written": sorted(files),
                "failures": failures,
                "status": records[0].status,
                "not_proven": list(records[0].missing),
            }
        )
    )
    return 1 if failures else 0


def _plan(run_id: str) -> list[str]:
    return [
        f"collect manifest for run {run_id} (no network or docker calls in dry-run)",
        "  revisions: ACC_DEPLOYED_MAIN_SHA, ACC_AGENT_SHA, local checkout HEAD",
        "  pins: deploy/pins.json (frappe, erpnext, crm, telephony, helpdesk, bench)",
        "  configuration: System Settings time_zone, enable_mcp; outgoing Email Accounts",
        "  health: receptionist ping; docker stats; host free -m",
        "  before any credential: the site must be the marked, allowlisted demo site "
        "(seeding.assert_demo_site via bench execute in the backend container)",
        "  not collected by script (no bench get-config on Frappe 16.56.0; use the same-run host "
        "refresh postcheck evidence): " + ", ".join(NOT_COLLECTED),
        "  the row is PARTIAL while items are not collected, FAIL on any failed read",
        "  failures (ping, docker stats, host memory, config reads) are reported and exit 1",
        "  not pinned in repo: " + ", ".join(NOT_PINNED),
    ]


if __name__ == "__main__":
    raise SystemExit(main())
