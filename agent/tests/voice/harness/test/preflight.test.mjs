// Offline tests for the preflight kit: P-10 media probe and control, the evidence rows, model allow-list, paid-fallback
// refusal, key presence by name, the always-refused dispatch and the report runner. No network, no browser, no keys.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import * as callerModels from "../lib/caller-models.mjs";
import { AH_CAMPAIGN } from "../lib/campaigns.mjs";
import {
  P_ROWS, BRAIN_MODEL_ID, REQUIRED_KEY_NAMES, P10_MEDIA_MIN, DISPATCH_BLOCKED_REASON,
  runPreflight, buildReport, formatReport, checkCaps, checkDispatches, checkModelAllowList,
  checkNoPaidFallback, checkKeyNames, checkP10, checkEvidenceRow, evaluateP10Scores, validateEvidencePath,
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
const fullEvidence = (root) => {
  const ev = {};
  for (const row of P_ROWS) {
    if (row.kind !== "evidence") continue;
    const rel = evidenceFile(root, `${row.id}.json`);
    ev[row.id] = row.id === "P-13" ? { pass: true, evidence: rel, open_blockers: 0 } : { pass: true, evidence: rel };
  }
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

// ---- report --------------------------------------------------------------------------------------------------

test("P-rows cover P-01..P-14 exactly", () => {
  assert.deepEqual(P_ROWS.map((r) => r.id), Array.from({ length: 14 }, (_, i) => `P-${String(i + 1).padStart(2, "0")}`));
});

test("full evidence still refuses dispatch: only the deferred budget and ledger rows fail", () => {
  const d = dir();
  const ev = fullEvidence(d);
  // An evidence entry cannot turn a deferred row into a PASS.
  for (const id of ["P-09", "P-11"]) ev[id] = { pass: true, evidence: evidenceFile(d, `${id}.json`) };
  const env = Object.fromEntries(REQUIRED_KEY_NAMES.map((n) => [n, "present"]));
  const report = runPreflight({ evidenceDir: d, evidence: ev, env });
  assert.equal(report.coverage_complete, true);
  assert.deepEqual(report.blocking_ids, ["P-09", "P-11"], formatReport(report));
  assert.equal(report.dispatch_allowed, false);
  assert.equal(report.dispatch_blocked_reason, DISPATCH_BLOCKED_REASON);
  assert.equal(report.probe.pass, true);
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

test("buildReport never allows dispatch, with no rows or with every row passing", () => {
  assert.equal(buildReport([]).dispatch_allowed, false);
  const rows = P_ROWS.map((r) => ({ id: r.id, title: r.title, status: "PASS", detail: "", evidence: null }));
  assert.equal(buildReport(rows).dispatch_allowed, false);
});

test("CLI: exits 1, writes every row to the report, prints no key value", () => {
  const d = dir();
  const secret = "zz-cli-secret-value-456";
  const res = spawnSync(process.execPath, [CLI, "--evidence-dir", d], {
    encoding: "utf8",
    env: { ...process.env, LIVEKIT_API_SECRET: secret, GOOGLE_API_KEY: secret },
  });
  assert.equal(res.status, 1, res.stderr);
  assert.ok(!res.stdout.includes(secret) && !res.stderr.includes(secret));
  const report = JSON.parse(readFileSync(join(d, "preflight-report.json"), "utf8"));
  assert.equal(report.dispatch_allowed, false);
  assert.ok(!JSON.stringify(report).includes(secret));
  assert.deepEqual(report.rows.map((r) => r.id), [...P_ROWS.map((r) => r.id), "B-01", "B-02", "B-03", "B-04", "B-05"]);
});

test("CLI: relative paths are refused with exit 2", () => {
  const res = spawnSync(process.execPath, [CLI, "--evidence-dir", "relative"], { encoding: "utf8" });
  assert.equal(res.status, 2);
});
