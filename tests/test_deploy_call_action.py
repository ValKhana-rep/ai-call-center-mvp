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

WORKER_ACTION_VARS = ("ACC_CALL_ACTION_KEY_FILE", "ACC_CALL_ACTION_ORIGIN")
FRAPPE_VAR = "ACC_CALL_ACTION_FRAPPE_KEY_FILE"
OVERLAY_NAME = "compose.call-action.yaml"
OVERLAY_TARGET = "/run/secrets/acc_call_action_key"
WORKER_KEY_FILE = "/run/secrets/ACC_CALL_ACTION_KEY"

# Anything in a touched file that looks like a key or a real address is refused.
ALLOWED_IPV4 = {"127.0.0.1"}
IPV4_RE = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])")
SECRET_LIKE_RE = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{40,}(?![A-Za-z0-9_-])")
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


def test_worker_action_variables_default_to_empty() -> None:
    block = _worker_environment()
    for name in WORKER_ACTION_VARS:
        assert f"      {name}: ${{{name}:-}}\n" in block, name


def test_worker_gets_no_new_mount() -> None:
    text = _text(WORKER_COMPOSE)
    assert text.count("- type: bind") == 1
    assert text.count("target: /run/secrets\n") == 1
    assert "ACC_CALL_ACTION" not in _between(text, "\nvolumes:\n", "\nnetworks:\n")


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
    assert "create_host_path: false" in text
    assert f"target: {OVERLAY_TARGET}" in text
    assert f"${{{FRAPPE_VAR}:?" in text, "the host path must be required"


def test_overlay_is_in_no_default_list() -> None:
    searched = [
        path
        for root in (ROOT / "deploy", ROOT / ".github")
        for path in root.rglob("*")
        if path.is_file() and path.suffix != ".md" and path != OVERLAY
    ]
    assert len(searched) > 10, "the search found too few files to mean anything"
    needle = OVERLAY_NAME.encode()
    hits = [path.relative_to(ROOT).as_posix() for path in searched if needle in path.read_bytes()]
    assert hits == []


def _looks_like_key(token: str) -> bool:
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
    for path in (OVERLAY, README):
        for match in HTTPS_HOST_RE.finditer(checked[path]):
            host = match.group(1)
            assert PLACEHOLDER_OR_RESERVED_RE.match(host), f"{path.name}: a real-looking host"


# The key file name is in hold_capability.py (KEY_FILE_ENV). The origin is in config.py only once PR D
# is on main, so this test fails until then. It is not skipped or xfailed.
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


def test_hub_https_has_no_hold_mount_left() -> None:
    files = [path for path in HUB_DIR.rglob("*") if path.is_file()]
    assert len(files) > 5, "deploy/hub-https was not read"
    assert [path.name for path in files if b"WORKER_HOLD" in path.read_bytes()] == []


def test_hub_https_names_the_shared_handoff_mount() -> None:
    assert re.search(r"^WORKER_HANDOFF_PATH=/acc-worker$", _text(HUB_ENV_EXAMPLE), re.M)
    assert "WORKER_HANDOFF_PATH=/acc-worker" in _text(HUB_RUNBOOK)
