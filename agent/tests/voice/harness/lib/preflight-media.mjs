// P-10 media probe (offline half). Writes a known audio signal to disk, reads it back from that file, and checks that
// the path is audible. A silent control file must classify as silent, which proves the detector can tell the two apart.
// Shape follows client-sdk-js ConnectionCheck (check status, name, logs; a probe that reports its own evidence), but
// this is plain Node with no browser, no ffmpeg and no network. The live recorder check runs on the Hub.
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

export const PROBE_SAMPLE_RATE = 16000;
export const PROBE_SECONDS = 20;
export const PROBE_WINDOW_MS = 100;
export const PROBE_BEEPS = Object.freeze([
  { startS: 1.5, durS: 0.4, hz: 440 },
  { startS: 4.0, durS: 0.4, hz: 660 },
  { startS: 8.0, durS: 0.4, hz: 880 },
  { startS: 12.5, durS: 0.4, hz: 550 },
  { startS: 16.0, durS: 0.4, hz: 770 },
]);
// A window whose RMS reaches this level counts as sound. The beeps sit far above it; silence is exactly zero.
export const SILENCE_WINDOW_RMS = 0.01;
export const SILENCE_PEAK = 0.01;
// At least this share of the windows must carry sound for the path to count as audible.
export const MIN_ACTIVE_FRACTION = 0.02;
export const DURATION_TOLERANCE_S = 1;
export const PROBE_FILES = Object.freeze({ media: "p10/probe-media.wav", control: "p10/probe-control-silent.wav" });

const round3 = (v) => Math.round(v * 1000) / 1000;

// Encodes mono 16-bit PCM WAV bytes from an Int16Array.
export function encodePcm16Wav(samples, sampleRate) {
  const dataBytes = samples.length * 2;
  const buf = Buffer.alloc(44 + dataBytes);
  buf.write("RIFF", 0, "ascii");
  buf.writeUInt32LE(36 + dataBytes, 4);
  buf.write("WAVE", 8, "ascii");
  buf.write("fmt ", 12, "ascii");
  buf.writeUInt32LE(16, 16);
  buf.writeUInt16LE(1, 20); // PCM
  buf.writeUInt16LE(1, 22); // mono
  buf.writeUInt32LE(sampleRate, 24);
  buf.writeUInt32LE(sampleRate * 2, 28);
  buf.writeUInt16LE(2, 32);
  buf.writeUInt16LE(16, 34);
  buf.write("data", 36, "ascii");
  buf.writeUInt32LE(dataBytes, 40);
  for (let i = 0; i < samples.length; i++) buf.writeInt16LE(samples[i], 44 + i * 2);
  return buf;
}

// Reads 16-bit PCM WAV bytes. Anything else is refused, so the probe never guesses a format.
export function parsePcm16Wav(buf) {
  if (buf.length < 12 || buf.toString("ascii", 0, 4) !== "RIFF" || buf.toString("ascii", 8, 12) !== "WAVE") {
    throw new Error("not a RIFF/WAVE file");
  }
  let off = 12;
  let fmt = null;
  let data = null;
  while (off + 8 <= buf.length) {
    const id = buf.toString("ascii", off, off + 4);
    const size = buf.readUInt32LE(off + 4);
    const body = off + 8;
    if (id === "fmt ") {
      fmt = {
        format: buf.readUInt16LE(body),
        channels: buf.readUInt16LE(body + 2),
        sampleRate: buf.readUInt32LE(body + 4),
        bits: buf.readUInt16LE(body + 14),
      };
    } else if (id === "data") {
      data = { start: body, length: Math.min(size, buf.length - body) };
    }
    off = body + size + (size % 2);
  }
  if (!fmt || !data) throw new Error("WAV has no fmt or data chunk");
  if (fmt.format !== 1 || fmt.bits !== 16) throw new Error("only 16-bit PCM WAV is supported");
  const n = Math.floor(data.length / 2);
  const samples = new Int16Array(n);
  for (let i = 0; i < n; i++) samples[i] = buf.readInt16LE(data.start + i * 2);
  return { sampleRate: fmt.sampleRate, channels: fmt.channels, samples };
}

