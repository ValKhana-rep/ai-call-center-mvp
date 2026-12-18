// Synthetic caller models through OpenRouter: text-to-speech for the anchor lines and speech-to-text for the caller's
// ears. ONLY the exact model IDs below are allowed. Any other ID, a paid twin without `:free`, or a fallback is refused
// before a request is built. No automatic paid fallback exists. The owner-approved Gemini TTS fallback is a separate,
// explicit flag that defaults off and is refused here (it is not implemented in this harness build).
// No live call is made from this module unless a caller passes a real fetch; the tests always pass a mock.
import { readFileSync } from "node:fs";
import { isAbsolute } from "node:path";

export const OPENROUTER_BASE = "https://openrouter.ai/api/v1";
export const TTS_MODEL = "fish-audio/s3-pro:free";
export const STT_MODEL = "fish-audio/transcribe-2-pro:free";
// The caller's brain (the model that answers as the caller). It is served through the Kilo gateway, not the
// OpenRouter speech endpoints above. Exact ID only: no paid twin, no fallback.
export const BRAIN_MODEL = "nvidia/nemotron-3.5-super-vl:free";
export const TTS_ALLOW = Object.freeze([TTS_MODEL]);
export const STT_ALLOW = Object.freeze([STT_MODEL]);
export const BRAIN_ALLOW = Object.freeze([BRAIN_MODEL]);
export const GEMINI_TTS_FALLBACK_FLAG = "--allow-gemini-tts-fallback";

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

// Speech synthesis: POST /api/v1/audio/speech. Returns the raw audio bytes. A failure reports the HTTP status only.
export async function synthesizeSpeech({ text, model = TTS_MODEL, voice, responseFormat = "wav", apiKey, fetchFn = globalThis.fetch, opts = {} }) {
  assertNoGeminiFallback(opts);
  assertAllowedModel("tts", model);
  if (typeof text !== "string" || text.trim().length === 0) throw new Error("speech text is required");
  if (typeof apiKey !== "string" || apiKey.length === 0) throw new Error("an OpenRouter key is required");
  const body = { model, input: text, response_format: responseFormat };
  if (voice) body.voice = voice;
  const res = await fetchFn(`${OPENROUTER_BASE}/audio/speech`, {
    method: "POST",
    headers: { Authorization: `Bearer ${apiKey}`, "Content-Type": "application/json" },
    body: JSON.stringify(body),
    redirect: "error",
  });
  if (!res || !res.ok) throw new Error(`speech request failed: HTTP ${res ? res.status : "no response"}`);
  return Buffer.from(await res.arrayBuffer());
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
