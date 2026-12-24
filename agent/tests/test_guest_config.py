"""S1-3: the guest endpoint configuration: off by default, strict and name-only when on."""

from __future__ import annotations

import base64
import hashlib

import pytest

from receptionist.config import (
    ConfigError,
    GuestTokenSettings,
    load_guest_token_settings,
    load_handoff_settings,
)
from tests.guest_support import ADMISSION_KEY_RAW, ADMISSION_KEY_TEXT
from tests.test_handoff_endpoint import ENV as HANDOFF_ENV

ORIGIN = "https://site.example.test"
SECRET_VALUE = "MARKER-livekit-secret-synthetic-0123456789"
# Synthetic HMAC-normalisation vectors (not key-shaped): one, two, and one longer than the block.
KEY_ONE_RAW = b"admission-test-key-one-" * 2
KEY_TWO_RAW = b"admission-test-key-two-" * 2
KEY_LONG_RAW = b"admission-test-key-long-" * 4  # 96 bytes: hashed by HMAC before use


def _text(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def base_env(tmp_path: object, **extra: str) -> dict[str, str]:
    env = {
        "GUEST_TOKEN_ENABLED": "true",
        "HANDOFF_ENDPOINT_ENABLED": "true",
        "ACC_CALL_ALLOWED_ORIGINS": ORIGIN,
        "GUEST_LEDGER_PATH": str(tmp_path / "ledger" / "guest.sqlite3"),  # type: ignore[operator]
        "LIVEKIT_URL": "wss://livekit.example.test",
        "LIVEKIT_API_SECRET": SECRET_VALUE,
        "ACC_CALL_ADMISSION_KEY": ADMISSION_KEY_TEXT,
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
    "origins",
    [
        "*",
        "https://*.example.test",
        "ftp://x.example.test",
        "https://a.example.test/path",
        "https://a.example.test,",
        ",".join(f"https://o{index}.example.test" for index in range(9)),
    ],
)
def test_wildcard_and_unlisted_origins_are_refused(tmp_path: object, origins: str) -> None:
    with pytest.raises(ConfigError) as info:
        load_guest_token_settings(base_env(tmp_path, ACC_CALL_ALLOWED_ORIGINS=origins))
    assert "ACC_CALL_ALLOWED_ORIGINS" in str(info.value)
    assert origins not in str(info.value)  # names the variable, never the value


@pytest.mark.parametrize("variable", ["HANDOFF_STAFF_ORIGINS", "ACC_CALL_ALLOWED_ORIGINS"])
@pytest.mark.parametrize("origin", ["https://desk.invalid:", "http://[::1]:"])
def test_an_origin_with_an_empty_port_stops_the_start(
    tmp_path: object, variable: str, origin: str
) -> None:
    with pytest.raises(ConfigError, match=variable):
        if variable == "HANDOFF_STAFF_ORIGINS":
            staff = {k: v for k, v in HANDOFF_ENV.items() if k != "HANDOFF_STAFF_ORIGIN"}
            load_handoff_settings({**staff, variable: origin})
        else:
            load_guest_token_settings(base_env(tmp_path, **{variable: origin}))


def test_the_origin_list_is_exact_and_deduplicated(tmp_path: object) -> None:
    settings = load_guest_token_settings(
        base_env(
            tmp_path,
            ACC_CALL_ALLOWED_ORIGINS=f"{ORIGIN}, https://b.example.test,{ORIGIN}",
        )
    )
    assert settings is not None
    assert settings.origins == (ORIGIN, "https://b.example.test")
    with pytest.raises(ConfigError, match="ACC_CALL_ALLOWED_ORIGINS is required"):
        load_guest_token_settings(base_env(tmp_path, ACC_CALL_ALLOWED_ORIGINS=""))


def test_a_valid_configuration_loads_with_safe_defaults(tmp_path: object) -> None:
    settings = load_guest_token_settings(base_env(tmp_path))
    assert isinstance(settings, GuestTokenSettings)
    assert settings.origins == (ORIGIN,)
    assert settings.trusted_proxies == ("127.0.0.1/32", "::1/128")
    assert settings.real_ip_header is None and settings.max_concurrent == 1
    assert settings.campaign == "acc-ah-protocol"
    assert SECRET_VALUE not in repr(settings) and ADMISSION_KEY_TEXT not in repr(settings)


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


def test_the_admission_key_is_required_and_validated(tmp_path: object) -> None:
    env = base_env(tmp_path)
    env.pop("ACC_CALL_ADMISSION_KEY")
    with pytest.raises(ConfigError, match="ACC_CALL_ADMISSION_KEY"):
        load_guest_token_settings(env)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(base64.urlsafe_b64encode(b"x" * 31).rstrip(b"=").decode(), id="31-bytes"),
        pytest.param(ADMISSION_KEY_TEXT + "=", id="padded"),
        pytest.param("MARKER-not+base64url", id="not-base64url"),
    ],
)
def test_a_bad_admission_key_names_the_variable_not_the_value(tmp_path: object, value: str) -> None:
    with pytest.raises(ConfigError) as info:
        load_guest_token_settings(base_env(tmp_path, ACC_CALL_ADMISSION_KEY=value))
    assert "ACC_CALL_ADMISSION_KEY" in str(info.value)
    assert value not in str(info.value)


