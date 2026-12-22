// Offline tests for the preflight kit: P-10 media probe and control, the evidence rows, model allow-list, paid-fallback
// refusal, key presence by name, the budget and ledger admission (B-06, P-11), the L-27/L-28 rows and the report runner.
// No network, no browser, no keys.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import * as callerModels from "../lib/caller-models.mjs";
import { AH_CAMPAIGN, AH_SPEND } from "../lib/campaigns.mjs";
import {
  P_ROWS, BRAIN_MODEL_ID, REQUIRED_ENV_NAMES, ENV_FILE_NAMES, WORKER_LOG_NAMES, P10_MEDIA_MIN,
  runPreflight, buildReport, formatReport, checkCaps, checkDispatches, checkModelAllowList,
  checkNoPaidFallback, checkKeyNames, checkP10, checkEvidenceRow, evaluateP10Scores, validateEvidencePath,
  checkBudgetPlan, checkLedger, checkSttWarning, STT_MODEL_ID, STT_UNMETERED_NOTE,
} from "../lib/preflight.mjs";
import {
  encodePcm16Wav, parsePcm16Wav, audioStats, classifyAudio, buildProbeSignal, runMediaProbe,
  PROBE_SAMPLE_RATE, PROBE_SECONDS, PROBE_BEEPS, PROBE_FILES,
} from "../lib/preflight-media.mjs";

const here = fileURLToPath(new URL(".", import.meta.url));
const CLI = join(here, "..", "preflight-report.mjs");
const dir = () => mkdtempSync(join(tmpdir(), "acc-preflight-test-"));
// Writes an evidence file under the run folder and returns its relative name.
const evidenceFile = (root, name) => {
  mkdirSync(join(root, "live"), { recursive: true });
  writeFileSync(join(root, "live", name), "{\"ok\":true}\n");
  return `live/${name}`;
};
// Extra fields the rows read on top of { pass, evidence }.
const EXTRA = {
  "P-13": { open_blockers: 0 },
  "L-27": { input_token_limit: AH_SPEND.modelContextTokens, CALL_MODEL_CONTEXT_TOKENS: AH_SPEND.modelContextTokens },
  "L-28": { refusal_code: "admission_required", GUEST_CAMPAIGN: "acc-ah-protocol" },
};
const fullEvidence = (root) => {
  const ev = {};
  for (const row of P_ROWS) {
    if (row.kind !== "evidence" && row.kind !== "budget") continue;
    ev[row.id] = { pass: true, evidence: evidenceFile(root, `${row.id}.json`), ...(EXTRA[row.id] ?? {}) };
  }
  ev["P-10"] = { scores: { media: { correct: 5, total: 5 }, control: { correct: 0, total: 5 } }, evidence: evidenceFile(root, "P-10-review.json") };
  return ev;
};
// A healthy, non-new acc-ah-protocol ledger: one finalized, reconciled call; no halt, lock or IN_PROGRESS entry.
const healthyLedger = (root, { est = 0.52, extra = {} } = {}) => {
  const path = join(root, "call-counter.json");
  const history = [{ call: "AH-01", reservation_id: "r1", status: "DONE", round: 1, usage_reconciled: true }];
  writeFileSync(path, JSON.stringify({ campaign: AH_CAMPAIGN.id, cap: AH_CAMPAIGN.hardCalls, calls: 1, history, minutes_used: 0.5, est_cost_usd: est, canary: { passed: true }, ...extra }, null, 2));
  return path;
};
const budgetOf = (calls, seconds = 360, models = [callerModels.TTS_MODEL, callerModels.STT_MODEL, callerModels.BRAIN_MODEL]) => ({
  models, calls: Array.from({ length: calls }, (_, i) => ({ callId: `AH-0${(i % 8) + 1}`, round: 1, worst_case_seconds: seconds })),
});
// The env a full pass needs: every required name, one worker log, and an env file that holds the three file names.
const okEnv = (root, ledger) => {
  const envFile = join(root, "agent.env");
  writeFileSync(envFile, "LIVEKIT_URL=wss://example.invalid\nACC_D05_USER=u\nACC_D05_PASSWORD=p\n");
  const env = Object.fromEntries(REQUIRED_ENV_NAMES.map((n) => [n, "present"]));
  env.ACC_VOICE_ENV_FILE = envFile;
  env.ACC_VOICE_CALL_COUNTER = ledger;
  env.ACC_WORKER_LOG = join(root, "worker.log");
  return env;
};

