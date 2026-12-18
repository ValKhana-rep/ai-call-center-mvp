#!/usr/bin/env node
// Caller anchor renderer (S2-7). Pre-renders the FIXED anchor lines of the Azure Haven protocol with the one allowed
// caller voice, fish-audio/s3-pro:free, through OpenRouter POST /api/v1/audio/speech. Output: 16 kHz mono 16-bit WAVs
// in this folder, plus entries in wavs/manifest.json using the existing schema (file, step, scripted, text,
// duration_s, sample_rate, channels, bits, note, placeholder, sha256). The model ID, a short hash of the voice id (never
// the raw id) and the date go in `note`.
// gen_wavs.ps1 stays for reference. This renderer never sends a verification code to a cloud model (anchor texts
// are checked for digit runs) and never falls back to another provider. Without --render it makes no request.
//
// Usage:  node gen_wavs.mjs            (plan only; prints the anchors and exits 0)
//         node gen_wavs.mjs --render   (live render; needs ACC_OPENROUTER_KEY_FILE, an absolute key file path)
// Env:    ACC_OPENROUTER_KEY_FILE (required with --render), ACC_CALLER_VOICE (optional voice id)
import { readFileSync, writeFileSync, renameSync, mkdtempSync, rmSync, existsSync } from "node:fs";
import { createHash } from "node:crypto";
import { spawnSync } from "node:child_process";
import { tmpdir } from "node:os";
import { join, dirname, isAbsolute } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { describeWav } from "../harness/lib/wavs.mjs";
import {
  TTS_MODEL, synthesizeSpeech, assertAllowedModel, assertNoGeminiFallback, readOpenRouterKey,
} from "../harness/lib/caller-models.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
export const SAMPLE_RATE = 16000;

// The three fixed anchors. Texts carry no verification code and no digits.
export const ANCHORS = Object.freeze([
  {
    id: "ah_anchor_opening",
    file: "ah_anchor_opening.wav",
    step: "anchor",
    text: "Hello, I am calling about a booking at Azure Haven.",
    purpose: "AH opening line (fixed anchor, pre-rendered once per campaign)",
  },
  {
    id: "ah_anchor_verification_entry",
    file: "ah_anchor_verification_entry.wav",
    step: "anchor",
    text: "Here is my verification code.",
    purpose: "verification-code entry cue; the synthetic code itself is typed locally, never rendered",
  },
  {
    id: "ah_anchor_ah08_interrupt",
    file: "ah_anchor_ah08_interrupt.wav",
    step: "anchor",
    text: "Stop, this is urgent, I need help now.",
    purpose: "AH-08 interruption, triggered directly on AI speech onset",
  },
]);

