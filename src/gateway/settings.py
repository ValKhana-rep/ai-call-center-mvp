"""Gateway settings loaded from ``GATEWAY_*`` environment variables.

Settings are validated once, when the application is created, so a bad
configuration fails fast instead of on the first request. :func:`load_settings`
turns validation failures into a sanitized :class:`SettingsConfigurationError`. Nothing here reads
a ``.env`` file: deployments export the variables themselves.
"""

import json
import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    SettingsError,
)

from gateway.actor import Role

_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_SERVICE_ID = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")

Environment = Literal["test", "dev", "demo"]


class ServiceCredential(BaseModel):
    """One service caller: the SHA-256 of its bearer token and its roles.

    Only the hash is configured. The raw token is never stored by the gateway.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    token_sha256: SecretStr
    roles: Annotated[frozenset[Role], Field(min_length=1)]

    @field_validator("token_sha256")
    @classmethod
    def _check_hash(cls, value: SecretStr) -> SecretStr:
        normalized = value.get_secret_value().strip().lower()
        if _SHA256_HEX.fullmatch(normalized) is None:
            # Never include the value in the message.
            raise ValueError("token_sha256 must be 64 hexadecimal characters")
        return SecretStr(normalized)


class _DuplicateKeyError(ValueError):
    """A JSON object in a ``GATEWAY_*`` value repeats a key.

    The message is fixed: the repeated key is never included.
    """

    def __init__(self) -> None:
        super().__init__("duplicate key in JSON object")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError
        result[key] = value
    return result


# The environment mapping :func:`load_settings` validates. ``None`` means the
# process environment. Set only for the duration of one ``load_settings`` call so
# the pre-parse checks and the env source always read the same mapping.
_ENVIRON: ContextVar[Mapping[str, str] | None] = ContextVar("_gateway_environ", default=None)


@contextmanager
def _use_environ(environ: Mapping[str, str]) -> Iterator[None]:
    token = _ENVIRON.set(environ)
    try:
        yield
    finally:
        _ENVIRON.reset(token)


def _normalize(name: str) -> str:
    """The key the env source matches on: pydantic-settings lowercases names.

    Every name check uses this same normalization, so a variable is "known",
    "unknown" or "colliding" exactly when the env source would treat it so.
    """
    return name.lower()


class _StrictJsonEnvSource(EnvSettingsSource):
    """Environment source whose JSON decoding rejects duplicate object keys.

    ``json.loads`` silently keeps the last of two equal keys, which would let a
    repeated service id (or a repeated nested key such as ``roles``) quietly
    override an earlier entry.

    It reads the mapping given to :func:`load_settings` (``os.environ`` by
    default), lowercasing names as pydantic-settings does.
    """

    def _load_env_vars(self) -> Mapping[str, str | None]:
        environ = _ENVIRON.get()
        if environ is None:
            environ = os.environ
        return {_normalize(name): value for name, value in environ.items()}

    def decode_complex_value(self, field_name: str, field: FieldInfo, value: Any) -> Any:
        return json.loads(value, object_pairs_hook=_reject_duplicate_keys)


class Settings(BaseSettings):
    """Validated gateway configuration."""

    model_config = SettingsConfigDict(
        env_prefix="GATEWAY_",
        env_file=None,
        secrets_dir=None,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    environment: Environment
    service_credentials: dict[str, ServiceCredential]
    expose_api_docs: bool = False

    @field_validator("service_credentials")
    @classmethod
    def _check_credentials(
        cls, value: dict[str, ServiceCredential]
    ) -> dict[str, ServiceCredential]:
        if not value:
            raise ValueError("at least one service credential is required")
        for service_id in value:
            if _SERVICE_ID.fullmatch(service_id) is None:
                raise ValueError(
                    "service ids must be 1-64 chars of lowercase letters, digits, '_', '.', '-'"
                )
        hashes = [cred.token_sha256.get_secret_value() for cred in value.values()]
        if len(set(hashes)) != len(hashes):
            raise ValueError("each service credential must have a distinct token_sha256")
        return value

    @model_validator(mode="after")
    def _check_docs_exposure(self) -> "Settings":
        if self.expose_api_docs and self.environment not in ("dev", "test"):
            raise ValueError("expose_api_docs is allowed only when environment is dev or test")
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Explicit init values and the process environment only; the dotenv and
        # secrets-dir sources are dropped entirely.
        return (init_settings, _StrictJsonEnvSource(settings_cls))


# Fixed, operator-facing names for each settings field. Error reports use only
# these names, never pydantic's locations: a location can contain a mapping key
# (for example a token mistakenly used as a service id).
_FIELD_ENV_NAMES = {
    "environment": "GATEWAY_ENVIRONMENT",
    "service_credentials": "GATEWAY_SERVICE_CREDENTIALS",
    "expose_api_docs": "GATEWAY_EXPOSE_API_DOCS",
}
_UNKNOWN_FIELD = "GATEWAY_*"
_MODEL_LEVEL = "GATEWAY_SETTINGS"
_PREFIX = _normalize("GATEWAY_")
_KNOWN = {_normalize(env_name): env_name for env_name in _FIELD_ENV_NAMES.values()}


class SettingsConfigurationError(RuntimeError):
    """Startup failure caused by invalid ``GATEWAY_*`` configuration.

    The message holds only fixed setting names and fixed reason codes
    (``missing``, ``invalid``, ``unknown_setting``, ``unparseable``,
    ``duplicate_key``, ``ambiguous_case``). It never
    includes configured values, mapping keys, or pydantic's rendered message.
    """

    def __init__(self, issues: tuple[tuple[str, str], ...]) -> None:
        self.issues = issues
        detail = "; ".join(f"{name}: {reason}" for name, reason in issues)
        super().__init__(f"invalid gateway configuration ({detail})")

    def __repr__(self) -> str:
        return f"SettingsConfigurationError(issues={self.issues!r})"


def _reason(error_type: str) -> str:
    if error_type == "missing":
        return "missing"
    if error_type == "extra_forbidden":
        return "unknown_setting"
    return "invalid"


def _issues_from(exc: ValidationError) -> tuple[tuple[str, str], ...]:
    found: set[tuple[str, str]] = set()
    for error in exc.errors(include_url=False, include_context=False, include_input=False):
        loc = error["loc"]
        name = _FIELD_ENV_NAMES.get(str(loc[0]), _UNKNOWN_FIELD) if loc else _MODEL_LEVEL
        found.add((name, _reason(error["type"])))
    return tuple(sorted(found)) or ((_MODEL_LEVEL, "invalid"),)


def _environment_issues(environ: Mapping[str, str]) -> set[tuple[str, str]]:
    """Pre-parse checks on the names of ``GATEWAY_*`` variables.

    ``unknown_setting``: a variable that matches no field (for example a typo).
    The env source ignores it, so a misspelled optional setting would otherwise
    silently fall back to its default.

    ``ambiguous_case``: two or more variables whose names differ only in case
    (possible on Linux, for example ``GATEWAY_SERVICE_CREDENTIALS`` and
    ``gateway_service_credentials``). The env source lowercases names and keeps
    whichever it sees last, so a stale value could silently win.

    Only fixed setting names are reported (``GATEWAY_*`` for unknown names),
    never a variable's actual name or value.
    """
    spellings: dict[str, int] = {}
    for name in environ:
        key = _normalize(name)
        if key.startswith(_PREFIX):
            spellings[key] = spellings.get(key, 0) + 1
    issues: set[tuple[str, str]] = set()
    for key, count in spellings.items():
        setting = _KNOWN.get(key)
        if setting is None:
            issues.add((_UNKNOWN_FIELD, "unknown_setting"))
        if count > 1:
            issues.add((setting or _UNKNOWN_FIELD, "ambiguous_case"))
    return issues


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Read :class:`Settings` from the environment, failing with a sanitized error.

    ``environ`` defaults to ``os.environ``; tests pass a plain mapping so they
    can supply names that differ only in case on any OS. Unknown ``GATEWAY_*``
    variables fail startup too, and names that differ only in case fail it
    before any value is parsed. Raises :class:`SettingsConfigurationError`,
    raised outside the ``except`` block and ``from None``, so neither the
    original exception nor its text is chained into the traceback.
    """
    if environ is None:
        environ = os.environ
    issues = _environment_issues(environ)
    if any(reason == "ambiguous_case" for _, reason in issues):
        # Which spelling the env source would use is arbitrary: fail fast
        # instead of validating an unpredictable value.
        raise SettingsConfigurationError(tuple(sorted(issues)))
    try:
        with _use_environ(environ):
            settings = Settings()  # type: ignore[call-arg]  # values come from the environment
    except ValidationError as exc:
        issues.update(_issues_from(exc))
    except SettingsError as exc:
        # SettingsError comes only from the env source failing to decode a
        # complex (JSON) value. GATEWAY_SERVICE_CREDENTIALS is the only complex
        # field; test_service_credentials_is_the_only_complex_field pins that.
        duplicate = isinstance(exc.__cause__, _DuplicateKeyError)
        issues.add(("GATEWAY_SERVICE_CREDENTIALS", "duplicate_key" if duplicate else "unparseable"))
    else:
        if not issues:
            return settings
    raise SettingsConfigurationError(tuple(sorted(issues))) from None
