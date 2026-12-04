"""Settings validation and secret-handling tests."""

import json
import os
import secrets
import subprocess
import sys
import traceback
from collections.abc import Mapping
from pathlib import Path

import pytest
from pydantic import ValidationError
from pydantic_settings import EnvSettingsSource, SettingsError

from gateway.actor import Role
from gateway.app import create_app
from gateway.settings import Settings, SettingsConfigurationError, load_settings
from tests.helpers import sha256_hex

REPO_ROOT = Path(__file__).resolve().parent.parent


def _credentials_env(**entries: Mapping[str, object]) -> str:
    return json.dumps(entries)


def _valid_entry() -> dict[str, object]:
    return {
        "token_sha256": sha256_hex(secrets.token_urlsafe(32)),
        "roles": ["receptionist_service"],
    }


def test_loads_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = _valid_entry()
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "dev")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", _credentials_env(receptionist=entry))

    settings = Settings()  # type: ignore[call-arg]

    assert settings.environment == "dev"
    assert settings.expose_api_docs is False
    credential = settings.service_credentials["receptionist"]
    assert credential.roles == frozenset({Role.RECEPTIONIST_SERVICE})
    assert credential.token_sha256.get_secret_value() == entry["token_sha256"]


def test_uppercase_hash_is_normalized(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = _valid_entry()
    digest = str(entry["token_sha256"])
    entry["token_sha256"] = digest.upper()
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "test")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", _credentials_env(svc=entry))

    settings = Settings()  # type: ignore[call-arg]

    assert settings.service_credentials["svc"].token_sha256.get_secret_value() == digest


def test_create_app_fails_fast_without_configuration() -> None:
    with pytest.raises(SettingsConfigurationError) as excinfo:
        create_app()
    assert excinfo.value.issues == (
        ("GATEWAY_ENVIRONMENT", "missing"),
        ("GATEWAY_SERVICE_CREDENTIALS", "missing"),
    )


@pytest.mark.parametrize("missing", ["GATEWAY_ENVIRONMENT", "GATEWAY_SERVICE_CREDENTIALS"])
def test_missing_required_setting(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "test")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", _credentials_env(svc=_valid_entry()))
    monkeypatch.delenv(missing)

    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]


@pytest.mark.parametrize("environment", ["prod", "production", "", "TEST"])
def test_unknown_environment_rejected(monkeypatch: pytest.MonkeyPatch, environment: str) -> None:
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", environment)
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", _credentials_env(svc=_valid_entry()))

    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]


def test_empty_credential_mapping_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "test")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", "{}")

    with pytest.raises(ValidationError, match="at least one service credential"):
        Settings()  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "bad_hash",
    [
        "",
        "abc",
        "z" * 64,
        "a" * 63,
        "a" * 65,
        "sha256:" + "a" * 64,
    ],
)
def test_malformed_hash_rejected(monkeypatch: pytest.MonkeyPatch, bad_hash: str) -> None:
    entry = {"token_sha256": bad_hash, "roles": ["receptionist_service"]}
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "test")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", _credentials_env(svc=entry))

    with pytest.raises(ValidationError, match="64 hexadecimal characters"):
        Settings()  # type: ignore[call-arg]


@pytest.mark.parametrize("roles", [["superuser"], ["receptionist_service", "admin"], []])
def test_unknown_or_empty_roles_rejected(monkeypatch: pytest.MonkeyPatch, roles: list[str]) -> None:
    entry = {"token_sha256": sha256_hex(secrets.token_urlsafe(32)), "roles": roles}
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "test")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", _credentials_env(svc=entry))

    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]


def test_raw_token_field_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = {**_valid_entry(), "token": secrets.token_urlsafe(32)}
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "test")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", _credentials_env(svc=entry))

    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]


@pytest.mark.parametrize("service_id", ["", "Bad", "has space", "x" * 65, "-lead"])
def test_invalid_service_id_rejected(monkeypatch: pytest.MonkeyPatch, service_id: str) -> None:
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "test")
    monkeypatch.setenv(
        "GATEWAY_SERVICE_CREDENTIALS", _credentials_env(**{service_id: _valid_entry()})
    )

    with pytest.raises(ValidationError, match="service ids"):
        Settings()  # type: ignore[call-arg]


