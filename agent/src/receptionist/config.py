"""Agent configuration from environment variables (names only in ``.env.example``).

Two independent choices, both configuration-only; nothing here contacts a provider:

* ``AGENT_VOICE_PROVIDER`` (INF-01): ``gemini-live`` (default; one speech-to-speech Gemini Live
  model through the official LiveKit Google plugin) or ``livekit-inference`` (the STT + LLM + TTS
  pipeline, kept as the fallback / comparison path).
* ``AGENT_LLM_PROVIDER`` / ``AGENT_LLM_MODEL`` choose the pipeline's *text* LLM (LiveKit Inference
  or an OpenAI-compatible endpoint such as OpenRouter; docs/12 §7.4 X5). They apply only to
  ``AGENT_VOICE_PROVIDER=livekit-inference`` and are refused with ``gemini-live``.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal
from urllib.parse import urlsplit

from receptionist.business_time import DEFAULT_BUSINESS_TIMEZONE, load_zone
from receptionist.guest_admission import admission_key_bytes
from receptionist.secrets import Secret

LlmProvider = Literal["livekit-inference", "openrouter"]
LLM_PROVIDERS: tuple[LlmProvider, ...] = ("livekit-inference", "openrouter")
# The starter's default LiveKit Inference model. OpenRouter has no default: the owner names a
# free model explicitly (D5: free models only).
DEFAULT_LIVEKIT_INFERENCE_MODEL = "google/gemma-4-31b-it"
VoiceProvider = Literal["gemini-live", "livekit-inference"]
VOICE_PROVIDERS: tuple[VoiceProvider, ...] = ("gemini-live", "livekit-inference")
DEFAULT_VOICE_PROVIDER: VoiceProvider = "gemini-live"  # owner decision 2026-12-02
# Gemini API identifiers (Google "Models" page, checked 2026-12-01; see README "Voice models").
# The owner's table maps onto them by changing ``AGENT_VOICE_MODEL`` only.
DEFAULT_GEMINI_LIVE_MODEL = "gemini-3.8-live"  # primary: "Gemini 3.8 Live"
GEMINI_LIVE_EXTENDED_THINKING_MODEL = "gemini-3.8-live-extended-thinking"
GEMINI_LIVE_FLASH_MODEL = "gemini-3.1-flash-live-preview"  # mapping of "3 Flash Live" unconfirmed
GEMINI_LIVE_FALLBACK_MODEL = "gemini-2.5-flash-native-audio-preview-12-2025"
DEFAULT_GEMINI_VOICE = "Puck"  # the plugin's and LiveKit docs' default voice
# google-genai 3.4.0 defaults to ``v1``; the Live socket then answers HTTP 404 for
# gemini-3.8-live (observed 2026-12-02, ``AQ.`` key) and ``v1beta`` connects. See README
# "Gemini API version".
DEFAULT_GEMINI_API_VERSION = "v1beta"
# Sliding-window context compression (call-token-api.md §6): once the context reaches this many
# tokens the Live session is compressed, so a call is not cut at the ~10-15 minute session limit.
# A fixed constant, not an environment setting; the bounds are checked by the tests.
CONTEXT_TRIGGER_TOKENS: Final[int] = 10_000
ThinkingLevel = Literal["minimal", "low", "medium", "high"]
THINKING_LEVELS: tuple[ThinkingLevel, ...] = ("minimal", "low", "medium", "high")
# Which ``thinking_level`` values each model accepts (LiveKit Gemini docs "Thinking" table and
# Google "Thinking in the Live API"). An empty set means "not configurable". A model that is not
# listed (a newer identifier) accepts any level; the provider is then the judge.
MODEL_THINKING_LEVELS: Final[Mapping[str, frozenset[str]]] = {
    DEFAULT_GEMINI_LIVE_MODEL: frozenset(),
    GEMINI_LIVE_EXTENDED_THINKING_MODEL: frozenset({"low", "medium", "high"}),
    GEMINI_LIVE_FLASH_MODEL: frozenset(THINKING_LEVELS),
    GEMINI_LIVE_FALLBACK_MODEL: frozenset(),  # 2.5 uses thinking_budget, which is not exposed
}
ToolBehavior = Literal["blocking", "non-blocking"]
TOOL_BEHAVIORS: tuple[ToolBehavior, ...] = ("blocking", "non-blocking")
# Owner decision: the initial integrated demonstration uses the native BLOCKING tool behaviour, so
# the model waits for a tool's result before it speaks the outcome. livekit-plugins-google 1.8.12
# would otherwise declare every ``3.8`` model NON_BLOCKING. See README "Tool behaviour".
DEFAULT_TOOL_BEHAVIOR: ToolBehavior = "blocking"
_VOICE_MODEL_RE = re.compile(r"[a-z0-9][a-z0-9._-]{2,79}")
_VOICE_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{1,39}")
_LANGUAGE_RE = re.compile(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,2}")
_API_VERSION_RE = re.compile(r"v[0-9]{1,2}(?:alpha|beta)?[0-9]{0,2}")
_SAFE_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,99}")
FRAPPE_TIMEOUT_SECONDS = 5.0  # docs/12 §5: agent → ai_call_center call timeout
HANDOFF_DEFAULT_HOST = "127.0.0.1"  # the demo's staff page and worker share one machine
HANDOFF_MAX_ORIGINS: Final = 8  # exact browser origins one worker accepts (Desk, connected website)


class ConfigError(ValueError):
    """Missing or invalid configuration. Messages name variables, never values."""


@dataclass(frozen=True, repr=False)
class ApiCredential:
    """A Frappe API key/secret pair for one service principal."""

    principal: str
    api_key: Secret
    api_secret: Secret

    def authorization(self) -> str:
        """``Authorization`` header value: ``token <api_key>:<api_secret>`` (docs/12 §1)."""
        return f"token {self.api_key.reveal()}:{self.api_secret.reveal()}"

    def __repr__(self) -> str:
        return f"ApiCredential(principal={self.principal!r})"


@dataclass(frozen=True)
class LlmSettings:
    provider: LlmProvider
    model: str
    openrouter_api_key: Secret | None
    openrouter_base_url: str | None


@dataclass(frozen=True)
class VoiceInfo:
    """What actually serves the voice, for the call log and the usage line. Never a secret."""

    provider: VoiceProvider
    model: str

    def __post_init__(self) -> None:
        if not _SAFE_LABEL_RE.fullmatch(self.model):
            object.__setattr__(self, "model", "unrecorded")


@dataclass(frozen=True, repr=False)
class VoiceSettings:
    """The voice provider (INF-01). ``model``, ``voice_name`` and ``thinking_level`` are set only
    for ``gemini-live``; ``google_api_key`` (``GOOGLE_API_KEY``) is required only there."""

    provider: VoiceProvider
    model: str | None = None
    voice_name: str | None = None
    thinking_level: ThinkingLevel | None = None  # None: the provider's default (never disabled)
    api_version: str | None = None  # Gemini API version of the Live socket (gemini-live only)
    tool_behavior: ToolBehavior = DEFAULT_TOOL_BEHAVIOR  # gemini-live only
    google_api_key: Secret | None = None
    # BCP-47 code for the Live API's ``speech_config.language_code`` (gemini-live only); None sends
    # nothing, so the model picks the language. The instructions always say English.
    language: str | None = None

    def __repr__(self) -> str:
        return (
            f"VoiceSettings(provider={self.provider!r}, model={self.model!r}, "
            f"voice_name={self.voice_name!r}, thinking_level={self.thinking_level!r}, "
            f"api_version={self.api_version!r}, tool_behavior={self.tool_behavior!r}, "
            f"language={self.language!r})"
        )


@dataclass(frozen=True, repr=False)
class HandoffSettings:
    """The opt-in human-handoff endpoint (HANDOFF-01). Present only when explicitly enabled.

    ``staff_origins`` are the exact browser origins allowed to call it (never a wildcard); the
    LiveKit key and secret are the worker's own (the room token the endpoint mints is signed with
    them)."""

    host: str
    port: int
    staff_origins: tuple[str, ...]
    livekit_api_key: Secret
    livekit_api_secret: Secret
    # The staff call-action route (S1-4c PR D): the Desk's one exact origin (None when missing or
    # invalid: the route then answers unavailable) and the capability key, read at worker start by
    # the entrypoint (None when missing or unusable: the route answers unavailable).
    call_action_origin: str | None = None
    call_action_key: Secret | None = None

    def __repr__(self) -> str:
        return (
            f"HandoffSettings(host={self.host!r}, port={self.port}, origins={self.staff_origins!r})"
        )


@dataclass(frozen=True)
class AgentSettings:
    frappe_base_url: str
    receptionist: ApiCredential
    trusted_runtime: ApiCredential
    llm: LlmSettings
    voice: VoiceSettings
    frappe_timeout_seconds: float = FRAPPE_TIMEOUT_SECONDS
    handoff: HandoffSettings | None = None  # None: no endpoint, no browser handoff
    business_timezone: str = DEFAULT_BUSINESS_TIMEZONE  # AGENT_BUSINESS_TIMEZONE


def load_business_timezone(env: Mapping[str, str]) -> str:
    """``AGENT_BUSINESS_TIMEZONE`` (default ``America/Jamaica``): an IANA zone, validated at
    startup. It must match the Frappe site's System Settings time zone; the server stays
    authoritative for slot times."""
    name = (env.get("AGENT_BUSINESS_TIMEZONE") or "").strip() or DEFAULT_BUSINESS_TIMEZONE
    try:
        load_zone(name)
    except ValueError as exc:
        raise ConfigError(f"AGENT_BUSINESS_TIMEZONE: {exc}") from None
    return name


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"missing required setting {name}")
    return value


def _credential(env: Mapping[str, str], principal: str, prefix: str) -> ApiCredential:
    key = _required(env, f"{prefix}_API_KEY")
    secret = _required(env, f"{prefix}_API_SECRET")
    if ":" in key:
        raise ConfigError(f"{prefix}_API_KEY must not contain ':'")
    return ApiCredential(principal=principal, api_key=Secret(key), api_secret=Secret(secret))


def load_llm_settings(env: Mapping[str, str]) -> LlmSettings:
    # An empty value (a copied .env.example line) means the default.
    provider = env.get("AGENT_LLM_PROVIDER", "").strip() or "livekit-inference"
    if provider not in LLM_PROVIDERS:
        raise ConfigError(f"AGENT_LLM_PROVIDER must be one of {', '.join(LLM_PROVIDERS)}")
    model = env.get("AGENT_LLM_MODEL", "").strip()
    key: Secret | None = None
    base_url: str | None = None
    if provider == "livekit-inference":
        model = model or DEFAULT_LIVEKIT_INFERENCE_MODEL
    else:
        model = _required(env, "AGENT_LLM_MODEL")
        key = Secret(_required(env, "OPENROUTER_API_KEY"))
        base_url = env.get("OPENROUTER_BASE_URL", "").strip() or None
    return LlmSettings(
        provider=provider, model=model, openrouter_api_key=key, openrouter_base_url=base_url
    )


def _optional(env: Mapping[str, str], name: str) -> str:
    """A variable's stripped value; a blank one (as in ``.env.example``) counts as unset."""
    return env.get(name, "").strip()