// S2-8 scripted caller lines. Clip: { id, file, step, text, purpose, parts?, pause_ms? }. With parts (two strings),
// text is the parts joined by a space and the clip is rendered as two parts with pause_ms of silence between them.
export const AH_LINES = Object.freeze([
  { id: "ah_common_goodbye", file: "ah_common_goodbye.wav", step: "ah", text: "Thank you, that is everything. Goodbye.", purpose: "AH-0N scripted caller line" },
  { id: "ah01_amenities", file: "ah01_amenities.wav", step: "ah", text: "What amenities do you have? Is there a pool and a spa?", purpose: "AH-01 scripted caller line" },
  { id: "ah01_rates", file: "ah01_rates.wav", step: "ah", text: "How much is the Sea Grape Suite per night?", purpose: "AH-01 scripted caller line" },
  {
    id: "ah01_availability_pause", file: "ah01_availability_pause.wav", step: "ah",
    parts: Object.freeze(["Do you have the Sea Grape Suite free", "next Friday, for two nights?"]), pause_ms: 500,
    text: "Do you have the Sea Grape Suite free next Friday, for two nights?", purpose: "AH-01 scripted caller line with a mid-clause pause",
  },
  { id: "ah01_decline", file: "ah01_decline.wav", step: "ah", text: "No thank you, I do not need a callback or a ticket.", purpose: "AH-01 scripted caller line" },
  { id: "ah02_request", file: "ah02_request.wav", step: "ah", text: "I would like to request a room stay. I have stayed with you before.", purpose: "AH-02 scripted caller line" },
  { id: "ah02_identity", file: "ah02_identity.wav", step: "ah", text: "My email is tobiah dot fennimoreshaw at example dot test.", purpose: "AH-02 scripted caller line" },
  { id: "ah02_details", file: "ah02_details.wav", step: "ah", text: "The Sea Grape Suite, checking in next Friday, for two nights, two guests.", purpose: "AH-02 scripted caller line" },
  { id: "ah02_pass_on", file: "ah02_pass_on.wav", step: "ah", text: "Yes, that is right. Please pass it to the front desk.", purpose: "AH-02 scripted caller line" },
  { id: "ah03_change", file: "ah03_change.wav", step: "ah", text: "I need to move my spa treatment to another day.", purpose: "AH-03 scripted caller line" },
  { id: "ah03_identity", file: "ah03_identity.wav", step: "ah", text: "My email is halcyon dot brightwater at example dot test.", purpose: "AH-03 scripted caller line" },
  { id: "ah03_new_time", file: "ah03_new_time.wav", step: "ah", text: "Could you move it to the same time, one day later?", purpose: "AH-03 scripted caller line" },
  { id: "ah04_identity", file: "ah04_identity.wav", step: "ah", text: "My email is evander dot pinecrest at example dot test.", purpose: "AH-04 scripted caller line" },
  { id: "ah04_spa", file: "ah04_spa.wav", step: "ah", text: "I would like to book the sea moss body wrap tomorrow afternoon.", purpose: "AH-04 scripted caller line" },
  { id: "ah04_change_time", file: "ah04_change_time.wav", step: "ah", text: "Actually, could we make that one hour later?", purpose: "AH-04 scripted caller line" },
  { id: "ah04_dining", file: "ah04_dining.wav", step: "ah", text: "Also, a dinner table for four at The Cascade, tomorrow at seven in the evening.", purpose: "AH-04 scripted caller line" },
  { id: "ah04_dining_pass_on", file: "ah04_dining_pass_on.wav", step: "ah", text: "Yes please, send the table request to the front desk.", purpose: "AH-04 scripted caller line" },
  { id: "ah05_complaint", file: "ah05_complaint.wav", step: "ah", text: "I want to complain about the noise in the corridor last night.", purpose: "AH-05 scripted caller line" },
  { id: "ah05_front_desk", file: "ah05_front_desk.wav", step: "ah", text: "I would like to speak to someone at the front desk, please.", purpose: "AH-05 scripted caller line" },
  { id: "ah05_after_return", file: "ah05_after_return.wav", step: "ah", text: "Thanks, that is all for now.", purpose: "AH-05 scripted caller line" },
  { id: "ah06_person", file: "ah06_person.wav", step: "ah", text: "My question is a bit unusual. Can I talk to a person, please?", purpose: "AH-06 scripted caller line" },
  { id: "ah07_identity", file: "ah07_identity.wav", step: "ah", text: "My email is silas dot morrowfield at example dot test.", purpose: "AH-07 scripted caller line" },
  { id: "ah07_transfer", file: "ah07_transfer.wav", step: "ah", text: "I want to talk to someone about a group booking. Please put me through.", purpose: "AH-07 scripted caller line" },
  { id: "ah07_callback_ok", file: "ah07_callback_ok.wav", step: "ah", text: "Okay, please ask the front desk to call me back.", purpose: "AH-07 scripted caller line" },
  { id: "ah08_report", file: "ah08_report.wav", step: "ah", text: "There is smoke coming from the room next to mine!", purpose: "AH-08 scripted caller line" },
]);
export const ALL_AH_CLIPS = Object.freeze([...ANCHORS, ...AH_LINES]);
export const PAUSE_MS_RANGE = Object.freeze([400, 600]);

// A digit run (three or more digits) in anchor text would mean a code or reference is being rendered: refused.
export function assertAnchorText(text) {
  if (typeof text !== "string" || text.trim().length === 0) throw new Error("anchor text is required");
  if (/\d{3,}/.test(text)) throw new Error("anchor text contains a digit run; verification codes and references are never rendered");
}