// ---- P-10 media probe and control ----------------------------------------------------------------------------

test("WAV encode and parse round-trip keeps sample rate and samples", () => {
  const samples = Int16Array.from([0, 1000, -1000, 32767, -32768]);
  const back = parsePcm16Wav(encodePcm16Wav(samples, 16000));
  assert.equal(back.sampleRate, 16000);
  assert.equal(back.channels, 1);
  assert.deepEqual(Array.from(back.samples), Array.from(samples));
});

test("parser refuses non-WAV bytes and non-16-bit PCM", () => {
  assert.throws(() => parsePcm16Wav(Buffer.from("not a wav file at all")), /RIFF/);
  const wav = encodePcm16Wav(new Int16Array(4), 8000);
  wav.writeUInt16LE(8, 34); // claim 8-bit
  assert.throws(() => parsePcm16Wav(wav), /16-bit/);
});

test("probe signal: five beeps, 20 s, silence between them", () => {
  const s = buildProbeSignal();
  const st = audioStats(s, PROBE_SAMPLE_RATE);
  assert.equal(st.durationS, PROBE_SECONDS);
  assert.equal(st.onsets, PROBE_BEEPS.length);
  assert.equal(classifyAudio(st), "AUDIBLE");
});

test("control: a silent path is classified SILENT", () => {
  const st = audioStats(new Int16Array(PROBE_SAMPLE_RATE), PROBE_SAMPLE_RATE);
  assert.equal(st.peak, 0);
  assert.equal(st.onsets, 0);
  assert.equal(classifyAudio(st), "SILENT");
});

test("runMediaProbe passes: media read back from disk is audible, control is silent", () => {
  const d = dir();
  const probe = runMediaProbe({ dir: d });
  assert.equal(probe.pass, true);
  assert.equal(probe.media.class, "AUDIBLE");
  assert.equal(probe.control.class, "SILENT");
  assert.equal(probe.media.onsetsOk, true);
  assert.equal(probe.media.durationOk, true);
  assert.ok(existsSync(join(d, PROBE_FILES.media)));
  assert.ok(existsSync(join(d, PROBE_FILES.control)));
});

test("runMediaProbe fails when the media path captured silence (silent recorder detected)", () => {
  const d = dir();
  const probe = runMediaProbe({ dir: d, mediaSamples: new Int16Array(PROBE_SAMPLE_RATE * PROBE_SECONDS) });
  assert.equal(probe.pass, false);
  assert.equal(probe.media.class, "SILENT");
});

test("runMediaProbe fails when the media has the wrong number of beeps", () => {
  const d = dir();
  const probe = runMediaProbe({ dir: d, mediaSamples: buildProbeSignal({ beeps: PROBE_BEEPS.slice(0, 2) }) });
  assert.equal(probe.pass, false);
  assert.equal(probe.media.onsetsOk, false);
});

test("a wrong-length media path fails the duration check", () => {
  const d = dir();
  const probe = runMediaProbe({ dir: d, mediaSamples: buildProbeSignal({ seconds: 10 }) });
  assert.equal(probe.media.durationOk, false);
  assert.equal(probe.pass, false);
});

test("reviewer rule: media 4/5 and control 0 to 1 passes; media 3/5 or control 2/5 fails", () => {
  const ok = (m, c) => evaluateP10Scores({ media: { correct: m, total: 5 }, control: { correct: c, total: 5 } }).ok;
  assert.equal(ok(4, 1), true);
  assert.equal(ok(5, 0), true);
  assert.equal(ok(3, 0), false);
  assert.equal(ok(5, 2), false);
  assert.equal(P10_MEDIA_MIN, 4);
  assert.equal(evaluateP10Scores({ media: { correct: 5, total: 4 }, control: { correct: 0, total: 5 } }).ok, false);
  assert.equal(evaluateP10Scores({ media: { correct: 5.5, total: 5 }, control: { correct: 0, total: 5 } }).ok, false);
  assert.equal(evaluateP10Scores(null).ok, false);
});