def load_voice_settings(env: Mapping[str, str]) -> VoiceSettings:
    """``AGENT_VOICE_PROVIDER`` (default ``gemini-live``) and the settings that belong to it.

    A setting that belongs to the other provider is refused rather than ignored, so a stale
    ``AGENT_LLM_*`` or ``AGENT_VOICE_*`` value cannot silently select something else. Messages
    name variables, never values."""
    provider = _optional(env, "AGENT_VOICE_PROVIDER") or DEFAULT_VOICE_PROVIDER
    if provider not in VOICE_PROVIDERS:
        raise ConfigError(f"AGENT_VOICE_PROVIDER must be one of {', '.join(VOICE_PROVIDERS)}")
    if provider == "livekit-inference":
        for name in (
            "AGENT_VOICE_MODEL",
            "AGENT_VOICE_NAME",
            "AGENT_VOICE_THINKING_LEVEL",
            "AGENT_VOICE_API_VERSION",
            "AGENT_VOICE_TOOL_BEHAVIOR",
            "AGENT_VOICE_LANGUAGE",
        ):
            if _optional(env, name):
                raise ConfigError(f"{name} applies only to AGENT_VOICE_PROVIDER=gemini-live")
        return VoiceSettings(provider="livekit-inference")
    for name in ("AGENT_LLM_PROVIDER", "AGENT_LLM_MODEL"):
        if _optional(env, name):
            raise ConfigError(
                f"{name} applies only to AGENT_VOICE_PROVIDER=livekit-inference "
                "(the STT + LLM + TTS pipeline); gemini-live is one speech-to-speech model"
            )
    model = _optional(env, "AGENT_VOICE_MODEL") or DEFAULT_GEMINI_LIVE_MODEL
    if model.startswith("google/"):
        raise ConfigError(
            "AGENT_VOICE_MODEL takes a Gemini API identifier without the 'google/' prefix "
            "(that prefix belongs to LiveKit Inference)"
        )
    if not _VOICE_MODEL_RE.fullmatch(model):
        raise ConfigError("AGENT_VOICE_MODEL is not a valid Gemini model identifier")
    voice_name = _optional(env, "AGENT_VOICE_NAME") or DEFAULT_GEMINI_VOICE
    if not _VOICE_NAME_RE.fullmatch(voice_name):
        raise ConfigError("AGENT_VOICE_NAME is not a valid voice name")
    api_version = _optional(env, "AGENT_VOICE_API_VERSION") or DEFAULT_GEMINI_API_VERSION
    if not _API_VERSION_RE.fullmatch(api_version):
        raise ConfigError("AGENT_VOICE_API_VERSION is not a valid Gemini API version (e.g. v1beta)")
    language = _optional(env, "AGENT_VOICE_LANGUAGE") or None
    if language is not None and not _LANGUAGE_RE.fullmatch(language):
        raise ConfigError("AGENT_VOICE_LANGUAGE is not a valid BCP-47 language code (e.g. en-US)")
    behavior = _optional(env, "AGENT_VOICE_TOOL_BEHAVIOR").lower() or DEFAULT_TOOL_BEHAVIOR
    tool_behavior = next((item for item in TOOL_BEHAVIORS if item == behavior), None)
    if tool_behavior is None:
        raise ConfigError(f"AGENT_VOICE_TOOL_BEHAVIOR must be one of {', '.join(TOOL_BEHAVIORS)}")
    if tool_behavior == "blocking" and model == GEMINI_LIVE_EXTENDED_THINKING_MODEL:
        raise ConfigError(
            "AGENT_VOICE_MODEL gemini-3.8-live-extended-thinking requires non-blocking tools "
            "(Google); set AGENT_VOICE_TOOL_BEHAVIOR=non-blocking to use it knowingly, or pick "
            "another model"
        )
    level = _optional(env, "AGENT_VOICE_THINKING_LEVEL").lower()
    thinking: ThinkingLevel | None = None
    if level:
        chosen = next((item for item in THINKING_LEVELS if item == level), None)
        if chosen is None:
            raise ConfigError(
                f"AGENT_VOICE_THINKING_LEVEL must be one of {', '.join(THINKING_LEVELS)}"
            )
        allowed = MODEL_THINKING_LEVELS.get(model)
        if allowed is not None and chosen not in allowed:
            raise ConfigError(
                "AGENT_VOICE_THINKING_LEVEL is not supported by the selected AGENT_VOICE_MODEL; "
                "leave it empty for the provider default"
            )
        thinking = chosen
    return VoiceSettings(
        provider="gemini-live",
        model=model,
        voice_name=voice_name,
        thinking_level=thinking,
        api_version=api_version,
        tool_behavior=tool_behavior,
        google_api_key=Secret(_required(env, "GOOGLE_API_KEY")),
        language=language,
    )


