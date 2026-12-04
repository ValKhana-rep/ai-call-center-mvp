"""Configuration, env-file parsing and credential handling for the acceptance scripts."""

import json
from pathlib import Path

import pytest

from acc_config import (
    SYNTHETIC_CONTACTS,
    ConfigError,
    Credential,
    default_evidence_root,
    is_loopback_or_tailnet,
    load_settings,
    parse_env_file,
    require_synthetic_contact,
    validate_docker_name,
    validate_endpoint,
    validate_run_id,
)

SEED_CONTACTS = (
    Path(__file__).resolve().parents[1]
    / "apps"
    / "ai_call_center"
    / "ai_call_center"
    / "seed"
    / "05_contact.json"
)

BASE = {"ACC_BASE_URL": "https://hub.example.test/", "ACC_SITE": "hub.example.test"}
FULL = {
    **BASE,
    "ACC_TRUSTED_RUNTIME_KEY": "tr-key-value",
    "ACC_TRUSTED_RUNTIME_SECRET": "tr-secret-value",
    "ACC_RECEPTIONIST_KEY": "rc-key-value",
    "ACC_RECEPTIONIST_SECRET": "rc-secret-value",
    "ACC_READBACK_KEY": "rb-key-value",
    "ACC_READBACK_SECRET": "rb-secret-value",
}


def test_parse_env_file_reads_plain_and_quoted_values_and_skips_noise() -> None:
    text = "\n".join(
        [
            "# comment",
            "ACC_SITE=demo.example.test",
            "ACC_BASE_URL='https://hub.example.test'",
            'ACC_NOTE="quoted"',
            "export BAD=1",
            "1BAD=2",
            "no equals sign",
        ]
    )
    values = parse_env_file(text)
    assert values == {
        "ACC_SITE": "demo.example.test",
        "ACC_BASE_URL": "https://hub.example.test",
        "ACC_NOTE": "quoted",
    }


def test_environment_overrides_env_file() -> None:
    settings = load_settings(
        {"ACC_SITE": "x.test"}, env_file_text="ACC_SITE=other.test\nACC_BASE_URL=https://x.test"
    )
    assert settings.site == "x.test"
    assert settings.base_url == "https://x.test"


def test_base_url_trailing_slash_is_removed() -> None:
    assert load_settings(BASE).base_url == "https://hub.example.test"


@pytest.mark.parametrize(
    "environ",
    [
        {"ACC_SITE": "s"},
        {"ACC_BASE_URL": "https://x.test"},
        {"ACC_BASE_URL": "ftp://x.test", "ACC_SITE": "s"},
    ],
)
def test_missing_or_bad_base_settings_are_refused(environ: dict[str, str]) -> None:
    with pytest.raises(ConfigError):
        load_settings(environ)


def test_missing_required_role_names_the_variables_not_values() -> None:
    environ = {**BASE, "ACC_TRUSTED_RUNTIME_KEY": "tr-key-value"}
    with pytest.raises(ConfigError) as excinfo:
        load_settings(environ, roles=("trusted_runtime",))
    message = str(excinfo.value)
    assert "ACC_TRUSTED_RUNTIME_SECRET" in message
    assert "tr-key-value" not in message


def test_loaded_credentials_are_available_by_role() -> None:
    settings = load_settings(FULL, roles=("trusted_runtime", "receptionist", "readback"))
    assert settings.credential("receptionist").label == "receptionist"


def test_credential_repr_and_str_hide_both_parts() -> None:
    cred = Credential("receptionist", "rc-key-value", "rc-secret-value")
    shown = f"{cred!r} {cred!s}"
    assert "rc-key-value" not in shown
    assert "rc-secret-value" not in shown
    assert "redacted" in shown


def test_authorization_header_is_frappe_token_form() -> None:
    cred = Credential("receptionist", "k1", "s1")
    assert cred.authorization_header() == "token k1:s1"


def test_empty_credential_parts_are_refused() -> None:
    with pytest.raises(ConfigError):
        Credential("receptionist", "", "s")


def test_unknown_role_is_refused() -> None:
    with pytest.raises(ConfigError):
        load_settings(FULL, roles=("administrator",))


@pytest.mark.parametrize("run_id", ["ab", "../x", "bad id", "x" * 65, ""])
def test_invalid_run_ids_are_refused(run_id: str) -> None:
    with pytest.raises(ConfigError):
        validate_run_id(run_id)


def test_valid_run_id_is_returned_unchanged() -> None:
    assert validate_run_id("e2e08-20261214.a") == "e2e08-20261214.a"


def test_default_evidence_root_is_under_home() -> None:
    assert default_evidence_root() == Path.home() / "acc-demo" / "evidence"


@pytest.mark.parametrize(
    "url",
    [
        "https://prod.example.com",  # another site
        "https://hub.example.test.evil.test",  # suffix trick
        "https://user:pw@hub.example.test",  # user info
        "https://hub.example.test/api",  # path
        "https://hub.example.test/?x=1",  # query
    ],
)
def test_endpoint_other_than_the_demo_site_is_refused(url: str) -> None:
    with pytest.raises(ConfigError):
        load_settings({"ACC_BASE_URL": url, "ACC_SITE": "hub.example.test"})


def test_expected_host_overrides_site_and_must_match() -> None:
    env = {"ACC_BASE_URL": "https://10.0.0.5:8000", "ACC_SITE": "demo.local"}
    with pytest.raises(ConfigError):
        load_settings(env)
    assert load_settings({**env, "ACC_EXPECTED_HOST": "10.0.0.5"}).base_url.endswith(":8000")
    with pytest.raises(ConfigError):
        load_settings({**env, "ACC_EXPECTED_HOST": "10.0.0.6"})


