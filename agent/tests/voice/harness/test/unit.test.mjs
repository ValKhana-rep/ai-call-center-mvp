// Hermetic tests for the harness logic. No network, no browser, no LiveKit, no secrets.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { createHmac } from "node:crypto";
import { spawnSync } from "node:child_process";
import { parseDotenv, loadNamedKeys } from "../lib/env.mjs";
import { makeRedactor } from "../lib/redact.mjs";
import { AH_CAMPAIGN } from "../lib/campaigns.mjs";
import { parseAgentState, parseRpcResult } from "../lib/state.mjs";
import { reserveCall, CallCapReached, readCounter, resolveLedgerPath, LEDGER_ENV, CAMPAIGN_ID, DEFAULT_CALL_CAP, upgradeCap } from "../lib/counter.mjs";
import { debugRefusal } from "../lib/guard.mjs";
import { gateBeforeMint } from "../lib/gate.mjs";
import { purgeLeaks, buildRefusalReport } from "../lib/leaks.mjs";
import { decodeClaims, mintParticipantToken } from "../lib/mint.mjs";
import { loadScenario, ALLOWED_CLICKS } from "../lib/scenario.mjs";
import { describeWav } from "../lib/wavs.mjs";
import { snapshotProblem, snapshotFileProblem, baselineMismatch, resolveBaselineCounts, REQUIRED_COUNTS, LISTED_METRICS, snapshotFreshProblem, PRERUN_MAX_AGE_MS } from "../lib/baseline.mjs";
import { markFailedStop, finalizeReservation, finishReservation, reserveCallRecord, writeHaltMarker, haltPathFor, FAILED_STOP, IN_PROGRESS, DONE, STOP_RULES } from "../lib/counter.mjs";
import { stopRuleForLine, scanText, createStopWatcher, createCallLogWatcher, createMultiWatcher, createLogTail, waitForCallLog, isCallLogCommittedLine, CALL_LOG_WAIT_MS, exitCodeForStatus, STOP_RULE_NAMES, STOP_REASON_RULES, STOP_PATTERNS, PROVIDER_HOST_RE } from "../lib/stoprules.mjs";
import { appendFileSync, readdirSync, unlinkSync, renameSync } from "node:fs";
import { assertLiveWavs, assertBookingWindow, DATED_WAVS } from "../lib/scenario.mjs";
import { settleRun, holdReservation } from "../lib/counter.mjs";
import { operatorExit, ledgerFailureLines, LEDGER_NOT_FINALIZED_EXIT, LEAK_REFUSAL_EXIT } from "../lib/exit.mjs";
import { createHash } from "node:crypto";
import { closeBrowserForCoverage, createRemoteAudioSaver } from "../lib/teardown.mjs";
import { gapRemainingMs, offsetSample, summarizeClock, startSampleProblem, buildMarkers, buildOrderingCapture, fetchClockSample, waitNextMs, MARKER_EVENT_KINDS, TOLERANCE_S, MIN_GAP_MS as GAP_MS, CAPTURE_SCHEMA, RTT_CAP_MS } from "../lib/timing.mjs";
import { synthesizeEvents, syntheticSample } from "../ordering-dry-run.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const WAV_DIR = join(HERE, "..", "..", "wavs");
const HARNESS = join(HERE, "..");
const tmp = () => mkdtempSync(join(tmpdir(), "acc-harness-test-"));
// The recorded call 1 reservation (the campaign's first entry; the real ledger uses the `call` key).
const CALL_ONE = { call: "call1", reserved_at: "2026-12-08T01:49:41.639Z" };
// A campaign ledger in the owner's format. `campaign` is present here; the existing file may omit it.
const campaignLedger = (history = [CALL_ONE], extra = {}) => ({ campaign: CAMPAIGN_ID, cap: 3, calls: history.length, history, ...extra });
// The harness never creates the ledger; tests write one to a temp folder as a stand-in for the operator's file.
const writeLedger = (path, state = campaignLedger()) => writeFileSync(path, JSON.stringify(state));
const runNode = (args, env = {}) => {
  const clean = { PATH: process.env.PATH || "", SYSTEMROOT: process.env.SYSTEMROOT || "" };
  return spawnSync(process.execPath, args, { cwd: HARNESS, env: { ...clean, ...env }, encoding: "utf8", timeout: 20000 });
};

test("dotenv parser keeps values, skips comments and blanks, strips quotes", () => {
  const out = parseDotenv('# c\n\nLIVEKIT_URL="wss://x.example"\nGOOGLE_API_KEY=abc=def\nEMPTY=\n');
  assert.equal(out.LIVEKIT_URL, "wss://x.example");
  assert.equal(out.GOOGLE_API_KEY, "abc=def");
  assert.equal(out.EMPTY, "");
});

test("loadNamedKeys loads only the named keys and reports names, not values", () => {
  const dir = tmp();
  const f = join(dir, "e.env");
  writeFileSync(f, "LIVEKIT_URL=wss://a\nLIVEKIT_API_KEY=k1\nFRAPPE_RECEPTIONIST_API_SECRET=never\n");
  const target = {};
  const r = loadNamedKeys(f, target, ["LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"]);
  assert.deepEqual(r.loaded, ["LIVEKIT_URL", "LIVEKIT_API_KEY"]);
  assert.deepEqual(r.empty, ["LIVEKIT_API_SECRET"]);
  assert.equal("FRAPPE_RECEPTIONIST_API_SECRET" in target, false);
});

test("redactor masks secret values, JWT shapes and e-mail addresses", () => {
  const r = makeRedactor(["sup3rSecretValue"]);
  const text = r.redact("key sup3rSecretValue; mail alex.rivera@example.test; tok aaaaaaaaaaaa.bbbbbbbbbbbb.cccccccccccc");
  assert.ok(!text.includes("sup3rSecretValue"));
  assert.ok(!text.includes("alex.rivera@example.test"));
  assert.ok(text.includes("[JWT-REDACTED]"));
  assert.throws(() => r.assertClean("still sup3rSecretValue here", "x"), /secret value/);
  assert.throws(() => r.assertClean("aaaaaaaaaaaa.bbbbbbbbbbbb.cccccccccccc", "y"), /token-shaped/);
  assert.doesNotThrow(() => r.assertClean("nothing sensitive", "z"));
});

test("redactor ignores very short values (avoids masking ordinary text)", () => {
  const r = makeRedactor(["abc"]);
  assert.equal(r.redact("abc def"), "abc def");
});

test("agent state is read from the trailing parenthesis of #agent-state", () => {
  assert.equal(parseAgentState("agent-AJ_x (listening)"), "listening");
  assert.equal(parseAgentState("agent-AJ_x (speaking)  "), "speaking");
  assert.equal(parseAgentState("not in the room yet (waiting for dispatch)"), null);
  assert.equal(parseAgentState("more than one agent participant: RPCs disabled"), null);
  assert.equal(parseAgentState(null), null);
});

test("RPC result is the last column of a log line", () => {
  assert.equal(parseRpcResult("10:01:02 AM  receptionist.verification.submit  verified"), "verified");
  assert.equal(parseRpcResult("nothing"), null);
});

test("call counter enforces the cap of 3 and writes before use (call 1 already recorded)", () => {
  const path = join(tmp(), "call-counter.json");
  writeLedger(path);
  // Each reservation is finalized before the next one: an IN_PROGRESS entry blocks any other reservation.
  const first = reserveCallRecord(path, "call2", 3);
  assert.equal(first.calls, 2);
  finalizeReservation(path, first.reservationId, { status: DONE });
  const second = reserveCallRecord(path, "call3", 3);
  assert.equal(second.calls, 3);
  finalizeReservation(path, second.reservationId, { status: DONE });
  assert.throws(() => reserveCall(path, "call4", 3), CallCapReached);
  const state = readCounter(path);
  assert.equal(state.calls, 3);
  assert.equal(state.campaign, CAMPAIGN_ID, "campaign field carried forward unchanged");
  assert.deepEqual(state.history.map((h) => h.call), ["call1", "call2", "call3"]);
  assert.equal(existsSync(`${path}.lock`), false, "lock released after the last reservation");
});

test("counter refuses a cap other than 3", () => {
  const path = join(tmp(), "c.json");
  writeLedger(path);
  reserveCall(path, "call2", 3);
  assert.throws(() => reserveCall(path, "call3", 5), /counter cap is 3, expected 5/);
});

test("ledger binding: a zeroed ledger is refused and left unchanged", () => {
  const path = join(tmp(), "c.json");
  const body = { cap: 3, calls: 0, history: [] };
  writeFileSync(path, JSON.stringify(body));
  assert.throws(() => reserveCall(path, "call1", 3), /no recorded call1 reservation/);
  assert.deepEqual(JSON.parse(readFileSync(path, "utf8")), body);
  assert.equal(existsSync(`${path}.lock`), false);
});

test("ledger binding: a ledger whose history does not start with call1 is refused", () => {
  const path = join(tmp(), "c.json");
  const body = { cap: 3, calls: 1, history: [{ call: "call2", reserved_at: "x" }] };
  writeFileSync(path, JSON.stringify(body));
  assert.throws(() => reserveCall(path, "call3", 3), /must start with the recorded call1 reservation/);
  assert.deepEqual(JSON.parse(readFileSync(path, "utf8")), body);
});

test("ledger binding: a ledger for another campaign is refused", () => {
  const path = join(tmp(), "c.json");
  const body = campaignLedger([CALL_ONE], { campaign: "some-other-campaign" });
  writeFileSync(path, JSON.stringify(body));
  assert.throws(() => reserveCall(path, "call2", 3), /belongs to a different campaign/);
  assert.deepEqual(JSON.parse(readFileSync(path, "utf8")), body);
});

test("ledger binding: the existing format (no campaign field) is accepted only with call1 first", () => {
  const path = join(tmp(), "c.json");
  writeFileSync(path, JSON.stringify({ cap: 3, calls: 1, history: [{ call: "call1", reserved_at: "2026-12-08T01:49:41.639Z" }] }));
  assert.equal(reserveCall(path, "call2", 3), 2);
  assert.equal("campaign" in readCounter(path), false, "no campaign field is invented");
});

test("ledger binding: a matching campaign id with call1 first is accepted", () => {
  const path = join(tmp(), "c.json");
  writeLedger(path);
  assert.equal(reserveCall(path, "call2", 3), 2);
});

test("missing ledger: reservation refuses and creates nothing", () => {
  const path = join(tmp(), "absent", "call-counter.json");
  assert.throws(() => reserveCall(path, "call1", 3), /does not exist; refusing to reserve/);
  assert.equal(existsSync(path), false);
  assert.throws(() => readCounter(path), /does not exist/);
});

test("ledger path comes only from ACC_VOICE_CALL_COUNTER: unset, relative, missing and run-root values are refused", () => {
  const dir = tmp();
  const ledger = join(dir, "call-counter.json");
  writeLedger(ledger);
  assert.throws(() => resolveLedgerPath({}), new RegExp(LEDGER_ENV));
  assert.throws(() => resolveLedgerPath({ [LEDGER_ENV]: "call-counter.json" }), /absolute path/);
  assert.throws(() => resolveLedgerPath({ [LEDGER_ENV]: join(dir, "missing.json") }), /does not name an existing file/);
  assert.throws(() => resolveLedgerPath({ [LEDGER_ENV]: dir }), /does not name an existing file/);
  // A run folder that holds a counter is ignored: no alternate path is consulted.
  mkdirSync(join(dir, "run"));
  writeLedger(join(dir, "run", "call-counter.json"));
  assert.throws(() => resolveLedgerPath({ ACC_VOICE_RUN_ROOT: join(dir, "run") }), new RegExp(LEDGER_ENV));
  assert.equal(resolveLedgerPath({ [LEDGER_ENV]: ledger, ACC_VOICE_RUN_ROOT: join(dir, "run") }), ledger);
});

test("live mode refuses the --counter flag and a missing ledger before any scenario or browser step", () => {
  const counter = runNode(["run-call.mjs", "--scenario", "scenarios/call1.yaml", "--counter", "x.json"]);
  assert.equal(counter.status, 2);
  assert.match(counter.stderr, /unknown argument --counter/);
  const noLedger = runNode(["run-call.mjs", "--scenario", "scenarios/call1.yaml", "--keys-file", "C:\\nonexistent.env", "--run-root", join(tmp(), "runs")]);
  assert.equal(noLedger.status, 2);
  assert.match(noLedger.stderr, new RegExp(LEDGER_ENV));
  // --keys-file reaches the script (Node 24 would otherwise consume --env-file itself).
  const ledger = join(tmp(), "call-counter.json");
  writeLedger(ledger);
  const noRoot = runNode(["run-call.mjs", "--scenario", "scenarios/call1.yaml", "--keys-file", "C:\nonexistent.env"], { ACC_VOICE_CALL_COUNTER: ledger });
  assert.equal(noRoot.status, 2);
  assert.match(noRoot.stderr, /needs --run-root/);
  // Live mode without the Q14 baseline stops before the browser, the snapshot and any reservation.
  const runRoot = join(tmp(), "runs");
  const noBaseline = runNode(["run-call.mjs", "--scenario", "scenarios/call1.yaml", "--keys-file", "C:\\nonexistent.env", "--run-root", runRoot], { ACC_VOICE_CALL_COUNTER: ledger });
  assert.equal(noBaseline.status, 2);
  assert.match(noBaseline.stderr, /ACC_VOICE_BASELINE is required/);
  assert.equal(readCounter(ledger).calls, 1, "no reservation without a baseline");
});

test("inconsistent ledger (calls differs from history length) is refused and left unchanged", () => {
  const path = join(tmp(), "c.json");
  const body = { cap: 3, calls: 2, history: [{ call: "call1", reserved_at: "x" }] };
  writeLedger(path, body);
  assert.throws(() => reserveCall(path, "call2", 3), /inconsistent/);
  assert.deepEqual(JSON.parse(readFileSync(path, "utf8")), body);
  assert.equal(existsSync(`${path}.lock`), false);
});

test("lock held: reservation refuses, the ledger is unchanged, and the foreign lock is not removed", () => {
  const path = join(tmp(), "c.json");
  writeLedger(path);
  const before = readFileSync(path, "utf8");
  writeFileSync(`${path}.lock`, "held by another process");
  assert.throws(() => reserveCall(path, "call1", 3), /locked/);
  assert.equal(readFileSync(path, "utf8"), before);
  assert.equal(readFileSync(`${path}.lock`, "utf8"), "held by another process");
});

test("lock is released when the cap is reached, so the refusal does not leave a stale lock", () => {
  const path = join(tmp(), "c.json");
  writeLedger(path, campaignLedger([CALL_ONE, { call: "call2" }, { call: "call3" }]));
  assert.throws(() => reserveCall(path, "call4", 3), CallCapReached);
  assert.equal(existsSync(`${path}.lock`), false);
});

test("baseline failure aborts before reservation: no reservation, the ledger is unchanged, no mint", async () => {
  const path = join(tmp(), "c.json");
  writeLedger(path);
  const before = readFileSync(path, "utf8");
  for (const snapshot of [async () => false, async () => { throw new Error("program missing"); }]) {
    // The caller mints only after the gate resolves, so a rejected gate means no token.
    let minted = false;
    await assert.rejects(async () => {
      await gateBeforeMint({ snapshot, reserve: () => reserveCall(path, "call1", 3) });
      minted = true;
    }, /baseline .* did not pass; no call reserved, no token minted/);
    assert.equal(minted, false);
  }
  assert.equal(readFileSync(path, "utf8"), before);
  assert.equal(existsSync(`${path}.lock`), false);
});

test("baseline pass reserves exactly once, after the snapshot, and returns the count", async () => {
  const path = join(tmp(), "c.json");
  writeLedger(path);
  const order = [];
  const calls = await gateBeforeMint({
    snapshot: async () => { order.push("snapshot"); return true; },
    reserve: () => { order.push("reserve"); return reserveCall(path, "call2", 3); },
  });
  assert.equal(calls, 2);
  assert.deepEqual(order, ["snapshot", "reserve"]);
  assert.equal(readCounter(path).calls, 2);
});

test("baseline gate: an invalid snapshot of any shape stops the run before reservation and mint", async () => {
  const path = join(tmp(), "c.json");
  writeLedger(path);
  const before = readFileSync(path, "utf8");
  const good = validSnapshot();
  const bad = {
    "null": null,
    "empty object": {},
    "array": [good],
    "null counts": { ...good, counts: null },
    "empty counts": { ...good, counts: {} },
    "array counts": { ...good, counts: [] },
    "name list length mismatch": { ...good, names: { ...good.names, appointments: [] } },
    "names missing": { counts: good.counts },
    "names null": { ...good, names: null },
    "metric list missing": { ...good, names: { ...good.names, events: undefined } },
  };
  for (const [name, body] of Object.entries(bad)) {
    let minted = false;
    let reserved = false;
    await assert.rejects(async () => {
      await gateBeforeMint({
        snapshot: async () => snapshotFileProblem(JSON.stringify(body)) === null,
        reserve: () => { reserved = true; return reserveCall(path, "call2", 3); },
      });
      minted = true;
    }, /baseline .* did not pass; no call reserved, no token minted/, name);
    assert.equal(reserved, false, `${name}: no reservation`);
    assert.equal(minted, false, `${name}: no mint`);
  }
  assert.equal(readFileSync(path, "utf8"), before);
  assert.equal(existsSync(`${path}.lock`), false);
});

test("contact <= total: 0 Appointments in total with 1 for the synthetic contact is refused, live and as baseline", async () => {
  const path = join(tmp(), "c.json");
  writeLedger(path);
  const before = readFileSync(path, "utf8");
  const broken = {
    ...validSnapshot(),
    counts: { ...validSnapshot().counts, appointments: 0, appointments_for_synthetic_contact: 1 },
    names: { ...validSnapshot().names, appointments: [] },
  };
  const text = JSON.stringify(broken);
  // Live snapshot: refused on its own, before any baseline comparison.
  assert.equal(snapshotFileProblem(text), "contact count appointments_for_synthetic_contact exceeds the total appointments");
  // Baseline snapshot: a baseline file with the same relation is not a complete snapshot.
  const dir = tmp();
  const baselinePath = join(dir, "q14-baseline.json");
  writeFileSync(baselinePath, text);
  assert.throws(() => resolveBaselineCounts({ ACC_VOICE_BASELINE: baselinePath }), /is not a complete snapshot: contact count/);
  // And through the gate: no reservation, no mint, ledger unchanged.
  let reserved = false;
  let minted = false;
  await assert.rejects(async () => {
    await gateBeforeMint({
      snapshot: async () => snapshotFileProblem(text, broken.counts) === null,
      reserve: () => { reserved = true; return reserveCall(path, "call2", 3); },
    });
    minted = true;
  }, /did not pass; no call reserved, no token minted/);
  assert.equal(reserved, false);
  assert.equal(minted, false);
  assert.equal(readFileSync(path, "utf8"), before);
});