test("P-10 row needs the offline probe AND reviewer scores", () => {
  const d = dir();
  const rel = evidenceFile(d, "review.json");
  const entry = { scores: { media: { correct: 5, total: 5 }, control: { correct: 1, total: 5 } }, evidence: rel };
  assert.equal(checkP10(entry, d, { pass: true }).status, "PASS");
  assert.equal(checkP10(entry, d, { pass: false }).status, "FAIL");
  assert.equal(checkP10(undefined, d, { pass: true }).status, "FAIL");
});

// ---- evidence rows -------------------------------------------------------------------------------------------

test("evidence paths: absolute, drive-letter, traversal and missing files are refused", () => {
  const d = dir();
  evidenceFile(d, "a.json");
  assert.equal(validateEvidencePath(join(d, "live", "a.json"), d).ok, false);
  assert.equal(validateEvidencePath("Z:evidence.json", d).ok, false);
  assert.equal(validateEvidencePath("/etc/a.json", d).ok, false);
  assert.equal(validateEvidencePath("live/../../a.json", d).ok, false);
  assert.equal(validateEvidencePath("live/missing.json", d).ok, false);
  assert.equal(validateEvidencePath("", d).ok, false);
  assert.equal(validateEvidencePath("live/a.json", d).ok, true);
});

test("evidence row: missing entry, pass false, and a good entry", () => {
  const d = dir();
  const row = P_ROWS.find((r) => r.id === "P-02");
  assert.equal(checkEvidenceRow(row, undefined, d).status, "FAIL");
  assert.equal(checkEvidenceRow(row, { pass: false, evidence: "live/x.json" }, d).status, "FAIL");
  assert.equal(checkEvidenceRow(row, { pass: true, evidence: evidenceFile(d, "P-02.json") }, d).status, "PASS");
});

test("P-13 needs zero open blockers", () => {
  const d = dir();
  const row = P_ROWS.find((r) => r.id === "P-13");
  const rel = evidenceFile(d, "p13.json");
  assert.equal(checkEvidenceRow(row, { pass: true, evidence: rel, open_blockers: 0 }, d).status, "PASS");
  assert.equal(checkEvidenceRow(row, { pass: true, evidence: rel, open_blockers: 1 }, d).status, "FAIL");
  assert.equal(checkEvidenceRow(row, { pass: true, evidence: rel }, d).status, "FAIL");
});

// ---- campaign, models and keys -------------------------------------------------------------------------------

test("caps: US$6.50 stop, US$7.50 hard, 300 minutes; dispatches 34 = 32 + 2", () => {
  assert.equal(checkCaps().status, "PASS");
  assert.equal(checkDispatches().status, "PASS");
  assert.equal(checkCaps({ ...AH_CAMPAIGN, hardStopUsd: 6 }).status, "FAIL");
  assert.equal(checkCaps({ ...AH_CAMPAIGN, geminiMinutesCap: 260 }).status, "FAIL");
  assert.equal(checkDispatches({ ...AH_CAMPAIGN, hardCalls: 35 }).status, "FAIL");
  assert.equal(checkDispatches({ ...AH_CAMPAIGN, rerunReserve: 3 }).status, "FAIL");
});

test("model allow-list: exact :free IDs only; fails closed when a list is missing or differs", () => {
  assert.equal(checkModelAllowList(callerModels).status, "PASS");
  const missing = checkModelAllowList({ ...callerModels, BRAIN_ALLOW: undefined });
  assert.equal(missing.status, "FAIL");
  assert.match(missing.detail, /brain allow-list/);
  assert.equal(checkModelAllowList({ ...callerModels, BRAIN_ALLOW: [BRAIN_MODEL_ID.replace(":free", "")] }).status, "FAIL");
  assert.equal(checkModelAllowList({ ...callerModels, TTS_ALLOW: ["fish-audio/s3-pro"] }).status, "FAIL");
});

test("no paid fallback: real module refuses the Gemini flag and paid twins", () => {
  assert.equal(checkNoPaidFallback(callerModels).status, "PASS");
  const leaky = { ...callerModels, assertNoGeminiFallback: () => {} };
  assert.equal(checkNoPaidFallback(leaky).status, "FAIL");
});

