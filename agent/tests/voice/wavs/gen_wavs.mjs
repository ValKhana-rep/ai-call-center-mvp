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
import { join, dirname } from "node:path";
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
  for (const a of anchors) {
    assertAnchorText(a.text);
    usage.requests++;
    usage.characters += a.text.length;
    let bytes;
    try {
      bytes = await synthesizeSpeech({ text: a.text, model: TTS_MODEL, voice, responseFormat: "wav", apiKey, fetchFn, opts });
    } catch (err) {
      usage.errors++;
      throw err;
    }
    const wav = normalizeToWav16k(bytes, { ffmpegAvailable: ffmpegAvailable ?? hasFfmpeg(run), run });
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
  const render = argv.includes("--render");
  if (!render) {
    console.log(JSON.stringify({ mode: "plan", model: TTS_MODEL, anchors: ANCHORS.map((a) => ({ file: a.file, chars: a.text.length })) }, null, 2));
    return 0;
  }
  // Read the key from the named file only; it is never printed.
  const apiKey = readOpenRouterKey(process.env);
  return renderAnchors({ apiKey }).then((r) => {
    console.log(JSON.stringify({ mode: "rendered", model: TTS_MODEL, rendered: r.rendered, usage: r.usage }, null, 2));
    return 0;
  });
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? "").href) {
  Promise.resolve(main(process.argv.slice(2)))
    .then((code) => { process.exitCode = code; })
    .catch((err) => { console.error(String(err && err.message ? err.message : err)); process.exitCode = 1; });
}
