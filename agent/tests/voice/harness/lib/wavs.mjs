import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";

// Minimal RIFF/WAVE reader: sample rate, channels, bits and duration, plus a SHA-256 of the file.
export function describeWav(path) {
  return describeWavBytes(readFileSync(path), path);
}

// The same reader over bytes already in memory. `label` appears only in error messages.
export function describeWavBytes(buf, label = "<buffer>") {
  if (buf.toString("ascii", 0, 4) !== "RIFF" || buf.toString("ascii", 8, 12) !== "WAVE") {
    throw new Error(`not a RIFF/WAVE file: ${label}`);
  }
  let off = 12;
  let fmt = null;
  let dataBytes = 0;
  while (off + 8 <= buf.length) {
    const id = buf.toString("ascii", off, off + 4);
    const size = buf.readUInt32LE(off + 4);
    if (id === "fmt ") {
      fmt = {
        format: buf.readUInt16LE(off + 8),
        channels: buf.readUInt16LE(off + 10),
        sampleRate: buf.readUInt32LE(off + 12),
        bits: buf.readUInt16LE(off + 22),
      };
    } else if (id === "data") {
      dataBytes = size;
    }
    off += 8 + size + (size % 2);
  }
  if (!fmt) throw new Error(`no fmt chunk: ${label}`);
  const bytesPerSecond = fmt.sampleRate * fmt.channels * (fmt.bits / 8);
  return {
    sha256: createHash("sha256").update(buf).digest("hex"),
    sampleRate: fmt.sampleRate,
    channels: fmt.channels,
    bits: fmt.bits,
    durationS: Number((dataBytes / bytesPerSecond).toFixed(2)),
    base64: buf.toString("base64"),
  };
}

// Peak amplitude (0..1) of a 16-bit PCM WAV, read from the data chunk.
export function peakOf16(path) {
  const buf = readFileSync(path);
  let off = 12; let bits = 16; let dataOff = -1; let dataLen = 0;
  while (off + 8 <= buf.length) {
    const id = buf.toString("ascii", off, off + 4);
    const size = buf.readUInt32LE(off + 4);
    if (id === "fmt ") bits = buf.readUInt16LE(off + 22);
    if (id === "data") { dataOff = off + 8; dataLen = size; break; }
    off += 8 + size + (size % 2);
  }
  if (dataOff < 0 || bits !== 16) throw new Error(`unsupported WAV for peak: ${path}`);
  let peak = 0;
  for (let i = dataOff; i + 1 < dataOff + dataLen; i += 2) {
    const v = Math.abs(buf.readInt16LE(i)) / 32768;
    if (v > peak) peak = v;
  }
  return Number(peak.toFixed(3));
}