def test_endpoint_refusal_message_never_echoes_the_url() -> None:
    with pytest.raises(ConfigError) as excinfo:
        validate_endpoint("https://prod-secret.example.com", "hub.example.test")
    assert "prod-secret" not in str(excinfo.value)


def test_plain_http_is_refused_for_a_public_host_even_with_the_flag() -> None:
    env = {"ACC_BASE_URL": "http://hub.example.test", "ACC_SITE": "hub.example.test"}
    with pytest.raises(ConfigError, match="https"):
        load_settings(env)
    with pytest.raises(ConfigError, match="https"):
        load_settings({**env, "ACC_ALLOW_HTTP": "1"})


@pytest.mark.parametrize(
    "host", ["localhost", "127.0.0.1", "100.101.102.103", "hub.tail1234.ts.net"]
)
def test_plain_http_needs_a_loopback_or_tailnet_host_and_the_explicit_flag(host: str) -> None:
    env = {"ACC_BASE_URL": f"http://{host}:8000", "ACC_SITE": host}
    with pytest.raises(ConfigError, match="ACC_ALLOW_HTTP"):
        load_settings(env)  # no flag
    assert load_settings({**env, "ACC_ALLOW_HTTP": "1"}).base_url.startswith("http://")


def test_loopback_and_tailnet_detection() -> None:
    for host in ("localhost", "::1", "127.0.0.9", "100.64.0.1", "100.127.255.254", "a.ts.net"):
        assert is_loopback_or_tailnet(host)
    for host in ("10.0.0.5", "100.128.0.1", "192.168.1.9", "hub.example.test", "8.8.8.8"):
        assert not is_loopback_or_tailnet(host)


def test_https_needs_no_flag() -> None:
    assert load_settings(BASE).base_url.startswith("https://")


@pytest.mark.parametrize("contact", ["jordan.lee@example.test", " Alex.Rivera@Example.Test "])
def test_synthetic_contacts_are_accepted(contact: str) -> None:
    assert require_synthetic_contact(contact).endswith("@example.test")


@pytest.mark.parametrize(
    "contact",
    [
        "real.person@mail.invalid",
        "x@example.test.invalid",
        "@example.test",
        "a b@example.test",
        "",
        # ends in the synthetic domain but is NOT a seeded contact: refused
        "someone.else@example.test",
        "jordan.lee@example.test.invalid",
    ],
)
def test_non_synthetic_contacts_are_refused(contact: str) -> None:
    with pytest.raises(ConfigError):
        require_synthetic_contact(contact)


def test_the_contact_allowlist_is_exactly_the_seeded_contacts() -> None:
    """Drift test: the allowlist must equal the ``email_id`` of every Contact in the seed file."""
    seeded = {
        str(record["email_id"]).lower()
        for record in json.loads(SEED_CONTACTS.read_text(encoding="utf-8"))
        if record["doctype"] == "Contact"
    }
    assert seeded == set(SYNTHETIC_CONTACTS)


@pytest.mark.parametrize("name", ["-rf", "--all", "a b", "a;b", "a/b", "", ".hidden"])
def test_docker_names_that_could_be_options_or_paths_are_refused(name: str) -> None:
    with pytest.raises(ConfigError):
        validate_docker_name(name, "x")


def test_backend_container_and_service_names_load_with_defaults() -> None:
    settings = load_settings({**BASE, "ACC_BACKEND_CONTAINER": "demo-backend-1"})
    assert settings.backend_container == "demo-backend-1"
    assert (settings.frontend_service, settings.backend_service) == ("frontend", "backend")
    assert settings.worker_service is None  # deployment-specific: no default
    custom = load_settings({**BASE, "ACC_WORKER_SERVICE": "agent", "ACC_BACKEND_SERVICE": "erp"})
    assert (custom.worker_service, custom.backend_service) == ("agent", "erp")


def test_bad_container_or_project_names_in_settings_are_refused() -> None:
    with pytest.raises(ConfigError):
        load_settings({**BASE, "ACC_BACKEND_CONTAINER": "--privileged"})
    with pytest.raises(ConfigError):
        load_settings({**BASE, "ACC_WORKER_SERVICE": "a b"})
    with pytest.raises(ConfigError):
        load_settings({**BASE, "ACC_WORKER_CONTAINER": "--privileged"})
    with pytest.raises(ConfigError):
        load_settings({**BASE, "ACC_COMPOSE_PROJECT": "a b"})


def test_the_endpoint_host_must_equal_the_site_name_when_no_expected_host_is_set() -> None:
    with pytest.raises(ConfigError, match="ACC_SITE"):
        load_settings(
            {"ACC_BASE_URL": "https://other.example.test", "ACC_SITE": "hub.example.test"}
        )
    assert (
        load_settings(
            {"ACC_BASE_URL": "https://hub.example.test", "ACC_SITE": "hub.example.test"}
        ).site
        == "hub.example.test"
    )


def test_an_expected_host_replaces_the_site_name_as_the_only_accepted_host() -> None:
    env = {"ACC_BASE_URL": "https://hub.example.test", "ACC_SITE": "hub.example.test"}
    with pytest.raises(ConfigError, match="ACC_EXPECTED_HOST"):
        load_settings({**env, "ACC_EXPECTED_HOST": "10.0.0.5"})  # the site name no longer matches
