# agent/ — LiveKit receptionist (REC-02)

LiveKit Agents voice receptionist that calls the `ai_call_center` Frappe tool API as function
tools (architecture v1.3, [document 14](../docs/14_ARCHITECTURE_CORRECTION_v1.3.md)). This
directory is its **own uv project** with its own Python (3.14) and lockfile; the repository root
environment never imports LiveKit.

**Status and limits.** Everything here is unit-tested with fakes: an in-process contract fake
(`tests/contract_fake.py`) and LiveKit text mode with a scripted LLM. What has been run: hermetic tests (the contract fake, the real SDK and plugin classes, no network) and one provisional live demo call on an earlier revision (`9350092`) against the demo deployment; nothing at this head has been run live. Nothing has been run against a live Frappe site. Of the
server methods the agent calls, `ping`, `kb.search_kb`, the test-only `journal_probe` and
`session.start_session`/`session.end_session` (SEC-02b), the verification and profile methods
(SEC-02e/f, merged with PR #20), the ticket methods (KB-TKT, PR #27), the booking methods (BOOK-03, PR #22)
and the call-log method `calls.log_call` (CALL-01, PR #34) is on `main` (the agent no longer calls it: `calls.start_call_log` and `calls.end_call_log`, S1-4c PR C); the `handoff.*` methods are also
on `main` via HANDOFF-01 (PR #37, `895d2b7`)
(see the REC-02 section of
[document 12](../docs/12_IMPLEMENTATION_CONTRACT_DETAILS.md)).

## Provenance and licences

- Derived from [livekit-examples/agent-starter-python](https://github.com/livekit-examples/agent-starter-python)
  at `main @ 381ac11180bb18e0837d65bd50c4868a5bb84f87` (2026-11-19), MIT,
  "Copyright (c) 2025  LiveKit, Inc." — notice kept in [LICENSE-agent-starter](LICENSE-agent-starter).
  Kept and adapted: `src/agent.py` (now `src/receptionist/agent.py`), `.env.example`, `.gitignore`
  (subset), the uv/pytest-asyncio layout. Removed: the starter's GitHub workflows,
  `scenarios.yaml` (LiveKit Cloud simulations), `taskfile.yaml`, `AGENTS.md`/`CLAUDE.md`,
  `Dockerfile`/`.dockerignore` (no image build in this chunk), the ai-coustics noise-cancellation
  plugin, expressive mode, keyterm options and the avatar example.
- `tests/fake_io.py`, `fake_realtime.py`, `fake_session.py`, `fake_stt.py`, `fake_tts.py`, `fake_vad.py` and `virtual_time.py` are vendored from the same tag with the same header and unmodified bodies (S1-4). `tests/room_fakes.py` is three upstream test doubles copied from `test_room_io.py` at that tag (Apache-2.0, same licence file).
- `tests/fake_llm.py` is vendored unmodified (header added) from
  [livekit/agents](https://github.com/livekit/agents) `tests/fake_llm.py` at tag
  `livekit-agents@1.8.12` (`3e5156882414f4f5919437c1834a4261bdd9ce2a`), Apache-2.0 — licence and
  NOTICE in [tests/LICENSE-livekit-agents-tests](tests/LICENSE-livekit-agents-tests).
- Dependency pins and licences: [document 10](../docs/10_UPSTREAM_AND_LICENSE_REGISTER.md).

## Layout

| Path | Purpose |
|---|---|
| `src/receptionist/agent.py` | `Receptionist` agent (instructions, `search_kb`, `create_ticket`, `escalate`, the verification, booking and profile tools, greeting) and the LiveKit worker entry point (starts and ends the session) |
| `src/receptionist/session_runtime.py` | `SessionRuntime` (trusted-runtime principal; not a model tool): `start_session` with lost-response replay, the call-log summary and `end_session` with an evidence-derived outcome (the call log itself is written by `call_log.py`) |
| `src/receptionist/verification.py` | `verify_customer`/`check_verification` tool logic and the non-LLM code entry (`VerificationEntry`: `complete_verification`, rotated-credential adoption) |
| `src/receptionist/handoff.py` | Browser human handoff, agent side (HANDOFF-01; trusted runtime, not a tool): grant validation, the staff member's room token, the live-audio room watcher, `handoff.complete` with one key per grant, and the handover cleanup |
| `src/receptionist/handoff_endpoint.py` | The opt-in, single-route room-token listener inside the worker process, ONE per process for every concurrent call (loopback by default, one origin, 1 KiB, constant refusal); a router hands each single-use grant to the call that owns it |
| `src/receptionist/caller_channel.py` | The caller's runtime-only RPC channel (R10): code entry and booking confirm/decline from the caller's browser, bypassing the LLM |
| `src/receptionist/booking.py` | Booking tool logic (`find_slots`, `propose_booking`, `book`, `reschedule`, `cancel`) and the runtime confirmation component (`RuntimeConfirmation`, trusted-runtime principal; not a model tool) |
| `src/receptionist/frappe_client.py` | Typed async client for the docs/12 §2.1 envelope |
| `src/receptionist/contract.py` | Published methods, §2.1 error table, model-safe tool results |
| `src/receptionist/tools.py` | Tool logic (`search_kb`; `create_ticket`/`escalate`; `get_my_profile`/`update_profile_field`; per-session idempotency `KeyLedger`) |
| `src/receptionist/config.py`, `secrets.py`, `llm_provider.py` | Environment settings (voice provider, pipeline LLM), redacting secret wrapper, pipeline text-LLM selection |
| `src/receptionist/log_redaction.py` | Log-record factory and handler filter that withhold provider exception text (including `extra=`) at all levels from the LiveKit, plugin, and client-library log trees (class name only) |
| `src/receptionist/voice.py` | INF-01: the one factory that builds the voice stack: Gemini Live (`google.realtime.RealtimeModel`, default) or the LiveKit Inference STT + LLM + TTS pipeline |
| `src/receptionist/usage.py` | INF-01: the one secret-free usage line per call (duration, tokens by modality, latency, error classes) |
| `tests/contract_fake.py` | In-process fake (`httpx2.MockTransport`) of the FND-02 methods that exist on main plus the agent's reading of the server contract that was **not on main when it was written**: ticket, booking, HANDOFF-01 grant, verification, profile and call-log rows (verification and profile have since merged with PR #20), and the session rows as read from SEC-02b, all with `X-AI-Session` binding |
| `tests/fake_llm.py` | Vendored scripted LLM for text-mode tests |
| `tests/fake_{io,realtime,session,stt,tts,vad}.py`, `tests/virtual_time.py` | Vendored upstream doubles and the virtual-time loop (S1-4), unmodified bodies |
| `tests/room_fakes.py` | Upstream `_FakeRoom`, `_FakeWriter` and `_fake_remote` from `test_room_io.py` (S1-4) |

## Checks (own environment)

From the repository root:

```console
uv sync --locked --directory agent
uv run --directory agent ruff check .
uv run --directory agent ruff format --check .
uv run --directory agent mypy
uv run --directory agent pytest
```

The tests are hermetic: no LiveKit Cloud, no LLM provider, no Frappe site and no keys. A
fixture fails any test that opens an IP connection or resolves a host name.

## Configuration

**Business time zone and the date in the instructions.** `AGENT_BUSINESS_TIMEZONE` (optional; an
IANA zone name; default `America/Jamaica`; validated at startup, an invalid or unloadable zone is
refused naming the zone) is the zone in which each call's instructions state the current weekday,
calendar date and time of day. It is computed **per call session**, when that session's
instructions are built (standard library `datetime` and `zoneinfo`), never at import or worker
startup, so a worker that stays up overnight gives each call its own date. It must match the
Frappe site's System Settings time zone: the server's `find_slots` times and `timezone` stay
authoritative, and a slot reply whose zone name differs from the configured one only logs a warning
(zone names only). Windows hosts get the IANA data from the `tzdata` package in the lock
(`sys_platform == 'win32'` marker); Linux uses the system database. A zone that cannot be loaded is
still refused at startup, naming it, rather than guessing the date. The date is fixed at session start; a call that crosses midnight
relies on the dates the booking tools return.

Copy [.env.example](.env.example) to `.env.local` (git-ignored) and fill in values outside the
repository. The voice provider is configuration-only (INF-01, owner decision 2026-12-02):
`AGENT_VOICE_PROVIDER` is `gemini-live` (default; needs `GOOGLE_API_KEY`) or `livekit-inference`
(the STT + LLM + TTS pipeline), see [Voice providers](#voice-providers-gemini-live-default-or-the-livekit-inference-pipeline-inf-01).
For the pipeline only, `AGENT_LLM_PROVIDER` is `livekit-inference` (default) or `openrouter`
(OpenAI-compatible endpoint; free models only, D5). Two separate Frappe principals: `ai-receptionist` (conversational tools) and
`ai-trusted-runtime` (starting and ending the session, completing verification and writing the call log, R3/R9, and
recording the customer's booking confirmation, R5; never a model tool).

Running the voice worker (from `agent/`: `PYTHONPATH=src uv run python -m receptionist.agent dev`) needs a
LiveKit Cloud project; see the live demo runbook below.

## Voice providers: Gemini Live (default) or the LiveKit Inference pipeline (INF-01)

Owner decision 2026-12-02: **Gemini 3.8 Live** on the Google Gemini API is the primary voice
model; LiveKit Inference (its included allowance) stays as the fallback / comparison path. One
setting chooses, one factory ([`voice.py`](src/receptionist/voice.py)) builds, nothing else
changes: the agent's instructions, the twelve function tools, the policy and validation code, the
caller RPC channel, the verification entry, the booking confirmation, the handoff and the
call-log end / `end_session` close path are the same on both.

| `AGENT_VOICE_PROVIDER` | What runs | Needs |
|---|---|---|
| `gemini-live` (**default**) | One speech-to-speech model, `google.realtime.RealtimeModel` from the official `livekit-plugins-google` 1.8.12; the model's own turn detection | `GOOGLE_API_KEY` (free-tier project); LiveKit Cloud for media only |
| `livekit-inference` | The previous STT + LLM + TTS pipeline on LiveKit Inference, as before | LiveKit Cloud (D4); `AGENT_LLM_PROVIDER` / `AGENT_LLM_MODEL` pick its text LLM |

**Variables (names only; values go in `.env.local` or the secret store):**
`AGENT_VOICE_PROVIDER`, `AGENT_VOICE_MODEL`, `AGENT_VOICE_NAME` (default `Puck`),
`AGENT_VOICE_THINKING_LEVEL`, `AGENT_VOICE_API_VERSION`, `AGENT_VOICE_TOOL_BEHAVIOR`, `GOOGLE_API_KEY`. `AGENT_LLM_PROVIDER` / `AGENT_LLM_MODEL` (and
`OPENROUTER_*`) belong to the pipeline only: with `gemini-live` they are **refused** at startup,
and with `livekit-inference` the `AGENT_VOICE_MODEL` / `_NAME` / `_THINKING_LEVEL` / `_API_VERSION` / `_TOOL_BEHAVIOR` are refused, so
a stale value cannot silently pick something else. Blank values count as unset. A deployment that
had `AGENT_LLM_*` set must now also set `AGENT_VOICE_PROVIDER=livekit-inference` (the error says
so). `GOOGLE_API_KEY` is required only for `gemini-live`; a missing one fails at startup with
`missing required setting GOOGLE_API_KEY` (never a value). The key is passed to the plugin
explicitly with `vertexai=False`: the Gemini API only; `GOOGLE_GENAI_USE_VERTEXAI` is not honoured.

### Voice models (owner table to Gemini API identifiers)

Choose a model by changing **`AGENT_VOICE_MODEL` only** (empty = `gemini-3.8-live`). Identifiers
checked against Google's documentation on 2026-12-01 and against the plugin's own model list
(`livekit/plugins/google/realtime/api_proto.py:14` `LiveAPIModels`, `realtime_api.py:79` `KNOWN_GEMINI_API_MODELS`). **None has been called**: "VERIFIED"
below means documented, not "served to this key".

| Owner table role | `AGENT_VOICE_MODEL` | Status | Source |
|---|---|---|---|
| AI voice receptionist: *Gemini 3.8 Live* (default, primary) | `gemini-3.8-live` | Identifier VERIFIED in docs (Stable); live access UNVERIFIED | [Models](https://ai.google.dev/gemini-api/docs/models), [model page](https://ai.google.dev/gemini-api/docs/models/gemini-3.8-live) |
| Alternative voice reasoning: *Gemini 3.8 Live Extended Thinking* | `gemini-3.8-live-extended-thinking` | Identifier VERIFIED in docs (Stable); live access UNVERIFIED | [model page](https://ai.google.dev/gemini-api/docs/models/gemini-3.8-live-extended-thinking) |
| Alternative voice receptionist: *Gemini 3 Flash Live* | `gemini-3.1-flash-live-preview` | Identifier VERIFIED in docs (Preview, "legacy"); **name mapping UNVERIFIED**: Google documents no "Gemini 3 Flash Live", only "Gemini 3.1 Flash Live" | [model page](https://ai.google.dev/gemini-api/docs/models/gemini-3.1-flash-live-preview) |
| Voice fallback: *Gemini 2.5 Flash Native Audio Dialog* | `gemini-2.5-flash-native-audio-preview-12-2025` | Identifier VERIFIED in docs (Preview; Google's name: "Gemini 2.5 Flash Live"); live access UNVERIFIED | [model page](https://ai.google.dev/gemini-api/docs/models/gemini-2.5-flash-native-audio-preview-12-2025) |

Not the same thing: the `google/gemini-3.8-live` form (with a prefix) is LiveKit Inference's
identifier ([LiveKit Gemini Live page](https://docs.livekit.io/agents/models/realtime/plugins/gemini/));
`AGENT_VOICE_MODEL` takes the Google form and refuses a `google/` prefix. An identifier the
provider does not serve is **not** replaced by another: the plugin's first-connect failure is
unrecoverable, the voice session closes with an error, the worker logs one line naming
`provider`, `model`, the error *class* and the settings to check, and ends the job (the call log
and `end_session` still run). It never falls back to another model or provider.

### Logging and provider error text

The pinned Google realtime plugin, LiveKit's session code, and their underlying HTTP / WebSocket client libraries log provider failures with raw exception text, tracebacks, or `extra=` error payloads at levels down to `DEBUG` (the `dev` command's default). `receptionist/log_redaction.py` installs a log-record factory and `RedactingFilter` at worker start (`main()` and `receptionist_session()`, so worker, console, and dev) that, at **every** level (including `DEBUG`) in the `livekit.agents`, `livekit.plugins`, `google_genai`, `google.genai`, `websockets`, `httpx`, `httpx2`, `httpcore`, `httpcore2`, and `aiohttp` logger trees, strips exception-derived text from `msg`, `args`, `exc_info`, `exc_text`, `stack_info`, and `extra=` attributes (`error` and exception-wrapping extras), keeping the logger name, level, fixed safe message, exception *class* name, and non-exception extras. Wrapping `LogRecord.getMessage` covers handlers added after `install_log_redaction()`, while `RedactingFilter` covers existing handlers (such as `setup_logging()`'s handler when `receptionist_session()` runs). Nothing is pattern-matched: exception text is dropped. **Remaining limits:** non-exception `extra=` fields such as `lk.pii.*`; non-exception wire/URL logs (for example `websockets.client` header traces if manually lowered from `NOISY_LOGGERS`'s `WARN` to `DEBUG`, or `httpx2` `INFO` request-URL logs); records outside those trees (which this agent writes itself with class name only); an exception nested inside a container in `extra=` (for example `extra={"detail": {"cause": exc}}`), which is not reduced; and any handler added after `install_log_redaction()` that formats a `dict` message without calling `record.getMessage()`. **Order:** the worker's `main()` installs before `cli.run_app` adds the CLI's stdout handler, and each job process installs again in `receptionist_session()` after the CLI's handlers exist; redaction at record creation and in `getMessage()` covers the CLI handler in either order (`test_the_cli_handler_is_covered_in_either_install_order` runs `livekit.agents.cli.log.setup_logging` in both orders, in `dev`-style coloured and `start`-style JSON formats). **Operational rule:** never lower the `websockets.client`, `httpx2` or `httpcore2` loggers below their default `WARN` level in any environment that has real keys: their `DEBUG`/`INFO` wire logs print request headers and URLs and are not exception records, so this redaction does not touch them.

### Gemini API version

`AGENT_VOICE_API_VERSION` (`gemini-live` only; empty = `v1beta`; refused with `livekit-inference`)
is passed to the plugin's `api_version`. Observed fact (2026-12-02, a free-tier key with the `AQ.`
prefix): with `google-genai` 3.4.0 the default is `v1`, and the Live WebSocket to `gemini-3.8-live`
then fails with **HTTP 404**; with `v1beta` it connects (first audio about 0.6 s, one short turn).
`v1alpha` was not needed. The plugin itself only switches to `v1alpha` when affective dialog or
proactivity is enabled, which this agent does not use.

### Conversation language

The instructions always say "Speak English" and never to switch language on its own (the live
acceptance call of 2026-12-02 heard a Spanish line after a staff member joined; no language was
configured, so the model chose one). `AGENT_VOICE_LANGUAGE` (`gemini-live` only; empty = none;
refused with `livekit-inference`) is a BCP-47 code such as `en-US` passed to the plugin's
`RealtimeModel(language=...)`, which becomes `speech_config.language_code`
(`livekit-plugins-google` 1.8.12 `realtime_api.py:437`, `:1506`). It is opt-in because Google's
Live API may not accept an explicit language code for every native-audio model; enable it for one
test call and check the worker log for a connect error before relying on it.

### Tool behaviour

`AGENT_VOICE_TOOL_BEHAVIOR` (`gemini-live` only; `blocking` (**default**) or `non-blocking`) is
passed as the plugin's native `tool_behavior` (`google.genai.types.Behavior`). Owner decision:
the initial integrated demonstration uses native BLOCKING tools, so the model waits for a tool's
result before it speaks the outcome of a booking, cancellation, reschedule, ticket or escalation;
no custom per-tool scheduling is built. The instructions also say to wait for the result. Evidence
in `livekit-plugins-google` 1.8.12: `RealtimeModel(tool_behavior=...)` is honoured
(`realtime_api.py:277`, `:444-446`) and, when omitted, `_default_tool_behavior` makes every model
containing `3.8` **NON_BLOCKING** (`realtime_api.py:99-107`; other models send nothing = server
default BLOCKING), so the factory always sets it explicitly. `tool_response_scheduling` is left
unset. Limits: `gemini-3.8-live-extended-thinking` requires non-blocking tools (Google), so
blocking is refused there until `AGENT_VOICE_TOOL_BEHAVIOR=non-blocking` is set knowingly;
`gemini-3.1-flash-live-preview` has no async calls (it always pauses). Not exercised against the
live API: only the setting and the plugin's declared tool configuration are tested.

### Reasoning effort

`AGENT_VOICE_THINKING_LEVEL` (`minimal`, `low`, `medium`, `high`) is passed as the plugin's native
`thinking_config.thinking_level`, and **empty means the provider's default**; reasoning is never
disabled. It is accepted only where the docs say the model supports it
([LiveKit "Thinking"](https://docs.livekit.io/agents/models/realtime/plugins/gemini/),
[Google](https://ai.google.dev/gemini-api/docs/live-api/thinking)): `gemini-3.8-live` is not
configurable (the plugin itself rejects `thinking_level` there); `gemini-3.8-live-extended-thinking`
takes `low`/`medium`/`high`; `gemini-3.1-flash-live-preview` takes `minimal` (its default) to
`high`; the 2.5 model uses `thinking_budget`, which is not exposed. The extended-thinking model
requires non-blocking tools (see "Tool behaviour").

### What changes on a speech-to-speech model (and what does not)

Evidence is the installed `livekit-agents` 1.8.12 / `livekit-plugins-google` 1.8.12 source
(`agent/.venv/lib/python3.*/site-packages/livekit/...` after `uv sync` on the Hub, Linux):

- **Tools.** `Receptionist`'s `@function_tool` methods are the only tool definitions. The plugin
  turns the agent's tool context into Gemini function declarations
  (`plugins/google/realtime/realtime_api.py:1459`, `plugins/google/utils.py` `create_tools_config`)
  and the framework calls the same Python callables. `tests/test_voice_provider.py` checks both
  paths list the same twelve tools, that every declaration converts, that none takes a code, token
  or credential parameter, and that a call runs the identical policy code. `mutable_tools` is
  false on the Gemini API (`realtime_api.py:370`): the tool set is fixed at session start, as here.
- **Fixed spoken lines.** `AgentSession.say()` needs a TTS or a realtime model with
  `supports_say` (`agents/voice/agent_activity.py:1778-1788`, `agents/llm/realtime.py:91`); the
  Google plugin sets neither (`supports_say` is false, asserted in the tests). LiveKit's docs say
  a realtime model "can't speak a script word for word" and that with an added TTS "the model can
  speak at the same time as the TTS" ([models/realtime](https://docs.livekit.io/agents/models/realtime.md));
  the Gemini TEXT-modality + TTS hybrid is documented only for non-native-audio models
  ([Gemini Live page](https://docs.livekit.io/agents/models/realtime/plugins/gemini/)).
  **Decision:** no TTS is attached on the Gemini path, and the one fixed line that exists,
  `HANDOVER_LINE` ("A colleague has joined the call. I will step away now."), is **omitted** there
  (and on the pipeline provider it is inaudible: the hold leaves the output off, so no spoken line
  follows a takeover on either provider)
  (`handoff.finish_handover(..., fixed_line=False)`): the AI is silenced (audio input off,
  interrupt, session closed) and the human's live audio is what tells the caller. The guarantee
  "this line is never model-authored" still holds because the line is not spoken; the caller's call
  page shows no text for it either. The pipeline path speaks it exactly as before. The other injected
  statuses (`notify` to `generate_reply(instructions=...)`, the caller-channel and handoff status
  texts) were always *instructions the model words itself*, on both paths (Gemini:
  `realtime_api.py:949-957`, delivered as a wrapped user turn); that is unchanged.
- **Turn detection and interruption.** The pipeline's `inference.TurnDetector()` and
  `preemptive_generation` are configured only on that path. On Gemini the model's own voice
  activity detection ends turns (`turn_detection=True`, `realtime_api.py:363`; the framework side
  is `agent_activity.py:495-535`, and it ignores a client `TurnDetector` there, `:560-566`);
  barge-in is the model's. `allow_interruptions=False` cannot be honoured with server-side turns
  (`agent_activity.py:1790-1795`), another reason the handover line is not scripted there.
- **Transcripts.** The plugin enables input and output audio transcription by default
  (`realtime_api.py:334-336`), so user and agent text exist in the session's
  in-memory chat history only; the worker logs no transcript, tool argument or result, and the
  call log is built from structured evidence (`session_runtime.py`), never from transcripts. The model never sees a verification code, token or credential: codes and confirmations travel only
  on the caller RPC channel and the trusted-runtime client. As on the pipeline, if a caller
  *speaks* digits aloud the provider hears them; the instructions forbid asking for or repeating
  a code.
- **Call transcript (S1-8w):** the guest and receptionist text of the in-memory history is stored only through `transcripts.store_transcript` (the contract name is `calls.store_transcript`), once, before `end_session`. The worker redacts it first (the codes the caller typed, in digit, separated and spoken forms, then e-mail, secret, token, booking, card and digit runs; `receptionist/transcript.py`), and it is never logged. The server re-redacts every text and masks any issued code of the session by matching 6-unit digit or digit-word windows against the stored code hashes (`call_redaction.redact_transcript`). A never-connected call sends nothing, and a session-expiry refusal is terminal. Limitations: (L-a) marker and staff-segment times use the processing-time clock, at most the serial-queue delay; (L-b) the server's `truncated` flag reflects only its own 256 KiB cap, not the worker's trimming; (L-c) speech the provider adds after its session's close snapshot is not in the transcript.
- **Caller RPC channel, verification entry, booking confirmation, handoff, close paths:** the same
  code. The call summary now also names the provider and model that served the call
  (`Voice: gemini-live gemini-3.8-live.`; configuration only, no secret); the call-log end then
  `end_session` still run once on every path.

### Limits and free-tier facts found in the documentation (not measured)

| Fact | Source |
|---|---|
| Free tier "Free of charge" for input and output of `gemini-3.8-live`, `-extended-thinking`, `gemini-3.1-flash-live-preview` and the 2.5 native-audio model; free-tier content is "used to improve our products: Yes" (**synthetic data only**); paid per-million-token prices exist | [Pricing](https://ai.google.dev/gemini-api/docs/pricing) |
| Moving off the Free Tier means linking a billing account and prepaying (minimum $5). **Do not enable billing for this project** (D5 / AGENTS.md: paid services stay prohibited) | [Billing](https://ai.google.dev/gemini-api/docs/billing) |
| Limits are per **project** (RPM, TPM, RPD) and "more restricted for experimental and preview models"; the numbers for each Live model are only shown in AI Studio. Google's rate-limit page lists **no** concurrent-Live-session figure (its only concurrent-session table is for another product), so **the concurrency limit is UNVERIFIED** | [Rate limits](https://ai.google.dev/gemini-api/docs/rate-limits), [AI Studio limits](https://aistudio.google.com/rate-limit) |
| Audio-only sessions last 15 minutes without context-window compression; one connection lives about 10 minutes, announced by a GoAway message; resumption tokens are valid 2 hours; native-audio context window 128k tokens. The worker sets sliding-window context compression (`receptionist/voice.py`). The pinned plugin always sends a session resumption config (`realtime_api.py:1511`) and reconnects with the handle the server gave it, when it has one, but treats GoAway as a restart (`realtime_api.py:1872-1877`: "this isn't a seamless reconnection just yet"), so **calls near 10 minutes may glitch**; since P-441 a failed reconnect is tried again (see Stated limitations) | [Session management](https://ai.google.dev/gemini-api/docs/live-api/session-management), [Live API guide](https://ai.google.dev/gemini-api/docs/live-api/capabilities) |
| Audio is raw 16-bit PCM, 16 kHz in and 24 kHz out; the plugin resamples (`realtime_api.py:37-39`) | [Live API overview](https://ai.google.dev/gemini-api/docs/live-api) |
| Function calling is supported; asynchronous calls are supported on `gemini-3.8-live`, required on `-extended-thinking`, not supported on `gemini-3.1-flash-live-preview` (it pauses until the result) | [Live API tools](https://ai.google.dev/gemini-api/docs/live-api/tools) |
| `gemini-3.8-live`: 131,072 input and 65,536 output token limits | [model page](https://ai.google.dev/gemini-api/docs/models/gemini-3.8-live) |

### Usage measurement (one log line per call)

At the end of every call the worker logs one line from logger `receptionist.usage`, for example
`call usage: provider=gemini-live model=gemini-3.8-live duration_s=61.20 replies=2
e2e_latency_mean_s=1.50 e2e_latency_max_s=2.00 llm_in=1200 llm_in_audio=900 llm_in_text=300
llm_out=450 llm_out_audio=400 llm_out_text=50 llm_out_reasoning=7 errors=none cost_usd=unavailable
allowance_remaining=unavailable first_audio_s=unavailable` (one line in the log). It is built from
the SDK's own `AgentSession.usage` (per-model token counts by modality, fed by Gemini's usage
metadata, `realtime_api.py:1806-1870`), the assistant messages' `e2e_latency` metric
(`agent_activity.py:4651`) and the session's `error` events, classified into `rate_limit`,
`auth`, `model_rejected`, `timeout`, `connection` or `other` (`(fatal)` when unrecoverable).
When a session's usage is still missing at settlement (its close was still open after the silence window, S1-4c F1 review round 3), the same line is written instead as `call usage: room=<room> unavailable=1 missing_sessions=<n> model_sessions=<k>`, with no measured fields: the room is the same `room=` field as the normal line, so the harness reads it as its own record, and it never looks like a full measurement. The guard has charged each missing session once at its worst case before the line.
Numbers and fixed labels only; never text. It stays in the worker log: `calls.end_call_log` accepts
only its fixed fields, so nothing extra is sent to the server. The SDK reports no money, no
remaining allowance and (Gemini) no time-to-first-audio (`RealtimeModelMetrics.ttft` is -1), so
those read `unavailable`: read cost and allowance in AI Studio. This is ordinary
integration-test telemetry, not a benchmark.

### First live call: what to check (not yet run at this head)

1. **API access:** the key's project is on the free tier (no billing) and the worker starts with
   `AGENT_VOICE_PROVIDER` unset and `GOOGLE_API_KEY` set; no `voice session closed with an error`
   line. If the model is refused, try the next identifier in the table (by changing
   `AGENT_VOICE_MODEL` only); there is no automatic fallback.
2. **Speech in and out:** the call page's agent state moves to speaking, the greeting is heard,
   barge-in works and the caller's words are understood (turn detection is the model's).
3. **A tool call against Frappe:** ask a knowledge-base question (`search_kb`); then verify with
   the code entered on the call page, and book with the on-screen confirmation. Confirm the
   model waits for a tool result before claiming success (the plugin declares tools non-blocking
   on `3.8` models, so it may speak between the call and the result) and says nothing as fact
   before `committed`.
4. **Latency:** response time as heard, and the `e2e_latency_*` fields in the usage line.
5. **Handover:** with `HANDOFF_ENDPOINT_ENABLED=true`, check that the AI goes quiet from the moment
   the colleague's microphone is live (there is no spoken line on this path) and that the call-log end and `end_session`
   ran once.
6. **Quota and the end of the call:** the usage line's `errors=` field (look for `rate_limit`),
   the AI Studio usage page, and what happens at about 10 minutes (GoAway).
7. **Two-way audio and the hold:** after the colleague joins, the caller hears them and they hear the caller (verified in code and offline tests only, not yet heard). During the 3 second hold the AI is silent; confirm that nothing the model started during the hold becomes audible after a release (a failed or stale completion): the SDK cuts the output and interrupts the generation, but the Google plugin's server-side tool replies cannot be proven inaudible offline.
8. **Comparison:** the same call with `AGENT_VOICE_PROVIDER=livekit-inference` (it consumes
   LiveKit Cloud's included allowance).

## Caller code entry and booking confirmation on a live call (R10)

The caller's one-time code and their on-screen booking answer never go through the conversation.
The worker registers four **room RPC methods** on the agent participant
(`src/receptionist/caller_channel.py`); they are handled by the trusted runtime
(`VerificationEntry`, `RuntimeConfirmation`) and never reach the LLM, a tool, a log line or the
call log. The model hears only fixed status ("verification completed", "not accepted",
"expired", "confirmed", "declined", "proposal expired") via `generate_reply(instructions=...)`.

Only the first participant the agent session links (the caller, see limitation (v)) is served; any other identity
gets `{"result":"forbidden"}`. Payloads are UTF-8 JSON, at most 512 bytes, with exactly the fields
below (wrong type, extra field or oversize → `{"result":"invalid"}`, nothing sent to the server).
Every response is a JSON object with a `result` field.

| RPC method | Request payload | Response |
|---|---|---|
| `receptionist.state` | `""` or `{}` | `{"result":"ok","verification":null\|{"expires_at"},"confirmation":null\|{"ref","action","summary","expires_at"}}` |
| `receptionist.verification.submit` | `{"code":"123456"}` | `result`: `verified`, `rejected`, `expired`, `no_challenge`, `invalid`, `session_ended`, `failed`, `unknown` |
| `receptionist.confirmation.answer` | `{"ref":"<ref from state>","approved":true\|false}` | `result`: `confirmed`, `declined`, `superseded` (no such pending proposal), `expired`, `not_verified`, `rejected`, `failed`, `unknown`, `invalid` |

- `ref` is a runtime-local handle for the proposal currently shown; the runtime sends the
  confirmation token it holds for that proposal (trusted-runtime credential). A `ref` for an
  older, declined, expired or superseded proposal is refused; sending the same confirmation twice
  is answered `confirmed` without a second server call.
- No method sends a code to the caller's browser (BL-01). A person holding `AI Test Inbox` reads the
  pending simulated message in Desk (page `ai-test-inbox`) and the caller types it. Nothing is sent
  by SMS, email or WhatsApp.
- The browser has no push notification: it polls `receptionist.state` (for example every 1-2 s)
  while the call is open and shows the code field or the confirm/decline buttons.

A browser client (`livekit-client`, connected as the caller) calls, for example:

```js
const agent = [...room.remoteParticipants.values()].find((p) => p.kind === ParticipantKind.AGENT);
const call = (method, payload = {}) =>
  room.localParticipant
    .performRpc({ destinationIdentity: agent.identity, method, payload: JSON.stringify(payload) })
    .then(JSON.parse);
const code = window.prompt("Code from the simulated test inbox");
await call("receptionist.verification.submit", { code });
const { confirmation } = await call("receptionist.state");
await call("receptionist.confirmation.answer", { ref: confirmation.ref, approved: true });
```

**Playground and `lk` CLI:** not verified here (nothing was run against LiveKit). As far as this
chunk knows, the LiveKit Agents Playground has no generic "perform RPC" control, and an `lk` CLI
participant would join with a *different* identity than the caller and is refused by design. A
live demo therefore needed a minimal caller page (the docs' browser demo, R6) with these calls
above. That page (`demo/caller.html`, described below) is retired (S2-10); the live caller path is the Wren call chip (`ui: wren`).

## Stated limitations

- **Gemini reconnect (P-441, `receptionist/gemini_reconnect.py`).** After a go-away or a dropped socket, a reconnect that fails for a passing reason (network, timeout, server error) is tried up to three times within 9 s; a refusal (key, quota, billing, 4xx, 1007, 1008, anything unknown) ends the session at once, and the call's first connect is not retried. The caller can hear up to 9 s of silence. What can be lost: the AI's sentence in progress is cut and not repeated; without a resumption handle Gemini gets the text history only; a reply our code asked for during the gap can be lost or late. The 9 s start with the first try, after the old connection has closed. Each try has 4 s, so a Gemini that is slower than that on every try ends the call after about 8 s. A dropped try may stay in its closing handshake for up to about 10 s beside the next try; how Gemini treats that is unverified. The 9 s stay under the spend guard's 10 s usage wait: a `CALL_USAGE_WATCHDOG_S` set below about 10 s shortens the retries, because the guard then ends the call first. The stop signal comes from our own closes only: when the SDK closes a session by itself while a tool is still open, tries can go on until the 9 s are over.
- (i) Simulated delivery (S2, BL-01): the code goes only to the simulated test inbox, which a person reads in Desk; it does not prove control of the contact address. Transcript redaction knows only the codes the caller typed, so a code read aloud and never typed is left to the generic digit rules. Real out-of-band delivery, multi-caller rooms and revocation on departure are out of MVP scope.
- (ii) The caller's microphone stays live while a code is displayed or entered; callers must enter codes only on screen and never read them aloud. Gating voice input during verification is deferred to the hardening slice.
- (iii) Plain `http://` to Frappe is accepted because the owner-approved demo reaches Frappe over a private Tailscale address; TLS enforcement is deferred to the hardening slice.
- (iv) Recording and trace policy: the primary control is the explicit record policy: the worker starts the `AgentSession` with `record={"audio": False, "traces": False, "logs": False, "transcript": False, "redaction": True}`, the room's default text input off (`RoomOptions(text_input=False)`) and no remote session host (`session_host=False`), and its own code sets no tracer provider or exporter. In addition, the SDK's `rpc_tracing.install` (the only installer of `TracingRpcInterceptor`, whose span attributes are `lk.pii.rpc.payload` and `lk.pii.rpc.response`) is replaced by a no-op before the session starts, and the interceptor is removed from the local participant after connect and on every `connection_state_changed`, immediately and again on the next event-loop turn, before any caller-channel handler is registered. Tested without a network (`agent/tests/test_session_policy.py`, `agent/tests/test_caller_channel.py`): the policy, room options and `session_host` passed to `AgentSession.start`; the SDK's real incoming-RPC chain on a real `rtc.LocalParticipant` with an in-memory span exporter and a real issued code (the code appears in no exported span with this setup, and does appear, as a positive control, when the interceptor is left installed); a real `rtc.Room` emitter with an SDK-style re-installing `connection_state_changed` listener registered before and after ours (with the worker's setup the interceptor is never installed, in either order); and, with the installer deliberately left un-neutralized, the real installer running in each order (counted) with the interceptor present only until the next loop turn when ours ran first. The reconnect is a simulated `connection_state_changed` event. Not exercised: native RPC registration (`register_rpc_method` needs the LiveKit native runtime), a native reconnect, a live LiveKit Cloud project and that project's own recording, observability and redaction settings, and browser execution.
- (v) The caller is the first participant the SDK links, captured by an observer registered after the SDK's own room listeners and before the room connects, and read again at the first request; a replacement participant is never served. The SDK keeps no record of its first link, so the capture is by observation: a participant who joins by event is read inside the same synchronous emit as the SDK's link, and one already in the room is read one loop turn after the connect event (when the SDK links it). Residual window: if the SDK linked A, cleared A and linked B within one loop turn before either read, B would be pinned. Tested with the SDK's own `RoomIO` link and disconnect callbacks on a real `rtc.Room` (A linked, cleared, B linked before any request: A is pinned); not tested against a live room.
- (vi) Verification recovery is fail-closed: if a completion's reply is lost, the runtime keeps the saved code, request and idempotency key and replays them on the next entry; if the replay is answered with a refusal that does not settle the operation (for example a wrong code whose first reply was lost, replayed and answered `policy_refused`), the verification stays `pending_check` until a settling response or the end of the session, and `verify_customer` also returns `pending_check` meanwhile. There is no verification-specific exception. Recovery: end the call and start a new session (the existing session lifecycle), which verifies again with a fresh challenge. Tested by `test_a_non_settling_refusal_of_a_completion_retry_keeps_the_saved_request_and_key`.
- (vii) A `session_expired` answer to any method except `session.start_session` ends the local session context, also for the headerless verification calls (`complete_verification`) and also when an earlier lost attempt makes a keyed write's outcome `unknown` (the write stays open; the session is over). A `session_expired` or `session_ended` answer to a verification completion, or a session that ended while the completion was on the wire, drops the in-flight completion and adopts nothing: the entry returns `session_ended`, later session-bound calls are refused locally as `session_ended`, and the call log and `end_session` are not sent (the server would refuse them). Tested by `test_a_session_expired_completion_ends_the_local_session_context`, `test_a_lost_completion_reply_then_session_expired_ends_the_session_locally` and `test_a_session_ended_while_a_completion_was_on_the_wire_does_not_raise`. (Owner-accepted 2026-12-02.)
- (viii) Overlapping identical keyed writes (for example concurrent duplicate `create_ticket`, `escalate` or `update_profile_field` calls issued before the first reply returns) are treated conservatively as a retry of an unanswered send. If they receive only definite non-settling refusals (`policy_refused`, `not_found`), the operation stays open in the evidence and the key is retained until a settling reply for it (a later identical call replays that key). The call-log outcome is then `unknown` unless a higher-precedence outcome already applies; the precedence in `SessionEvidence.outcome` is: `escalated` (a committed ticket or escalation) first, then `unknown` (an open write), then `unresolved`, then `resolved_by_ai`, then `abandoned` (caller disconnected) or `unknown`. No duplicate write and no false success. (Owner-accepted 2026-12-02.)
- (ix) Call-log evidence is classified from the client-level response envelope before the tool layer validates method-specific fields. (1) Business writes (ticket creation, escalate, booking book/reschedule/cancel, profile update): a server reply that reports success but lacks required method-specific fields is treated as `unknown` by the tool and the key ledger (the key is kept for a replay) while the evidence counts the envelope as settled, so the call-log outcome can differ from the tool result; it arises only from a server contract violation. (2) Verification completion (its own challenge key; not in the ledger): the call-log summary never claims a verification the worker did not establish. It reads `Caller verified: yes` only when a validated completion was adopted for the session (`SessionContext.ever_verified`, kept after the verification expires); `unknown` when a completion was sent and not answered, or answered with a success the runtime could not adopt (a malformed reply: the entry returns `unknown`, nothing is adopted and no verification is granted), or refused only after an earlier attempt that may have landed; `no` when none was attempted or only definite refusals were received. The call-log payload has no structured verification field (it is direction, times, `summary`, `outcome` and an optional `ticket_id`), so no Frappe change is involved. What remains: if a completion succeeded on the server but its reply was lost, the worker does not hold the rotated credential and the call-log write itself may be refused (`unauthenticated`). Tested by `agent/tests/test_verified_summary.py`. (Owner decision 2026-12-02: the summary must not claim verification; fixed here.)
- (x) (L-58) A call log whose end is lost stays `In Progress`. `calls.end_call_log` is retried with the same key and the same body until it is confirmed or the finalize window closes. A lost end is audited by name: `finalization.write_lost` when the finalizer gives up at the window's close, and `call_log.end_lost` when the shutdown's one attempt fails (`call_log.end_retry` marks each retry). Nothing repairs the row afterwards: the server has no backstop that closes an `In Progress` row, so the TP row keeps that status and no end time. A lost start (`call_log.start_lost`) is repaired by the end (`started_at`). An end whose worker clock is more than 300 s ahead of the server is refused (`ended_at_in_future`), and the row stays `In Progress`. Since S1-4c F1 a spend-guard stop goes through the state machine (`spend.stop`, end reason `max_duration`, logged `Completed`), and a voice provider error too (`session.lost`, `provider_error`, logged `Failed`); their call-log end is written by the finalization before `end_session`, like every other end. A shutdown of the job by the backstop (a stop or an error the state machine did not end within 20 s; a stuck call may so live up to 10 s longer after a spend stop than before P-355) is still audited by name only. Tested by `agent/tests/test_call_log.py`: `test_a_lost_end_leaves_the_row_in_progress_and_is_audited_at_shutdown`, `test_a_lost_start_is_repaired_by_the_end`, and `test_an_end_clock_more_than_300_seconds_ahead_is_refused_and_the_row_stays_in_progress`. (Documented limitation of S1-4c PR C; no S1-7 follow-up is scheduled.)
- (xi) S1-4c PR D, staff call-action route: no key rotation overlap. The worker accepts one `kid` (`hold-1`) and one key, read at start; rotating the key file needs a worker restart (see (xii) for what a restart does to calls). Hold-capability.md section 3 expects an overlap window that is not built.
- (xii) S1-4c PR D: a normal stop lets a running call finish (up to 780 s); meanwhile the guest token endpoint answers 503. A call that outlasts the 780 s is ended. A second stop signal, a kill or a crash ends all calls at once, and their capabilities go with the process (the jti store is in memory); a staff member whose call ended that way sees the call end, not a refusal that tells them why. The first stop signal is the second one when the worker has already given up on LiveKit and is draining by itself (L-88).
- (xiii) (L-74) S1-4c PR D, revocation tie: a new admission in the same wall-clock second as a revocation is refused, and the refusal lasts longer if the clock steps back (hold-capability.md section 4, check 4). It fails closed; a new press after that second works.
- (xiv) (S1-4c PR D, P-324) A shutdown that lands during an in-flight settlement may leave that settlement unconfirmed, booked at its full reservation value. This is accepted. No finalizer starts after the shutdown (`finalization.not_started`): the final writes that the finalizer would have made after the shutdown are not sent, and `CallShutdown` performs the end writes and the one settlement. `CallShutdown` sends the unanswered mark and the live-call clear itself, with their normal keys, before `end_session`, when the finalizer has not confirmed them (P-366). What is lost when Frappe does not answer is L-89. After a shutdown, the rest of a transition committed before it may still start a tracked, keyed Frappe write, for example `handoff.reset_after_recovery` (P-339). A final `ended` room-metadata write still in flight at the shutdown is cancelled by `aclose`, so people still in the room can see the earlier state until it closes (P-340).
- (xv) The 2 s silence check (`floor_verify`) counts from the start of the check, after the row's earlier requests (revoke publish, mute, remove participant), each with its own limit. So when LiveKit does not answer, **the caller may hear one staff member for up to 5 s although Hold was pressed, and up to 7 s after Return to AI**, before the call ends as `floor_unverifiable` (fail closed); the AI stays silent in that time. Not measured live.
- (xvi) (S1-4c PR D) If the state machine ever refused one of its own timers, the supervisor drops it with an error line and `timer.dropped`, instead of retrying it for ever. No way to reach this is known. The limit of that timer is then gone: for `max_call` only the spend guard's own duration limit is left.

**Behaviour covered by tests.** Booking, retry, call-log and caller-pin behaviour (what `agent/tests` cover): a booking execution reserves its proposal, request and idempotency key before the first call is sent. Every keyed call tells the client's send observers its method and idempotency key before its first network send, so the key ledger (ticket creation and escalation, the four booking methods, profile update) and the call-log evidence (ticket creation and escalation, booking `book`/`reschedule`/`cancel`, profile update) mark the operation open before the send and, apart from the first-send rule below, close it only by a response for which `contract.settles` is true. `calls.start_call_log`, `calls.end_call_log`, `session.start_session` and the verification completion use their own single key per runtime or challenge with the same replay rule and are not part of the ledger or the evidence (the one exception: a definite `policy_refused` makes the call-log end retry under the same key in this order: without its `ticket_id`; with its `ticket_id` but without its `staff_user`; without both: at most three extra sends, and each dropped field is audited once, by name, as `call_log.ticket_dropped` or `call_log.staff_dropped`; S1-4c F1 item B). A reply closes only the state of the key that produced it: a late reply for an older key leaves the current key and its operation untouched, and a stale `propose_booking` reply settles its own key without being published. Once an attempt may have reached the server (unknown, a transport failure, a malformed answer, an exception or a cancellation) the reservation is released only by a response that settles that operation (`contract.settles`: success, `operation_failed`, `slot_no_longer_available`, `version_conflict`); refusals such as `operation_in_progress`, `rate_limited`, `internal_error`, `unavailable`, `session_expired`, `policy_refused` or a local `session_ended`, and further transport failures, leave it reserved, so no replacement proposal or second call goes out beside it and a retry replays the same request and key (a conflict such as `slot_no_longer_available` drops the proposal and is never retried automatically). A definite refusal of the FIRST send (no earlier attempt that may have landed) closes the operation: a retryable one releases the booking reservation, a final one drops the proposal; an ambiguous first attempt (timeout, transport error, malformed answer, cancellation) never closes it. Within one client call, an ambiguous first attempt followed by a non-settling refusal stays `unknown`. A stale proposal or challenge reply (a newer request started, or a reservation was made, while it was on the wire) is not published. A verification completion is reserved the same way: the saved code, request and key survive until a settling response and the view stays `pending_check` (`check_verification` reports it before an earlier, still valid verification). A challenge reply that arrives after a completion started is not published; the caller's current view is returned instead. The customer's answers to one proposal are serialized and announced once, and an answer whose proposal was replaced meanwhile is `superseded`. No second attempt of any keyed call is sent once the session has ended (`start_session`, which runs before a session exists, is unaffected). The call-log evidence opens a write before its first send and keeps it open, per (method, idempotency key), until `contract.settles`; a non-settling refusal of an open operation leaves it open and adds no failure to the outcome, and any later reply of any class for a key that is already settled leaves its settlement state and the outcome unchanged (the request counters in the summary still increment; only a new send of that key reopens it). The caller pin is described in (v) above.

## Live demo runbook (worker on the Hub) (R6)

**Where the live call runs.** The worker host is the Hub (Linux, user `t3code`). The voice worker, the `lk`
CLI and `run-call.mjs` run there. Laptop: browser participant only (joins the call in a browser); it runs no
worker, tests or builds.

**Retired (S2-10): the files are removed and not served.** The description below is kept for history.
`demo/caller.html` + `demo/caller.js` were a **synthetic-data
demo harness** that played the caller's device: it joins the room, publishes the microphone, plays
the agent's audio (and, after an authorized takeover, the admitted staff member's: any remote
audio track, never its own microphone), shows the connection and the agent's state (`lk.agent.state`), polls
`receptionist.state` every 1.5 s, and offers the code entry and the
confirm/decline buttons over the R10 RPC methods. It was a static page with no build step, loading
`livekit-client@2.24.1` (UMD) from jsDelivr with an SRI digest. It holds and mints no credentials:
the human pastes the `wss://` URL and a short-lived participant token. The page clears the pasted
short-lived participant token when Connect is pressed and keeps it in memory without using browser
storage or the page URL. The pinned LiveKit client sends the token in the TLS-protected signaling
URL. RPCs go only to the single participant whose kind is `AGENT`; text from the agent is
shown with `textContent` only. Its method-name and payload checks went with the page in S2-10;
`caller_channel.py` stays covered by `tests/test_caller_channel.py`. **Not yet run in a browser or against LiveKit.**

**Prerequisites (Hub, Linux shell):**

- LiveKit CLI `lk` on the Hub (commands below were written from the `lk` v2.20.1 source and have not been
  run). TODO (Hub setup): install method for `lk` on the Hub; the `winget` install used on Windows does not apply.
- `agent/.env.local` with the names from [.env.example](.env.example): `LIVEKIT_URL`,
  `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`, `FRAPPE_BASE_URL`, `FRAPPE_RECEPTIONIST_API_KEY`,
  `FRAPPE_RECEPTIONIST_API_SECRET`, `FRAPPE_TRUSTED_RUNTIME_API_KEY`,
  `FRAPPE_TRUSTED_RUNTIME_API_SECRET` and `GOOGLE_API_KEY` for the default `gemini-live` provider
  (or `AGENT_VOICE_PROVIDER=livekit-inference` with `AGENT_LLM_PROVIDER`, `AGENT_LLM_MODEL` and, for
  OpenRouter, `OPENROUTER_API_KEY`, `OPENROUTER_BASE_URL`). The Frappe site must be a
  synthetic demo site with the `ai_call_center` app and seeded synthetic contacts, articles and
  slots; without it the worker starts no AI session and the session-bound tools are disabled.

**1. Start the worker** (terminal 1, on the Hub, from `agent/`):

```bash
uv sync --locked
export PYTHONPATH=src
uv run python -m receptionist.agent dev
```

It registers with LiveKit Cloud under the agent name `ai-receptionist`. Because the worker sets an
agent name, LiveKit does **not** dispatch it automatically: every room needs an explicit dispatch.

**2. Create a participant token with the dispatch** (terminal 2, on the Hub, from `agent/`). `lk` reads
`LIVEKIT_URL`, `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET` from the environment; load only those three names from
`.env.local` into this shell (nothing is printed or written):

```bash
set -a
. <(grep -E '^(LIVEKIT_URL|LIVEKIT_API_KEY|LIVEKIT_API_SECRET)=' .env.local)
set +a
room="rec02-demo-$RANDOM"
lk token create --join --room "$room" --identity caller-demo --valid-for 15m --agent ai-receptionist --token-only
echo "$LIVEKIT_URL"   # the wss:// URL to paste into the page
```

`--agent ai-receptionist` embeds a room configuration with an agent dispatch in the token; it takes
effect when the room is **created** by this join, so use a fresh room name for every call.
Alternative (token without `--agent`): `lk dispatch create --room $room --agent-name ai-receptionist`.
Use one of the two, not both: a second agent in the room disables the page's RPCs. The token
grants `roomJoin` for that room only and expires after 15 minutes; it is shown once in the terminal
— do not save it to a file.

**3. Serve the page** (terminal 3, on the Hub, from the repository root):

```bash
uv run --directory agent python -m http.server 5173 --bind 127.0.0.1 --directory demo
```

(Retired in S2-10: `caller.html` no longer exists; this step is kept for history.) Open
<http://127.0.0.1:5173/caller.html> in a browser that can reach `127.0.0.1` on the Hub. TODO (Hub setup):
the route from the laptop browser to this page is not set up here; the laptop joins as a browser participant
only. Microphone access needs a secure context; `http://127.0.0.1` and `http://localhost` count as secure, any
other plain-`http` host does not.

**4. Join.** Paste the `wss://` URL and the token, press *Connect and start microphone* and allow
the microphone. The agent appears as *Agent: … (listening)* once dispatched and greets you (press
*Enable agent audio* if the browser blocked autoplay).

**5. What to say** (synthetic details only):

- KB search: "What are your opening hours?" (answered from a published article; unpublished
  drafts are never used).
- Ticket: "My last invoice looks wrong, please open a ticket." (`create_ticket`).
- Verification: "I'd like to book a Sunrise Sound Bath; my email is <the synthetic contact's email on
  the demo site>." The *Verification code* panel appears. A person holding `AI Test Inbox` reads the
  code in the Desk page `ai-test-inbox` (BL-01); the caller types it into the field and presses *Submit code*
  (`receptionist.verification.submit` → `verified`). Never say the code aloud.
- Booking: "Which Sunrise Sound Bath times are free on <a weekday>?" then "Please book the 10 o'clock."
  The agent proposes it; the *Confirm the proposed booking* panel shows action, summary and expiry:
  press *Confirm* (`receptionist.confirmation.answer` → `confirmed`, then the agent books it) or
  *Decline* (nothing is booked). Saying "yes, book it" is never a confirmation.

The *RPC results* list shows each call's `result` only (never a code).

**6. End the call.** Press *Hang up*. The agent session closes when the caller leaves; when the job
ends (LiveKit closes the empty room after its departure timeout, or `lk room delete $room`), the
worker's shutdown callback ends the call log (`calls.end_call_log`, started at connect) and then ends the AI session
(`end_session`).

**Not covered:** human handoff or warm transfer by telephone (an `escalate` reports
`requested`/`queued`, never a live transfer; the browser handoff is the next section),
telephony/SIP/PSTN, real code delivery (SMS, email,
WhatsApp), more than one caller per room, and any automated browser test. Not verified here: the
page in a real browser, the `lk` commands against a LiveKit project, the dispatch, and the shutdown
timing — nothing in this chunk was run against LiveKit.

## Human handoff (demo) (HANDOFF-01)

A staff member can join a live call from a browser, with their own login and microphone, and the
ticket's handoff status becomes `transferred` **only** after the human is really connected. It
reuses LiveKit rooms, the worker's existing trusted-runtime session and the Frappe handoff grant
(docs/12 §1.10, server branch `handoff-01-server`); there is no console, queue or new service.
[`demo/staff.html`](demo/staff.html) + [`demo/staff.js`](demo/staff.js) are a static, synthetic-data
page (same rules as the retired caller page: `livekit-client@2.24.1` with SRI, no build step, no storage,
`textContent` only, no logging). **Not yet run in a browser or against LiveKit or a Frappe site.**

**How it works.** (1) The model's `escalate` leaves the ticket's handoff `requested`/`queued`
(never `transferred`). (2) The staff member calls `handoff.request_grant` for that ticket under
their **own** Frappe credential and gets a single-use **handoff token** (5 minutes, shown once).
(3) The staff page sends it to one route of the worker (`POST /handoff/room-token`); the worker
validates it with the trusted-runtime credential (`handoff.validate`, non-consuming) and answers
with a LiveKit room token for exactly that staff identity, for this call's room only, microphone
publishing only, 5 minutes. (4) The page joins the room with the microphone. (5) When that
identity's microphone is live (below) for 3 seconds the worker calls `handoff.complete` (trusted
runtime, one stable idempotency key per grant). (6) Only on a `committed` answer the AI closes its
session and leaves the room (**there is no spoken line on either provider**: the hold keeps the audio output off, so the
fixed `HANDOVER_LINE` that `finish_handover` still queues on the pipeline provider is never audible;
the staff member's live audio is what tells the caller), and the call-end path runs once (`calls.end_call_log` then
`session.end_session`, outcome `escalated`). Caller and staff member keep talking in the room.

**The AI is silent and deaf while the human is connected.** From the moment the validated staff
member's microphone is live (the start of the 3-second hold) until `handoff.complete` is decided,
`handoff.ConversationHold` switches the session's audio input off (`session.input`,
`voice/io.py:597`: the room stream is detached, so its frames are dropped at
`room_io/_input.py:204-206` and never reach `AgentActivity.push_audio`, `agent_activity.py:1758`,
or the plugin's `push_audio`, `realtime_api.py:884-893`), its audio output off (`session.output`,
`voice/io.py:720`: a generation that starts afterwards has no audio sink,
`agent_activity.py:4534`), and calls `session.interrupt(force=True)` (`agent_activity.py:1967-1995`;
the speech's tasks are cancelled and the playout buffer cleared, `generation.py:764-772`). The
plugin's own `interrupt()` sends nothing to Gemini under automatic activity detection
(`realtime_api.py:985-987`, `:997-1006`), so a server-side turn already started is not cancelled:
the output switch and the interrupt are what keep it from the caller, and a partial turn may still
be recorded in the chat context (it was in the live call, `conversation_item_added` 3 ms after the
interrupt). If `handoff.complete` is refused or not confirmed, or the staff member leaves or
mutes, or the caller leaves, input and output are switched back on and the AI continues with the
caller (the fixed status is told to the model only after that); `handoff_status` is `transferred`
only on a committed `complete`, as before. Only the one browser origin, token and 3-second hold of
this section are involved; nothing about the grant, validate or complete protocol changed.

**Language.** The instructions pin English and `AGENT_VOICE_LANGUAGE` (optional, `gemini-live`) can
pin the Live API's `speech_config.language_code` (see "Conversation language" above). The room's
audio input is bound to the caller for the whole call: the SDK pins the first linked participant
(`RoomIO._init_task`, `room_io.py`), and the worker also binds it explicitly the moment it pins
the caller (`agent.pin_caller` -> `session_policy.bind_input_to_caller` -> `RoomIO.set_participant`),
which closes the one-loop-turn window before the SDK's own pin. If the caller's link clears,
the model has **no** audio source (`RoomIO._on_participant_connected` rejects every other
identity, so a staff member is never linked in the caller's place) until the caller reconnects
with the same identity; the staff member and the caller hear each other directly in the room.

Why the worker listens: the browser is not in the room, a room token can only be signed by the
holder of the LiveKit secret (the worker) and the worker has no other channel to a browser. The
route lives **inside the existing worker job process**, is off unless enabled, binds one address,
allows one browser origin, reads at most 1 KiB, caps presentations per call and answers every
refusal identically (`403 {"result":"refused"}`). It has no TLS: keep it on loopback, or on a
private tailnet address by explicit setting. One worker process serves every concurrent
call on that one port (see below).

**Prerequisites.**

- Everything in the live demo runbook above, plus the `handoff-01-server` contract deployed on the
  demo site. The staff user is a real Frappe user with role `Agent`/`Agent Manager`, an enabled
  Helpdesk agent with write permission on the ticket (never a service principal, the trusted
  runtime or `Administrator`), with their **own** API key and secret (User → API Access).
- Add to `agent/.env.local` (names in [.env.example](.env.example); the LiveKit key and secret are
  the worker's existing ones) and restart the worker:
  `HANDOFF_ENDPOINT_ENABLED=true`, `HANDOFF_ENDPOINT_PORT=8787`,
  `HANDOFF_STAFF_ORIGIN=http://127.0.0.1:5173` (the origin that serves `staff.html`, exactly; never
  `*`). `HANDOFF_ENDPOINT_HOST` defaults to `127.0.0.1`; a wildcard address is refused.
  **Multiple concurrent calls:** the worker runs one listener on this one port for all calls; each call
  registers with it, and the staff page needs no port or room knowledge. The page posts the grant
  token and, as an optional routing hint, the `ticket_id` its grant was issued for (the page already
  has it from `handoff.request_grant`); the request goes only to the calls that escalated that ticket,
  the one with the latest escalation first, in the server's own order (the creation time and
  name of the escalation's operation, which `ticket.escalate` reports for a live transfer, the
  same order the server picks the session of a grant by), so the server normally validates it
  once, in the owning call's session. A ticket several live calls still list (re-escalated in
  another call) normally does not let an older call use up the request's 3 validations before
  the current one; against a server that reports no order the worker falls back to the order it
  saw the escalations in, and then a refusal is possible when more than 3 newer-looking calls
  list the ticket. One routing deadline of 10 seconds covers the whole request. A request without `ticket_id` is offered to at most 3 waiting
  calls in no particular order, so with several calls waiting it can be refused although the grant
  is valid; the bundled demo page `demo/staff.html` posts the token only and is therefore for
  single-call demonstrations (the Desk ticket call panel sends `ticket_id`). A grant reaches only the call whose AI session it belongs to
  (the server validates it per session), and that call alone mints the room token for its own room.
  With the endpoint enabled `agent.main` selects the thread job executor so every call lives in the
  one process that holds the registry. **All concurrent calls share that one process, so a crash or
  out-of-memory error of the worker ends every call at once.** Several worker processes are not
  supported and refused loudly: a worker started with the endpoint enabled binds and holds the port
  from startup (also while no call is active); a second worker that finds it held exits at startup
  with a clear error (`HandoffPortInUse`), so calls never run silently without browser handoff. Run
  exactly one worker process per handoff port.

**Staff steps** (call in progress; the caller asked for a person, e.g. "I'd like to speak to a
person", so the model used `escalate`):

1. Find the escalated ticket in Helpdesk (its AI handoff status is `requested`/`queued`) and note
   its ID. The call must still be active: a grant for an ended session is refused.
2. Get a handoff token under your own login (PowerShell 7; the secret is typed masked and the token
   goes to the clipboard, nothing is printed or saved):

   ```powershell
   $site = "https://<demo-site>"
   $key = Read-Host "Your Frappe API key"
   $secret = Read-Host "Your Frappe API secret" -MaskInput
   $reply = Invoke-RestMethod -Method Post -Uri "$site/api/method/ai_call_center.api.handoff.request_grant" `
     -Headers @{ Authorization = "token ${key}:${secret}" } -ContentType "application/json" `
     -Body '{"ticket_id":"<ticket id>"}'
   $reply.message.data.handoff_token | Set-Clipboard
   ```

   Alternative, untested here (the server documents `request_grant` as tested with API keys only,
   not the login-session CSRF path): in the Frappe desk browser console while logged in as yourself,
   `frappe.call({method: "ai_call_center.api.handoff.request_grant", args: {ticket_id: "<ticket id>"}, callback: (r) => copy(r.message.data.handoff_token)})`.
3. Open <http://127.0.0.1:5173/staff.html> (the same static server that served the caller page). Enter the
   `wss://` LiveKit URL, the worker endpoint `http://127.0.0.1:8787` and paste the token; press
   *Join the call with my microphone* and allow the microphone. The token field is cleared at once.
4. Talk. From the moment your microphone is live the AI is silent (it neither speaks nor listens)
   and about three seconds later it leaves; on both providers it says nothing when it leaves (the
   hold keeps the audio output off, so there is no spoken line after the takeover). Press
   *Leave* when done.

**What counts as a completed handoff** — all of these, nothing less:

- a grant requested by an authorized staff user for this call's escalated ticket, validated by the
  worker for this call's AI session (single use, 5 minutes);
- a *standard* participant whose identity equals the validated staff user is in the room, publishes
  a **microphone** track that the worker has subscribed to and that is **not muted**, held for 3
  seconds (joining alone, joining without audio, a muted or video-only track, another identity,
  another participant kind, or the right identity without a validated grant never completes),
  while the caller is still in the call (a handoff into a room the caller has left is never completed);
- the server answers `handoff.complete` as `committed` (it re-checks the grant, the session, the
  ticket and the staff user's authorization, and it is the only writer of `transferred`).

Evidence to look at: the ticket's AI handoff status is `transferred`; the call log (`TP Call Log`)
has outcome `escalated` and a summary with `Handoff: transferred.` and `Ended by: completed human
handoff.`; the grant is `consumed` with the staff user as participant; the audit rows. If the
server refuses `complete`, the human is removed from the room, then the AI hears and speaks again
and keeps handling the call (told only a fixed status) and nothing is claimed; if the answer stays uncertain after four tries with
the same key, nothing is claimed and, while the human is live, the AI stays held: after another full
hold (3 s) the same key is sent again, without a new presentation, up to three such rounds per grant. The call summary says `Handoff unconfirmed` when a completion
was sent and its result never confirmed because the grant expired meanwhile or the three rounds
ran out (in both cases the admission is withdrawn, the person is removed and only then does the AI
take the call again). With every send unanswered and timing out, the three rounds take about 75 s
from the first send, and the removal up to about 8 s more; the staff member and the caller can talk
meanwhile, and the hold limit (120 s from the escalation) still applies. The completion is never sent while the worker's own room connection is not `CONN_CONNECTED`,
and after a reconnect a fresh hold period comes first. (`rtc.Room.isconnected()` returns true in
every state except disconnected, reconnecting included, so it is not used.)

Closing the handoff runtime (`aclose()`) first refuses new presentations, then removes a pending,
never-transferred admitted person with the same bounded retries, and only then detaches from the room.
A grant with a completion send whose outcome is unknown is flagged `Handoff unconfirmed` in the summary if it is later withdrawn (expiry or the attempt cap) or if the call closes without a committed handoff; a grant is flagged once a completion send was attempted for it, even if the attempt failed before reaching the server; a grant for which no send was attempted, or that later committed, is not. The summary text describes only the completion outcome (`Handoff unconfirmed: a completion was sent but its result was not confirmed.`); it does not say whether the AI resumed. The call log writer marks this evidence (`finalize_evidence()`) right before it freezes the summary, on the shutdown path and on the normal end, with no await in between. A completion that commits during the shutdown (for example while the transcript is written) is therefore recorded as transferred, not unconfirmed. The writer does not wait for the removal retries of `aclose()`.

While a completion is pending, the AI resumes with the caller as soon as the staff member is seen to have left the room (the worker's own connection is up and the person is not listed); the request stays in flight, and a person who is live again before the reply holds the AI once more. A mute, or a reconnecting or lost connection, does not release the hold. All of this, and every other release of the handoff runtime described here, counts only while the state table has the AI live (`ai_active`, `escalation_requested`): in `initial_hold`, `staff_admitting` and a recovery only the table's rows release (T31, T61), so the caller waits in silence for the next staff member until the hold limit, and the runtime's release, with its note for the model, waits until the AI is live again. A `committed` reply with the person absent is still recorded as a divergence, and so is one for an admission that was withdrawn while it was in flight.

When an admission ends without a transfer (refused, diverged, expired, or its three cycles used up), the person is removed first and the AI is released after the removal is answered. A person who has left the room delays nothing. A mute is silence only when the microphone grant was never given or was taken back for certain: otherwise it can be undone at any moment, so the AI stays held until a removal or revoke is answered. A release that has to wait is kept and asked again (1 s after each unanswered round) until it is made, the conversation is held again, or the call ends. The model is told the outcome only when the AI can speak.

A send needs a full hold of continuous presence. When the staff member is seen to have left while a completion is pending (the same condition as above: the worker's own connection is up and the person is not listed), that completion cycle sends nothing further and ends as unconfirmed, with the grant still flagged. A request already in flight is never cancelled and its reply is handled as above (`committed` with the person present is a transfer, with the person absent a divergence); a retry sleep ends at once and no retry follows, even if the person has already rejoined. If the person is live again when the cycle ends, the AI stays held, a fresh full hold starts and leads to a new cycle with the same key, within the three cycles per grant (at the cap the admission is withdrawn, the person removed and then the AI released); if the person is not live, the AI resumes and is told the outcome was unconfirmed. A mute, a reconnecting or a lost connection does not mark the cycle.

**Limitations (handoff):** If the staff member disconnects or mutes (or the caller leaves) while `handoff.complete` is in flight and the server commits `transferred`, the ticket stays `transferred` (the server contract has no reopen method). The worker notices on the reply, resumes the AI so the caller is not left alone, reports no transfer to the caller, and records "Handoff divergence: the server recorded a completed transfer but the staff member was no longer in the call; the AI resumed." in the call-log summary. Treat a flagged summary as a transfer that did not hold. If a staff member whose earlier admission was replaced or withdrawn is re-admitted with a fresh grant while a room-removal call for their identity is still in flight, that removal can disconnect their new session. No unauthorised access or false transfer occurs; the staff member joins again. The same stale removal can also land after the re-admitted person's handoff has committed, after the AI has already left the room. That gap can persist and leave the caller alone until they hang up: rejoining needs a still-valid room token (capped at the grant's expiry) and a client that reconnects with it, whereas the demo staff page discards the room on disconnect and starts a new grant presentation, which cannot succeed once the handoff has committed. The room-service call is made through the agents' shared HTTP session (aiohttp default, 5 minutes per attempt; on LiveKit Cloud the client fails over for up to 3 attempts), and a request already sent can still be executed by the server after the client gives up. **A worker reconnect (P-363).** A full reconnect of the worker reports every participant as gone although they are still in the call. So a leave with no reason waits 0.5 s for the reconnect notice, nobody counts as gone while the worker's connection is not up, and once it is back the new list decides: missing is a leave, the same connection is nothing, a new one is a leave and a join. **During a worker reconnect the guest hears nothing from the AI (staff in the room are still heard), at most 60 s: then the call ends** (`room.lost`, `provider_error`), also if the SDK never gives up. These 60 s are the worker's own limit, beside the limits of the state table; they are no table timer. The disconnect of a planned shutdown is no lost room. While the worker's own room connection is not up, the handoff does not know who is silent: the AI stays held, no round starts, nothing is sent, and a committed answer is judged once the connection is back. An unconfirmed round's retries stop, and a fresh full hold follows the reconnect. If the connection never returns, existing limits move the call on: during the admission the hold limit (`initial_hold_max`, 120 s from the escalation: the AI returns if the microphone revoke or the removal is answered or the person is no longer listed, else the call ends `floor_unverifiable` 2 s later); in a staff hold `staff_hold_hard` (at most 300 s); on a transferred call the maximum call duration (900 s, less for a campaign call). No false transfer or unauthorised access occurs. A refusal caused by an unrelated admission changing during validation counts against the per-call presentation cap; the staff member presents again. A stale validation can also use up the last allowed presentation on that call. The floor check of the call is as on main during a reconnect: a staff member absent from the cached list or cached as muted counts as silent, and an answered revoke or removal also shows a listed one silent.

**Limitation (worker memory):** Handoff state lives in worker memory only. After a hard worker crash or restart, a staff member who already holds a room token (short-lived, never beyond the grant) can still join the room and the new worker neither knows of the admission nor removes them; pending admissions are not reconciled. Only authorised staff can obtain a grant.

**Not covered:** telephony/SIP/PSTN, any queue, ticket or supervisor UI, routing among several
agents or staff, more than one call at a time, TLS on the endpoint, native ticket assignment
(server open point O1), proof that the human can *hear* the caller (the worker sees only the
human's published audio; the server trusts the runtime's attestation, open point O5), and any
automated browser or LiveKit test. A basic voice call is not proof of a handoff: the caller
talking to the AI, or a person merely present in the room, proves nothing. Only a committed
`handoff.complete` after the live-audio condition above sets `transferred`. Nothing in this slice
was run against LiveKit, a browser or a Frappe site.

## Recovery session (S1-5)

When the AI takes the call back after a staff segment, the supervisor starts a new model session
seeded from the call so far. The seed is one fenced `user` item (never a system, developer or
assistant item) made of: the preamble, the Wren chat block when one is set (empty until S1-3 sets
it), and a `CALL_SO_FAR` block with the escalation goal, the escalation reason, the booking line
(see below), the last eight turns and the staff segment length. The preamble (S1-4c F2) says that an
offer not confirmed is gone, that bookings already made still stand and are looked up with
`get_my_appointments` (verified callers), and that availability is checked again before anything is
proposed. The booking line is one of four fixed texts: none; the escalation's proposal, not confirmed
(only when it was never sent); "made earlier in this call" when an action committed in an earlier
session; "may already have been made" when an action was sent and its outcome is not settled, or
when a session's store or close cannot be read. The store records a committed action for the session
even after its proposal is discarded, so a committed booking is never described as not made. The block is
sanitised and redacted, and capped at 8 KB. Verification is read from the server
(`session.verification_state`) before the seed is built; anything but `verified` clears the
runtime's local verification. The caller hears a fixed line before the hold (`ai.say:transition`)
and a recovery line on the way back (`ai.say:recovery`). No pre-rendered line audio exists yet. The
recovery line is a requested reply (`generate_reply`). The line before the hold, and the one for no
available staff (`ai.say:no_recipients`), are asked for while the `escalate` tool call is still open,
so with a realtime model they travel in the tool result and the model's own reply to it is the line
(`say_lines.LineSpeaker.in_tool`); the hold starts when that reply has played, or at
`transition_line_max_ms` (6 s). The only log line for the seed is
`recovery.seeded`, with the origin, the reason, the turn count, presence flags for the goal,
booking and staff marker, the verification status and the seed length in bytes. No turn, goal,
summary or seed text is logged.

Since S1-4c F2 the caller's RPC requests (state, code, choice) are answered by one registration for
the whole call: each request looks up, once, the Receptionist of the AI session the supervisor has
adopted (`caller_channel.CallerRoute`). Between sessions (staff on the call, a hold, a recovery
starting, the end) the answer is "nothing pending" and no server call is made. No unconfirmed offer is
carried over: the seed says that availability must be checked again before a booking is proposed.
Bookings already made stand, and the seed says they are looked up with `get_my_appointments`. A
booking action that was sent and committed, or whose outcome was not settled at the close, gets a
booking line that says so and asks for a look-up first. That is read after the earlier sessions have
closed; a store that cannot be read, or a close that raised or was cancelled, is treated the same way.

## Call wiring (S1-4b)

The entrypoint (`receptionist_session`) binds the room to a claimed reservation first (`call_binder.bind`), then connects, then starts the first model session. The supervisor's effects are handled in `call_wiring.build_effects`:

| Effect head | Handler |
|---|---|
| `ai.hold`, `ai.release_hold` | the conversation hold (a release of T31 or T61 then raises `recovery.ready`, or closes the held session and raises `recovery.failed` when the release fails, so that two AI sessions are never in the room); the silence keep-alive runs on the realtime session while held (`Agent.realtime_llm_session.push_audio`): one 50 ms frame every 20 s, which is one full chunk of the Google plugin, so every push reaches the Live API; the cost is 0.15 s of input audio per minute of hold. It is stopped on release, on session close and at shutdown |
| `ai.say*` | the recovery line speaker (S1-5) |
| `ai.interrupt_if_live` | interrupt the current model session |
| `ledger.settle` | flush the metadata, emit one usage line, settle the reservation once |
| `frappe.session_keepalive` | replay `call.requested` (same seq and data) |
| `frappe.end_session`, `frappe.end_session_if_started` | flush the lifecycle events, then close the runtime |
| `frappe.handoff_validate`, `lk.mint_staff_token`, `lk.mint_staff_rejoin_token` | no-op: `HandoffRuntime.present` validates and mints around `admit_staff` |
| `frappe.call_live_set` | after a committed warm transfer, once the room metadata of its epoch is written (2 s at most; otherwise nothing is sent and the call goes on), `calls.set_call_live` with key `live-<call_key>-<n>-on`, retried with the same key until an answer settles it. Runs as a tracked task and never blocks the queue |
| `frappe.call_live_clear` | finalization only. First marks every escalation as closing, so no activation request starts or continues; then sends `live-<call_key>-<n>-off` for each activation that was sent (answered or not) and is not yet cleared. Raises only while an answer is unsettled, so the finalizer retries the same key |
| `frappe.reset_after_recovery:<reason>` | a recovery or return to the AI (`no_recipients`, `unanswered`, `staff_left`, `hold_limit`, `returned_to_ai`) for the current escalation. Closes it for activation (no further `-on`), then sends `handoff.reset_after_recovery` with key `reset-<call_key>-<n>` in a tracked task. A second reset for the same escalation is audited `reset.duplicate`. While the call is live it is retried until confirmed. The finalizer settles it immediately before `end_session`, after the other final writes, with the whole remaining finalize window; it is lost only if Frappe stays unreachable for the whole window. A callback is promised only when the caller was verified and this reset commits with the handoff `requested` within 3 s |
| `frappe.mark_unanswered` | T31 and T47: `call_notify.mark_unanswered` with reason `unanswered` and key `unanswered-<call_key>-<n>`, in a tracked task |
| `frappe.mark_unanswered_if_pending` | the ended call: run by the finalizer before `end_session`. Skipped when a person joined the escalation, it is marked, or it was already reset (no mark of its own; the reset's subject stays); when an earlier mark is still in flight it sends nothing and the settle before `end_session` waits for that mark; reuses the key and payload of an earlier mark; raises while unconfirmed so the finalizer retries it |
| `frappe.renotify` | T30: `call_notify.renotify` with key `renotify-<call_key>-<n>` and the epoch of the row, sent after the metadata of that epoch is written (or after the 2 s bound). A `not_live` answer is audited `renotify.skipped` and never retried |

The escalation map (`EscalationMap`, one per call) holds each committed warm transfer's ticket and the server's escalation number `n`. Only the trusted `ticket.escalate` result fills it, never the model's text and never the worker's own count. A committed transfer with no valid `n` forgets the latest entry, so an earlier escalation is never activated again.

Not registered yet, so the adapter audits `effect.unhandled`: the `cap.*` route (S1-6).

A warm transfer is refused before any Frappe call while the machine would not accept one (`escalation_allowed` is false, for example while a transfer is pending or a person is on the call). The model then gets `escalation_unavailable` (P-155).

Stated limitations of this wiring (L-n):

- **L-1** (closed) Settlement prices the measured aggregate (`MeasuredUsage.from_fields`); an aggregate with a missing or unavailable count settles on the full reservation (fail closed).
- **L-2** (closed by S1-3a) `admission_kind` is the admission JWT's recorded `kind`, and the call limit is the lowest of its `max_call_s`, its reserved minutes and the global cap.
- **L-3** `ticket.escalate` does not return `live_recipients` on this base; an unknown count is recorded as 1, matching the machine's guard.
- **L-4** (closed for the failure itself by S1-4c F1: row C15 ends the call through the state machine with `provider_error`, and the backstop shuts the job down only when that does not happen within 20 s). Recovering the caller after a provider error is not done: Council question L-4 (b), with the hold case "a provider error while the caller is on hold and staff are about to join" added to it.
- **L-65** (S1-4c F1) No goodbye line after a budget stop (`spend.stop`, end reason `max_duration`) and none after a voice provider error (`session.lost`, `provider_error`). A goodbye would ask the model for another turn after the budget said stop, or needs recorded audio that does not exist for a provider error. The caller hears the end of the call only through the client's "Call ended" text.
- **L-66** (S1-4c F1) The C14 goodbye (`ai.say_if_floor:max_duration`) is never spoken. The floor is already `none` when that effect runs, so LineSpeaker skips it; `ai.session_close` then closes the session. No line is heard on this row, and the contract says so (call-state.md, C14). The spend stop does not send it either (L-61).
- **L-67** (S1-4c F1) The AI close windows are reasoned from the pinned livekit-agents 1.8.12 source: `AI_SILENCE_AFTER_MS` (3 s) covers the 2.0 s transcript wait of `session_close_transcript_timeout`, and `AI_CLOSE_LIMIT_MS` (8 s in total) adds the drain (`INTERRUPTION_TIMEOUT`, 5.0 s) and the realtime model close. They are not measured against the live provider: no live call ran for this change. A close still open at 3 s is silenced (input and output off) and the call goes on; a close still open at 8 s counts as missing and its usage is charged at the guard's worst case (one reserve), once; the real usage is added only if the close finishes. A close that ends between 3 s and 8 s is measured normally. A close that raises (the SDK close, or reading the session's usage) is not a finished close: the session is silenced, its usage is missing for good and is charged once. If it cannot be silenced, no second AI session ever starts in that call: a recovery then fails at once (T64, then T65: the call ends `recovery_failed`, and the caller hears no line).
- **L-71** (S1-4c F1) A recovery session starts only while the call is live, in a recovery state and not stopping, but a stop or an end can arrive while the SDK start is running. That session is silenced (input and output off) and closed before it is adopted. If its close finishes before the call settles, its usage is measured like any other; if the call settles first, or the close raises or does not finish in time, the usage is missing (the full reservation settles and the guard charges it once). What is left: the SDK may hear the caller for the short time of its own start. A start that is cancelled by the job's shutdown, or raises, is handled as L-73 says. Between the SDK start's return and the accepted `recovery.ready` (row T62) the session is pending with its audio still on, so the model can hear the caller or answer for as long as another step holds the supervisor's lock; also a ready that arrives while a silence check is open (row T63) is heard until that step closes it. main behaves the same.
- **L-73** (S1-4c F1) A model session start that raises after the SDK began (the first start and every recovery start, also a start cancelled by the job's shutdown) is not "no session": its usage is missing for good, so the full reservation settles and the guard charges it once, also when the failure was harmless. livekit-agents 1.8.12 closes nothing in that case (`aclose()` returns at once on a session that did not finish starting), so the worker switches the session's input and output off and closes the RoomIO, our published track and the activity itself, within 3 s (`START_CLEANUP_LIMIT_S`). This reads private SDK names, in `model_session.close_failed_start` and `model_session.held_ai_silent` (the floor check of a held AI) only; a test fails when they change. Our track is closed and unpublished if its publish had finished; a track whose publish was still in flight when the start raised can stay in the room, silent, until the job ends. A retry starts only if the failed attempt is silenced or gone; otherwise no second AI session starts in that call. A first start that raises ends the call: T03 while connecting, row C15 (`provider_error`) once the caller is connected, and no caller channel or handoff endpoint is registered for it. A first start that does not come back within `FIRST_START_LIMIT_S` (20 s, P-426) is given up the same way: reported missing and silenced at once, then cancelled; a start that returns later is closed and never adopted. The cost of the rule: one failed start, charged at the worst case, can end a call that would have gone on only if the call had already used about 1.25 to 1.39 of its 1.54 dollars (default settings). A cleanup still running at the limit goes on by itself: the attempt is silent, but its room listeners or model connection may stay open until the job ends.
- **L-83** (the connecting line) "I am connecting you" (T10) and the no-staff line (T11) are the model's own reply to the `escalate` tool result, because a reply requested inside the open tool call is never heard: Gemini answers nothing until it has the result, and the SDK holds the result until that reply ends or fails after 5 s. This is reasoned from the pinned livekit-agents and livekit-plugins-google 1.8.12 source and tested with the SDK's real session and a stand-in model. Only a live call can show that Gemini says just that sentence, that it ends within `transition_line_max_ms` (6 s; the hold cuts it there), and what a caller who talks over it hears. Only the first reply that starts after the SDK has handed the result to the plugin counts as the line; a reply that started earlier does not. One short gap stays: the plugin queues the result for Gemini, so a reply to something the caller said earlier that arrives in that gap, or while the result is on its way, is taken as the line, and the hold can start without the sentence. The hold starts at once only when the line has played in full; with no such reply, a reply without words or an interrupted one it starts at 6 s, so a wordless hold is still possible then. If the caller speaks before the result is handed over, Gemini may put the line into the reply it already began: the line is then heard, but the hold still waits for the 6 s. The realtime API cannot make the line uninterruptible. With no available staff the tool waits up to 3 s for the callback record before it returns, so that the right line is chosen; that adds to the silence before the line. Two more cases are left: when the caller talks over the words before the tool call and Gemini cancels that call, the plugin only forgets that the call was open and still sends Gemini the result, with the id of the cancelled call; what Gemini does with it is not known, so the next reply can be taken as the line although it does not say the sentence; and with `AGENT_VOICE_TOOL_BEHAVIOR=non-blocking` (not the default) Gemini may speak on its own while the tool runs. The hold also waits for Gemini to end its turn, which can come after the last word. No recorded lines exist yet: with them, audio that is empty or breaks off after it started would count as played, to be settled when they are made.
- **L-72** (S1-4c F1) While staff have the call (`transferred`, `staff_hold`), no stop of the spend guard that comes from an AI session ends it (`spend-ceiling`, `max-turns`, `usage-missing`, `context-breach`): every AI session not yet closed is interrupted with input and output off, the usage is still counted, and the `call spend stop` line is written once at that moment. The stop is remembered: when the call would go back to an AI (staff leave, Return to AI, the hold limit), no session starts and the call ends once through `spend.stop` (`max_duration`). A call that ends during the staff part keeps its own end reason. The duration limits (the guard's `max-duration` and row C14) still end a staff call. So the cost can stay above the ceiling until the staff part ends, and a reader of the log (the campaign harness) sees the stop line while the call is still running.
- **L-75** (S1-4c F2) No unconfirmed offer is carried over from the earlier AI session: no proposal, confirmation token,
  code entry or verification challenge. Bookings already made stand; the recovered AI looks them up
  (`get_my_appointments`) and checks availability again before it proposes anything. The seed says so.
- **L-76** (S1-4c F2) After a recovery the caller's screen can show their "yes" as accepted (the server recorded it) when
  the answer arrives only after the close. The new AI is not told, holds no such proposal, and the caller may expect a
  booking it does not know about until the AI looks it up. A second identical "yes" that was waiting on the answer lock
  gets "confirmed" from the old session's store: no server call and no second effect.
- **L-77** (S1-4c F2) No server rule refuses a second overlapping booking of the same customer (read from the contract
  fake and the API; families book two). A recovered AI that proposes again without looking up an unsettled action can
  book twice. A server-side refusal would be a new business rule, not in F2. The tests prove the words of the seed,
  not that the AI looks a booking up.
- **L-78** (S1-4c F2, round 1) A "verified" from a code entered in the earlier session, answered after that session has
  closed but before the recovered session is adopted, is told to no session: it reaches the call (the server holds the
  verification) but not the new AI, which then reads verification from its own tools. The recovery seed's verification
  sentence was read before that. The new AI must call `check_verification`. If the code is accepted while the
  recovery's own "not verified" answer from the server is still on its way, that answer clears the new verification
  and the guest may have to verify a second time.
- **L-80** (S1-4c F2) A code typed for one AI session and sent after the next session has started its own challenge is
  checked against that new challenge. It costs at most one attempt and gives no way in. A real fix needs a challenge
  reference in the state answer and in the website's request.
- **L-81** (S1-4c F2; older than it) After a double failure two AI sessions can be audible for a short time: the
  recovery timeout's retry is adopted, then the timed-out first start returns and switching its audio off raises. It
  stays on until its own close ends. It is never adopted, and no further session starts while it is in that state.
- **L-60** (S1-4c PR B, handoff ON, website calls included): while Frappe is unreachable at the T31 recovery, the reset is not committed. A staff member who already holds a grant issued before T31 is still valid on the server, but the worker refuses the join: `HandoffRuntime.present` validates the token, then `supervisor.admit_staff` refuses it because the call's admissions are closed (`CallSupervisor.admitting()` is false from T31). The staff page then gets `403 {"result":"refused"}` from `HandoffEndpoint` (`agent/src/receptionist/handoff_endpoint.py`, `_refuse`, every refusal). If Frappe is down for the validation as well, the same refusal comes from the failed validation. No room token is minted, and the caller's recovery to the AI goes on. The reset keeps the key `reset-<call_key>-<n>` and commits when Frappe returns. While the call is live the reset is retried until it commits. At the end the finalizer settles it immediately before `end_session`, after the other final writes, with the whole remaining finalize window. The reset is lost only if Frappe stays unreachable for the whole window (audited `reset.unconfirmed`), or if the job is killed without finalization while it is still in flight. Since S1-4c F1 a spend-guard stop and a mid-call voice provider error end the call through the state machine, whose finalization settles the in-flight reset before `end_session` (P-306 closed for these two paths, tests in `tests/test_s14c_f1_endings.py`); the backstop shuts the job down only when the state machine did not end the call within 10 s, and then the finalization has not started, so a reset still in flight at that moment is lost. A request already in flight when the 10-minute window ends cannot be recalled, so the staff callback record can also be lost when Frappe answers only at the very end of the window; the caller got no promise in that case. If only the worker cannot reach Frappe, staff can also be given a new grant in this window; the worker refuses that join in the same way. Until the reset commits, the grant stays valid on the server until its own expiry (5 minutes), and the worker gives no room token for it. Tests: `tests/test_s14c_pr_b_fake_round1.py` (window cases) and the reset tests in `tests/test_s14c_pr_b_round1.py`.
- **L-84** (R2a) Every lost connection starts the reconnect grace, also one after which nobody can return (`PARTICIPANT_REMOVED`, `ROOM_DELETED`). The call still waits one grace (guest 20 s, staff 15 s) before it goes on or ends, so up to one grace of extra session time. That is the price of never ignoring a loss. Staff who drop during `staff_admitting` get no grace: T45 releases the admission at once.
- **L-85** (R2b) A LiveKit request the worker cuts off at its time limit can still be applied by the server later, also after a newer request: a late microphone grant during a hold, an older room metadata over a newer one, a late removal of a participant. LiveKit offers no condition on these requests. What limits it: the silence check before a floor changes hands (a track that appears after the check is not seen); the next epoch, which writes the metadata again; and the old revoke time of a removal, which leaves a newer room token valid but still disconnects a person who has rejoined. A late grant during a hold is to be tried on a live call. On a LiveKit Cloud host the SDK can also replay a fast error inside one try (it decides its own attempts from the session's 300 s timeout); a stalled request is one attempt.
- **L-86** (R2b) Cases where a caller still waits, or the call still ends. (1) A commit that arrives after the staff member has left now returns the guest to the AI (row T34). One case stays: a staff connection is replaced, the new one's grant, revoke and removal all go unanswered, and the fault lasts some seconds longer than the late commit. Then the silence check of the row is not answered and the call ends (`floor_unverifiable`), where before the guest waited for the hold limit and returned to the AI. (2) A person whose admission ended is never shown to be silent (no removal or revoke is answered and they have not left, muted or not): the AI stays held. At the hold limit the call revokes their microphone; if that is not answered either, the call ends (`floor_unverifiable` or `recovery_failed`). (3) The pause before a next recovery try is 2 s. A LiveKit fault that lasts longer than the pauses of its path (one after staff leave, two after an unanswered hold) still ends the call as `recovery_failed`. (4) A person who must not be in the room (refused, or never shown to be silent) is asked to be removed every second until that is answered, they leave, they are admitted again or the call ends (P-364). While the removals keep failing they can still be heard beside the AI: a refused person reached by a late grant after rejoining (L-85), or staff whose revoke and removal go unanswered and who publish their microphone only after the silence check has passed (P-372, on main too; no fix without a new state-table row or ending calls that go on today). (5) After the worker reconnects, the old microphone state stands for at most 2 s; a staff track subscribed later than that leaves the AI on until it is.
- **L-87** (R2b) Around a worker reconnect or a lost room. (1) A silence check can end the call (`floor_unverifiable`) after a full reconnect in exactly this case: the person was last seen with a microphone, live or muted, **neither the revoke nor the removal is answered**, and the worker stays away longer than the check (2 s). Before this change the empty list counted as silent and the call went on, possibly with two voices. It also covers somebody who was reported gone without a reason, or whose microphone was taken down, less than 0.5 s before the loss: that cannot be told from the reconnect. Any answered revoke or removal returns to the AI, as does a leave with a reason before the loss, and a return without a microphone within the check. A person who is back within the check and still live ends the call too, as in a healthy room; so does one whose microphone is published again and not yet subscribed, which the check does not count as silent, also when the worker's connection drops a second time before the subscription (before, the AI started beside live staff). One case needs no reconnect: in a healthy room, with neither the revoke nor the removal answered, a staff leave without a reason in the last 0.5 s of the check ends the call, where before the AI returned. (2) A call ended by a lost room writes its records, the unanswered mark and the live-flag clear included, in the finalization or else in the shutdown; neither waits for the room's deletion. (3) A real leave reported with no reason, and a microphone taken down, are acted on 0.5 s later (the silence check reads the microphone at once).
- **L-88** (R2b) A planned restart that outlasts the drain cuts off a guest and a staff member who are talking; before, they stayed connected without time limit, buttons or record. **Restart when no call is live.** The same deletion happens without a drain when the call's own code crashes in the middle of a call, and when LiveKit's server ends the job. In all three the records are written first, then the room is deleted. **The drain is waited for only while the worker has not given up on LiveKit:** a worker that has lost LiveKit for about 30 minutes (180 tries, `WORKER_MAX_RETRY`; before, about 130 s with 16) while a call runs gives up for good and starts draining by itself; the first stop signal after that counts as the second one and ends the process at once (exit 1) without the shutdown callback: no settlement, no records, no room deletion. If the stop comes first and LiveKit is lost later, the drain holds. With a wrong LiveKit address or key the worker now takes about 30 minutes, not 2, to end by itself; its log shows the failed tries from the start.
- **L-89** (R2b) What is lost when Frappe hangs or fails in the shutdown. The settlement comes first and needs no Frappe. The transcript, the call log end, the lifecycle events, the unanswered mark and the live-flag clear are each tried once, one after another (only the mark and the clear together). The lifecycle events, the mark, the clear and `end_session` have a limit of 6 s in the shutdown; the transcript and the call log end have none there, only the client's 5 s request timeout (P-382). A mark still on its way after the 6 s wait is not sent again (P-383). The shutdown fits the 120 s between the drain limit and the container stop only if the AI session closes in time: the SDK may take up to 60 s to close it before our shutdown callback starts (P-381). After the writes, `end_session` is sent and the room deleted. There is no second try (it was left out: more code than the ruling allowed, although every one of these writes is safe to repeat). What the one try does not get through is lost: the call log can stay `In Progress` (L-58), lifecycle events behind the first unconfirmed one go unrecorded, the ticket shows no missed call, and a live flag stands until the server clears it (`clear_stale_live`, every 5 minutes). `end_session` has no key and is tried once; the server's session expiry closes a lost one. An escalation reset still being retried when its window ends is lost as well. On a call that a drain or a crash cut off, the unanswered mark says "the call ended before anyone joined" (P-376).
- **L-90** (S1-4c G2) A held callback number is also masked in its other national or international form only for UK numbers (0… and +44…). For every other country, only the form the caller gave is masked: with +1 555 010 1234 held, 555 010 1234 stays readable. A UK number held in the 0044 form is masked only in that form. The transcript's general digit rules still apply.
- **L-94** (S1-4c G2) A repeat word ("double", "triple", "treble") is matched loosely over a run of two or more equal digits, so other digits can be masked too: "double five one two three four" is masked for a held 5551234, and "room two double zero" for 2000000. The opposite also happens: in "five double five one two three four" the first "five" stays readable.
- **L-95** (S1-4c G2) The parts of a held name are also masked as whole words (three letters or more, names of up to four words). A part that is also a common word is not masked as a part, so "Will" of "Will Smith" stays readable, while for "May Jones" every "may" is masked ("May" next to a digit is read as a date and kept).
- **L-96** (S1-4c G2) Only the model judges whether the caller said yes. The code guarantees that the caller spoke after the read-back was spoken, not what the words meant: after "No, that is wrong" a mistaken confirm call would save the wrong number. Those words must already be there when the confirm call comes; nothing is waited for. A read-back the caller interrupts counts as spoken. While the window is open, also when a number is already known, the texts the model writes lose, besides the held values, their phone-like digit runs: seven or more digits, with spaces, dots, hyphens, brackets or a leading plus. A run stays when it is a date written day first or year first, with hyphens, slashes or dots, when it is joined to a letter as in a booking reference, when a currency sign is directly before it, or when it is two or three groups of the same length (three or four digits, not starting with 0) one space apart, which is read as room numbers; a number that is really written like that therefore stays too. A number said in words stays. Any other run of seven or more digits is hidden, also a price or a code, and a range or a mixed list such as "rooms 1204-1206". A late part of earlier speech that arrives after its model turn has ended gets a new item id and counts as words. When the AI repeats the details without calling propose_callback_details again, words said after the earlier read-back still count. The name and number also stay in the running model session until the call ends (the speech model has heard them anyway).
