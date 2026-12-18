#!/usr/bin/env node
// Caller anchor renderer (S2-7, S2-7b). Pre-renders the FIXED anchor lines of the Azure Haven protocol with the one
// allowed caller voice, fish-audio/s3-pro:free, through OpenRouter POST /api/v1/audio/speech.
// Output: 16 kHz mono 16-bit WAVs written ONLY to an absolute --out-dir outside the repository (the Hub evidence
// directory), with their own manifest.json (the existing schema plus model, voice (a hash, never the raw id),
// rendered_on, source_format and source_sample_rate). The committed wavs/manifest.json and the committed WAVs are
// never touched. Rendered clips are never committed (Fish Audio terms; R2 row 17).
// The format is pcm (default) or mp3, never wav. The PCM sample rate comes from the response content type or from
// --pcm-rate (they must agree); the clip is wrapped as WAV and resampled to 16 kHz mono 16-bit.
// Every request sends provider.allow_fallbacks:false. A cost above zero on a :free slug, or a rise in the key's usage
// figure across the render, fails the run before anything is written. The default rate is 15 requests a minute (at most
// 19), 429 retries are bounded (two), and an anchor whose clip already matches the evidence manifest is skipped (render
// once per campaign; --force re-renders). The Gemini TTS fallback is a refusal stub. No other model is ever used.
// gen_wavs.ps1 stays for reference. This renderer never sends a verification code to a cloud model (anchor texts
// are checked for digit runs) and never falls back to another provider. Without --render it makes no request.
//
// Usage:  node gen_wavs.mjs            (plan only; prints the anchors and exits 0)
//         node gen_wavs.mjs --render --out-dir <absolute evidence directory outside the repo> [--format pcm|mp3]
//                 [--pcm-rate <8000..192000>] [--rpm <1..19>] [--force]   (live render; needs a key file)
// Env:    ACC_OPENROUTER_KEY_FILE (required with --render, an absolute key file path), ACC_CALLER_VOICE (optional voice
//         id; recorded only as a hash)
import { readFileSync, writeFileSync, renameSync, mkdtempSync, rmSync, existsSync, mkdirSync, realpathSync } from "node:fs";
import { createHash } from "node:crypto";
import { spawnSync } from "node:child_process";
import { tmpdir } from "node:os";
import { join, dirname, resolve, relative, sep, isAbsolute } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { describeWavBytes } from "../harness/lib/wavs.mjs";
import {
  TTS_MODEL, SPEECH_FORMATS, synthesizeSpeechDetailed, assertAllowedModel, assertNoGeminiFallback, assertSpeechFormat,
  readKeyUsage, readOpenRouterKey, pcmRateFromContentType, GEMINI_TTS_FALLBACK_FLAG,
} from "../harness/lib/caller-models.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
export const SAMPLE_RATE = 16000;
// wavs -> voice -> tests -> agent -> repo
export const REPO_ROOT = resolve(HERE, "..", "..", "..", "..");
export const DEFAULT_RPM = 15;
export const MAX_RPM = 19;
export const BACKOFF_429_MS = Object.freeze([5000, 15000]);
export const MAX_RETRY_AFTER_MS = 60000;
export const EVIDENCE_MANIFEST = "manifest.json";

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

const sha256hex = (data) => createHash("sha256").update(data).digest("hex");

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
    const d = describeWavBytes(readFileSync(path), path);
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

// Wraps signed 16-bit little-endian PCM in a canonical 44-byte WAV header (PCM format 1, 16-bit). The input format is
// assumed, not confirmed (see the Q2 open question); the P-03 preflight confirms it.
export function pcmToWav(bytes, { sampleRate, channels = 1 } = {}) {
  if (!Buffer.isBuffer(bytes) || bytes.length === 0) throw new Error("PCM clip is empty; refusing");
  if (bytes.length % (2 * channels) !== 0) throw new Error("PCM clip length is not whole 16-bit frames; refusing");
  if (!Number.isInteger(sampleRate) || sampleRate < 8000 || sampleRate > 192000) throw new Error("PCM sample rate is invalid; refusing");
  const head = Buffer.alloc(44);
  head.write("RIFF", 0, "ascii");
  head.writeUInt32LE(36 + bytes.length, 4);
  head.write("WAVE", 8, "ascii");
  head.write("fmt ", 12, "ascii");
  head.writeUInt32LE(16, 16);
  head.writeUInt16LE(1, 20);
  head.writeUInt16LE(channels, 22);
  head.writeUInt32LE(sampleRate, 24);
  head.writeUInt32LE(sampleRate * channels * 2, 28);
  head.writeUInt16LE(channels * 2, 32);
  head.writeUInt16LE(16, 34);
  head.write("data", 36, "ascii");
  head.writeUInt32LE(bytes.length, 40);
  return Buffer.concat([head, bytes]);
}