def voice_info(voice: VoiceSettings, llm: LlmSettings) -> VoiceInfo:
    """The non-secret provider/model pair that serves this call (for the call log)."""
    if voice.provider == "gemini-live":
        return VoiceInfo("gemini-live", voice.model or DEFAULT_GEMINI_LIVE_MODEL)
    return VoiceInfo("livekit-inference", f"pipeline:{llm.provider}:{llm.model}")


def _staff_origin(value: str) -> str:
    """An exact browser origin (``scheme://host[:port]``): no wildcard, path, query or fragment."""
    try:
        parts = urlsplit(value)
    except ValueError:  # e.g. an unclosed IPv6 bracket: a config error, never a crash
        raise ConfigError(
            "HANDOFF_STAFF_ORIGINS entries must each be one exact origin such as "
            "http://127.0.0.1:5173"
        ) from None
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.netloc.endswith(":")  # an empty port; an IPv6 host ends in "]"
        or parts.path
        or parts.query
        or parts.fragment
        or parts.username is not None
        or "*" in value
    ):
        raise ConfigError(
            "HANDOFF_STAFF_ORIGINS entries must each be one exact origin such as "
            "http://127.0.0.1:5173"
        )
    try:
        parts.port  # noqa: B018 - validates the port
    except ValueError:
        raise ConfigError("HANDOFF_STAFF_ORIGINS has an invalid port") from None
    return f"{parts.scheme}://{parts.netloc}".lower()


