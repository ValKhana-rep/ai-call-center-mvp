"""W8c parity (S1-6): the worker's verifier constants equal the app's contract block.

The app's ``hold_capability_contract.py`` is pure (no ``frappe`` import), so it is loaded here by
path. A missing file fails the test; it never skips, because a skip would hide the drift this test
exists to catch.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

from receptionist import hold_capability

REPO_ROOT = Path(__file__).resolve().parents[2]
APP_CONTRACT = (
    REPO_ROOT / "apps" / "ai_call_center" / "ai_call_center" / "hold_capability_contract.py"
)


def load_app_contract() -> ModuleType:
    if not APP_CONTRACT.is_file():
        pytest.fail(f"app contract block missing: {APP_CONTRACT.relative_to(REPO_ROOT).as_posix()}")
    spec = importlib.util.spec_from_file_location("hold_capability_contract", APP_CONTRACT)
    if spec is None or spec.loader is None:
        pytest.fail("app contract block cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_issuer_and_audience_match() -> None:
    app = load_app_contract()
    assert hold_capability.ISSUER == app.ISSUER
    assert hold_capability.AUDIENCE == app.AUDIENCE


def test_algorithm_and_header_match() -> None:
    app = load_app_contract()
    assert hold_capability.ALG == app.ALG
    assert hold_capability.TYP == app.TYP
    assert hold_capability.KID == app.KID


def test_actions_match() -> None:
    app = load_app_contract()
    assert tuple(hold_capability.ACTIONS) == tuple(app.ACTIONS)


def test_claim_keys_match() -> None:
    app = load_app_contract()
    assert tuple(hold_capability.CLAIM_KEYS) == tuple(app.CLAIM_KEYS)


def test_ttl_bounds_match() -> None:
    app = load_app_contract()
    assert hold_capability.TTL_MAX_S == app.TTL_MAX_S
    assert hold_capability.TTL_DEFAULT_S == app.TTL_DEFAULT_S


def test_room_pattern_matches() -> None:
    app = load_app_contract()
    assert hold_capability.ROOM_PATTERN == app.ROOM_PATTERN
    assert hold_capability.MIN_KEY_BYTES == app.MIN_KEY_BYTES


@pytest.mark.parametrize(
    "value",
    [
        "acc-call-0123456789abcdefghjkmnpqrs",
        "acc-call-0123456789abcdefghjkmnpqrs\n",
        "acc-call-0123456789abcdefghjkmnpqrss",
        "acc-call-0123456789abcdefghjkmnpqri",
        "room-1",
        "SESS-1",
        "",
    ],
)
def test_room_name_check_agrees(value: str) -> None:
    app = load_app_contract()
    assert hold_capability.is_room_name(value) == app.is_room_name(value)


@pytest.mark.parametrize(
    "raw",
    [b"", b"k" * 32, b" \r\n" + b"k" * 32 + b"\n", b"\tk\x0b\x0c", b"a b  c", b"\n"],
)
def test_key_normalisation_agrees(raw: bytes) -> None:
    """The Frappe issuer and the worker verifier strip the same bytes from a key file."""
    app = load_app_contract()
    assert hold_capability.normalise_key(raw) == app.normalise_key(raw)


@pytest.mark.parametrize(
    "raw",
    [
        b" \r\n" + b"k" * 32 + b"\n",
        b"\xa0" + b"k" * 32 + b"\n",  # NBSP is not ASCII whitespace: kept on both sides
        b"\x1c\x85" + b"k" * 32 + b"\x1f\n",  # str.strip would drop these; bytes.strip does not
        b"\x0b\x0c" + b"k" * 32 + b"\t\r\n",
    ],
)
def test_worker_key_loader_matches_issuer_bytes(raw: bytes) -> None:
    """The worker loader and the Frappe issuer strip the same raw bytes of a key file."""
    app = load_app_contract()
    loaded = hold_capability.key_from_bytes(raw).reveal().encode("latin-1")
    assert loaded == app.normalise_key(raw)


def test_key_normalisation_strips_surrounding_ascii_whitespace_only() -> None:
    app = load_app_contract()
    assert app.normalise_key(b" \r\nab c\n") == b"ab c"
    assert hold_capability.normalise_key(b" \r\nab c\n") == b"ab c"


def test_action_events_cover_every_action() -> None:
    app = load_app_contract()
    assert set(app.ACTION_EVENTS) == set(app.ACTIONS)
    assert app.ACTION_EVENTS["hang_up"] == "cap.hang_up"


def test_key_file_names_match() -> None:
    """The Frappe issuer reads the key file named by site config key ``KEY_FILE_CONF`` and the
    worker reads it from the environment variable ``KEY_FILE_ENV`` (hold-capability.md section 3):
    both must name the same file, so a deploy that follows the contract finds the key on both
    sides."""
    app = load_app_contract()
    assert app.KEY_FILE_CONF == "ai_call_center_call_action_key_file"
    assert hold_capability.KEY_FILE_ENV == app.KEY_FILE_ENV == "ACC_CALL_ACTION_KEY_FILE"