function validPcmRate(rate) {
  return Number.isInteger(rate) && rate >= 8000 && rate <= 192000;
}

// The PCM rate: from the response content type, or from --pcm-rate (measured at preflight, P-03). Both must agree when
// both are present. With neither, the render is refused.
export function resolvePcmRate({ contentType, pcmRate }) {
  const header = pcmRateFromContentType(contentType);
  const given = pcmRate !== null && pcmRate !== undefined;
  if (given && !validPcmRate(pcmRate)) throw new Error("--pcm-rate must be an integer between 8000 and 192000");
  if (header !== null && given && header !== pcmRate) {
    throw new Error(`PCM sample rate from the response (${header}) differs from --pcm-rate (${pcmRate}); refusing`);
  }
  if (header === null && !given) {
    throw new Error("PCM sample rate is unknown; pass --pcm-rate with the rate measured at preflight (P-03); refusing");
  }
  return header ?? pcmRate;
}

// Converts one speech response to a 16 kHz mono 16-bit WAV. Returns the WAV bytes and the source sample rate (null for mp3).
export function toWav16k({ bytes, contentType, format, pcmRate, ffmpegAvailable, run }) {
  assertSpeechFormat(format);
  if (format === "pcm") {
    const rate = resolvePcmRate({ contentType, pcmRate });
    const wav = normalizeToWav16k(pcmToWav(bytes, { sampleRate: rate }), { ffmpegAvailable, run });
    return { wav, sourceSampleRate: rate };
  }
  const wav = normalizeToWav16k(bytes, { ffmpegAvailable, run });
  return { wav, sourceSampleRate: null };
}

// A stable short label for the caller voice. The raw id never reaches disk or the console.
export function voiceLabel(voice) {
  return voice ? "sha256:" + sha256hex(voice).slice(0, 12) : "default";
}

function inside(root, target) {
  let r = root;
  let t = target;
  if (process.platform === "win32") {
    r = r.toLowerCase();
    t = t.toLowerCase();
  }
  const rel = relative(r, t);
  if (rel === "") return true;
  return rel !== ".." && !rel.startsWith(".." + sep) && !isAbsolute(rel);
}

// The nearest ancestor of `p` that exists, so a path is checked by realpath before anything is created under it.
function nearestExisting(p) {
  let cur = p;
  while (!existsSync(cur)) {
    const parent = dirname(cur);
    if (parent === cur) break;
    cur = parent;
  }
  return cur;
}

// Refuses a relative path, and any path inside the repository (lexically, and by realpath so that symlinks and
// junctions are caught). Creates the directory and returns its realpath.
export function assertOutDir(outDir, { repoRoot = REPO_ROOT, realpath = realpathSync.native } = {}) {
  if (typeof outDir !== "string" || !isAbsolute(outDir)) throw new Error("--out-dir must be an absolute path (the Hub evidence directory)");
  const target = resolve(outDir);
  const roots = [resolve(repoRoot)];
  try {
    roots.push(realpath(repoRoot));
  } catch {
    // The lexical root alone is used.
  }
  const refuse = () => new Error("--out-dir is inside the repository; refusing (rendered caller clips are never committed)");
  if (roots.some((root) => inside(root, target))) throw refuse();
  if (roots.some((root) => inside(root, realpath(nearestExisting(target))))) throw refuse();
  mkdirSync(target, { recursive: true });
  const real = realpath(target);
  if (roots.some((root) => inside(root, real))) throw refuse();
  return real;
}

// Retry and throttle limits, injected for the tests.
const RETRY_WAIT = (err, retries) => Math.min(MAX_RETRY_AFTER_MS, Math.max(BACKOFF_429_MS[retries], err.retryAfterMs ?? 0));

