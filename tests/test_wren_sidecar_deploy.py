"""Static checks for the Demo Wren sidecar (S1-13): compose, Dockerfile, nginx, env and package.

The files are read as text and matched with regular expressions, because the project has no YAML
library (see tests/test_ci_workflow_gate.py).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SIDECAR = ROOT / "deploy" / "wren-sidecar"
SRC = SIDECAR / "src"
COMPOSE = ROOT / "deploy" / "compose" / "compose.wren-demo.yaml"
NGINX = ROOT / "deploy" / "compose" / "nginx-wren-demo.location.conf"
ENV_EXAMPLE = ROOT / "deploy" / "compose" / ".env.example"
ALLOWED_IPV4 = {"127.0.0.1", "127.0.0.11", ".".join(["0"] * 4)}
IPV4_RE = re.compile(r"\b\d{1,3}(\.\d{1,3}){3}\b")
FRAPPE_SECRET_RE = re.compile(
    r"DB_PASSWORD|ADMIN_PASSWORD|N8N_|API_SECRET|sites/"
    r"|(?<![A-Za-z0-9_])api_key|(?<![A-Za-z0-9_])FRAPPE_"
)
DOCKER_FROM_RE = re.compile(r"^FROM node:[\w.\-]+@sha256:[0-9a-f]{64}$", re.MULTILINE)
PORT_LINE_RE = re.compile(r'^\s+- "127\.0\.0\.1:')
SDK_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _without_comments(text: str) -> str:
    kept: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        kept.append(line)
    return "\n".join(kept)


def _block_lines(text: str, key: str) -> list[str]:
    """Return the indented lines under a ``key:`` line, up to the next line at the same indent."""
    lines = text.splitlines()
    found: list[str] = []
    for index, line in enumerate(lines):
        if line.strip() != f"{key}:":
            continue
        indent = len(line) - len(line.lstrip())
        for following in lines[index + 1 :]:
            if not following.strip():
                continue
            current = len(following) - len(following.lstrip())
            if current <= indent:
                break
            found.append(following)
    return found


def _sidecar_files() -> list[Path]:
    return [
        path for path in SIDECAR.rglob("*") if path.is_file() and "node_modules" not in path.parts
    ]


def _new_files() -> list[Path]:
    return [*_sidecar_files(), COMPOSE, NGINX]


def test_compose_is_hardened() -> None:
    text = _text(COMPOSE)
    for needle in (
        "read_only: true",
        "no-new-privileges:true",
        'user: "1000:1000"',
        "pids_limit:",
        "mem_limit:",
        "cpus:",
        "tmpfs:",
        "restart: unless-stopped",
    ):
        assert needle in text, needle
    cap_drop = _block_lines(text, "cap_drop")
    assert cap_drop == ["      - ALL"], cap_drop


def test_compose_publishes_loopback_only() -> None:
    port_lines = _block_lines(_text(COMPOSE), "ports")
    assert port_lines, "compose file publishes no ports"
    for line in port_lines:
        assert PORT_LINE_RE.match(line), line


def test_compose_key_is_a_file_secret_not_env() -> None:
    text = _text(COMPOSE)
    assert "secrets:" in text
    assert "file: ${WREN_DEMO_ANTHROPIC_API_KEY_FILE:?" in text
    for line in text.splitlines():
        assert "ANTHROPIC_API_KEY=" not in line, line
        assert "ANTHROPIC_BASE_URL" not in line, line
    assert "env_file" not in text


def test_compose_has_no_frappe_secrets() -> None:
    assert FRAPPE_SECRET_RE.search(_text(COMPOSE)) is None
    for path in SRC.rglob("*"):
        if path.is_file():
            assert FRAPPE_SECRET_RE.search(_text(path)) is None, path.name


def test_compose_requires_values() -> None:
    text = _text(COMPOSE)
    for needle in (
        "WREN_DEMO_MODEL:?",
        "WREN_DEMO_PRICE_INPUT_USD_PER_MTOK:?",
        "WREN_DEMO_PRICE_OUTPUT_USD_PER_MTOK:?",
        "WREN_DEMO_KNOWLEDGE_FILE:?",
        "WREN_DEMO_DAILY_CAP_USD:-1.00",
    ):
        assert needle in text, needle


def test_dockerfile_is_pinned_and_non_root() -> None:
    text = _text(SIDECAR / "Dockerfile")
    assert DOCKER_FROM_RE.search(text) is not None
    assert "USER node" in text
    assert "npm ci --omit=dev --ignore-scripts" in text
    assert "COPY test" not in text


def test_sidecar_source_calls_only_the_sdk() -> None:
    for path in SRC.iterdir():
        text = _text(path)
        for forbidden in ("fetch(", "http.request(", "https.request("):
            assert forbidden not in text, f"{path.name} contains {forbidden}"
        if path.name != "main.mjs":
            assert "@anthropic-ai/sdk" not in text, path.name


def test_daily_cap_ceiling_in_source() -> None:
    text = _text(SRC / "config.mjs")
    assert "WREN_DAILY_CAP_USD" in text
    assert "1.00" in text


def test_nginx_location_is_post_only_and_small() -> None:
    text = _without_comments(_text(NGINX))
    for needle in (
        "location = /azure-haven/api/wren",
        "limit_except POST { deny all; }",
        "client_max_body_size 4k",
        'proxy_set_header Cookie ""',
        "proxy_hide_header Set-Cookie",
        "proxy_pass $wren_demo_upstream",
        "set $wren_demo_upstream http://wren-demo:8787",
    ):
        assert needle in text, needle
    assert "access_log" not in text
    assert "log_format" not in text


def test_nginx_location_sets_forwarded_for_and_empties_the_identity_headers() -> None:
    # deploy/hub-https/RUNBOOK.md 3a(b): every proxy_pass location sets these exact lines, because
    # nginx replaces an inherited proxy_set_header instead of merging it. This location is one.
    text = _without_comments(_text(NGINX))
    for line in (
        "proxy_set_header X-Forwarded-For $remote_addr;",
        'proxy_set_header Tailscale-User-Login "";',
        'proxy_set_header Tailscale-User-Name "";',
        'proxy_set_header Tailscale-User-Profile-Pic "";',
    ):
        assert line in text, line
    assert "$proxy_add_x_forwarded_for" not in text
    assert "http_tailscale" not in text, "3a(c): identity headers must not reach the logs"


def test_no_key_shaped_or_host_values() -> None:
    for path in _new_files():
        text = _text(path)
        assert "sk-" not in text, path.name
        assert ".ts.net" not in text, path.name
        for match in IPV4_RE.finditer(text):
            assert match.group(0) in ALLOWED_IPV4, f"{path.name}: {match.group(0)}"


def test_env_example_names_the_key_file_only() -> None:
    text = _text(ENV_EXAMPLE)
    assert "WREN_DEMO_ANTHROPIC_API_KEY_FILE=CHANGE_ME" in text
    for line in text.splitlines():
        assert not line.startswith("WREN_DEMO_ANTHROPIC_API_KEY="), line


def test_sidecar_ignores_node_modules() -> None:
    gitignore = {line.strip() for line in _text(SIDECAR / ".gitignore").splitlines()}
    assert "node_modules/" in gitignore
    dockerignore = {line.strip() for line in _text(SIDECAR / ".dockerignore").splitlines()}
    assert "node_modules" in dockerignore
    assert "test" in dockerignore


def test_package_has_exact_sdk_pin_and_engines() -> None:
    manifest = json.loads(_text(SIDECAR / "package.json"))
    assert manifest["engines"]["node"] == ">=22"
    dependencies = manifest["dependencies"]
    assert list(dependencies) == ["@anthropic-ai/sdk"]
    assert SDK_VERSION_RE.match(dependencies["@anthropic-ai/sdk"]) is not None
    assert (SIDECAR / "package-lock.json").is_file()


FRONTEND_OVERLAY = ROOT / "deploy" / "compose" / "compose.wren-frontend.yaml"
EDGE_NAME = "${WREN_DEMO_EDGE_NETWORK:?set WREN_DEMO_EDGE_NETWORK}"


def test_sidecar_does_not_join_the_frappe_network() -> None:
    text = _without_comments(_text(COMPOSE))
    assert "frappe_default" not in text
    assert "frappe" not in [line.strip().rstrip(":") for line in text.splitlines()]
    assert "WREN_DEMO_FRAPPE_NETWORK" not in _text(ENV_EXAMPLE)


def test_sidecar_service_has_only_the_wren_edge_network() -> None:
    text = _without_comments(_text(COMPOSE))
    service_part = text.split("\nnetworks:\n", 1)[0]
    service_networks = _block_lines(service_part, "networks")
    assert service_networks == ["      - wren_edge"], service_networks


def _top_networks(path: Path) -> list[str]:
    text = _without_comments(_text(path))
    block = text.split("\nnetworks:\n", 1)[1].split("\nsecrets:", 1)[0]
    return [line for line in block.splitlines() if line.strip()]


def _service_networks(path: Path) -> dict[str, list[str]]:
    """Map each service of a compose file to the networks in its ``networks:`` list."""
    text = _without_comments(_text(path))
    services = text.split("services:\n", 1)[1].split("\nnetworks:\n", 1)[0]
    bodies: dict[str, list[str]] = {}
    name = ""
    for line in services.splitlines():
        if re.match(r"^  [\w.-]+:$", line):
            name = line.strip().rstrip(":")
            bodies[name] = []
        elif name:
            bodies[name].append(line)
    return {
        service: [
            item.strip().removeprefix("- ") for item in _block_lines("\n".join(body), "networks")
        ]
        for service, body in bodies.items()
    }


def test_wren_edge_is_external_and_not_internal() -> None:
    assert _top_networks(COMPOSE) == [
        "  wren_edge:",
        f"    name: {EDGE_NAME}",
        "    external: true",
    ]
    assert "internal" not in _without_comments(_text(COMPOSE))


def test_demo_config_has_exactly_frontend_and_sidecar_on_wren_edge() -> None:
    merged: dict[str, list[str]] = {}
    for path in (FRONTEND_OVERLAY, COMPOSE):
        for service, networks in _service_networks(path).items():
            merged.setdefault(service, []).extend(networks)
    assert merged == {"frontend": ["default", "wren_edge"], "wren-demo": ["wren_edge"]}


def test_frontend_overlay_creates_wren_edge() -> None:
    assert _top_networks(FRONTEND_OVERLAY) == [
        "  wren_edge:",
        f"    name: {EDGE_NAME}",
        "    driver: bridge",
    ]
    text = _without_comments(_text(FRONTEND_OVERLAY))
    assert "internal" not in text
    assert "external" not in text


def test_wren_edge_network_name_has_no_default() -> None:
    for path in (FRONTEND_OVERLAY, COMPOSE, ENV_EXAMPLE):
        text = _text(path)
        assert "WREN_DEMO_EDGE_NETWORK:-" not in text, path.name
        assert "acc_wren_demo_edge" not in text, path.name
    assert "WREN_DEMO_EDGE_NETWORK=CHANGE_ME_UNIQUE_NETWORK_NAME" in _text(ENV_EXAMPLE)


def test_compose_requires_the_allowed_hosts_without_a_default() -> None:
    # L-70: the sidecar refuses to start without its Host allow-list; compose gives no default.
    text = _text(COMPOSE)
    assert "WREN_ALLOWED_HOSTS=${WREN_DEMO_ALLOWED_HOSTS:?" in text
    assert "WREN_DEMO_ALLOWED_HOSTS:-" not in text


def test_env_example_has_an_allowed_hosts_placeholder() -> None:
    text = _text(ENV_EXAMPLE)
    assert "WREN_DEMO_ALLOWED_HOSTS=CHANGE_ME" in text
    assert "WREN_DEMO_ALLOWED_HOSTS=wren" not in text