test("baseline mismatch stops the run before reservation: the count differs from the Q14 baseline", async () => {
  const path = join(tmp(), "c.json");
  writeLedger(path);
  const before = readFileSync(path, "utf8");
  const current = JSON.stringify(validSnapshot());
  const baseline = { ...validSnapshot().counts, events: 2 };
  assert.equal(snapshotFileProblem(current, baseline), "count events differs from the baseline");
  await assert.rejects(
    gateBeforeMint({ snapshot: async () => snapshotFileProblem(current, baseline) === null, reserve: () => reserveCall(path, "call2", 3) }),
    /did not pass; no call reserved, no token minted/,
  );
  assert.equal(readFileSync(path, "utf8"), before);
});

test("snapshot validation: the good snapshot passes; each required count and each name list is checked", () => {
  const good = validSnapshot();
  assert.equal(snapshotProblem(good), null);
  assert.equal(snapshotFileProblem(JSON.stringify(good), good.counts), null);
  for (const key of REQUIRED_COUNTS) {
    const counts = { ...good.counts };
    delete counts[key];
    assert.match(snapshotProblem({ ...good, counts }), new RegExp(key), key);
    assert.match(snapshotProblem({ ...good, counts: { ...good.counts, [key]: -1 } }), /non-negative integer/, `${key} negative`);
    assert.match(snapshotProblem({ ...good, counts: { ...good.counts, [key]: 1.5 } }), /non-negative integer/, `${key} fraction`);
  }
  for (const key of LISTED_METRICS) {
    const names = { ...good.names };
    delete names[key];
    assert.match(snapshotProblem({ ...good, names }), new RegExp(`names ${key}`), key);
    assert.match(snapshotProblem({ ...good, names: { ...good.names, [key]: [""] } }), /not a name/, `${key} empty name`);
  }
  assert.equal(snapshotFileProblem("not json"), "snapshot is not valid JSON");
});

test("baseline file: ACC_VOICE_BASELINE must be absolute, existing and a complete snapshot", () => {
  const dir = tmp();
  const file = join(dir, "q14-baseline.json");
  assert.throws(() => resolveBaselineCounts({}), /ACC_VOICE_BASELINE is required/);
  assert.throws(() => resolveBaselineCounts({ ACC_VOICE_BASELINE: "q14.json" }), /must be an absolute path/);
  assert.throws(() => resolveBaselineCounts({ ACC_VOICE_BASELINE: file }), /does not name an existing file/);
  writeFileSync(file, JSON.stringify({ counts: { appointments: 1 } }));
  assert.throws(() => resolveBaselineCounts({ ACC_VOICE_BASELINE: file }), /not a complete snapshot/);
  writeFileSync(file, JSON.stringify(validSnapshot()));
  assert.deepEqual(resolveBaselineCounts({ ACC_VOICE_BASELINE: file }), validSnapshot().counts);
});

test("refusal report is built fresh from the leak list and carries only status, names and rules", () => {
  const report = buildRefusalReport("call1", "live", [{ file: "events.jsonl", rule: "secret value" }]);
  assert.deepEqual(Object.keys(report).sort(), ["leaks", "mode", "scenario", "status"]);
  assert.equal(report.status, "REFUSED_LEAK");
  assert.deepEqual(report.leaks, [{ file: "events.jsonl", rule: "secret value" }]);
  // The minimal report is itself scanned; a clean one passes.
  const { assertClean } = makeRedactor(["sup3rSecretValue"]);
  assert.doesNotThrow(() => assertClean(JSON.stringify(report, null, 2), "verdict.json"));
});

function validSnapshot() {
  return {
    label: "pre-run",
    counts: { appointments: 1, events: 1, ai_confirmations: 0, hd_tickets: 0, call_logs: 0, handoff_grants: 0, verification_challenges: 0, appointments_for_synthetic_contact: 0 },
    names: { appointments: ["APPT-1"], events: ["EV-1"], ai_confirmations: [], hd_tickets: [], call_logs: [], handoff_grants: [], verification_challenges: [] },
    contact: "synthetic",
  };
}

test("NODE_DEBUG and DEBUG refusals: any NODE_DEBUG value is refused, including child_process; the reason never echoes it", () => {
  assert.match(debugRefusal({ DEBUG: "pw:api" }), /DEBUG is set/);
  for (const value of ["http", "https", "net", "tls", "child_process", "fs", "https,net", "child_process,synthetic-marker-7Qz"]) {
    assert.match(debugRefusal({ NODE_DEBUG: value }), /NODE_DEBUG is set/, value);
  }
  assert.equal(debugRefusal({ NODE_DEBUG: "child_process,synthetic-marker-7Qz" }).includes("synthetic-marker"), false);
  assert.equal(debugRefusal({}), null);
  assert.equal(debugRefusal({ NODE_DEBUG: "" }), null);
  const refused = runNode(["gemini-model-check.mjs", "C:\\nonexistent.env"], { NODE_DEBUG: "https" });
  assert.equal(refused.status, 2);
  assert.match(refused.stdout, /NODE_DEBUG is set/);
  assert.equal(refused.stdout.includes("https"), false, "the value is not echoed");
  assert.equal(refused.stdout.includes("GOOGLE_API_KEY"), false);
});

test("NODE_DEBUG=child_process (synthetic marker) is refused at every mint entry point, and the marker is never echoed", async () => {
  const env = { NODE_DEBUG: "child_process,synthetic-marker-7Qz" };
  for (const args of [
    ["mint-token.mjs", "--dry-run", "--keys-file", "C:\\nonexistent.env"],
    ["run-call.mjs", "--scenario", "scenarios/call1.yaml", "--keys-file", "C:\\nonexistent.env", "--run-root", join(tmp(), "runs")],
  ]) {
    const r = runNode(args, env);
    assert.equal(r.status, 2, args[0]);
    assert.match(r.stderr + r.stdout, /NODE_DEBUG is set/, args[0]);
    assert.equal((r.stderr + r.stdout).includes("synthetic-marker"), false, args[0]);
  }
  // The mint function itself refuses too, before any lk child process is started.
  process.env.NODE_DEBUG = "child_process,synthetic-marker-7Qz";
  try {
    await assert.rejects(
      mintParticipantToken({ room: "r", identity: "i", env: {}, lkBin: "lk-does-not-exist" }),
      (err) => /NODE_DEBUG is set/.test(err.message) && !err.message.includes("synthetic-marker"),
    );
  } finally {
    delete process.env.NODE_DEBUG;
  }
});

test("leaking bundle file is deleted and only its name and rule are reported", () => {
  const dir = tmp();
  const leaking = join(dir, "events.jsonl");
  const token = "aaaaaaaaaaaa.bbbbbbbbbbbb.cccccccccccc";
  writeFileSync(leaking, `{"secret":"sup3rSecretValue"}\n`);
  writeFileSync(join(dir, "verdict.json"), "{}\n");
  writeFileSync(join(dir, "transcript.txt"), `token ${token}\n`);
  const { assertClean } = makeRedactor(["sup3rSecretValue"]);
  const files = [leaking, join(dir, "verdict.json"), join(dir, "transcript.txt")];
  const leaks = purgeLeaks(files, dir, assertClean);
  assert.deepEqual(leaks.map((l) => l.file).sort(), ["events.jsonl", "transcript.txt"]);
  assert.deepEqual(leaks.find((l) => l.file === "events.jsonl"), { file: "events.jsonl", rule: "secret value" });
  assert.deepEqual(leaks.find((l) => l.file === "transcript.txt"), { file: "transcript.txt", rule: "token-shaped string" });
  assert.equal(existsSync(leaking), false);
  assert.equal(existsSync(join(dir, "transcript.txt")), false);
  assert.equal(existsSync(join(dir, "verdict.json")), true, "clean file is kept");
  assert.equal(JSON.stringify(leaks).includes("sup3rSecretValue"), false);
  assert.equal(JSON.stringify(leaks).includes(token), false);
});

test("leak scanner covers every bundle file, including .log (finding 5)", () => {
  const dir = tmp();
  const leakingLog = join(dir, "worker-container.log");
  writeFileSync(leakingLog, `{"secret":"sup3rSecretValue"}\n`);
  const tokenLog = join(dir, "other.log");
  writeFileSync(tokenLog, "token aaaaaaaaaaaa.bbbbbbbbbbbb.cccccccccccc\n");
  const cleanBin = join(dir, "capture.bin");
  writeFileSync(cleanBin, "plain bytes");
  const { assertClean } = makeRedactor(["sup3rSecretValue"]);
  const leaks = purgeLeaks([leakingLog, tokenLog, cleanBin], dir, assertClean);
  assert.deepEqual(leaks, [
    { file: "worker-container.log", rule: "secret value" },
    { file: "other.log", rule: "token-shaped string" },
  ]);
  assert.equal(existsSync(leakingLog), false, "a leaking .log is deleted");
  assert.equal(existsSync(tokenLog), false, "a token-shaped .log is deleted");
  assert.equal(existsSync(cleanBin), true, "a clean file is kept");
  assert.equal(JSON.stringify(leaks).includes("sup3rSecretValue"), false);
});

test("counter fails closed on a malformed calls field", () => {
  const cases = {
    missing: {},
    null: { calls: null },
    string: { calls: "1" },
    negative: { calls: -1 },
    fraction: { calls: 1.5 },
  };
  for (const [name, body] of Object.entries(cases)) {
    const path = join(tmp(), `${name}.json`);
    writeFileSync(path, JSON.stringify({ cap: 3, history: [], ...body }));
    assert.throws(() => reserveCall(path, "call1", 3), /refusing to reserve/, name);
    assert.deepEqual(JSON.parse(readFileSync(path, "utf8")), { cap: 3, history: [], ...body }, `${name} unchanged`);
  }
});

test("counter fails closed on a non-array history", () => {
  const path = join(tmp(), "c.json");
  writeFileSync(path, JSON.stringify({ cap: 3, calls: 0, history: "none" }));
  assert.throws(() => reserveCall(path, "call1", 3), /'history' must be an array/);
  writeFileSync(path, JSON.stringify({ cap: 3, calls: 0 }));
  assert.throws(() => reserveCall(path, "call1", 3), /'history' must be an array/);
});

test("token claims decode without the signature, and expose only non-secret fields", () => {
  const b64 = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
  const header = b64({ alg: "HS256", typ: "JWT" });
  const payload = b64({ video: { room: "acc-p1-c1-x", roomJoin: true }, sub: "autotest-caller-c1", iat: 1000, nbf: 1000, exp: 1900, roomConfig: { agents: [{ agentName: "ai-receptionist" }] } });
  const sig = createHmac("sha256", "test-only-key").update(`${header}.${payload}`).digest("base64url");
  const claims = decodeClaims(`${header}.${payload}.${sig}`);
  assert.deepEqual(claims, { room: "acc-p1-c1-x", roomJoin: true, identity: "autotest-caller-c1", ttl_seconds: 900, has_agent_dispatch: true });
  assert.ok(!JSON.stringify(claims).includes(sig));
});

test("scenarios validate: <=180 s, allowed actions, allowed click targets, manifest WAVs only", () => {
  const dir = tmp();
  const good = join(dir, "ok.yaml");
  writeFileSync(good, "id: t\nmax_seconds: 180\nsteps:\n  - {id: a, do: speak, wav: step02_opening_hours.wav}\n  - {id: b, do: click, selector: '#confirm'}\n");
  assert.equal(loadScenario(good, WAV_DIR).id, "t");
  const tooLong = join(dir, "long.yaml");
  writeFileSync(tooLong, "id: t\nmax_seconds: 200\nsteps:\n  - {id: a, do: hangup}\n");
  assert.throws(() => loadScenario(tooLong, WAV_DIR), /max_seconds/);
  const badClick = join(dir, "click.yaml");
  writeFileSync(badClick, "id: t\nmax_seconds: 60\nsteps:\n  - {id: a, do: click, selector: '#token'}\n");
  assert.throws(() => loadScenario(badClick, WAV_DIR), /selector not allowed/);
  const badWav = join(dir, "wav.yaml");
  writeFileSync(badWav, "id: t\nmax_seconds: 60\nsteps:\n  - {id: a, do: speak, wav: not_in_manifest.wav}\n");
  assert.throws(() => loadScenario(badWav, WAV_DIR), /not in manifest/);
  assert.ok(ALLOWED_CLICKS.has("#confirm") && !ALLOWED_CLICKS.has("#token") && !ALLOWED_CLICKS.has("#code"));
});

test("the three Phase 1 scenarios match the owner's call plan", () => {
  const c1 = loadScenario(join(HARNESS, "scenarios", "call1.yaml"), WAV_DIR);
  const c2 = loadScenario(join(HARNESS, "scenarios", "call2.yaml"), WAV_DIR);
  const c3 = loadScenario(join(HARNESS, "scenarios", "call3.yaml"), WAV_DIR);
  const speaks = (c) => c.steps.filter((s) => s.do === "speak").map((s) => s.run_sheet_step ?? s.id);
  assert.deepEqual(speaks(c1), ["1", "2"]);
  assert.ok(speaks(c2).includes("3") && speaks(c2).includes("5") && speaks(c2).includes("9") && speaks(c2).includes("10") && speaks(c2).includes("13"));
  assert.deepEqual(speaks(c3), ["19"]);
  for (const c of [c1, c2, c3]) {
    assert.ok(c.max_seconds <= 180);
    assert.deepEqual(
      c.steps.slice(0, 2).map((s) => [s.id, s.do, s.state]),
      [["greeting", "wait_agent", "speaking"], ["greeting_done", "wait_agent", "listening"]],
      `${c.id} waits for the greeting to start and finish before speaking`,
    );
  }
});

test("the six extension scenarios (calls 4-8) validate, use only existing step kinds and manifest WAVs, and stay under the cap", () => {
  const manifest = JSON.parse(readFileSync(join(WAV_DIR, "manifest.json"), "utf8").replace(/^﻿/, ""));
  const ids = ["call4", "call5", "call6", "call7", "call7b", "call8"];
  for (const id of ids) {
    const c = loadScenario(join(HARNESS, "scenarios", `${id}.yaml`), WAV_DIR);
    assert.equal(c.id, id);
    assert.ok(c.max_seconds <= 180 && c.max_seconds > 0, `${id} max_seconds`);
    assert.ok(c.steps.length >= 5, `${id} has at least five steps`);
    assert.deepEqual(
      c.steps.slice(0, 2).map((s) => [s.id, s.do, s.state]),
      [["greeting", "wait_agent", "speaking"], ["greeting_done", "wait_agent", "listening"]],
      `${id} waits for the greeting to start and finish before speaking`,
    );
    assert.equal(c.steps[0].timeout_s, 30, `${id} greeting speaking step uses 30s timeout`);
    for (const s of c.steps.filter((x) => x.do === "speak")) {
      const entry = manifest.wavs.find((w) => w.file === s.wav);
      assert.ok(entry, `${id}: ${s.wav} listed in manifest`);
      if (s.wav.startsWith("c4_") || s.wav.startsWith("c5_") || s.wav.startsWith("c6_") || s.wav.startsWith("c7_") || s.wav.startsWith("c7b_") || s.wav.startsWith("c8_")) {
        assert.equal(entry.placeholder, false, `${id}: ${s.wav} is not a placeholder`);
        assert.equal(entry.scripted, true);
      }
    }
    assert.ok(c.steps.some((s) => s.do === "hangup"), `${id} hangs up`);
    // No new step kind and no date-dependent WAV: the six calls must not need run params.
    assert.ok(!c.steps.some((s) => s.do === "speak" && DATED_WAVS.has(s.wav)), `${id} uses no dated WAV`);
  }
  // Call 5 must confirm only through the page's Confirm after the spoken yes (X-10 style gap), and never by voice.
  const c5 = loadScenario(join(HARNESS, "scenarios", "call5.yaml"), WAV_DIR);
  const click = c5.steps.find((s) => s.do === "click");
  assert.equal(click.selector, "#confirm");
  assert.ok(c5.steps.some((s) => s.id === click.min_gap_from && s.do === "speak"));
  // Call 4 and 8 must not click anything (no confirmation may be made by the probe itself).
  for (const id of ["call4", "call6", "call7", "call7b", "call8"]) {
    const c = loadScenario(join(HARNESS, "scenarios", `${id}.yaml`), WAV_DIR);
    assert.ok(!c.steps.some((s) => s.do === "click"), `${id} has no click`);
  }
});

test("WAV description reads RIFF header and duration", () => {
  const d = describeWav(join(WAV_DIR, "step02_opening_hours.wav"));
  assert.equal(d.sampleRate, 16000);
  assert.equal(d.channels, 1);
  assert.equal(d.bits, 16);
  assert.ok(d.durationS > 1 && d.durationS < 10);
  assert.match(d.sha256, /^[0-9a-f]{64}$/);
});

test("the committed step 9 booking WAV is a placeholder: the live gate refuses it, the offline check does not", () => {
  const m = JSON.parse(readFileSync(join(WAV_DIR, "manifest.json"), "utf8").replace(/^﻿/, ""));
  const s9 = m.wavs.find((w) => w.file === "step09_booking_request.wav");
  assert.equal(s9.placeholder, true, "the committed placeholder-date asset is not bound to the call date");
  assert.equal(s9.run_params_sha256, undefined, "no binding is recorded for the committed asset");
  // The manifest hash still matches the file on disk (the check is about binding, not corruption).
  assert.equal(s9.sha256, describeWav(join(WAV_DIR, "step09_booking_request.wav")).sha256);
  assert.equal(m.wavs.find((w) => w.file === "step06_identity_email.wav").placeholder, false);
  const scenario = loadScenario(join(HARNESS, "scenarios", "call2.yaml"), WAV_DIR);
  assert.throws(() => assertLiveWavs(scenario, WAV_DIR), /step09_booking_request\.wav is a placeholder/);
  assert.ok(DATED_WAVS.has("step09_booking_request.wav"));
});

