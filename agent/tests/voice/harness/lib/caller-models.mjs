// Synthetic caller models through OpenRouter: text-to-speech for the anchor lines and speech-to-text for the caller's
// ears. ONLY the exact model IDs below are allowed. Any other ID, a paid twin of a `:free` ID, or a fallback is refused
// before a request is built. No automatic paid fallback exists. The owner-approved Gemini TTS fallback is a separate,
// explicit flag that defaults off and is refused here (it is not implemented in this harness build).
// Speech is requested as pcm (default) or mp3 only, never wav, and every speech request sends provider.allow_fallbacks:false.
// No live call is made from this module unless a caller passes a real fetch; the tests always pass a mock.
import { readFileSync } from "node:fs";
import { isAbsolute } from "node:path";

export const OPENROUTER_BASE = "https://openrouter.ai/api/v1";
export const TTS_MODEL = "fish-audio/s3-pro:free";
export const OPENROUTER_KEY_URL = `${OPENROUTER_BASE}/key`; // read of the key's usage, for the zero-cost check
// Caller speech-to-text is a PAID model (owner decision 2026-12-18): exact ID only. Voice and brain stay :free.
export const STT_MODEL = "openai/whisper-large-v3-turbo";
// The caller's brain (the model that answers as the caller). It is served through the Kilo gateway, not the
// OpenRouter speech endpoints above. Exact ID only: no paid twin, no fallback.
export const BRAIN_MODEL = "nvidia/nemotron-3.5-super-vl:free";
export const TTS_ALLOW = Object.freeze([TTS_MODEL]);
export const STT_ALLOW = Object.freeze([STT_MODEL]);
export const BRAIN_ALLOW = Object.freeze([BRAIN_MODEL]);
export const GEMINI_TTS_FALLBACK_FLAG = "--allow-gemini-tts-fallback";
// Speech formats the caller voice supports. s3-pro supports mp3 and pcm only; wav is never requested.
export const SPEECH_FORMATS = Object.freeze(["pcm", "mp3"]);

export function assertAllowedModel(kind, model) {
  const list = kind === "tts" ? TTS_ALLOW : kind === "stt" ? STT_ALLOW : kind === "brain" ? BRAIN_ALLOW : null;
  if (!list) throw new Error("unknown caller model kind; refusing");
  if (!list.includes(model)) throw new Error(`model ${JSON.stringify(model)} is not on the ${kind} allow-list; refusing (no paid or other fallback)`);
  return model;
}

// The Gemini TTS fallback is owner-approved for a failed S3 Pro preflight only. It stays a refusal stub here.
export function assertNoGeminiFallback(opts = {}) {
  if (opts.allowGeminiTtsFallback === true) {
    throw new Error(`${GEMINI_TTS_FALLBACK_FLAG} is owner-approved but not implemented in this harness build; refusing`);
  }
}

export function assertSpeechFormat(format) {
  if (SPEECH_FORMATS.includes(format)) return format;
  throw new Error(`speech format ${JSON.stringify(format)} is not supported by the caller voice (pcm or mp3 only); refusing`);
}

// Reads the OpenRouter key from the file named by ACC_OPENROUTER_KEY_FILE (an absolute path). The key is never
// returned in an error and never logged. Returns the trimmed key.
export function readOpenRouterKey(env = process.env, { readFile = readFileSync } = {}) {
  const path = env.ACC_OPENROUTER_KEY_FILE;
  if (!path || !isAbsolute(path)) throw new Error("ACC_OPENROUTER_KEY_FILE must name an absolute key file");
  let key;
  try { key = String(readFile(path, "utf8")).trim(); } catch { throw new Error("ACC_OPENROUTER_KEY_FILE could not be read"); }
  if (!key) throw new Error("the OpenRouter key file is empty");
  return key;
}

// Reads a response header defensively: a mock or partial response may have no headers object.
function readHeader(res, name) {
  return res && res.headers && typeof res.headers.get === "function" ? (res.headers.get(name) || "") : "";
}

// Retry-After in whole seconds, as milliseconds. Null when the header is missing or not a non-negative integer.
function retryAfterMsOf(res) {
  const raw = String(readHeader(res, "retry-after")).trim();
  if (!/^\d+$/.test(raw)) return null;
  return Number(raw) * 1000;
}

// The zero-cost check. A null or undefined cost is left to the key-usage check (readKeyUsage) as the backstop.
export function assertFreeCost(model, cost) {
  if (cost === null || cost === undefined) return;
  if (typeof cost !== "number" || !Number.isFinite(cost)) throw new Error("ambiguous cost report; refusing");
  if (String(model).endsWith(":free") && cost > 0) throw new Error("a :free model reported a non-zero cost; refusing (P-16, no paid fallback)");
}