def test_duplicate_hash_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = _valid_entry()
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "test")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", _credentials_env(one=entry, two=entry))

    with pytest.raises(ValidationError, match="distinct token_sha256"):
        Settings()  # type: ignore[call-arg]


def test_malformed_json_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "test")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", "{not json")

    with pytest.raises(SettingsError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert "{not json" not in str(excinfo.value)


@pytest.mark.parametrize("environment", ["dev", "test"])
def test_api_docs_allowed_in_dev_and_test(
    monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", environment)
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", _credentials_env(svc=_valid_entry()))
    monkeypatch.setenv("GATEWAY_EXPOSE_API_DOCS", "true")

    assert Settings().expose_api_docs is True  # type: ignore[call-arg]


def test_api_docs_rejected_in_demo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "demo")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", _credentials_env(svc=_valid_entry()))
    monkeypatch.setenv("GATEWAY_EXPOSE_API_DOCS", "true")

    with pytest.raises(ValidationError, match="expose_api_docs"):
        Settings()  # type: ignore[call-arg]


def test_secrets_absent_from_repr_str_and_dump(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = _valid_entry()
    digest = str(entry["token_sha256"])
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "test")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", _credentials_env(svc=entry))

    settings = Settings()  # type: ignore[call-arg]

    for rendered in (
        repr(settings),
        str(settings),
        settings.model_dump_json(),
        str(settings.model_dump()),
        repr(settings.service_credentials["svc"]),
    ):
        assert digest not in rendered
        assert digest.upper() not in rendered


def test_secrets_absent_from_validation_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bad entry must not echo the configured hashes of other entries."""
    good = _valid_entry()
    good_digest = str(good["token_sha256"])
    bad_value = "f" * 63
    bad = {"token_sha256": bad_value, "roles": ["receptionist_service"]}
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "test")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", _credentials_env(good=good, bad=bad))

    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]

    message = str(excinfo.value)
    assert good_digest not in message
    assert bad_value not in message


# --- Sanitized startup errors -------------------------------------------------


def _secret_key_config() -> tuple[str, str]:
    """A raw-token-looking service id whose entry fails nested validation."""
    secret_key = "tok_" + secrets.token_hex(24)
    credentials = _credentials_env(
        **{secret_key: {"token_sha256": "not-a-hash", "roles": ["receptionist_service"]}}
    )
    return secret_key, credentials


def _rendered(exc: BaseException) -> str:
    return "".join(traceback.format_exception(exc))


def test_unsanitized_error_would_leak_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Precondition: pydantic's own error renders the mapping key in its location."""
    secret_key, credentials = _secret_key_config()
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "test")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", credentials)

    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert secret_key in str(excinfo.value)


def test_startup_error_hides_secret_looking_key(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_key, credentials = _secret_key_config()
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "test")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", credentials)

    with pytest.raises(SettingsConfigurationError) as excinfo:
        create_app()

    exc = excinfo.value
    assert exc.issues == (("GATEWAY_SERVICE_CREDENTIALS", "invalid"),)
    assert exc.__cause__ is None
    assert exc.__context__ is None
    assert exc.__suppress_context__ is True
    for rendered in (str(exc), repr(exc), _rendered(exc)):
        assert secret_key not in rendered
        assert "not-a-hash" not in rendered
        assert "token_sha256" not in rendered
        assert "GATEWAY_SERVICE_CREDENTIALS" in rendered


@pytest.mark.parametrize(
    ("env", "issues"),
    [
        (
            {},
            (("GATEWAY_ENVIRONMENT", "missing"), ("GATEWAY_SERVICE_CREDENTIALS", "missing")),
        ),
        (
            {"GATEWAY_ENVIRONMENT": "prod", "GATEWAY_SERVICE_CREDENTIALS": "VALID"},
            (("GATEWAY_ENVIRONMENT", "invalid"),),
        ),
        (
            {"GATEWAY_ENVIRONMENT": "test", "GATEWAY_SERVICE_CREDENTIALS": "{not json"},
            (("GATEWAY_SERVICE_CREDENTIALS", "unparseable"),),
        ),
        (
            {
                "GATEWAY_ENVIRONMENT": "test",
                "GATEWAY_SERVICE_CREDENTIALS": "VALID",
                "GATEWAY_EXPOSE_API_DOCS": "maybe",
            },
            (("GATEWAY_EXPOSE_API_DOCS", "invalid"),),
        ),
        (
            {
                "GATEWAY_ENVIRONMENT": "demo",
                "GATEWAY_SERVICE_CREDENTIALS": "VALID",
                "GATEWAY_EXPOSE_API_DOCS": "true",
            },
            (("GATEWAY_SETTINGS", "invalid"),),
        ),
    ],
)
def test_load_settings_reports_fixed_names_and_reasons(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], issues: tuple[tuple[str, str], ...]
) -> None:
    valid = _credentials_env(svc=_valid_entry())
    for name, value in env.items():
        monkeypatch.setenv(name, valid if value == "VALID" else value)

    with pytest.raises(SettingsConfigurationError) as excinfo:
        load_settings()

    assert excinfo.value.issues == issues
    assert excinfo.value.__context__ is None
    assert "{not json" not in _rendered(excinfo.value)