// A throwaway WAV folder: the committed call 2 scenario's WAVs are copied, and the manifest and run params are
// rewritten for each case, so the live gate's binding checks run on real files.
function liveFolder({ placeholder = false, bind = "match", dateSource = "run-params:run-params-call2.json", paramsText = null } = {}) {
  const dir = tmp();
  for (const f of readdirSync(WAV_DIR)) if (f.endsWith(".wav")) writeFileSync(join(dir, f), readFileSync(join(WAV_DIR, f)));
  const params = paramsText ?? readFileSync(join(WAV_DIR, "run-params-call2.json"), "utf8");
  writeFileSync(join(dir, "run-params-call2.json"), params);
  const m = JSON.parse(readFileSync(join(WAV_DIR, "manifest.json"), "utf8").replace(/^﻿/, ""));
  const s9 = m.wavs.find((w) => w.file === "step09_booking_request.wav");
  const paramsSha = createHash("sha256").update(params).digest("hex");
  s9.placeholder = placeholder;
  s9.date_source = dateSource;
  if (bind === "match") s9.run_params_sha256 = paramsSha;
  if (bind === "other") s9.run_params_sha256 = "0".repeat(64);
  if (bind === "malformed") s9.run_params_sha256 = "not-a-hash";
  writeFileSync(join(dir, "manifest.json"), JSON.stringify(m, null, 2));
  return dir;
}

// A fixed clock for the live gate: 2026-12-08 in the harness zone. The committed run params (2026-12-09) are one day ahead.
const NOW = new Date("2026-12-08T12:00:00Z");

test("the regenerated step 9 WAV passes the live gate only when bound to the current run params", () => {
  const scenario = loadScenario(join(HARNESS, "scenarios", "call2.yaml"), WAV_DIR);
  assert.doesNotThrow(() => assertLiveWavs(scenario, liveFolder({ bind: "match" }), NOW));
  // Run params edited after regeneration: the recorded hash no longer matches the file.
  const edited = JSON.stringify({ weekday_date: "2026-12-10", call: "call2" });
  const drift = liveFolder({ bind: "match", paramsText: edited });
  writeFileSync(join(drift, "run-params-call2.json"), JSON.stringify({ weekday_date: "2026-12-11", call: "call2" }));
  assert.throws(() => assertLiveWavs(scenario, drift, NOW), /generated from different run params/);
  assert.throws(() => assertLiveWavs(scenario, liveFolder({ bind: "none" }), NOW), /not bound to its run params/);
  assert.throws(() => assertLiveWavs(scenario, liveFolder({ bind: "other" }), NOW), /different run params/);
  assert.throws(() => assertLiveWavs(scenario, liveFolder({ bind: "malformed" }), NOW), /not bound to its run params/);
  assert.throws(() => assertLiveWavs(scenario, liveFolder({ placeholder: true, bind: "match" }), NOW), /is a placeholder/);
  assert.throws(() => assertLiveWavs(scenario, liveFolder({ dateSource: "run-params:missing.json", bind: "match" }), NOW), /names no run-params file/);
  assert.throws(() => assertLiveWavs(scenario, liveFolder({ dateSource: "run-params:../secret.json", bind: "match" }), NOW), /names no run-params file/);
});

test("booking window: a bound weekday_date in the past is refused at live preflight, even with a matching hash", () => {
  const scenario = loadScenario(join(HARNESS, "scenarios", "call2.yaml"), WAV_DIR);
  const params = (d) => JSON.stringify({ weekday_date: d, call: "call2" });
  // The pinned hash matches in every case below: only the date decides.
  assert.throws(() => assertLiveWavs(scenario, liveFolder({ paramsText: params("2000-01-03") }), NOW), /outside the 14-day booking window/);
  assert.throws(() => assertLiveWavs(scenario, liveFolder({ paramsText: params("2026-12-08") }), NOW), /outside the 14-day booking window/, "today is not ahead");
  assert.throws(() => assertLiveWavs(scenario, liveFolder({ paramsText: params("2026-12-23") }), NOW), /outside the 14-day booking window/, "15 days ahead");
  assert.doesNotThrow(() => assertLiveWavs(scenario, liveFolder({ paramsText: params("2026-12-22") }), NOW), "14 days ahead is inside");
  assert.throws(() => assertLiveWavs(scenario, liveFolder({ paramsText: params("2026-02-30") }), NOW), /no valid weekday_date/);
});

test("booking window counts days in the harness zone (America/Jamaica, UTC-5), not UTC", () => {
  // 06:00 UTC on 9 Dec is 01:00 on 9 Dec in Jamaica: that day is today, so it is not ahead.
  assert.throws(() => assertBookingWindow("2026-12-09", new Date("2026-12-09T06:00:00Z")), /outside the 14-day booking window/);
  // 03:00 UTC on 9 Dec is still 22:00 on 8 Dec in Jamaica: 9 Dec is one day ahead.
  assert.doesNotThrow(() => assertBookingWindow("2026-12-09", new Date("2026-12-09T03:00:00Z")));
});

// ---- stop rules (quota, rate limit, model access) and the Hub-only snapshot path ----------------

test("stop rule: synthetic quota, rate-limit and model-access lines each stop with a fixed rule name", () => {
  const cases = [
    ["worker: 429 Too Many Requests from the realtime endpoint", "http_429"],
    ["google.genai ClientError: RESOURCE_EXHAUSTED", "resource_exhausted"],
    ["quota exceeded for metric generate_content_free_tier", "quota"],
    ["rate limit reached, retry later", "rate_limit"],
    ["rate_limit: per-minute budget exceeded", "rate_limit"],
    ["PERMISSION_DENIED: caller lacks access", "permission_denied"],
    ["model gemini-3.8-live is not found for this key", "model_access"],
    ["access denied for model gemini-3.8-live", "model_access"],
  ];
  for (const [line, rule] of cases) assert.equal(stopRuleForLine(line), rule, line);
});

test("stop rule: ordinary worker lines do not stop the run", () => {
  for (const line of [
    "Gemini Realtime session connected",
    "received server content but no active generation",
    "ai-receptionist registered with LiveKit",
    "timer 1429ms elapsed, frames 4290",
    "model loaded in 2 s", // 'model' without a failure word
    "",
  ]) assert.equal(stopRuleForLine(line), null, line);
  assert.equal(scanText("line one\nline two\nall good"), null);
});

test("stop rule: the reason never echoes the matching line (only the fixed rule name)", () => {
  const secretish = "status 429 with https://generativelanguage.googleapis.com/?key=SYNTHETIC-VALUE-123";
  const rule = scanText(secretish);
  assert.equal(rule, "http_429");
  assert.ok(!String(rule).includes("SYNTHETIC"));
});

test("stop watcher: a 429 split across two reads is caught once the line completes, and stops once", () => {
  const seen = [];
  const w = createStopWatcher((rule) => seen.push(rule));
  assert.equal(w.feed("Gemini session connected\nworker: 4"), null);
  assert.equal(seen.length, 0, "an unfinished line is not decided yet");
  assert.equal(w.feed("29 Too Many Requests\nlater line RESOURCE_EXHAUSTED\n"), "http_429");
  assert.deepEqual(seen, ["http_429"], "onStop fires once, on the first matching line");
  assert.equal(w.feed("quota exceeded\n"), "http_429", "after a stop the watcher ignores further input");
  assert.equal(w.stopped, "http_429");
});

test("stop watcher: an unterminated final line is checked on flush", () => {
  const seen = [];
  const w = createStopWatcher((rule) => seen.push(rule));
  w.feed("ok line\nRESOURCE_EXHAUSTED");
  assert.deepEqual(seen, []);
  w.flush();
  assert.deepEqual(seen, ["resource_exhausted"]);
});

test("log tail: a historical 429 written before the run started is ignored; a benign append does not stop", () => {
  const dir = tmp();
  const log = join(dir, "worker.log");
  writeFileSync(log, "worker: 429 Too Many Requests (written before this run)\n");
  const seen = [];
  const tail = createLogTail(log, createStopWatcher((rule) => seen.push(rule)), { intervalMs: 1000000 });
  appendFileSync(log, "Gemini Realtime session connected\n");
  const result = tail.drain();
  assert.equal(result.complete, true);
  assert.deepEqual(seen, [], "history never counts; only lines written after the tail started");
});

test("log tail: a 429 appended between polls is caught by the shutdown drain, before the verdict is sealed", () => {
  const dir = tmp();
  const log = join(dir, "worker.log");
  writeFileSync(log, "Gemini Realtime session connected\n");
  const seen = [];
  const tail = createLogTail(log, createStopWatcher((rule) => seen.push(rule)), { intervalMs: 1000000 });
  // Appended after the last timer tick and before shutdown: only the drain can see it.
  appendFileSync(log, "worker: 429 Too Many Requests\nlater line\n");
  assert.deepEqual(seen, [], "no poll has run yet");
  const result = tail.drain();
  assert.deepEqual(seen, ["http_429"]);
  assert.equal(result.stopped, "http_429");
  assert.equal(result.complete, true);
});

test("log tail: the drain reads ALL unread bytes to EOF, including a large append spanning many chunks", () => {
  const dir = tmp();
  const log = join(dir, "worker.log");
  writeFileSync(log, "");
  const seen = [];
  const tail = createLogTail(log, createStopWatcher((rule) => seen.push(rule)), { intervalMs: 1000000, chunkBytes: 64 });
  appendFileSync(log, `${"ok line\n".repeat(500)}RESOURCE_EXHAUSTED tail\n`);
  assert.equal(tail.drain().complete, true);
  assert.deepEqual(seen, ["resource_exhausted"], "the last line, far past the first chunk, is read");
});

test("log tail: a multi-byte character split across reads is decoded intact (StringDecoder)", () => {
  const dir = tmp();
  const log = join(dir, "worker.log");
  writeFileSync(log, "");
  const seen = [];
  const tail = createLogTail(log, createStopWatcher((rule) => seen.push(rule)), { intervalMs: 1000000, chunkBytes: 1 });
  // "é" is two bytes; with one-byte reads the first read holds half a character.
  appendFileSync(log, "caf\u00e9 quota exceeded for the day\n", "utf8");
  assert.equal(tail.drain().complete, true);
  assert.deepEqual(seen, ["quota"]);
});

test("log tail: an unfinished historical line is dropped, so its continuation cannot stop the run", () => {
  const dir = tmp();
  const log = join(dir, "worker.log");
  writeFileSync(log, "worker: 429 Too Many Req"); // the historical line never gets its newline before the start
  const seen = [];
  const tail = createLogTail(log, createStopWatcher((rule) => seen.push(rule)), { intervalMs: 1000000 });
  appendFileSync(log, "uests (completed after start)\nnormal line\n");
  tail.drain();
  assert.deepEqual(seen, [], "the continuation of a historical line is not a new line");
});

test("log tail: an unreadable worker log is refused before any reservation (missing file, directory)", () => {
  const dir = tmp();
  assert.throws(() => createLogTail(join(dir, "absent.log"), createStopWatcher(() => {})), /not a readable file/);
  assert.throws(() => createLogTail(dir, createStopWatcher(() => {})), /not a readable file|not a regular file/);
  const ledger = join(tmp(), "call-counter.json");
  writeLedger(ledger);
  const before = readFileSync(ledger, "utf8");
  // call1: its WAVs are not placeholders, so the gate reaches the worker-log check.
  const res = runNode(
    ["run-call.mjs", "--scenario", "scenarios/call1.yaml", "--keys-file", "C:\\nonexistent.env", "--run-root", join(tmp(), "runs")],
    { ACC_VOICE_CALL_COUNTER: ledger, ACC_VOICE_BASELINE: writeBaselineFile(), ACC_WORKER_LOG: join(dir, "missing.log") },
  );
  assert.equal(res.status, 2);
  assert.match(res.stderr, /ACC_WORKER_LOG/);
  assert.equal(readFileSync(ledger, "utf8"), before, "no reservation was written");
});

test("log tail: the run's stop watcher starts at the end of the file recorded before the gate", () => {
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  const tailAt = src.indexOf("createLogTail(workerLogFile");
  const reserveAt = src.indexOf("reserveCallRecord(ledgerPath");
  assert.ok(tailAt > 0 && reserveAt > tailAt, "the tail is created before the first reservation");
  assert.match(src, /if \(stopWatch\) logComplete = stopWatch\.drain\(\)\.complete;/, "the drain sets log coverage");
  assert.ok(
    src.indexOf("stopWatch.drain()") > src.indexOf("closeBrowserForCoverage(browser"),
    "the drain runs after browser teardown, and before the verdict is sealed",
  );
  assert.doesNotMatch(src, /watchLogFile/);
});

function writeBaselineFile() {
  const p = join(tmp(), "baseline.json");
  writeFileSync(p, JSON.stringify({ counts: Object.fromEntries(REQUIRED_COUNTS.map((k) => [k, 0])), names: Object.fromEntries(LISTED_METRICS.map((k) => [k, []])) }));
  return p;
}

test("stop rule: realistic Google GenAI, Python SDK and gRPC lines each stop with the fixed rule name", () => {
  const cases = [
    ["google.genai.errors.ClientError: 429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'status': 'RESOURCE_EXHAUSTED'}}", "http_429"],
    ["grpc._channel._InactiveRpcError: status = StatusCode.RESOURCE_EXHAUSTED", "resource_exhausted"],
    ["google.api_core.exceptions.ResourceExhausted: Quota exceeded for quota metric 'Live API requests' and limit 'per minute'", "resource_exhausted"],
    ["resource exhausted: try again later", "resource_exhausted"],
    ["429 Too Many Requests from generativelanguage.googleapis.com", "http_429"],
    ["Too Many Requests: the realtime endpoint asked us to back off", "http_429"],
    ["google.genai.errors.ClientError: 403 PERMISSION_DENIED. Caller does not have required permission", "permission_denied"],
    ["google.api_core.exceptions.PermissionDenied: 403 caller lacks access to the Live API", "permission_denied"],
    ["Permission denied: the key cannot call this endpoint", "permission_denied"],
    ["HTTP 403 Forbidden from generativelanguage.googleapis.com", "http_403"],
    ["status_code=403 on the realtime connect", "http_403"],
    ["google.genai.errors.ClientError: 404 NOT_FOUND. {'message': 'models/gemini-3.8-live is not found for API version v1beta, or is not supported for bidiGenerateContent.'}", "model_access"],
    ["google.api_core.exceptions.NotFound: 404 models/gemini-x is not found for API version v1alpha", "model_access"],
    ["Model 'gemini-3.8-live' not found", "model_access"],
    ["model not found: gemini-3.8-live", "model_access"],
    ["The model gemini-3.8-live is not supported for bidiGenerateContent", "model_access"],
    ["ValueError: is not supported for bidiGenerateContent on this key", "model_access"],
    ["the project does not have access to the Live API model", "model_access"],
    ["quota exceeded for metric generate_content_free_tier", "quota"],
    ["You exceeded your current quota, please check your plan and billing details", "quota"],
    ["QuotaExceeded: monthly spend cap reached", "quota"],
    ["rate limit reached, retry later", "rate_limit"],
    ["RateLimitError: requests per minute exceeded", "rate_limit"],
    ["RATE_LIMIT_EXCEEDED for this key", "rate_limit"],
  ];
  for (const [line, rule] of cases) assert.equal(stopRuleForLine(line), rule, line);
});

test("stop rule: matching is case-insensitive", () => {
  assert.equal(stopRuleForLine("resource_exhausted"), "resource_exhausted");
  assert.equal(stopRuleForLine("QUOTA EXCEEDED"), "quota");
  assert.equal(stopRuleForLine("permission denied"), "permission_denied");
  assert.equal(stopRuleForLine("MODEL NOT FOUND"), "model_access");
});

test("stop rule: benign lines that mention quota, models, timers or permissions do not stop the run", () => {
  for (const line of [
    "Gemini Realtime session connected",
    "model loaded in 2 s",
    "model gemini-3.8-live ready, status 200 OK",
    "found 3 models in the list",
    "the model was found and loaded",
    "quota check 0 of 3 calls used",
    "exceeded frame budget by 2 ms",
    "ratelimiter configured for the worker",
    "Permission granted for microphone",
    "resource: ok, 4 slots free",
    "Session connected 403 ms latency",
    "room 403 joined",
    "timer 1429ms elapsed, frames 4290",
    "received server content but no active generation",
    "ai-receptionist registered with LiveKit",
  ]) assert.equal(stopRuleForLine(line), null, line);
});

test("stop rule: a match late in a long line is still found (the whole text is scanned)", () => {
  assert.equal(scanText(`${"x".repeat(400)} HTTP 429`), "http_429");
  assert.equal(scanText(`${"x".repeat(400)}\nRESOURCE_EXHAUSTED`), "resource_exhausted");
});

test("exit code: FAILED-STOP exits 2, FAIL exits 1, and passes exit 0", () => {
  assert.equal(exitCodeForStatus("FAILED-STOP"), 2);
  assert.equal(exitCodeForStatus("FAIL"), 1);
  assert.equal(exitCodeForStatus("PREP_CHECKS_PASS"), 0);
  assert.equal(exitCodeForStatus("CALL_COMPLETE_PENDING_RECORD_CHECKS"), 0);
});

test("run-call scans the full error text before it shortens the report copy, and uses the exit-code helper", () => {
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  assert.equal((src.match(/scanText\(fullText\)/g) || []).length, 2, "both error paths scan the full text");
  assert.doesNotMatch(src, /scanText\(reason\)/, "no scan of the truncated copy");
  assert.match(src, /return operatorExit\(\{ status: verdict\.status, ledgerFailure \}\)/);
});

// ---- one rule registry, reservations in progress, finalize by id, and the halt marker -------------

test("registry: every rule the matcher can emit is markable in the ledger, and every markable rule is emitted", () => {
  const emitted = new Set(STOP_PATTERNS.map((p) => p.rule));
  for (const rule of Object.values(STOP_REASON_RULES)) emitted.add(rule);
  assert.deepEqual([...emitted].sort(), [...STOP_RULE_NAMES].sort());
  assert.deepEqual([...STOP_RULES].sort(), [...STOP_RULE_NAMES].sort(), "the ledger's set is derived from the one registry");
  assert.ok(STOP_RULES.has("http_403"), "http_403 was missing from the ledger before");
  assert.ok(STOP_RULES.has("auth_invalid"));
  for (const p of STOP_PATTERNS) assert.ok(STOP_RULES.has(p.rule), p.rule);
});