def _call_action_origin(env: Mapping[str, str]) -> str | None:
    """``ACC_CALL_ACTION_ORIGIN``: exactly one origin, the Desk's, and no default. Missing or
    invalid
    is ``None``; the route then answers 503 and never allows any origin."""
    value = env.get("ACC_CALL_ACTION_ORIGIN", "").strip()
    if not value:
        return None
    try:
        return _staff_origin(value)
    except ConfigError:
        return None


def _staff_origins(env: Mapping[str, str]) -> tuple[str, ...]:
    """The exact origins allowed to call the handoff endpoint, in configured order without
    duplicates. ``HANDOFF_STAFF_ORIGINS`` is a comma-separated list (the Desk origin and the
    website's connected origin); the single-origin ``HANDOFF_STAFF_ORIGIN`` is still read when the
    list is not set. Setting both is refused so a deployment never has two sources of truth."""
    listed = env.get("HANDOFF_STAFF_ORIGINS", "").strip()
    single = env.get("HANDOFF_STAFF_ORIGIN", "").strip()
    if listed and single:
        raise ConfigError("set HANDOFF_STAFF_ORIGINS or HANDOFF_STAFF_ORIGIN, not both")
    if not listed:
        return (_staff_origin(_required(env, "HANDOFF_STAFF_ORIGIN")),)
    entries = [item.strip() for item in listed.split(",")]
    if not all(entries):
        raise ConfigError("HANDOFF_STAFF_ORIGINS must not contain empty entries")
    origins: list[str] = []
    for entry in entries:
        origin = _staff_origin(entry)
        if origin not in origins:
            origins.append(origin)
    if len(origins) > HANDOFF_MAX_ORIGINS:
        raise ConfigError(f"HANDOFF_STAFF_ORIGINS allows at most {HANDOFF_MAX_ORIGINS} origins")
    return tuple(origins)


