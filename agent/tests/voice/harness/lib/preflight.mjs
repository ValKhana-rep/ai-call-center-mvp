// Preflight for the acc-ah-protocol campaign (PACKET 4.2 P-01..P-14) plus the budget and ledger checks (B-rows).
// Every row must be PASS before any live dispatch. Offline rows are computed here. Rows that need live services
// (Hub, Preview, LiveKit, Gemini, CI) take an evidence entry recorded by the run: { pass: true, evidence: "<relative path>" }
// and a missing entry is a FAIL. Nothing in this module reads or prints a secret value: key checks report NAMES only.
import { existsSync, mkdtempSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { isAbsolute, join, resolve, sep } from "node:path";
import * as callerModels from "./caller-models.mjs";
import { AH_CAMPAIGN, roundUsd } from "./campaigns.mjs";
import {
  assertAhLedgerShape, ahWorstCase, finalizeAhReservation, haltPathFor, readCounter, reserveAhCall, summarizeAhLedger, DONE,
} from "./counter.mjs";
import { runMediaProbe, PROBE_SECONDS } from "./preflight-media.mjs";

export const REPORT_SCHEMA = "acc-ah-preflight/1";

// Fixed model IDs of the 2026-12-18 owner choice (TESTING-PLAN-v2 section 2 and the closing note).
export const TTS_MODEL_ID = "fish-audio/s3-pro:free";
export const STT_MODEL_ID = "fish-audio/transcribe-2-pro:free";
export const BRAIN_MODEL_ID = "nvidia/nemotron-3.5-super-vl:free";
export const EXPECTED_MODELS = Object.freeze({ tts: TTS_MODEL_ID, stt: STT_MODEL_ID, brain: BRAIN_MODEL_ID });

// Env NAMES that a dispatch needs. Presence only; values are never read into a report.
export const REQUIRED_KEY_NAMES = Object.freeze([
  "LIVEKIT_URL",
  "LIVEKIT_API_KEY",
  "LIVEKIT_API_SECRET",
  "GOOGLE_API_KEY",
  "ACC_OPENROUTER_KEY_FILE",
  "ACC_VOICE_CALL_COUNTER",
]);

// P-10 reviewer rule (PACKET 4.6): 5 questions; media must score 4 or more, the transcript-only control below 2.
export const P10_QUESTIONS = 5;
export const P10_MEDIA_MIN = 4;
export const P10_CONTROL_MAX_EXCLUSIVE = 2;

export const P_ROWS = Object.freeze([
  { id: "P-01", kind: "evidence", title: "HTTPS and microphone on the Wren and Desk origins", pass: "all true" },
  { id: "P-02", kind: "evidence", title: "Guest and staff join without agent dispatch; three tracks recorded", pass: "both join; recordings valid" },
  { id: "P-03", kind: "evidence", title: "Gemini Live worker handshake (key name only)", pass: "handshake OK; no stop rule" },
  { id: "P-04", kind: "evidence", title: "Guest UI test IDs and chip (closed and open widget)", pass: "all present" },
  { id: "P-05", kind: "evidence", title: "Staff escalation toast, bell, Desk link, Join, live indicator; no e-mail", pass: "all true" },
  { id: "P-06", kind: "evidence", title: "D-05 account login and least-privilege probe", pass: "pass" },
  { id: "P-07", kind: "evidence", title: "Booking, CRM, Helpdesk snapshot equals baseline; reset dry run", pass: "pass" },
  { id: "P-08", kind: "evidence", title: "10 s capture dry run: three tracks plus video; CSS mask verified", pass: "pass" },
  { id: "P-09", kind: "budget", title: "Pricing captures stored; budget.json worst case within the cap", pass: "pass" },
  { id: "P-10", kind: "media", title: "Reviewer direct-media proof (media 4/5 or better, control below 2/5)", pass: "4/5 or better on media, below 2/5 on the control" },
  { id: "P-11", kind: "ledger", title: "Ledger: new campaign, calls == history.length, no .lock or .halt, mock reserve and finalize", pass: "OK" },
  { id: "P-12", kind: "evidence", title: "CI full deterministic and mock suite green on the deployed head", pass: "green" },
  { id: "P-13", kind: "evidence", title: "Zero open blockers; Council conditions resolved or waived", pass: "zero" },
  { id: "P-14", kind: "evidence", title: "Frappe 16.65 contract tests and mocked handoff on Preview", pass: "green" },
]);

const plain = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
const result = (id, title, ok, detail, evidence = null) => ({ id, title, status: ok ? "PASS" : "FAIL", detail, evidence });

// ---- evidence rows -------------------------------------------------------------------------------------------

// A relative path inside the run folder that exists as a file. Absolute paths and `..` are refused.
export function validateEvidencePath(rel, root) {
  if (typeof rel !== "string" || rel.trim().length === 0) return { ok: false, reason: "evidence path missing" };
  if (isAbsolute(rel) || /^[A-Za-z]:/.test(rel) || rel.startsWith("/") || rel.startsWith("\\")) {
    return { ok: false, reason: "evidence path must be relative to the run folder" };
  }
  if (rel.split(/[\\/]+/).includes("..")) return { ok: false, reason: "evidence path must not climb out of the run folder" };
  const base = resolve(root);
  const full = resolve(base, rel);
  if (!full.startsWith(base + sep)) return { ok: false, reason: "evidence path leaves the run folder" };
  if (!existsSync(full) || !statSync(full).isFile()) return { ok: false, reason: "evidence file not found" };
  return { ok: true, rel: rel.replaceAll("\\", "/") };
}

// Live or external row. The evidence entry must record pass: true and point at a file that exists in the run folder.
export function checkEvidenceRow(row, entry, evidenceDir) {
  if (entry === undefined) return result(row.id, row.title, false, "no evidence recorded (live row; blocks dispatch)");
  if (!plain(entry) || entry.pass !== true) return result(row.id, row.title, false, "evidence entry does not record pass: true");
  const ev = validateEvidencePath(entry.evidence, evidenceDir);
  if (!ev.ok) return result(row.id, row.title, false, ev.reason);
  if (row.id === "P-13") {
    if (!Number.isInteger(entry.open_blockers) || entry.open_blockers !== 0) {
      return result(row.id, row.title, false, "open_blockers must be the integer 0");
    }
  }
  return result(row.id, row.title, true, "evidence recorded", ev.rel);
}

// P-10: the offline probe must pass AND the reviewer scores must meet the 4/5 media and below-2/5 control rule.
export function evaluateP10Scores(scores) {
  if (!plain(scores)) return { ok: false, reason: "reviewer scores missing" };
  const { media, control } = scores;
  for (const [name, part] of [["media", media], ["control", control]]) {
    if (!plain(part) || !Number.isInteger(part.correct) || part.total !== P10_QUESTIONS) {
      return { ok: false, reason: `${name} scores must be integers out of ${P10_QUESTIONS}` };
    }
    if (part.correct < 0 || part.correct > part.total) return { ok: false, reason: `${name} score out of range` };
  }
  if (media.correct < P10_MEDIA_MIN) return { ok: false, reason: `media scored ${media.correct}/${P10_QUESTIONS}; needs ${P10_MEDIA_MIN} or more` };
  if (control.correct >= P10_CONTROL_MAX_EXCLUSIVE) {
    return { ok: false, reason: `control scored ${control.correct}/${P10_QUESTIONS}; must be below ${P10_CONTROL_MAX_EXCLUSIVE} (the test does not discriminate)` };
  }
  return { ok: true, reason: `media ${media.correct}/${P10_QUESTIONS}, control ${control.correct}/${P10_QUESTIONS}` };
}

export function checkP10(entry, evidenceDir, probe, probeError = null) {
  const row = P_ROWS.find((r) => r.id === "P-10");
  if (!probe || probe.pass !== true) {
    const why = probeError !== null ? `probe error: ${probeError}` : "offline media probe failed (detector cannot tell audible from silent)";
    return result(row.id, row.title, false, why);
  }
  if (entry === undefined) return result(row.id, row.title, false, "no reviewer scores recorded (blocks dispatch)");
  if (!plain(entry)) return result(row.id, row.title, false, "reviewer entry malformed");
  const ev = validateEvidencePath(entry.evidence, evidenceDir);
  if (!ev.ok) return result(row.id, row.title, false, ev.reason);
  const rule = evaluateP10Scores(entry.scores);
  return result(row.id, row.title, rule.ok, rule.ok ? `probe passed; ${rule.reason}` : rule.reason, ev.rel);
}

// P-11: the real ledger is a fresh acc-ah-protocol ledger with no lock and no halt marker; a mock reserve and finalize
// on a temporary copy proves the write path. The temporary folder is removed afterwards.
export function checkLedger(path) {
  const row = P_ROWS.find((r) => r.id === "P-11");
  if (typeof path !== "string" || path.length === 0) return result(row.id, row.title, false, "ledger path not supplied");
  if (!existsSync(path)) return result(row.id, row.title, false, "ledger file does not exist");
  if (existsSync(`${path}.lock`)) return result(row.id, row.title, false, "lock file present");
  if (existsSync(haltPathFor(path))) return result(row.id, row.title, false, "halt marker present");
  let state;
  try {
    state = readCounter(path);
    assertAhLedgerShape(state);
  } catch (err) {
    return result(row.id, row.title, false, `ledger not valid: ${err.message}`);
  }
  if (state.calls !== 0 || state.history.length !== 0) return result(row.id, row.title, false, "ledger is not a new campaign (calls must be 0)");
  const dir = mkdtempSync(join(tmpdir(), "acc-p11-"));
  try {
    const mock = join(dir, "call-counter.json");
    const fresh = { campaign: AH_CAMPAIGN.id, cap: AH_CAMPAIGN.hardCalls, calls: 0, history: [], minutes_used: 0, est_cost_usd: 0 };
    writeFileSync(mock, JSON.stringify(fresh, null, 2) + "\n");
    const r = reserveAhCall(mock, { callId: "AH-01", round: 1, worstCaseSeconds: AH_CAMPAIGN.minCallSeconds });
    finalizeAhReservation(mock, r.reservationId, { status: DONE, minutes: 0 });
    const sum = summarizeAhLedger(mock);
    if (sum.calls !== 1 || sum.halted || existsSync(`${mock}.lock`)) {
      return result(row.id, row.title, false, "mock reserve and finalize did not leave a clean ledger");
    }
    return result(row.id, row.title, true, "new campaign; no lock or halt; mock reserve and finalize clean");
  } catch (err) {
    return result(row.id, row.title, false, `mock reserve and finalize failed: ${err.message}`);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

// ---- budget and ledger rows ----------------------------------------------------------------------------------

export function checkCaps(campaign = AH_CAMPAIGN) {
  const ok = campaign.stopAndReportUsd === 6.5 && campaign.hardStopUsd === 7.5 && campaign.geminiMinutesCap === 300;
  return result("B-01", "Caps: stop-and-report US$6.50, hard US$7.50, 300 Gemini-active minutes", ok,
    `stop ${campaign.stopAndReportUsd}, hard ${campaign.hardStopUsd}, minutes ${campaign.geminiMinutesCap}`);
}

export function checkDispatches(campaign = AH_CAMPAIGN) {
  const ok = campaign.hardCalls === 34 && campaign.protocolCalls === 32 && campaign.rerunReserve === 2
    && campaign.protocolCalls + campaign.rerunReserve === campaign.hardCalls;
  return result("B-02", "Dispatches: 34 maximum = 32 protocol + 2 re-runs", ok,
    `hard ${campaign.hardCalls}, protocol ${campaign.protocolCalls}, re-runs ${campaign.rerunReserve}`);
}

// Allow-list of exact model IDs. Fails closed when the brain allow-list is not exported (S2-7 fix pending).
export function checkModelAllowList(cm = callerModels) {
  const problems = [];
  if (!Array.isArray(cm.TTS_ALLOW) || cm.TTS_ALLOW.length !== 1 || cm.TTS_ALLOW[0] !== EXPECTED_MODELS.tts) problems.push("TTS allow-list differs");
  if (!Array.isArray(cm.STT_ALLOW) || cm.STT_ALLOW.length !== 1 || cm.STT_ALLOW[0] !== EXPECTED_MODELS.stt) problems.push("STT allow-list differs");
  if (!Array.isArray(cm.BRAIN_ALLOW)) problems.push("caller-models exports no brain allow-list");
  else if (cm.BRAIN_ALLOW.length !== 1 || cm.BRAIN_ALLOW[0] !== EXPECTED_MODELS.brain) problems.push("brain allow-list differs");
  const all = [EXPECTED_MODELS.tts, EXPECTED_MODELS.stt, EXPECTED_MODELS.brain];
  if (!all.every((m) => m.endsWith(":free"))) problems.push("a model is not a :free ID");
  return result("B-03", "Model allow-list: exact TTS, STT and brain IDs, all :free", problems.length === 0,
    problems.length === 0 ? "exact IDs match" : problems.join("; "));
}

// No paid fallback: the Gemini TTS fallback flag is refused, and the paid twin of an allowed ID is refused.
export function checkNoPaidFallback(cm = callerModels) {
  const refusals = [];
  try { cm.assertNoGeminiFallback({ allowGeminiTtsFallback: true }); } catch { refusals.push("gemini-flag"); }
  try { cm.assertAllowedModel("tts", "fish-audio/s3-pro"); } catch { refusals.push("paid-twin"); }
  const ok = refusals.length === 2;
  return result("B-04", "No paid fallback: Gemini TTS fallback and paid twins refused", ok,
    ok ? "fallback flag and paid twin both refused" : "a paid or fallback path was accepted");
}

// Key presence by NAME only. The detail lists names and present/missing; no value is read into the output.
export function checkKeyNames(env = process.env, names = REQUIRED_KEY_NAMES) {
  const parts = names.map((n) => `${n}=${typeof env[n] === "string" && env[n].trim().length > 0 ? "present" : "missing"}`);
  const ok = parts.every((p) => p.endsWith("=present"));
  return result("B-05", "Key presence by name (values never read or printed)", ok, parts.join(", "));
}

// budget.json: { calls: [{ callId, round, worst_case_seconds, extra_usd? }], models: [ID, ...] }.
// Planned worst case = sum of per-call reservations; it must fit the US$7.50 hard cap, the 300-minute cap and the
// 32 protocol calls, and every named model must be on the allow-list.
export function checkBudgetFile(budget, { campaign = AH_CAMPAIGN, allowList = [] } = {}) {
  const row = { id: "B-06", title: "budget.json: worst case within the caps, calls within protocol count, models on allow-list" };
  if (!plain(budget) || !Array.isArray(budget.calls) || !Array.isArray(budget.models)) {
    return result(row.id, row.title, false, "budget.json not supplied or malformed");
  }
  if (budget.calls.length === 0 || budget.calls.length > campaign.protocolCalls) {
    return result(row.id, row.title, false, `planned calls ${budget.calls.length} outside 1..${campaign.protocolCalls}`);
  }
  let usd = 0;
  let minutes = 0;
  try {
    for (const c of budget.calls) {
      const w = ahWorstCase({ worstCaseSeconds: c.worst_case_seconds, extraUsd: c.extra_usd ?? 0 });
      usd += w.usd;
      minutes += w.minutes;
    }
  } catch (err) {
    return result(row.id, row.title, false, `call entry refused: ${err.message}`);
  }
  usd = roundUsd(usd);
  const unknown = budget.models.filter((m) => !allowList.includes(m));
  if (unknown.length > 0) return result(row.id, row.title, false, `models not on allow-list: ${unknown.length}`);
  if (usd > campaign.hardStopUsd) return result(row.id, row.title, false, `worst case US$${usd} exceeds the hard cap ${campaign.hardStopUsd}`);
  if (minutes > campaign.geminiMinutesCap) return result(row.id, row.title, false, `worst-case minutes ${minutes} exceed ${campaign.geminiMinutesCap}`);
  const note = usd > campaign.stopAndReportUsd ? "; above the stop-and-report line, so the ledger stops and reports before the cap" : "";
  return result(row.id, row.title, true, `worst case US$${usd}, ${minutes} min, ${budget.calls.length} calls${note}`);
}

// ---- report --------------------------------------------------------------------------------------------------

export function runPreflight({ evidenceDir, evidence = {}, budget = null, ledgerPath = null, env = process.env, cm = callerModels, campaign = AH_CAMPAIGN, probeSeconds = PROBE_SECONDS, mediaSamples = null } = {}) {
  if (typeof evidenceDir !== "string" || !isAbsolute(evidenceDir)) throw new Error("evidence folder must be an absolute path");
  if (!plain(evidence)) throw new Error("evidence must be a JSON object keyed by row id");
  const allowList = [...(cm.TTS_ALLOW ?? []), ...(cm.STT_ALLOW ?? []), ...(cm.BRAIN_ALLOW ?? [])];

  let probe = null;
  let probeError = null;
  try {
    probe = runMediaProbe({ dir: evidenceDir, mediaSamples, seconds: probeSeconds });
  } catch (err) {
    probeError = err.message;
  }

  const rows = [];
  for (const row of P_ROWS) {
    const entry = evidence[row.id];
    if (row.id === "P-09") {
      const b = checkBudgetFile(budget, { campaign, allowList });
      const e = checkEvidenceRow(row, entry, evidenceDir);
      rows.push(result(row.id, row.title, b.status === "PASS" && e.status === "PASS", `${b.detail}; captures: ${e.detail}`, e.evidence));
    } else if (row.id === "P-10") {
      rows.push(checkP10(entry, evidenceDir, probe ? { pass: probe.pass } : null, probeError));
    } else if (row.id === "P-11") {
      rows.push(checkLedger(ledgerPath));
    } else {
      rows.push(checkEvidenceRow(row, entry, evidenceDir));
    }
  }
  rows.push(checkCaps(campaign));
  rows.push(checkDispatches(campaign));
  rows.push(checkModelAllowList(cm));
  rows.push(checkNoPaidFallback(cm));
  rows.push(checkKeyNames(env));
  rows.push(checkBudgetFile(budget, { campaign, allowList }));
  return buildReport(rows, probe);
}

export function buildReport(rows, probe = null) {
  const failed = rows.filter((r) => r.status !== "PASS");
  const ids = new Set(rows.map((r) => r.id));
  const coverage = P_ROWS.every((r) => ids.has(r.id));
  return {
    schema: REPORT_SCHEMA,
    rows,
    probe: probe ? { pass: probe.pass, media_class: probe.media.class, control_class: probe.control.class, files: probe.files } : null,
    pass_count: rows.length - failed.length,
    fail_count: failed.length,
    blocking_ids: failed.map((r) => r.id),
    coverage_complete: coverage,
    dispatch_allowed: coverage && rows.length > 0 && failed.length === 0,
  };
}

export function formatReport(report) {
  const lines = report.rows.map((r) => `${r.id.padEnd(5)} ${r.status.padEnd(4)} ${r.detail}`);
  lines.push(report.dispatch_allowed ? "DISPATCH ALLOWED" : `DISPATCH BLOCKED by ${report.blocking_ids.join(", ") || "incomplete coverage"}`);
  return lines.join("\n");
}