def test_load_settings_returns_valid_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "test")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", _credentials_env(svc=_valid_entry()))

    assert load_settings().environment == "test"


def test_duplicate_service_id_rejected_without_echoing_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_key = "tok_" + secrets.token_hex(24)
    first = json.dumps(_valid_entry())
    second = json.dumps(_valid_entry())
    raw = f'{{"{secret_key}": {first}, "{secret_key}": {second}}}'
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "test")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", raw)

    with pytest.raises(SettingsConfigurationError) as excinfo:
        load_settings()

    assert excinfo.value.issues == (("GATEWAY_SERVICE_CREDENTIALS", "duplicate_key"),)
    assert excinfo.value.__context__ is None
    assert secret_key not in _rendered(excinfo.value)


def test_duplicate_nested_key_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    digest = sha256_hex(secrets.token_urlsafe(32))
    raw = (
        '{"svc": {"token_sha256": "' + digest + '", '
        '"roles": ["receptionist_service"], "roles": ["automation_service"]}}'
    )
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "test")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", raw)

    with pytest.raises(SettingsConfigurationError) as excinfo:
        load_settings()

    assert excinfo.value.issues == (("GATEWAY_SERVICE_CREDENTIALS", "duplicate_key"),)
    assert digest not in _rendered(excinfo.value)


def test_unknown_gateway_variable_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """A typo such as GATEWAY_EXPOSE_API_DOC must not silently fall back to a default."""
    marker = "marker-" + secrets.token_hex(8)
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "test")
    monkeypatch.setenv("GATEWAY_SERVICE_CREDENTIALS", _credentials_env(svc=_valid_entry()))
    monkeypatch.setenv("GATEWAY_EXPOSE_API_DOC", marker)

    with pytest.raises(SettingsConfigurationError) as excinfo:
        load_settings()

    assert excinfo.value.issues == (("GATEWAY_*", "unknown_setting"),)
    rendered = _rendered(excinfo.value)
    assert marker not in rendered
    assert "GATEWAY_EXPOSE_API_DOC" not in rendered


def test_unknown_gateway_variable_reported_with_other_issues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GATEWAY_EXPOSE_API_DOC", "true")

    with pytest.raises(SettingsConfigurationError) as excinfo:
        load_settings()

    assert excinfo.value.issues == (
        ("GATEWAY_*", "unknown_setting"),
        ("GATEWAY_ENVIRONMENT", "missing"),
        ("GATEWAY_SERVICE_CREDENTIALS", "missing"),
    )


# --- Case-colliding variable names --------------------------------------------
# Plain dicts are passed to load_settings so both spellings can coexist on any
# OS (Windows os.environ is case-insensitive; Linux's is not).

_SETTING_NAMES = ("GATEWAY_ENVIRONMENT", "GATEWAY_SERVICE_CREDENTIALS", "GATEWAY_EXPOSE_API_DOCS")


def _base_environ() -> dict[str, str]:
    return {
        "GATEWAY_ENVIRONMENT": "test",
        "GATEWAY_SERVICE_CREDENTIALS": _credentials_env(svc=_valid_entry()),
    }


def _two_valid_values(setting: str) -> tuple[str, str]:
    if setting == "GATEWAY_ENVIRONMENT":
        return "test", "dev"
    if setting == "GATEWAY_EXPOSE_API_DOCS":
        return "false", "true"
    return _credentials_env(current=_valid_entry()), _credentials_env(stale=_valid_entry())


