# LiveKit Stack Research (Fact-Only)

> Scope note (owner 2026-12-10): SIP inbound, outbound calling, SIP-based cold/warm transfer (WarmTransferTask), call hold and PSTN are out of current scope; not implemented. The browser staff handoff in `agent/` is separate and implemented. Section 5 is kept as fact-only research.

## 1. Stable Releases & Licenses
| Component | Stable Release (>=2 wks old) | Release Date | Latest / Note | License (SPDX) | Source |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `livekit/livekit` | `v1.13.11` | 2026-10-25 | Latest stable | `Apache-2.0` | [releases](https://github.com/livekit/livekit/releases) |
| `livekit/agents` (Python) | `livekit-agents@1.8.12` | 2026-11-13 | `1.9.0` released 2026-11-25 (<2 wks) | `Apache-2.0` | [releases](https://github.com/livekit/agents/releases) |
| `livekit-examples/agent-starter-python` | `v1.5.17` | 2026-06-05 | `main` active 2026-11-19 (`~=1.8`) | `MIT` | [repo](https://github.com/livekit-examples/agent-starter-python) |
| `livekit/sip` | `v1.25.0` | 2026-11-13 | `v1.26.0` released 2026-11-23 (<2 wks) | `Apache-2.0` | [tags](https://github.com/livekit/sip/tags) |

## 2. `agent-starter-python` Capabilities & Defaults
| Aspect | Starter Implementation | Default Provider / Config | Source |
| :--- | :--- | :--- | :--- |
| Pipeline | STT -> LLM -> TTS (`AgentSession`); realtime commented (`openai/gpt-live-1`) | `livekit.agents.inference` | [src/agent.py](https://github.com/livekit-examples/agent-starter-python/blob/main/src/agent.py) |
| LLM | `inference.LLM` | `google/gemma-4-31b-it` | [src/agent.py](https://github.com/livekit-examples/agent-starter-python/blob/main/src/agent.py) |
| STT | `inference.STT` + `STTContextOptions` (keyterms enabled) | `assemblyai/assemblyai-stt-3-7-realtime-agent` | [src/agent.py](https://github.com/livekit-examples/agent-starter-python/blob/main/src/agent.py) |
| TTS | `inference.TTS` (`expressive=True`) | `fishaudio/s2.1-pro` | [src/agent.py](https://github.com/livekit-examples/agent-starter-python/blob/main/src/agent.py) |
| VAD / Turn / Noise | `inference.TurnDetector()` (auto VAD), `preemptive_generation=True`, `ai_coustics` | `EnhancerModel.QUAIL_VF_S` | [src/agent.py](https://github.com/livekit-examples/agent-starter-python/blob/main/src/agent.py) |
| Function tools | `@function_tool` example (commented) | `Assistant` class | [src/agent.py](https://github.com/livekit-examples/agent-starter-python/blob/main/src/agent.py) |
| Tests / Evals | `pytest` + `AgentSession.run` + `.judge()` (commented); `scenarios.yaml` | `lk agent simulate text` on `main` merge | [test_agent.py](https://github.com/livekit-examples/agent-starter-python/blob/main/tests/test_agent.py) |
| Dockerfile / Deploy | Multi-stage `uv` Debian Bookworm Slim (`python3.14`), `download-files` | `lk agent deploy` (LiveKit Cloud) or Docker | [Dockerfile](https://github.com/livekit-examples/agent-starter-python/blob/main/Dockerfile) |

## 3. LLM via OpenRouter
| Feature | Support / Detail | Source |
| :--- | :--- | :--- |
| Plugin method | `openai.LLM.with_openrouter(...)` in `livekit-plugins-openai` | [llm.py](https://github.com/livekit/agents/blob/main/livekit-plugins/livekit-plugins-openai/livekit/plugins/openai/llm.py) |
| `base_url` & Auth | Defaults to `https://openrouter.ai/api/v1`; reads `OPENROUTER_API_KEY` | [openrouter docs](https://docs.livekit.io/agents/models/llm/openrouter/) |
| Routing options | `model` (default `"auto"`), `fallback_models`, `provider`, `site_url`, `app_name` | [llm.py](https://github.com/livekit/agents/blob/main/livekit-plugins/livekit-plugins-openai/livekit/plugins/openai/llm.py) |
| Tool calling | Supported via `parallel_tool_calls` and `tool_choice="auto"` | [llm.py](https://github.com/livekit/agents/blob/main/livekit-plugins/livekit-plugins-openai/livekit/plugins/openai/llm.py) |

## 4. STT / TTS Free Tiers & Open / Local Options
| Option | Type | Cost / Free Tier Facts | LiveKit Integration | Source |
| :--- | :--- | :--- | :--- | :--- |
| LiveKit Inference | STT / TTS | Build plan: $0/mo, $2.50 credits, 1,000 agent min/mo (hard cap) | Built-in `inference.STT` / `TTS` | [pricing](https://livekit.com/pricing) |
| Deepgram | STT / TTS | Paid; $200 initial developer credit | `livekit-plugins-deepgram` / Inference | [stt docs](https://docs.livekit.io/agents/models/stt/) |
| ElevenLabs | TTS | Paid; limited monthly free character quota (retired from Inference 2026-08-31) | `livekit-plugins-elevenlabs` (`ELEVEN_API_KEY`) | [tts docs](https://docs.livekit.io/agents/models/tts/) |
| Cartesia | STT / TTS | Paid; free tier details UNVERIFIED | `livekit-plugins-cartesia` / Inference | [tts docs](https://docs.livekit.io/agents/models/tts/) |
| Whisper / Kokoro / Piper | STT / TTS | $0 API cost (self-hosted compute only); no official plugins in `livekit-plugins/` | `openai.STT` / `openai.TTS` with `base_url` (e.g. `Kokoro-FastAPI`) or custom wrapper | [livekit-plugins](https://github.com/livekit/agents/tree/main/livekit-plugins) |

## 5. Telephony (LiveKit SIP) & Browser Demo
| Capability | Mechanism | Paid Dependency / Note | Source |
| :--- | :--- | :--- | :--- |
| Inbound / Outbound | `livekit/sip` + Inbound Trunks + Dispatch Rules; `CreateSIPParticipant` | Requires SIP trunk (Twilio `pstn.twilio.com`, Telnyx `sip.telnyx.com`) | [telephony docs](https://docs.livekit.io/telephony/) |
| Free phone number | LiveKit Cloud Build plan includes 1 free US local phone number | Paid PSTN trunk/minutes for production or non-US | [pricing](https://livekit.com/pricing) |
| Browser-only demo | `lk agent console` (local) or `lk agent dev` + React/Embed/Agent Console | $0 phone cost; WebRTC audio in browser | [agent-console](https://docs.livekit.io/testing/agent-console/) |
| Cold transfer | SIP `REFER` via `TransferSIPParticipant` (after call is active) | Requires SIP trunk supporting `REFER` | [transfers docs](https://docs.livekit.io/telephony/features/transfers/) |
| Warm transfer | `livekit.agents.beta.workflows.WarmTransferTask` (hold, consult room, `chat_ctx`, `connect_to_caller` / `decline_transfer`) | Requires `SIPOutboundConfig` or outbound trunk ID | [transfers docs](https://docs.livekit.io/telephony/features/transfers/) |

## 6. Self-Hosting LiveKit Server vs. LiveKit Cloud
| Deployment | Requirements / Limits | Source |
| :--- | :--- | :--- |
| Self-hosted Ports | `7880/TCP` (API/WS behind TLS proxy), `7881/TCP` (ICE/TCP), `50000-60000/UDP` (ICE/UDP or `7882/UDP` mux), `3478/UDP` (TURN/UDP), `5349/TCP` (optional TURN/TLS) | [self-hosting](https://docs.livekit.io/transport/self-hosting/deployment/) |
| Self-hosted Compute | SFU: CPU + network bound; Agent worker baseline: 4 CPU / 8 GB RAM (~10-25 concurrent jobs); Egress/Ingress: 4 CPU / 4 GB RAM per instance | [self-hosting](https://docs.livekit.io/transport/self-hosting/deployment/) |
| LiveKit Cloud (Build) | $0/mo: 1,000 agent session min/mo (5 concurrent), $2.50 Inference credits, 1 US number; hard cap (requests fail when exhausted). Paid: Ship $50/mo, Scale $500/mo | [quotas](https://docs.livekit.io/deploy/admin/quotas-and-limits/) |

## 7. Frappe / ERPNext / Frappe Telephony Integration
| Finding | Detail | Source |
| :--- | :--- | :--- |
| Maintained integration | None found in official LiveKit or Frappe orgs; GitHub shows only community discussions (`frappe/crm`, `frappe/raven`) and 0-star experimental repos | [github search](https://github.com/search?q=livekit+frappe) |
| Frappe Telephony | Community apps target Exotel/Twilio/Asterisk, not LiveKit; LiveKit integration requires custom `@function_tool` HTTP calls to Frappe REST / `@frappe.whitelist()` | [tools docs](https://docs.livekit.io/agents/logic/tools/) |

## 8. External HTTP Tools, Secrets & Testing
| Topic | Mechanism | Source |
| :--- | :--- | :--- |
| External HTTP tools | `@function_tool` async methods on `Agent`; use async HTTP client with explicit timeouts and env-var credentials | [tools docs](https://docs.livekit.io/agents/logic/tools/) |
| Secrets handling | Local: `.env.local` + `python-dotenv`; Cloud: `lk agent update-secrets --secrets-file ...` or `--secrets "KEY=value"` (triggers rolling restart) | [secrets docs](https://docs.livekit.io/deploy/agents/secrets/) |
| Testing & evals | Unit: `pytest` + `AgentSession.run` + `.judge(llm, intent=...)`; E2E: `scenarios.yaml` + `lk agent simulate text`; CLI: `lk agent debugger` | [testing docs](https://docs.livekit.io/testing/overview/) |
