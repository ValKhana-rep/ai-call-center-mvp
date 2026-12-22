import { createHash } from "node:crypto";
import { readFileSync, existsSync } from "node:fs";
import { join } from "node:path";
import YAML from "yaml";
import { AH_CAMPAIGN, LEGACY_CAMPAIGN_ID, LEGACY_MAX_CALL_SECONDS } from "./campaigns.mjs";
import { validateWrenScenario } from "./ah-scenario.mjs";
import { validateContextStep } from "./context.mjs";

export const ALLOWED_ACTIONS = new Set(["wait_agent", "speak", "verify_code", "click", "expect_visible", "expect_rpc", "snapshot", "hangup", "expect_context_used"]);
export const ALLOWED_CLICKS = new Set(["#confirm", "#decline", "#disconnect", "#start-audio"]);
// Legacy (acc-voice-phase1) ceiling. Kept for the archived campaign and its tests.
export const MAX_CALL_SECONDS = LEGACY_MAX_CALL_SECONDS;

// Per-scenario call cap range (seconds). A scenario that names campaign acc-ah-protocol carries its own
// 6-10 minute cap (PACKET section 3.2); every other scenario keeps the legacy 1-180 second range.
export function maxCallSecondsRange(doc) {
  if (doc && doc.campaign === AH_CAMPAIGN.id) return [AH_CAMPAIGN.minCallSeconds, AH_CAMPAIGN.maxCallSeconds];
  return [1, MAX_CALL_SECONDS];
}

// Loads and validates one scenario. Every speak step must name a WAV listed in wavs/manifest.json.
export function loadScenario(path, wavDir) {
  const doc = YAML.parse(readFileSync(path, "utf8"));
  // ui: wren (S2-8) scenarios have their own format and rules; the legacy path below is unchanged.
  if (doc?.ui === "wren") return validateWrenScenario(doc, wavDir);
  const errors = [];
  if (!doc || typeof doc.id !== "string") errors.push("id missing");
  const campaigns = new Set([LEGACY_CAMPAIGN_ID, AH_CAMPAIGN.id]);
  if (doc?.campaign !== undefined && !campaigns.has(doc.campaign)) errors.push(`campaign ${doc.campaign} is not a known campaign`);
  const [minSeconds, maxSeconds] = maxCallSecondsRange(doc);
  if (!Number.isInteger(doc?.max_seconds) || doc.max_seconds < minSeconds || doc.max_seconds > maxSeconds) {
    errors.push(`max_seconds must be ${minSeconds}..${maxSeconds}`);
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
    if (s?.do === "expect_context_used") for (const e of validateContextStep(s)) errors.push(`${where}: ${e}`);
    if (s?.do === "click" && !ALLOWED_CLICKS.has(s.selector)) errors.push(`${where}: selector not allowed`);
    if (s?.min_gap_from !== undefined) {
      // The click must wait for a spoken utterance that ran earlier in the same scenario (ordering proof, X-10).
      const earlier = (doc?.steps || []).slice(0, i).some((p) => p?.id === s.min_gap_from && p?.do === "speak");
      if (s?.do !== "click") errors.push(`${where}: min_gap_from is only for click steps`);
      else if (!earlier) errors.push(`${where}: min_gap_from ${s.min_gap_from} must name an earlier speak step`);
    }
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
// The bound weekday_date must also sit inside the booking window at the time of the live run: a hash that
// still matches does not keep an old date alive (see assertBookingWindow). `now` is injectable for the tests.
export function assertLiveWavs(doc, wavDir, now = new Date()) {
  // A folder without manifest.json has no entries, so every speak step is refused below (fail closed).
  const manifestPath = join(wavDir, "manifest.json");
  const manifest = existsSync(manifestPath)
    ? JSON.parse(readFileSync(manifestPath, "utf8").replace(/^﻿/, ""))
    : { wavs: [] };
  for (const s of doc.steps) {
    // speak_over (ui: wren) plays a WAV too: the same live gate applies (S2-8 section 4.2).
    if (s.do !== "speak" && s.do !== "speak_over") continue;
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
    const paramsText = readFileSync(join(wavDir, name), "utf8").replace(/^﻿/, "");
    if (sha256Hex(readFileSync(join(wavDir, name))) !== entry.run_params_sha256) {
      throw new Error(`live run refused: ${s.wav} was generated from different run params; regenerate it`);
    }
    let params;
    try { params = JSON.parse(paramsText); } catch { throw new Error(`live run refused: ${s.wav} run params are not valid JSON`); }
    assertBookingWindow(params?.weekday_date, now);
  }
}

// The booking window the step 9 WAV is generated for: 1 to 14 calendar days ahead of today, counted in the
// harness's time zone (America/Jamaica, the same zone the caller browser uses). gen_wavs.ps1 enforces the same
// window when it writes the WAV; this check repeats it at live preflight so an old WAV cannot go out unchanged.
export const BOOKING_WINDOW = Object.freeze({ minDaysAhead: 1, maxDaysAhead: 14, timeZone: "America/Jamaica" });
const DAY_MS = 86400000;

export function assertBookingWindow(weekdayDate, now = new Date()) {
  const valid = typeof weekdayDate === "string"
    && /^\d{4}-\d{2}-\d{2}$/.test(weekdayDate)
    && new Date(`${weekdayDate}T00:00:00Z`).toISOString().slice(0, 10) === weekdayDate;
  if (!valid) throw new Error("live run refused: step 9 run params carry no valid weekday_date");
  // A weekend is refused, as gen_wavs.ps1 refuses it when it writes the WAV (the calendar date's weekday).
  const weekday = new Date(`${weekdayDate}T00:00:00Z`).getUTCDay();
  if (weekday === 0 || weekday === 6) {
    throw new Error("live run refused: step 9 weekday_date is a weekend day; the booking must fall on a weekday");
  }
  const today = new Intl.DateTimeFormat("en-CA", {
    timeZone: BOOKING_WINDOW.timeZone, year: "numeric", month: "2-digit", day: "2-digit",
  }).format(now);
  const ahead = Math.round((Date.parse(`${weekdayDate}T00:00:00Z`) - Date.parse(`${today}T00:00:00Z`)) / DAY_MS);
  if (ahead < BOOKING_WINDOW.minDaysAhead || ahead > BOOKING_WINDOW.maxDaysAhead) {
    throw new Error(
      `live run refused: step 9 weekday_date is outside the ${BOOKING_WINDOW.maxDaysAhead}-day booking window `
      + `(${BOOKING_WINDOW.minDaysAhead} to ${BOOKING_WINDOW.maxDaysAhead} days ahead of today)`,
    );
  }
}
