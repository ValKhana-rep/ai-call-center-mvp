// Hermetic tests for the caller anchor renderer and the caller STT stub. Every network call is a mock fetch:
// these tests make no live request and never read a real key.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createHash } from "node:crypto";
import { fileURLToPath } from "node:url";
import {
  assertAllowedModel, assertNoGeminiFallback, readOpenRouterKey, synthesizeSpeech, transcribeCallerAudio,
  TTS_MODEL, STT_MODEL, BRAIN_MODEL, BRAIN_ALLOW, GEMINI_TTS_FALLBACK_FLAG,
} from "../lib/caller-models.mjs";
import { ANCHORS, renderAnchors, assertAnchorText, normalizeToWav16k, readManifest } from "../../wavs/gen_wavs.mjs";
import { describeWav } from "../lib/wavs.mjs";

const WAVS = fileURLToPath(new URL("../../wavs/", import.meta.url));
const dir = () => mkdtempSync(join(tmpdir(), "acc-gen-"));

// A 16 kHz mono 16-bit RIFF/WAVE with a short tone, built in memory.
function makeWav({ rate = 16000, channels = 1, bits = 16, seconds = 0.5 } = {}) {
  const frames = Math.round(rate * seconds);
  const data = Buffer.alloc(frames * channels * (bits / 8));
  for (let i = 0; i < frames; i++) {
    const v = Math.round(Math.sin((2 * Math.PI * 440 * i) / rate) * 8000);
    data.writeInt16LE(v, i * 2);
  }
  const head = Buffer.alloc(44);
  head.write("RIFF", 0); head.writeUInt32LE(36 + data.length, 4); head.write("WAVE", 8);
  head.write("fmt ", 12); head.writeUInt32LE(16, 16); head.writeUInt16LE(1, 20); head.writeUInt16LE(channels, 22);
  head.writeUInt32LE(rate, 24); head.writeUInt32LE(rate * channels * (bits / 8), 28);
  head.writeUInt16LE(channels * (bits / 8), 32); head.writeUInt16LE(bits, 34);
  head.write("data", 36); head.writeUInt32LE(data.length, 40);
  return Buffer.concat([head, data]);
}

// A mock fetch that answers with the given bytes and records every call.
function mockFetch(bytes, { status = 200, json } = {}) {
  const calls = [];
  const fn = async (url, init) => {
    calls.push({ url, init });
    if (status !== 200) return { ok: false, status };
    if (json !== undefined) return { ok: true, status, json: async () => json };
    return { ok: true, status, arrayBuffer: async () => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) };
  };
  fn.calls = calls;
  return fn;
}

const KEY = "test-placeholder-key";

// A manifest copy with one unrelated entry, so the tests can prove other entries are kept.
function tempManifest(dirPath) {
  const path = join(dirPath, "manifest.json");
  const base = { generator: "test", voice: "test", synthetic: true, wavs: [{ file: "keep.wav", step: "1", scripted: true, text: "kept", duration_s: 1, sample_rate: 16000, channels: 1, bits: 16, note: "kept", placeholder: false, sha256: "0".repeat(64) }] };
  writeFileSync(path, "\uFEFF" + JSON.stringify(base, null, 2));
  return path;
}

test("TTS allow-list: only fish-audio/s3-pro:free is accepted", () => {
  assert.equal(TTS_MODEL, "fish-audio/s3-pro:free");
  assert.equal(assertAllowedModel("tts", "fish-audio/s3-pro:free"), "fish-audio/s3-pro:free");
  for (const bad of [
    "fish-audio/s3-pro", // paid twin without :free
    "fish-audio/s2.1-pro-free:free", // allowed by the spike, not by the owner's choice
    "heygen/heygen-voice-1-turbo:free",
    "fish-audio/s2.1-pro",
    "openai/tts-1",
    "google/gemini-tts",
    "",
  ]) {
    assert.throws(() => assertAllowedModel("tts", bad), /allow-list/, bad);
  }
});

test("STT allow-list: only fish-audio/transcribe-2-pro:free; a TTS model is refused as STT and the reverse", () => {
  assert.equal(STT_MODEL, "fish-audio/transcribe-2-pro:free");
  assert.equal(assertAllowedModel("stt", "fish-audio/transcribe-2-pro:free"), "fish-audio/transcribe-2-pro:free");
  assert.throws(() => assertAllowedModel("stt", "fish-audio/transcribe-1"), /allow-list/);
  assert.throws(() => assertAllowedModel("stt", "fish-audio/s3-pro:free"), /allow-list/);
  assert.throws(() => assertAllowedModel("tts", "fish-audio/transcribe-2-pro:free"), /allow-list/);
  assert.throws(() => assertAllowedModel("video", "fish-audio/s3-pro:free"), /unknown caller model kind/);
});

