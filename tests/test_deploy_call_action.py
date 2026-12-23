"""Static checks of the staff call-action deploy files (S1-4c E, deploy/README.md section 16).

The files are read as text and matched with regular expressions, because the project has no YAML
library (see tests/test_wren_sidecar_deploy.py). Nothing here runs Docker or Compose.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_DIR = ROOT / "deploy" / "compose"
WORKER_COMPOSE = COMPOSE_DIR / "compose.receptionist.yaml"
ENTRYPOINT = COMPOSE_DIR / "acc-receptionist-entrypoint.sh"
OVERLAY = COMPOSE_DIR / "compose.call-action.yaml"
COMPOSE_ENV_EXAMPLE = COMPOSE_DIR / ".env.example"
README = ROOT / "deploy" / "README.md"
HUB_DIR = ROOT / "deploy" / "hub-https"
HUB_ENV_EXAMPLE = HUB_DIR / "hub-https.env.example"
HUB_RUNBOOK = HUB_DIR / "RUNBOOK.md"
WORKER_SRC = ROOT / "agent" / "src" / "receptionist"
WORKER_SETTING_FILES = (WORKER_SRC / "config.py", WORKER_SRC / "hold_capability.py")
CONTRACT_PY = ROOT / "apps" / "ai_call_center" / "ai_call_center" / "hold_capability_contract.py"
SCRIPTS_DIR = ROOT / "scripts"

WORKER_ACTION_VARS = ("ACC_CALL_ACTION_KEY_FILE", "ACC_CALL_ACTION_ORIGIN")
FRAPPE_VAR = "ACC_CALL_ACTION_FRAPPE_KEY_FILE"
OVERLAY_NAME = "compose.call-action.yaml"
OVERLAY_TARGET = "/run/secrets/acc_call_action_key"
WORKER_KEY_FILE = "/run/secrets/ACC_CALL_ACTION_KEY"

# Anything in a touched file that looks like a key or a real address is refused.
ALLOWED_IPV4 = {"127.0.0.1"}
IPV4_RE = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])")
SECRET_LIKE_RE = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{40,}(?![A-Za-z0-9_-])")
# A hex key has no upper case letters, so the mixed-class rule below misses it. A SHA-1 (40 hex
# characters) is not a key; a 48-character hex run is.
HEX_KEY_RE = re.compile(r"[0-9a-fA-F]{48,}")
# A long-form or short-form volume entry under a `volumes:` list, at the given indentation.
VOLUME_ITEM_RE = re.compile(r"^      - (.*)$", re.M)
# The `docker compose up` recreate arguments on one line, from `force-recreate` to the line end.
RECREATE_RE = re.compile(r"force-recreate([^\n`]*)")
HTTPS_HOST_RE = re.compile(r"https://([^/\s'\"`,)<>]+)")
PLACEHOLDER_OR_RESERVED_RE = re.compile(
    r"^(localhost|127\.0\.0\.1|CHANGE_ME.*|HUB_TAILNET_NAME.*|[a-z0-9.-]+\.(invalid|test|example))"
    r"(:\d+|:[A-Z_<>\w-]+)?$"
)


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _between(text: str, start: str, end: str) -> str:
    """The text between the first ``start`` and the next ``end``. Both must be present."""
    assert start in text, f"missing {start!r}"
    tail = text.split(start, 1)[1]
    assert end in tail, f"missing {end!r} after {start!r}"
    return tail.split(end, 1)[0]


def _contract_constant(name: str) -> str:
    match = re.search(rf'^{name} = "([^"]+)"', _text(CONTRACT_PY), re.M)
    assert match, f"{name} not found in the contract module"
    return match.group(1)


def _worker_environment() -> str:
    return _between(_text(WORKER_COMPOSE), "    environment:\n", "    ports:\n")


def _section_16() -> str:
    parts = _text(README).split("\n## 16. ", 1)
    assert len(parts) == 2, "README section 16 not found"
    return parts[1]


def _section_3() -> str:
    parts = _text(README).split("\n## 3. ", 1)[1].split("\n## 4. ", 1)
    assert len(parts) == 2, "README section 3 not found"
    return parts[0]


def test_worker_action_variables_default_to_empty() -> None:
    block = _worker_environment()
    for name in WORKER_ACTION_VARS:
        assert f"      {name}: ${{{name}:-}}\n" in block, name


def test_worker_gets_no_new_mount() -> None:
    text = _text(WORKER_COMPOSE)
    assert text.count("- type: bind") == 1
    assert text.count("target: /run/secrets\n") == 1
    assert "ACC_CALL_ACTION" not in _between(text, "\nvolumes:\n", "\nnetworks:\n")
    # The service's own volume list: exactly the two long-form entries, no short form added.
    block = _between(text, "\n    volumes:\n", "\n    networks:\n")
    entries = VOLUME_ITEM_RE.findall(block)
    assert len(entries) == 2, entries
    assert all(entry.startswith("type: ") for entry in entries), entries


def test_entrypoint_loop_does_not_load_the_call_action_key() -> None:
    loop = _between(_text(ENTRYPOINT), "for name in \\\n", "\ndo\n")
    assert "LIVEKIT_API_KEY" in loop, "the loop was not found"
    assert "ACC_CALL_ADMISSION_KEY" in loop, "the loop was not found"
    assert "ACC_CALL_ACTION_KEY" not in loop


def test_overlay_defines_only_backend_with_one_read_only_bind() -> None:
    text = _text(OVERLAY)
    assert re.findall(r"^([a-z]+):", text, re.M) == ["services"]
    assert re.findall(r"^  ([a-z][a-z0-9_-]*):\s*$", text, re.M) == ["backend"]
    assert text.count("- type: bind") == 1
    assert text.count("read_only: true") == 1
    entries = VOLUME_ITEM_RE.findall(text)
    assert entries == ["type: bind"], entries
    assert "create_host_path: false" in text
    assert f"target: {OVERLAY_TARGET}" in text
    assert f"${{{FRAPPE_VAR}:?" in text, "the host path must be required"


def test_overlay_is_in_no_default_list() -> None:
    searched = [
        path
        for root in (ROOT / "deploy", ROOT / ".github", SCRIPTS_DIR)
        for path in root.rglob("*")
        if path.is_file() and path.suffix != ".md" and path != OVERLAY
    ]
    assert len(searched) > 10, "the search found too few files to mean anything"
    needle = OVERLAY_NAME.encode()
    hits = [path.relative_to(ROOT).as_posix() for path in searched if needle in path.read_bytes()]
    assert hits == []


def _looks_like_key(token: str) -> bool:
    if HEX_KEY_RE.fullmatch(token):
        return True
    has = [re.search(pattern, token) for pattern in (r"[a-z]", r"[A-Z]", r"\d")]
    return all(has)


def test_touched_text_holds_no_key_value_and_no_real_address() -> None:
    # The README is shared with older sections, so only section 16 is read from it.
    checked = {
        WORKER_COMPOSE: _text(WORKER_COMPOSE),
        ENTRYPOINT: _text(ENTRYPOINT),
        OVERLAY: _text(OVERLAY),
        COMPOSE_ENV_EXAMPLE: _text(COMPOSE_ENV_EXAMPLE),
        HUB_ENV_EXAMPLE: _text(HUB_ENV_EXAMPLE),
        HUB_RUNBOOK: _text(HUB_RUNBOOK),
        README: _section_16(),
    }
    for path, text in checked.items():
        for match in IPV4_RE.finditer(text):
            assert match.group(0) in ALLOWED_IPV4, f"{path.name}: an address is written out"
        for match in SECRET_LIKE_RE.finditer(text):
            assert not _looks_like_key(match.group(0)), f"{path.name}: a key-like value"
    for path in (OVERLAY, README, HUB_RUNBOOK, HUB_ENV_EXAMPLE):
        for match in HTTPS_HOST_RE.finditer(checked[path]):
            host = match.group(1)
            assert PLACEHOLDER_OR_RESERVED_RE.match(host), f"{path.name}: a real-looking host"


# The key file name is in hold_capability.py (KEY_FILE_ENV). The origin is in config.py only once
# PR D is on main, so this test fails until then. It is not skipped or xfailed.
# The quoted name is matched, so a docstring alone does not pass.
def test_every_call_action_variable_given_to_the_worker_is_a_worker_setting() -> None:
    names = set(re.findall(r"^      (ACC_CALL_ACTION_[A-Z_]+):", _worker_environment(), re.M))
    assert names == set(WORKER_ACTION_VARS), "the worker environment block was not read"
    source = "\n".join(_text(path) for path in WORKER_SETTING_FILES)
    for name in names:
        assert f'"{name}"' in source, name


def test_section_16_names_match_the_files() -> None:
    section = _section_16()
    for name in (*WORKER_ACTION_VARS, FRAPPE_VAR):
        assert name in section, name
    assert OVERLAY_NAME in section
    assert OVERLAY_TARGET in section
    assert WORKER_KEY_FILE in section
    assert "ACC_CALL_ACTION_KEY" in section
    assert _contract_constant("KEY_FILE_CONF") in section
    assert _contract_constant("ENABLED_FIELD") in section
    assert "deploy/README.md section 16" in _text(WORKER_COMPOSE)
    assert "deploy/README.md section 16" in _text(OVERLAY)
    assert "deploy/README.md section 16" in _text(ENTRYPOINT)


def test_section_3_array_has_no_overlay() -> None:
    # The Frappe wrapper (section 14) is the place for the overlay. The section 3 array is not.
    section = _section_3()
    assert "FRAPPE_COMPOSE=(" in section
    assert OVERLAY_NAME not in section


RECREATE_HEADING = "### Recreate backend and frontend"
RECREATE_REFERENCE = "Recreate backend and frontend"


def _section_16_blocks() -> dict[str, str]:
    """Section 16 split at its ### headings: {heading text: block text}."""
    blocks: dict[str, str] = {}
    for part in ("### " + _section_16()).split("\n### ")[1:]:
        heading, _, body = part.partition("\n")
        blocks[heading.strip()] = body
    return blocks


