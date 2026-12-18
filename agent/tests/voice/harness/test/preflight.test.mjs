// Offline tests for the preflight kit: P-10 media probe and control, the P-01..P-14 report, budget and ledger checks,
// model allow-list, paid-fallback refusal, key presence by name, and the report runner. No network, no browser, no keys.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync, existsSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import * as callerModels from "../lib/caller-models.mjs";
import { AH_CAMPAIGN, LEGACY_CAMPAIGN_ID } from "../lib/campaigns.mjs";
import {
  reserveAhCall, finalizeAhReservation, DONE,
} from "../lib/counter.mjs";
import {
  P_ROWS, BRAIN_MODEL_ID, TTS_MODEL_ID, STT_MODEL_ID, REQUIRED_KEY_NAMES, P10_MEDIA_MIN,
  runPreflight, buildReport, formatReport, checkBudgetFile, checkCaps, checkDispatches, checkModelAllowList,
  checkNoPaidFallback, checkKeyNames, checkLedger, checkP10, checkEvidenceRow, evaluateP10Scores, validateEvidencePath,
} from "../lib/preflight.mjs";
import {
  encodePcm16Wav, parsePcm16Wav, audioStats, classifyAudio, buildProbeSignal, runMediaProbe,
  PROBE_SAMPLE_RATE, PROBE_SECONDS, PROBE_BEEPS, PROBE_FILES,
} from "../lib/preflight-media.mjs";

