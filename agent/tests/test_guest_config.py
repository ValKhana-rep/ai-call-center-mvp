"""S1-3: the guest endpoint configuration: off by default, strict and name-only when on."""

from __future__ import annotations

import pytest

from receptionist.config import ConfigError, GuestTokenSettings, load_guest_token_settings

ORIGIN = "https://site.example.test"
SECRET_VALUE = "MARKER-livekit-secret-synthetic-0123456789"


def base_env(tmp_path: object, **extra: str) -> dict[str, str]:
    env = {
        "GUEST_TOKEN_ENABLED": "true",
        "HANDOFF_ENDPOINT_ENABLED": "true",
        "GUEST_TOKEN_ORIGIN": ORIGIN,
        "GUEST_LEDGER_PATH": str(tmp_path / "ledger" / "guest.sqlite3"),  # type: ignore[operator]
        "LIVEKIT_URL": "wss://livekit.example.test",
        "LIVEKIT_API_SECRET": SECRET_VALUE,
    }
    env.update(extra)
    return env


def test_the_guest_endpoint_is_off_by_default(tmp_path: object) -> None:
    assert load_guest_token_settings({}) is None
    assert load_guest_token_settings({"GUEST_TOKEN_ENABLED": "false"}) is None
    assert load_guest_token_settings({"GUEST_TOKEN_ENABLED": ""}) is None


def test_enabling_the_guest_endpoint_without_the_handoff_listener_is_refused(
    tmp_path: object,
) -> None:
    env = base_env(tmp_path)
    env["HANDOFF_ENDPOINT_ENABLED"] = "false"
    with pytest.raises(ConfigError, match="HANDOFF_ENDPOINT_ENABLED"):
        load_guest_token_settings(env)


@pytest.mark.parametrize(
    "origin",
    [
        "*",
        "https://a.example.test,https://b.example.test",
        "https://*.example.test",
        "ftp://x.example.test",
    ],
)
def test_wildcard_and_multiple_origins_are_refused(tmp_path: object, origin: str) -> None:
    with pytest.raises(ConfigError) as info:
        load_guest_token_settings(base_env(tmp_path, GUEST_TOKEN_ORIGIN=origin))
    assert "GUEST_TOKEN_ORIGIN" in str(info.value)
    assert origin not in str(info.value)  # names the variable, never the value


def test_a_valid_configuration_loads_with_safe_defaults(tmp_path: object) -> None:
    settings = load_guest_token_settings(base_env(tmp_path))
    assert isinstance(settings, GuestTokenSettings)
    assert settings.origin == ORIGIN
    assert settings.trusted_proxies == ("127.0.0.1/32", "::1/128")
    assert settings.real_ip_header is None and settings.max_concurrent == 1
    assert settings.campaign == "acc-ah-protocol"
    assert SECRET_VALUE not in repr(settings)


def test_trusted_proxies_are_cidrs_and_never_everyone(tmp_path: object) -> None:
    ok = load_guest_token_settings(
        base_env(tmp_path, GUEST_TRUSTED_PROXIES="172.18.0.1, 10.0.0.0/8")
    )
    assert ok is not None and ok.trusted_proxies == ("172.18.0.1/32", "10.0.0.0/8")
    with pytest.raises(ConfigError, match="GUEST_TRUSTED_PROXIES"):
        load_guest_token_settings(base_env(tmp_path, GUEST_TRUSTED_PROXIES="0.0.0.0/0"))
    with pytest.raises(ConfigError, match="GUEST_TRUSTED_PROXIES"):
        load_guest_token_settings(base_env(tmp_path, GUEST_TRUSTED_PROXIES="not-a-network"))


def test_the_header_name_and_the_concurrency_are_validated(tmp_path: object) -> None:
    with pytest.raises(ConfigError, match="GUEST_REAL_IP_HEADER"):
        load_guest_token_settings(base_env(tmp_path, GUEST_REAL_IP_HEADER="X Bad:Name"))
    with pytest.raises(ConfigError, match="GUEST_MAX_CONCURRENT"):
        load_guest_token_settings(base_env(tmp_path, GUEST_MAX_CONCURRENT="0"))
    ok = load_guest_token_settings(
        base_env(tmp_path, GUEST_REAL_IP_HEADER="X-Real-IP", GUEST_MAX_CONCURRENT="2")
    )
    assert ok is not None and ok.real_ip_header == "X-Real-IP" and ok.max_concurrent == 2


def test_the_ledger_path_must_be_absolute_and_present(tmp_path: object) -> None:
    env = base_env(tmp_path)
    env["GUEST_LEDGER_PATH"] = "relative/guest.sqlite3"
    with pytest.raises(ConfigError, match="GUEST_LEDGER_PATH"):
        load_guest_token_settings(env)
    env.pop("GUEST_LEDGER_PATH")
    with pytest.raises(ConfigError, match="GUEST_LEDGER_PATH"):
        load_guest_token_settings(env)


def test_an_invalid_flag_is_refused(tmp_path: object) -> None:
    with pytest.raises(ConfigError, match="GUEST_TOKEN_ENABLED"):
        load_guest_token_settings(base_env(tmp_path, GUEST_TOKEN_ENABLED="maybe"))