def test_every_setting_is_covered_by_case_collision_tests() -> None:
    """A new setting must be added to _SETTING_NAMES (and so to the tests below)."""
    expected = {f"GATEWAY_{name.upper()}" for name in Settings.model_fields}
    assert expected == set(_SETTING_NAMES)


@pytest.mark.parametrize("setting", _SETTING_NAMES)
@pytest.mark.parametrize("upper_first", [True, False], ids=["upper-first", "lower-first"])
def test_case_colliding_setting_rejected(setting: str, *, upper_first: bool) -> None:
    upper_value, lower_value = _two_valid_values(setting)
    spellings = [(setting, upper_value), (setting.lower(), lower_value)]
    if not upper_first:
        spellings.reverse()
    environ = {k: v for k, v in _base_environ().items() if k != setting}
    environ.update(spellings)

    with pytest.raises(SettingsConfigurationError) as excinfo:
        load_settings(environ)

    assert excinfo.value.issues == ((setting, "ambiguous_case"),)
    assert excinfo.value.__context__ is None
    rendered = _rendered(excinfo.value)
    for name, value in spellings:
        if setting == "GATEWAY_SERVICE_CREDENTIALS":
            # Short enum values ("test", "true") occur in traceback paths anyway.
            assert value not in rendered
        if name != setting:
            assert name not in rendered


@pytest.mark.parametrize("setting", _SETTING_NAMES)
def test_three_spellings_of_one_setting_rejected(setting: str) -> None:
    value, _ = _two_valid_values(setting)
    environ = {k: v for k, v in _base_environ().items() if k != setting}
    mixed = "Gateway_" + setting.removeprefix("GATEWAY_").lower()
    environ.update({setting: value, setting.lower(): value, mixed: value})

    with pytest.raises(SettingsConfigurationError) as excinfo:
        load_settings(environ)

    assert excinfo.value.issues == ((setting, "ambiguous_case"),)


@pytest.mark.parametrize("upper_first", [True, False], ids=["upper-first", "lower-first"])
def test_case_colliding_unknown_variable_rejected(*, upper_first: bool) -> None:
    marker = "marker-" + secrets.token_hex(8)
    spellings = [("GATEWAY_EXPOSE_API_DOC", marker), ("gateway_expose_api_doc", marker)]
    if not upper_first:
        spellings.reverse()
    environ = {**_base_environ(), **dict(spellings)}

    with pytest.raises(SettingsConfigurationError) as excinfo:
        load_settings(environ)

    assert excinfo.value.issues == (
        ("GATEWAY_*", "ambiguous_case"),
        ("GATEWAY_*", "unknown_setting"),
    )
    rendered = _rendered(excinfo.value)
    assert marker not in rendered
    assert "EXPOSE_API_DOC:" not in rendered.upper()


def test_case_collision_fails_before_values_are_parsed() -> None:
    """Even an unparseable value is not touched: only ambiguous_case is reported."""
    environ = {
        "GATEWAY_ENVIRONMENT": "test",
        "GATEWAY_SERVICE_CREDENTIALS": "{not json",
        "gateway_service_credentials": "{not json either",
    }

    with pytest.raises(SettingsConfigurationError) as excinfo:
        load_settings(environ)

    assert excinfo.value.issues == (("GATEWAY_SERVICE_CREDENTIALS", "ambiguous_case"),)


@pytest.mark.parametrize("setting", _SETTING_NAMES)
def test_single_lowercase_spelling_still_loads(setting: str) -> None:
    _, value = _two_valid_values(setting)
    environ = {k: v for k, v in _base_environ().items() if k != setting}
    environ[setting.lower()] = value

    settings = load_settings(environ)

    if setting == "GATEWAY_ENVIRONMENT":
        assert settings.environment == "dev"
    elif setting == "GATEWAY_EXPOSE_API_DOCS":
        assert settings.expose_api_docs is True
    else:
        assert set(settings.service_credentials) == {"stale"}


def test_all_lowercase_environment_loads() -> None:
    environ = {name.lower(): value for name, value in _base_environ().items()}

    assert load_settings(environ).environment == "test"