test("env presence: ui:wren names, one worker log, env-file names; values never printed", () => {
  const SECRET = "zz-secret-value-never-printed-123";
  const d = dir();
  const envFile = join(d, "agent.env");
  writeFileSync(envFile, `LIVEKIT_URL=wss://x.invalid\nACC_D05_USER=u\nACC_D05_PASSWORD=${SECRET}\n`);
  const env = Object.fromEntries(REQUIRED_ENV_NAMES.map((n) => [n, "x-present"]));
  env.ACC_VOICE_ENV_FILE = envFile;
  env.ACC_WORKER_LOG = join(d, "worker.log");
  const ok = checkKeyNames(env);
  assert.equal(ok.status, "PASS", ok.detail);
  assert.ok(!ok.detail.includes(SECRET));
  assert.ok(!JSON.stringify(ok).includes(SECRET));
  assert.ok(!REQUIRED_ENV_NAMES.includes("GOOGLE_API_KEY") && !REQUIRED_ENV_NAMES.includes("LIVEKIT_API_KEY"));
  assert.deepEqual([...ENV_FILE_NAMES], ["LIVEKIT_URL", "ACC_D05_USER", "ACC_D05_PASSWORD"]);
  assert.equal(checkKeyNames({ ...env, ACC_WORKER_CONTAINER: "acc-worker" }).status, "FAIL", "exactly one worker name");
  assert.equal(checkKeyNames({ ...env, ACC_WORKER_LOG: undefined }).status, "FAIL", "a worker name is required");
  assert.equal(checkKeyNames({ ...env, ACC_WORKER_LOG: undefined, ACC_WORKER_CONTAINER: "acc-worker" }).status, "PASS");
  assert.equal(checkKeyNames({ ...env, ACC_AH_ROUND: "   " }).status, "FAIL");
  assert.equal(checkKeyNames({ ...env, ACC_VOICE_ENV_FILE: join(d, "missing.env") }).status, "FAIL");
  assert.equal(checkKeyNames({}).status, "FAIL");
  assert.equal(WORKER_LOG_NAMES.length, 2);
});

// ---- budget, ledger and warning rows ------------------------------------------------------------------------

test("B-06: next admission uses est + open shared against the stop and hard caps", () => {
  const d = dir();
  const allow = [callerModels.TTS_MODEL, callerModels.STT_MODEL, callerModels.BRAIN_MODEL];
  const at = (est, extra = {}) => checkBudgetPlan(budgetOf(2), { ledgerPath: healthyLedger(d, { est, extra }), allowList: allow });
  assert.equal(at(0.52).status, "PASS");
  assert.equal(at(4.9).status, "PASS"); // 4.9 + 1.56 = 6.46 is below the 6.50 stop line
  assert.equal(at(5.0).status, "FAIL"); // 6.56 reaches the stop line
  assert.equal(at(4.9, { shared_costs: [{ id: "s", kind: "wren-extra", usd: 1, status: "IN_PROGRESS" }] }).status, "FAIL");
  assert.match(at(5.0).detail, /next admission|ledger admission/);
});

test("B-06: planned minutes above 300 fail; the plan estimate is reported and never blocks", () => {
  const d = dir();
  const allow = [callerModels.TTS_MODEL, callerModels.STT_MODEL, callerModels.BRAIN_MODEL];
  const ledger = healthyLedger(d);
  assert.equal(checkBudgetPlan(budgetOf(30, 630), { ledgerPath: ledger, allowList: allow }).status, "FAIL"); // 315 min
  const big = checkBudgetPlan(budgetOf(28, 630), { ledgerPath: ledger, allowList: allow }); // 294 min
  assert.equal(big.status, "PASS", big.detail);
  assert.match(big.detail, /above the US\$6\.5 stop-and-report line \(reported, not blocking\)/);
  assert.equal(checkBudgetPlan(budgetOf(33), { ledgerPath: ledger, allowList: allow }).status, "FAIL"); // more than 32 protocol calls
  assert.equal(checkBudgetPlan(budgetOf(1, 100), { ledgerPath: ledger, allowList: allow }).status, "FAIL"); // below 360 s
  assert.equal(checkBudgetPlan(budgetOf(1, 360, ["fish-audio/s3-pro"]), { ledgerPath: ledger, allowList: allow }).status, "FAIL");
  assert.equal(checkBudgetPlan(undefined, { ledgerPath: ledger, allowList: allow }).status, "FAIL");
});

