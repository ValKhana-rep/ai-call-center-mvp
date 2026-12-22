// Hermetic tests for the caller anchor renderer and the caller STT stub. Every network call is a mock fetch:
// these tests make no live request, never read a real key, and never sleep in real time (a fake clock is injected).
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, readFileSync, readdirSync, existsSync, realpathSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createHash } from "node:crypto";
import { fileURLToPath } from "node:url";
import {
  assertAllowedModel, assertNoGeminiFallback, readOpenRouterKey, synthesizeSpeech, synthesizeSpeechDetailed, transcribeCallerAudio,
  assertSpeechFormat, assertFreeCost, readKeyUsage, pcmRateFromContentType, SPEECH_FORMATS, OPENROUTER_KEY_URL,
  TTS_MODEL, STT_MODEL, BRAIN_MODEL, BRAIN_ALLOW, GEMINI_TTS_FALLBACK_FLAG,
} from "../lib/caller-models.mjs";
import {
  ALL_AH_CLIPS, ANCHORS, REPO_ROOT, renderAnchors, assertAnchorText, normalizeToWav16k, readManifest, assertOutDir, pcmToWav, resolvePcmRate,
  voiceLabel, parseArgs, main,
} from "../../wavs/gen_wavs.mjs";
import { describeWav, describeWavBytes } from "../lib/wavs.mjs";

const WAVS = fileURLToPath(new URL("../../wavs/", import.meta.url));
const dir = () => mkdtempSync(join(tmpdir(), "acc-gen-"));
const sha256hex = (data) => createHash("sha256").update(data).digest("hex");
const KEY = "test-placeholder-key";
const fixedNow = () => new Date("2026-12-18T12:00:00Z");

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