def test_injected_environ_replaces_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Checks and parsing read the same mapping; os.environ is not consulted."""
    monkeypatch.setenv("GATEWAY_ENVIRONMENT", "demo")
    monkeypatch.setenv("GATEWAY_TYPO", "x")

    assert load_settings(_base_environ()).environment == "test"


def test_non_ascii_case_variant_is_unknown_not_silently_ignored() -> None:
    """Dotless i uppercases to I but does not lowercase to i.

    The env source matches lowercased names, so it ignores this variable; the
    checks use the same normalization and report it instead of treating it as
    GATEWAY_ENVIRONMENT.
    """
    environ = {**_base_environ(), "GATEWAY_ENV\u0131RONMENT": "dev"}

    with pytest.raises(SettingsConfigurationError) as excinfo:
        load_settings(environ)

    assert excinfo.value.issues == (("GATEWAY_*", "unknown_setting"),)


def test_service_credentials_is_the_only_complex_field() -> None:
    """load_settings maps every SettingsError to GATEWAY_SERVICE_CREDENTIALS.

    That is correct only while it is the sole field the env source decodes as
    JSON. Adding another complex field must revisit that mapping.
    """
    source = EnvSettingsSource(Settings)
    complex_fields = [
        name for name, field in Settings.model_fields.items() if source.field_is_complex(field)
    ]
    assert complex_fields == ["service_credentials"]


# --- Real uvicorn startup (hermetic subprocess) -------------------------------

# Only what the interpreter and asyncio need to start. Nothing UVICORN_* or
# GATEWAY_* is inherited: UVICORN_ENV_FILE, for example, would make uvicorn load
# a dotenv file before the factory runs.
_INHERITED_ENV = (
    ("PATH", "SYSTEMROOT", "COMSPEC", "TEMP", "TMP") if sys.platform == "win32" else ("PATH",)
)


def _hermetic_env(extra: Mapping[str, str]) -> dict[str, str]:
    env = {name: os.environ[name] for name in _INHERITED_ENV if name in os.environ}
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(extra)
    return env


def _run_uvicorn_factory(
    credentials: str, extra_args: tuple[str, ...] = ()
) -> subprocess.CompletedProcess[str]:
    env = _hermetic_env({"GATEWAY_ENVIRONMENT": "test", "GATEWAY_SERVICE_CREDENTIALS": credentials})
    command = [
        sys.executable,
        "-m",
        "uvicorn",
        "--factory",
        "--app-dir",
        "src",
        "gateway.app:create_app",
        "--host",
        "127.0.0.1",
        "--port",
        "0",
        *extra_args,
    ]
    # Startup fails before binding; the timeout only guards against a hang.
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        command, cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=60, check=False
    )


def test_uvicorn_factory_startup_output_hides_secret_looking_key() -> None:
    """End to end: the real ``uvicorn --factory`` command prints no key or value."""
    secret_key, credentials = _secret_key_config()

    result = _run_uvicorn_factory(credentials)

    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "SettingsConfigurationError" in output
    assert "GATEWAY_SERVICE_CREDENTIALS: invalid" in output
    assert "unknown_setting" not in output
    assert secret_key not in output
    assert "not-a-hash" not in output
    assert "ValidationError" not in output


def _marker_dotenv(tmp_path: Path) -> tuple[Path, str]:
    marker = "tok_" + secrets.token_hex(24)
    dotenv = tmp_path / "synthetic.env"
    dotenv.write_text(f"GATEWAY_DOTENV_MARKER={marker}\n", encoding="utf-8")
    return dotenv, marker


def test_uvicorn_dotenv_marker_is_detected_when_loaded(tmp_path: Path) -> None:
    """Positive control: a dotenv that uvicorn does load surfaces as unknown_setting."""
    dotenv, marker = _marker_dotenv(tmp_path)
    _, credentials = _secret_key_config()

    result = _run_uvicorn_factory(credentials, ("--env-file", str(dotenv)))

    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "GATEWAY_*: unknown_setting" in output
    assert marker not in output


def test_uvicorn_subprocess_ignores_inherited_uvicorn_env_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A host UVICORN_ENV_FILE or GATEWAY_* variable must not reach the subprocess."""
    dotenv, marker = _marker_dotenv(tmp_path)
    monkeypatch.setenv("UVICORN_ENV_FILE", str(dotenv))
    monkeypatch.setenv("GATEWAY_INHERITED_MARKER", marker)
    _, credentials = _secret_key_config()

    result = _run_uvicorn_factory(credentials)

    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "GATEWAY_SERVICE_CREDENTIALS: invalid" in output
    assert "unknown_setting" not in output
    assert marker not in output
