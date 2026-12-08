// Hermetic tests for the harness logic. No network, no browser, no LiveKit, no secrets.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { createHmac } from "node:crypto";
import { spawnSync } from "node:child_process";
import { parseDotenv, loadNamedKeys } from "../lib/env.mjs";
import { makeRedactor } from "../lib/redact.mjs";
import { parseAgentState, parseRpcResult } from "../lib/state.mjs";
import { reserveCall, CallCapReached, readCounter, resolveLedgerPath, LEDGER_ENV, CAMPAIGN_ID } from "../lib/counter.mjs";
import { debugRefusal } from "../lib/guard.mjs";
import { gateBeforeMint } from "../lib/gate.mjs";
import { purgeLeaks, buildRefusalReport } from "../lib/leaks.mjs";
import { decodeClaims, mintParticipantToken } from "../lib/mint.mjs";
import { loadScenario, ALLOWED_CLICKS } from "../lib/scenario.mjs";
import { describeWav } from "../lib/wavs.mjs";
import { snapshotProblem, snapshotFileProblem, baselineMismatch, resolveBaselineCounts, REQUIRED_COUNTS, LISTED_METRICS } from "../lib/baseline.mjs";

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
  assert.equal(reserveCall(path, "call2", 3), 2);
  assert.equal(reserveCall(path, "call3", 3), 3);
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
  for (const c of [c1, c2, c3]) assert.ok(c.max_seconds <= 180);
});

test("WAV description reads RIFF header and duration", () => {
  const d = describeWav(join(WAV_DIR, "step02_opening_hours.wav"));
  assert.equal(d.sampleRate, 16000);
  assert.equal(d.channels, 1);
  assert.equal(d.bits, 16);
  assert.ok(d.durationS > 1 && d.durationS < 10);
  assert.match(d.sha256, /^[0-9a-f]{64}$/);
});

test("the committed step 9 booking WAV is regenerated from the call 2 run params", () => {
  const m = JSON.parse(readFileSync(join(WAV_DIR, "manifest.json"), "utf8").replace(/^﻿/, ""));
  const s9 = m.wavs.find((w) => w.file === "step09_booking_request.wav");
  assert.equal(s9.placeholder, false);
  assert.equal(s9.date_source, "run-params:run-params-call2.json");
  assert.match(s9.text, /Wednesday, December 9, 2026/);
  // The manifest hash must match the file on disk, or a live run would refuse the WAV.
  assert.equal(s9.sha256, describeWav(join(WAV_DIR, "step09_booking_request.wav")).sha256);
  const params = JSON.parse(readFileSync(join(WAV_DIR, "run-params-call2.json"), "utf8"));
  assert.equal(params.weekday_date, "2026-12-09");
  assert.equal(m.wavs.find((w) => w.file === "step06_identity_email.wav").placeholder, false);
});