def load_handoff_settings(env: Mapping[str, str]) -> HandoffSettings | None:
    """``None`` unless ``HANDOFF_ENDPOINT_ENABLED=true``. When enabled everything else is required
    or validated: a fixed port, exact staff origins, a concrete bind address (loopback by default;
    a wildcard address is refused) and the worker's LiveKit key and secret."""
    flag = env.get("HANDOFF_ENDPOINT_ENABLED", "").strip().lower()
    if flag in ("", "false", "0", "no"):
        return None
    if flag != "true":
        raise ConfigError("HANDOFF_ENDPOINT_ENABLED must be true or false")
    raw_port = _required(env, "HANDOFF_ENDPOINT_PORT")
    if not raw_port.isdecimal() or not 1024 <= int(raw_port) <= 65535:
        raise ConfigError("HANDOFF_ENDPOINT_PORT must be a port from 1024 to 65535")
    host = env.get("HANDOFF_ENDPOINT_HOST", "").strip() or HANDOFF_DEFAULT_HOST
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise ConfigError("HANDOFF_ENDPOINT_HOST must be an IP address") from None
    if address.is_unspecified or address.is_multicast:
        raise ConfigError("HANDOFF_ENDPOINT_HOST must be a concrete address, never a wildcard")
    return HandoffSettings(
        host=host,
        port=int(raw_port),
        staff_origins=_staff_origins(env),
        livekit_api_key=Secret(_required(env, "LIVEKIT_API_KEY")),
        livekit_api_secret=Secret(_required(env, "LIVEKIT_API_SECRET")),
        call_action_origin=_call_action_origin(env),
    )


def load_settings(env: Mapping[str, str] | None = None) -> AgentSettings:
    env = os.environ if env is None else env
    base_url = _required(env, "FRAPPE_BASE_URL").rstrip("/")
    if not base_url.startswith(("https://", "http://")):
        raise ConfigError("FRAPPE_BASE_URL must be an http(s) URL")
    receptionist = _credential(env, "ai-receptionist", "FRAPPE_RECEPTIONIST")
    trusted_runtime = _credential(env, "ai-trusted-runtime", "FRAPPE_TRUSTED_RUNTIME")
    # The two principals must stay separate: one shared key would give the conversational client
    # the trusted runtime's authority. Constant-time; the message names variables only.
    if hmac.compare_digest(
        receptionist.api_key.reveal().encode(), trusted_runtime.api_key.reveal().encode()
    ):
        raise ConfigError(
            "FRAPPE_RECEPTIONIST_API_KEY and FRAPPE_TRUSTED_RUNTIME_API_KEY must be different"
        )
    return AgentSettings(
        frappe_base_url=base_url,
        receptionist=receptionist,
        trusted_runtime=trusted_runtime,
        llm=load_llm_settings(env),
        voice=load_voice_settings(env),
        handoff=load_handoff_settings(env),
        business_timezone=load_business_timezone(env),
    )


# --- S1-3: the guest call-token endpoint (PACKET W3). Off unless GUEST_TOKEN_ENABLED=true. ------

GUEST_CAMPAIGN_DEFAULT = "acc-ah-protocol"
GUEST_TRUSTED_PROXIES_DEFAULT = ("127.0.0.1/32", "::1/128")
_GUEST_CAMPAIGN = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_HEADER_NAME = re.compile(r"[A-Za-z0-9-]{1,64}")