test("a disallowed TTS model is refused before any request: the mock fetch is never called", async () => {
  const fetchFn = mockFetch(makeWav());
  await assert.rejects(() => synthesizeSpeech({ text: "hello", model: "openai/tts-1", apiKey: KEY, fetchFn }), /allow-list/);
  assert.equal(fetchFn.calls.length, 0);
});

test("a disallowed STT model is refused before any request: the mock fetch is never called", async () => {
  const fetchFn = mockFetch(Buffer.alloc(0), { json: { text: "x" } });
  await assert.rejects(() => transcribeCallerAudio({ audioBase64: "AAAA", model: "fish-audio/transcribe-1", apiKey: KEY, fetchFn }), /allow-list/);
  assert.equal(fetchFn.calls.length, 0);
});

test("Gemini TTS fallback flag defaults off and is a refusal stub: it refuses before any request", async () => {
  assert.equal(GEMINI_TTS_FALLBACK_FLAG, "--allow-gemini-tts-fallback");
  assert.doesNotThrow(() => assertNoGeminiFallback({}));
  assert.throws(() => assertNoGeminiFallback({ allowGeminiTtsFallback: true }), /not implemented/);
  const fetchFn = mockFetch(makeWav());
  await assert.rejects(() => synthesizeSpeech({ text: "hi", apiKey: KEY, fetchFn, opts: { allowGeminiTtsFallback: true } }), /not implemented/);
  assert.equal(fetchFn.calls.length, 0);
});

test("speech request goes to the OpenRouter speech endpoint with the allow-listed model and no other fallback", async () => {
  const wav = makeWav();
  const fetchFn = mockFetch(wav);
  const out = await synthesizeSpeech({ text: "Hello there.", voice: "v1", apiKey: KEY, fetchFn });
  assert.equal(out.length, wav.length);
  assert.equal(fetchFn.calls.length, 1);
  assert.equal(fetchFn.calls[0].url, "https://openrouter.ai/api/v1/audio/speech");
  const body = JSON.parse(fetchFn.calls[0].init.body);
  assert.equal(body.model, "fish-audio/s3-pro:free");
  assert.equal(body.response_format, "wav");
  assert.equal(body.voice, "v1");
  assert.equal(fetchFn.calls[0].init.redirect, "error");
});

test("a failed speech request reports the HTTP status only, with no retry and no other model", async () => {
  const fetchFn = mockFetch(Buffer.alloc(0), { status: 402 });
  await assert.rejects(() => synthesizeSpeech({ text: "Hello", apiKey: KEY, fetchFn }), (err) => {
    assert.match(err.message, /HTTP 402/);
    assert.doesNotMatch(err.message, /test-placeholder-key/);
    return true;
  });
  assert.equal(fetchFn.calls.length, 1, "no retry, no fallback request");
});

test("transcription request goes to the OpenRouter transcription endpoint and returns the text", async () => {
  const fetchFn = mockFetch(Buffer.alloc(0), { json: { text: "What are your opening hours?" } });
  const text = await transcribeCallerAudio({ audioBase64: "UklGRg==", apiKey: KEY, fetchFn });
  assert.equal(text, "What are your opening hours?");
  assert.equal(fetchFn.calls[0].url, "https://openrouter.ai/api/v1/audio/transcriptions");
  assert.equal(JSON.parse(fetchFn.calls[0].init.body).model, "fish-audio/transcribe-2-pro:free");
});

test("the OpenRouter key comes from the named absolute file; relative, missing and empty paths are refused", () => {
  const d = dir();
  const keyFile = join(d, "key.txt");
  writeFileSync(keyFile, `${KEY}\n`);
  assert.equal(readOpenRouterKey({ ACC_OPENROUTER_KEY_FILE: keyFile }), KEY);
  assert.throws(() => readOpenRouterKey({}), /absolute key file/);
  assert.throws(() => readOpenRouterKey({ ACC_OPENROUTER_KEY_FILE: "key.txt" }), /absolute key file/);
  assert.throws(() => readOpenRouterKey({ ACC_OPENROUTER_KEY_FILE: join(d, "missing.txt") }), (err) => {
    assert.doesNotMatch(err.message, /missing\.txt/);
    return /could not be read/.test(err.message);
  });
  const empty = join(d, "empty.txt");
  writeFileSync(empty, "   \n");
  assert.throws(() => readOpenRouterKey({ ACC_OPENROUTER_KEY_FILE: empty }), /empty/);
});

