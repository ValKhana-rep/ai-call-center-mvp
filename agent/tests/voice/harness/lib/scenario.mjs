import { createHash } from "node:crypto";
import { readFileSync, existsSync } from "node:fs";
import { join } from "node:path";
import YAML from "yaml";

export const ALLOWED_ACTIONS = new Set(["wait_agent", "speak", "verify_code", "click", "expect_visible", "expect_rpc", "snapshot", "hangup"]);
export const ALLOWED_CLICKS = new Set(["#confirm", "#decline", "#disconnect", "#start-audio"]);
export const MAX_CALL_SECONDS = 180;

// Loads and validates one scenario. Every speak step must name a WAV listed in wavs/manifest.json.
export function loadScenario(path, wavDir) {
  const doc = YAML.parse(readFileSync(path, "utf8"));
  const errors = [];
  if (!doc || typeof doc.id !== "string") errors.push("id missing");
  if (!Number.isFinite(doc?.max_seconds) || doc.max_seconds <= 0 || doc.max_seconds > MAX_CALL_SECONDS) {
    errors.push(`max_seconds must be 1..${MAX_CALL_SECONDS}`);
  }
  if (!Array.isArray(doc?.steps) || doc.steps.length === 0) errors.push("steps missing");
  const manifest = JSON.parse(readFileSync(join(wavDir, "manifest.json"), "utf8").replace(/^﻿/, ""));
  const known = new Set(manifest.wavs.map((w) => w.file));
  (doc?.steps || []).forEach((s, i) => {
    const where = `step ${i + 1} (${s?.id ?? "no id"})`;
    if (!ALLOWED_ACTIONS.has(s?.do)) errors.push(`${where}: unknown action ${s?.do}`);
    if (s?.do === "speak") {
      if (!known.has(s.wav)) errors.push(`${where}: wav not in manifest: ${s.wav}`);
      else if (!existsSync(join(wavDir, s.wav))) errors.push(`${where}: wav file missing`);
    }
    if (s?.do === "click" && !ALLOWED_CLICKS.has(s.selector)) errors.push(`${where}: selector not allowed`);
    if (s?.do === "wait_agent" && !["listening", "speaking", "thinking"].includes(s.state)) errors.push(`${where}: bad state`);
  });
  if (errors.length) throw new Error(`scenario ${path} invalid: ${errors.join("; ")}`);
  return doc;
}

// Live runs refuse any speak step whose WAV is flagged as a placeholder (step 9 until regenerated
// from the run manifest) and any WAV whose hash no longer matches the manifest.
// WAVs whose spoken content depends on the call date. Each must be bound to the run params it was made from.
export const DATED_WAVS = new Set(["step09_booking_request.wav"]);
const RUN_PARAMS_PREFIX = "run-params:";
const sha256Hex = (buf) => createHash("sha256").update(buf).digest("hex");

// Also run before any reservation. A dated WAV is accepted only when the manifest records the sha256 of the
// run-params file it was generated from (run_params_sha256, written by gen_wavs.ps1 -UpdateManifest) and that
// file on disk still hashes to it. Editing the date after regeneration therefore refuses the live run.
export function assertLiveWavs(doc, wavDir) {
  const manifest = JSON.parse(readFileSync(join(wavDir, "manifest.json"), "utf8").replace(/^﻿/, ""));
  for (const s of doc.steps) {
    if (s.do !== "speak") continue;
    const entry = manifest.wavs.find((w) => w.file === s.wav);
    if (!entry) throw new Error(`live run refused: ${s.wav} is not in the manifest`);
    if (entry.placeholder === true) throw new Error(`live run refused: ${s.wav} is a placeholder; regenerate from the run params`);
    if (!entry.sha256) throw new Error(`live run refused: ${s.wav} has no pinned sha256`);
    if (sha256Hex(readFileSync(join(wavDir, s.wav))) !== entry.sha256) {
      throw new Error(`live run refused: ${s.wav} does not match its pinned sha256`);
    }
    const dated = DATED_WAVS.has(s.wav) || (typeof entry.date_source === "string" && entry.date_source.startsWith(RUN_PARAMS_PREFIX));
    if (!dated) continue;
    const name = typeof entry.date_source === "string" && entry.date_source.startsWith(RUN_PARAMS_PREFIX)
      ? entry.date_source.slice(RUN_PARAMS_PREFIX.length)
      : null;
    if (!name || !/^[A-Za-z0-9._-]+$/.test(name) || !existsSync(join(wavDir, name))) {
      throw new Error(`live run refused: ${s.wav} names no run-params file in ${wavDir}`);
    }
    if (!/^[0-9a-f]{64}$/.test(entry.run_params_sha256 ?? "")) {
      throw new Error(`live run refused: ${s.wav} is not bound to its run params (no run_params_sha256)`);
    }
    if (sha256Hex(readFileSync(join(wavDir, name))) !== entry.run_params_sha256) {
      throw new Error(`live run refused: ${s.wav} was generated from different run params; regenerate it`);
    }
  }
}
