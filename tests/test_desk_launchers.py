"""Root-suite proofs for the Desk launchers and Join call (Gate B technical prep).

Synthetic data only. Loads ``ai_call_center/launchers.py`` by file path (no Frappe import).
The Frappe side is ``apps/ai_call_center/ai_call_center/tests/test_desk_launchers.py`` (CI only).
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[1]
APP = REPO / "apps" / "ai_call_center" / "ai_call_center"
JS = APP / "public" / "js" / "acc_desk.js"
HOOKS = APP / "hooks.py"


def _load_launchers() -> ModuleType:
    spec = importlib.util.spec_from_file_location("launchers_under_test", APP / "launchers.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


L = _load_launchers()
LaunchUrlError = L.LaunchUrlError


@pytest.mark.parametrize(
    "url",
    [
        "https://nod.example.test/launch",
        "https://127.0.0.1:8443/staff/join",
        "http://127.0.0.1:8080/join",
        "http://localhost:8080/join",
        "https://ai.example.test/staff/join?q=ticket",
    ],
)
def test_safe_launch_urls_are_accepted_unchanged(url: str) -> None:
    assert L.validate_launch_url(url) == url


def test_a_configured_desktop_protocol_is_accepted_only_when_listed() -> None:
    assert L.validate_launch_url("nod-app://open?view=ticket", custom_schemes=["nod-app"])
    with pytest.raises(LaunchUrlError, match="scheme_not_allowed"):
        L.validate_launch_url("nod-app://open")


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("", "length"),
        ("   ", "length"),
        ("https://a.example.test/" + "a" * 2100, "length"),
        ("javascript:alert(1)", "scheme_not_allowed"),
        ("data:text/html,hi", "scheme_not_allowed"),
        ("file:///etc/passwd", "scheme_not_allowed"),
        ("ftp://a.example.test/x", "scheme_not_allowed"),
        ("http://nod.example.test/launch", "http_requires_loopback"),
        ("https://user:pw@nod.example.test/launch", "credentials_in_url"),
        ("https://user@nod.example.test/launch", "credentials_in_url"),
        ("https://nod.example.test/launch#token", "fragment_not_allowed"),
        ("https://nod.example.test/launch?handoff_token=abc", "secret_parameter"),
        ("https://nod.example.test/launch?api_key=abc", "secret_parameter"),
        ("https://nod.example.test/launch?sid=abc", "secret_parameter"),
        ("https://nod.example.test/launch?Password=abc", "secret_parameter"),
        ("https://nod.example.test/launch?x=1 2", "whitespace_or_control"),
        ("https://nod.example.test/\x07launch", "whitespace_or_control"),
        ("https://[::1/launch", "malformed"),
        ("https:///launch", "host_missing"),
    ],
)
def test_unsafe_launch_urls_are_refused_by_rule_code(url: str, code: str) -> None:
    with pytest.raises(LaunchUrlError, match=rf"^{code}$"):
        L.validate_launch_url(url)


def test_non_string_is_refused() -> None:
    with pytest.raises(LaunchUrlError, match="not_a_string"):
        L.validate_launch_url(None)


def test_desk_launchers_disable_only_the_refused_button_and_report_the_rule() -> None:
    conf = {
        "acc_nod_launch_url": "https://user:pw@nod.example.test/launch",
        "acc_staff_join_url": "https://ai.example.test/staff/join",
    }
    result = L.desk_launchers(conf)
    assert result["nod"] is None
    assert result["staff_join"] == "https://ai.example.test/staff/join"
    assert result["problems"] == ["acc_nod_launch_url:credentials_in_url"]
    assert "pw" not in repr(result)  # the refused value is never echoed


def test_desk_launchers_with_nothing_configured_show_nothing() -> None:
    assert L.desk_launchers({}) == {"nod": None, "staff_join": None, "problems": []}


def test_a_bad_scheme_list_disables_custom_schemes_and_is_reported() -> None:
    result = L.desk_launchers(
        {"acc_nod_launch_url": "nod-app://x", "acc_nod_launch_schemes": "nod-app"}
    )
    assert result["nod"] is None
    assert result["problems"] == [
        "acc_nod_launch_schemes:schemes_not_a_list",
        "acc_nod_launch_url:scheme_not_allowed",
    ]


def test_a_forbidden_scheme_cannot_be_allowlisted() -> None:
    result = L.desk_launchers({"acc_nod_launch_schemes": ["javascript"]})
    assert result["problems"] == ["acc_nod_launch_schemes:scheme_not_allowed"]
    with pytest.raises(LaunchUrlError, match="scheme_not_allowed"):
        L.validate_launch_url("javascript:alert(1)", custom_schemes=["javascript"])


# --- Desk script and hook wiring (static) ------------------------------------------------------

GRANT_METHOD = "ai_call_center.api.handoff.request_grant"


def test_the_join_call_uses_only_the_existing_covered_grant_method() -> None:
    js = JS.read_text(encoding="utf-8")
    assert set(re.findall(r"ai_call_center\.api\.[\w.]+", js)) == {GRANT_METHOD}
    assert "method: GRANT_METHOD" in js
    assert js.count("frappe.call(") == 1
    assert not re.search(
        r"\b(getGrant|grant_new|validate|complete)\s*:", js
    )  # no other AI method called


def test_the_desk_script_never_stores_logs_or_puts_the_token_in_a_url() -> None:
    js = JS.read_text(encoding="utf-8")
    for needle in (
        "localStorage",
        "sessionStorage",
        "indexedDB",
        "document.cookie",
        "console.",
        "location",
    ):
        assert needle not in js, needle
    # Every separate-window open passes a configured launch URL, never a value built from the token.
    calls = re.findall(r"openSeparateWindow\(([^)]*)\)", js)
    assert calls and all(arg.strip() in ("targets.nod", "joinUrl", "url") for arg in calls), calls
    assert "noopener,noreferrer" in js
    assert "handoff_token" not in "".join(re.findall(r"window\.open\([^;]*", js))


def test_the_desk_script_is_valid_javascript() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    result = subprocess.run([node, "--check", str(JS)], capture_output=True, text=True, check=False)  # noqa: S603 - fixed argv
    assert result.returncode == 0, result.stderr


def test_hooks_register_the_desk_script_and_the_boot_hook() -> None:
    hooks = HOOKS.read_text(encoding="utf-8")
    assert 'app_include_js = ["/assets/ai_call_center/js/acc_desk.js"]' in hooks
    assert 'extend_bootinfo = ["ai_call_center.desk_boot.extend_bootinfo"]' in hooks