@dataclass(frozen=True, repr=False)
class GuestTokenSettings:
    """The guest call-token endpoint. It shares the worker's handoff listener and LiveKit key pair,
    so it is present only together with ``HANDOFF_ENDPOINT_ENABLED=true``.

    ``trusted_proxies`` are the peers whose forwarding header is believed (the rightmost value of
    ``real_ip_header``); any other peer is refused. With no header every request shares one
    "unattributed" rate bucket (fail closed)."""

    origins: tuple[str, ...]
    trusted_proxies: tuple[str, ...]
    real_ip_header: str | None
    max_concurrent: int
    campaign: str
    ledger_path: str
    livekit_url: str
    admission_key: Secret

    def __repr__(self) -> str:
        return (
            f"GuestTokenSettings(origins={len(self.origins)}, campaign={self.campaign!r}, "
            f"max_concurrent={self.max_concurrent}, proxies={len(self.trusted_proxies)})"
        )


def _call_origins(env: Mapping[str, str]) -> tuple[str, ...]:
    """The exact origins allowed to call the guest endpoint (call-token-api.md section 1): the
    connected Wren origin on the HTTPS port, from ``ACC_CALL_ALLOWED_ORIGINS``. A comma-separated
    list, at most ``HANDOFF_MAX_ORIGINS`` entries, each one exact origin, no wildcard, no path.
    Messages name the variable, never a value."""
    raw = env.get("ACC_CALL_ALLOWED_ORIGINS", "").strip()
    if not raw:
        raise ConfigError("ACC_CALL_ALLOWED_ORIGINS is required when the guest endpoint is on")
    entries = [item.strip() for item in raw.split(",")]
    if not all(entries):
        raise ConfigError("ACC_CALL_ALLOWED_ORIGINS must not contain empty entries")
    origins: list[str] = []
    for entry in entries:
        try:
            origin = _staff_origin(entry)
        except ConfigError:
            raise ConfigError(
                "ACC_CALL_ALLOWED_ORIGINS entries must each be one exact origin "
                "(scheme, host and port, no path)"
            ) from None
        if origin not in origins:
            origins.append(origin)
    if len(origins) > HANDOFF_MAX_ORIGINS:
        raise ConfigError(f"ACC_CALL_ALLOWED_ORIGINS allows at most {HANDOFF_MAX_ORIGINS} origins")
    return tuple(origins)


_HMAC_BLOCK_BYTES: Final = 64  # SHA-256 block size (RFC 2104)


def _hmac_effective_key(key: bytes) -> bytes:
    """The key HMAC-SHA256 actually uses (RFC 2104): a key longer than the block is replaced by
    its SHA-256 digest, then every key is zero-padded to the block size. Two keys with the same
    effective form are the same HMAC key, whatever their bytes."""
    if len(key) > _HMAC_BLOCK_BYTES:
        key = hashlib.sha256(key).digest()
    return key.ljust(_HMAC_BLOCK_BYTES, b"\x00")


def _livekit_signing_keys(secret: str) -> list[bytes]:
    """The byte strings LiveKit may sign with for this API secret: its UTF-8 bytes, and its
    base64url-decoded form when the text decodes cleanly. Every decoded form is kept, whatever
    its length: zero-padding makes a short key equal to a longer key that ends in zero bytes."""
    keys = [secret.encode("utf-8")]
    with contextlib.suppress(ValueError):
        keys.append(admission_key_bytes(secret, minimum=1))
    return keys


def effective_hmac_key(key: bytes) -> bytes:
    """The HMAC key of ``key`` (see :func:`_hmac_effective_key`), for comparisons outside this
    module: two byte strings with the same effective key are the same key to HMAC."""
    return _hmac_effective_key(key)


def secret_forms(text: str) -> tuple[bytes, ...]:
    """Every byte string a secret may sign with: its text, with and without base64url padding, and
    its decoded bytes (the padding is not significant, so both texts name the same secret)."""
    bare = text.rstrip("=")
    padded = bare + "=" * (-len(bare) % 4)
    forms: list[bytes] = [text.encode("utf-8"), bare.encode("utf-8"), padded.encode("utf-8")]
    with contextlib.suppress(ValueError):
        forms.append(admission_key_bytes(bare, minimum=1))
    return tuple(dict.fromkeys(forms))


def call_action_forbidden_forms(env: Mapping[str, str]) -> tuple[bytes, ...]:
    """Every byte string the admission key and the LiveKit secret may sign with (see
    :func:`secret_forms`). A secret that is not set adds nothing. The capability key must not be
    the same HMAC key as any of them (hold-capability.md section 3)."""
    forms: list[bytes] = []
    for name in ("ACC_CALL_ADMISSION_KEY", "LIVEKIT_API_SECRET"):
        text = env.get(name, "").strip()
        if text:
            forms.extend(secret_forms(text))
    return tuple(forms)