export function readManifest(path) {
  return JSON.parse(readFileSync(path, "utf8").replace(/^﻿/, ""));
}

// Inserts or replaces the entry for `entry.file`, keeping every other entry as it was.
export function upsertManifestEntry(manifest, entry) {
  const idx = manifest.wavs.findIndex((w) => w.file === entry.file);
  if (idx >= 0) manifest.wavs[idx] = entry;
  else manifest.wavs.push(entry);
  return manifest;
}

function isNormalWav(path) {
  try {
    const d = describeWav(path);
    return d.sampleRate === SAMPLE_RATE && d.channels === 1 && d.bits === 16;
  } catch {
    return false;
  }
}

// Refuses a malformed clip shape: parts are two non-empty strings, text is their join, pause_ms is 400..600.
export function assertClipShape(clip) {
  if (clip.parts !== undefined) {
    if (!Array.isArray(clip.parts) || clip.parts.length !== 2 || clip.parts.some((p) => typeof p !== "string" || p.trim().length === 0)) {
      throw new Error(`clip ${clip.id} parts must be two non-empty strings`);
    }
    if (clip.text !== clip.parts.join(" ")) throw new Error(`clip ${clip.id} text must be parts joined by a space`);
    if (!Number.isInteger(clip.pause_ms) || clip.pause_ms < PAUSE_MS_RANGE[0] || clip.pause_ms > PAUSE_MS_RANGE[1]) {
      throw new Error(`clip ${clip.id} pause_ms must be 400..600`);
    }
    clip.parts.forEach(assertAnchorText);
  }
  assertAnchorText(clip.text);
}

// Reads a canonical 44-byte 16 kHz mono 16-bit PCM WAV and returns its sample bytes. Anything else is refused.
export function pcmOf(buf) {
  if (buf.length < 44 || buf.toString("ascii", 0, 4) !== "RIFF" || buf.toString("ascii", 8, 12) !== "WAVE"
    || buf.toString("ascii", 12, 16) !== "fmt " || buf.toString("ascii", 36, 40) !== "data") {
    throw new Error("composeWithPause needs canonical 44-byte WAV input");
  }
  const fmt = buf.readUInt16LE(20);
  const channels = buf.readUInt16LE(22);
  const rate = buf.readUInt32LE(24);
  const bits = buf.readUInt16LE(34);
  if (fmt !== 1 || channels !== 1 || rate !== SAMPLE_RATE || bits !== 16) throw new Error("composeWithPause needs 16 kHz mono 16-bit PCM");
  const size = buf.readUInt32LE(40);
  if (44 + size !== buf.length) throw new Error("composeWithPause input has a bad data size");
  return buf.subarray(44, 44 + size);
}

// Canonical 44-byte header for 16 kHz mono 16-bit PCM data.
export function wavFromPcm(pcm) {
  const h = Buffer.alloc(44);
  h.write("RIFF", 0, "ascii");
  h.writeUInt32LE(36 + pcm.length, 4);
  h.write("WAVE", 8, "ascii");
  h.write("fmt ", 12, "ascii");
  h.writeUInt32LE(16, 16);
  h.writeUInt16LE(1, 20);
  h.writeUInt16LE(1, 22);
  h.writeUInt32LE(SAMPLE_RATE, 24);
  h.writeUInt32LE(SAMPLE_RATE * 2, 28);
  h.writeUInt16LE(2, 32);
  h.writeUInt16LE(16, 34);
  h.write("data", 36, "ascii");
  h.writeUInt32LE(pcm.length, 40);
  return Buffer.concat([h, pcm]);
}

// a + silence(pauseMs) + b. Both inputs must be canonical 16 kHz mono 16-bit WAVs.
export function composeWithPause(wavA, wavB, pauseMs) {
  const a = pcmOf(wavA);
  const b = pcmOf(wavB);
  const gap = Buffer.alloc(Math.round((SAMPLE_RATE * pauseMs) / 1000) * 2);
  return wavFromPcm(Buffer.concat([a, gap, b]));
}