def test_recreate_subsection_holds_the_only_backend_and_frontend_recreates() -> None:
    # Every backend or frontend recreate in section 16 is one of the two commands in the one
    # subsection: backend first, then frontend. No other recreate of either service exists.
    recreated = [m.group(1) for m in RECREATE_RE.finditer(_section_16())]
    services = [tail for tail in recreated if re.search(r"\b(backend|frontend)\b", tail)]
    assert len(services) == 2, services
    assert re.search(r"^ backend$", services[0]), services[0]
    assert re.search(r"\bfrontend\b", services[1]) and "--wait" in services[1], services[1]
    blocks = _section_16_blocks()
    assert len(RECREATE_RE.findall(blocks[RECREATE_HEADING[4:]])) == 2


def test_each_recreate_step_refers_to_the_subsection_once() -> None:
    blocks = _section_16_blocks()
    for heading in ("Operator order", "Turning off", "New key"):
        assert blocks[heading].count(RECREATE_REFERENCE) == 1, heading
    assert _section_16().count(RECREATE_REFERENCE) == 4, "a reference is missing or extra"


def test_recreate_subsection_names_overlay_order_checks_and_no_call() -> None:
    body = _section_16_blocks()[RECREATE_HEADING[4:]]
    assert "compose.nginx-header.yaml" in body
    assert "no call is running" in body.lower()
    assert "/login" in body and "/api/method/ping" in body
    assert "identity_headers_logged" in body
    back = body.index("force-recreate backend")
    front = body.index("force-recreate --wait frontend")
    assert back < front < body.index("/login"), "the order or the checks are out of place"


def test_frappe_compose_array_is_not_in_section_16() -> None:
    assert "FRAPPE_COMPOSE" not in _section_16()


def test_hub_https_has_no_hold_mount_left() -> None:
    files = [path for path in HUB_DIR.rglob("*") if path.is_file()]
    assert len(files) > 5, "deploy/hub-https was not read"
    assert [path.name for path in files if b"WORKER_HOLD" in path.read_bytes()] == []


def test_hub_https_names_the_shared_handoff_mount() -> None:
    assert re.search(r"^WORKER_HANDOFF_PATH=/acc-worker$", _text(HUB_ENV_EXAMPLE), re.M)
    assert "WORKER_HANDOFF_PATH=/acc-worker" in _text(HUB_RUNBOOK)