def load_guest_token_settings(env: Mapping[str, str]) -> GuestTokenSettings | None:
    """``None`` unless ``GUEST_TOKEN_ENABLED=true``. When enabled, everything is required or
    validated, and the handoff listener must be enabled too. Messages name variables only."""
    flag = env.get("GUEST_TOKEN_ENABLED", "").strip().lower()
    if flag in ("", "false", "0", "no"):
        return None
    if flag != "true":
        raise ConfigError("GUEST_TOKEN_ENABLED must be true or false")
    if env.get("HANDOFF_ENDPOINT_ENABLED", "").strip().lower() != "true":
        raise ConfigError(
            "GUEST_TOKEN_ENABLED=true requires HANDOFF_ENDPOINT_ENABLED=true "
            "(the guest endpoint shares that listener)"
        )
    origins = _call_origins(env)

    raw_proxies = env.get("GUEST_TRUSTED_PROXIES", "").strip()
    proxies: list[str] = []
    if raw_proxies:
        entries = [entry.strip() for entry in raw_proxies.split(",")]
    else:
        entries = list(GUEST_TRUSTED_PROXIES_DEFAULT)
    for entry in entries:
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            raise ConfigError(
                "GUEST_TRUSTED_PROXIES must be a comma-separated list of CIDR networks"
            ) from None
        if network.prefixlen == 0:
            raise ConfigError("GUEST_TRUSTED_PROXIES must not trust every address")
        proxies.append(str(network))

    header = env.get("GUEST_REAL_IP_HEADER", "").strip() or None
    if header is not None and not _HEADER_NAME.fullmatch(header):
        raise ConfigError("GUEST_REAL_IP_HEADER must be a plain header name")

    raw_concurrent = env.get("GUEST_MAX_CONCURRENT", "").strip() or "1"
    if not raw_concurrent.isdecimal() or not 1 <= int(raw_concurrent) <= 10:
        raise ConfigError("GUEST_MAX_CONCURRENT must be from 1 to 10")

    campaign = env.get("GUEST_CAMPAIGN", "").strip() or GUEST_CAMPAIGN_DEFAULT
    if not _GUEST_CAMPAIGN.fullmatch(campaign):
        raise ConfigError("GUEST_CAMPAIGN must be a lower-case campaign slug")

    ledger_path = _required(env, "GUEST_LEDGER_PATH").strip()
    if not os.path.isabs(ledger_path):
        raise ConfigError("GUEST_LEDGER_PATH must be an absolute path")

    livekit_url = _required(env, "LIVEKIT_URL").strip()
    if not livekit_url.startswith(("wss://", "ws://", "https://", "http://")):
        raise ConfigError("LIVEKIT_URL must be a ws or wss URL")

    # The campaign admission key (S1-3a): a secret file in RECEPTIONIST_SECRETS_DIR, loaded by the
    # entrypoint. Messages name the variable, never a value.
    admission_key = _required(env, "ACC_CALL_ADMISSION_KEY")
    try:
        admission_raw = admission_key_bytes(admission_key)
    except ValueError:
        raise ConfigError(
            "ACC_CALL_ADMISSION_KEY must be base64url of at least 32 random bytes"
        ) from None
    livekit_secret = env.get("LIVEKIT_API_SECRET", "").strip()
    # Separation is checked on the text AND on the effective HMAC key: the same key in another
    # encoding, or a key that HMAC normalises to the same key (a trailing zero byte, or a key
    # longer than the block and its SHA-256 digest), is the same key. Neither value ever reaches
    # a message.
    same_text = hmac.compare_digest(admission_key.encode("utf-8"), livekit_secret.encode("utf-8"))
    admission_effective = _hmac_effective_key(admission_raw)
    same_hmac_key = any(
        hmac.compare_digest(admission_effective, _hmac_effective_key(key))
        for key in _livekit_signing_keys(livekit_secret)
    )
    if same_text or same_hmac_key:
        raise ConfigError("ACC_CALL_ADMISSION_KEY must be its own key")

    return GuestTokenSettings(
        origins=origins,
        trusted_proxies=tuple(proxies),
        real_ip_header=header,
        max_concurrent=int(raw_concurrent),
        campaign=campaign,
        ledger_path=ledger_path,
        livekit_url=livekit_url,
        admission_key=Secret(admission_key),
    )