@pytest.mark.parametrize(
    "livekit_secret",
    [
        pytest.param(ADMISSION_KEY_TEXT, id="same-text"),
        # the same bytes LiveKit signs with (the UTF-8 of the secret), in a different encoding
        pytest.param(ADMISSION_KEY_RAW.decode("ascii"), id="same-bytes-other-encoding"),
    ],
)
def test_the_admission_key_must_differ_from_the_livekit_secret(
    tmp_path: object, livekit_secret: str
) -> None:
    with pytest.raises(ConfigError, match="must be its own key") as info:
        load_guest_token_settings(base_env(tmp_path, LIVEKIT_API_SECRET=livekit_secret))
    assert livekit_secret not in str(info.value)
    assert ADMISSION_KEY_TEXT not in str(info.value)
    assert ADMISSION_KEY_RAW.decode("ascii") not in str(info.value)


@pytest.mark.parametrize(
    ("admission_raw", "livekit_secret"),
    [
        # HMAC zero-pads a key to the block: K and K + NUL are the same HMAC key
        pytest.param(KEY_ONE_RAW, (KEY_ONE_RAW + b"\x00").decode("ascii"), id="trailing-zero-byte"),
        # a key longer than the block is replaced by its SHA-256 digest before use
        pytest.param(
            KEY_LONG_RAW,
            _text(hashlib.sha256(KEY_LONG_RAW).digest()),
            id="long-key-vs-its-sha256",
        ),
    ],
)
def test_hmac_equivalent_keys_are_refused_with_a_value_free_message(
    tmp_path: object, admission_raw: bytes, livekit_secret: str
) -> None:
    admission_text = _text(admission_raw)
    with pytest.raises(ConfigError, match="must be its own key") as info:
        load_guest_token_settings(
            base_env(
                tmp_path,
                ACC_CALL_ADMISSION_KEY=admission_text,
                LIVEKIT_API_SECRET=livekit_secret,
            )
        )
    assert admission_text not in str(info.value)
    assert livekit_secret not in str(info.value)
    assert admission_raw.decode("ascii") not in str(info.value)


def test_genuinely_different_keys_are_accepted(tmp_path: object) -> None:
    settings = load_guest_token_settings(
        base_env(
            tmp_path,
            ACC_CALL_ADMISSION_KEY=_text(KEY_ONE_RAW),
            LIVEKIT_API_SECRET=KEY_TWO_RAW.decode("ascii"),
        )
    )
    assert settings is not None
