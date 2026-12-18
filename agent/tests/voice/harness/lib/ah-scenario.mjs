// AH scenario format (S2-8, ui: wren). Pure validation and binding checks; no I/O except the manifest read.
// The Wren/Desk runtime lives in run-call.mjs and ah-steps.mjs. loadScenario delegates here for ui: "wren".
import { readFileSync, existsSync } from "node:fs";
import { join } from "node:path";
import { AH_CAMPAIGN } from "./campaigns.mjs";

export const WREN_ID_RE = /^AH-0[1-8]$/;
// Legacy actions are refused in ui: wren scenarios (the generic click is not offered).
export const LEGACY_WREN_REFUSED = Object.freeze(["wait_agent", "click", "expect_visible", "expect_rpc"]);
export const AH_ACTIONS = new Set([
  "speak", "speak_over", "verify_code", "confirm", "expect_state", "staff_open", "staff_join",
  "staff_hold", "staff_resume", "staff_return_to_ai", "staff_hangup", "snapshot", "wait_ended", "hangup",
]);
const STAFF_OP = Object.freeze({
  staff_join: "join", staff_hold: "hold", staff_resume: "resume", staff_return_to_ai: "return_to_ai", staff_hangup: "hang_up",
});
const EXPECT_FIELDS = Object.freeze(["state", "hold", "floor", "notice"]);
const LABEL_RE = /^[a-z0-9-]{1,40}$/;

export function maxSecondsFor(id) {
  return ["AH-05", "AH-06", "AH-08"].includes(id) ? 480 : id === "AH-07" ? 540 : 360;
}

function isInt(v, min, max) { return Number.isInteger(v) && v >= min && v <= max; }

export function validateWrenScenario(doc, wavDir) {
  const errors = [];
  const rule = (ok, msg) => { if (!ok) errors.push(msg); };
  rule(typeof doc.id === "string" && WREN_ID_RE.test(doc.id), "id must be AH-01..AH-08");
  rule(doc.campaign === AH_CAMPAIGN.id, `campaign must be ${AH_CAMPAIGN.id}`);
  rule(doc.ui === "wren", "ui must be wren");
  rule(doc.room_prefix === undefined, "room_prefix is not allowed for ui: wren");
  rule(doc.identity === undefined, "identity is not allowed for ui: wren");
  if (WREN_ID_RE.test(doc.id ?? "")) {
    rule(doc.max_seconds === maxSecondsFor(doc.id), `max_seconds for ${doc.id} must be ${maxSecondsFor(doc.id)}`);
  }
  for (const f of ["objective", "persona"]) {
    rule(typeof doc[f] === "string" && doc[f].trim().length > 0 && doc[f].length <= 200, `${f} must be 1..200 characters`);
  }
  const chat = doc.chat ?? [];
  rule(Array.isArray(chat) && chat.length <= 2, "chat must be a list of 0..2 strings");
  if (Array.isArray(chat)) {
    chat.forEach((m, i) => {
      rule(typeof m === "string" && m.length >= 1 && m.length <= 300 && !/\d{3}/.test(m), `chat ${i + 1} must be 1..300 characters with no 3-digit run`);
    });
  }
  const manifestPath = join(wavDir, "manifest.json");
  const known = existsSync(manifestPath)
    ? new Set(JSON.parse(readFileSync(manifestPath, "utf8").replace(/^﻿/, "")).wavs.map((w) => w.file))
    : new Set();
  rule(Array.isArray(doc.steps) && doc.steps.length > 0, "steps missing");
  (Array.isArray(doc.steps) ? doc.steps : []).forEach((s, i) => {
    const where = `step ${i + 1} (${s?.do ?? "no do"})`;
    if (LEGACY_WREN_REFUSED.includes(s?.do)) { errors.push(`${where}: legacy action ${s.do} is refused in ui: wren`); return; }
    if (!AH_ACTIONS.has(s?.do)) { errors.push(`${where}: unknown action ${s?.do}`); return; }
    if (s.do === "speak" || s.do === "speak_over") {
      rule(typeof s.wav === "string" && known.has(s.wav) && existsSync(join(wavDir, s.wav)), `${where}: wav not in manifest or missing: ${s.wav}`);
    }
    if (s.do === "speak_over") {
      const onset = s.onset_delay_ms ?? 400;
      rule(isInt(onset, 0, 1500), `${where}: onset_delay_ms must be 0..1500`);
      rule(s.timeout_s === undefined || isInt(s.timeout_s, 1, 300), `${where}: timeout_s must be 1..300`);
    }
    if (s.do === "verify_code") {
      rule(s.wrong_first === undefined || typeof s.wrong_first === "boolean", `${where}: wrong_first must be a boolean`);
      rule(Object.keys(s).every((k) => ["do", "wrong_first"].includes(k)), `${where}: unknown field`);
    }
    if (s.do === "confirm") rule(s.answer === "yes" || s.answer === "no", `${where}: answer must be yes or no`);
    if (s.do === "expect_state") {
      rule(s.target === "guest" || s.target === "staff", `${where}: target must be guest or staff`);
      rule(EXPECT_FIELDS.some((f) => s[f] !== undefined), `${where}: needs one of state, hold, floor, notice`);
      rule(s.timeout_s === undefined || isInt(s.timeout_s, 1, 300), `${where}: timeout_s must be 1..300`);
    }
    if (s.do === "staff_open") rule(s.timeout_s === undefined || isInt(s.timeout_s, 1, 300), `${where}: timeout_s must be 1..300`);
    if (s.do === "staff_join") rule(s.max_claim_s === undefined || isInt(s.max_claim_s, 1, 25), `${where}: max_claim_s must be 1..25`);
    if (s.do === "snapshot") rule(typeof s.label === "string" && LABEL_RE.test(s.label), `${where}: label must match ${LABEL_RE}`);
    if (s.do === "wait_ended") rule(s.timeout_s === undefined || isInt(s.timeout_s, 1, 300), `${where}: timeout_s must be 1..300`);
  });
  if (errors.length) throw new Error(`scenario ${doc.id ?? "(no id)"} invalid: ${errors.join("; ")}`);
  return doc;
}