# Per-call spend guard (S2-7 Sol r12; spec section 2.1).
# The ceiling comes from this worker's environment, never from dispatch metadata, and is
# announced in the budget line the harness verifies. ``CALL_MODEL_CONTEXT_TOKENS`` has no
# default: it must be the model's documented input window (gemini-3.8-live: 131,072, AI Studio
# models page; cited in the harness campaigns.mjs).
DEFAULT_CALL_SPEND_CEILING_USD = 1.54
DEFAULT_CONTEXT_TRIGGER_TOKENS = 10000
DEFAULT_CONTEXT_CAP_TOKENS = 16384
DEFAULT_MAX_OUTPUT_TOKENS = 2048
DEFAULT_MAX_MODEL_TURNS = 40
DEFAULT_MAX_CALL_SECONDS = 630
DEFAULT_USAGE_WATCHDOG_S = 10.0
SPEND_GUARD_MODES = ("required", "off")


@dataclass(frozen=True)
class SpendSettings:
    """The worker's own per-call cost guard, bounds-checked at startup (fail closed)."""

    mode: str
    ceiling_usd: float
    context_trigger_tokens: int
    context_cap_tokens: int
    max_output_tokens: int
    model_context_tokens: int | None
    max_model_turns: int
    max_call_seconds: int
    usage_watchdog_s: float


def _spend_int(env: Mapping[str, str], name: str, default: int | None, low: int, high: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        if default is None:
            raise ConfigError(f"missing required setting {name}")
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer") from None
    if not low <= value <= high:
        raise ConfigError(f"{name} must be between {low} and {high}")
    return value


def load_spend_settings(
    provider: str, env: Mapping[str, str] | None = None
) -> SpendSettings | None:
    """``CALL_SPEND_*`` and ``CALL_*`` limits for the Gemini Live provider.

    Returns None for a provider that has no guard (``CALL_SPEND_GUARD=off`` is allowed only
    there). Raises ConfigError, naming variables and never values, when any bound fails.
    """
    env = os.environ if env is None else env
    mode = env.get("CALL_SPEND_GUARD", "").strip() or "required"
    if mode not in SPEND_GUARD_MODES:
        raise ConfigError("CALL_SPEND_GUARD must be required or off")
    if mode == "off":
        if provider == "gemini-live":
            raise ConfigError("CALL_SPEND_GUARD=off is not allowed with gemini-live")
        return None
    if provider != "gemini-live":
        return None
    raw_ceiling = env.get("CALL_SPEND_CEILING_USD", "").strip()
    try:
        ceiling = float(raw_ceiling) if raw_ceiling else DEFAULT_CALL_SPEND_CEILING_USD
    except ValueError:
        raise ConfigError("CALL_SPEND_CEILING_USD must be a number") from None
    if not 0 < ceiling <= DEFAULT_CALL_SPEND_CEILING_USD:
        raise ConfigError("CALL_SPEND_CEILING_USD must be above 0 and at most 1.54")
    trigger = _spend_int(
        env, "CALL_CONTEXT_TRIGGER_TOKENS", DEFAULT_CONTEXT_TRIGGER_TOKENS, 1000, 16384
    )
    cap = _spend_int(env, "CALL_CONTEXT_CAP_TOKENS", DEFAULT_CONTEXT_CAP_TOKENS, trigger, 32768)
    max_output = _spend_int(env, "CALL_MAX_OUTPUT_TOKENS", DEFAULT_MAX_OUTPUT_TOKENS, 256, 8192)
    model_context = _spend_int(env, "CALL_MODEL_CONTEXT_TOKENS", None, cap + 1, 10_000_000)
    turns = _spend_int(env, "CALL_MAX_MODEL_TURNS", DEFAULT_MAX_MODEL_TURNS, 1, 40)
    seconds = _spend_int(env, "CALL_MAX_SECONDS", DEFAULT_MAX_CALL_SECONDS, 60, 630)
    raw_watchdog = env.get("CALL_USAGE_WATCHDOG_S", "").strip()
    try:
        watchdog = float(raw_watchdog) if raw_watchdog else DEFAULT_USAGE_WATCHDOG_S
    except ValueError:
        raise ConfigError("CALL_USAGE_WATCHDOG_S must be a number") from None
    if not 2 <= watchdog <= 30:
        raise ConfigError("CALL_USAGE_WATCHDOG_S must be between 2 and 30")
    return SpendSettings(
        mode=mode,
        ceiling_usd=ceiling,
        context_trigger_tokens=trigger,
        context_cap_tokens=cap,
        max_output_tokens=max_output,
        model_context_tokens=model_context,
        max_model_turns=turns,
        max_call_seconds=seconds,
        usage_watchdog_s=watchdog,
    )