// Renders the anchors into an evidence directory. Steps 1 to 5 make no network request. Nothing is written until every
// clip is rendered and the key usage has been checked (step 8). Any failure stops the run with nothing written.
export async function renderAnchors({
  apiKey,
  outDir,
  anchors = ANCHORS,
  voice,
  format = "pcm",
  pcmRate = null,
  rpm = DEFAULT_RPM,
  force = false,
  fetchFn = globalThis.fetch,
  now = () => new Date(),
  sleep = (ms) => new Promise((r) => setTimeout(r, ms)),
  clockMs = () => performance.now(),
  ffmpegAvailable,
  run = spawnSync,
  repoRoot = REPO_ROOT,
  opts = {},
} = {}) {
  // Step 1. Validate the arguments.
  assertNoGeminiFallback(opts);
  assertAllowedModel("tts", TTS_MODEL);
  assertSpeechFormat(format);
  if (!Number.isInteger(rpm) || rpm < 1 || rpm > MAX_RPM) throw new Error("rpm must be an integer from 1 to 19 (free-model limit is 20/min)");
  if (pcmRate !== null && pcmRate !== undefined && !validPcmRate(pcmRate)) throw new Error("--pcm-rate must be an integer between 8000 and 192000");

  // Step 2. The output directory: outside the repository, checked by realpath.
  const dir = assertOutDir(outDir, { repoRoot });

  // Step 3. Every anchor is checked before any request.
  for (const a of anchors) {
    assertAnchorText(a.text);
    if (typeof a.file !== "string" || /[\\/]/.test(a.file) || !a.file.endsWith(".wav")) throw new Error("anchor file name must be a plain .wav name; refusing");
  }

  // Step 4. Load or create the evidence manifest.
  const manifestPath = join(dir, EVIDENCE_MANIFEST);
  const label = voiceLabel(voice);
  let manifest;
  if (existsSync(manifestPath)) {
    manifest = readManifest(manifestPath);
    if (!Array.isArray(manifest.wavs)) throw new Error("the evidence manifest is malformed; refusing");
    if (manifest.voice !== label) {
      if (!force) throw new Error("the evidence manifest was rendered with a different caller voice; use a new --out-dir or --force");
      manifest.voice = label;
      manifest.model = TTS_MODEL;
    }
  } else {
    manifest = { generator: "agent/tests/voice/wavs/gen_wavs.mjs", model: TTS_MODEL, voice: label, synthetic: true, committed: false, wavs: [] };
  }

  // Step 5. Plan which anchors to render. A matching clip is skipped with no request.
  const skipped = [];
  const toRender = [];
  for (const a of anchors) {
    const entry = manifest.wavs.find((w) => w.file === a.file);
    const filePath = join(dir, a.file);
    const matches = !force && entry && entry.text === a.text && entry.model === TTS_MODEL && entry.voice === label
      && existsSync(filePath) && sha256hex(readFileSync(filePath)) === entry.sha256;
    if (matches) skipped.push({ file: a.file, sha256: entry.sha256 });
    else toRender.push(a);
  }
  const usage = { model: TTS_MODEL, requests: 0, characters: 0, errors: 0, retries_429: 0, cost_usd: 0 };
  if (toRender.length === 0) return { rendered: [], skipped, usage };

  // Step 6. Read the key usage first. A failed read stops the run before any speech request.
  const usageBefore = await readKeyUsage({ apiKey, fetchFn });

  // Step 7. Render each anchor into memory. Throttled; 429 retried at most twice; other errors are not retried.
  const minGap = Math.ceil(60000 / rpm);
  let lastStart = null;
  const throttle = async () => {
    if (lastStart !== null) {
      const wait = lastStart + minGap - clockMs();
      if (wait > 0) await sleep(wait);
    }
    lastStart = clockMs();
  };
  const date = now().toISOString().slice(0, 10);
  const rendered = [];
  for (const a of toRender) {
    let retries = 0;
    let got;
    for (;;) {
      await throttle();
      usage.requests++;
      usage.characters += a.text.length;
      try {
        got = await synthesizeSpeechDetailed({ text: a.text, model: TTS_MODEL, voice, responseFormat: format, apiKey, fetchFn, opts });
        break;
      } catch (err) {
        usage.errors++;
        if (err.status !== 429) throw err;
        if (retries >= BACKOFF_429_MS.length) {
          throw new Error("speech request failed: HTTP 429 after 2 retries; stopping (render once per campaign, retry later)");
        }
        await sleep(RETRY_WAIT(err, retries));
        retries++;
        usage.retries_429++;
      }
    }
    const { wav, sourceSampleRate } = toWav16k({ bytes: got.bytes, contentType: got.contentType, format, pcmRate, ffmpegAvailable, run });
    const d = describeWavBytes(wav, a.file);
    if (d.sampleRate !== SAMPLE_RATE || d.channels !== 1 || d.bits !== 16) throw new Error("converted clip is not 16 kHz mono 16-bit; refusing");
    rendered.push({ anchor: a, wav, d, sourceSampleRate });
  }

  // Step 8. Read the key usage again. A rise during the render, or a figure that went down, stops the run.
  const usageAfter = await readKeyUsage({ apiKey, fetchFn });
  const delta = usageAfter - usageBefore;
  usage.cost_usd = Number(delta.toFixed(6));
  if (delta > 1e-9) throw new Error("OpenRouter key usage rose during a :free render; refusing (P-16)");
  if (delta < 0) throw new Error("ambiguous key usage figure; refusing");

  // Step 9. Write the results: stage every clip, then rename; then the manifest the same way.
  const staged = [];
  for (const r of rendered) {
    const outPath = join(dir, r.anchor.file);
    const tmp = `${outPath}.${process.pid}.tmp`;
    writeFileSync(tmp, r.wav);
    staged.push({ tmp, outPath });
  }
  for (const r of rendered) {
    const a = r.anchor;
    const entry = {
      file: a.file,
      step: a.step,
      scripted: true,
      text: a.text,
      duration_s: r.d.durationS,
      sample_rate: r.d.sampleRate,
      channels: r.d.channels,
      bits: r.d.bits,
      note: `${a.purpose}. Rendered by ${TTS_MODEL} (voice=${label}) on ${date}.`,
      placeholder: false,
      sha256: r.d.sha256,
      model: TTS_MODEL,
      voice: label,
      rendered_on: date,
      source_format: format,
      source_sample_rate: r.sourceSampleRate,
    };
    upsertManifestEntry(manifest, entry);
  }
  for (const s of staged) renameSync(s.tmp, s.outPath);
  const manifestTmp = `${manifestPath}.${process.pid}.tmp`;
  writeFileSync(manifestTmp, JSON.stringify(manifest, null, 4) + "\n");
  renameSync(manifestTmp, manifestPath);

  // Step 10. The result carries no absolute path, no key and no raw voice id.
  return {
    rendered: rendered.map((r) => ({
      file: r.anchor.file,
      sha256: r.d.sha256,
      duration_s: r.d.durationS,
      source_format: format,
      source_sample_rate: r.sourceSampleRate,
    })),
    skipped,
    usage,
  };
}