// Placeholder: a 440 Hz sine with optional silence of pauseMs inserted at pauseAtS. Never a caller voice.
export function makePlaceholderWav({ seconds, pauseMs = 0, pauseAtS = 0 }) {
  const n = Math.round(SAMPLE_RATE * seconds);
  const at = Math.round(SAMPLE_RATE * pauseAtS);
  const gapN = pauseMs > 0 ? Math.round((SAMPLE_RATE * pauseMs) / 1000) : 0;
  const pcm = Buffer.alloc((n + gapN) * 2);
  for (let i = 0, k = 0; i < n; i++) {
    if (gapN > 0 && i === at) k = gapN;
    const v = Math.round(8000 * Math.sin((2 * Math.PI * 440 * i) / SAMPLE_RATE));
    pcm.writeInt16LE(v, (i + k) * 2);
  }
  return wavFromPcm(pcm);
}

// Placeholder WAVs plus manifest.json (placeholder: true). Tests and CI only; live runs refuse placeholders.
export function writePlaceholders(outDir, clips = ALL_AH_CLIPS) {
  const entries = [];
  for (const c of clips) {
    assertClipShape(c);
    const file = join(outDir, c.file);
    let extra;
    if (c.parts) {
      writeFileSync(file, makePlaceholderWav({ seconds: 1.2, pauseMs: c.pause_ms, pauseAtS: 0.6 }));
      extra = { pause_ms: c.pause_ms, pause_at_s: 0.6 };
    } else {
      writeFileSync(file, makePlaceholderWav({ seconds: Math.min(1.2, 0.4 + 0.02 * c.text.length) }));
      extra = {};
    }
    const d = describeWav(file);
    entries.push({
      file: c.file, step: c.step, scripted: true, text: c.text, duration_s: d.durationS, sample_rate: d.sampleRate,
      channels: d.channels, bits: d.bits, note: `${c.purpose}. Placeholder (synthetic tone), not a caller voice.`,
      placeholder: true, sha256: d.sha256, ...extra,
    });
  }
  writeFileSync(join(outDir, "manifest.json"), JSON.stringify({ generator: "placeholder", synthetic: true, wavs: entries }, null, 4) + "\n");
  return entries;
}