test("B-06: the plan estimate adds the paid caller STT cost per call (minutes x price) and reports it", () => {
  const d = dir();
  const allow = [callerModels.TTS_MODEL, callerModels.STT_MODEL, callerModels.BRAIN_MODEL];
  const row = checkBudgetPlan(budgetOf(2), { ledgerPath: healthyLedger(d), allowList: allow }); // 2 x 6 min
  assert.equal(row.status, "PASS", row.detail);
  assert.match(row.detail, /plan estimate US\$0\.324 /); // 0.276 Gemini + 0.04 shared + 0.008 STT
  assert.match(row.detail, /caller STT US\$0\.008 \(12 min x US\$0\.000667\/min, openai\/whisper-large-v3-turbo\)/);
});

test("the rendered report says STT spend is not metered, under B-06, whether the budget row passes or fails", () => {
  assert.equal(STT_UNMETERED_NOTE, "STT cost is estimated here only; the ledger and admission caps do not meter it");
  const d = dir();
  for (const budget of [budgetOf(2), null]) {
    const report = runPreflight({ evidenceDir: d, evidence: fullEvidence(d), env: okEnv(d, healthyLedger(d)), budget });
    const lines = formatReport(report).split("\n");
    const at = lines.findIndex((l) => l.startsWith("B-06"));
    assert.ok(at >= 0, formatReport(report));
    assert.equal(lines[at + 1].trim(), STT_UNMETERED_NOTE);
  }
});

test("B-03: the paid STT pin must be exact; TTS and brain stay :free", () => {
  assert.equal(STT_MODEL_ID, "openai/whisper-large-v3-turbo");
  assert.equal(checkModelAllowList(callerModels).status, "PASS");
  assert.equal(checkModelAllowList({ ...callerModels, STT_ALLOW: ["openai/whisper-large-v3"] }).status, "FAIL");
  assert.equal(checkModelAllowList({ ...callerModels, STT_ALLOW: [STT_MODEL_ID, "openai/whisper-1"] }).status, "FAIL");
});

test("an injected caller-models stub without a brain list blocks dispatch (B-03)", () => {
  const d = dir();
  const ledger = healthyLedger(d);
  const stub = { ...callerModels, BRAIN_ALLOW: undefined };
  const report = runPreflight({ evidenceDir: d, evidence: fullEvidence(d), env: okEnv(d, ledger), cm: stub, budget: budgetOf(2) });
  assert.ok(report.blocking_ids.includes("B-03"));
  assert.equal(report.dispatch_allowed, false);
});

test("P-11: refuses IN_PROGRESS, unresolved FAILED-STOP, halt markers, and a lock; accepts a healthy non-new ledger", () => {
  const d = dir();
  const healthy = healthyLedger(d);
  const before = readFileSync(healthy, "utf8");
  assert.equal(checkLedger(healthy).status, "PASS", checkLedger(healthy).detail);
  assert.equal(readFileSync(healthy, "utf8"), before, "the live ledger is never written by the mock canary");
  assert.equal(existsSync(`${healthy}.lock`), false);
  const fresh = join(d, "fresh.json");
  writeFileSync(fresh, JSON.stringify({ campaign: AH_CAMPAIGN.id, cap: AH_CAMPAIGN.hardCalls, calls: 0, history: [], minutes_used: 0, est_cost_usd: 0 }));
  assert.equal(checkLedger(fresh).status, "PASS");
  const running = healthyLedger(join(dir()), { extra: {} });
  const runningState = JSON.parse(readFileSync(running, "utf8"));
  runningState.history.push({ call: "AH-02", reservation_id: "r2", status: "IN_PROGRESS", round: 1 });
  runningState.calls = 2;
  writeFileSync(running, JSON.stringify(runningState));
  assert.equal(checkLedger(running).status, "FAIL");
  const failed = join(dir(), "failed.json");
  const failedState = JSON.parse(readFileSync(healthy, "utf8"));
  failedState.history.push({ call: "AH-02", reservation_id: "r3", status: "FAILED-STOP", round: 1, usage_reconciled: true });
  failedState.calls = 2;
  writeFileSync(failed, JSON.stringify(failedState));
  assert.equal(checkLedger(failed).status, "FAIL");
  writeFileSync(`${healthy}.halt`, "{}");
  assert.equal(checkLedger(healthy).status, "FAIL");
  assert.equal(checkLedger("relative.json").status, "FAIL");
});

