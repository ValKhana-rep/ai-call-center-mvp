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
export function assertLiveWavs(doc, wavDir) {
  const manifest = JSON.parse(readFileSync(join(wavDir, "manifest.json"), "utf8").replace(/^﻿/, ""));
  for (const s of doc.steps) {
    if (s.do !== "speak") continue;
    const entry = manifest.wavs.find((w) => w.file === s.wav);
    if (entry.placeholder === true) throw new Error(`live run refused: ${s.wav} is a placeholder; regenerate from the run manifest`);
    if (!entry.sha256) throw new Error(`live run refused: ${s.wav} has no pinned sha256`);
    const actual = createHash("sha256").update(readFileSync(join(wavDir, s.wav))).digest("hex");
    if (actual !== entry.sha256) throw new Error(`live run refused: ${s.wav} does not match its pinned sha256`);
  }
}