test("anchor texts carry no digit runs, so a verification code is never rendered", () => {
  for (const a of ANCHORS) assert.doesNotThrow(() => assertAnchorText(a.text), a.id);
  assert.throws(() => assertAnchorText("Your code is 4821."), /digit run/);
  assert.throws(() => assertAnchorText("   "), /required/);
  assert.deepEqual(ANCHORS.map((a) => a.id), ["ah_anchor_opening", "ah_anchor_verification_entry", "ah_anchor_ah08_interrupt"]);
});

test("renderAnchors with a mocked fetch writes WAVs, keeps the existing schema, pins sha256, and keeps other entries", async () => {
  const d = dir();
  const manifestPath = tempManifest(d);
  const fetchFn = mockFetch(makeWav({ seconds: 0.5 }));
  const fixedNow = () => new Date("2026-12-18T12:00:00Z");
  const result = await renderAnchors({ apiKey: KEY, wavDir: d, manifestPath, fetchFn, now: fixedNow, voice: "v1", ffmpegAvailable: false });
  assert.equal(fetchFn.calls.length, 3, "one request per anchor, no retries");
  assert.equal(result.usage.requests, 3);
  assert.equal(result.usage.errors, 0);
  assert.equal(result.usage.model, "fish-audio/s3-pro:free");
  const manifest = readManifest(manifestPath);
  assert.equal(manifest.wavs.length, 4, "keep.wav plus three anchors");
  assert.equal(manifest.wavs[0].file, "keep.wav", "existing entries are kept as they were");
  for (const a of ANCHORS) {
    const entry = manifest.wavs.find((w) => w.file === a.file);
    assert.ok(entry, a.file);
    assert.deepEqual(Object.keys(entry).sort(), ["bits", "channels", "duration_s", "file", "note", "placeholder", "sample_rate", "scripted", "sha256", "step", "text"].sort());
    assert.equal(entry.placeholder, false);
    assert.equal(entry.sample_rate, 16000);
    assert.equal(entry.channels, 1);
    assert.equal(entry.bits, 16);
    assert.equal(entry.text, a.text);
    assert.match(entry.note, /fish-audio\/s3-pro:free/);
    assert.match(entry.note, /voice=sha256:[0-9a-f]{12}/, "the voice is recorded as a hash, never as the raw id");
    assert.doesNotMatch(entry.note, /voice=v1/);
    assert.match(entry.note, /2026-12-18/);
    const bytes = readFileSync(join(d, a.file));
    assert.equal(createHash("sha256").update(bytes).digest("hex"), entry.sha256, "the pinned sha256 matches the file");
    const described = describeWav(join(d, a.file));
    assert.equal(described.sampleRate, 16000);
    assert.equal(described.channels, 1);
    assert.equal(described.bits, 16);
  }
  const textOnDisk = readFileSync(manifestPath, "utf8");
  assert.ok(!textOnDisk.includes(KEY), "the key never reaches the manifest");
  assert.ok(!textOnDisk.includes("voice=v1"), "the raw caller voice id never reaches the manifest");
  assert.ok(!JSON.stringify(result).includes(KEY), "the key never reaches the result");
});

test("renderAnchors: every request body carries the allow-listed model and the anchor text, and no digits", async () => {
  const d = dir();
  const fetchFn = mockFetch(makeWav());
  await renderAnchors({ apiKey: KEY, wavDir: d, manifestPath: tempManifest(d), fetchFn, ffmpegAvailable: false });
  for (const c of fetchFn.calls) {
    const body = JSON.parse(c.init.body);
    assert.equal(body.model, "fish-audio/s3-pro:free");
    assert.doesNotMatch(body.input, /\d{3,}/);
  }
});

test("renderAnchors stops on the first failure: no further anchor, no partial manifest, no fallback", async () => {
  const d = dir();
  const manifestPath = tempManifest(d);
  const before = readFileSync(manifestPath, "utf8");
  const fetchFn = mockFetch(Buffer.alloc(0), { status: 429 });
  await assert.rejects(() => renderAnchors({ apiKey: KEY, wavDir: d, manifestPath, fetchFn, ffmpegAvailable: false }), /HTTP 429/);
  assert.equal(fetchFn.calls.length, 1, "stops at the first failure");
  assert.equal(readFileSync(manifestPath, "utf8"), before, "the manifest is not touched");
});