test("W-01 is a warning: it never blocks dispatch", () => {
  const other = { ...callerModels, STT_ALLOW: ["fish-audio/transcribe-2-pro:free"] };
  assert.equal(checkSttWarning({}).status, "PASS"); // the pinned model is the recorded live paid one
  assert.equal(checkSttWarning({}, other).status, "WARN");
  assert.equal(checkSttWarning({ "W-01": { stt_provider_live: true } }, other).status, "PASS");
  assert.equal(checkSttWarning({ "W-01": { stt_provider_live: false } }).status, "WARN"); // the run saw it down
  const d = dir();
  const ledger = healthyLedger(d);
  const evidence = { ...fullEvidence(d), "W-01": { stt_provider_live: false } };
  const report = runPreflight({ evidenceDir: d, evidence, env: okEnv(d, ledger), budget: budgetOf(2) });
  assert.deepEqual(report.warning_ids, ["W-01"]);
  assert.equal(report.dispatch_allowed, true, formatReport(report));
});

test("L-27: the captured window and the worker value must both equal AH_SPEND.modelContextTokens", () => {
  const d = dir();
  const row = P_ROWS.find((r) => r.id === "L-27");
  const rel = evidenceFile(d, "L-27.json");
  const good = { pass: true, evidence: rel, input_token_limit: AH_SPEND.modelContextTokens, CALL_MODEL_CONTEXT_TOKENS: AH_SPEND.modelContextTokens };
  assert.equal(checkEvidenceRow(row, good, d).status, "PASS");
  assert.equal(checkEvidenceRow(row, { ...good, input_token_limit: 16384 }, d).status, "FAIL");
  assert.equal(checkEvidenceRow(row, { ...good, CALL_MODEL_CONTEXT_TOKENS: 16384 }, d).status, "FAIL");
  const { CALL_MODEL_CONTEXT_TOKENS: _omitted, ...missing } = good;
  assert.equal(checkEvidenceRow(row, missing, d).status, "FAIL");
  assert.equal(checkEvidenceRow(row, { ...good, input_token_limit: String(AH_SPEND.modelContextTokens) }, d).status, "FAIL");
});

test("L-28: the Hub evidence must name admission_required and acc-ah-protocol", () => {
  const d = dir();
  const row = P_ROWS.find((r) => r.id === "L-28");
  const rel = evidenceFile(d, "L-28.json");
  const good = { pass: true, evidence: rel, refusal_code: "admission_required", GUEST_CAMPAIGN: "acc-ah-protocol" };
  assert.equal(checkEvidenceRow(row, good, d).status, "PASS");
  assert.equal(checkEvidenceRow(row, { ...good, refusal_code: "forbidden" }, d).status, "FAIL");
  assert.equal(checkEvidenceRow(row, { ...good, GUEST_CAMPAIGN: "acc-voice-phase1" }, d).status, "FAIL");
  assert.equal(checkEvidenceRow(row, undefined, d).status, "FAIL");
});

// ---- report --------------------------------------------------------------------------------------------------

test("P-rows cover P-01..P-16 and the L-27 and L-28 blocking rows exactly", () => {
  const ids = Array.from({ length: 16 }, (_, i) => `P-${String(i + 1).padStart(2, "0")}`);
  assert.deepEqual(P_ROWS.map((r) => r.id), [...ids, "L-27", "L-28"]);
  assert.ok(P_ROWS.every((r) => r.kind !== "deferred"), "no row is deferred any more");
});

test("full evidence, a healthy ledger and a budget allow dispatch; a missing L-27 blocks it", () => {
  const d = dir();
  const ledger = healthyLedger(d);
  const report = runPreflight({ evidenceDir: d, evidence: fullEvidence(d), env: okEnv(d, ledger), budget: budgetOf(2) });
  assert.equal(report.coverage_complete, true);
  assert.deepEqual(report.blocking_ids, [], formatReport(report));
  assert.equal(report.dispatch_allowed, true, formatReport(report));
  assert.equal(report.dispatch_blocked_reason, null);
  assert.equal(report.probe.pass, true);
  assert.match(formatReport(report), /DISPATCH ALLOWED/);
  const ev = fullEvidence(d);
  delete ev["L-27"];
  const blocked = runPreflight({ evidenceDir: d, evidence: ev, env: okEnv(d, ledger), budget: budgetOf(2) });
  assert.deepEqual(blocked.blocking_ids, ["L-27"]);
  assert.equal(blocked.dispatch_allowed, false);
});

