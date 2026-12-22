import { createHash } from "node:crypto";
import { readFileSync, existsSync } from "node:fs";
import { join } from "node:path";
import YAML from "yaml";
import { validateWrenScenario } from "./ah-scenario.mjs";

// Loads and validates one scenario. Only ui: wren scenarios (AH-01..AH-08, campaign acc-ah-protocol) run: the
// legacy call1-8 format and its page were retired in S2-10b, so any other document is refused here.
export function loadScenario(path, wavDir) {
  const doc = YAML.parse(readFileSync(path, "utf8"));
  if (doc?.ui === "wren") return validateWrenScenario(doc, wavDir);
  throw new Error(`scenario ${path} invalid: legacy scenarios are retired; only ui: wren (AH-01..AH-08) runs`);
}

// The WAV folder's manifest.json is written by agent/tests/voice/wavs/gen_wavs.mjs: renderAnchors
// (--render --out-dir, a folder outside the repository) writes the evidence manifest with a pinned sha256 per clip;
// writePlaceholders writes a placeholder manifest (placeholder: true) for the hermetic tests only. The committed
// wavs/manifest.json stays empty. assertLiveWavs (below) validates it before a live run: every speak and speak_over
// clip needs an entry, an entry flagged placeholder is refused, and the file must match its pinned sha256.
// WAVs whose spoken content depends on the call date. Each must be bound to the run params it was made from.
export const DATED_WAVS = new Set(["step09_booking_request.wav"]);
const RUN_PARAMS_PREFIX = "run-params:";
const sha256Hex = (buf) => createHash("sha256").update(buf).digest("hex");

// Also run before any reservation. A dated WAV is accepted only when the manifest records the sha256 of the
// run-params file it was generated from (run_params_sha256; nothing in this repo writes it today, so a dated WAV
// without it is refused) and that file on disk still hashes to it. Editing the date after regeneration therefore refuses the live run.
// The bound weekday_date must also sit inside the booking window at the time of the live run: a hash that
// still matches does not keep an old date alive (see assertBookingWindow). `now` is injectable for the tests.
export function assertLiveWavs(doc, wavDir, now = new Date()) {
  const manifest = JSON.parse(readFileSync(join(wavDir, "manifest.json"), "utf8").replace(/^﻿/, ""));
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

// The booking window a dated WAV is generated for: 1 to 14 calendar days ahead of today, counted in the
// harness's time zone (America/Jamaica, the same zone the caller browser uses). A dated-clip generator (none in this repo
// today) must enforce the same window when it writes the WAV; this check repeats it at live preflight so an old WAV cannot go out unchanged.
export const BOOKING_WINDOW = Object.freeze({ minDaysAhead: 1, maxDaysAhead: 14, timeZone: "America/Jamaica" });
const DAY_MS = 86400000;

export function assertBookingWindow(weekdayDate, now = new Date()) {
  const valid = typeof weekdayDate === "string"
    && /^\d{4}-\d{2}-\d{2}$/.test(weekdayDate)
    && new Date(`${weekdayDate}T00:00:00Z`).toISOString().slice(0, 10) === weekdayDate;
  if (!valid) throw new Error("live run refused: step 9 run params carry no valid weekday_date");
  // A weekend is refused, as a dated-clip generator must refuse it (the calendar date's weekday).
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