test("registry: every emitted rule persists FAILED-STOP, makes the next reservation refuse, and exits 2", () => {
  for (const rule of STOP_RULE_NAMES) {
    const path = join(tmp(), "c.json");
    writeLedger(path);
    const { reservationId } = reserveCallRecord(path, "call2", 3);
    finalizeReservation(path, reservationId, { status: FAILED_STOP, rule });
    const state = readCounter(path);
    assert.equal(state.history[1].status, FAILED_STOP, rule);
    assert.equal(state.history[1].stop_rule, rule, rule);
    assert.throws(() => reserveCallRecord(path, "call3", 3), /FAILED-STOP entry/, rule);
    assert.equal(exitCodeForStatus("FAILED-STOP"), 2, rule);
  }
});

test("reservation: a reservation stays IN_PROGRESS and a second runner is refused until it is finalized", () => {
  const path = join(tmp(), "c.json");
  writeLedger(path);
  const first = reserveCallRecord(path, "call2", 3);
  assert.equal(first.calls, 2);
  assert.match(first.reservationId, /^[0-9a-f-]{36}$/);
  assert.equal(readCounter(path).history[1].status, IN_PROGRESS);
  const before = readFileSync(path, "utf8");
  assert.throws(() => reserveCallRecord(path, "call3", 3), /reservation is in progress/);
  assert.equal(readFileSync(path, "utf8"), before, "the second runner changed nothing");
  finalizeReservation(path, first.reservationId, { status: DONE });
  assert.equal(readCounter(path).history[1].status, DONE);
  assert.equal(reserveCallRecord(path, "call3", 3).calls, 3, "after finalize the next reservation proceeds");
});

test("finalize is by reservation id: a scenario id, an unknown id, an unknown status or a repeat finalize change nothing", () => {
  const path = join(tmp(), "c.json");
  writeLedger(path);
  const { reservationId } = reserveCallRecord(path, "call2", 3);
  const before = readFileSync(path, "utf8");
  assert.throws(() => finalizeReservation(path, "call2", { status: DONE }), /reservation id not found/);
  assert.throws(() => finalizeReservation(path, "00000000-0000-4000-8000-000000000000", { status: DONE }), /reservation id not found/);
  assert.throws(() => finalizeReservation(path, reservationId, { status: "NOPE" }), /unknown reservation status/);
  assert.throws(() => finalizeReservation(path, reservationId, { status: FAILED_STOP, rule: "some_other" }), /unknown stop rule/);
  assert.equal(readFileSync(path, "utf8"), before);
  finalizeReservation(path, reservationId, { status: DONE });
  assert.throws(() => finalizeReservation(path, reservationId, { status: DONE }), /not in progress/);
  assert.equal(existsSync(`${path}.lock`), false);
});

test("mark failure: a FAILED-STOP that cannot be written leaves the entry IN_PROGRESS and halts the campaign by marker", () => {
  const path = join(tmp(), "c.json");
  writeLedger(path);
  const { reservationId } = reserveCallRecord(path, "call2", 3);
  writeFileSync(`${path}.lock`, "held by another writer");
  const out = finishReservation(path, reservationId, { status: FAILED_STOP, rule: "quota" });
  assert.equal(out.recorded, false);
  assert.equal(out.halted, true);
  assert.equal(out.haltMarker, haltPathFor(path));
  assert.match(out.ledgerMessage, /ledger NOT updated/);
  assert.equal(existsSync(`${path}.lock`), true, "the foreign lock is not removed");
  unlinkSync(`${path}.lock`);
  assert.equal(readCounter(path).history[1].status, IN_PROGRESS, "the entry stays in progress");
  assert.throws(() => reserveCallRecord(path, "call3", 3), /halt marker/);
  assert.equal(readCounter(path).calls, 2, "the stopped call still counts");
});

test("mark failure: when the halt marker cannot be written either, the outcome reports the campaign as NOT halted", () => {
  const missing = join(tmp(), "absent-folder", "c.json");
  const out = finishReservation(missing, "any-id", { status: FAILED_STOP, rule: "quota" });
  assert.equal(out.recorded, false);
  assert.equal(out.halted, false);
  assert.equal(out.haltMarker, null);
  assert.equal(writeHaltMarker(missing, {}), false);
});

test("halt marker: an existing marker refuses every reservation and is never overwritten", () => {
  const path = join(tmp(), "c.json");
  writeLedger(path);
  assert.equal(writeHaltMarker(path, { reason: "first" }), true);
  const marker = readFileSync(haltPathFor(path), "utf8");
  assert.equal(writeHaltMarker(path, { reason: "second" }), true, "an existing marker counts as in place");
  assert.equal(readFileSync(haltPathFor(path), "utf8"), marker, "the first marker is kept");
  assert.throws(() => reserveCallRecord(path, "call2", 3), /halt marker/);
  assert.equal(readCounter(path).calls, 1);
});

test("FAILED-STOP: a stopped call is marked by reservation id, stays counted, and blocks further reservations", () => {
  const path = join(tmp(), "c.json");
  writeLedger(path);
  const { calls, reservationId } = reserveCallRecord(path, "call2", 3);
  assert.equal(calls, 2);
  const marked = markFailedStop(path, reservationId, "http_429", "2026-12-08T12:00:00.000Z");
  assert.equal(marked, "call2");
  const state = readCounter(path);
  assert.equal(state.calls, 2, "a stopped call still counts against the cap");
  assert.equal(state.history[1].status, FAILED_STOP);
  assert.equal(state.history[1].stop_rule, "http_429");
  assert.equal(state.history[1].reservation_id, reservationId);
  assert.equal(existsSync(`${path}.lock`), false);
  const before = readFileSync(path, "utf8");
  assert.throws(() => reserveCall(path, "call3", 3), /FAILED-STOP entry; campaign halted/);
  assert.equal(readFileSync(path, "utf8"), before);
});

test("pre-run freshness: a snapshot taken moments ago passes; old, future, untimed or zoneless stamps fail", () => {
  const now = Date.parse("2026-12-09T13:00:00Z");
  const at = (t) => ({ taken_at: t });
  assert.equal(snapshotFreshProblem(at("2026-12-09T12:50:00Z"), now), null);
  assert.equal(snapshotFreshProblem(at("2026-12-09T12:50:00+00:00"), now), null);
  assert.match(snapshotFreshProblem(at("2026-12-09T10:00:00Z"), now), /older than the freshness limit/);
  assert.match(snapshotFreshProblem(at("2026-12-09T13:30:00Z"), now), /in the future/);
  assert.match(snapshotFreshProblem({}, now), /no taken_at/);
  assert.match(snapshotFreshProblem(at("2026-12-09T12:50:00"), now), /no timezone/);
  assert.match(snapshotFreshProblem(at("not a time Z"), now), /not a timestamp/);
  assert.equal(PRERUN_MAX_AGE_MS, 30 * 60 * 1000);
});