test("a budget that is not admissible on the live ledger blocks dispatch through B-06 and P-09", () => {
  const d = dir();
  const ledger = healthyLedger(d, { est: 6 });
  const report = runPreflight({ evidenceDir: d, evidence: fullEvidence(d), env: okEnv(d, ledger), budget: budgetOf(2) });
  assert.deepEqual(report.blocking_ids, ["P-09", "B-06"], formatReport(report));
  assert.equal(report.dispatch_allowed, false);
});

test("missing live evidence and keys are named among the failing rows", () => {
  const d = dir();
  const ev = fullEvidence(d);
  delete ev["P-03"];
  const report = runPreflight({ evidenceDir: d, evidence: ev, env: {} });
  assert.ok(report.blocking_ids.includes("P-03"));
  assert.ok(report.blocking_ids.includes("B-05"));
  assert.match(formatReport(report), /DISPATCH BLOCKED/);
});

test("a probe error fails the single P-10 row and keeps the reason", () => {
  const d = dir();
  writeFileSync(join(d, "p10"), "not a folder");
  const report = runPreflight({ evidenceDir: d, evidence: fullEvidence(d), env: {} });
  const p10 = report.rows.filter((r) => r.id === "P-10");
  assert.equal(p10.length, 1);
  assert.equal(p10[0].status, "FAIL");
  assert.match(p10[0].detail, /probe error/);
});

test("runPreflight refuses a relative evidence folder and a non-object evidence", () => {
  assert.throws(() => runPreflight({ evidenceDir: "relative/dir" }), /absolute/);
  assert.throws(() => runPreflight({ evidenceDir: dir(), evidence: [] }), /JSON object/);
});

test("buildReport allows dispatch only with full coverage and no FAIL; a WARN never blocks", () => {
  assert.equal(buildReport([]).dispatch_allowed, false);
  const rows = P_ROWS.map((r) => ({ id: r.id, title: r.title, status: "PASS", detail: "", evidence: null }));
  assert.equal(buildReport(rows).dispatch_allowed, true);
  assert.equal(buildReport([...rows, { id: "W-01", title: "", status: "WARN", detail: "", evidence: null }]).dispatch_allowed, true);
  assert.equal(buildReport(rows.slice(1)).dispatch_allowed, false, "coverage is required");
  assert.equal(buildReport([...rows.slice(1), { ...rows[0], status: "FAIL" }]).dispatch_allowed, false);
});

test("CLI: exits 1 with no evidence, writes every row to the report, prints no key value", () => {
  const d = dir();
  const secret = "zz-cli-secret-value-456";
  const res = spawnSync(process.execPath, [CLI, "--evidence-dir", d], {
    encoding: "utf8",
    env: { ...process.env, ACC_VOICE_CALL_COUNTER: "", ACC_D05_PASSWORD: secret, ACC_VOICE_ENV_FILE: "" },
  });
  assert.equal(res.status, 1, res.stderr);
  assert.ok(!res.stdout.includes(secret) && !res.stderr.includes(secret));
  const report = JSON.parse(readFileSync(join(d, "preflight-report.json"), "utf8"));
  assert.equal(report.dispatch_allowed, false);
  assert.ok(!JSON.stringify(report).includes(secret));
  assert.deepEqual(report.rows.map((r) => r.id), [...P_ROWS.map((r) => r.id), "B-01", "B-02", "B-03", "B-04", "B-05", "B-06", "W-01"]);
});

test("CLI: exits 0 when every blocking row passes, and refuses a missing --budget", () => {
  const d = dir();
  const ledger = healthyLedger(d);
  const env = { ...process.env, ...okEnv(d, ledger), ACC_WORKER_CONTAINER: "" };
  writeFileSync(join(d, "budget.json"), JSON.stringify(budgetOf(2)));
  writeFileSync(join(d, "preflight-evidence.json"), JSON.stringify(fullEvidence(d)));
  const ok = spawnSync(process.execPath, [CLI, "--evidence-dir", d], { encoding: "utf8", env });
  assert.equal(ok.status, 0, ok.stdout + ok.stderr);
  const missing = spawnSync(process.execPath, [CLI, "--evidence-dir", d, "--budget", join(d, "nope.json")], { encoding: "utf8", env });
  assert.equal(missing.status, 2);
});

test("CLI: relative paths are refused with exit 2", () => {
  const res = spawnSync(process.execPath, [CLI, "--evidence-dir", "relative"], { encoding: "utf8" });
  assert.equal(res.status, 2);
});