const here = fileURLToPath(new URL(".", import.meta.url));
const CLI = join(here, "..", "preflight-report.mjs");
const dir = () => mkdtempSync(join(tmpdir(), "acc-preflight-test-"));
const brainCm = { ...callerModels, BRAIN_ALLOW: Object.freeze([BRAIN_MODEL_ID]) };
const allowList = [TTS_MODEL_ID, STT_MODEL_ID, BRAIN_MODEL_ID];
const goodBudget = () => ({
  models: [TTS_MODEL_ID, STT_MODEL_ID, BRAIN_MODEL_ID],
  calls: Array.from({ length: 32 }, (_, i) => ({ callId: `AH-${String(i + 1).padStart(2, "0")}`, round: 1, worst_case_seconds: 360 })),
});
const freshLedger = (extra = {}) => {
  const d = dir();
  const path = join(d, "call-counter.json");
  writeFileSync(path, JSON.stringify({ campaign: AH_CAMPAIGN.id, cap: AH_CAMPAIGN.hardCalls, calls: 0, history: [], minutes_used: 0, est_cost_usd: 0, ...extra }, null, 2));
  return path;
};
// Writes an evidence file under the run folder and returns its relative name.
const evidenceFile = (root, name) => {
  mkdirSync(join(root, "live"), { recursive: true });
  writeFileSync(join(root, "live", name), "{\"ok\":true}\n");
  return `live/${name}`;
};
const fullEvidence = (root) => {
  const ev = {};
  for (const row of P_ROWS) {
    if (row.kind === "media" || row.kind === "ledger") continue;
    const rel = evidenceFile(root, `${row.id}.json`);
    ev[row.id] = row.id === "P-13" ? { pass: true, evidence: rel, open_blockers: 0 } : { pass: true, evidence: rel };
  }
  ev["P-09"] = { pass: true, evidence: evidenceFile(root, "P-09-captures.json") };
  ev["P-10"] = { scores: { media: { correct: 5, total: 5 }, control: { correct: 0, total: 5 } }, evidence: evidenceFile(root, "P-10-review.json") };
  return ev;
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

// ---- budget and ledger ---------------------------------------------------------------------------------------

test("caps: US$6.50 stop, US$7.50 hard, 300 minutes; dispatches 34 = 32 + 2", () => {
  assert.equal(checkCaps().status, "PASS");
  assert.equal(checkDispatches().status, "PASS");
  assert.equal(checkCaps({ ...AH_CAMPAIGN, hardStopUsd: 6 }).status, "FAIL");
  assert.equal(checkCaps({ ...AH_CAMPAIGN, geminiMinutesCap: 260 }).status, "FAIL");
  assert.equal(checkDispatches({ ...AH_CAMPAIGN, hardCalls: 35 }).status, "FAIL");
  assert.equal(checkDispatches({ ...AH_CAMPAIGN, rerunReserve: 3 }).status, "FAIL");
});

test("model allow-list: the brain model must be exported; fails closed when it is not", () => {
  assert.equal(checkModelAllowList(brainCm).status, "PASS");
  const missing = checkModelAllowList(callerModels);
  assert.equal(missing.status, "FAIL");
  assert.match(missing.detail, /brain allow-list/);
  assert.equal(checkModelAllowList({ ...brainCm, BRAIN_ALLOW: [BRAIN_MODEL_ID.replace(":free", "")] }).status, "FAIL");
  assert.equal(checkModelAllowList({ ...brainCm, TTS_ALLOW: ["fish-audio/s3-pro"] }).status, "FAIL");
});

test("no paid fallback: real module refuses the Gemini flag and paid twins", () => {
  assert.equal(checkNoPaidFallback(brainCm).status, "PASS");
  const leaky = { ...brainCm, assertNoGeminiFallback: () => {} };
  assert.equal(checkNoPaidFallback(leaky).status, "FAIL");
});

test("key presence reports names and present/missing only", () => {
  const SECRET = "zz-secret-value-never-printed-123";
  const env = Object.fromEntries(REQUIRED_KEY_NAMES.map((n) => [n, "x-present"]));
  env.LIVEKIT_API_SECRET = SECRET;
  const ok = checkKeyNames(env);
  assert.equal(ok.status, "PASS");
  assert.ok(!ok.detail.includes(SECRET));
  assert.ok(!JSON.stringify(ok).includes(SECRET));
  assert.equal(checkKeyNames({}).status, "FAIL");
  assert.equal(checkKeyNames({ ...env, GOOGLE_API_KEY: "   " }).status, "FAIL");
});

test("budget.json: good plan passes; over the hard cap, unknown model, too many calls fail", () => {
  const opts = { allowList };
  assert.equal(checkBudgetFile(goodBudget(), opts).status, "PASS");
  assert.equal(checkBudgetFile(null, opts).status, "FAIL");
  const big = goodBudget();
  big.calls = Array.from({ length: 32 }, () => ({ callId: "x", round: 1, worst_case_seconds: 600 }));
  // 32 * 10 min = 320 minutes, over the 300-minute cap: the minutes cap binds before the US$7.50 hard cap.
  assert.equal(checkBudgetFile(big, opts).status, "FAIL");
  assert.match(checkBudgetFile(big, opts).detail, /minutes/);
  const over = { ...goodBudget(), calls: Array.from({ length: 32 }, () => ({ callId: "x", round: 1, worst_case_seconds: 600, extra_usd: 0.5 })) };
  assert.equal(checkBudgetFile(over, opts).status, "FAIL");
  const unknown = { ...goodBudget(), models: [...goodBudget().models, "fish-audio/s3-pro"] };
  assert.equal(checkBudgetFile(unknown, opts).status, "FAIL");
  const tooMany = { ...goodBudget(), calls: Array.from({ length: 33 }, () => ({ callId: "x", round: 1, worst_case_seconds: 360 })) };
  assert.equal(checkBudgetFile(tooMany, opts).status, "FAIL");
  const badCall = { ...goodBudget(), calls: [{ callId: "x", round: 1, worst_case_seconds: 30 }] };
  assert.equal(checkBudgetFile(badCall, opts).status, "FAIL");
});

test("budget.json: a plan above the stop-and-report line still passes when under the hard cap, and says so", () => {
  // 32 * 9 min = 288 minutes (under 300) and US$6.62 (above the US$6.50 stop line, under the US$7.50 hard cap).
  const b = { ...goodBudget(), calls: Array.from({ length: 32 }, () => ({ callId: "x", round: 1, worst_case_seconds: 540 })) };
  const r = checkBudgetFile(b, { allowList });
  assert.equal(r.status, "PASS");
  assert.match(r.detail, /stop-and-report/);
});

test("ledger check: fresh campaign passes and leaves no files behind", () => {
  const path = freshLedger();
  assert.equal(checkLedger(path).status, "PASS");
  assert.equal(existsSync(`${path}.lock`), false);
  assert.equal(existsSync(join(path, "..", "call-counter.json.halt")), false);
});

test("ledger check: lock, halt, missing, non-new and wrong-campaign ledgers fail", () => {
  const path = freshLedger();
  writeFileSync(`${path}.lock`, "");
  assert.equal(checkLedger(path).status, "FAIL");
  rmSync(`${path}.lock`);
  writeFileSync(`${path}.halt`, "{}");
  assert.equal(checkLedger(path).status, "FAIL");
  rmSync(`${path}.halt`);
  assert.equal(checkLedger(path).status, "PASS");
  assert.equal(checkLedger(join(dir(), "absent.json")).status, "FAIL");
  assert.equal(checkLedger(null).status, "FAIL");
  const used = freshLedger();
  const r = reserveAhCall(used, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  finalizeAhReservation(used, r.reservationId, { status: DONE, minutes: 0 });
  assert.equal(checkLedger(used).status, "FAIL");
  const wrong = freshLedger({ campaign: LEGACY_CAMPAIGN_ID });
  assert.equal(checkLedger(wrong).status, "FAIL");
});

// ---- report --------------------------------------------------------------------------------------------------

test("P-rows cover P-01..P-14 exactly", () => {
  assert.deepEqual(P_ROWS.map((r) => r.id), Array.from({ length: 14 }, (_, i) => `P-${String(i + 1).padStart(2, "0")}`));
});

test("full evidence and a good budget and ledger allow dispatch", () => {
  const d = dir();
  const report = runPreflight({
    evidenceDir: d,
    evidence: fullEvidence(d),
    budget: goodBudget(),
    ledgerPath: freshLedger(),
    env: Object.fromEntries(REQUIRED_KEY_NAMES.map((n) => [n, "present"])),
    cm: brainCm,
  });
  assert.equal(report.coverage_complete, true);
  assert.equal(report.fail_count, 0, formatReport(report));
  assert.equal(report.dispatch_allowed, true);
  assert.equal(report.probe.pass, true);
});

test("missing live evidence blocks dispatch and names the blocking rows", () => {
  const d = dir();
  const ev = fullEvidence(d);
  delete ev["P-03"];
  const report = runPreflight({ evidenceDir: d, evidence: ev, budget: goodBudget(), ledgerPath: freshLedger(), env: {}, cm: brainCm });
  assert.equal(report.dispatch_allowed, false);
  assert.ok(report.blocking_ids.includes("P-03"));
  assert.ok(report.blocking_ids.includes("B-05"));
  assert.match(formatReport(report), /DISPATCH BLOCKED/);
});

test("the current caller-models module (no brain allow-list yet) blocks dispatch", () => {
  const d = dir();
  const report = runPreflight({ evidenceDir: d, evidence: fullEvidence(d), budget: goodBudget(), ledgerPath: freshLedger(), env: {}, cm: callerModels });
  assert.equal(report.dispatch_allowed, false);
  assert.ok(report.blocking_ids.includes("B-03"));
});

test("runPreflight refuses a relative evidence folder and a non-object evidence", () => {
  assert.throws(() => runPreflight({ evidenceDir: "relative/dir" }), /absolute/);
  assert.throws(() => runPreflight({ evidenceDir: dir(), evidence: [] }), /JSON object/);
});

test("buildReport with no rows never allows dispatch", () => {
  assert.equal(buildReport([]).dispatch_allowed, false);
});

test("CLI: no evidence exits 1, writes the report, prints no key value", () => {
  const d = dir();
  const led = freshLedger();
  const secret = "zz-cli-secret-value-456";
  const res = spawnSync(process.execPath, [CLI, "--evidence-dir", d, "--ledger", led], {
    encoding: "utf8",
    env: { ...process.env, LIVEKIT_API_SECRET: secret, GOOGLE_API_KEY: secret },
  });
  assert.equal(res.status, 1, res.stderr);
  assert.ok(!res.stdout.includes(secret) && !res.stderr.includes(secret));
  const report = JSON.parse(readFileSync(join(d, "preflight-report.json"), "utf8"));
  assert.equal(report.dispatch_allowed, false);
  assert.ok(!JSON.stringify(report).includes(secret));
  assert.equal(report.rows.length, P_ROWS.length + 6);
});

test("runPreflight: a probe error yields exactly one P-10 row, FAIL, carrying the error", () => {
  const d = dir();
  const report = runPreflight({ evidenceDir: d, evidence: fullEvidence(d), budget: goodBudget(), ledgerPath: freshLedger(), env: {}, cm: brainCm, probeSeconds: -1 });
  const p10 = report.rows.filter((r) => r.id === "P-10");
  assert.equal(p10.length, 1);
  assert.equal(p10[0].status, "FAIL");
  assert.match(p10[0].detail, /probe error/);
  assert.equal(report.dispatch_allowed, false);
});

test("CLI: a --budget path that does not exist is refused with exit 2", () => {
  const d = dir();
  const res = spawnSync(process.execPath, [CLI, "--evidence-dir", d, "--ledger", freshLedger(), "--budget", join(dir(), "absent.json")], { encoding: "utf8" });
  assert.equal(res.status, 2);
});

test("CLI: relative paths are refused with exit 2", () => {
  const res = spawnSync(process.execPath, [CLI, "--evidence-dir", "relative"], { encoding: "utf8" });
  assert.equal(res.status, 2);
});

