// Preflight for the acc-ah-protocol campaign: the P-01..P-16 rows, the L-27/L-28 blocking evidence rows and the offline
// B-rows. Offline rows are computed here. Rows that need live services (Hub, Preview, LiveKit, Gemini, CI) take an evidence
// entry recorded by the run: { pass: true, evidence: "<relative path>", ... } and a missing entry is a FAIL.
// Budget (B-06, P-09) and ledger (P-11) reconciliation follows the #120 spend cap (lib/campaigns.mjs): the next admission
// must fit the stop-and-report and hard caps, the planned minutes must fit the 300-minute cap, and the ledger must be
// healthy. The plan estimate (with the paid caller STT cost) is REPORTED, never blocking. A WARN row (W-01) never blocks. Nothing here reads or prints a
// secret value: key checks report NAMES only.
import { existsSync, mkdtempSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { isAbsolute, join, resolve, sep } from "node:path";
import * as callerModels from "./caller-models.mjs";
import { AH_CAMPAIGN, AH_SPEND, roundUsd, roundMinutes, reservedCallUsd, breachAllowanceUsd, sharedReserveUsd } from "./campaigns.mjs";
import {
  IN_PROGRESS, FAILED_STOP, DONE, admitAhProjection, ahWorstCase, assertAhLedgerShape, assertAhReconciled,
  durableHaltReason, finalizeAhReservation, readCounter, reserveAhCall, summarizeAhLedger,
} from "./counter.mjs";
import { loadNamedKeys } from "./env.mjs";
import { runMediaProbe, PROBE_SECONDS } from "./preflight-media.mjs";

export const REPORT_SCHEMA = "acc-ah-preflight/1";

// Fixed model IDs of the 2026-12-18 owner choice (TESTING-PLAN-v2 section 2 and the closing note).
export const TTS_MODEL_ID = "fish-audio/s3-pro:free";
export const STT_MODEL_ID = "openai/whisper-large-v3-turbo"; // paid; TTS and brain stay :free
export const STT_UNMETERED_NOTE = "STT cost is estimated here only; the ledger and admission caps do not meter it";
// STT_MODEL_ID as listed live by the public OpenRouter model API, fetched 2026-12-22. Endpoint prices per audio second:
// DeepInfra US$0.00000333, Groq and PrimeIntellect US$0.0000111111. The request does not pin an endpoint, so the plan
// uses the highest (US$0.000667 per minute).
export const STT_LIVE = Object.freeze({ model: STT_MODEL_ID, usdPerSecond: 0.0000111111111111, fetched: "2026-12-22" });
export const BRAIN_MODEL_ID = "nvidia/nemotron-3.5-super-vl:free";
export const EXPECTED_MODELS = Object.freeze({ tts: TTS_MODEL_ID, stt: STT_MODEL_ID, brain: BRAIN_MODEL_ID });

// Env NAMES that the live ui: wren run reads from the process environment. Presence only; values are never read into a report.
export const REQUIRED_ENV_NAMES = Object.freeze([
  "ACC_VOICE_ENV_FILE", "ACC_OPENROUTER_KEY_FILE", "ACC_ADMISSION_KEY_FILE", "ACC_VOICE_CALL_COUNTER", "ACC_WREN_URL",
  "ACC_DESK_URL", "ACC_SITE_CLOCK_URL", "ACC_VOICE_RUN_ROOT", "ACC_VOICE_RUN_ID", "ACC_AH_RUN", "ACC_AH_ROUND", "ACC_VOICE_BASELINE",
]);
// Exactly one of these names the worker log the stop rule watches.
export const WORKER_LOG_NAMES = Object.freeze(["ACC_WORKER_LOG", "ACC_WORKER_CONTAINER"]);
// Names read from the env file, through loadNamedKeys only. Presence is reported by name; the values stay in a scratch object.
export const ENV_FILE_NAMES = Object.freeze(["LIVEKIT_URL", "ACC_D05_USER", "ACC_D05_PASSWORD"]);

// P-10 reviewer rule (PACKET 4.6): 5 questions; media must score 4 or more, the transcript-only control below 2.
export const P10_QUESTIONS = 5;
export const P10_MEDIA_MIN = 4;
export const P10_CONTROL_MAX_EXCLUSIVE = 2;

export const ADMISSION_REFUSAL = "admission_required";
export const GUEST_CAMPAIGN_NAME = "acc-ah-protocol";
export const STT_WARNING_ID = "W-01";
// The next reserved interval: scenario cap plus the shutdown margin (630 s).
const NEXT_CALL_SECONDS = AH_CAMPAIGN.maxCallSeconds + AH_CAMPAIGN.shutdownMarginSeconds;
// The mock canary's measured usage. Positive on every field the canary rule reads; it is written to a temporary ledger only.
const MOCK_CANARY_USD = 0.5;
const MOCK_CANARY_EVIDENCE = Object.freeze({
  events: 2, generations: 2, budgetSeen: true, harnessCumUsd: 0.1, finalTokenUsd: 0.1, guardCumUsd: 0,
  llmIn: 1000, maxPrompt: 2000, unmeteredGenerations: 0, foreignRecords: 0,
});

export const P_ROWS = Object.freeze([
  { id: "P-01", kind: "evidence", title: "HTTPS and microphone on the Wren and Desk origins", pass: "all true" },
  { id: "P-02", kind: "evidence", title: "Guest and staff join without agent dispatch; three tracks recorded", pass: "both join; recordings valid" },
  { id: "P-03", kind: "evidence", title: "Gemini Live worker handshake (key name only)", pass: "handshake OK; no stop rule" },
  { id: "P-04", kind: "evidence", title: "Guest UI test IDs and chip (closed and open widget)", pass: "all present" },
  { id: "P-05", kind: "evidence", title: "Staff escalation toast, bell, Desk link, Join, live indicator; no e-mail", pass: "all true" },
  { id: "P-06", kind: "evidence", title: "D-05 account login and least-privilege probe", pass: "pass" },
  { id: "P-07", kind: "evidence", title: "Booking, CRM, Helpdesk snapshot equals baseline; reset dry run", pass: "pass" },
  { id: "P-08", kind: "evidence", title: "10 s capture dry run: three tracks plus video; CSS mask verified", pass: "pass" },
  { id: "P-09", kind: "budget", title: "Pricing captures stored; budget.json admissible on the ledger (B-06)", pass: "pass" },
  { id: "P-10", kind: "media", title: "Reviewer direct-media proof (media 4/5 or better, control below 2/5)", pass: "4/5 or better on media, below 2/5 on the control" },
  { id: "P-11", kind: "ledger", title: "Ledger healthy: no lock, halt, IN_PROGRESS or unresolved FAILED-STOP; mock reserve and finalize", pass: "OK" },
  { id: "P-12", kind: "evidence", title: "CI full deterministic and mock suite green on the deployed head", pass: "green" },
  { id: "P-13", kind: "evidence", title: "Zero open blockers; Council conditions resolved or waived", pass: "zero" },
  { id: "P-14", kind: "evidence", title: "Frappe 16.65 contract tests and mocked handoff on Preview", pass: "green" },
  { id: "P-15", kind: "evidence", title: "Paid-fallback refusal shown by a mock run (no paid or Gemini TTS fallback accepted)", pass: "refused" },
  { id: "P-16", kind: "evidence", title: "No Anthropic call except the Wren chat under test (egress record)", pass: "only the Wren chat" },
  { id: "L-27", kind: "evidence", title: "Live model context window: captured input_token_limit and worker CALL_MODEL_CONTEXT_TOKENS equal AH_SPEND.modelContextTokens", pass: "both equal the cited window" },
  { id: "L-28", kind: "evidence", title: "Hub: call-token POST without admission refused (admission_required); GUEST_CAMPAIGN is acc-ah-protocol", pass: "refused; campaign named" },
]);

const plain = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
const present = (env, name) => typeof env[name] === "string" && env[name].trim().length > 0;
const result = (id, title, ok, detail, evidence = null) => ({ id, title, status: ok ? "PASS" : "FAIL", detail, evidence });
const warning = (id, title, detail) => ({ id, title, status: "WARN", detail, evidence: null });
const rowOf = (id) => P_ROWS.find((r) => r.id === id);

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

// The row-specific rule on top of pass: true and a valid evidence file. Returns a refusal reason, or null when it holds.
function evidenceRule(id, entry) {
  if (id === "P-13") {
    return Number.isInteger(entry.open_blockers) && entry.open_blockers === 0 ? null : "open_blockers must be the integer 0";
  }
  if (id === "L-27") {
    const want = AH_SPEND.modelContextTokens;
    if (!Number.isInteger(entry.input_token_limit) || entry.input_token_limit !== want) {
      return `captured input_token_limit ${entry.input_token_limit} is not the cited window ${want}`;
    }
    if (!Number.isInteger(entry.CALL_MODEL_CONTEXT_TOKENS) || entry.CALL_MODEL_CONTEXT_TOKENS !== want) {
      return `worker CALL_MODEL_CONTEXT_TOKENS ${entry.CALL_MODEL_CONTEXT_TOKENS} does not equal ${want}`;
    }
    return null;
  }
  if (id === "L-28") {
    if (entry.refusal_code !== ADMISSION_REFUSAL) return "call-token POST without admission was not refused as admission_required";
    if (entry.GUEST_CAMPAIGN !== GUEST_CAMPAIGN_NAME) return "GUEST_CAMPAIGN is not acc-ah-protocol";
    return null;
  }
  return null;
}

// Live or external row. The evidence entry must record pass: true, point at a file in the run folder, and pass its row rule.
export function checkEvidenceRow(row, entry, evidenceDir) {
  if (entry === undefined) return result(row.id, row.title, false, "no evidence recorded (live row; blocks dispatch)");
  if (!plain(entry) || entry.pass !== true) return result(row.id, row.title, false, "evidence entry does not record pass: true");
  const ev = validateEvidencePath(entry.evidence, evidenceDir);
  if (!ev.ok) return result(row.id, row.title, false, ev.reason);
  const rule = evidenceRule(row.id, entry);
  if (rule) return result(row.id, row.title, false, rule);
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
  const row = rowOf("P-10");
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

// ---- budget and ledger rows ----------------------------------------------------------------------------------

// Next admission on the live ledger: the same projection reserveAhCall runs, for the next reserved interval.
// estUsd = settled total + every open shared reservation. Never writes.
export function nextAdmission(ledgerPath) {
  if (typeof ledgerPath !== "string" || !isAbsolute(ledgerPath) || !existsSync(ledgerPath)) {
    return { ok: false, error: "ledger path (ACC_VOICE_CALL_COUNTER) is missing, relative or not an existing file" };
  }
  try {
    const state = readCounter(ledgerPath);
    assertAhLedgerShape(state);
    const openShared = (state.shared_costs ?? []).filter((s) => s && s.status === IN_PROGRESS).reduce((sum, s) => sum + s.usd, 0);
    const { verdict, projected } = admitAhProjection({
      estUsd: roundUsd(state.est_cost_usd + openShared), reservedUsd: reservedCallUsd(), breachUsd: breachAllowanceUsd(),
    });
    return { ok: verdict === "admit", verdict, projected };
  } catch (err) {
    return { ok: false, error: `ledger admission: ${err.message}` };
  }
}

// B-06: budget.json = { models: [ID], calls: [{ callId, round, worst_case_seconds }] }. Blocking: the next admission must be
// admit, the planned minutes must fit the 300-minute cap, the call count must fit the protocol calls, and every model must
// be on the allow-list. The plan estimate (per call: minutes x US$0.023 + US$0.02 + minutes x the STT price) is REPORTED
// and never blocks.
export function checkBudgetPlan(budget, { ledgerPath = null, campaign = AH_CAMPAIGN, allowList = [] } = {}) {
  const row = { id: "B-06", title: "Budget plan: next admission fits the caps, planned minutes within 300, models on allow-list" };
  if (!plain(budget) || !Array.isArray(budget.calls) || !Array.isArray(budget.models)) {
    return result(row.id, row.title, false, "budget.json not supplied or malformed");
  }
  if (budget.calls.length === 0 || budget.calls.length > campaign.protocolCalls) {
    return result(row.id, row.title, false, `planned calls ${budget.calls.length} outside 1..${campaign.protocolCalls}`);
  }
  const unknown = budget.models.filter((m) => !allowList.includes(m));
  if (unknown.length > 0) return result(row.id, row.title, false, `models not on allow-list: ${unknown.length}`);
  let minutes = 0;
  let estimate = 0;
  let sttMinutes = 0;
  const sttPerMinute = STT_LIVE.usdPerSecond * 60;
  try {
    for (const c of budget.calls) {
      minutes += ahWorstCase({ worstCaseSeconds: c.worst_case_seconds }).minutes;
      const callMinutes = c.worst_case_seconds / 60;
      sttMinutes += callMinutes;
      estimate += callMinutes * (campaign.usdPerActiveMinute + sttPerMinute) + sharedReserveUsd();
    }
  } catch (err) {
    return result(row.id, row.title, false, `call entry refused: ${err.message}`);
  }
  minutes = roundMinutes(minutes);
  estimate = roundUsd(estimate);
  const stt = `; includes caller STT US$${roundUsd(sttMinutes * sttPerMinute)} (${roundMinutes(sttMinutes)} min x US$${roundUsd(sttPerMinute)}/min, ${STT_LIVE.model})`;
  if (minutes > campaign.geminiMinutesCap) return result(row.id, row.title, false, `planned minutes ${minutes} exceed ${campaign.geminiMinutesCap}`);
  const adm = nextAdmission(ledgerPath);
  if (!adm.ok) return result(row.id, row.title, false, adm.error ?? `next admission refused: ${adm.verdict}`);
  const note = estimate > campaign.stopAndReportUsd
    ? `; plan estimate US$${estimate} is above the US$${campaign.stopAndReportUsd} stop-and-report line (reported, not blocking)`
    : `; plan estimate US$${estimate} (reported)`;
  return result(row.id, row.title, true, `next admission ${adm.verdict} (projected US$${adm.projected}); ${minutes} planned min; ${budget.calls.length} calls${note}${stt}`);
}

// One mock reserve and finalize on a fresh temporary ledger. It proves the write path and the canary rule; the live ledger is never touched.
function mockCanary() {
  const dir = mkdtempSync(join(tmpdir(), "acc-p11-"));
  try {
    const mock = join(dir, "call-counter.json");
    writeFileSync(mock, JSON.stringify({ campaign: AH_CAMPAIGN.id, cap: AH_CAMPAIGN.hardCalls, calls: 0, history: [], minutes_used: 0, est_cost_usd: 0 }, null, 2) + "\n");
    const r = reserveAhCall(mock, { callId: AH_CAMPAIGN.canaryCallId, round: 1, worstCaseSeconds: NEXT_CALL_SECONDS });
    finalizeAhReservation(mock, r.reservationId, { status: DONE, minutes: 0.5, measuredUsd: MOCK_CANARY_USD, evidence: MOCK_CANARY_EVIDENCE });
    const sum = summarizeAhLedger(mock);
    if (sum.calls !== 1 || sum.halted || !sum.canary_passed || existsSync(`${mock}.lock`)) {
      return { ok: false, error: "mock reserve and finalize did not leave a clean, passed canary" };
    }
    return { ok: true };
  } catch (err) {
    return { ok: false, error: `mock reserve and finalize failed: ${err.message}` };
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
// P-11: the live ledger must be healthy. A new ledger (calls 0) and a healthy non-new ledger (calls > 0, no unresolved halt,
// no IN_PROGRESS entry, no unresolved FAILED-STOP) both pass. Refused: lock file, halt marker or sidecar, unresolved
// campaign_halt, unreadable or unreconciled ledger, IN_PROGRESS entries, unresolved FAILED-STOP entries.
export function checkLedger(ledgerPath) {
  const row = rowOf("P-11");
  const fail = (detail) => result(row.id, row.title, false, detail);
  if (typeof ledgerPath !== "string" || !isAbsolute(ledgerPath)) return fail("ledger path not supplied or not absolute");
  if (!existsSync(ledgerPath)) return fail("ledger file does not exist");
  if (existsSync(`${ledgerPath}.lock`)) return fail("lock file present");
  const halt = durableHaltReason(ledgerPath);
  if (halt) return fail(`halt state: ${halt}`);
  let state;
  try {
    state = readCounter(ledgerPath);
    assertAhLedgerShape(state);
    assertAhReconciled(state);
  } catch (err) {
    return fail(`ledger not valid: ${err.message}`);
  }
  const inProgress = state.history.some((h) => h && h.status === IN_PROGRESS) || (state.shared_costs ?? []).some((s) => s && s.status === IN_PROGRESS);
  if (inProgress) return fail("an entry is IN_PROGRESS (another runner, or a run that did not finalize)");
  if (state.history.some((h) => h && h.status === FAILED_STOP && !h.rerun_by)) return fail("unresolved FAILED-STOP entry");
  const mock = mockCanary();
  if (!mock.ok) return fail(mock.error);
  return result(row.id, row.title, true, `${state.calls === 0 ? "new" : "healthy"} ledger (calls ${state.calls}); mock reserve and finalize clean`);
}

// W-01 (non-blocking): the pinned caller STT model must be the recorded live paid one (STT_LIVE), or the run must record a
// live provider for it. A run that records stt_provider_live: false always WARNs.
export function checkSttWarning(evidence = {}, cm = callerModels) {
  const title = "Caller STT model has a recorded live provider (warning only, never blocks)";
  const seen = plain(evidence[STT_WARNING_ID]) ? evidence[STT_WARNING_ID].stt_provider_live : undefined;
  if (seen === true) return result(STT_WARNING_ID, title, true, "caller STT live provider recorded by the run");
  if (seen !== false && cm.STT_ALLOW?.[0] === STT_LIVE.model) {
    return result(STT_WARNING_ID, title, true, `${STT_LIVE.model} listed live (paid), fetched ${STT_LIVE.fetched}`);
  }
  return warning(STT_WARNING_ID, title, "caller STT model has no recorded live provider (non-blocking warning)");
}

// ---- campaign, models and keys -------------------------------------------------------------------------------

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

// Allow-list of exact model IDs. Fails closed when an allow-list is not exported.
export function checkModelAllowList(cm = callerModels) {
  const problems = [];
  if (!Array.isArray(cm.TTS_ALLOW) || cm.TTS_ALLOW.length !== 1 || cm.TTS_ALLOW[0] !== EXPECTED_MODELS.tts) problems.push("TTS allow-list differs");
  if (!Array.isArray(cm.STT_ALLOW) || cm.STT_ALLOW.length !== 1 || cm.STT_ALLOW[0] !== EXPECTED_MODELS.stt) problems.push("STT allow-list differs");
  if (!Array.isArray(cm.BRAIN_ALLOW)) problems.push("caller-models exports no brain allow-list");
  else if (cm.BRAIN_ALLOW.length !== 1 || cm.BRAIN_ALLOW[0] !== EXPECTED_MODELS.brain) problems.push("brain allow-list differs");
  const free = [EXPECTED_MODELS.tts, EXPECTED_MODELS.brain]; // the STT pin is paid by owner decision
  if (!free.every((m) => m.endsWith(":free"))) problems.push("a TTS or brain model is not a :free ID");
  return result("B-03", "Model allow-list: exact TTS, STT and brain IDs; TTS and brain :free, STT paid", problems.length === 0,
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

// Key presence by NAME only. The required names, exactly one worker log name, and the three env-file names read through
// loadNamedKeys (values go to a scratch object and are never printed).
export function checkKeyNames(env = process.env, envFile = env.ACC_VOICE_ENV_FILE) {
  const parts = REQUIRED_ENV_NAMES.map((n) => `${n}=${present(env, n) ? "present" : "missing"}`);
  const workers = WORKER_LOG_NAMES.filter((n) => present(env, n));
  parts.push(`one of ${WORKER_LOG_NAMES.join("/")}=${workers.length === 1 ? "present" : "missing"}`);
  let fileOk = false;
  if (typeof envFile === "string" && isAbsolute(envFile) && existsSync(envFile)) {
    try {
      const { loaded } = loadNamedKeys(envFile, {}, ENV_FILE_NAMES);
      fileOk = loaded.length === ENV_FILE_NAMES.length;
      parts.push(...ENV_FILE_NAMES.map((n) => `${n}(env file)=${loaded.includes(n) ? "present" : "missing"}`));
    } catch {
      parts.push("env file=unreadable");
    }
  } else {
    parts.push("env file=missing (ACC_VOICE_ENV_FILE)");
  }
  const ok = REQUIRED_ENV_NAMES.every((n) => present(env, n)) && workers.length === 1 && fileOk;
  return result("B-05", "Key and env presence by name (values never read or printed)", ok, parts.join(", "));
}

// ---- report --------------------------------------------------------------------------------------------------

export function runPreflight({
  evidenceDir, evidence = {}, env = process.env, cm = callerModels, campaign = AH_CAMPAIGN, probeSeconds = PROBE_SECONDS,
  mediaSamples = null, budget = null, ledgerPath = env.ACC_VOICE_CALL_COUNTER || null,
} = {}) {
  if (typeof evidenceDir !== "string" || !isAbsolute(evidenceDir)) throw new Error("evidence folder must be an absolute path");
  if (!plain(evidence)) throw new Error("evidence must be a JSON object keyed by row id");

  let probe = null;
  let probeError = null;
  try {
    probe = runMediaProbe({ dir: evidenceDir, mediaSamples, seconds: probeSeconds });
  } catch (err) {
    probeError = err.message;
  }

  const allowList = [...(cm.TTS_ALLOW ?? []), ...(cm.STT_ALLOW ?? []), ...(cm.BRAIN_ALLOW ?? [])];
  const budgetRow = checkBudgetPlan(budget, { ledgerPath, campaign, allowList });
  const ledgerRow = checkLedger(ledgerPath);

  const rows = [];
  for (const row of P_ROWS) {
    if (row.id === "P-09") {
      const captures = checkEvidenceRow(row, evidence[row.id], evidenceDir);
      rows.push(result(row.id, row.title, budgetRow.status === "PASS" && captures.status === "PASS", `${budgetRow.detail}; captures: ${captures.detail}`, captures.evidence));
    } else if (row.id === "P-10") {
      rows.push(checkP10(evidence[row.id], evidenceDir, probe, probeError));
    } else if (row.id === "P-11") {
      rows.push(ledgerRow);
    } else {
      rows.push(checkEvidenceRow(row, evidence[row.id], evidenceDir));
    }
  }
  rows.push(checkCaps(campaign));
  rows.push(checkDispatches(campaign));
  rows.push(checkModelAllowList(cm));
  rows.push(checkNoPaidFallback(cm));
  rows.push(checkKeyNames(env));
  rows.push(budgetRow);
  rows.push(checkSttWarning(evidence, cm));
  return buildReport(rows, probe);
}

// dispatch_allowed is true only when every blocking row passes and the full P-01..P-16 and L-27/L-28 coverage is present.
// WARN rows never block.
export function buildReport(rows, probe = null) {
  const failed = rows.filter((r) => r.status === "FAIL");
  const warned = rows.filter((r) => r.status === "WARN");
  const ids = new Set(rows.map((r) => r.id));
  const coverage = P_ROWS.every((r) => ids.has(r.id));
  const allowed = coverage && rows.length > 0 && failed.length === 0;
  return {
    schema: REPORT_SCHEMA,
    rows,
    probe: probe ? { pass: probe.pass, media_class: probe.media.class, control_class: probe.control.class, files: probe.files } : null,
    pass_count: rows.filter((r) => r.status === "PASS").length,
    fail_count: failed.length,
    warn_count: warned.length,
    blocking_ids: failed.map((r) => r.id),
    warning_ids: warned.map((r) => r.id),
    coverage_complete: coverage,
    dispatch_allowed: allowed,
    dispatch_blocked_reason: allowed ? null : "blocking rows fail or coverage is incomplete",
  };
}

export function formatReport(report) {
  const lines = report.rows.flatMap((r) => {
    const line = `${r.id.padEnd(5)} ${r.status.padEnd(4)} ${r.detail}`;
    // Shown under the budget plan row whatever its status, so a reader never takes the caps to cover STT spend.
    return r.id === "B-06" ? [line, `      ${STT_UNMETERED_NOTE}`] : [line];
  });
  lines.push(report.dispatch_allowed
    ? "DISPATCH ALLOWED: every blocking row passes"
    : `DISPATCH BLOCKED: failing rows: ${report.blocking_ids.join(", ") || "none"}${report.coverage_complete ? "" : "; coverage incomplete"}`);
  return lines.join("\n");
}