// Binding to expected-records.json (S2-8 section 2.3). Pure; the node test calls it with the real JSON.
export function checkAhBinding(doc, expected) {
  const errors = [];
  const sc = expected.scenarios.find((s) => s.id === doc.id);
  if (!sc) return [`no expected scenario ${doc.id}`];
  const steps = doc.steps;
  const staffOps = steps.filter((s) => s.do in STAFF_OP).map((s) => STAFF_OP[s.do]);
  if (JSON.stringify(staffOps) !== JSON.stringify(sc.staff_actions)) errors.push(`staff steps ${staffOps} != staff_actions ${sc.staff_actions}`);
  const opens = steps.filter((s) => s.do === "staff_open").length;
  const firstJoin = steps.findIndex((s) => s.do === "staff_join");
  if (firstJoin >= 0) {
    if (opens !== 1) errors.push("a scenario with staff steps needs exactly one staff_open");
    if (steps.findIndex((s) => s.do === "staff_open") > firstJoin) errors.push("staff_open must precede staff_join");
  } else if (opens !== 0) errors.push("staff_open without staff_join");
  const verifies = steps.filter((s) => s.do === "verify_code");
  if (sc.fixture.verified !== (verifies.length === 1)) errors.push("verify_code present exactly when verified");
  if (verifies.length === 1 && Boolean(verifies[0].wrong_first) !== Boolean(sc.fixture.wrong_code_first)) errors.push("wrong_first must match wrong_code_first");
  const overs = steps.filter((s) => s.do === "speak_over").length;
  if ((overs === 1) !== Boolean(sc.fixture.barge_in)) errors.push("speak_over exactly when barge_in");
  const last = steps.slice(-2).map((s) => s.do);
  if (sc.end_reason === "staff_hangup") {
    if (last[0] !== "staff_hangup" || last[1] !== "wait_ended") errors.push("staff_hangup end needs staff_hangup, wait_ended");
  } else if (sc.end_reason === "guest_hangup") {
    if (steps[steps.length - 1].do !== "hangup") errors.push("guest_hangup end needs a final hangup");
  }
  if (sc.fixture.request_type === "warm_transfer") {
    const expectIdx = steps.findIndex((s) => s.do === "expect_state" && s.target === "guest" && s.state === "initial_hold");
    const openIdx = steps.findIndex((s) => s.do === "staff_open");
    if (expectIdx < 0) errors.push("warm transfer needs a guest initial_hold expectation");
    else if (openIdx >= 0 && expectIdx > openIdx) errors.push("guest initial_hold must precede staff_open");
  }
  if (doc.id === "AH-07") {
    if (staffOps.length) errors.push("AH-07 has no staff step");
    const seq = steps.filter((s) => s.do === "expect_state" && s.target === "guest").map((s) => s.state);
    const want = ["initial_hold", "ai_recovery", "ai_active"];
    const at = seq.indexOf("initial_hold");
    if (at < 0 || seq.slice(at, at + 3).join() !== want.join()) errors.push("AH-07 needs initial_hold, ai_recovery, ai_active in order");
    const rec = steps.find((s) => s.do === "expect_state" && s.state === "ai_recovery");
    if (!rec || rec.timeout_s !== 200) errors.push("AH-07 ai_recovery timeout must be 200");
  }
  return errors;
}

// Spoken clips with a pause of 400..600 ms must appear in at least one scenario (checked across the set).
export function hasMidClausePauseClip(scenarios, clipPauseMs) {
  return scenarios.some((doc) => doc.steps.some((s) => (s.do === "speak" || s.do === "speak_over") && isInt(clipPauseMs(s.wav), 400, 600)));
}
