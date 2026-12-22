"""Configuration for the acceptance scripts: names only, values from the environment or env file.

Credentials are referenced by NAME. The values come from the process environment, or from the
host's existing env file (``ACC_ENV_FILE``, the same dotenv subset as ``deploy/lib/envfile.py``).
Nothing in this module prints, logs or stores a secret value; ``Credential`` hides its fields in
``repr`` so a stray ``print`` or traceback cannot show them.
"""

from __future__ import annotations

import ipaddress
import re
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

# Credential roles and the environment variable NAMES that hold each key and secret.
CREDENTIAL_NAMES: dict[str, tuple[str, str]] = {
    "trusted_runtime": ("ACC_TRUSTED_RUNTIME_KEY", "ACC_TRUSTED_RUNTIME_SECRET"),
    "receptionist": ("ACC_RECEPTIONIST_KEY", "ACC_RECEPTIONIST_SECRET"),
    # Read-only native identity for counts and read-back. Never an Administrator key.
    "readback": ("ACC_READBACK_KEY", "ACC_READBACK_SECRET"),
    # Staff identity (e.g. Sales User) for native Desk/REST appointment operations (C-05, C-12).
    "staff": ("ACC_STAFF_KEY", "ACC_STAFF_SECRET"),
    # A person holding only AI Test Inbox: reads the simulated verification messages (BL-01).
    "test_inbox": ("ACC_TEST_INBOX_KEY", "ACC_TEST_INBOX_SECRET"),
}

BASE_URL_VAR = "ACC_BASE_URL"
ENV_FILE_VAR = "ACC_ENV_FILE"
EVIDENCE_ROOT_VAR = "ACC_EVIDENCE_ROOT"
FRONTEND_CONTAINER_VAR = "ACC_FRONTEND_CONTAINER"
WORKER_CONTAINER_VAR = "ACC_WORKER_CONTAINER"
BACKEND_CONTAINER_VAR = "ACC_BACKEND_CONTAINER"
# The Compose service each container must carry (``com.docker.compose.service`` label). The web
# tier and the Frappe backend have fixed names in the pinned compose files; the agent worker's
# service name is deployment-specific, so it has no default and a disruptive step refuses
# without it.
FRONTEND_SERVICE_VAR = "ACC_FRONTEND_SERVICE"
BACKEND_SERVICE_VAR = "ACC_BACKEND_SERVICE"
WORKER_SERVICE_VAR = "ACC_WORKER_SERVICE"
DEFAULT_FRONTEND_SERVICE = "frontend"
DEFAULT_BACKEND_SERVICE = "backend"
# Compose services the deployment defines that are NOT the model-calling agent worker (frappe_docker
# v4.2.0 ``compose.yaml`` plus the ``compose.mariadb.yaml`` / ``compose.redis.yaml`` overrides in
# ``deploy/README.md`` section 3, and ``deploy/compose/compose.n8n.yaml`` and
# ``deploy/compose/compose.flow-server.yaml``). ``model-outage`` refuses
# any of them as ``ACC_WORKER_SERVICE``, so a mistyped service can never make it stop the database
# or the web tier. Beyond this list ``ACC_WORKER_SERVICE`` is operator-trusted configuration.
NON_WORKER_SERVICES = frozenset(
    {
        "backend",
        "frontend",
        "websocket",
        "queue-short",
        "queue-long",
        "scheduler",
        "configurator",
        "create-site",
        "db",
        "redis-cache",
        "redis-queue",
        "n8n",
        "flow-server",
    }
)
ALLOW_HTTP_VAR = "ACC_ALLOW_HTTP"
COMPOSE_PROJECT_VAR = "ACC_COMPOSE_PROJECT"
EXPECTED_HOST_VAR = "ACC_EXPECTED_HOST"
DEPLOYED_MAIN_SHA_VAR = "ACC_DEPLOYED_MAIN_SHA"
AGENT_SHA_VAR = "ACC_AGENT_SHA"
STAFF_USER_VAR = "ACC_STAFF_USER"
DEFAULT_STAFF_USER = "reception.staff@example.test"

_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$")
# Docker object names (containers, networks, Compose projects): letters, digits, '_', '.', '-'.
DOCKER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
# The seeded synthetic Contacts (``apps/ai_call_center/ai_call_center/seed/05_contact.json``). Only
# these may be used: an address that merely ends in ``@example.test`` could still be a
# contact someone added by hand. ``tests/test_acceptance_config.py`` compares this set with the
# seed file.
SYNTHETIC_CONTACTS = frozenset(
    {
        "alex.rivera@example.test",
        "casey.kim@example.test",
        "jordan.lee@example.test",
        "sam.patel@example.test",
    }
)
_SECRET_VALUE_NAMES = frozenset(name for pair in CREDENTIAL_NAMES.values() for name in pair)