// Reads the key's usage figure (GET /api/v1/key, data.usage). Not throttled. Used to prove a render spent nothing.
export async function readKeyUsage({ apiKey, fetchFn = globalThis.fetch }) {
  if (typeof apiKey !== "string" || apiKey.length === 0) throw new Error("an OpenRouter key is required");
  const res = await fetchFn(OPENROUTER_KEY_URL, { method: "GET", headers: { Authorization: `Bearer ${apiKey}` }, redirect: "error" });
  if (!res || !res.ok) throw new Error(`key usage read failed: HTTP ${res ? res.status : "no response"}`);
  const json = await res.json();
  const usage = json && json.data ? json.data.usage : undefined;
  if (typeof usage !== "number" || !Number.isFinite(usage)) throw new Error("key usage read returned no usage figure; refusing");
  return usage;
}

// The PCM sample rate named in a content type (rate, sample_rate or samplerate; first match wins). Null when absent
// or outside 8000..192000.
export function pcmRateFromContentType(contentType) {
  if (typeof contentType !== "string") return null;
  for (const part of contentType.split(";").slice(1)) {
    const eq = part.indexOf("=");
    if (eq < 0) continue;
    const name = part.slice(0, eq).trim().toLowerCase();
    if (name !== "rate" && name !== "sample_rate" && name !== "samplerate") continue;
    const value = part.slice(eq + 1).trim();
    if (!/^\d+$/.test(value)) return null;
    const n = Number(value);
    return n >= 8000 && n <= 192000 ? n : null;
  }
  return null;
}

// Speech synthesis: POST /api/v1/audio/speech. Returns the audio bytes and the response content type. A failure reports
// the HTTP status only (plus Retry-After for a 429). No retry happens at this layer.
export async function synthesizeSpeechDetailed({ text, model = TTS_MODEL, voice, responseFormat = "pcm", apiKey, fetchFn = globalThis.fetch, opts = {} }) {
  assertNoGeminiFallback(opts);
  assertAllowedModel("tts", model);
  assertSpeechFormat(responseFormat);
  if (typeof text !== "string" || text.trim().length === 0) throw new Error("speech text is required");
  if (typeof apiKey !== "string" || apiKey.length === 0) throw new Error("an OpenRouter key is required");
  const body = { model, input: text, response_format: responseFormat, provider: { allow_fallbacks: false } };
  if (voice) body.voice = voice;
  const res = await fetchFn(`${OPENROUTER_BASE}/audio/speech`, {
    method: "POST",
    headers: { Authorization: `Bearer ${apiKey}`, "Content-Type": "application/json" },
    body: JSON.stringify(body),
    redirect: "error",
  });
  if (!res || !res.ok) {
    const err = new Error(`speech request failed: HTTP ${res ? res.status : "no response"}`);
    err.status = res && typeof res.status === "number" ? res.status : null;
    err.retryAfterMs = retryAfterMsOf(res);
    throw err;
  }
  const contentType = String(readHeader(res, "content-type"));
  if (contentType.toLowerCase().startsWith("application/json")) {
    const json = await res.json();
    if (json && json.usage && typeof json.usage.cost === "number") assertFreeCost(model, json.usage.cost);
    throw new Error("speech response was JSON, not audio; refusing");
  }
  const bytes = Buffer.from(await res.arrayBuffer());
  if (bytes.length === 0) throw new Error("speech response was empty; refusing");
  return { bytes, contentType };
}

// Same request as synthesizeSpeechDetailed; returns only the audio bytes. The default format is pcm.
export async function synthesizeSpeech(args) {
  return (await synthesizeSpeechDetailed({ responseFormat: "pcm", ...args })).bytes;
}

// Speech-to-text for the caller's ears: POST /api/v1/audio/transcriptions. `audioBase64` and `format` describe the
// input clip. Returns the transcript text. The request shape follows OpenRouter's documented input_audio form; the
// live preflight (P-03) is what confirms it.
export async function transcribeCallerAudio({ audioBase64, format = "wav", model = STT_MODEL, language = "en", apiKey, fetchFn = globalThis.fetch, opts = {} }) {
  assertNoGeminiFallback(opts);
  assertAllowedModel("stt", model);
  if (typeof audioBase64 !== "string" || audioBase64.length === 0) throw new Error("audio is required");
  if (typeof apiKey !== "string" || apiKey.length === 0) throw new Error("an OpenRouter key is required");
  const res = await fetchFn(`${OPENROUTER_BASE}/audio/transcriptions`, {
    method: "POST",
    headers: { Authorization: `Bearer ${apiKey}`, "Content-Type": "application/json" },
    body: JSON.stringify({ model, input_audio: { data: audioBase64, format }, language }),
    redirect: "error",
  });
  if (!res || !res.ok) throw new Error(`transcription request failed: HTTP ${res ? res.status : "no response"}`);
  const json = await res.json();
  if (!json || typeof json.text !== "string") throw new Error("transcription response carried no text");
  return json.text;
}