test("renderAnchors refuses the Gemini TTS fallback flag before any request", async () => {
  const d = dir();
  const fetchFn = mockFetch(makeWav());
  await assert.rejects(() => renderAnchors({ apiKey: KEY, wavDir: d, manifestPath: tempManifest(d), fetchFn, opts: { allowGeminiTtsFallback: true } }), /not implemented/);
  assert.equal(fetchFn.calls.length, 0);
});

test("a clip not already 16 kHz mono 16-bit needs ffmpeg; without it the clip is refused, not passed on", async () => {
  const d = dir();
  const fetchFn = mockFetch(makeWav({ rate: 44100, channels: 2 }));
  await assert.rejects(() => renderAnchors({ apiKey: KEY, wavDir: d, manifestPath: tempManifest(d), fetchFn, ffmpegAvailable: false }), /ffmpeg is required/);
});

test("normalizeToWav16k converts through ffmpeg with an argv array when a clip is not already 16 kHz mono", () => {
  const source = makeWav({ rate: 44100, channels: 2 });
  const converted = makeWav({ rate: 16000, channels: 1 });
  const runs = [];
  const run = (bin, args) => {
    runs.push({ bin, args });
    writeFileSync(args[args.length - 1], converted);
    return { status: 0 };
  };
  const out = normalizeToWav16k(source, { ffmpegAvailable: true, run, workDir: dir() });
  assert.equal(out.length, converted.length);
  assert.equal(runs[0].bin, "ffmpeg");
  assert.deepEqual(runs[0].args.slice(runs[0].args.indexOf("-ar"), runs[0].args.indexOf("-ar") + 4), ["-ar", "16000", "-ac", "1"]);
});

test("normalizeToWav16k keeps an already-correct clip as it is and never calls ffmpeg", () => {
  const good = makeWav();
  const run = () => { throw new Error("ffmpeg must not run for a correct clip"); };
  assert.equal(normalizeToWav16k(good, { ffmpegAvailable: true, run, workDir: dir() }), good);
});

test("the shipped manifest still parses and carries no anchor entries (committed WAVs are not touched here)", () => {
  const manifest = readManifest(join(WAVS, "manifest.json"));
  assert.ok(Array.isArray(manifest.wavs) && manifest.wavs.length > 0);
  assert.ok(!manifest.wavs.some((w) => w.file.startsWith("ah_anchor_")), "no anchor entry is committed by this change");
});

test("brain allow-list: only nvidia/nemotron-3.5-super-vl:free is accepted (Kilo gateway model)", () => {
  assert.equal(BRAIN_MODEL, "nvidia/nemotron-3.5-super-vl:free");
  assert.deepEqual([...BRAIN_ALLOW], ["nvidia/nemotron-3.5-super-vl:free"]);
  assert.equal(Object.isFrozen(BRAIN_ALLOW), true);
  assert.equal(assertAllowedModel("brain", "nvidia/nemotron-3.5-super-vl:free"), "nvidia/nemotron-3.5-super-vl:free");
});

test("brain allow-list refuses a near-miss, a paid twin, a different vendor and any speech model, with no fallback", () => {
  for (const bad of [
    "nvidia/nemotron-3.5-super-vl", // the same model without :free (paid twin)
    "nvidia/nemotron-3.5-super-vl:paid",
    "nvidia/nemotron-3.5-super", // near-miss: the VL variant dropped
    "nvidia/nemotron-3.5-super-vl:free ", // trailing space
    "NVIDIA/nemotron-3.5-super-vl:free", // case changed
    "meta/nemotron-3.5-super-vl:free", // different vendor, same model name
    "openai/gpt-4o-mini:free",
    "fish-audio/s3-pro:free", // a TTS model is not a brain
    "",
  ]) {
    assert.throws(() => assertAllowedModel("brain", bad), /allow-list/, JSON.stringify(bad));
  }
});

test("brain allow-list: a refused brain model is never replaced by another model", () => {
  // assertAllowedModel returns the input or throws; it has no fallback branch to take.
  assert.throws(() => assertAllowedModel("brain", "nvidia/nemotron-3.5-super-vl"), /no paid or other fallback/);
  assert.equal(assertAllowedModel("brain", BRAIN_MODEL), BRAIN_MODEL);
});