class ConfigError(ValueError):
    """Configuration is missing or malformed. Messages name variables, never their values."""


class Credential:
    """A key/secret pair for one principal. ``repr`` and ``str`` never show either part."""

    __slots__ = ("_key", "_secret", "label")

    def __init__(self, label: str, key: str, secret: str) -> None:
        if not key or not secret:
            raise ConfigError(f"credential {label!r} has an empty key or secret")
        self.label = label
        self._key = key
        self._secret = secret

    def authorization_header(self) -> str:
        """Frappe token auth value. Only the HTTP client calls this; it is never logged."""
        return f"token {self._key}:{self._secret}"

    def __repr__(self) -> str:
        return f"Credential(label={self.label!r}, key=<set>, secret=<redacted>)"

    def __str__(self) -> str:
        return repr(self)

    def secret_values(self) -> tuple[str, str]:
        """The raw key and secret, for leak scanning of outgoing evidence only."""
        return (self._key, self._secret)


@dataclass(frozen=True)
class Settings:
    """Everything a script may need. Optional fields are ``None`` when not configured."""

    base_url: str
    site: str
    evidence_root: Path
    credentials: dict[str, Credential] = field(default_factory=dict)
    frontend_container: str | None = None
    worker_container: str | None = None
    backend_container: str | None = None
    frontend_service: str = DEFAULT_FRONTEND_SERVICE
    backend_service: str = DEFAULT_BACKEND_SERVICE
    worker_service: str | None = None
    compose_project: str | None = None
    deployed_main_sha: str | None = None
    agent_sha: str | None = None
    staff_user: str = DEFAULT_STAFF_USER

    def credential(self, role: str) -> Credential:
        """Return the credential for ``role`` or raise a ConfigError that names the variables."""
        found = self.credentials.get(role)
        if found is None:
            key_var, secret_var = CREDENTIAL_NAMES[role]
            raise ConfigError(f"missing credential {role!r}: set {key_var} and {secret_var}")
        return found


