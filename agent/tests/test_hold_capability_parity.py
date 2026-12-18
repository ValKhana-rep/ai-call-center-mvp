"""W8c parity (S1-6): the worker's verifier constants equal the app's contract block.

The app's ``hold_capability_contract.py`` is pure (no ``frappe`` import), so it is loaded here by path. A
missing file fails the test; it never skips, because a skip would hide the drift this test exists to catch.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

from receptionist import hold_capability

REPO_ROOT = Path(__file__).resolve().parents[2]
APP_CONTRACT = REPO_ROOT / "apps" / "ai_call_center" / "ai_call_center" / "hold_capability_contract.py"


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