// Raw signed 16-bit little-endian mono PCM of a 440 Hz tone (what the speech endpoint returns for pcm).
function makePcm({ rate = 16000, seconds = 0.5 } = {}) {
  const frames = Math.round(rate * seconds);
  const data = Buffer.alloc(frames * 2);
  for (let i = 0; i < frames; i++) data.writeInt16LE(Math.round(Math.sin((2 * Math.PI * 440 * i) / rate) * 8000), i * 2);
  return data;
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

// A mock OpenRouter: /key returns the usage figures in turn (the last one repeats); /audio/speech returns `speech`
// with the given content type and Retry-After, or the statuses in turn. Records every call.
function routerFetch({
  speech, usage = [0, 0], speechStatus = 200, speechStatuses, contentType = "audio/pcm; rate=16000", retryAfter = null, keyStatus = 200,
} = {}) {
  const calls = [];
  let u = 0;
  let s = 0;
  const fn = async (url, init) => {
    calls.push({ url, init });
    if (url === OPENROUTER_KEY_URL) {
      if (keyStatus !== 200) return { ok: false, status: keyStatus };
      const value = usage[Math.min(u++, usage.length - 1)];
      return { ok: true, status: 200, json: async () => ({ data: { usage: value } }) };
    }
    const status = speechStatuses ? speechStatuses[Math.min(s++, speechStatuses.length - 1)] : speechStatus;
    const headers = {
      get: (name) => {
        const n = name.toLowerCase();
        if (n === "content-type") return contentType;
        if (n === "retry-after") return retryAfter;
        return null;
      },
    };
    if (status !== 200) return { ok: false, status, headers };
    return { ok: true, status, headers, arrayBuffer: async () => speech.buffer.slice(speech.byteOffset, speech.byteOffset + speech.byteLength) };
  };
  fn.calls = calls;
  fn.speechCalls = () => calls.filter((c) => c.url.endsWith("/audio/speech"));
  return fn;
}

// A fake clock: sleeps advance it, and every sleep is recorded. No real waiting.
function clock() {
  const t = { now: 0, slept: [] };
  return { t, clockMs: () => t.now, sleep: async (ms) => { t.slept.push(ms); t.now += ms; } };
}

// Every file in a directory with its sha256: a before/after snapshot that proves nothing was written.
function snapshot(d) {
  const out = {};
  for (const name of readdirSync(d)) out[name] = sha256hex(readFileSync(join(d, name)));
  return out;
}

// An existing evidence manifest with one unrelated entry, so the tests can prove other entries are kept.
function tempManifest(dirPath) {
  const path = join(dirPath, "manifest.json");
  const base = {
    generator: "test", model: TTS_MODEL, voice: voiceLabel("v1"), synthetic: true, committed: false,
    wavs: [{
      file: "keep.wav", step: "1", scripted: true, text: "kept", duration_s: 1, sample_rate: 16000, channels: 1, bits: 16, note: "kept",
      placeholder: false, sha256: "0".repeat(64),
    }],
  };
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

test("STT allow-list: only openai/whisper-large-v3-turbo; a TTS model is refused as STT and the reverse", () => {
  assert.equal(STT_MODEL, "openai/whisper-large-v3-turbo");
  assert.equal(assertAllowedModel("stt", "openai/whisper-large-v3-turbo"), "openai/whisper-large-v3-turbo");
  assert.throws(() => assertAllowedModel("stt", "openai/whisper-large-v3"), /allow-list/);
  assert.throws(() => assertAllowedModel("stt", "fish-audio/transcribe-2-pro:free"), /allow-list/);
  assert.throws(() => assertAllowedModel("stt", "fish-audio/s3-pro:free"), /allow-list/);
  assert.throws(() => assertAllowedModel("tts", "openai/whisper-large-v3-turbo"), /allow-list/);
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
  assert.equal(body.response_format, "pcm");
  assert.deepEqual(body.provider, { allow_fallbacks: false });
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

test("speech formats: only pcm and mp3 are requested; wav is refused before any request", async () => {
  assert.deepEqual([...SPEECH_FORMATS], ["pcm", "mp3"]);
  assert.equal(assertSpeechFormat("pcm"), "pcm");
  assert.equal(assertSpeechFormat("mp3"), "mp3");
  for (const bad of ["wav", "opus", ""]) {
    assert.throws(() => assertSpeechFormat(bad), /pcm or mp3 only/, bad);
  }
  const fetchFn = mockFetch(makeWav());
  await assert.rejects(() => synthesizeSpeech({ text: "Hi", apiKey: KEY, fetchFn, responseFormat: "wav" }), /pcm or mp3 only/);
  assert.equal(fetchFn.calls.length, 0);
});

test("a JSON speech response is never treated as audio, and a non-zero cost on a :free slug is refused", async () => {
  const jsonFetch = (json) => async () => ({
    ok: true, status: 200, headers: { get: (n) => (n.toLowerCase() === "content-type" ? "application/json; charset=utf-8" : null) },
    json: async () => json,
  });
  await assert.rejects(() => synthesizeSpeechDetailed({ text: "Hi", apiKey: KEY, fetchFn: jsonFetch({ usage: { cost: 0.01 } }) }), /non-zero cost/);
  await assert.rejects(() => synthesizeSpeechDetailed({ text: "Hi", apiKey: KEY, fetchFn: jsonFetch({ usage: { cost: 0 } }) }), /JSON, not audio/);
});

test("assertFreeCost: zero or missing passes, positive on :free fails, non-numeric is ambiguous", () => {
  assert.doesNotThrow(() => assertFreeCost(TTS_MODEL, null));
  assert.doesNotThrow(() => assertFreeCost(TTS_MODEL, undefined));
  assert.doesNotThrow(() => assertFreeCost(TTS_MODEL, 0));
  assert.throws(() => assertFreeCost(TTS_MODEL, 0.000001), /non-zero cost/);
  assert.throws(() => assertFreeCost(TTS_MODEL, "0"), /ambiguous/);
  assert.throws(() => assertFreeCost(TTS_MODEL, NaN), /ambiguous/);
});

test("a 429 carries the status and Retry-After on the error", async () => {
  const withHeader = routerFetch({ speechStatus: 429, retryAfter: "7" });
  await assert.rejects(() => synthesizeSpeechDetailed({ text: "Hi", apiKey: KEY, fetchFn: withHeader }), (err) => {
    assert.equal(err.status, 429);
    assert.equal(err.retryAfterMs, 7000);
    return true;
  });
  const bare = routerFetch({ speechStatus: 429 });
  await assert.rejects(() => synthesizeSpeechDetailed({ text: "Hi", apiKey: KEY, fetchFn: bare }), (err) => {
    assert.equal(err.status, 429);
    assert.equal(err.retryAfterMs, null);
    return true;
  });
});

test("pcmRateFromContentType reads rate, sample_rate and samplerate, and rejects junk", () => {
  assert.equal(pcmRateFromContentType("audio/pcm; rate=24000"), 24000);
  assert.equal(pcmRateFromContentType("audio/L16;rate=44100;channels=1"), 44100);
  assert.equal(pcmRateFromContentType("audio/pcm"), null);
  assert.equal(pcmRateFromContentType("audio/pcm; rate=abc"), null);
  assert.equal(pcmRateFromContentType("audio/pcm; SampleRate=22050"), 22050);
  assert.equal(pcmRateFromContentType("audio/pcm; sample_rate=16000"), 16000);
  assert.equal(pcmRateFromContentType("audio/pcm; rate=4000"), null);
});

test("pcmToWav wraps s16le PCM in a 16 kHz mono header that describeWavBytes reads back", () => {
  const wav = pcmToWav(makePcm(), { sampleRate: 16000 });
  const d = describeWavBytes(wav);
  assert.equal(d.sampleRate, 16000);
  assert.equal(d.channels, 1);
  assert.equal(d.bits, 16);
  assert.equal(d.durationS, 0.5);
  assert.throws(() => pcmToWav(Buffer.alloc(3), { sampleRate: 16000 }), /whole 16-bit frames/);
  assert.throws(() => pcmToWav(Buffer.alloc(0), { sampleRate: 16000 }), /empty/);
});

test("describeWavBytes and describeWav agree on the same file", () => {
  const d = dir();
  const path = join(d, "clip.wav");
  const wav = makeWav();
  writeFileSync(path, wav);
  assert.deepEqual(describeWavBytes(wav, path), describeWav(path));
});

test("PCM rate: header and --pcm-rate must agree; with neither the render is refused before any audio is written", async () => {
  assert.throws(() => resolvePcmRate({ contentType: "audio/pcm; rate=24000", pcmRate: 16000 }), /differs/);
  assert.throws(() => resolvePcmRate({ contentType: "audio/pcm", pcmRate: null }), /unknown/);
  assert.equal(resolvePcmRate({ contentType: "audio/pcm", pcmRate: 16000 }), 16000);
  const d = dir();
  tempManifest(d);
  const before = snapshot(d);
  const c = clock();
  const fetchFn = routerFetch({ speech: makePcm(), contentType: "audio/pcm" });
  await assert.rejects(() => renderAnchors({ apiKey: KEY, outDir: d, voice: "v1", fetchFn, ffmpegAvailable: false, ...c }), /unknown/);
  assert.deepEqual(snapshot(d), before, "the manifest is unchanged and no audio is written");
});

test("PCM at another rate is resampled through ffmpeg with an argv array", async () => {
  const d = dir();
  const c = clock();
  const runs = [];
  const run = (bin, args) => {
    runs.push({ bin, args });
    writeFileSync(args[args.length - 1], makeWav());
    return { status: 0 };
  };
  const fetchFn = routerFetch({ speech: makePcm({ rate: 24000 }), contentType: "audio/pcm; rate=24000" });
  await renderAnchors({ apiKey: KEY, outDir: d, voice: "v1", fetchFn, ffmpegAvailable: true, run, now: fixedNow, ...c });
  const entry = readManifest(join(d, "manifest.json")).wavs.find((w) => w.file === ANCHORS[0].file);
  assert.equal(entry.source_sample_rate, 24000);
  assert.equal(entry.sample_rate, 16000);
  assert.equal(runs[0].bin, "ffmpeg");
  const i = runs[0].args.indexOf("-ar");
  assert.deepEqual(runs[0].args.slice(i, i + 4), ["-ar", "16000", "-ac", "1"]);
});

test("mp3 format needs ffmpeg and records no source rate", async () => {
  const mp3 = Buffer.from([0x49, 0x44, 0x33, 0x04, 0, 0, 0, 0]);
  const d1 = dir();
  await assert.rejects(() => renderAnchors({
    apiKey: KEY, outDir: d1, voice: "v1", format: "mp3", fetchFn: routerFetch({ speech: mp3, contentType: "audio/mpeg" }), ffmpegAvailable: false, ...clock(),
  }), /ffmpeg is required/);
  const d2 = dir();
  const run = (bin, args) => {
    writeFileSync(args[args.length - 1], makeWav());
    return { status: 0 };
  };
  await renderAnchors({
    apiKey: KEY, outDir: d2, voice: "v1", format: "mp3", fetchFn: routerFetch({ speech: mp3, contentType: "audio/mpeg" }),
    ffmpegAvailable: true, run, now: fixedNow, ...clock(),
  });
  const entry = readManifest(join(d2, "manifest.json")).wavs[0];
  assert.equal(entry.source_format, "mp3");
  assert.equal(entry.source_sample_rate, null);
});

test("--out-dir must be absolute and outside the repository; nothing is created inside the repo", () => {
  assert.throws(() => assertOutDir("rel/dir"), /absolute/);
  assert.throws(() => assertOutDir(REPO_ROOT), /inside the repository/);
  assert.throws(() => assertOutDir(WAVS), /inside the repository/);
  const inside = join(REPO_ROOT, "tmp-s2-7b-should-not-exist");
  assert.throws(() => assertOutDir(inside), /inside the repository/);
  assert.equal(existsSync(inside), false, "nothing is created inside the repository");
  const d = dir();
  assert.equal(assertOutDir(d), realpathSync.native(d));
  if (process.platform === "win32") {
    assert.throws(() => assertOutDir(REPO_ROOT.toUpperCase()), /inside the repository/);
  }
});

test("renderAnchors without outDir, or with an outDir in the repo, refuses before any request", async () => {
  const fetchFn = routerFetch({ speech: makePcm() });
  await assert.rejects(() => renderAnchors({ apiKey: KEY, fetchFn, ...clock() }), /absolute/);
  await assert.rejects(() => renderAnchors({ apiKey: KEY, outDir: join(REPO_ROOT, "x"), fetchFn, ...clock() }), /inside the repository/);
  assert.equal(fetchFn.calls.length, 0);
});

test("the throttle keeps speech requests under 20 a minute", async () => {
  const d = dir();
  const c = clock();
  const base = routerFetch({ speech: makePcm() });
  const stamps = [];
  const fetchFn = async (url, init) => {
    if (url.endsWith("/audio/speech")) stamps.push(c.t.now);
    return base(url, init);
  };
  await renderAnchors({ apiKey: KEY, outDir: d, voice: "v1", fetchFn, ffmpegAvailable: false, rpm: 15, now: fixedNow, ...c });
  assert.equal(c.t.slept.length, 2);
  for (const ms of c.t.slept) assert.ok(ms >= 4000, String(ms));
  assert.equal(stamps[0], 0, "the first call has no wait");
  for (const rpm of [20, 0]) {
    const refused = routerFetch({ speech: makePcm() });
    await assert.rejects(() => renderAnchors({ apiKey: KEY, outDir: dir(), fetchFn: refused, rpm, ...clock() }), /rpm must be/);
    assert.equal(refused.calls.length, 0);
  }
});

test("a 429 backs off a bounded number of times, then the call succeeds", async () => {
  const d = dir();
  const c = clock();
  const fetchFn = routerFetch({ speech: makePcm(), speechStatuses: [429, 200, 200, 200] });
  const result = await renderAnchors({ apiKey: KEY, outDir: d, voice: "v1", fetchFn, ffmpegAvailable: false, now: fixedNow, ...c });
  assert.equal(fetchFn.speechCalls().length, 4);
  assert.equal(result.usage.retries_429, 1);
  assert.equal(result.usage.errors, 1);
  assert.ok(c.t.slept.includes(5000));
});

test("a 429 that persists stops after two retries with no partial output and no other model", async () => {
  const d = dir();
  const manifestPath = tempManifest(d);
  const before = snapshot(d);
  const c = clock();
  const fetchFn = routerFetch({ speech: makePcm(), speechStatus: 429 });
  await assert.rejects(() => renderAnchors({ apiKey: KEY, outDir: d, voice: "v1", fetchFn, ffmpegAvailable: false, ...c }), /after 2 retries/);
  assert.equal(fetchFn.speechCalls().length, 3);
  for (const call of fetchFn.speechCalls()) assert.equal(JSON.parse(call.init.body).model, TTS_MODEL);
  assert.deepEqual(snapshot(d), before, "the manifest is unchanged and no WAV exists");
  assert.ok(existsSync(manifestPath));
  assert.ok(c.t.slept.includes(5000) && c.t.slept.includes(15000));

  const d2 = dir();
  const c2 = clock();
  const capped = routerFetch({ speech: makePcm(), speechStatus: 429, retryAfter: "120" });
  await assert.rejects(() => renderAnchors({ apiKey: KEY, outDir: d2, voice: "v1", fetchFn: capped, ffmpegAvailable: false, ...c2 }), /after 2 retries/);
  assert.ok(c2.t.slept.includes(60000));
  assert.ok(c2.t.slept.every((ms) => ms <= 60000), "waits are capped at 60000 ms");
});

test("a non-zero key-usage delta fails the run and nothing is written", async () => {
  const d = dir();
  tempManifest(d);
  const before = snapshot(d);
  const fetchFn = routerFetch({ speech: makePcm(), usage: [1.0, 1.25] });
  await assert.rejects(() => renderAnchors({ apiKey: KEY, outDir: d, voice: "v1", fetchFn, ffmpegAvailable: false, ...clock() }), /usage rose/);
  assert.deepEqual(snapshot(d), before, "the manifest is unchanged, and there is no WAV and no .tmp file");
});

test("a key-usage read failure stops the run before any speech request", async () => {
  const d = dir();
  const fetchFn = routerFetch({ speech: makePcm(), keyStatus: 401 });
  await assert.rejects(() => renderAnchors({ apiKey: KEY, outDir: d, voice: "v1", fetchFn, ffmpegAvailable: false, ...clock() }), (err) => {
    assert.match(err.message, /key usage read failed: HTTP 401/);
    assert.doesNotMatch(err.message, /test-placeholder-key/);
    return true;
  });
  assert.equal(fetchFn.speechCalls().length, 0);
});

test("a second render with matching clips is skipped (render once per campaign); --force re-renders", async () => {
  const d = dir();
  const first = routerFetch({ speech: makePcm() });
  await renderAnchors({ apiKey: KEY, outDir: d, voice: "v1", fetchFn: first, ffmpegAvailable: false, now: fixedNow, ...clock() });
  assert.equal(first.speechCalls().length, 3);

  const before = snapshot(d);
  const second = routerFetch({ speech: makePcm() });
  const again = await renderAnchors({ apiKey: KEY, outDir: d, voice: "v1", fetchFn: second, ffmpegAvailable: false, now: fixedNow, ...clock() });
  assert.equal(second.calls.length, 0, "no requests of any kind, and no key reads");
  assert.equal(again.skipped.length, 3);
  assert.deepEqual(snapshot(d), before);

  writeFileSync(join(d, ANCHORS[0].file), makeWav({ seconds: 0.25 }));
  const tampered = routerFetch({ speech: makePcm() });
  await renderAnchors({ apiKey: KEY, outDir: d, voice: "v1", fetchFn: tampered, ffmpegAvailable: false, now: fixedNow, ...clock() });
  assert.equal(tampered.speechCalls().length, 1, "only the changed clip is rendered again");

  const forced = routerFetch({ speech: makePcm() });
  await renderAnchors({ apiKey: KEY, outDir: d, voice: "v1", fetchFn: forced, force: true, ffmpegAvailable: false, now: fixedNow, ...clock() });
  assert.equal(forced.speechCalls().length, 3);
});

test("a different caller voice in an existing evidence manifest is refused unless --force", async () => {
  const d = dir();
  await renderAnchors({ apiKey: KEY, outDir: d, voice: "v1", fetchFn: routerFetch({ speech: makePcm() }), ffmpegAvailable: false, now: fixedNow, ...clock() });
  const other = routerFetch({ speech: makePcm() });
  await assert.rejects(() => renderAnchors({
    apiKey: KEY, outDir: d, voice: "v2", fetchFn: other, ffmpegAvailable: false, ...clock(),
  }), /different caller voice/);
  assert.equal(other.calls.length, 0);
  await renderAnchors({
    apiKey: KEY, outDir: d, voice: "v2", fetchFn: routerFetch({ speech: makePcm() }), force: true, ffmpegAvailable: false, now: fixedNow, ...clock(),
  });
  assert.equal(readManifest(join(d, "manifest.json")).voice, voiceLabel("v2"));
});

test("the evidence manifest is created when missing and never carries a path, the key or a raw voice id", async () => {
  const d = dir();
  const voice = "caller-voice-test-id";
  const result = await renderAnchors({
    apiKey: KEY, outDir: d, voice, fetchFn: routerFetch({ speech: makePcm() }), ffmpegAvailable: false, now: fixedNow, ...clock(),
  });
  const text = readFileSync(join(d, "manifest.json"), "utf8");
  const m = JSON.parse(text);
  assert.equal(m.generator, "agent/tests/voice/wavs/gen_wavs.mjs");
  assert.equal(m.model, TTS_MODEL);
  assert.equal(m.voice, voiceLabel(voice));
  assert.equal(m.synthetic, true);
  assert.equal(m.committed, false);
  assert.equal(m.wavs.length, 3);
  assert.ok(!text.startsWith("\uFEFF"), "no BOM");
  const blob = text + JSON.stringify(result);
  for (const secret of [KEY, voice, d, REPO_ROOT]) assert.ok(!blob.includes(secret), "no key, raw voice, path or repo root");
});

test("renderAnchors: every request body carries the allow-listed model, pcm, allow_fallbacks:false, and no digits", async () => {
  const d = dir();
  const fetchFn = routerFetch({ speech: makePcm() });
  await renderAnchors({ apiKey: KEY, outDir: d, voice: "v1", fetchFn, ffmpegAvailable: false, now: fixedNow, ...clock() });
  for (const c of fetchFn.speechCalls()) {
    const body = JSON.parse(c.init.body);
    assert.equal(body.model, "fish-audio/s3-pro:free");
    assert.equal(body.response_format, "pcm");
    assert.equal(body.provider.allow_fallbacks, false);
    assert.doesNotMatch(body.input, /\d{3,}/);
  }
});

test("renderAnchors with a mocked fetch writes WAVs, keeps the existing schema, pins sha256, and keeps other entries", async () => {
  const d = dir();
  const manifestPath = tempManifest(d);
  const fetchFn = routerFetch({ speech: makePcm() });
  const result = await renderAnchors({ apiKey: KEY, outDir: d, voice: "v1", fetchFn, now: fixedNow, ffmpegAvailable: false, ...clock() });
  assert.equal(fetchFn.speechCalls().length, 3, "one request per anchor, no retries");
  assert.equal(result.usage.requests, 3);
  assert.equal(result.usage.errors, 0);
  assert.equal(result.usage.model, "fish-audio/s3-pro:free");
  const manifest = readManifest(manifestPath);
  assert.equal(manifest.wavs.length, 4, "keep.wav plus three anchors");
  assert.equal(manifest.wavs[0].file, "keep.wav", "existing entries are kept as they were");
  for (const a of ANCHORS) {
    const entry = manifest.wavs.find((w) => w.file === a.file);
    assert.ok(entry, a.file);
    const elevenPlusFive = ["bits", "channels", "duration_s", "file", "note", "placeholder", "sample_rate", "scripted", "sha256", "step", "text",
      "model", "voice", "rendered_on", "source_format", "source_sample_rate"];
    assert.deepEqual(Object.keys(entry).sort(), elevenPlusFive.sort());
    assert.equal(entry.placeholder, false);
    assert.equal(entry.sample_rate, 16000);
    assert.equal(entry.channels, 1);
    assert.equal(entry.bits, 16);
    assert.equal(entry.text, a.text);
    assert.equal(entry.model, TTS_MODEL);
    assert.match(entry.voice, /^sha256:[0-9a-f]{12}$/);
    assert.equal(entry.rendered_on, "2026-12-18");
    assert.equal(entry.source_format, "pcm");
    assert.equal(entry.source_sample_rate, 16000);
    assert.match(entry.note, /fish-audio\/s3-pro:free/);
    assert.match(entry.note, /voice=sha256:[0-9a-f]{12}/, "the voice is recorded as a hash, never as the raw id");
    assert.doesNotMatch(entry.note, /voice=v1/);
    assert.match(entry.note, /2026-12-18/);
    const bytes = readFileSync(join(d, a.file));
    assert.equal(sha256hex(bytes), entry.sha256, "the pinned sha256 matches the file");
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

test("renderAnchors stops on the first failure: no further anchor, no partial manifest, no fallback", async () => {
  const d = dir();
  tempManifest(d);
  const before = snapshot(d);
  const fetchFn = routerFetch({ speech: makePcm(), speechStatus: 500 });
  await assert.rejects(() => renderAnchors({ apiKey: KEY, outDir: d, voice: "v1", fetchFn, ffmpegAvailable: false, ...clock() }), /HTTP 500/);
  assert.equal(fetchFn.speechCalls().length, 1, "stops at the first failure");
  assert.deepEqual(snapshot(d), before, "the manifest is byte-identical; no WAV and no .tmp file");
});

test("renderAnchors refuses the Gemini TTS fallback flag before any request", async () => {
  const d = dir();
  const fetchFn = routerFetch({ speech: makePcm() });
  await assert.rejects(() => renderAnchors({
    apiKey: KEY, outDir: d, voice: "v1", fetchFn, opts: { allowGeminiTtsFallback: true }, ...clock(),
  }), /not implemented/);
  assert.equal(fetchFn.calls.length, 0);
});

test("a clip not already 16 kHz mono 16-bit needs ffmpeg; without it the clip is refused, not passed on", async () => {
  const d = dir();
  const fetchFn = routerFetch({ speech: makePcm({ rate: 24000 }), contentType: "audio/pcm; rate=24000" });
  await assert.rejects(() => renderAnchors({ apiKey: KEY, outDir: d, voice: "v1", fetchFn, ffmpegAvailable: false, ...clock() }), /ffmpeg is required/);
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

test("anchor texts carry no digit runs, so a verification code is never rendered", () => {
  for (const a of ANCHORS) assert.doesNotThrow(() => assertAnchorText(a.text), a.id);
  assert.throws(() => assertAnchorText("Your code is 4821."), /digit run/);
  assert.throws(() => assertAnchorText("   "), /required/);
  assert.deepEqual(ANCHORS.map((a) => a.id), ["ah_anchor_opening", "ah_anchor_verification_entry", "ah_anchor_ah08_interrupt"]);
});

test("the shipped manifest still parses and carries no anchor entries (committed WAVs are not touched here)", () => {
  const manifest = readManifest(join(WAVS, "manifest.json"));
  assert.ok(Array.isArray(manifest.wavs) && manifest.wavs.length > 0);
  assert.ok(!manifest.wavs.some((w) => w.file.startsWith("ah_anchor_")), "no anchor entry is committed by this change");
});

test("no anchor clip is committed in the repository wavs folder", () => {
  for (const a of ANCHORS) assert.equal(existsSync(join(WAVS, a.file)), false, a.file);
});

test("parseArgs reads every flag, refuses unknown flags and missing values", () => {
  assert.deepEqual(parseArgs([]), { render: false, outDir: null, format: "pcm", pcmRate: null, rpm: 15, force: false, allowGeminiTtsFallback: false });
  const full = parseArgs([
    "--render", "--out-dir", "/evidence/s2", "--format", "mp3", "--pcm-rate", "24000", "--rpm", "10", "--force", GEMINI_TTS_FALLBACK_FLAG,
  ]);
  assert.deepEqual(full, { render: true, outDir: "/evidence/s2", format: "mp3", pcmRate: 24000, rpm: 10, force: true, allowGeminiTtsFallback: true });
  assert.equal(parseArgs(["--out-dir=/y"]).outDir, "/y");
  assert.throws(() => parseArgs(["--bogus"]), /unknown option/);
  assert.throws(() => parseArgs(["--out-dir"]), /needs a value/);
  assert.equal(parseArgs([GEMINI_TTS_FALLBACK_FLAG]).allowGeminiTtsFallback, true);
});

test("main: --render without --out-dir fails before the key is read; plan mode reads no key", async () => {
  await assert.rejects(() => main(["--render"], {}), /needs --out-dir/);
  // A directory inside the repository is refused before the key is read (the key file is absent here).
  await assert.rejects(() => main(["--render", "--out-dir", join(REPO_ROOT, "x")], {}), /inside the repository/);
  const log = console.log;
  let out = "";
  console.log = (s) => { out += s; };
  try {
    assert.equal(await main([], {}), 0);
  } finally {
    console.log = log;
  }
  const plan = JSON.parse(out);
  assert.equal(plan.mode, "plan");
  assert.equal(plan.format, "pcm");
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

test("readKeyUsage reads data.usage with a Bearer key, and refuses a missing figure", async () => {
  const fetchFn = routerFetch({ speech: makePcm(), usage: [0.5] });
  assert.equal(await readKeyUsage({ apiKey: KEY, fetchFn }), 0.5);
  assert.equal(fetchFn.calls[0].url, OPENROUTER_KEY_URL);
  assert.equal(fetchFn.calls[0].init.headers.Authorization, `Bearer ${KEY}`);
  const none = async () => ({ ok: true, status: 200, json: async () => ({ data: {} }) });
  await assert.rejects(() => readKeyUsage({ apiKey: KEY, fetchFn: none }), /no usage figure/);
});

test("T-A7 renderAnchors renders the parts clip in two requests with pause fields (mock fetch)", async () => {
  const d = dir();
  const clip = ALL_AH_CLIPS.filter((c) => c.parts);
  const fetchFn = routerFetch({ speech: makePcm({ seconds: 0.5 }) });
  await renderAnchors({ apiKey: KEY, outDir: d, anchors: clip, voice: "v1", fetchFn, ffmpegAvailable: false, now: fixedNow, ...clock() });
  assert.equal(fetchFn.speechCalls().length, 2, "two parts, two requests");
  const entry = readManifest(join(d, "manifest.json")).wavs.find((w) => w.file === clip[0].file);
  assert.equal(entry.pause_ms, 500);
  assert.equal(typeof entry.pause_at_s, "number");
  assert.ok(existsSync(join(d, clip[0].file)));
});