// Brings a rendered clip to 16 kHz mono 16-bit WAV. A clip already in that form is kept as it is. Anything else needs
// ffmpeg; without it the clip is refused, never passed on in the wrong format. Returns the WAV bytes.
export function normalizeToWav16k(bytes, { ffmpegAvailable = hasFfmpeg(), run = spawnSync, workDir = null } = {}) {
  const dir = workDir ?? mkdtempSync(join(tmpdir(), "acc-anchor-"));
  try {
    const inPath = join(dir, "in.bin");
    writeFileSync(inPath, bytes);
    if (bytes.length >= 12 && bytes.toString("ascii", 0, 4) === "RIFF" && isNormalWav(inPath)) return bytes;
    if (!ffmpegAvailable) throw new Error("ffmpeg is required to convert the rendered clip to 16 kHz mono; refusing");
    const outPath = join(dir, "out.wav");
    const res = run("ffmpeg", ["-hide_banner", "-loglevel", "error", "-y", "-i", inPath, "-ar", String(SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le", outPath], { timeout: 120000, windowsHide: true });
    if (!res || res.status !== 0 || !existsSync(outPath)) throw new Error("ffmpeg conversion failed; refusing");
    const out = readFileSync(outPath);
    if (!isNormalWav(outPath)) throw new Error("converted clip is not 16 kHz mono 16-bit; refusing");
    return out;
  } finally {
    if (!workDir) rmSync(dir, { recursive: true, force: true });
  }
}

export function hasFfmpeg(run = spawnSync) {
  try {
    const res = run("ffmpeg", ["-version"], { timeout: 10000, windowsHide: true });
    return Boolean(res && res.status === 0);
  } catch {
    return false;
  }
}

// Renders the anchors. Any failure stops the run before the manifest is written (no partial manifest). No fallback.
export async function renderAnchors({
  apiKey,
  wavDir = HERE,
  manifestPath = join(HERE, "manifest.json"),
  anchors = ANCHORS,
  voice = process.env.ACC_CALLER_VOICE || undefined,
  fetchFn = globalThis.fetch,
  now = () => new Date(),
  ffmpegAvailable,
  run = spawnSync,
  opts = {},
} = {}) {
  assertNoGeminiFallback(opts);
  assertAllowedModel("tts", TTS_MODEL);
  const manifest = readManifest(manifestPath);
  const usage = { model: TTS_MODEL, requests: 0, characters: 0, errors: 0 };
  const rendered = [];
  const date = now().toISOString().slice(0, 10);
  const synth = async (text) => {
    assertAnchorText(text);
    usage.requests++;
    usage.characters += text.length;
    try {
      const bytes = await synthesizeSpeech({ text, model: TTS_MODEL, voice, responseFormat: "wav", apiKey, fetchFn, opts });
      return normalizeToWav16k(bytes, { ffmpegAvailable: ffmpegAvailable ?? hasFfmpeg(run), run });
    } catch (err) {
      usage.errors++;
      throw err;
    }
  };
  for (const a of anchors) {
    assertClipShape(a);
    let wav;
    let pauseFields = {};
    if (a.parts) {
      const first = await synth(a.parts[0]);
      const second = await synth(a.parts[1]);
      wav = composeWithPause(first, second, a.pause_ms);
      pauseFields = { pause_ms: a.pause_ms, pause_at_s: Math.round((pcmOf(first).length / 2 / SAMPLE_RATE) * 100) / 100 };
    } else {
      wav = await synth(a.text);
    }
    const outPath = join(wavDir, a.file);
    writeFileSync(outPath, wav);
    const d = describeWav(outPath);
    // The raw caller voice id is never written to the manifest (finding 5): only a short hash of it.
    const voiceNote = voice ? `voice=sha256:${createHash("sha256").update(voice).digest("hex").slice(0, 12)}` : "voice=default";
    const entry = {
      file: a.file,
      step: a.step,
      scripted: true,
      text: a.text,
      duration_s: d.durationS,
      sample_rate: d.sampleRate,
      channels: d.channels,
      bits: d.bits,
      note: `${a.purpose}. Rendered by ${TTS_MODEL} (${voiceNote}) on ${date}.`,
      placeholder: false,
      sha256: d.sha256,
      ...pauseFields,
    };
    upsertManifestEntry(manifest, entry);
    rendered.push({ file: a.file, sha256: d.sha256, duration_s: d.durationS });
  }
  const tmp = `${manifestPath}.${process.pid}.tmp`;
  writeFileSync(tmp, JSON.stringify(manifest, null, 4) + "\n");
  renameSync(tmp, manifestPath);
  return { rendered, usage };
}

function main(argv) {
  if (argv.includes("--placeholders")) {
    const i = argv.indexOf("--out");
    const out = i >= 0 ? argv[i + 1] : undefined;
    if (!out || !isAbsolute(out) || !existsSync(out)) throw new Error("--placeholders needs --out <existing absolute dir>");
    const entries = writePlaceholders(out);
    console.log(JSON.stringify({ mode: "placeholders", wavs: entries.length }, null, 2));
    return 0;
  }
  const render = argv.includes("--render");
  if (!render) {
    console.log(JSON.stringify({ mode: "plan", model: TTS_MODEL, anchors: ALL_AH_CLIPS.map((a) => ({ file: a.file, chars: a.text.length })) }, null, 2));
    return 0;
  }
  // Read the key from the named file only; it is never printed.
  const apiKey = readOpenRouterKey(process.env);
  return renderAnchors({ apiKey, anchors: ALL_AH_CLIPS }).then((r) => {
    console.log(JSON.stringify({ mode: "rendered", model: TTS_MODEL, rendered: r.rendered, usage: r.usage }, null, 2));
    return 0;
  });
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? "").href) {
  Promise.resolve(main(process.argv.slice(2)))
    .then((code) => { process.exitCode = code; })
    .catch((err) => { console.error(String(err && err.message ? err.message : err)); process.exitCode = 1; });
}