def parse_env_file(text: str) -> dict[str, str]:
    """Parse the dotenv subset used by ``deploy/compose/.env``. Unknown lines are skipped.

    Values are never echoed back in an error. Only ``KEY=VALUE`` with an identifier key counts.
    """
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not _KEY_RE.match(key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def is_loopback_or_tailnet(host: str) -> bool:
    """True for ``localhost``, a loopback or Tailscale CGNAT address, or a ``*.ts.net`` name."""
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".ts.net"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address in ipaddress.ip_network("100.64.0.0/10")


def validate_endpoint(
    base_url: str, site: str, expected_host: str = "", *, allow_http: bool = False
) -> str:
    """Refuse any endpoint that is not the configured demo site. Returns the host.

    The URL must be a bare ``scheme://host[:port]`` (no user info, path, query or fragment). The
    host must equal ``ACC_EXPECTED_HOST`` when that is set, otherwise ``ACC_SITE``. The scheme must
    be ``https``; ``http`` is accepted only for a loopback or tailnet host AND only with the
    explicit
    ``ACC_ALLOW_HTTP`` flag, because the API credentials travel in a header. The check runs before
    any request, so a mistyped or production URL is refused without a network call. Messages name
    the variables, never the URL.
    """
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.username is not None or parsed.password is not None:
        raise ConfigError(f"{BASE_URL_VAR} must not contain user info")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ConfigError(f"{BASE_URL_VAR} must be a bare scheme://host[:port] URL")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ConfigError(f"{BASE_URL_VAR} has no host")
    if "/" in site or site != site.strip() or not site:
        raise ConfigError("ACC_SITE must be a bare site name")
    expected = (expected_host or site).strip().lower()
    if host != expected:
        which = EXPECTED_HOST_VAR if expected_host else "ACC_SITE"
        raise ConfigError(f"{BASE_URL_VAR} host does not match {which}: refusing another site")
    if parsed.scheme != "https":
        if parsed.scheme != "http":
            raise ConfigError(f"{BASE_URL_VAR} must start with https://")
        if not (allow_http and is_loopback_or_tailnet(host)):
            raise ConfigError(
                f"{BASE_URL_VAR} must be https://; http:// is accepted only for a loopback or "
                f"tailnet host with {ALLOW_HTTP_VAR}=1"
            )
    return host


def require_synthetic_contact(contact_ref: str) -> str:
    """Accept only a contact from the seeded synthetic allowlist. Never any other address."""
    value = contact_ref.strip().lower()
    if value not in SYNTHETIC_CONTACTS:
        raise ConfigError(
            "contact must be one of the seeded synthetic contacts (seed/05_contact.json)"
        )
    return value


def validate_docker_name(name: str, label: str) -> str:
    """A Docker container, network or project name that cannot be read as an option."""
    if not DOCKER_NAME_RE.match(name):
        raise ConfigError(f"{label} is not a valid Docker name")
    return name


def validate_run_id(run_id: str) -> str:
    """Accept only a short, filesystem-safe identifier for a run namespace."""
    if not _RUN_ID_RE.match(run_id):
        raise ConfigError("run id must be 3-64 chars of letters, digits, '.', '_' or '-'")
    return run_id


def default_evidence_root() -> Path:
    """docs/08 names ``~/acc-demo/evidence/<run-id>/`` as the restricted evidence location."""
    return Path.home() / "acc-demo" / "evidence"


def load_settings(
    environ: Mapping[str, str],
    *,
    env_file_text: str | None = None,
    roles: tuple[str, ...] = (),
) -> Settings:
    """Build Settings from the environment, with an env file as a fallback source.

    The process environment wins over the env file. ``roles`` lists the credentials the caller
    needs; a missing one raises a ConfigError that names the variables, not the values.
    """
    merged: dict[str, str] = {}
    if env_file_text is not None:
        merged.update(parse_env_file(env_file_text))
    merged.update({k: v for k, v in environ.items() if k in _env_names()})

    base_url = merged.get(BASE_URL_VAR, "").rstrip("/")
    site = merged.get("ACC_SITE", "")
    if not base_url:
        raise ConfigError(f"{BASE_URL_VAR} is not set")
    if not site:
        raise ConfigError("ACC_SITE is not set")
    if not base_url.startswith(("http://", "https://")):
        raise ConfigError(f"{BASE_URL_VAR} must start with http:// or https://")
    allow_http = merged.get(ALLOW_HTTP_VAR, "").strip().lower() in ("1", "true", "yes")
    validate_endpoint(base_url, site, merged.get(EXPECTED_HOST_VAR, ""), allow_http=allow_http)
    compose_project = merged.get(COMPOSE_PROJECT_VAR) or None
    if compose_project is not None and not DOCKER_NAME_RE.match(compose_project):
        raise ConfigError(f"{COMPOSE_PROJECT_VAR} is not a valid Compose project name")

    evidence_text = merged.get(EVIDENCE_ROOT_VAR, "")
    evidence_root = Path(evidence_text).expanduser() if evidence_text else default_evidence_root()

    credentials: dict[str, Credential] = {}
    for role, (key_var, secret_var) in CREDENTIAL_NAMES.items():
        key = merged.get(key_var, "")
        secret = merged.get(secret_var, "")
        if key and secret:
            credentials[role] = Credential(role, key, secret)
    for role in roles:
        if role not in CREDENTIAL_NAMES:
            raise ConfigError(f"unknown credential role {role!r}")
        if role not in credentials:
            key_var, secret_var = CREDENTIAL_NAMES[role]
            raise ConfigError(f"missing credential {role!r}: set {key_var} and {secret_var}")

    for var in (
        FRONTEND_CONTAINER_VAR,
        WORKER_CONTAINER_VAR,
        BACKEND_CONTAINER_VAR,
        FRONTEND_SERVICE_VAR,
        BACKEND_SERVICE_VAR,
        WORKER_SERVICE_VAR,
    ):
        if merged.get(var):
            validate_docker_name(merged[var], var)

    return Settings(
        base_url=base_url,
        site=site,
        evidence_root=evidence_root,
        credentials=credentials,
        frontend_container=merged.get(FRONTEND_CONTAINER_VAR) or None,
        worker_container=merged.get(WORKER_CONTAINER_VAR) or None,
        backend_container=merged.get(BACKEND_CONTAINER_VAR) or None,
        frontend_service=merged.get(FRONTEND_SERVICE_VAR) or DEFAULT_FRONTEND_SERVICE,
        backend_service=merged.get(BACKEND_SERVICE_VAR) or DEFAULT_BACKEND_SERVICE,
        worker_service=merged.get(WORKER_SERVICE_VAR) or None,
        compose_project=compose_project,
        deployed_main_sha=merged.get(DEPLOYED_MAIN_SHA_VAR) or None,
        agent_sha=merged.get(AGENT_SHA_VAR) or None,
        staff_user=merged.get(STAFF_USER_VAR) or DEFAULT_STAFF_USER,
    )


def _env_names() -> frozenset[str]:
    return frozenset(
        {BASE_URL_VAR, ENV_FILE_VAR, EVIDENCE_ROOT_VAR, "ACC_SITE", FRONTEND_CONTAINER_VAR}
        | {WORKER_CONTAINER_VAR, BACKEND_CONTAINER_VAR, COMPOSE_PROJECT_VAR, EXPECTED_HOST_VAR}
        | {FRONTEND_SERVICE_VAR, BACKEND_SERVICE_VAR, WORKER_SERVICE_VAR, ALLOW_HTTP_VAR}
        | {DEPLOYED_MAIN_SHA_VAR, AGENT_SHA_VAR, STAFF_USER_VAR}
        | _SECRET_VALUE_NAMES
    )