// Peak, RMS, duration and the windows that carry sound. `onsets` counts silence-to-sound transitions (one per beep).
export function audioStats(samples, sampleRate, { windowMs = PROBE_WINDOW_MS } = {}) {
  const win = Math.max(1, Math.round((sampleRate * windowMs) / 1000));
  let peak = 0;
  let sumSq = 0;
  for (let i = 0; i < samples.length; i++) {
    const v = samples[i] / 32768;
    const a = Math.abs(v);
    if (a > peak) peak = a;
    sumSq += v * v;
  }
  const windows = Math.floor(samples.length / win);
  let active = 0;
  let onsets = 0;
  let prev = false;
  for (let w = 0; w < windows; w++) {
    let ss = 0;
    for (let i = w * win; i < (w + 1) * win; i++) {
      const v = samples[i] / 32768;
      ss += v * v;
    }
    const on = Math.sqrt(ss / win) >= SILENCE_WINDOW_RMS;
    if (on) active++;
    if (on && !prev) onsets++;
    prev = on;
  }
  return {
    durationS: round3(samples.length / sampleRate),
    peak: round3(peak),
    rms: round3(Math.sqrt(sumSq / Math.max(1, samples.length))),
    windows,
    activeFraction: windows > 0 ? round3(active / windows) : 0,
    onsets,
  };
}

// AUDIBLE only when the path carries a real peak and enough sound windows. Anything else is SILENT.
export function classifyAudio(stats) {
  return stats.peak >= SILENCE_PEAK && stats.activeFraction >= MIN_ACTIVE_FRACTION ? "AUDIBLE" : "SILENT";
}

// Deterministic probe signal: a sine burst per schedule entry, silence elsewhere.
export function buildProbeSignal({ sampleRate = PROBE_SAMPLE_RATE, seconds = PROBE_SECONDS, beeps = PROBE_BEEPS } = {}) {
  const n = Math.round(sampleRate * seconds);
  const out = new Int16Array(n);
  for (const b of beeps) {
    const s0 = Math.round(b.startS * sampleRate);
    const s1 = Math.min(n, Math.round((b.startS + b.durS) * sampleRate));
    for (let i = s0; i < s1; i++) {
      out[i] = Math.round(0.5 * 32767 * Math.sin((2 * Math.PI * b.hz * (i - s0)) / sampleRate));
    }
  }
  return out;
}

// Writes the media file and the silent control, reads both back from disk and classifies them.
// `mediaSamples` replaces the media signal; a silent array simulates a recorder path that captured nothing.
export function runMediaProbe({ dir, mediaSamples = null, sampleRate = PROBE_SAMPLE_RATE, seconds = PROBE_SECONDS } = {}) {
  if (typeof dir !== "string" || dir.length === 0) throw new Error("probe folder is required");
  mkdirSync(join(dir, "p10"), { recursive: true });
  const media = mediaSamples ?? buildProbeSignal({ sampleRate, seconds });
  const control = new Int16Array(Math.round(sampleRate * seconds));
  writeFileSync(join(dir, PROBE_FILES.media), encodePcm16Wav(media, sampleRate));
  writeFileSync(join(dir, PROBE_FILES.control), encodePcm16Wav(control, sampleRate));
  const m = parsePcm16Wav(readFileSync(join(dir, PROBE_FILES.media)));
  const c = parsePcm16Wav(readFileSync(join(dir, PROBE_FILES.control)));
  const ms = audioStats(m.samples, m.sampleRate);
  const cs = audioStats(c.samples, c.sampleRate);
  const mediaClass = classifyAudio(ms);
  const controlClass = classifyAudio(cs);
  const durationOk = Math.abs(ms.durationS - seconds) <= DURATION_TOLERANCE_S;
  const onsetsOk = ms.onsets === PROBE_BEEPS.length;
  const pass = mediaClass === "AUDIBLE" && onsetsOk && durationOk && controlClass === "SILENT";
  return {
    pass,
    media: { ...ms, class: mediaClass, expectedOnsets: PROBE_BEEPS.length, onsetsOk, durationOk },
    control: { ...cs, class: controlClass },
    files: { ...PROBE_FILES },
  };
}