// Parses the command line. Unknown flags and missing values are refused.
export function parseArgs(argv) {
  const out = { render: false, outDir: null, format: "pcm", pcmRate: null, rpm: DEFAULT_RPM, force: false, allowGeminiTtsFallback: false };
  const boolFlags = new Set(["--render", "--force", GEMINI_TTS_FALLBACK_FLAG]);
  const valueFlags = new Set(["--out-dir", "--format", "--pcm-rate", "--rpm"]);
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    const eq = arg.indexOf("=");
    const flag = arg.startsWith("--") && eq > 0 ? arg.slice(0, eq) : arg;
    const inline = arg.startsWith("--") && eq > 0 ? arg.slice(eq + 1) : undefined;
    if (boolFlags.has(flag) && inline === undefined) {
      if (flag === "--render") out.render = true;
      else if (flag === "--force") out.force = true;
      else out.allowGeminiTtsFallback = true;
      continue;
    }
    if (!valueFlags.has(flag)) throw new Error(`unknown option ${flag}`);
    let value = inline;
    if (value === undefined) {
      value = argv[i + 1];
      if (value === undefined || value.startsWith("--")) throw new Error(`${flag} needs a value`);
      i++;
    }
    if (value === "") throw new Error(`${flag} needs a value`);
    if (flag === "--out-dir") out.outDir = value;
    else if (flag === "--format") {
      if (!SPEECH_FORMATS.includes(value)) throw new Error("--format must be pcm or mp3");
      out.format = value;
    } else if (flag === "--pcm-rate") out.pcmRate = Number(value);
    else out.rpm = Number(value);
  }
  return out;
}

export async function main(argv, env = process.env) {
  const args = parseArgs(argv);
  if (!args.render) {
    console.log(JSON.stringify({
      mode: "plan", model: TTS_MODEL, format: args.format, rpm: args.rpm,
      anchors: ANCHORS.map((a) => ({ file: a.file, chars: a.text.length })),
    }, null, 2));
    return 0;
  }
  if (!args.outDir) throw new Error("--render needs --out-dir <absolute evidence directory outside the repository>");
  // The directory is checked before the key is read.
  assertOutDir(args.outDir);
  const apiKey = readOpenRouterKey(env);
  const voice = env.ACC_CALLER_VOICE || undefined;
  const r = await renderAnchors({
    apiKey, outDir: args.outDir, voice, format: args.format, pcmRate: args.pcmRate, rpm: args.rpm, force: args.force,
    opts: { allowGeminiTtsFallback: args.allowGeminiTtsFallback },
  });
  const report = { mode: "rendered", model: TTS_MODEL, voice: voiceLabel(voice), rendered: r.rendered, skipped: r.skipped, usage: r.usage };
  console.log(JSON.stringify(report, null, 2));
  return 0;
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? "").href) {
  main(process.argv.slice(2))
    .then((code) => { process.exitCode = code; })
    .catch((err) => { console.error(String(err && err.message ? err.message : err)); process.exitCode = 1; });
}