test("the harness no longer runs a record program or reads the read-back env file (Hub-only snapshots)", () => {
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  assert.doesNotMatch(src, /ACC_RECORD_SNAPSHOT_PROGRAM/);
  assert.doesNotMatch(src, /ACC_RECORD_ENV_FILE/);
  assert.doesNotMatch(src, /spawnSync\(program/);
  assert.match(src, /ACC_VOICE_PRERUN_SNAPSHOT/);
});

test("live mode refuses without ACC_WORKER_LOG before any reservation, token or browser step", () => {
  const ledger = join(tmp(), "call-counter.json");
  writeLedger(ledger);
  const baseline = join(tmp(), "baseline.json");
  writeFileSync(baseline, JSON.stringify({ counts: Object.fromEntries(REQUIRED_COUNTS.map((k) => [k, 0])), names: Object.fromEntries(LISTED_METRICS.map((k) => [k, []])) }));
  const res = runNode(
    ["run-call.mjs", "--scenario", "scenarios/call1.yaml", "--keys-file", "C:\\nonexistent.env", "--run-root", join(tmp(), "runs")],
    { ACC_VOICE_CALL_COUNTER: ledger, ACC_VOICE_BASELINE: baseline },
  );
  assert.equal(res.status, 2);
  assert.match(res.stderr, /ACC_WORKER_LOG/);
  assert.equal(readCounter(ledger).calls, 1, "no reservation without a worker log to watch");
});

test("stop rule: benign config, latency and port lines with 429 or 'rate limit' do not stop; compound SDK names do", () => {
  for (const line of ["rate limit configured: 60 rpm", "latency 429 ms", "listening on 4429", "ratelimiter configured"])
    assert.equal(stopRuleForLine(line), null, line);
  for (const [line, rule] of [
    ["PublisherQuotaExceeded: limit 0", "quota"],
    ["APIRateLimitError: slow down", "rate_limit"],
    ["HTTP/1.1 429 Too Many Requests", "http_429"],
    ["Error code: 429", "http_429"],
  ]) assert.equal(stopRuleForLine(line), rule, line);
});

// ---- matcher scoping, the worker stop_reason field, and the reason-only report --------------------

test("worker stop_reason is the primary signal: each allowlisted category maps to its rule", () => {
  for (const [reason, rule] of [
    ["quota", "quota"],
    ["rate_limit", "rate_limit"],
    ["permission", "permission_denied"],
    ["model_access", "model_access"],
    ["auth_invalid", "auth_invalid"],
  ]) {
    assert.equal(stopRuleForLine(`provider error logged without detail (logger=livekit.plugins.google, error=ClientError, stop_reason=${reason})`), rule, reason);
  }
  assert.equal(stopRuleForLine("provider error logged without detail (logger=x, error=RuntimeError, stop_reason=none)"), null);
});

test("worker records from the redaction fixture feed through the matcher to the expected rule", () => {
  const fixture = readFileSync(join(HERE, "fixtures", "worker-stop-records.txt"), "utf8");
  const rows = fixture.split(/\r?\n/).filter((l) => l && !l.startsWith("#"));
  assert.equal(rows.length, 9, "one record per category (including none), plus the three real-SDK Live records");
  for (const row of rows) {
    const [reason, text] = row.split(" | ");
    const want = reason === "none" ? null : STOP_REASON_RULES[reason];
    assert.equal(stopRuleForLine(text), want, row);
  }
});

test("matcher scoping: local file, local model, VAD and exit-status lines never stop the run", () => {
  for (const line of [
    "PermissionError: [Errno 13] Permission denied: '/var/cache/model.onnx'",
    "[Errno 13] Permission denied: 'C:\acc\agent-demo\.env.local'",
    "model not found in cache; downloading the turn detector model",
    "turn detector model not available, using the fallback",
    "silero VAD model not available: loading the bundled copy",
    "VAD: model not available",
    "worker process exited with code 403",
  ]) assert.equal(stopRuleForLine(line), null, line);
});

test("provider failures the matcher must catch: WebSocket 1008, invalid or leaked key, quota close, 404 on the handshake", () => {
  const cases = [
    ["websocket closed: received 1008 (policy violation) API key not valid. Please pass a valid API key.", "auth_invalid"],
    ["received close code 1008 from generativelanguage.googleapis.com", "auth_invalid"],
    ["API key was reported as leaked; the key is disabled", "auth_invalid"],
    ["google.genai.errors.ClientError: 400 API_KEY_INVALID", "auth_invalid"],
    ["google.genai.errors.ClientError: 401 UNAUTHENTICATED. Request had invalid authentication credentials", "auth_invalid"],
    ["websocket closed: 1011 internal error, quota exceeded for Live API requests", "quota"],
    ["websocket handshake failed: server rejected WebSocket connection: HTTP 404", "model_access"],
    ["bidiGenerateContent connect returned 404", "model_access"],
    ["HTTP 404 on the bidiGenerateContent handshake", "model_access"],
  ];
  for (const [line, rule] of cases) assert.equal(stopRuleForLine(line), rule, line);
  for (const line of ["HTTP 404 for /health", "room 1008 joined", "websocket handshake ok 200", "closed connection 1008 bytes"]) {
    assert.equal(stopRuleForLine(line), null, line);
  }
});

test("every rule the matcher can emit is in the one registry, and each registry rule has a fixture that emits it", () => {
  const fixtures = {
    http_429: "status 429 from the endpoint",
    resource_exhausted: "RESOURCE_EXHAUSTED",
    quota: "quota exceeded for metric",
    rate_limit: "rate limit reached",
    permission_denied: "PERMISSION_DENIED for this caller",
    http_403: "HTTP 403 Forbidden",
    model_access: "model gemini-x is not found",
    auth_invalid: "API key not valid",
  };
  const seen = new Set();
  for (const [want, line] of Object.entries(fixtures)) {
    assert.equal(stopRuleForLine(line), want, line);
    seen.add(want);
  }
  assert.deepEqual([...seen].sort(), [...STOP_RULE_NAMES].sort(), "a registry rule without a fixture is not covered");
});

test("reason only: a matched harness error is written as its rule id, never as its text", () => {
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  assert.match(src, /function reasonFor\(fullText, rule\) \{\s*return rule \? `stop-rule:\$\{rule\}` : fullText\.slice\(0, 200\);\s*\}/);
  assert.equal((src.match(/fullText\.slice\(0, 200\)/g) || []).length, 1, "the text copy is only the no-rule fallback");
  assert.equal((src.match(/const reason = reasonFor\(fullText, rule\)/g) || []).length, 2, "both error paths use the helper");
  const secret = "HTTP 429 https://generativelanguage.googleapis.com/?key=SYNTHETIC-VALUE-456";
  const rule = scanText(secret);
  assert.equal(rule, "http_429");
  assert.ok(!`stop-rule:${rule}`.includes("SYNTHETIC"));
});

test("pre-run freshness is strict: exactly 30 minutes is stale; 60 s of future skew is allowed, more is refused", () => {
  const now = Date.parse("2026-12-09T13:00:00Z");
  assert.match(snapshotFreshProblem({ taken_at: "2026-12-09T12:30:00Z" }, now), /older than the freshness limit/);
  assert.equal(snapshotFreshProblem({ taken_at: "2026-12-09T12:30:01Z" }, now), null);
  assert.equal(snapshotFreshProblem({ taken_at: "2026-12-09T13:01:00Z" }, now), null, "60 s ahead is the allowance");
  assert.match(snapshotFreshProblem({ taken_at: "2026-12-09T13:01:01Z" }, now), /in the future/);
});

test("ledger not finalized: the operator exit is 4, distinct from FAILED-STOP (2), FAIL (1) and the leak refusal (3)", () => {
  const lines = [];
  const log = (line) => lines.push(line);
  const fin = { recorded: false, halted: true, haltMarker: "x.halt", ledgerMessage: "ledger NOT updated: test" };
  assert.equal(operatorExit({ status: "PREP_CHECKS_PASS", ledgerFailure: fin, log }), LEDGER_NOT_FINALIZED_EXIT);
  assert.equal(LEDGER_NOT_FINALIZED_EXIT, 4);
  assert.equal(operatorExit({ status: "FAILED-STOP", log }), 2);
  assert.equal(operatorExit({ status: "FAIL", log }), 1);
  assert.equal(operatorExit({ status: "CALL_COMPLETE_PENDING_RECORD_CHECKS", log }), 0);
  assert.equal(LEAK_REFUSAL_EXIT, 3);
  assert.deepEqual(ledgerFailureLines(fin)[0], "LEDGER NOT FINALIZED – operator action required");
  assert.ok(ledgerFailureLines(fin).some((l) => l === "campaign halted by halt marker: x.halt"));
});

test("combined path: a ledger that cannot be finalized AND a leak refusal exit 4, and both are reported", () => {
  const dir = tmp();
  const ledger = join(dir, "call-counter.json");
  writeLedger(ledger);
  const { reservationId } = reserveCallRecord(ledger, "call2", 3);
  unlinkSync(ledger); // the finalize cannot be written: the ledger file is gone
  const fin = settleRun(ledger, reservationId, { stopRule: null, logComplete: true });
  assert.equal(fin.recorded, false);
  const lines = [];
  const code = operatorExit({
    status: "CALL_COMPLETE_PENDING_RECORD_CHECKS",
    leakMessage: "bundle refused: verdict.json (token, deleted)",
    ledgerFailure: fin,
    log: (line) => lines.push(line),
  });
  assert.equal(code, 4, "ledger failure takes precedence over the leak refusal (3)");
  assert.ok(lines.includes("bundle refused: verdict.json (token, deleted)"), "the leak is still reported");
  assert.ok(lines.includes("LEDGER NOT FINALIZED – operator action required"));
  assert.ok(lines.some((l) => l.startsWith("campaign halted by halt marker:")), "the halt marker is named");
  assert.ok(
    lines.indexOf("bundle refused: verdict.json (token, deleted)") < lines.indexOf("LEDGER NOT FINALIZED – operator action required"),
    "the leak line comes first, then the operator block",
  );
  assert.equal(existsSync(haltPathFor(ledger)), true, "the campaign is halted on disk");
});

test("leak refusal alone exits 3, and the status is not consulted", () => {
  const lines = [];
  assert.equal(operatorExit({ status: "FAILED-STOP", leakMessage: "bundle refused: x", log: (l) => lines.push(l) }), 3);
  assert.deepEqual(lines, ["bundle refused: x"]);
});

// ---- log coverage (file identity), provider scoping of HTTP lines, and handshake records ------------

const QUOTA_RECORD = "provider error logged without detail (logger=livekit.plugins.google, error=ClientError, stop_reason=quota)";

test("log tail: a file REPLACED by a larger one whose first line is a quota stop is read from byte 0 and stops the run", () => {
  const dir = tmp();
  const log = join(dir, "worker.log");
  writeFileSync(log, "Gemini Realtime session connected\n");
  const seen = [];
  const tail = createLogTail(log, createStopWatcher((rule) => seen.push(rule)), { intervalMs: 1000000 });
  // A new file, larger than the old offset, with the stop at its start: a size-only tail would skip it.
  const staged = join(dir, "replacement.log");
  writeFileSync(staged, `${QUOTA_RECORD}\n${"filler line that makes the replacement larger\n".repeat(200)}`);
  renameSync(staged, log);
  const result = tail.drain();
  assert.equal(result.complete, false, "a replaced file is never complete coverage: the old file's unread bytes are gone");
  assert.equal(result.stopped, "quota", "the replacement is still read from byte 0 for stop lines");
  assert.deepEqual(seen, ["quota"]);
});

test("log tail: a truncated file is read again from its first byte, and its coverage is not established", () => {
  const dir = tmp();
  const log = join(dir, "worker.log");
  writeFileSync(log, "a long historical line that makes the file bigger than its replacement\n");
  const seen = [];
  const tail = createLogTail(log, createStopWatcher((rule) => seen.push(rule)), { intervalMs: 1000000 });
  writeFileSync(log, `${QUOTA_RECORD}\n`);
  assert.equal(tail.drain().complete, false, "a truncation loses the unread bytes: not complete");
  assert.deepEqual(seen, ["quota"]);
});

// ---- continuity: a replaced, truncated or rewritten worker log is never complete coverage ---------

test("log tail: rename + new clean file with a quota in the old file's UNREAD tail is held, and the next call is refused", () => {
  const dir = tmp();
  const log = join(dir, "worker.log");
  writeFileSync(log, "Gemini Realtime session connected\n");
  const ledger = join(dir, "call-counter.json");
  writeLedger(ledger);
  const seen = [];
  const tail = createLogTail(log, createStopWatcher((rule) => seen.push(rule)), { intervalMs: 1000000 });
  const { reservationId } = reserveCallRecord(ledger, "call2", 3);
  appendFileSync(log, `${QUOTA_RECORD}\n`); // written after the last read; the tail never reads it
  renameSync(log, join(dir, "worker.log.1"));
  writeFileSync(log, "ai-receptionist registered with LiveKit\n"); // a new, clean file at the same path
  const result = tail.drain();
  assert.equal(result.complete, false, "the old file's unread quota is unreachable: coverage is not established");
  const fin = settleRun(ledger, reservationId, { stopRule: null, logComplete: result.complete });
  assert.equal(fin.recorded, false);
  assert.equal(fin.halted, true, "a halt marker is written");
  assert.equal(readCounter(ledger).history.at(-1).status, IN_PROGRESS, "held IN_PROGRESS, never DONE");
  assert.throws(() => reserveCallRecord(ledger, "call3", 3), /refusing to reserve a call/, "the next call is refused");
  assert.equal(readCounter(ledger).calls, 2, "no further call was counted");
});

test("log tail: a file truncated and regrown PAST the old offset is held, even with no stop line in it", () => {
  const dir = tmp();
  const log = join(dir, "worker.log");
  writeFileSync(log, "Gemini Realtime session connected, the run start\n");
  const ledger = join(dir, "call-counter.json");
  writeLedger(ledger);
  const seen = [];
  const tail = createLogTail(log, createStopWatcher((rule) => seen.push(rule)), { intervalMs: 1000000 });
  const { reservationId } = reserveCallRecord(ledger, "call2", 3);
  appendFileSync(log, "a line the tail never read\n");
  // Truncated and regrown to a size past the old offset, with different bytes where the tail had read.
  writeFileSync(log, "a replacement whose first bytes differ from the history, and which is longer than before\n".repeat(3));
  const result = tail.drain();
  assert.equal(result.complete, false, "the regrown file does not continue the bytes the tail had seen");
  assert.deepEqual(seen, []);
  const fin = settleRun(ledger, reservationId, { stopRule: null, logComplete: result.complete });
  assert.equal(fin.recorded, false);
  assert.equal(readCounter(ledger).history.at(-1).status, IN_PROGRESS);
  assert.throws(() => reserveCallRecord(ledger, "call3", 3), /refusing to reserve a call/);
});

test("log tail: a truncated-and-regrown file whose first line is a quota stop is read and stops the run, and is still held", () => {
  const dir = tmp();
  const log = join(dir, "worker.log");
  writeFileSync(log, "Gemini Realtime session connected, the run start\n");
  const seen = [];
  const tail = createLogTail(log, createStopWatcher((rule) => seen.push(rule)), { intervalMs: 1000000 });
  writeFileSync(log, `${QUOTA_RECORD}\n${"filler line, longer than the old file\n".repeat(20)}`);
  const result = tail.drain();
  assert.equal(result.stopped, "quota");
  assert.deepEqual(seen, ["quota"]);
  assert.equal(result.complete, false);
});

test("log tail: append-only growth across two reads stays complete coverage, and a stop in the second read still stops", () => {
  const dir = tmp();
  const log = join(dir, "worker.log");
  writeFileSync(log, "history\n");
  const seen = [];
  const tail = createLogTail(log, createStopWatcher((rule) => seen.push(rule)), { intervalMs: 1000000 });
  appendFileSync(log, "Gemini session connected\n");
  assert.equal(tail.drain().complete, true, "the first read verifies the consumed bytes and stays continuous");
  appendFileSync(log, "RESOURCE_EXHAUSTED on the second read\n");
  const second = tail.drain();
  assert.equal(second.complete, true, "the second read still verifies continuity");
  assert.deepEqual(seen, ["resource_exhausted"]);
});

test("worker log rotation holds the campaign: the README states the no-rotation limit", () => {
  const readme = readFileSync(join(HARNESS, "README.md"), "utf8");
  assert.match(readme, /worker log must not be rotated during a call/i);
  assert.match(readme, /rotation[^\n]*holds the campaign/i);
});

test("provider scoping: a backend URL whose PATH or QUERY names gemini is never a provider stop; the host decides", () => {
  assert.equal(stopRuleForLine('HTTP Request: GET http://frappe.internal/api/resource/gemini "HTTP/1.1 429 Too Many Requests"'), null);
  assert.equal(stopRuleForLine('HTTP Request: GET http://frappe.internal/api/resource/gemini?x=1 "HTTP/1.1 403 Forbidden"'), null);
  assert.equal(stopRuleForLine('HTTP Request: GET https://generativelanguage.googleapis.com/v1beta/models "HTTP/1.1 429 Too Many Requests"'), "http_429");
  assert.equal(stopRuleForLine('HTTP Request: GET https://gemini.googleapis.com/v1 "HTTP/1.1 403 Forbidden"'), "http_403");
  assert.equal(stopRuleForLine('429 Too Many Requests http://frappe.internal/x https://generativelanguage.googleapis.com/y'), "http_429", "any provider host among the URLs counts");
  assert.equal(stopRuleForLine("status 429 from http://[bad/gemini"), "http_429", "an unparseable URL fails closed as a provider stop");
  assert.equal(stopRuleForLine("error code 429, quota exceeded"), "http_429", "a line naming no URL keeps the whole-line match");
});

test("PR #24 review: a Gemini docs-link (ai.google.dev) 429 or 403 line is a provider stop, and a non-provider docs host is not", () => {
  assert.equal(stopRuleForLine('HTTP Request: GET https://ai.google.dev/gemini-api/docs/rate-limits "HTTP/1.1 429 Too Many Requests"'), "http_429");
  assert.equal(stopRuleForLine('HTTP Request: GET https://ai.google.dev/gemini-api/docs/quickstart "HTTP/1.1 403 Forbidden"'), "http_403");
  assert.equal(stopRuleForLine('HTTP Request: GET https://example.dev/docs "HTTP/1.1 429 Too Many Requests"'), null, "a non-provider host is still scoped out");
  assert.equal(stopRuleForLine('HTTP Request: GET https://ai.google.dev/x "HTTP/1.1 429 Too Many Requests"'), "http_429");
});

test("PR #28 review: the Gemini docs host is matched as a hostname, never as a substring", () => {
  // Only a proper hostname suffix of google.dev is a provider host: notgoogle.dev and google.dev.example.invalid are not.
  assert.equal(stopRuleForLine('GET https://notgoogle.dev/docs "HTTP/1.1 429 Too Many Requests"'), null, "notgoogle.dev is not a provider host");
  assert.equal(stopRuleForLine('GET https://google.dev.example.invalid/docs "HTTP/1.1 403 Forbidden"'), null, "google.dev.example.invalid is not a provider host");
  assert.equal(stopRuleForLine('GET https://google.dev/docs "HTTP/1.1 429 Too Many Requests"'), "http_429", "google.dev itself is");
  assert.equal(stopRuleForLine('GET https://api.google.dev/docs "HTTP/1.1 403 Forbidden"'), "http_403", "a subdomain at a dot boundary is");
  assert.equal(PROVIDER_HOST_RE.test("googleapis.com"), true, "the other provider hosts are unchanged");
});

test("booking window: a weekend weekday_date is refused at live preflight; a weekday in the window is accepted", () => {
  const now = new Date("2026-12-07T15:00:00Z"); // Monday 10:00 in America/Jamaica
  assert.throws(() => assertBookingWindow("2026-12-12", now), /weekend/, "Saturday, 5 days ahead");
  assert.throws(() => assertBookingWindow("2026-12-13", now), /weekend/, "Sunday, 6 days ahead");
  assert.doesNotThrow(() => assertBookingWindow("2026-12-11", now), "Friday, 4 days ahead");
});

test("teardown: a browser close that rejects or never settles is not a clean finish, and coverage is then held", async () => {
  assert.equal(await closeBrowserForCoverage(null, 10), true, "no browser, nothing to close");
  assert.equal(await closeBrowserForCoverage({ close: () => Promise.resolve() }, 1000), true);
  assert.equal(await closeBrowserForCoverage({ close: () => Promise.reject(new Error("target closed")) }, 1000), false, "a rejected close");
  assert.equal(await closeBrowserForCoverage({ close: () => new Promise(() => {}) }, 20), false, "a close that never settles times out");
  const dir = tmp();
  const log = join(dir, "worker.log");
  writeFileSync(log, "");
  const ledger = join(dir, "call-counter.json");
  writeLedger(ledger);
  const tail = createLogTail(log, createStopWatcher(() => {}), { intervalMs: 1000000 });
  const { reservationId } = reserveCallRecord(ledger, "call2", 3);
  const clean = await closeBrowserForCoverage({ close: () => Promise.reject(new Error("target closed")) }, 1000);
  const drained = tail.drain();
  assert.equal(drained.complete && clean, false, "a log read to its end is still not coverage when the browser did not close");
  settleRun(ledger, reservationId, { stopRule: null, logComplete: drained.complete && clean });
  assert.equal(readCounter(ledger).history.at(-1).status, IN_PROGRESS, "held, never DONE");
});

test("run-call wiring: a browser close failure marks coverage not established; a stop is logged before run_end", () => {
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  assert.match(src, /const browserShutdown = await shutdown\.run\(\);/);
  assert.match(src, /if \(!browserClosed\) logComplete = false;/);
  const runEnd = src.indexOf('log.event("run_end"');
  assert.ok(runEnd > src.indexOf("stopWatch.drain()"), "run_end is written after the drain");
  assert.ok(src.indexOf('log.event("stop_rule"') < runEnd, "the stop_rule event is written before run_end");
});

test("log tail: a removed worker log is NOT complete coverage; the reservation is held, never DONE, and the next call is refused", () => {
  const dir = tmp();
  const log = join(dir, "worker.log");
  writeFileSync(log, "Gemini Realtime session connected\n");
  const ledger = join(dir, "call-counter.json");
  writeLedger(ledger);
  const seen = [];
  const tail = createLogTail(log, createStopWatcher((rule) => seen.push(rule)), { intervalMs: 1000000 });
  const { reservationId } = reserveCallRecord(ledger, "call2", 3);
  unlinkSync(log);
  const result = tail.drain();
  assert.equal(result.complete, false, "coverage is not established");
  const fin = settleRun(ledger, reservationId, { stopRule: null, logComplete: result.complete });
  assert.equal(fin.recorded, false);
  assert.equal(fin.halted, true, "a halt marker is written beside the ledger");
  const last = readCounter(ledger).history.at(-1);
  assert.equal(last.status, IN_PROGRESS, "the entry is not DONE");
  assert.equal(existsSync(haltPathFor(ledger)), true);
  assert.throws(() => reserveCallRecord(ledger, "call3", 3), /refusing to reserve a call/, "the next call is refused");
  assert.equal(readCounter(ledger).calls, 2, "no further call was counted");
});

test("settleRun: DONE only with log coverage and no stop; a stop is FAILED-STOP by id; coverage lost is held", () => {
  const dir = tmp();
  const ledger = join(dir, "call-counter.json");
  writeLedger(ledger);
  const a = reserveCallRecord(ledger, "call2", 3).reservationId;
  assert.equal(settleRun(ledger, a, { stopRule: null, logComplete: true }).recorded, true);
  assert.equal(readCounter(ledger).history.at(-1).status, DONE);
  const b = reserveCallRecord(ledger, "call3", 3).reservationId;
  assert.equal(settleRun(ledger, b, { stopRule: "quota", logComplete: false }).recorded, true, "a stop wins over coverage");
  assert.equal(readCounter(ledger).history.at(-1).status, FAILED_STOP);
  assert.equal(readCounter(ledger).history.at(-1).stop_rule, "quota");
});

test("holdReservation writes a halt marker and leaves the entry IN_PROGRESS (never throws)", () => {
  const dir = tmp();
  const ledger = join(dir, "call-counter.json");
  writeLedger(ledger);
  const id = reserveCallRecord(ledger, "call2", 3).reservationId;
  const fin = holdReservation(ledger, id, "worker log coverage not established");
  assert.equal(fin.recorded, false);
  assert.equal(fin.halted, true);
  assert.match(fin.ledgerMessage, /stays IN_PROGRESS/);
  assert.equal(readCounter(ledger).history.at(-1).status, IN_PROGRESS);
});

test("provider scoping: an ACC backend (Frappe) 403 or 429 line never stops the run; the same status on a Gemini host does", () => {
  const frappe403 = 'HTTP Request: POST http://frappe.internal:8000/api/method/acc.voice "HTTP/1.1 403 Forbidden"';
  const frappe429 = 'HTTP Request: GET http://frappe.internal:8000/api/resource/Contact "HTTP/1.1 429 Too Many Requests"';
  assert.equal(stopRuleForLine(frappe403), null, "a backend 403 is not a Gemini permission stop");
  assert.equal(stopRuleForLine(frappe429), null, "a backend 429 is not a Gemini rate-limit stop");
  assert.equal(scanText(`${frappe403}\n${frappe429}\n`), null);
  const gemini403 = 'HTTP Request: POST https://generativelanguage.googleapis.com/v1beta/models/x:generateContent "HTTP/1.1 403 Forbidden"';
  const gemini429 = 'HTTP Request: POST https://generativelanguage.googleapis.com/v1beta/models/x:generateContent "HTTP/1.1 429 Too Many Requests"';
  assert.equal(stopRuleForLine(gemini403), "http_403");
  assert.equal(stopRuleForLine(gemini429), "http_429");
});

test("handshake records (real InvalidStatus, redacted by the worker) feed through the matcher to their stop", () => {
  const rows = readFileSync(join(HERE, "fixtures", "worker-handshake-stop-records.txt"), "utf8")
    .split(/\r?\n/)
    .filter((l) => l && !l.startsWith("#"));
  assert.equal(rows.length, 3, "one record per handshake status: 403, 404, 429");
  const expected = { 403: "permission_denied", 404: "model_access", 429: "rate_limit" };
  for (const row of rows) {
    const [left, text] = row.split(" | ");
    const [status, reason] = left.split(" ");
    const seen = [];
    const watcher = createStopWatcher((rule) => seen.push(rule));
    assert.equal(watcher.feed(`${text}\n`), expected[status], `${status} -> ${reason}`);
    assert.deepEqual(seen, [expected[status]], "the tail's matcher stops the run once, on this record");
    assert.equal(STOP_REASON_RULES[reason], expected[status], "the worker category maps to the harness rule");
  }
});

// ---- X-10 ordering proof: timing capture (lib/timing.mjs), dry run and refusals ---------------------


test("X-10 tolerance: T is 3 s (inside the register's 2-5 s band) and the yes-to-click gap is 3 x T", () => {
  assert.equal(TOLERANCE_S, 3);
  assert.equal(GAP_MS, 9000);
  assert.equal(CAPTURE_SCHEMA, "acc-voice-ordering-capture/2");
  assert.equal(RTT_CAP_MS, 1000, "a sample over 1 s round trip is unusable");
  assert.equal(gapRemainingMs(1000, 1000 + 4000), 5000, "4 s after the yes: 5 s still to wait");
  assert.equal(gapRemainingMs(1000, 1000 + 9000), 0, "exactly 3 x T after: nothing to wait");
  assert.equal(gapRemainingMs(1000, 60000), 0, "long after: never negative");
  assert.throws(() => gapRemainingMs(undefined, 5), /both times/);
});

test("X-10 clock sample: a Date header gives the offset from the request midpoint, with the whole second's centre", () => {
  const s = offsetSample({ phase: "start", tSendMs: 10_000, tRecvMs: 10_100, dateHeader: "Wed, 09 Dec 2026 14:00:00 GMT" });
  const serverMs = Date.parse("Wed, 09 Dec 2026 14:00:00 GMT");
  assert.equal(s.rtt_ms, 100);
  assert.equal(s.offset_ms, serverMs + 500 - 10_050, "server estimate is the centre of the second");
  assert.equal(s.uncertainty_ms, 550, "half a second plus half the round trip");
  assert.equal(offsetSample({ phase: "end", tSendMs: 1, tRecvMs: 2, dateHeader: null }).error, "no usable Date header");
  assert.equal(offsetSample({ phase: "end", tSendMs: 5, tRecvMs: 2, dateHeader: "Wed, 09 Dec 2026 14:00:00 GMT" }).error, "invalid round trip");
});

test("X-10 clock verdict: OK with the mean offset; MISSING, UNRELIABLE and DRIFT are not OK", () => {
  const sample = (phase, offsetMs, rttMs = 80) => ({ phase, offset_ms: offsetMs, rtt_ms: rttMs, uncertainty_ms: 500 + rttMs / 2, date_header: "Wed, 09 Dec 2026 14:00:00 GMT" });
  const ok = summarizeClock(sample("start", 1000), sample("end", 1400));
  assert.equal(ok.status, "OK");
  assert.equal(ok.offset_ms, 1200, "mean of the two offsets");
  assert.equal(ok.drift_ms, 400);
  assert.equal(ok.band_ms, 3000, "band = max(T, uncertainty + drift)");
  assert.equal(summarizeClock(sample("start", 1000), null).status, "MISSING", "an absent end sample fails");
  assert.equal(summarizeClock({ phase: "start", error: "no usable Date header" }, sample("end", 1000)).status, "MISSING");
  assert.equal(summarizeClock({ ...sample("start", 1000), date_header: null }, sample("end", 1000)).status, "MISSING", "raw Date header removed fails");
  assert.equal(summarizeClock(sample("start", 1000, 1001), sample("end", 1000)).status, "UNRELIABLE", "round trip above the 1 s cap");
  assert.equal(summarizeClock(sample("start", 1000, 3500), sample("end", 1000)).status, "UNRELIABLE", "round trip above the 1 s cap");
  assert.equal(summarizeClock(sample("start", 0, 900), sample("end", 2500)).band_ms, 950 + 2500, "uses the worst uncertainty plus drift");
  const drift = summarizeClock(sample("start", 1000), sample("end", 5000));
  assert.equal(drift.status, "DRIFT", "start and end differ by more than T");
  assert.equal(drift.drift_ms, 4000);
  assert.equal(summarizeClock(sample("start", 0), sample("end", 3000)).status, "OK", "a drift of exactly T is within tolerance");
});

test("X-10 start sample: refused before the reservation when the Date header is missing or the round trip is over the cap", () => {
  assert.equal(startSampleProblem({ phase: "start", error: "clock request failed" }), "clock sample missing");
  assert.equal(startSampleProblem({ phase: "start", rtt_ms: 80, date_header: null }), "Date header missing");
  assert.equal(startSampleProblem({ phase: "start", rtt_ms: 1001, date_header: "Wed, 09 Dec 2026 14:00:00 GMT" }), "clock sample round trip above the cap");
  assert.equal(startSampleProblem({ phase: "start", rtt_ms: 1000, date_header: "Wed, 09 Dec 2026 14:00:00 GMT" }), null);
});

test("X-10 markers: found by step id and kind; the confirm click is #confirm; a missing marker is null", () => {
  const events = [
    { kind: "run_start", epoch_ms: 100, step_id: null },
    { kind: "confirmation_panel", visible: true, epoch_ms: 150, step_id: "step9_proposal_shown" },
    { kind: "speak_end", epoch_ms: 200, step_id: "step9_spoken_yes_no_click" },
    { kind: "click", selector: "#disconnect", epoch_ms: 230, step_id: "x" },
    { kind: "click", selector: "#confirm", epoch_ms: 900, step_id: "step10_confirm_click" },
    { kind: "snapshot_taken", label: "after-step13", epoch_ms: 1100, step_id: "after_step13" },
    { kind: "hangup", epoch_ms: 1200, step_id: "hangup" },
    { kind: "run_end", epoch_ms: 1300, step_id: null },
  ];
  const m = buildMarkers(events);
  assert.deepEqual(m, {
    run_start: 100,
    step9_prompt: 150,
    yes_end: 200,
    confirm_click: 900,
    after_step13: 1100,
    after_step19: null,
    after_call4: null,
    after_call5: null,
    after_call6: null,
    after_call7: null,
    after_call7b: null,
    after_call8: null,
    hangup: 1200,
    run_end: 1300,
  });
});

test("X-10 capture: an offline run with no clock sample is NOT_SAMPLED, never OK", () => {
  const cap = buildOrderingCapture({ scenario: "call3", mode: "offline", events: [], clockStart: null, clockEnd: null, clockNote: "offline run" });
  assert.equal(cap.schema, CAPTURE_SCHEMA);
  assert.equal(cap.clock.status, "NOT_SAMPLED");
  assert.equal(cap.min_gap_ms, 9000);
  const live = buildOrderingCapture({ scenario: "call3", mode: "live", events: [], clockStart: null, clockEnd: null });
  assert.equal(live.clock.status, "MISSING", "a live run with no samples is MISSING, never OK");
});

test("X-10 fetchClockSample: a fake fetch gives a timed sample; a failed request returns an error with no URL echoed", async () => {
  const times = [1000, 1100];
  const now = () => times.shift();
  const fakeOk = async (url, init) => {
    assert.equal(init.method, "HEAD");
    assert.equal(init.redirect, "manual");
    return { headers: { get: (k) => (k === "date" ? "Wed, 09 Dec 2026 14:00:00 GMT" : null) } };
  };
  const s = await fetchClockSample("https://site.example/", "start", { fetchFn: fakeOk, now });
  assert.equal(s.rtt_ms, 100);
  assert.equal(s.phase, "start");
  const failing = await fetchClockSample("https://site.example/secret-path", "end", { fetchFn: async () => { throw new Error("connect https://site.example/secret-path"); }, now: () => 5 });
  assert.equal(failing.error, "clock request failed");
  assert.doesNotMatch(JSON.stringify(failing), /secret-path/, "no URL in the sample");
});

test("X-10 scenario: call2 names the gap reference; a gap that names no earlier speak step is refused", () => {
  const scenario = loadScenario(join(HARNESS, "scenarios", "call2.yaml"), WAV_DIR);
  const confirm = scenario.steps.find((s) => s.id === "step10_confirm_click");
  assert.equal(confirm.min_gap_from, "step9_spoken_yes_no_click");
  const dir = tmp();
  const bad = join(dir, "bad.yaml");
  writeFileSync(bad, "id: bad\nmax_seconds: 60\nsteps:\n  - id: a\n    do: click\n    selector: \"#confirm\"\n    min_gap_from: nowhere\n");
  assert.throws(() => loadScenario(bad, WAV_DIR), /must name an earlier speak step/);
});

test("X-10 dry run: the synthetic timeline holds the 3 x T gap, and the capture it writes is OK with every call 2 marker", () => {
  const scenario = loadScenario(join(HARNESS, "scenarios", "call2.yaml"), WAV_DIR);
  const events = synthesizeEvents(scenario);
  const m = buildMarkers(events);
  assert.ok(m.yes_end !== null && m.confirm_click !== null && m.after_step13 !== null && m.hangup !== null && m.run_start !== null);
  assert.ok(m.confirm_click - m.yes_end >= GAP_MS, "the dry run enforces the gap too");
  const cap = buildOrderingCapture({ scenario: scenario.id, mode: "dry-run", events, clockStart: syntheticSample("start", 1_000_000), clockEnd: syntheticSample("end", 1_060_000) });
  assert.equal(cap.clock.status, "OK");
  // The synthetic site runs 1.2 s ahead; a whole-second Date header puts the estimate within its uncertainty.
  assert.ok(Math.abs(cap.clock.offset_ms - 1200) <= cap.clock.uncertainty_ms, "the offset estimate is within its uncertainty of the synthetic 1.2 s");
});

test("X-10 live mode refuses without ACC_SITE_CLOCK_URL before any reservation", () => {
  const ledger = join(tmp(), "call-counter.json");
  writeLedger(ledger);
  const baseline = join(tmp(), "baseline.json");
  writeFileSync(baseline, JSON.stringify({ counts: Object.fromEntries(REQUIRED_COUNTS.map((k) => [k, 0])), names: Object.fromEntries(LISTED_METRICS.map((k) => [k, []])) }));
  const log = join(tmp(), "worker.log");
  writeFileSync(log, "");
  const res = runNode(
    ["run-call.mjs", "--scenario", "scenarios/call1.yaml", "--keys-file", "C:\\nonexistent.env", "--run-root", join(tmp(), "runs")],
    { ACC_VOICE_CALL_COUNTER: ledger, ACC_VOICE_BASELINE: baseline, ACC_WORKER_LOG: log },
  );
  assert.notEqual(res.status, 0);
  assert.match(res.stderr, /ACC_SITE_CLOCK_URL/);
  assert.equal(readCounter(ledger).calls, 1, "no reservation without a clock offset to measure");
});

test("default call cap is 8, and upgradeCap safely raises a cap-3 ledger to 8 without resetting calls or history", () => {
  assert.equal(DEFAULT_CALL_CAP, 8);
  const path = join(tmp(), "call-counter.json");
  writeLedger(path); // cap: 3, calls: 1, history: [CALL_ONE]
  // Before upgrade, default cap=8 refuses because ledger still has cap: 3.
  assert.throws(() => reserveCallRecord(path, "call2"), /counter cap is 3, expected 8/);
  const up = upgradeCap(path, DEFAULT_CALL_CAP, { reason: "owner authorized calls 4-8", when: "2026-12-08T19:00:00Z" });
  assert.deepEqual(up, { previousCap: 3, cap: 8, calls: 1 });
  const upgraded = readCounter(path);
  assert.equal(upgraded.cap, 8);
  assert.equal(upgraded.calls, 1);
  assert.deepEqual(upgraded.history, [CALL_ONE]);
  assert.deepEqual(upgraded.cap_history, [{ from: 3, to: 8, upgraded_at: "2026-12-08T19:00:00Z", reason: "owner authorized calls 4-8" }]);
  for (let i = 2; i <= 8; i++) {
    const r = reserveCallRecord(path, `call${i}`);
    assert.equal(r.calls, i);
    finalizeReservation(path, r.reservationId, { status: DONE });
  }
  assert.throws(() => reserveCall(path, "call9"), CallCapReached);
  assert.equal(readCounter(path).calls, 8);
});

test("upgradeCap is strictly one-way and refuses halted, locked, missing, or malformed ledgers", () => {
  const path = join(tmp(), "c.json");
  writeLedger(path, campaignLedger([CALL_ONE], { cap: 8 }));
  assert.throws(() => upgradeCap(path, 3), /cannot lower call cap from 8 to 3/);
  assert.throws(() => upgradeCap(path, 8), /already 8/);
  assert.throws(() => upgradeCap(path, 0), /positive integer/);
  assert.throws(() => upgradeCap(path, -1), /positive integer/);
  assert.throws(() => upgradeCap(join(tmp(), "missing.json"), 8), /does not exist/);

  const locked = join(tmp(), "locked.json");
  writeLedger(locked);
  writeFileSync(`${locked}.lock`, "held");
  assert.throws(() => upgradeCap(locked, 8), /locked/);
  assert.equal(readCounter(locked).cap, 3);

  const halted = join(tmp(), "halted.json");
  writeLedger(halted);
  writeHaltMarker(halted, { reason: "test" });
  assert.throws(() => upgradeCap(halted, 8), /halt marker/);
  assert.equal(readCounter(halted).cap, 3);
});

test("upgrade-cap.mjs CLI upgrades ACC_VOICE_CALL_COUNTER from 3 to 8 and refuses missing env or lowering", () => {
  const noEnv = runNode(["upgrade-cap.mjs"]);
  assert.equal(noEnv.status, 2);
  assert.match(noEnv.stderr, new RegExp(LEDGER_ENV));

  const ledger = join(tmp(), "call-counter.json");
  writeLedger(ledger);
  const ok = runNode(["upgrade-cap.mjs", "--to", "8", "--reason", "owner go"], { ACC_VOICE_CALL_COUNTER: ledger });
  assert.equal(ok.status, 0, ok.stderr);
  assert.match(ok.stdout, /cap upgraded: 3 -> 8 \(calls used: 1\)/);
  assert.equal(readCounter(ledger).cap, 8);
  assert.equal(readCounter(ledger).calls, 1);

  const lower = runNode(["upgrade-cap.mjs", "--to", "3"], { ACC_VOICE_CALL_COUNTER: ledger });
  assert.equal(lower.status, 2);
  assert.match(lower.stderr, /cannot lower/);
});

test("X-10 dry run markers cover calls 4-8 (including call 5 yes_end, confirm_click, after_call5)", () => {
  for (const id of ["call4", "call5", "call6", "call7", "call7b", "call8"]) {
    const scenario = loadScenario(join(HARNESS, "scenarios", `${id}.yaml`), WAV_DIR);
    const events = synthesizeEvents(scenario);
    const m = buildMarkers(events);
    assert.ok(m.run_start !== null && m.hangup !== null && m.run_end !== null, id);
    assert.ok(m[`after_${id}`] !== null, `${id} has after_${id} marker`);
    if (id === "call5") {
      assert.ok(m.yes_end !== null && m.confirm_click !== null, "call5 has yes_end and confirm_click");
      assert.ok(m.confirm_click - m.yes_end >= GAP_MS, "call5 enforces 3 x T gap");
    }
  }
});

test("X-10 marker tie prevention: waitNextMs advances past the previous marker epoch_ms", async () => {
  for (const kind of ["snapshot_taken", "hangup", "click", "speak_end", "run_start", "run_end"]) {
    assert.ok(MARKER_EVENT_KINDS.has(kind), `${kind} is a marker event`);
  }
  const firstMs = Date.now();
  const nextMs = await waitNextMs(firstMs);
  assert.ok(nextMs > firstMs, `expected ${nextMs} > ${firstMs}`);

  // Fake clock: stays on `firstMs` for 3 ticks, then advances.
  let ticks = 0;
  let clock = 1_700_000_000_000;
  const waited = await waitNextMs(clock, {
    now: () => clock,
    sleepFn: async () => { ticks++; if (ticks >= 3) clock += 1; },
  });
  assert.equal(ticks, 3);
  assert.equal(waited, 1_700_000_000_001);
});

test("worker call log watcher: tails synthetic log for committed calls.log_call and times out when absent", async () => {
  assert.equal(CALL_LOG_WAIT_MS, 90000);
  assert.equal(isCallLogCommittedLine('{"ai_method": "calls.log_call", "status": "committed"}'), true);
  assert.equal(isCallLogCommittedLine('{"ai_method": "calls.log_call", "status": "failed"}'), false);
  assert.equal(isCallLogCommittedLine('{"ai_method": "booking.book", "status": "committed"}'), false);

  const dir = tmp();
  const log = join(dir, "worker.log");
  // Historical line before the run starts must be ignored.
  writeFileSync(log, '{"ai_method": "calls.log_call", "status": "committed", "seq": 0}\n');

  let stopped = null;
  const stopWatcher = createStopWatcher((r) => { stopped = r; });
  const callLogWatcher = createCallLogWatcher();
  callLogWatcher.bindRoom("r1"); // S2-7 Sol r12 finding 3: the commit must name the bound room
  const tail = createLogTail(log, createMultiWatcher(stopWatcher, callLogWatcher), { intervalMs: 60000 });
  try {
    // No committed line appended yet -> times out false.
    const missing = await waitForCallLog(tail, callLogWatcher, { timeoutMs: 30, pollMs: 5 });
    assert.equal(missing, false);
    assert.equal(callLogWatcher.committed, false);

    // Append a committed line asynchronously, as the worker does ~20 s after disconnect.
    setTimeout(() => {
      appendFileSync(log, '2026-12-08T15:00:20Z INFO {"ai_method": "calls.log_call", "status": "committed", "session": "s1", "room": "r1"}\n');
    }, 15);
    const seen = await waitForCallLog(tail, callLogWatcher, { timeoutMs: 1000, pollMs: 5 });
    assert.equal(seen, true);
    assert.equal(callLogWatcher.committed, true);
    assert.equal(stopped, null);
  } finally {
    tail.drain();
  }

  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  assert.match(src, /worker_call_log_written/);
  assert.match(src, /call log written; safe to stop the worker/);
  assert.match(src, /call log NOT seen; do not stop the worker yet/);
  assert.match(src, /if \(stopRule\)[\s\S]*call log wait skipped/);
});

test("upgradeCap and upgrade-cap.mjs refuse targets above DEFAULT_CALL_CAP (8)", () => {
  const path = join(tmp(), "cap-ceiling.json");
  writeLedger(path); // cap: 3
  assert.throws(() => upgradeCap(path, DEFAULT_CALL_CAP + 1), /cannot raise call cap above 8/);
  assert.equal(readCounter(path).cap, 3);

  const tooHigh = runNode(["upgrade-cap.mjs", "--to", "9"], { ACC_VOICE_CALL_COUNTER: path });
  assert.equal(tooHigh.status, 2);
  assert.match(tooHigh.stderr, /cannot exceed DEFAULT_CALL_CAP \(8\)/);
  assert.equal(readCounter(path).cap, 3);
});

test("isCallLogCommittedLine tolerates JSON whitespace and requires literal calls.log_call", () => {
  assert.equal(isCallLogCommittedLine('{"ai_method":"calls.log_call","status":"committed"}'), true);
  assert.equal(isCallLogCommittedLine('{"ai_method":  "calls.log_call",  "status":  "committed"}'), true);
  assert.equal(isCallLogCommittedLine('{"ai_method" : "calls.log_call" , "status" : "committed"}'), true);
  assert.equal(isCallLogCommittedLine('{"ai_method": "callsXlog_call", "status": "committed"}'), false);
});

test("call6 gives ticket consent exactly once (no double-consent risk)", () => {
  const scenario = loadScenario(join(HARNESS, "scenarios", "call6.yaml"), WAV_DIR);
  const speaks = scenario.steps.filter((s) => s.do === "speak");
  assert.equal(speaks.length, 6);
  assert.equal(speaks.some((s) => s.wav === "c6_log_it.wav"), false);
  assert.equal(speaks[speaks.length - 1].id, "c6_ticket_consent");
  assert.equal(speaks[speaks.length - 1].wav, "c6_ticket_yes.wav");
});

test("stop rule: receptionist.usage call-usage summary with errors=none and key=unavailable telemetry do not stop", () => {
  // Exact call 3 usage summary line that previously false-positived on model=... unavailable.
  const call3Usage = '2026-12-08 16:59:29,173 - INFO receptionist.usage - call usage: provider=gemini-live model=gemini-3.8-live duration_s=41.38 replies=0 e2e_latency_mean_s=unavailable e2e_latency_max_s=unavailable llm_in=6674 llm_in_audio=593 llm_in_text=4953 llm_out=284 llm_out_audio=284 llm_out_text=0 llm_out_reasoning=0 errors=none cost_usd=unavailable allowance_remaining=unavailable first_audio_s=unavailable {"room": "acc-p1-c3-20261208t215844z"}';
  assert.equal(stopRuleForLine(call3Usage), null);
  assert.equal(scanText(call3Usage), null);

  // key=unavailable telemetry without receptionist.usage also does not match model_access.
  assert.equal(stopRuleForLine("telemetry: model=gemini-3.8-live cost_usd=unavailable allowance_remaining=unavailable"), null);

  // Real model-access errors still stop.
  for (const [line, want] of [
    ["models/gemini-3.8-live is not found for API version v1beta", "model_access"],
    ["model gemini-3.8-live not available in your region", "model_access"],
    ["model gemini-3.8-live is unavailable", "model_access"],
    ["Permission denied: model access", "permission_denied"],
  ]) {
    assert.equal(stopRuleForLine(line), want, line);
  }
});

test("stop rule: receptionist.usage with non-none errors still stops on stop-rule errors, not on unrelated errors", () => {
  const base = "2026-12-08 16:59:29,173 - INFO receptionist.usage - call usage: provider=gemini-live model=gemini-3.8-live duration_s=41.38 e2e_latency_mean_s=unavailable";
  // Non-stop-rule error (TimeoutError) + key=unavailable must NOT falsely trigger model_access.
  assert.equal(stopRuleForLine(`${base} errors=TimeoutError:1 cost_usd=unavailable`), null);
  // Real stop-rule errors in errors= or stop_reason= MUST still stop.
  assert.equal(stopRuleForLine(`${base} errors=quota_exceeded:1 cost_usd=unavailable`), "quota");
  assert.equal(stopRuleForLine(`${base} errors=rate_limit_exceeded:1 cost_usd=unavailable`), "rate_limit");
  assert.equal(stopRuleForLine(`${base} errors=RESOURCE_EXHAUSTED:1 cost_usd=unavailable`), "resource_exhausted");
  assert.equal(stopRuleForLine(`${base} errors=permission_denied:1 cost_usd=unavailable`), "permission_denied");
  assert.equal(stopRuleForLine(`${base} errors=none stop_reason=model_access`), "model_access");
});

test("stop rule: receptionist.usage real classify_error labels (with/without fatal, multiple, and non-stopping)", () => {
  const base = "2026-12-08 16:59:29,173 - INFO receptionist.usage - call usage: provider=gemini-live model=gemini-3.8-live duration_s=41.38 e2e_latency_mean_s=unavailable";
  // Real stopping labels without and with (fatal), plus cost_usd=unavailable.
  assert.equal(stopRuleForLine(`${base} errors=rate_limit:1 cost_usd=unavailable`), "rate_limit");
  assert.equal(stopRuleForLine(`${base} errors=rate_limit(fatal):1 cost_usd=unavailable`), "rate_limit");
  assert.equal(stopRuleForLine(`${base} errors=auth:1 cost_usd=unavailable`), "auth_invalid");
  assert.equal(stopRuleForLine(`${base} errors=auth(fatal):2 cost_usd=unavailable`), "auth_invalid");
  assert.equal(stopRuleForLine(`${base} errors=model_rejected:1 cost_usd=unavailable`), "model_access");
  assert.equal(stopRuleForLine(`${base} errors=model_rejected(fatal):1 cost_usd=unavailable`), "model_access");
  // Multiple comma-separated labels: non-stopping + stopping still stops.
  assert.equal(stopRuleForLine(`${base} errors=timeout:1,rate_limit:1 cost_usd=unavailable`), "rate_limit");
  assert.equal(stopRuleForLine(`${base} errors=other:2,auth(fatal):1 cost_usd=unavailable`), "auth_invalid");
  assert.equal(stopRuleForLine(`${base} errors=connection:1,model_rejected:1 cost_usd=unavailable`), "model_access");
  // Non-stopping real labels (timeout, connection, other) must stay null.
  assert.equal(stopRuleForLine(`${base} errors=timeout:1 cost_usd=unavailable`), null);
  assert.equal(stopRuleForLine(`${base} errors=connection:1 cost_usd=unavailable`), null);
  assert.equal(stopRuleForLine(`${base} errors=other:1 cost_usd=unavailable`), null);
  assert.equal(stopRuleForLine(`${base} errors=timeout(fatal):1,connection:2,other(fatal):1 cost_usd=unavailable`), null);
  // stop_reason= takes precedence over usage errors=.
  assert.equal(stopRuleForLine(`${base} errors=rate_limit:1 stop_reason=quota cost_usd=unavailable`), "quota");
});

test("stop rule: replaying all benign worker log lines from calls 2, 2b, and 3 produces no stop", () => {
  const fixture = readFileSync(join(HERE, "fixtures", "worker-benign-call-logs.txt"), "utf8");
  const lines = fixture.split(/\r?\n/).filter((l) => l && !l.startsWith("#"));
  assert.ok(lines.length >= 50, "covers full worker lifecycle lines");
  for (const line of lines) {
    assert.equal(stopRuleForLine(line), null, line);
  }
  let stopped = null;
  const watcher = createStopWatcher((rule) => { stopped = rule; });
  watcher.feed(lines.join("\n") + "\n");
  watcher.flush();
  assert.equal(stopped, null);
});

test("remote audio saver: persists tracks before browser.close() on stop, and is idempotent", async () => {
  const dir = tmp();
  mkdirSync(join(dir, "audio"), { recursive: true });
  const order = [];
  let pageClosed = false;
  const fakePage = { id: "page" };
  const fakeBrowser = {
    close: async () => {
      pageClosed = true;
      order.push("browser_close");
    },
  };
  const events = [];
  const fakeLog = { event: (kind, data) => events.push({ kind, data }) };
  const payloadB64 = Buffer.from("WEBM-TEST-BYTES").toString("base64");
  let collectCalls = 0;
  const saveRemoteAudio = createRemoteAudioSaver({
    getPage: () => fakePage,
    runDir: dir,
    log: fakeLog,
    collect: async () => {
      collectCalls++;
      assert.equal(pageClosed, false, "collect runs before browser.close()");
      order.push("collect");
      return [{ index: 0, error: null, bytes: 15, webmB64: payloadB64 }];
    },
  });

  // Simulate onStop firing during call or post-hangup wait.
  await saveRemoteAudio().finally(() => fakeBrowser.close());
  // Second call from normal/finally teardown returns cached tracks without re-evaluating closed page.
  const tracksAgain = await saveRemoteAudio();

  assert.deepEqual(order, ["collect", "browser_close"]);
  assert.equal(collectCalls, 1);
  assert.equal(tracksAgain.length, 1);
  assert.equal(readFileSync(join(dir, "audio", "remote-track-0.webm"), "utf8"), "WEBM-TEST-BYTES");
  assert.deepEqual(events, [{ kind: "remote_track_captured", data: { index: 0, bytes: 15, error: null } }]);
});

test("remote audio saver: resolves [] within timeout and emits audio save timed out when collect hangs", async () => {
  const dir = tmp();
  const events = [];
  const fakeLog = { event: (kind, data) => events.push({ kind, data }) };
  const saveRemoteAudio = createRemoteAudioSaver({
    getPage: () => ({ id: "hung-page" }),
    runDir: dir,
    log: fakeLog,
    collect: () => new Promise(() => {}),
    timeoutMs: 25,
  });
  const start = Date.now();
  const tracks = await saveRemoteAudio();
  const elapsed = Date.now() - start;
  assert.deepEqual(tracks, []);
  assert.ok(elapsed < 1000, `expected fast timeout, got ${elapsed}ms`);
  assert.deepEqual(events, [{ kind: "audio_save_timed_out", data: { message: "audio save timed out", timeout_ms: 25 } }]);
});

test("remote audio saver: logs remote_track_save_failed on collect or write failure and resolves []", async () => {
  const dir = tmp();
  const events = [];
  const fakeLog = { event: (kind, data) => events.push({ kind, data }) };
  const saveOnCollectFail = createRemoteAudioSaver({
    getPage: () => ({ id: "page" }),
    runDir: dir,
    log: fakeLog,
    collect: async () => { throw new Error("renderer crashed"); },
  });
  assert.deepEqual(await saveOnCollectFail(), []);
  assert.equal(events.length, 1);
  assert.equal(events[0].kind, "remote_track_save_failed");
  assert.match(events[0].data.error, /renderer crashed/);

  const writeEvents = [];
  const payloadB64 = Buffer.from("WEBM-TEST-BYTES").toString("base64");
  const saveOnWriteFail = createRemoteAudioSaver({
    getPage: () => ({ id: "page" }),
    runDir: join(dir, "missing-subdir"),
    log: { event: (kind, data) => writeEvents.push({ kind, data }) },
    collect: async () => [{ index: 0, error: null, bytes: 15, webmB64: payloadB64 }],
  });
  assert.deepEqual(await saveOnWriteFail(), []);
  assert.equal(writeEvents.length, 1);
  assert.equal(writeEvents[0].kind, "remote_track_save_failed");
});

test("waitForCallLog exits early when shouldStop becomes true", async () => {
  const dir = tmp();
  const log = join(dir, "worker.log");
  writeFileSync(log, "");
  let stopped = null;
  const stopWatcher = createStopWatcher((r) => { stopped = r; });
  const callLogWatcher = createCallLogWatcher();
  callLogWatcher.bindRoom("r1"); // S2-7 Sol r12 finding 3: the commit must name the bound room
  const tail = createLogTail(log, createMultiWatcher(stopWatcher, callLogWatcher), { intervalMs: 60000 });
  try {
    appendFileSync(log, "RESOURCE_EXHAUSTED\n");
    let sleeps = 0;
    const ok = await waitForCallLog(tail, callLogWatcher, {
      timeoutMs: 60000,
      pollMs: 5,
      shouldStop: () => Boolean(stopped),
      sleepFn: async () => { sleeps++; },
    });
    assert.equal(ok, false);
    assert.equal(stopped, "resource_exhausted");
    assert.equal(sleeps, 0, "stopped on initial poll without waiting 60 s");
  } finally {
    tail.drain();
  }
});

test("run-call wiring: onStop and finally save remote audio before browser close, and waitForCallLog checks shouldStop", () => {
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  assert.match(src, /const saveRemoteAudio = createRemoteAudioSaver\(/);
  assert.match(src, /saveRemoteAudio\(\)\.finally\(\(\) => \{\s*shutdown\.run\(\)\.catch\(\(\) => \{\}\);\s*\}\);/);
  assert.match(src, /waitForCallLog\(stopWatch, callLogWatcher, \{ timeoutMs: Math\.max\(0, Math\.min\(CALL_LOG_WAIT_MS, deadline - Date\.now\(\)\)\), shouldStop: \(\) => Boolean\(stopRule\) \|\| Boolean\(stopWatch && stopWatch\.failure\(\)\) \}\)/);
  const finallyIdx = src.indexOf("} finally {");
  const saveInFinally = src.indexOf("await saveRemoteAudio();", finallyIdx);
  const closeInFinally = src.indexOf("shutdown.run()", finallyIdx);
  assert.ok(saveInFinally > finallyIdx && closeInFinally > saveInFinally, "finally saves remote audio before closing browser");
});

test("run-call wiring (finding 1): the reserved interval is the scenario cap plus the shutdown margin, and the hard close is at the cap", () => {
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  // The hard close is at the end of the scenario cap, not 10 s after it.
  assert.doesNotMatch(src, /deadlineMs \+ 10000/);
  assert.doesNotMatch(src, /setTimeout\(\(\) => \{ aborted = "deadline"; browser\.close/);
  assert.match(src, /hard = armHardClose\(\{[\s\S]*?aborted = "deadline";\s*log\.event\("hard_close"/);
  assert.match(src, /if \(browserClosed && hardTimer\) clearTimeout\(hardTimer\);/);
  // The settlement uses the real elapsed time: no clamp to the reservation.
  assert.doesNotMatch(src, /Math\.min\(\(Date\.now\(\) - reservedAtMs\)/);
  assert.match(src, /minutes: elapsedMin, measuredUsd: measuredUsdNow, partialUsd: partialUsdNow, spendStop, evidence: evidenceSummary \}/);
  // Shutdown is not cut short: the hard timer is cleared only after the browser closes, on every path.
  const finallyAt = src.indexOf("} finally {");
  const closeAt = src.indexOf("shutdown.run()", finallyAt);
  const clearAt = src.indexOf("if (browserClosed && hardTimer) clearTimeout(hardTimer);", finallyAt);
  assert.ok(closeAt > finallyAt && clearAt > closeAt, "the hard timer is cleared only after the browser close, not before it");
  assert.doesNotMatch(src.slice(finallyAt, closeAt), /clearTimeout\(hardTimer\)/, "no clear before the shutdown runs");
  // Disarm only after a confirmed shutdown: a failed close leaves the hard timer armed.
  assert.match(src, /if \(browserClosed && hardTimer\) clearTimeout\(hardTimer\);/);
  // The reservation carries the margin, and a HALTED settlement is a ledger failure for the verdict.
  assert.match(src, /if \(fin\.halt\) verdict\.failures\.push/);
});

test("run-call wiring (finding 5): no raw worker output file, no ledger path in the AH reservation event", () => {
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  assert.doesNotMatch(src, /worker-container\.log/, "docker output is never written to the bundle");
  assert.doesNotMatch(src, /createContainerLogReader\(\{[\s\S]*?outFile/, "the container reader takes no output file");
  const ahEvent = src.match(/log\.event\("call_reserved", \{ calls_used: reservation\.calls, cap: AH_CAMPAIGN\.hardCalls[^\n]*\}\);/);
  assert.ok(ahEvent, "the AH reservation event exists");
  assert.doesNotMatch(ahEvent[0], /ledger/, "the AH reservation event carries no ledger path");
});

test("run-call --rerun-of: refuses a malformed id, an offline run, and a non-AH scenario before any reservation", () => {
  const ledger = join(tmp(), "call-counter.json");
  writeLedger(ledger);
  const UUID = "3f2a9c10-7b1e-4d2a-9c8e-0a1b2c3d4e5f";
  const bad = runNode(["run-call.mjs", "--scenario", "scenarios/call1.yaml", "--rerun-of", "not-an-id"], { ACC_VOICE_CALL_COUNTER: ledger });
  assert.equal(bad.status, 2);
  assert.match(bad.stderr, /--rerun-of must name one reservation id/);
  const missing = runNode(["run-call.mjs", "--scenario", "scenarios/call1.yaml", "--rerun-of"], { ACC_VOICE_CALL_COUNTER: ledger });
  assert.equal(missing.status, 2);
  assert.match(missing.stderr, /--rerun-of must name one reservation id/);
  const offline = runNode(["run-call.mjs", "--offline", "--scenario", "scenarios/call1.yaml", "--rerun-of", UUID]);
  assert.equal(offline.status, 2);
  assert.match(offline.stderr, /live only/);
  // call1 is the archived legacy campaign: a re-run of it is refused, and the ledger is untouched.
  const legacy = runNode(["run-call.mjs", "--scenario", "scenarios/call1.yaml", "--rerun-of", UUID], { ACC_VOICE_CALL_COUNTER: ledger });
  assert.equal(legacy.status, 2);
  assert.match(legacy.stderr, /--rerun-of applies to acc-ah-protocol only/);
  assert.equal(readCounter(ledger).calls, 1, "no reservation for a refused re-run");
});

test("run-call wiring: --rerun-of reaches the AH reservation, a pre-work failure is passed to the settle, and scenario work is marked", () => {
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  assert.match(src, /const reservedSeconds = scenario\.max_seconds \+ AH_CAMPAIGN\.shutdownMarginSeconds;/);
  assert.match(src, /worstCaseSeconds: reservedSeconds, rerunOf: args\.rerunOf \}/);
  assert.match(src, /settleAhRun\(ledgerPath, reservation\.reservationId, \{ stopRule, logComplete, failure: preWorkFailure,/);
  assert.match(src, /scenarioWorkStarted = true;\n\s+for \(const step of scenario\.steps\)/);
  assert.match(src, /if \(reservation && !scenarioWorkStarted\) preWorkFailure = \{ reason: preWorkReason, scenarioWorkStarted: false \};/);
});

test("evidence carries no operator path: the ledger path and the install folders are hidden in verdict, events and transcript", () => {
  const marker = "LEDGERMARK-7f3a9c2e";
  const ledgerPath = join(tmp(), marker, "call-counter.json");
  const runDir = join(tmp(), marker, "run-folder");
  const { redact, redactObject } = makeRedactor([], { hidePaths: [ledgerPath, runDir, HARNESS] });
  // The shapes run-call.mjs writes: verdict.json and events.jsonl are redacted by value, then serialised; transcript.txt is text.
  const verdict = {
    scenario: "call1",
    counter_ledger_used: true,
    ledger: `ledger NOT updated: EPERM: rename '${ledgerPath}.tmp'`,
    failures: [{ step: "ledger", reason: `could not open ${ledgerPath}` }],
  };
  const events = [{ kind: "call_reserved", calls_used: 2, cap: 8 }, { kind: "run_start", note: `run folder ${runDir}` }];
  const verdictText = JSON.stringify(redactObject(verdict), null, 2) + "\n";
  const eventsText = events.map((e) => JSON.stringify(redactObject(e))).join("\n");
  const transcriptText = redact(`[+0.00s] ledger at ${ledgerPath}\n`);
  for (const text of [verdictText, eventsText, transcriptText]) assert.equal(text.includes(marker), false, "the ledger marker never reaches evidence");
  assert.equal(JSON.parse(verdictText).counter_ledger_used, true, "the verdict records only that the ledger was used");
  // Paths the hidden list does not name are still masked by shape (drive-letter and POSIX absolute paths).
  const shaped = redact(`see C:\\Users\\op\\${marker}\\ledger.json\nalso /home/op/${marker}/ledger.json\nhttps://example.test/x stays`);
  assert.equal(shaped.includes(marker), false);
  assert.equal(shaped, "see [PATH]\nalso [PATH]\nhttps://example.test/x stays", "URLs are not mistaken for drive paths");
});

// Finding 4: redaction works on string values (walking the object), so JSON stays valid and paths with spaces are masked.
test("redactor masks a Windows path with spaces in full, registered or by shape", () => {
  const chrome = "C:\\Program Files\\Chromium\\chrome.exe";
  assert.equal(makeRedactor([], { hidePaths: [chrome] }).redact(`launch ${chrome} now`), "launch [PATH]", "registered path: the unquoted span runs to end of line");
  assert.equal(makeRedactor([]).redact(`launch ${chrome} now`), "launch [PATH]", "masked by shape when not registered");
});

test("redactor keeps JSON valid after a path followed by an escaped quote, and masks path values by value", () => {
  const r = makeRedactor([], { hidePaths: ["C:\\Users\\op\\run"] });
  const obj = {
    reason: 'open "C:\\Users\\op\\ledger.json" failed',
    path: "C:\\Users\\op\\run\\x.json",
    nested: [{ msg: 'say "hi" at C:\\Program Files\\Chromium\\chrome.exe' }],
  };
  const back = JSON.parse(JSON.stringify(r.redactObject(obj), null, 2));
  assert.equal(back.reason, 'open "[PATH]" failed');
  assert.equal(back.path, "[PATH]");
  assert.equal(back.nested[0].msg, 'say "hi" at [PATH]');
});

test("redactor walks the object: secrets in values and keys are masked, and objects with toJSON serialise as before", () => {
  const r = makeRedactor(["sup3rSecretValue"]);
  const back = JSON.parse(JSON.stringify(r.redactObject({ "key sup3rSecretValue": { v: "x sup3rSecretValue" }, when: new Date(0), n: 3, ok: true, none: null })));
  assert.deepEqual(back, { "key [REDACTED]": { v: "x [REDACTED]" }, when: "1970-01-01T00:00:00.000Z", n: 3, ok: true, none: null });
});

test("redactJsonText applies the same policy to a copied JSON snapshot, and redacts non-JSON text as plain text", () => {
  const r = makeRedactor(["sup3rSecretValue"], { hidePaths: ["C:\\Program Files\\Chromium\\chrome.exe"] });
  const text = JSON.stringify({ note: 'run C:\\Program Files\\Chromium\\chrome.exe "quoted" sup3rSecretValue' });
  assert.equal(JSON.parse(r.redactJsonText(text)).note, "run [PATH]");
  assert.equal(r.redactJsonText("not json C:\\Users\\op\\a.json"), "not json [PATH]");
});

test("run-call wiring: the Chromium path is registered, structured files are redacted by value, and the snapshot copy uses the same policy", () => {
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  assert.match(src, /hiddenPaths = \[[^\]]*args\.chrome/, "the Chromium executable is a hidden path");
  assert.match(src, /JSON\.stringify\(redactObject\(verdict\), null, 2\)/);
  assert.match(src, /log\.events\.map\(\(e\) => JSON\.stringify\(redactObject\(e\)\)\)/);
  assert.match(src, /JSON\.stringify\(redactObject\(capture\), null, 2\)/);
  assert.match(src, /checkPrerunSnapshot\(runDir, log, verdict, baselineCounts, runId, redactJsonText\)/);
  assert.match(src, /writeFileSync\(join\(outDir, "pre-run\.json"\), redactCopy\(text\)\)/);
});

// Finding 1: the browser process handle comes from BrowserServer (launchServer), checked against playwright-core's typings.
test("browser kill handle: launchServer returns a BrowserServer with close, kill and process; the Browser type has no process()", async () => {
  const { chromium } = await import("playwright-core");
  assert.equal(typeof chromium.launchServer, "function");
  assert.equal(typeof chromium.connect, "function");
  const types = readFileSync(join(HARNESS, "node_modules", "playwright-core", "types", "types.d.ts"), "utf8");
  const declaration = (name) => {
    const start = types.indexOf(`export interface ${name} {`);
    assert.ok(start >= 0, `${name} is declared`);
    return types.slice(start, types.indexOf("\n}\n", start));
  };
  const server = declaration("BrowserServer");
  assert.match(server, /close\(\): Promise<void>;/);
  assert.match(server, /kill\(\): Promise<void>;/);
  assert.match(server, /process\(\): ChildProcess;/);
  assert.match(server, /wsEndpoint\(\): string;/);
  assert.doesNotMatch(declaration("Browser"), /process\(\)/, "the Browser from chromium.launch or connect has no process handle");
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  assert.match(src, /browserServer = await chromium\.launchServer\(\{/);
  assert.match(src, /browser = await chromium\.connect\(browserServer\.wsEndpoint\(\)\)/);
  assert.doesNotMatch(src, /chromium\.launch\(/, "no launch() without a kill handle");
  assert.match(src, /createBrowserShutdown\(\(\) => browserServer, SHUTDOWN_GRACE\)/);
});

// Finding 2 (wiring): every docker read reports a lost monitor to the call, which ends it.
test("run-call wiring: a lost container log monitor ends the active call", () => {
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  assert.match(src, /pollTimeoutMs: 10000/);
  assert.match(src, /onError: \(\) => \{ containerReadFailed = true; endCallMonitorLost\(\); \}/);
  assert.match(src, /if \(!aborted\) aborted = "worker-log-monitor-lost";/);
  assert.match(src, /startTeardownNow\(shutdown, saveRemoteAudio\)\.catch/);
});

// Round 4, item 4: wholly-path values, quoted paths, spaced filenames, Program Files (x86) and JSON validity.
test("redactor masks a value that is wholly a Windows path, including spaced filenames", () => {
  const r = makeRedactor([]);
  assert.equal(r.redact("C:\\Users\\op\\Private Project Notes.txt"), "[PATH]");
  assert.equal(r.redact("file C:\\Users\\op\\Private Project Notes.txt; next"), "file [PATH]", "unquoted span runs to end of line");
  assert.equal(r.redact("launch C:\\Program Files (x86)\\App\\x.exe, ok"), "launch [PATH]", "commas are path punctuation");
});

test("redactor masks quoted paths from the drive letter to the closing quote, including Program Files (x86)", () => {
  const r = makeRedactor([]);
  assert.equal(r.redact('open "C:\\Users\\op\\Private Project Notes.txt" failed'), 'open "[PATH]" failed');
  assert.equal(r.redact('run "C:\\Program Files (x86)\\App\\x.exe" now'), 'run "[PATH]" now');
  assert.equal(r.redact("run 'C:\\Program Files (x86)\\App\\x.exe' now"), "run '[PATH]", "single-quoted: masked to the end of the line (round 10)");
});

test("redactor keeps JSON valid for spaced, quoted and parenthesised paths in values", () => {
  const r = makeRedactor(["sup3rSecretValue"]);
  const obj = {
    msg: 'open "C:\\Users\\op\\Private Project Notes.txt" failed',
    exe: "C:\\Program Files (x86)\\App\\x.exe",
    list: ['said "C:\\a b\\c.txt" and sup3rSecretValue'],
  };
  const back = JSON.parse(JSON.stringify(r.redactObject(obj), null, 2));
  assert.equal(back.msg, 'open "[PATH]" failed');
  assert.equal(back.exe, "[PATH]");
  assert.equal(back.list[0], 'said "[PATH]" and [REDACTED]');
});

test("run-call wiring: a monitor failure is checked before the reservation and in the dispatch sequence, and stops the call-log wait", () => {
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  assert.match(src, /gateBeforeMint\(\{\s*snapshot: \(\) => checkPrerunSnapshot\([^)]*\),\s*monitor: stopWatch,/);
  assert.match(src, /await dispatchGuarded\(\{\s*monitor: stopWatch,/);
  assert.match(src, /click: \(\) => page\.click\("#connect"\)/);
  assert.match(src, /shouldStop: \(\) => Boolean\(stopRule\) \|\| Boolean\(stopWatch && stopWatch\.failure\(\)\)/);
  assert.match(src, /const shutdown = createBrowserShutdown\(\(\) => browserServer/);
});

// Round 5, item 4: complete path spans are matched first, then the registered prefixes are applied to what is left.
test("registered prefix does not split a quoted path: the whole span is masked to the closing quote", () => {
  const r = makeRedactor([], { hidePaths: ["C:\\run\\dir"] });
  assert.equal(r.redact('open "C:\\run\\dir\\Private Folder\\Private Report.json" failed'), 'open "[PATH]" failed');
});

test("an unquoted path with a comma is masked to the end of the line, comma included", () => {
  const r = makeRedactor([], { hidePaths: ["C:\\run\\dir"] });
  assert.equal(r.redact("file C:\\run\\dir\\a, b.txt ok"), "file [PATH]");
  assert.equal(makeRedactor([]).redact("file C:\\run\\dir\\a, b.txt ok"), "file [PATH]", "same without registration");
});

// Round 6, item 2: complete POSIX spans are matched first, like Windows spans, and the registered prefixes come after.
test("registered POSIX prefix does not leak the suffix: the quoted span is masked to the closing quote", () => {
  const r = makeRedactor([], { hidePaths: ["/tmp/run"] });
  assert.equal(r.redact('open "/tmp/run/Private Report.json" failed'), 'open "[PATH]" failed');
});

test("a registered POSIX path with spaces and punctuation is masked whole, unquoted", () => {
  const r = makeRedactor([], { hidePaths: ["/tmp/run dir"] });
  assert.equal(r.redact("see /tmp/run dir/a (b), c.txt now"), "see [PATH]");
});

test("an unquoted POSIX path with a comma is masked to the end of the line, comma included", () => {
  const r = makeRedactor([]);
  assert.equal(r.redact("file /tmp/run/a, b.txt ok"), "file [PATH]");
});

test("URLs are not masked as POSIX paths", () => {
  const r = makeRedactor([]);
  assert.equal(r.redact("fetch https://example.test/x now"), "fetch https://example.test/x now");
  assert.equal(r.redact('open "https://example.test/x/y" ok'), 'open "https://example.test/x/y" ok');
});

// file:// carries a local path: everything after file:// is masked. Only network schemes (http, https, ws, wss) stay.
test("file:// URLs are masked as local paths, Windows and POSIX alike", () => {
  const r = makeRedactor([]);
  const out = r.redact('file:///C:/Users/op/x.json and file:///home/op/x.json');
  assert.equal(out, "file://[PATH]", "unquoted: the span runs to the end of the line, the second URL included");
  assert.equal(/Users|home|op\//.test(out), false, "no local path segment survives");
  assert.equal(r.redact('open "file:///C:/Users/op/x.json" failed'), 'open "file://[PATH]" failed');
  assert.equal(r.redact("fetch https://example.test/x and wss://example.test/y"), "fetch https://example.test/x and wss://example.test/y", "network URLs stay");
});

// P-32: a double quote inside a double-quoted file URL does not end the span: only the last double quote on the line does.
test("a double-quoted file URL that holds a double quote is masked whole", () => {
  const r = makeRedactor([]);
  const inner = r.redact('open "file:///home/op/a"b/private.json" failed');
  assert.equal(inner, 'open "file://[PATH]', "not the line's last double quote: masked to the end of the line");
  assert.equal(r.redact('open "file:///home/op/a"b/private.json"\nnext'), 'open "file://[PATH]\nnext', "the next line stays");
});

// A literal "[PATH]" in the input is not our own mask: the file URL rule still masks the rest of its line.
test("a literal [PATH] after file:// does not keep the rest of the line", () => {
  const r = makeRedactor([]);
  assert.equal(r.redact("see file://[PATH]/home/op/private.json"), "see file://[PATH]");
  assert.equal(r.redact("see file://[PATH] private notes.txt\nnext"), "see file://[PATH]\nnext", "the next line stays");
});

// Round 8, item 3: a file URL with an apostrophe and a space, built by Node's own pathToFileURL, in each quoting context.
test("file URL with an apostrophe and a space is masked whole in double quotes, single quotes and unquoted", async () => {
  const { pathToFileURL } = await import("node:url");
  const url = pathToFileURL(resolve(join("workspace", "O'Connor", "Private Report.json"))).href;
  assert.match(url, /O'Connor/, "the URL carries the apostrophe");
  const r = makeRedactor([]);
  const dq = r.redact(`open "${url}" failed`);
  const sq = r.redact(`open '${url}' failed`);
  const bare = r.redact(`open ${url} failed`);
  assert.equal(dq, 'open "file://[PATH]" failed', "double-quoted: closed by the last double quote on the line; any later double quote masks to the line end");
  assert.equal(sq, "open 'file://[PATH]", "single-quoted: masked to the end of the line (over-masking is accepted)");
  assert.equal(bare, "open file://[PATH]", "unquoted: the span runs to the end of the line");
  for (const out of [dq, sq, bare]) assert.equal(/Connor|Private|Report/.test(out), false, "no path segment survives: " + out);
});

// Round 8, item 2 (wiring): docker mode keeps stop lines immediate and commit evidence buffered per poll.
test("run-call wiring: docker mode passes commit evidence as a separate buffered watcher", () => {
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  assert.match(src, /watcher: stopLineWatcher,\s*commitWatcher: dockerCommitWatcher,/);
  assert.match(src, /dockerCommitWatcher = args\.offline \? null : \{[\s\S]*?callLogWatcher\.matches\(line\) \|\| callUsageWatcher\.matches\(line\)/);
});

// S2-7 Sol r12 spec 4.3 and 4.2: the harness-side spend stop, the budget-line deadline and the exit-4 path are wired as the spec states.
test("run-call wiring (spend): endCallSpend records spend:<reason>, runs the shared shutdown and deletes the room (bounded 10 s)", () => {
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  const body = src.match(/const endCallSpend = \(reason\) => \{[\s\S]*?\n  \};/);
  assert.ok(body, "endCallSpend is defined");
  assert.match(body[0], /aborted = `spend:\$\{reason\}`/);
  assert.match(body[0], /shutdown\.run\(\)/);
  assert.match(body[0], /deleteSpendRoom\(\)/);
  assert.match(src, /function deleteSpendRoom\(\) \{[\s\S]*?deleteRoom\(\{ room: spendRoom,[\s\S]*?timeoutMs: 10000 \}\)/, "the shared helper deletes the room, bounded 10 s");
  // Opus r1 polish: the deadline and the hard close delete the room too.
  assert.match(src, /aborted = "deadline"; deleteSpendRoom\(\)/);
  assert.match(src, /log\.event\("hard_close"[\s\S]*?deleteSpendRoom\(\)/);
  assert.match(body[0], /if \(spendEnded\) return;/, "a second spend end is a no-op");
});

test("run-call wiring (spend): the budget line must arrive within AH_SPEND.budgetLineSeconds, else the call ends budget-unverified", () => {
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  assert.match(src, /Date\.now\(\) \+ AH_SPEND\.budgetLineSeconds \* 1000/);
  assert.match(src, /if \(!callUsageWatcher\.evidence\.budget && !aborted\) endCallSpend\("budget-unverified"\);/);
});

test("run-call wiring (spend): a provider stop writes the halt marker before any other side effect, and a failed write exits 4", () => {
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  const onStop = src.match(/const onStop = \(rule\) => \{[\s\S]*?aborted = `stop-rule:\$\{rule\}`;/);
  assert.ok(onStop, "onStop is defined");
  const marker = onStop[0].indexOf("writeHaltMarker(ledgerPath");
  const abort = onStop[0].indexOf("aborted = ");
  assert.ok(marker > 0 && abort > marker, "the marker is written before aborted is set");
  assert.match(src, /if \(!persisted\) haltMarkerFailed = true;/);
  assert.match(src, /if \(haltMarkerFailed\) ledgerFailure = \{ ledgerMessage: "provider stop NOT persisted to the halt marker; do not run again until the ledger is checked"/);
});

// Round 9, item 3: a single-quoted file URL is masked to the end of the line (over-masking). Its apostrophes do not matter.
test("single-quoted file URLs whose names carry ',' or '.' after an apostrophe leak no name segment", async () => {
  const { pathToFileURL } = await import("node:url");
  const r = makeRedactor([]);
  for (const name of ["Bob',Notes.txt", "Bob'.Notes.txt"]) {
    const url = pathToFileURL(resolve(join("workspace", name))).href;
    const out = r.redact(`open '${url}' failed`);
    assert.equal(/Bob|Notes/.test(out), false, `no name segment survives for ${name}: ${out}`);
  }
});

// Round 9, item 1 (wiring): both gates refuse on an observed stop, not only on a monitor failure.
test("run-call wiring: the reservation and dispatch gates both receive the stop predicate", () => {
  const src = readFileSync(join(HARNESS, "run-call.mjs"), "utf8");
  // Legacy dispatch and gateBeforeMint, plus the ui: wren connect (S2-8): three gates, each with the stop predicate.
  assert.equal((src.match(/stopped: stopObserved,/g) || []).length, 3);
  assert.match(src, /const stopObserved = \(\) => Boolean\(stopRule \|\| aborted\);/);
  // The Wren dispatchGuarded call also gets the durable halt check, and the Wren path binds the call key, not room_prefix.
  const wrenGate = src.slice(src.indexOf("const connectWren"), src.indexOf("if (wren) await connectWren()"));
  assert.match(wrenGate, /durableHalt: campaignId === AH_CAMPAIGN\.id && !fake \? \(\) => durableHaltReason\(ledgerPath\) : null,/);
  assert.match(wrenGate, /endCallSpend\("budget-unverified"\)/);
  assert.match(src, /onCapture: bindWrenRoom/);
  assert.match(src, /const bindWrenRoom = \(callKey\) => \{\n {4}spendRoom = callKey;\n {4}if \(callUsageWatcher\) callUsageWatcher\.bindRoom\(callKey\);\n {4}if \(callLogWatcher\) callLogWatcher\.bindRoom\(callKey\);/);
  assert.match(src, /const room = wren \? null : `\$\{scenario\.room_prefix\}/);
});

test("Opus r3 halts 2: --show-halts lists the marker and every sidecar with its reason, and an unparseable sidecar as unreadable", () => {
  const dir = tmp();
  const ledger = join(dir, "call-counter.json");
  writeFileSync(ledger, JSON.stringify({ campaign: AH_CAMPAIGN.id, cap: AH_CAMPAIGN.hardCalls, calls: 0, history: [], minutes_used: 0, est_cost_usd: 0 }, null, 2) + "\n");
  writeFileSync(`${ledger}.halt`, JSON.stringify({ reason: "provider-stop", rule: "quota" }) + "\n");
  writeFileSync(`${ledger}.halt.extra-1111`, JSON.stringify({ reason: "ceiling-breach" }) + "\n");
  writeFileSync(`${ledger}.halt.extra-2222`, "{not json");
  const out = runNode(["run-call.mjs", "--show-halts"], { ACC_VOICE_CALL_COUNTER: ledger });
  assert.equal(out.status, 0, out.stderr);
  assert.match(out.stdout, new RegExp(`halt file: ${ledger.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\.halt reason provider-stop rule quota`));
  assert.match(out.stdout, /halt file: .*\.halt\.extra-1111 reason ceiling-breach/);
  assert.match(out.stdout, /halt file: .*\.halt\.extra-2222 unreadable/);
  assert.match(out.stdout, /halt files present: 3/);
  assert.match(out.stdout, /current halt: none/);
});
