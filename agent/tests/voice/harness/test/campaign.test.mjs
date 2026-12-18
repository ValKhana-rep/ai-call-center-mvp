// Hermetic tests: acc-ah-protocol ledger (34 dispatches = 32 protocol + 2 re-runs, sub-cap 8, 300 minutes, US$6.50 / US$7.50, worst-case refusal, FAILED-STOP, re-run rules),
// the archived acc-voice-phase1 ledger, per-scenario call caps, and the call-relative T+ clock. No network, no browser.
import { test, mock } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, appendFileSync, readFileSync, existsSync, unlinkSync, renameSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  reserveAhCall as reserveAhCallRaw, finalizeAhReservation, settleAhRun, summarizeAhLedger, ahWorstCase, assertAhLedgerShape,
  CampaignStopAndReport, CampaignHardStop, RoundSubCapReached, CallCapReached, CanaryRequired, ContextWindowUnconfirmed,
  reserveCallRecord, readCounter, haltPathFor, FAILED_STOP, DONE, IN_PROGRESS, HALTED, CampaignHalted,
  recordAhProviderStop, clearAhCampaignHalt, resolveHaltMarker, acceptCanary, reserveAhSharedCost, settleAhSharedCost,
  writeHaltMarker, admitAhProjection, UnreconciledEntry, durableHaltReason, sharedCostBound, recordAhProviderStopRetrying,
  haltClearSteps, assignLegacyHaltIds, ahLedgerHooks,
} from "../lib/counter.mjs";
import { parseCallUsageLine, measuredCallUsd, createCallUsageWatcher, partialCallUsd, summarizeUsageEvidence } from "../lib/usage.mjs";
import { AH_CAMPAIGN, AH_SPEND, LEGACY_CAMPAIGN_ID, roundUsd, reservedCallUsd, turnUsd, cutReserveUsd, breachAllowanceUsd } from "../lib/campaigns.mjs";
import { armHardClose, hardCloseBrowser, createBrowserShutdown, startTeardownNow, SHUTDOWN_GRACE } from "../lib/teardown.mjs";
import { gateBeforeMint, dispatchGuarded } from "../lib/gate.mjs";
import { EventEmitter } from "node:events";
import { STOP_RULE_NAMES, createLogTail, createCallLogWatcher, createStopWatcher, createMultiWatcher, waitForCallLog } from "../lib/stoprules.mjs";
import { createContainerLogReader } from "../lib/container-log.mjs";
import { makeRedactor } from "../lib/redact.mjs";
import { loadScenario, maxCallSecondsRange } from "../lib/scenario.mjs";
import { formatT, createCallClock, T_FORMAT } from "../lib/callclock.mjs";

test("per-scenario caps: AH scenarios take 6-10 minutes, legacy scenarios keep 1-180 seconds", () => {
  assert.deepEqual(maxCallSecondsRange({ campaign: AH_CAMPAIGN.id }), [360, 600]);
  assert.deepEqual(maxCallSecondsRange({}), [1, 180]);
  const wavDir = dir();
  writeFileSync(join(wavDir, "manifest.json"), JSON.stringify({ wavs: [] }));
  const write = (name, doc) => { const p = join(wavDir, name); writeFileSync(p, doc); return p; };
  const steps = "steps:\n  - id: s1\n    do: wait_agent\n    state: listening\n";
  const ok = loadScenario(write("ok.yaml", `id: AH-01\ncampaign: acc-ah-protocol\nmax_seconds: 360\n${steps}`), wavDir);
  assert.equal(ok.max_seconds, 360);
  assert.throws(() => loadScenario(write("short.yaml", `id: AH-02\ncampaign: acc-ah-protocol\nmax_seconds: 300\n${steps}`), wavDir), /360\.\.600/);
  assert.throws(() => loadScenario(write("long.yaml", `id: AH-03\ncampaign: acc-ah-protocol\nmax_seconds: 900\n${steps}`), wavDir), /360\.\.600/);
  assert.throws(() => loadScenario(write("legacy.yaml", `id: L1\nmax_seconds: 300\n${steps}`), wavDir), /1\.\.180/);
  assert.throws(() => loadScenario(write("unknown.yaml", `id: U1\ncampaign: other-campaign\nmax_seconds: 120\n${steps}`), wavDir), /not a known campaign/);
});

test("call-relative clock: T+mm:ss.mmm from one performance.now() anchor; site clock stays secondary", () => {
  assert.equal(formatT(0), "T+00:00.000");
  assert.equal(formatT(61234.5), "T+01:01.235");
  assert.equal(formatT(600000), "T+10:00.000");
  assert.match(formatT(3725001), T_FORMAT);
  assert.throws(() => formatT(-1), /non-negative/);
  let perf = 1000;
  let wall = 1_700_000_000_000;
  const clock = createCallClock({ perf: () => perf, wall: () => wall });
  assert.throws(() => clock.stamp(), /not anchored/);
  clock.anchor();
  assert.throws(() => clock.anchor(), /already anchored/);
  perf = 1000 + 2345.678;
  wall = 1_700_000_005_000;
  const s = clock.stamp();
  assert.equal(s.t_rel_ms, 2345.678);
  assert.equal(s.T, "T+00:02.346");
  assert.equal(s.epoch_ms, 1_700_000_005_000, "the site clock is kept as a secondary field");
});

test("call-relative clock: stamps are monotonic in the anchor offset and never negative", () => {
  let perf = 50;
  const clock = createCallClock({ perf: () => perf, wall: () => 0 });
  clock.anchor();
  const seen = [];
  for (const step of [10, 0, 500, 1200]) { perf += step; seen.push(clock.stamp().t_rel_ms); }
  assert.deepEqual(seen, [10, 10, 510, 1710]);
  assert.ok(seen.every((v, i) => i === 0 || v >= seen[i - 1]));
});

test("reads a ledger back for the cost report without writing it", () => {
  const path = ahLedger();
  const before = readFileSync(path, "utf8");
  summarizeAhLedger(path);
  assert.equal(readFileSync(path, "utf8"), before);
});


// Coverage finding: the deadline hard close does not depend on the graceful close, and the shutdown is confirmed only by a
// graceful close that resolves.
const fakeBrowserProcess = () => {
  const child = new EventEmitter();
  child.exitCode = null;
  child.signalCode = null;
  child.killed = [];
  child.kill = (signal) => {
    child.killed.push(signal);
    setImmediate(() => { child.signalCode = signal; child.emit("exit", null, signal); });
  };
  return child;
};
const waitFor = async (pred) => { while (!pred()) await new Promise((r) => setTimeout(r, 2)); };
// A BrowserServer as chromium.launchServer() returns it: close(), kill() and process(). kill() ends the child.
const fakeBrowserServer = (child, { close }) => ({
  close,
  kill: () => { child.kill("SIGKILL"); return new Promise((resolve) => child.once("exit", resolve)); },
  process: () => child,
});

test("hard close: a graceful close that hangs is force-terminated by the deadline timer, and the ledger halts", async () => {
  const child = fakeBrowserProcess();
  const server = fakeBrowserServer(child, { close: () => new Promise(() => {}) });
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 390 });
  let fired = false;
  const hard = armHardClose({ shutdown: createBrowserShutdown(server, { closeGraceMs: 20, killGraceMs: 500 }), delayMs: 5, onFire: () => { fired = true; } });
  await waitFor(() => hard.state.result !== null);
  const outcome = await hard.state.result;
  assert.equal(fired, true, "the deadline timer fired");
  assert.deepEqual(child.killed, ["SIGKILL"], "the browser process was force-terminated");
  assert.equal(outcome.closed, false, "a forced termination is never a confirmed shutdown");
  assert.equal(outcome.killed, true);
  // run-call.mjs: an unconfirmed shutdown makes the log coverage false, so the reservation is settled as not covered.
  const fin = settleAh(path, r.reservationId, { logComplete: false, minutes: 3 });
  assert.equal(fin.halt, HALTED, "the ledger halts");
  assert.ok(readCounter(path).campaign_halt);
});

test("hard close: a graceful close that rejects is force-terminated, and a clean graceful close is the only confirmed shutdown", async () => {
  const child = fakeBrowserProcess();
  const rejecting = fakeBrowserServer(child, { close: () => Promise.reject(new Error("close refused")) });
  const outcome = await hardCloseBrowser(rejecting, { closeGraceMs: 50, killGraceMs: 500 });
  assert.deepEqual(outcome, { closed: false, killed: true });
  assert.deepEqual(child.killed, ["SIGKILL"]);

  const cleanChild = fakeBrowserProcess();
  // A clean shutdown is a graceful close followed by the process exiting on its own (no kill).
  const clean = fakeBrowserServer(cleanChild, { close: () => { setImmediate(() => { cleanChild.exitCode = 0; cleanChild.emit("exit", 0, null); }); return Promise.resolve(); } });
  assert.deepEqual(await hardCloseBrowser(clean, { closeGraceMs: 50, killGraceMs: 500 }), { closed: true, killed: false });
  assert.deepEqual(cleanChild.killed, [], "a confirmed graceful close is not killed");
});

// Finding 3: a stop rule whose shutdown or log coverage is unproven charges the worst case and records campaign_halt.

// Round 4, item 1: one shutdown per browser. A stop that started close() and a deadline that calls again share one result.
test("shared shutdown: a stop that started close() and a deadline that calls again share one close, and a forced kill is unproven", async () => {
  const child = fakeBrowserProcess();
  let closes = 0;
  const server = fakeBrowserServer(child, { close: () => { closes++; return new Promise(() => {}); } });
  const shutdown = createBrowserShutdown(server, { closeGraceMs: 20, killGraceMs: 500 });
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 390 });
  const fromStop = shutdown.run();
  let fired = false;
  const hard = armHardClose({ shutdown, delayMs: 5, onFire: () => { fired = true; } });
  await waitFor(() => hard.state.result !== null);
  const fromDeadline = await hard.state.result;
  assert.equal(await fromStop, fromDeadline, "both callers await the same shutdown");
  assert.equal(fired, true, "the deadline timer fired");
  assert.equal(closes, 1, "server.close() is called once");
  assert.equal(fromDeadline.closed, false, "a forced kill is never a clean shutdown");
  assert.equal(fromDeadline.killed, true);
  assert.deepEqual(child.killed, ["SIGKILL"]);
  // run-call.mjs: the unproven shutdown takes the worst-case charge and campaign_halt, and keeps the stop reason.
  const fin = settleAh(path, r.reservationId, { stopRule: STOP_RULE_NAMES[0], logComplete: fromDeadline.closed, minutes: 1 });
  assert.equal(fin.halt, HALTED);
  const s = readCounter(path);
  assert.equal(s.history[0].stop_rule, STOP_RULE_NAMES[0]);
  assert.equal(s.history[0].minutes, s.history[0].worst_case_minutes);
  assert.equal(s.campaign_halt.kind, "HALTED");
});

test("shared shutdown: a graceful close followed by an exit on its own is the only clean shutdown, and close is called once", async () => {
  const child = fakeBrowserProcess();
  let closes = 0;
  const server = fakeBrowserServer(child, { close: () => { closes++; setImmediate(() => { child.exitCode = 0; child.emit("exit", 0, null); }); return Promise.resolve(); } });
  const shutdown = createBrowserShutdown(server, { closeGraceMs: 50, killGraceMs: 500 });
  const a = shutdown.run();
  const b = shutdown.run();
  assert.deepEqual(await a, { closed: true, killed: false });
  assert.equal(await b, await a);
  assert.equal(closes, 1);
  assert.deepEqual(child.killed, [], "no kill on a clean exit");
});

test("shared shutdown: a process that stays alive after a resolved close is force-killed and unproven", async () => {
  const child = fakeBrowserProcess(); // exits only when killed
  const server = fakeBrowserServer(child, { close: () => Promise.resolve() });
  const outcome = await createBrowserShutdown(server, { closeGraceMs: 50, killGraceMs: 500 }).run();
  assert.deepEqual(outcome, { closed: false, killed: true });
  assert.deepEqual(child.killed, ["SIGKILL"]);
});

// Round 4, item 2: a latched monitor failure stops the call before the reservation and before the Connect click.
test("monitor failure before reservation reserves nothing", async () => {
  const path = ahLedger();
  const monitor = { failure: () => new Error("docker logs exited with 1") };
  let reserved = 0;
  await assert.rejects(gateBeforeMint({ snapshot: async () => true, monitor, reserve: () => { reserved++; return reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 }); } }), /monitor lost/);
  assert.equal(reserved, 0);
  assert.equal(readCounter(path).history.length, 0, "the ledger holds no reservation");
});

test("monitor failure between reserve and dispatch never clicks Connect, and the reservation settles at worst case", async () => {
  const path = ahLedger();
  const monitor = { err: null, failure() { return this.err; } };
  let minted = 0;
  let clicked = 0;
  const r = await gateBeforeMint({
    snapshot: async () => true,
    monitor,
    reserve: () => {
      const reservation = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
      monitor.err = new Error("docker logs exited with 1"); // the monitor fails after the reservation
      return reservation;
    },
  });
  await assert.rejects(dispatchGuarded({
    monitor,
    mint: async () => { minted++; return "test-token"; },
    fillToken: async () => {},
    click: async () => { clicked++; },
  }), /monitor lost/);
  assert.equal(minted, 0, "no token is minted");
  assert.equal(clicked, 0, "Connect is never clicked");
  // run-call.mjs: the pre-work failure is settled with the reservation held at worst case.
  settleAh(path, r.reservationId, { logComplete: false, minutes: 0, failure: { reason: "infra", scenarioWorkStarted: false } });
  const e = readCounter(path).history[0];
  assert.equal(e.status, "FAILED-STOP");
  assert.equal(e.held_for_review, true);
  assert.equal(e.minutes, e.worst_case_minutes, "the worst case is charged");
});

// Round 4, item 3: an overrun keeps the provider stop in the same locked write.
for (const logComplete of [true, false]) {
  test("AH overrun with a provider stop keeps the stop rule and the overrun in one ledger write (logComplete " + logComplete + ")", () => {
    const path = ahLedger();
    const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
    settleAh(path, r.reservationId, { stopRule: STOP_RULE_NAMES[0], logComplete, minutes: 9 });
    const s = readCounter(path);
    const e = s.history[0];
    assert.equal(e.status, "HALTED", "the overrun halts the entry");
    assert.equal(e.stop_rule, STOP_RULE_NAMES[0], "the provider stop is kept on the same entry");
    assert.match(e.halt_reason, /exceeds the reserved/);
    assert.equal(s.campaign_halt.kind, "HALTED");
    assert.equal(s.campaign_halt.call, e.call);
  });
}

// Round 5: the graceful close gets 10 s. A slow but clean close (about 7 s, then the process exits by itself) is clean.
test("shutdown grace: the graceful close is 10 s and the forced kill is 5 s", () => {
  assert.equal(SHUTDOWN_GRACE.closeGraceMs, 10000);
  assert.equal(SHUTDOWN_GRACE.killGraceMs, 5000);
});

test("shutdown grace: a graceful close resolving at about 7 s with a self-exit is clean, not forced", async () => {
  mock.timers.enable({ apis: ["setTimeout"] });
  try {
    const child = fakeBrowserProcess();
    let closes = 0;
    const server = fakeBrowserServer(child, {
      close: () => { closes++; return new Promise((resolve) => setTimeout(() => { child.exitCode = 0; child.emit("exit", 0, null); resolve(); }, 7000)); },
    });
    const pending = createBrowserShutdown(server, SHUTDOWN_GRACE).run();
    mock.timers.tick(7000);
    assert.deepEqual(await pending, { closed: true, killed: false }, "a slow clean close is not misread as a forced kill");
    assert.equal(closes, 1);
    assert.deepEqual(child.killed, [], "no kill was sent");
  } finally {
    mock.timers.reset();
  }
});

// Round 5, item 1: clean requires affirmative exit evidence (code 0, no signal). Playwright's close() can SIGKILL Chromium
// internally and still resolve, so a resolved close alone is never proof.
test("shutdown evidence: a close that resolves while the process exits by SIGKILL is unproven", async () => {
  const child = fakeBrowserProcess();
  const server = fakeBrowserServer(child, {
    close: () => { setImmediate(() => { child.signalCode = "SIGKILL"; child.emit("exit", null, "SIGKILL"); }); return Promise.resolve(); },
  });
  const outcome = await createBrowserShutdown(server, { closeGraceMs: 200, killGraceMs: 200 }).run();
  assert.equal(outcome.closed, false, "a SIGKILL exit is never a clean shutdown");
  assert.equal(outcome.killed, true, "the signal is recorded as a kill");
});

// Round 5, item 2: a monitor failure during the awaited URL fill stops the call before the token fill and the Connect click.
test("monitor fails during the URL-fill await: the token is never filled and Connect is never clicked", async () => {
  const monitor = { err: null, failure() { return this.err; } };
  const calls = [];
  await assert.rejects(dispatchGuarded({
    monitor,
    mint: async () => { calls.push("mint"); return "test-token"; },
    fillUrl: async () => { calls.push("fillUrl"); monitor.err = new Error("docker logs exited with 1"); },
    fillToken: async () => { calls.push("fillToken"); },
    click: async () => { calls.push("click"); },
  }), /monitor lost/);
  assert.deepEqual(calls, ["mint", "fillUrl"], "no token fill and no Connect click after the loss");
});

// Round 5, item 2: a monitor loss starts the shared shutdown directly, without waiting for audio capture.
test("monitor loss starts the shared shutdown at once, even while audio capture never finishes", async () => {
  const { startTeardownNow } = await import("../lib/teardown.mjs");
  let shutdownStarts = 0;
  const shutdown = { run: () => { shutdownStarts++; return Promise.resolve({ closed: false, killed: false }); } };
  const audioNeverEnds = () => new Promise(() => {});
  startTeardownNow(shutdown, audioNeverEnds);
  assert.equal(shutdownStarts, 1, "the shutdown starts without awaiting the audio capture");
});

// Round 5, item 3: every unproven outcome writes campaign_halt in the same locked update, with or without a stop rule.

// Round 6, item 1: file-backed monitor mode. Sol's scenario: the watched file is replaced during the URL-fill await. The tail
// detects the replacement, so the token fill and the Connect click must not run, and the teardown starts at once.
test("file monitor: replacing the watched file during the URL-fill await stops the token fill and Connect, and tears down at once", async () => {
  const dir = mkdtempSync(join(tmpdir(), "acc-tail-"));
  const logPath = join(dir, "worker.log");
  writeFileSync(logPath, "line one already in the log\n");
  const watcher = { feed: () => null, flush: () => null, stopped: null };
  let teardowns = 0;
  const shutdown = { run: () => { teardowns++; return Promise.resolve({ closed: true, killed: false }); } };
  const tail = createLogTail(logPath, watcher, {
    intervalMs: 1e9,
    onError: () => startTeardownNow(shutdown, () => new Promise(() => {})), // as run-call.mjs endCallMonitorLost does
  });
  const calls = [];
  await assert.rejects(dispatchGuarded({
    monitor: tail,
    mint: async () => { calls.push("mint"); return "test-token"; },
    fillUrl: async () => {
      calls.push("fillUrl");
      unlinkSync(logPath); // Sol's scenario: the watched file is replaced
      writeFileSync(logPath, "y".repeat(100) + "\n");
      tail.poll(); // the tail's next read detects the replacement
    },
    fillToken: async () => { calls.push("fillToken"); },
    click: async () => { calls.push("click"); },
  }), /monitor lost/);
  assert.deepEqual(calls, ["mint", "fillUrl"], "no token fill and no Connect click after the replacement");
  assert.equal(teardowns, 1, "the teardown starts at once");
});

// Round 7, item 1: no manual poll. The file is replaced during the URL fill; the gate itself must catch it before Connect.
test("file monitor: a replacement during fillUrl stops Connect with NO manual poll (the gate checks the file itself)", async () => {
  const dir = mkdtempSync(join(tmpdir(), "acc-tail-r7-"));
  const logPath = join(dir, "worker.log");
  writeFileSync(logPath, "line one already in the log\n");
  let teardowns = 0;
  const shutdown = { run: () => { teardowns++; return Promise.resolve({ closed: true, killed: false }); } };
  const tail = createLogTail(logPath, { feed: () => null, flush: () => null, stopped: null }, {
    intervalMs: 1e9, // production timer disabled: nothing polls during the test
    onError: () => startTeardownNow(shutdown, () => new Promise(() => {})),
  });
  const calls = [];
  await assert.rejects(dispatchGuarded({
    monitor: tail,
    mint: async () => { calls.push("mint"); return "test-token"; },
    fillUrl: async () => {
      calls.push("fillUrl");
      unlinkSync(logPath);
      writeFileSync(logPath, "y".repeat(100) + "\n"); // replaced; nothing reads it
    },
    fillToken: async () => { calls.push("fillToken"); },
    click: async () => { calls.push("click"); },
  }), /monitor lost/);
  assert.deepEqual(calls, ["mint", "fillUrl"], "Connect never runs after a replacement during the URL fill");
  assert.equal(teardowns, 1, "the teardown starts at once");
});

// Round 7, item 2: a latched failure is never cleared. The file is renamed away, the tail's own timer latches, the file comes
// back, and the drain must still report incomplete coverage: the settlement is never DONE.
test("drain after a latched failure is never complete, even when the file is readable again; the settlement is not DONE", async () => {
  const dir = mkdtempSync(join(tmpdir(), "acc-tail-r7b-"));
  const logPath = join(dir, "worker.log");
  writeFileSync(logPath, "first line\n");
  const tail = createLogTail(logPath, { feed: () => null, flush: () => null, stopped: null }, { intervalMs: 20, onError: () => {} });
  renameSync(logPath, logPath + ".away");
  await new Promise((r) => setTimeout(r, 150)); // the tail's own timer reads the missing file and latches
  assert.ok(tail.failure(), "the read failure is latched");
  renameSync(logPath + ".away", logPath); // readable again, same identity and content
  const drained = tail.drain();
  assert.equal(drained.complete, false, "a latched failure keeps coverage not established");
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAh(path, r.reservationId, { logComplete: drained.complete, minutes: 1 });
  assert.notEqual(readCounter(path).history[0].status, "DONE", "the settlement is never DONE");
});

// Round 7, item 3: the call-log wait checks the latch BEFORE it accepts a commit. The replacement file carries a committed line.
test("call-log wait: a committed line from a replacement file is not accepted", async () => {
  const dir = mkdtempSync(join(tmpdir(), "acc-tail-r7c-"));
  const logPath = join(dir, "worker.log");
  writeFileSync(logPath, "old startup line, nothing to see here\n");
  const callLog = boundCallLog();
  const tail = createLogTail(logPath, callLog, { intervalMs: 1e9, onError: () => {} });
  unlinkSync(logPath);
  writeFileSync(logPath, JSON.stringify({ ai_method: "calls.log_call", status: "committed" }) + " " + "z".repeat(60) + "\n");
  const accepted = await waitForCallLog(tail, callLog, { timeoutMs: 200, pollMs: 5 });
  assert.equal(accepted, false, "a commit seen in the same poll that latched the loss is rejected");
  assert.ok(tail.failure(), "the loss is latched");
});

// Round 7, item 4: any absolute POSIX path span, and URL spans excluded from path and registered-prefix matching.
test("POSIX span: an unregistered absolute path under any root is masked to the closing quote", () => {
  assert.equal(makeRedactor([]).redact('open "/workspace/run/Private Report.json" failed'), 'open "[PATH]" failed');
});

test("URL spans are never masked: a registered prefix inside a URL stays", () => {
  const r = makeRedactor([], { hidePaths: ["/tmp/run"] });
  assert.equal(r.redact("https://example.test/tmp/run"), "https://example.test/tmp/run");
  assert.equal(makeRedactor([]).redact("https://tmp/run"), "https://tmp/run");
});

// Sol r11 finding 3: an absolute path that started in a token takes precedence over a URL later in the same token.
test("path token with an embedded URL: the whole token is masked, the URL suffix is not exposed (Sol r11 finding 3)", () => {
  const r = makeRedactor([]);
  assert.equal(r.redact("error opening /tmp/foo-http://private-name.example/contact.wav"), "error opening [PATH]");
  assert.equal(r.redact("error opening /tmp/foo-https://private-name.example/contact.wav next"), "error opening [PATH]");
});

test("standalone network URLs keep their handling after a path token fix (Sol r11 finding 3)", () => {
  const r = makeRedactor([]);
  // Unchanged handling: an unquoted path runs to the URL placeholder, so the standalone URL survives.
  // Finding 5 (r12): the first unquoted path masks to the end of the line, URLs included.
  assert.equal(r.redact("error opening /tmp/foo and https://ok.example.invalid/x"), "error opening [PATH]");
  assert.equal(r.redact("error opening /tmp/Project foo-http://synthetic.example/contact.wav"), "error opening [PATH]");
  assert.equal(r.redact("error opening /tmp/Project foo https://synthetic.example/x"), "error opening [PATH]");
  assert.equal(r.redact("fetch https://example.test/x then /tmp/a b"), "fetch https://example.test/x then [PATH]");
  assert.equal(r.redact("see https://api.example.invalid/v1 ok"), "see https://api.example.invalid/v1 ok");
  assert.equal(r.redact("fetch http://a.example.invalid/b?c=/tmp/x"), "fetch http://a.example.invalid/b?c=/tmp/x");
});

// Round 8: a fake docker child. Its stdout/stderr and exit are driven by the test's own spawn behaviour, as a real child would.
const fakeDockerChild = () => {
  const c = new EventEmitter();
  c.stdout = new EventEmitter();
  c.stderr = new EventEmitter();
  c.pid = 4321;
  c.kill = () => {};
  return c;
};
// The dispatched room the commit record names (S2-7 Sol r12 finding 3): the call-log watcher accepts only this room.
const TEST_ROOM = "acc-test-room";
const COMMIT_LINE = JSON.stringify({ ai_method: "calls.log_call", status: "committed", room: TEST_ROOM });
const boundCallLog = (onCommitted) => { const w = createCallLogWatcher(onCommitted); w.bindRoom(TEST_ROOM); return w; };

// Round 8, item 1: the initial read succeeds, the source becomes unavailable during the token fill, and Connect must not run.
// The gate's own check() must read the source (no hook, no manual poll).
test("docker monitor: the source becoming unavailable during the token fill stops Connect at the gate's own check", async () => {
  let available = true;
  const spawnFn = () => {
    const child = fakeDockerChild();
    setImmediate(() => child.emit("close", available ? 0 : 1, null));
    return child;
  };
  const reader = createContainerLogReader({
    container: "acc-worker", startIso: "2026-12-18T10:00:00.000Z", watcher: createStopWatcher(() => {}),
    intervalMs: 1e9, spawnFn, onError: () => {},
  });
  assert.equal(await reader.initialRead({ timeoutMs: 1000 }), true, "the initial read succeeds");
  const calls = [];
  await assert.rejects(dispatchGuarded({
    monitor: reader,
    mint: async () => { calls.push("mint"); return "test-token"; },
    fillUrl: async () => { calls.push("fillUrl"); },
    fillToken: async () => { calls.push("fillToken"); available = false; },
    click: async () => { calls.push("click"); },
  }), /monitor lost/);
  assert.equal(calls.includes("click"), false, "Connect does not run once the source is unavailable");
  assert.ok(reader.failure(), "the failed read is latched");
});

// Round 8, item 2: a committed call-log line that arrives on stdout counts only once the poll's child exits with code 0.
// Reproduced first with the old wiring (commit lines fed to the call-log watcher as they stream): the commit was accepted.
test("docker monitor: a committed call-log line on stdout is not accepted before the child exits 0", async () => {
  const callLog = boundCallLog();
  const spawnFn = () => {
    const child = fakeDockerChild();
    // The commit streams first; the child exits 1 later (not in the same tick), so the commit is visible before any loss.
    setImmediate(() => child.stdout.emit("data", Buffer.from(COMMIT_LINE + "\n")));
    setTimeout(() => child.emit("close", 1, null), 40);
    return child;
  };
  const reader = createContainerLogReader({
    container: "acc-worker", startIso: "2026-12-18T10:00:00.000Z",
    watcher: createStopWatcher(() => {}), commitWatcher: callLog, // production wiring: commit evidence is buffered per poll
    intervalMs: 5, spawnFn, onError: () => {},
  });
  const accepted = await waitForCallLog(reader, callLog, { timeoutMs: 300, pollMs: 5 });
  assert.equal(accepted, false, "the commit is not accepted: the child exited 1");
  assert.ok(reader.failure(), "the monitor is latched");
});

// Round 8, item 2 (the production wiring): stop-rule lines act at once; commit evidence waits for the child's exit 0.
test("docker monitor: stop lines act at once, and a commit is buffered until the child exits 0 (production wiring)", async () => {
  const callLog = boundCallLog();
  const immediate = [];
  const stopSink = { record: (t) => { immediate.push(String(t)); return null; }, stopped: null };
  let exitCode = 0;
  const spawnFn = () => {
    const child = fakeDockerChild();
    setImmediate(() => {
      child.stdout.emit("data", Buffer.from(COMMIT_LINE + "\n"));
      assert.equal(callLog.committed, false, "the commit is buffered while the child runs");
      assert.ok(immediate.join("").includes(COMMIT_LINE), "the stop watcher sees the line at once");
      child.emit("close", exitCode, null);
    });
    return child;
  };
  const reader = createContainerLogReader({
    container: "acc-worker", startIso: "2026-12-18T10:00:00.000Z",
    watcher: stopSink, commitWatcher: callLog, intervalMs: 1e9, spawnFn, onError: () => {},
  });
  assert.equal(await reader.initialRead({ timeoutMs: 1000 }), true);
  assert.equal(callLog.committed, true, "after the exit 0 the buffered commit is delivered");
  exitCode = 0;
});

// Round 9, item 1: a stop rule found by the FINAL check (a clean exit 0) must refuse Connect. Only the 4th docker read (the
// check immediately before Connect) carries the quota record.
test("dispatch gate: a stop rule found by the final check stops Connect, and Connect is never invoked", async () => {
  let stopSeen = false;
  const stopWatch = createStopWatcher(() => { stopSeen = true; });
  let spawns = 0;
  const spawnFn = () => {
    const child = fakeDockerChild();
    const n = ++spawns;
    setImmediate(() => {
      if (n === 4) child.stdout.emit("data", Buffer.from("google.genai ClientError: RESOURCE_EXHAUSTED\n"));
      child.emit("close", 0, null);
    });
    return child;
  };
  const reader = createContainerLogReader({
    container: "acc-worker", startIso: "2026-12-18T10:00:00.000Z", watcher: stopWatch,
    intervalMs: 1e9, spawnFn, onError: () => {},
  });
  const calls = [];
  await assert.rejects(dispatchGuarded({
    monitor: reader,
    stopped: () => stopSeen,
    mint: async () => { calls.push("mint"); return "test-token"; },
    fillUrl: async () => { calls.push("fillUrl"); },
    fillToken: async () => { calls.push("fillToken"); },
    click: async () => { calls.push("click"); },
  }), /stop rule/);
  assert.equal(calls.includes("click"), false, "Connect is never invoked after a stop rule");
  assert.equal(spawns, 4, "the stop was found by the final check, before Connect");
});

// Round 9, item 2: stdout and stderr keep separate line buffers. A quota record split across two stderr chunks, with a stdout
// line between them, is still matched; the completed poll is not complete coverage when a stop occurred.
test("docker monitor: a quota record split across two stderr chunks, with stdout between, is detected; finalRead is not complete", async () => {
  const stopWatch = createStopWatcher(() => {});
  let spawns = 0;
  const spawnFn = () => {
    const child = fakeDockerChild();
    const n = ++spawns;
    setImmediate(() => {
      if (n === 1) {
        child.stderr.emit("data", Buffer.from("google.genai ClientError: RESOURCE_"));
        child.stdout.emit("data", Buffer.from("an unrelated stdout line\n"));
        child.stderr.emit("data", Buffer.from("EXHAUSTED\n"));
      }
      child.emit("close", 0, null);
    });
    return child;
  };
  const reader = createContainerLogReader({
    container: "acc-worker", startIso: "2026-12-18T10:00:00.000Z", watcher: stopWatch,
    intervalMs: 1e9, spawnFn, onError: () => {},
  });
  assert.equal(await reader.initialRead({ timeoutMs: 1000 }), true);
  assert.ok(stopWatch.stopped, "the split quota record is detected");
  const fin = await reader.finalRead({ timeoutMs: 1000 });
  assert.equal(fin.complete, false, "a run in which a stop occurred is never complete");
});

// ---- Round 10: the record model. A record is one line of one stream; a stream's unterminated tail is its own final record.
// Records never merge across streams or polls, each matcher sees one whole record at a time, and a read resolves only after
// every record it returned (tails included) has been matched.

// A scripted docker: spawn n runs script[n - 1](child) on the next tick, then closes with the code it returns (default 0).
const scriptedDocker = (script) => {
  let spawns = 0;
  const children = [];
  const spawnFn = () => {
    const child = fakeDockerChild();
    children.push(child);
    const step = script[spawns++] || (() => 0);
    setImmediate(() => {
      const code = step(child);
      if (code !== "hang") child.emit("close", code ?? 0, null);
    });
    return child;
  };
  return { spawnFn, children, count: () => spawns };
};
const QUOTA = "google.genai ClientError: RESOURCE_EXHAUSTED";

for (const stream of ["stdout", "stderr"]) {
  test(`dispatch gate: an UNTERMINATED stop record on ${stream} in the final check stops Connect`, async () => {
    let stopSeen = false;
    const docker = scriptedDocker([null, null, null, (c) => { c[stream].emit("data", Buffer.from("ok line\n" + QUOTA)); return 0; }]);
    const reader = createContainerLogReader({
      container: "acc-worker", startIso: "2026-12-18T10:00:00.000Z", watcher: createStopWatcher(() => { stopSeen = true; }),
      intervalMs: 1e9, spawnFn: docker.spawnFn, onError: () => {},
    });
    const calls = [];
    await assert.rejects(dispatchGuarded({
      monitor: reader,
      stopped: () => stopSeen,
      mint: async () => { calls.push("mint"); return "test-token"; },
      fillUrl: async () => { calls.push("fillUrl"); },
      fillToken: async () => { calls.push("fillToken"); },
      click: async () => { calls.push("click"); },
    }), /stop rule/);
    assert.deepEqual(calls, ["mint", "fillUrl", "fillToken"], "Connect is never invoked");
    assert.equal(docker.count(), 4, "the stop was the final check's unterminated tail");
  });
}

test("record model: commit fields split across stdout and stderr tails, then an unrelated line next poll, never commit", async () => {
  const callLog = boundCallLog();
  const docker = scriptedDocker([
    (c) => { c.stdout.emit("data", Buffer.from('{"ai_method": "calls.log_call", ')); c.stderr.emit("data", Buffer.from('"status": "committed"}')); return 0; },
    (c) => { c.stdout.emit("data", Buffer.from("an unrelated line\n")); return 0; },
  ]);
  const reader = createContainerLogReader({
    container: "acc-worker", startIso: "2026-12-18T10:00:00.000Z", watcher: createStopWatcher(() => {}),
    commitWatcher: callLog, intervalMs: 1e9, spawnFn: docker.spawnFn, onError: () => {},
  });
  assert.equal(await reader.tick(), true);
  assert.equal(await reader.tick(), true);
  assert.equal(callLog.committed, false, "fields from two streams are two records, and nothing carries into the next poll");
});

test("record model: commit fields split across two polls of one stream never commit", async () => {
  const callLog = boundCallLog();
  const docker = scriptedDocker([
    (c) => { c.stdout.emit("data", Buffer.from('{"ai_method": "calls.log_call",')); return 0; },
    (c) => { c.stdout.emit("data", Buffer.from(' "status": "committed"}\n')); return 0; },
  ]);
  const reader = createContainerLogReader({
    container: "acc-worker", startIso: "2026-12-18T10:00:00.000Z", watcher: createStopWatcher(() => {}),
    commitWatcher: callLog, intervalMs: 1e9, spawnFn: docker.spawnFn, onError: () => {},
  });
  assert.equal(await reader.tick(), true);
  assert.equal(await reader.tick(), true);
  assert.equal(callLog.committed, false, "a poll's tail is its own record; the next poll starts empty");
});

test("record model: a commit record as the unterminated tail of a poll that exits 0 is accepted; exit 1 is not", async () => {
  for (const [code, expected] of [[0, true], [1, false]]) {
    const callLog = boundCallLog();
    const docker = scriptedDocker([(c) => { c.stderr.emit("data", Buffer.from("noise\r\n" + COMMIT_LINE)); return code; }]);
    const reader = createContainerLogReader({
      container: "acc-worker", startIso: "2026-12-18T10:00:00.000Z", watcher: createStopWatcher(() => {}),
      commitWatcher: callLog, intervalMs: 1e9, spawnFn: docker.spawnFn, onError: () => {},
    });
    await reader.tick();
    assert.equal(callLog.committed, expected, `exit ${code}`);
  }
});

test("record model: a child killed mid-record (poll timed out) still has its tail matched for a stop (fail closed)", async () => {
  let stopSeen = null;
  const errors = [];
  const docker = scriptedDocker([(c) => { c.stderr.emit("data", Buffer.from(QUOTA)); return "hang"; }]);
  const reader = createContainerLogReader({
    container: "acc-worker", startIso: "2026-12-18T10:00:00.000Z", watcher: createStopWatcher((r) => { stopSeen = r; }),
    intervalMs: 1e9, pollTimeoutMs: 15, spawnFn: docker.spawnFn, onError: (e) => errors.push(e),
  });
  assert.equal(await reader.tick(), false, "the poll times out");
  assert.equal(errors.length, 1, "the timeout latches the monitor");
  assert.equal(stopSeen, null, "an unterminated record is not matched while its stream is open");
  docker.children[0].emit("close", null, "SIGTERM"); // the killed child exits: its tail is its final record
  assert.equal(stopSeen, "resource_exhausted", "the tail of a killed child is still matched for a stop");
});

test("record model: a multi-byte character split across chunks, an incomplete tail sequence, CRLF and empty polls", async () => {
  const seen = [];
  const sink = { record: (l) => { seen.push(l); return null; }, stopped: null };
  const bytes = Buffer.from("caf\u00e9 \u20ac\r\n", "utf8");
  const docker = scriptedDocker([
    (c) => { for (const b of bytes) c.stdout.emit("data", Buffer.from([b])); c.stdout.emit("data", Buffer.from([0xe2, 0x82])); return 0; },
    () => 0, // an empty poll: no records
    (c) => { c.stderr.emit("data", Buffer.from("only stderr")); return 0; },
  ]);
  const reader = createContainerLogReader({
    container: "acc-worker", startIso: "2026-12-18T10:00:00.000Z", watcher: sink, intervalMs: 1e9, spawnFn: docker.spawnFn, onError: () => {},
  });
  assert.equal(await reader.tick(), true);
  assert.equal(await reader.tick(), true);
  assert.equal(await reader.tick(), true);
  assert.deepEqual(seen, ["caf\u00e9 \u20ac", "\ufffd", "only stderr"]);
});

test("file tail: the gate's check() reads the file now, so a stop line written since the last timer poll stops Connect", async () => {
  const d = mkdtempSync(join(tmpdir(), "acc-tail-r10-"));
  const logPath = join(d, "worker.log");
  writeFileSync(logPath, "startup\n");
  let stopSeen = false;
  const tail = createLogTail(logPath, createStopWatcher(() => { stopSeen = true; }), { intervalMs: 1e9, onError: () => {} });
  const calls = [];
  await assert.rejects(dispatchGuarded({
    monitor: tail,
    stopped: () => stopSeen,
    mint: async () => { calls.push("mint"); return "test-token"; },
    fillUrl: async () => { calls.push("fillUrl"); },
    fillToken: async () => { calls.push("fillToken"); appendFileSync(logPath, QUOTA + "\n"); },
    click: async () => { calls.push("click"); },
  }), /stop rule/);
  assert.equal(calls.includes("click"), false, "Connect is never invoked");
  tail.drain();
});

// Round 10, item 3: single-quoted absolute paths are masked to the end of the line; an apostrophe inside cannot end them.
test("redaction: single-quoted POSIX, Windows and UNC paths holding an apostrophe leak no name segment", () => {
  const r = makeRedactor([]);
  assert.equal(r.redact("open '/home/synthetic/O'Connor Private.txt' failed"), "open '[PATH]");
  assert.equal(r.redact("open 'C:\\Users\\synthetic\\O'Connor Private.txt' failed"), "open '[PATH]");
  assert.equal(r.redact("open '\\\\fileserver\\share\\O'Connor Private.txt' failed"), "open '[PATH]");
  assert.equal(r.redact("open 'D:/synthetic/Bob',Notes.txt' failed"), "open '[PATH]");
  assert.equal(r.redact("it's at /home/synthetic/O'Connor then https://example.test/x"), "it's at [PATH]", "after a single quote nothing survives, URLs included");
});

test("redaction: a double-quoted path ends at the closing quote only when it is the line's last double quote", () => {
  const r = makeRedactor([]);
  assert.equal(r.redact('open "/home/synthetic/Private Report.json" failed'), 'open "[PATH]" failed');
  assert.equal(r.redact('open "/home/synthetic/a"b Private.txt" failed'), 'open "[PATH]', "a double quote inside the span: to the end of the line");
  assert.equal(r.redact('copy "C:\\synthetic\\x" to "D:\\synthetic\\y" now'), 'copy "[PATH]');
  assert.equal(r.redact('say "hi" at "C:\\synthetic\\a b.txt" done'), 'say "hi" at "[PATH]" done');
});

test("redaction: UNC paths and URL-shaped path segments are masked; network URLs in free text stay", () => {
  const r = makeRedactor([]);
  assert.equal(r.redact("\\\\fileserver\\share\\Private.txt"), "[PATH]");
  assert.equal(r.redact("copy \\\\fileserver\\share\\Private.txt now"), "copy [PATH]");
  assert.equal(r.redact("see /home/synthetic/http://Private/x more"), "see [PATH]", "a scheme glued to a path is part of the path");
  assert.equal(r.redact("fetch https://example.test/a/b?x=1 now"), "fetch https://example.test/a/b?x=1 now");
});


// The model context window is passed as a test seam (AH_SPEND.modelContextTokens is null until it is cited).
const CTX = 131072;
const reserveAhCall = (path, opts) => reserveAhCallRaw(path, { contextTokens: CTX, ...opts });
const settleAh = (path, id, opts) => settleAhRun(path, id, opts);
const finalizeAh = (path, id, opts) => finalizeAhReservation(path, id, opts);
const dir = () => mkdtempSync(join(tmpdir(), "ah-ledger-"));
const ahLedger = (extra = {}) => {
  const path = join(dir(), "call-counter.json");
  const state = { campaign: AH_CAMPAIGN.id, cap: AH_CAMPAIGN.hardCalls, calls: 0, history: [], minutes_used: 0, est_cost_usd: 0, ...extra };
  writeFileSync(path, JSON.stringify(state, null, 2) + "\n");
  return path;
};

// ---- Spend cap (S2-7 Sol r12, spec section 4.1). The model's context window is passed as a test seam (contextTokens): the
// production default is AH_SPEND.modelContextTokens, which is null until the window is cited, so no real reservation is admitted.

// Usage telemetry for the measured cost (lib/usage.mjs). The worker names the dispatched room in every record.
const USAGE = "2026-12-18 05:00:00,000 - INFO receptionist.usage - call usage: room=acc-ah-r1 provider=gemini-live model=gemini-3.8-live duration_s=60.00 replies=2 llm_in=1000000 llm_in_audio=900000 llm_in_text=100000 llm_out=0 errors=none cost_usd=unavailable";

test("usage line: parses the whole-call totals, the room and the modality split; other lines are not usage", () => {
  assert.deepEqual(parseCallUsageLine(USAGE), {
    room: "acc-ah-r1", jsonRoom: null, llmIn: 1000000, llmOut: 0, durationS: 60, llmInAudio: 900000, llmInText: 100000,
    llmOutAudio: null, llmOutText: null, llmOutReasoning: null, guardCumUsd: null, guardEvents: null, generations: null, unmeteredGenerations: null, unarmedUsage: null, maxPrompt: null,
  });
  assert.equal(parseCallUsageLine("2026-12-18 INFO receptionist.worker - call usage is not this line"), null);
  assert.equal(parseCallUsageLine(USAGE.replace("llm_out=0", "llm_out=abc")), null, "a malformed field is not a usage line");
});

// Rates (PRICING-2026-12-18.md lines 11-12): input US$0.75 text / US$3.00 audio, output US$4.50 text / US$12.00 audio per 1M.
const tokenLine = (fields) => ({ llmIn: 0, llmOut: 0, durationS: 0, unmeteredGenerations: 0, unarmedUsage: 0, llmInAudio: null, llmInText: null, llmOutAudio: null, llmOutText: null, llmOutReasoning: null, ...fields });
// Evidence as the watcher reports it, for measuredCallUsd: a budget line is present and no turn was malformed.
const ev = (fields, extra = {}) => ({ budget: { guard: "on" }, final: tokenLine(fields), harnessCum: 0, workerCum: 0, malformedCount: 0, ambiguous: false, ...extra });

test("measured cost, text-only usage: text tokens at the text rates", () => {
  assert.equal(measuredCallUsd(ev({ llmIn: 1e6, llmInAudio: 0, llmInText: 1e6, llmOut: 1e6, llmOutAudio: 0, llmOutText: 1e6 })), 5.25);
});

test("measured cost, audio-only usage: audio tokens at the audio rates", () => {
  assert.equal(measuredCallUsd(ev({ llmIn: 1e6, llmInAudio: 1e6, llmInText: 0, llmOut: 1e6, llmOutAudio: 1e6, llmOutText: 0 })), 15);
});

test("measured cost, mixed usage: each modality at its own rate, the unaccounted remainder at the audio rate", () => {
  assert.equal(measuredCallUsd(ev({ llmIn: 1e6, llmInAudio: 5e5, llmInText: 5e5, llmOut: 1.2e6, llmOutAudio: 0, llmOutText: 1e6 })), 8.775);
});

test("measured cost, unsplit usage: every input and output token at the audio rates (conservative)", () => {
  assert.equal(measuredCallUsd(ev({ llmIn: 1e6, llmOut: 1e6 })), 15);
});

test("measured cost: reasoning tokens are added at the audio output rate", () => {
  assert.equal(measuredCallUsd(ev({ llmIn: 0, llmOut: 1e6, llmOutAudio: 0, llmOutText: 0, llmOutReasoning: 1e6 })), 24);
});

test("measured cost: the larger of the token cost and the audio-minute cost is taken, never their sum", () => {
  assert.equal(measuredCallUsd(ev({ llmIn: 1000, llmOut: 0, llmInAudio: 0, llmInText: 1000, durationS: 600 })), 0.23);
  assert.equal(measuredCallUsd(ev({ llmIn: 1e6, llmInAudio: 1e6, llmInText: 0, durationS: 60 })), 3);
  assert.equal(measuredCallUsd(ev({ durationS: 60 }), 2), 0.046);
});

test("measured cost: missing or ambiguous evidence is null (the caller charges the reserved worst case)", () => {
  assert.equal(measuredCallUsd(ev({ llmIn: 1e6, llmOut: 0 }, { final: null })), null, "no whole-call line");
  assert.equal(measuredCallUsd(ev({ llmIn: 1e6, llmOut: 0 }, { budget: null })), null, "no budget line");
  assert.equal(measuredCallUsd(ev({ llmIn: 1e6, llmOut: 0 }, { ambiguous: true })), null, "two whole-call lines");
  assert.equal(measuredCallUsd(ev({ llmIn: 1e6, llmOut: 0 }, { malformedCount: 1 })), null, "a malformed turn line of the room");
});

test("usage watcher: keeps the last usage line across chunks and never stops a run", () => {
  const w = createCallUsageWatcher();
  w.bindRoom("acc-ah-r1");
  assert.equal(w.feed(USAGE.slice(0, 40)), null);
  assert.equal(w.usage, null, "an unfinished line is not yet a usage record");
  assert.equal(w.feed(USAGE.slice(40) + "\n"), null);
  assert.equal(w.usage.llmIn, 1000000);
  assert.equal(w.stopped, null);
});

// Sol r12 finding 3: a US$1.35 record for the room, then a zero-token final record for ANOTHER room, must not replace it.
test("room binding (finding 3): a foreign final record never replaces the room's usage (the US$1.35 case is not US$0.138)", () => {
  const w = createCallUsageWatcher();
  w.bindRoom("acc-ah-r1");
  const roomLine = "2026-12-18 05:00:00,000 - INFO receptionist.usage - call usage: room=acc-ah-r1 llm_in=1000000 llm_in_audio=1000000 llm_in_text=0 llm_out=0 duration_s=60 errors=none";
  const foreign = "2026-12-18 05:01:00,000 - INFO receptionist.usage - call usage: room=other-room llm_in=0 llm_out=0 duration_s=0 errors=none";
  w.record(roomLine);
  w.record(foreign);
  const e = w.evidence;
  assert.equal(e.final.room, "acc-ah-r1");
  assert.equal(e.foreignCount, 1);
  assert.equal(e.final.llmIn, 1000000);
});

test("room binding (finding 3): a trailing JSON room that differs from room= is foreign; a record with no room is dropped; records before bindRoom are dropped", () => {
  const w = createCallUsageWatcher();
  w.record(USAGE); // before bindRoom: dropped
  assert.equal(w.evidence.final, null);
  w.bindRoom("acc-ah-r1");
  w.record(USAGE.replace("room=acc-ah-r1", "room=acc-ah-r1 {\"room\": \"someone-else\"}"));
  assert.equal(w.evidence.final, null);
  assert.equal(w.evidence.foreignCount, 1);
  w.record(USAGE.replace("room=acc-ah-r1 ", ""));
  assert.equal(w.evidence.final, null, "a record with no room is dropped");
  assert.throws(() => w.bindRoom("again"), /already bound/);
});

test("room binding (finding 3): two whole-call lines for the room set ambiguous, and the measured cost is then null", () => {
  const w = createCallUsageWatcher();
  w.bindRoom("acc-ah-r1");
  w.record(USAGE);
  w.record(USAGE);
  assert.equal(w.evidence.ambiguous, true);
  assert.equal(measuredCallUsd(w.evidence), null);
});

test("turn lines (spec 3.1): repeated n counts once; the harness and worker sums are both kept; the maximum is charged", () => {
  const seen = [];
  const w = createCallUsageWatcher({ onCeiling: (r) => seen.push(r), onBudgetProblem: (r) => seen.push(r) });
  w.bindRoom("acc-ah-r1");
  const turn = (n, prompt, cum) => `2026-12-18 05:00:0${n},000 - INFO receptionist.spend - call usage turn: room=acc-ah-r1 n=${n} gen=${n} prompt=${prompt} in_audio=${prompt} in_text=0 in_cached=0 in_other=0 out_audio=100 out_text=0 out_other=0 out_reasoning=0 event_usd=0.01 cum_usd=${cum}`;
  w.record(turn(1, 1000, 0.01));
  w.record(turn(1, 1000, 0.01));
  w.record(turn(2, 2000, 0.05));
  const e = w.evidence;
  assert.equal(e.turns, 2, "the repeated n is counted once");
  assert.equal(e.maxPrompt, 2000);
  assert.equal(e.workerCum, 0.05);
  assert.ok(e.harnessCum > 0);
  assert.deepEqual(seen, [], "no ceiling fires on a small call");
});

test("turn lines: spend-ceiling fires once at cum + two worst-case turns >= C; context-breach fires on a prompt above the cap", () => {
  const seen = [];
  const w = createCallUsageWatcher({ onCeiling: (r) => seen.push(r) });
  w.bindRoom("acc-ah-r1");
  const turn = (n, prompt, cum) => `2026-12-18 05:00:00,000 - INFO receptionist.spend - call usage turn: room=acc-ah-r1 n=${n} gen=${n} prompt=${prompt} in_audio=${prompt} in_text=0 in_cached=0 in_other=0 out_audio=0 out_text=0 out_other=0 out_reasoning=0 event_usd=0 cum_usd=${cum}`;
  w.record(turn(1, 100, 1.5));
  w.record(turn(2, 100, 1.6));
  w.record(turn(3, 100, 1.7));
  assert.deepEqual(seen, ["spend-ceiling"], "fires once");
  const w2 = createCallUsageWatcher({ onCeiling: (r) => seen.push(r) });
  w2.bindRoom("acc-ah-r1");
  w2.record(turn(1, 20000, 0));
  assert.equal(seen[seen.length - 1], "context-breach");
});

test("budget line (spec 3.1): the worker's settings are checked; a mismatch and a duplicate are reported", () => {
  const problems = [];
  const budget = (over = {}) => {
    const f = { guard: "on", ceiling_usd: "1.54", reserve_usd: "0.147456", context_trigger_tokens: "10000", context_cap_tokens: "16384", max_output_tokens: "2048", model_context_tokens: "131072", max_turns: "40", max_call_s: "630", ...over };
    return `2026-12-18 05:00:00,000 - INFO receptionist.spend - call budget: room=acc-ah-r1 ${Object.entries(f).map(([k, v]) => `${k}=${v}`).join(" ")}`;
  };
  // The window is cited (AH_SPEND.modelContextTokens = 131072), so a line that matches every checked field is accepted.
  const ok = createCallUsageWatcher({ onBudgetProblem: (r) => problems.push(r) });
  ok.bindRoom("acc-ah-r1");
  ok.record(budget());
  assert.deepEqual(problems, []);
  assert.notEqual(ok.evidence.budget, null, "a matching budget line is evidence");
  const w = createCallUsageWatcher({ onBudgetProblem: (r) => problems.push(r) });
  w.bindRoom("acc-ah-r1");
  w.record(budget({ model_context_tokens: "99999" }));
  assert.deepEqual(problems, ["budget-mismatch"]);
  assert.equal(w.evidence.budget, null, "a mismatched budget is not evidence");
  const w2 = createCallUsageWatcher({ onBudgetProblem: (r) => problems.push(r) });
  w2.bindRoom("acc-ah-r1");
  w2.record(budget({ ceiling_usd: "3.00" }));
  w2.record(budget());
  assert.equal(problems[problems.length - 1], "duplicate-dispatch");
});

test("spend stop and call-log watcher (spec 3.1, 3.2): a stop for another room is not kept; a commit for another room is not accepted", () => {
  const w = createCallUsageWatcher();
  w.bindRoom("acc-ah-r1");
  w.record("2026-12-18 05:00:00,000 - INFO receptionist.spend - call spend stop: room=other reason=spend-ceiling cum_usd=1.6");
  assert.equal(w.evidence.workerStop, null);
  w.record("2026-12-18 05:00:00,000 - INFO receptionist.spend - call spend stop: room=acc-ah-r1 reason=spend-ceiling cum_usd=1.6");
  assert.equal(w.evidence.workerStop.reason, "spend-ceiling");
  const c = createCallLogWatcher(() => {});
  c.bindRoom("acc-ah-r1");
  const commit = (room) => `{"ai_method": "calls.log_call", "status": "committed", "room": "${room}"}`;
  c.record(commit("other"));
  assert.equal(c.committed, false);
  c.record(commit("acc-ah-r1"));
  assert.equal(c.committed, true);
});

// ---- Constants and admission (spec 1, 4.1 items 2 and 4) -------------------------------------------------------------------
const reserve = (path, opts) => reserveAhCall(path, opts);
const EV = { maxPrompt: 1000, generations: 2, events: 2, budgetSeen: true, foreignRecords: 0, harnessCumUsd: 0.01, finalTokenUsd: 0.01, guardCumUsd: 0.01, llmIn: 1000 };

test("constants: R = US$1.56 (C + Wren reserve), A = 2 x full-window turn at the assumed 131,072 tokens, stop line admits est < 4.94", () => {
  assert.equal(reservedCallUsd(), 1.56);
  assert.equal(turnUsd(AH_SPEND.contextCapTokens), 0.073728);
  assert.equal(cutReserveUsd(), 0.147456);
  assert.equal(breachAllowanceUsd(CTX), 0.835584);
  assert.equal(breachAllowanceUsd(null), null);
  assert.equal(admitAhProjection({ estUsd: 4.93, reservedUsd: 1.56, breachUsd: 0.835584 }).verdict, "admit");
  assert.equal(admitAhProjection({ estUsd: 4.94, reservedUsd: 1.56, breachUsd: 0.835584 }).verdict, "stop-and-report");
});

test("admission: the hard cap binds when the breach allowance is large; a null window refuses everything", () => {
  assert.equal(admitAhProjection({ estUsd: 4.9, reservedUsd: 1.56, breachUsd: 1.2 }).verdict, "hard-stop", "4.9 + 1.56 + 1.2 = 7.66 > 7.50");
  assert.throws(() => admitAhProjection({ estUsd: 0, reservedUsd: 1.56, breachUsd: null }), ContextWindowUnconfirmed);
});

test("missing context window: a null window refuses every reservation and records nothing (spec 4.1 item 4)", () => {
  const path = ahLedger();
  assert.throws(() => reserveAhCallRaw(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, contextTokens: null }), ContextWindowUnconfirmed);
  assert.equal(readCounter(path).calls, 0);
});

// Settles a call: reserve (with the test window), then settle with a room-bound measured cost and evidence.
const runCall = (path, { callId, round = 1, measuredUsd = 0.01, minutes = 1, evidence = EV, spendStop = null, stopRule = null, logComplete = true, failure = null } = {}) => {
  const r = reserve(path, { callId, round, worstCaseSeconds: 360 });
  const out = settleAhRun(path, r.reservationId, { stopRule, logComplete, minutes, failure, measuredUsd, spendStop, evidence });
  return { r, out };
};

// ---- Canary gate (spec 4.1 item 5) ------------------------------------------------------------------------------------
test("canary gate: on an empty ledger AH-02 and AH-01 round 2 are refused; AH-01 round 1 is admitted at R; a second AH-01 round 1 is refused", () => {
  const path = ahLedger();
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CanaryRequired);
  assert.throws(() => reserve(path, { callId: "AH-01", round: 2, worstCaseSeconds: 360 }), CanaryRequired);
  const canary = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  assert.equal(canary.worst.usd, 1.56, "the canary reserves R, not a planning rate");
  assert.equal(readCounter(path).calls, 1);
  // A second non-re-run AH-01 round 1 is refused while the first is in progress, and after a pre-work failure (unresolved).
  assert.throws(() => reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 }));
  settleAhRun(path, canary.reservationId, { logComplete: true, minutes: 0, failure: { reason: "infra", scenarioWorkStarted: false }, measuredUsd: null, evidence: null });
  assert.throws(() => reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 }));
});

test("canary gate: a DONE canary with measured usage and clean evidence passes; the next call is admitted", () => {
  const path = ahLedger();
  const { out } = runCall(path, { callId: "AH-01", measuredUsd: 0.2, minutes: 1 });
  assert.equal(out.halt, null);
  const s = readCounter(path);
  assert.equal(s.canary.passed, true);
  assert.equal(s.est_cost_usd, roundUsd(0.2 + 0.02), "charged max(measured, minutes x rate) plus the Wren reserve");
  assert.equal(reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }).calls, 2);
});

test("canary gate: a DONE canary with no measured usage does not pass and halts (usage-missing)", () => {
  const path = ahLedger();
  const { out } = runCall(path, { callId: "AH-01", measuredUsd: null });
  assert.equal(out.halt, "usage-missing");
  assert.equal(readCounter(path).canary.passed, false);
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
});

test("canary gate: a failed canary with work started halts as canary-failed; accept-canary (owner) admits the next call", () => {
  const path = ahLedger();
  const { out } = runCall(path, { callId: "AH-01", measuredUsd: 0.2, evidence: { maxPrompt: 20000, generations: 2, events: 2, foreignRecords: 0 } });
  assert.equal(out.halt, "canary-failed");
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
  const accepted = acceptCanary(path, "owner reviewed the canary evidence and accepts the assumptions");
  assert.equal(accepted.accepted, true);
  assert.equal(reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }).calls, 2);
});

test("canary gate: a pre-work infra failure is re-runnable with no halt; the re-run is admitted and AH-02 is not", () => {
  const path = ahLedger();
  const first = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAhRun(path, first.reservationId, { logComplete: true, minutes: 0, failure: { reason: "infra", scenarioWorkStarted: false }, measuredUsd: null, evidence: null });
  const s = readCounter(path);
  assert.equal(s.campaign_halt, undefined, "no halt for an eligible pre-work failure");
  assert.equal(s.canary.rerun_pending, true);
  const rerun = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: first.reservationId });
  assert.equal(rerun.rerun.index, 1);
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }));
});

// ---- Settlement and the ceiling (spec 4.1 items 1 and 6) ---------------------------------------------------------------
test("Sol r12 finding 1: AH-01 measured at US$3.00 is above C, so the campaign halts (ceiling-breach) and AH-02 is never placed", () => {
  const path = ahLedger();
  const { out } = runCall(path, { callId: "AH-01", measuredUsd: 3.0 });
  assert.equal(out.halt, "ceiling-breach");
  const s = readCounter(path);
  assert.equal(s.est_cost_usd, roundUsd(3.0 + 0.02), "charged the measured cost plus the shared reserve, in one write");
  assert.equal(s.history[0].usage_reconciled, true, "one write: the entry is never left unreconciled");
  assert.ok(existsSync(haltPathFor(path)), "spec 3.4: the ceiling breach also writes the halt marker");
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
});

test("Sol r12 finding 1 variant: AH-01 at US$1.20 admits AH-02 (2.76 < 6.50); AH-02 at US$4.60 is a breach that halts, and every admission satisfies both inequalities", () => {
  const path = ahLedger();
  runCall(path, { callId: "AH-01", measuredUsd: 1.2 });
  const before = readCounter(path).est_cost_usd;
  assert.equal(before, 1.22);
  const r2 = reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 });
  assert.ok(before + 1.56 < 6.5 && before + 1.56 + 0.835584 <= 7.5, "the admission inequalities hold for the admitted reservation");
  const out = settleAhRun(path, r2.reservationId, { logComplete: true, minutes: 1, measuredUsd: 4.6, evidence: EV });
  assert.equal(out.halt, "ceiling-breach");
});

test("settle: a stop observed by the worker (spend-stop) halts the campaign for review", () => {
  const path = ahLedger();
  const { out } = runCall(path, { callId: "AH-01", measuredUsd: 0.3, spendStop: "spend-ceiling" });
  assert.equal(out.halt, "spend-stop");
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
});

test("settle: an overrun is HALTED with the real minutes charged, never clamped (finding 1)", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAhRun(path, r.reservationId, { logComplete: true, minutes: 7.5, measuredUsd: 0.1, evidence: EV });
  assert.equal(out.halt, "HALTED");
  const s = readCounter(path);
  assert.equal(s.history[0].minutes, 7.5);
  assert.equal(s.minutes_used, 7.5);
});

test("settle: the worst case is charged, and usage-missing halts, when log coverage is not established", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAhRun(path, r.reservationId, { logComplete: false, minutes: 2, measuredUsd: 0.1, evidence: EV });
  assert.equal(out.halt, HALTED);
  assert.equal(readCounter(path).history[0].charged_worst_case, true);
  assert.ok(readCounter(path).campaign_halt);
});

test("settle: a clean DONE with measured usage keeps the measured charge and no halt", () => {
  const path = ahLedger();
  const { out } = runCall(path, { callId: "AH-01", measuredUsd: 0.5, minutes: 3 });
  assert.equal(out.halt, null);
  assert.equal(readCounter(path).history[0].status, DONE);
});

test("settle: a crash simulation: the entry is never left IN_PROGRESS with an unreconciled marker after settle", () => {
  const path = ahLedger();
  runCall(path, { callId: "AH-01", measuredUsd: 0.1 });
  for (const h of readCounter(path).history) if (h.status !== IN_PROGRESS) assert.equal(h.usage_reconciled, true);
});

test("pre-work failure settles FAILED-STOP with failure_reason and scenario_work_started recorded, not a halt", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAhRun(path, r.reservationId, { logComplete: true, minutes: 0, failure: { reason: "harness", scenarioWorkStarted: false }, measuredUsd: null, evidence: null });
  const h = readCounter(path).history[0];
  assert.equal(h.status, FAILED_STOP);
  assert.equal(h.failure_reason, "harness");
  assert.equal(h.scenario_work_started, false);
});

// ---- Caps (kept from the earlier ledger, rebuilt on the new settlement) -------------------------------------------------
test("AH protocol: the canary passes, then round 1 holds 8 protocol calls and the 9th is refused (finding 2)", () => {
  const path = ahLedger();
  runCall(path, { callId: "AH-01", measuredUsd: 0.01 });
  for (let i = 2; i <= 8; i++) runCall(path, { callId: `AH-0${i > 8 ? 8 : i}`, round: 1, measuredUsd: 0.01 });
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), RoundSubCapReached);
});

test("AH stop line: a projection of exactly US$6.50 is refused (reaches, not only exceeds)", () => {
  // est 4.92 + R 1.56 = 6.48 is admitted; est 4.94 + R 1.56 = 6.50 is refused as stop-and-report.
  const path = ahLedger({ calls: 1, est_cost_usd: 4.94, history: [{ call: "prev", reservation_id: "p", usage_reconciled: true, status: DONE, round: 1, minutes: 0, usd: 4.94 }], canary: { passed: true } });
  assert.throws(() => reserve(path, { callId: "x", round: 2, worstCaseSeconds: 360 }), CampaignStopAndReport);
  assert.equal(readCounter(path).campaign_halt.kind, "stop-and-report");
});

test("shared cost (spec 3.5): an open shared reservation blocks a call and raises the projection; settling charges the measured cost", () => {
  const path = ahLedger({ canary: { passed: true } });
  const shared = reserveAhSharedCost(path, { kind: "tts-lines", maxUsd: 0.5, contextTokens: CTX });
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), /shared cost/);
  assert.equal(settleAhSharedCost(path, shared.id, { measuredUsd: 0.3 }).estCostUsd, 0.3);
  assert.equal(reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }).calls, 1);
});

// Property (spec 4.1 item 2): random measured costs in [0, C], up to the protocol cap. Every admission satisfies both inequalities,
// and the settled total never reaches the stop line through admitted calls.
test("property: random reservation sequences never admit a call above the stop line or the hard cap", () => {
  let seed = 12345;
  const rand = () => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed / 0x7fffffff; };
  for (let trial = 0; trial < 20; trial++) {
    const path = ahLedger();
    runCall(path, { callId: "AH-01", measuredUsd: rand() * AH_SPEND.perCallCeilingUsd });
    for (let i = 1; i < 32; i++) {
      const callId = `AH-0${(i % 8) + 1}`;
      const round = Math.min(4, Math.floor(i / 8) + 1);
      const est = readCounter(path).est_cost_usd;
      let r;
      try {
        r = reserve(path, { callId, round, worstCaseSeconds: 360 });
      } catch (err) {
        assert.ok(err instanceof CampaignStopAndReport || err instanceof CampaignHalted || err instanceof CampaignHardStop || err instanceof CanaryRequired || err instanceof RoundSubCapReached || err instanceof CallCapReached || /FAILED-STOP|in progress/.test(err.message), err.message);
        break;
      }
      assert.ok(est + 1.56 < 6.5, "admitted with est + R below the stop line");
      assert.ok(est + 1.56 + 0.835584 <= 7.5, "admitted with est + R + A within the hard cap");
      const measured = rand() * AH_SPEND.perCallCeilingUsd;
      settleAhRun(path, r.reservationId, { logComplete: true, minutes: 1, measuredUsd: measured, evidence: EV });
      assert.ok(readCounter(path).est_cost_usd <= 7.5, "the total never passes the hard cap");
      if (readCounter(path).campaign_halt) break;
    }
  }
});

test("breach allowance and stop line: admission refuses at the hard cap with a large window (structural check)", () => {
  assert.equal(admitAhProjection({ estUsd: 4.0, reservedUsd: 1.56, breachUsd: 1.95 }).verdict, "hard-stop", "4.00 + 1.56 + 1.95 = 7.51 > 7.50");
  assert.equal(admitAhProjection({ estUsd: 4.0, reservedUsd: 1.56, breachUsd: 1.94 }).verdict, "admit", "7.50 is within the cap");
});

// ---- Halt marker (spec 4.1 item 7) -------------------------------------------------------------------------------------
test("provider stop before reservation: the marker refuses reservation, resolve moves it into the ledger, and the clear then proceeds", () => {
  const path = ahLedger();
  assert.equal(writeHaltMarker(path, { reason: "provider-stop", rule: "quota" }), true);
  assert.throws(() => reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 }), /halt marker/);
  assert.throws(() => clearAhCampaignHalt(path, "owner reviewed the stop and proceeds"), /halt marker/);
  const resolved = resolveHaltMarker(path, "owner reviewed the provider stop, recorded for the ledger");
  assert.equal(resolved.resolved, true);
  assert.equal(existsSync(haltPathFor(path)), false, "the marker file is renamed");
  const s = readCounter(path);
  assert.equal(s.campaign_halt.kind, "provider-stop");
  assert.equal(s.halt_marker_history.length, 1);
  clearAhCampaignHalt(path, "owner reviewed the provider stop and proceeds");
  assert.equal(readCounter(path).owner_resolution !== undefined, true);
});

test("halt marker write failure is reported, not thrown: writeHaltMarker returns false when the folder is unwritable", () => {
  assert.equal(writeHaltMarker(join(dir(), "missing-folder", "ledger.json"), { reason: "provider-stop" }), false);
});

test("resolve-halt-marker refuses a short note and does nothing without a marker", () => {
  const path = ahLedger();
  assert.throws(() => resolveHaltMarker(path, "short"), /at least 8/);
  assert.equal(resolveHaltMarker(path, "owner reviewed nothing to resolve here").resolved, false);
});

// Sol r12 finding 2: the shared-cost, marker and call paths reject a non-finite window and a null model context.
test("the Wren reserve is the default US$0.02 unless a sidecar cap is cited (limitation L-n, POLISH-BACKLOG)", () => {
  assert.equal(AH_SPEND.wrenReservePerRunUsd, 0.02);
});

// The canary id is the real AH scenario id format (S2-8 spec: AH-01..AH-08 equal the expected-records scenario id).
test("canary id matches the AH scenario id format (S2-8: AH-01..AH-08)", () => {
  assert.match(AH_CAMPAIGN.canaryCallId, /^AH-0[1-8]$/);
  assert.equal(AH_CAMPAIGN.canaryCallId, "AH-01");
});



// ---- Restored AH ledger tests (S2-7 restore, from 1a1a367). Adapted to the spend model: every reservation costs R (US$1.56),
// the canary (AH-01, round 1) must pass before any other call, and usage is charged at finalize (no reconcile step, no measured
// bound). Tests that asserted the removed planning rate or the measured bound are not restored (see the commit message).
const legacyAhLedger = () => {
  const path = join(dir(), "call-counter.json");
  const history = [{ call: "call1", reservation_id: "r0", reserved_at: "2026-11-18T00:00:00Z", status: DONE, finished_at: "2026-11-18T00:05:00Z" }];
  writeFileSync(path, JSON.stringify({ cap: 8, calls: 1, history }, null, 2) + "\n");
  return path;
};
// A DONE finalize with measured usage and clean evidence (passes the canary when it is the canary).
const ahFinish = (path, id, minutes = 0) => finalizeAhReservation(path, id, { status: DONE, minutes, measuredUsd: 0.01, evidence: EV });
// A protocol call reserved and finished DONE. The first call of a ledger must be AH-01 round 1 (the canary).
const ahDone = (path, { callId, round = 1, seconds = 360, minutes = 0 }) => {
  const r = reserve(path, { callId, round, worstCaseSeconds: seconds });
  ahFinish(path, r.reservationId, minutes);
  return r;
};
// A pre-work FAILED-STOP finalize (no stop rule: a canary is re-runnable only this way). Measured usage is passed so no usage halt
// masks the failure under test.
const ahFail = (path, r, failure) => finalizeAhReservation(path, r.reservationId, { status: FAILED_STOP, rule: null, minutes: 0, failure, measuredUsd: 0.01 });

test("AH worst case refuses a reserved interval outside 6 minutes to 10 minutes plus the shutdown margin", () => {
  assert.throws(() => ahWorstCase({ worstCaseSeconds: 359 }), /360\.\.630/);
  assert.throws(() => ahWorstCase({ worstCaseSeconds: 631 }), /360\.\.630/);
  assert.throws(() => ahWorstCase({ worstCaseSeconds: 360.5 }), /360\.\.630/);
  assert.equal(ahWorstCase({ worstCaseSeconds: 360 }).usd, 1.56, "every reservation is charged R, whatever the interval");
});

test("AH reservation covers the scenario cap PLUS the shutdown margin (finding 1)", () => {
  assert.equal(AH_CAMPAIGN.shutdownMarginSeconds, 30);
  // A 600 s scenario cap reserves 630 s, so it is the largest reservation; the scenario cap alone is not enough.
  assert.equal(ahWorstCase({ worstCaseSeconds: 600 + AH_CAMPAIGN.shutdownMarginSeconds }).minutes, 10.5);
});

test("AH budget rulings 2026-12-18: US$6.50 stop-and-report, US$7.50 hard stop, 300 minutes, 32 protocol + 2 re-runs = 34", () => {
  assert.equal(AH_CAMPAIGN.stopAndReportUsd, 6.5);
  assert.equal(AH_CAMPAIGN.hardStopUsd, 7.5);
  assert.equal(AH_CAMPAIGN.geminiMinutesCap, 300);
  assert.equal(AH_CAMPAIGN.protocolCalls, 32);
  assert.equal(AH_CAMPAIGN.rerunReserve, 2);
  assert.equal(AH_CAMPAIGN.hardCalls, 34, "34 is the absolute maximum dispatches, failed stops included");
  assert.equal(AH_CAMPAIGN.roundSubCap, 8);
  assert.equal(AH_CAMPAIGN.usdPerActiveMinute, 0.023, "the per-minute floor of a measured call cost");
});

test("AH protocol cap 32: 24 calls in rounds 1-3 and 8 in round 4 are allowed; the 33rd protocol call is refused", () => {
  const path = ahLedger();
  ahDone(path, { callId: "AH-01", round: 1 });
  for (let round = 1; round <= 3; round++) for (let i = (round === 1 ? 1 : 0); i < 8; i++) ahDone(path, { callId: `R${round}-${i}`, round });
  for (let i = 0; i < 8; i++) ahDone(path, { callId: `R4-${i}`, round: 4 });
  const s = summarizeAhLedger(path);
  assert.equal(s.calls, 32);
  assert.equal(s.protocol_calls_remaining, 0);
  assert.equal(s.reruns_remaining, 2);
  assert.throws(() => reserve(path, { callId: "extra", round: 4, worstCaseSeconds: 360 }), CallCapReached);
  assert.equal(readCounter(path).calls, 32, "a refused reservation records nothing");
});

test("AH re-run: allowed only for an infra or harness failure with no scenario work, and recorded", () => {
  const path = ahLedger();
  const canary = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  ahFail(path, canary, { reason: "infra", scenarioWorkStarted: false });
  // The failed call halts the campaign until it is re-run.
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), /FAILED-STOP/);
  const re = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: canary.reservationId });
  assert.deepEqual(re.rerun, { of: canary.reservationId, index: 1 });
  const h = readCounter(path).history;
  assert.equal(h[0].rerun_by, re.reservationId, "the failed entry is marked as re-run");
  assert.equal(h[1].rerun_of, canary.reservationId);
  assert.equal(h[1].rerun_index, 1);
  ahFinish(path, re.reservationId, 0);
  const s = summarizeAhLedger(path);
  assert.equal(s.calls, 2, "the failed call and its re-run both count");
  assert.equal(s.reruns_used, 1);
  assert.equal(s.reruns_remaining, 1);
  assert.equal(s.protocol_calls_remaining, 31);
  assert.equal(s.canary_passed, true, "the re-run is the canary and it passed");
  assert.equal(s.halted, false);
});

test("AH re-run: harness failure is also re-runnable", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  ahFail(path, r, { reason: "harness", scenarioWorkStarted: false });
  assert.equal(reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId }).calls, 2);
});

test("AH re-run refused unless the failed call is infra/harness with scenario_work_started=false", () => {
  const cases = [
    { failure: { reason: "infra", scenarioWorkStarted: true }, why: "scenario work started" },
    { failure: { reason: "receptionist", scenarioWorkStarted: false }, why: "receptionist reason" },
    { failure: { reason: "infra" }, why: "scenario_work_started not recorded" },
    { failure: null, why: "no failure reason at all" },
  ];
  for (const { failure, why } of cases) {
    const path = ahLedger();
    ahDone(path, { callId: "AH-01", round: 1 });
    const r = reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 });
    finalizeAhReservation(path, r.reservationId, { status: FAILED_STOP, rule: STOP_RULE_NAMES[0], minutes: 0, failure, measuredUsd: 0.01 });
    assert.throws(
      () => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId }),
      /not an infra\/harness failure/,
      why,
    );
    assert.equal(readCounter(path).calls, 2, `${why}: a refused re-run records nothing`);
  }
});

test("AH re-run must repeat the same call id and name a recorded reservation", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  ahFail(path, r, { reason: "infra", scenarioWorkStarted: false });
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId }), /same call id/);
  assert.throws(() => reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: "nope" }), /no recorded reservation/);
  assert.equal(readCounter(path).calls, 1);
});

test("AH re-run: a failed call is re-run at most once", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  ahFail(path, r, { reason: "infra", scenarioWorkStarted: false });
  const re = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId });
  ahFail(path, re, { reason: "infra", scenarioWorkStarted: false });
  assert.throws(() => reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId }), /not an infra\/harness failure/);
});

test("AH re-run reserve: 2 re-runs are allowed; the 3rd is refused", () => {
  const path = ahLedger();
  let r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  for (let i = 1; i <= 2; i++) {
    ahFail(path, r, { reason: "infra", scenarioWorkStarted: false });
    r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId });
    assert.equal(r.rerun.index, i);
  }
  ahFail(path, r, { reason: "infra", scenarioWorkStarted: false });
  assert.throws(() => reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId }), CallCapReached);
  const s = summarizeAhLedger(path);
  assert.equal(s.calls, 3, "the refused 3rd re-run is not counted");
  assert.equal(s.reruns_used, 2);
  assert.equal(s.reruns_remaining, 0);
});

test("AH absolute cap 34: 32 protocol calls plus 2 re-runs (failed stops counted); a 35th dispatch is refused", () => {
  const path = ahLedger();
  ahDone(path, { callId: "AH-01", round: 1 });
  for (let round = 1; round <= 3; round++) for (let i = (round === 1 ? 1 : 0); i < 8; i++) ahDone(path, { callId: `R${round}-${i}`, round });
  for (let i = 0; i < 7; i++) ahDone(path, { callId: `R4-${i}`, round: 4 });
  // The 32nd protocol call fails for infra before any scenario work, then is re-run twice.
  let r = reserve(path, { callId: "R4-7", round: 4, worstCaseSeconds: 360 });
  ahFail(path, r, { reason: "infra", scenarioWorkStarted: false });
  r = reserve(path, { callId: "R4-7", round: 4, worstCaseSeconds: 360, rerunOf: r.reservationId });
  ahFail(path, r, { reason: "harness", scenarioWorkStarted: false });
  r = reserve(path, { callId: "R4-7", round: 4, worstCaseSeconds: 360, rerunOf: r.reservationId });
  ahFinish(path, r.reservationId, 0);
  const s = summarizeAhLedger(path);
  assert.equal(s.calls, 34);
  assert.equal(s.calls_remaining, 0);
  assert.equal(s.protocol_calls_remaining, 0);
  assert.equal(s.reruns_remaining, 0);
  assert.throws(() => reserve(path, { callId: "extra", round: 4, worstCaseSeconds: 360 }), CallCapReached);
  assert.equal(readCounter(path).calls, 34, "a refused 35th dispatch records nothing");
});

test("AH per-round sub-cap: every round 1-4 refuses a 9th protocol call (finding 2)", () => {
  const path = ahLedger();
  ahDone(path, { callId: "AH-01", round: 1 });
  for (let i = 1; i < 8; i++) ahDone(path, { callId: `A${i}`, round: 1 });
  assert.throws(() => reserve(path, { callId: "A8", round: 1, worstCaseSeconds: 360 }), RoundSubCapReached);
  assert.equal(readCounter(path).calls, 8);
  for (let i = 0; i < 8; i++) ahDone(path, { callId: `B${i}`, round: 4 });
  assert.throws(() => reserve(path, { callId: "B8", round: 4, worstCaseSeconds: 360 }), RoundSubCapReached, "round 4 has no remainder bypass");
  assert.equal(summarizeAhLedger(path).per_round[4], 8);
  assert.equal(readCounter(path).calls, 16);
});

test("AH re-run binds to the failed entry's round AND call id, so a changed round cannot charge it elsewhere (finding 2)", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  ahFail(path, r, { reason: "infra", scenarioWorkStarted: false });
  assert.throws(() => reserve(path, { callId: "AH-01", round: 2, worstCaseSeconds: 360, rerunOf: r.reservationId }), /same round/);
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId }), /same call id/);
  assert.equal(readCounter(path).calls, 1, "refused re-runs record nothing");
  assert.equal(reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId }).calls, 2);
});

test("AH re-run is not a protocol slot: it is outside the round's 8 and counts only against the re-run reserve (finding 2)", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  ahFail(path, r, { reason: "infra", scenarioWorkStarted: false });
  const re = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId });
  ahFinish(path, re.reservationId, 0);
  for (let i = 1; i < 8; i++) ahDone(path, { callId: `R1-${i}`, round: 1 });
  const s = summarizeAhLedger(path);
  assert.equal(s.per_round[1], 8, "the failed call and seven more are the round's eight protocol slots");
  assert.equal(s.reruns_used, 1);
  assert.equal(s.protocol_calls_remaining, 32 - 8);
  assert.throws(() => reserve(path, { callId: "X", round: 1, worstCaseSeconds: 360 }), RoundSubCapReached);
});

test("AH round must be 1-4; a missing or fractional round is refused", () => {
  const path = ahLedger();
  assert.throws(() => reserve(path, { callId: "x", round: 0, worstCaseSeconds: 360 }), /round must be 1\.\.4/);
  assert.throws(() => reserve(path, { callId: "x", round: 1.5, worstCaseSeconds: 360 }), /round must be 1\.\.4/);
  assert.throws(() => reserve(path, { callId: "x", round: undefined, worstCaseSeconds: 360 }), /round must be 1\.\.4/);
});

test("AH worst-case refusal: a call that cannot fit under the US$6.50 stop line is refused, not skipped", () => {
  // 4.95 + R (1.56) = 6.51 reaches the 6.50 stop line (and 6.51 + 0.835584 is under the hard stop): stop and report.
  const path = ahLedger({ canary: { passed: true }, est_cost_usd: 4.95 });
  assert.throws(() => reserve(path, { callId: "too-long", round: 2, worstCaseSeconds: 360 }), CampaignStopAndReport);
  assert.equal(readCounter(path).calls, 0, "the refused call is not counted");
});

test("AH stop-and-report at est US$4.95 (finding 4): refused and persisted; a following reservation is ALSO refused, and an owner resolution does not lift the stop line", () => {
  const path = ahLedger({ canary: { passed: true }, est_cost_usd: 4.95 });
  assert.throws(() => reserve(path, { callId: "seven", round: 2, worstCaseSeconds: 420 }), CampaignStopAndReport);
  let s = readCounter(path);
  assert.equal(s.calls, 0, "the refused attempt is not counted");
  assert.equal(s.campaign_halt.kind, "stop-and-report", "the stop is persisted under the lock");
  assert.match(s.campaign_halt.reason, /6\.5/);
  assert.throws(() => reserve(path, { callId: "six", round: 2, worstCaseSeconds: 360 }), CampaignHalted);
  const resolved = readCounter(path);
  writeFileSync(path, JSON.stringify({ ...resolved, owner_resolution: "owner reviewed the report; proceed" }, null, 2) + "\n");
  assert.throws(() => reserve(path, { callId: "six", round: 2, worstCaseSeconds: 360 }), CampaignStopAndReport, "the stop line is absolute: 4.95 + R still reaches it");
  s = readCounter(path);
  assert.equal(s.calls, 0);
  assert.equal(s.campaign_halt.kind, "stop-and-report", "the halt record stays as history");
});

test("AH overrun (finding 1): elapsed time past the reservation is HALTED, charged as measured (not clamped), and persisted", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAh(path, r.reservationId, { logComplete: true, minutes: 7.5 });
  assert.equal(out.recorded, true);
  assert.equal(out.halt, HALTED);
  const s = readCounter(path);
  assert.equal(s.history[0].status, HALTED);
  assert.equal(s.history[0].minutes, 7.5, "the real elapsed minutes are recorded, not the 6-minute reservation");
  assert.equal(s.minutes_used, 7.5, "the real elapsed minutes are charged");
  assert.equal(s.campaign_halt.kind, "HALTED");
  assert.equal(summarizeAhLedger(path).halted, true);
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
});

test("AH settle with elapsed time inside the reservation records DONE with the real minutes (no false halt)", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAh(path, r.reservationId, { logComplete: true, minutes: 5.9, measuredUsd: 0.01, evidence: EV });
  assert.equal(out.halt, null);
  assert.equal(readCounter(path).history[0].status, DONE);
  assert.equal(readCounter(path).campaign_halt, undefined);
});

test("AH uncertain shutdown (finding 1): the held run charges the worst case and persists campaign_halt", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAh(path, r.reservationId, { logComplete: false, minutes: 2 });
  assert.equal(out.halt, HALTED);
  const s = readCounter(path);
  assert.equal(s.history[0].charged_worst_case, true);
  assert.equal(s.campaign_halt.kind, "HALTED");
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), /halt marker/, "the halt marker refuses first; the persisted halt also refuses");
});

test("AH pre-work failure with positive coverage is re-run eligible; without it the failure is held_for_review and never re-run (finding 3)", () => {
  const held = ahLedger();
  const h = reserve(held, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAh(held, h.reservationId, { logComplete: false, minutes: 0, failure: { reason: "infra", scenarioWorkStarted: false } });
  assert.equal(out.recorded, true);
  const e = readCounter(held).history[0];
  assert.equal(e.status, FAILED_STOP);
  assert.equal(e.held_for_review, true);
  assert.equal(e.minutes, 6, "held for review: charged at the worst case");
  assert.equal(readCounter(held).campaign_halt.kind, "HALTED", "the unproven held entry halts the ledger");
  assert.throws(() => reserve(held, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: h.reservationId }), /not an infra\/harness failure|halt/);

  const clean = ahLedger();
  const c = reserve(clean, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAh(clean, c.reservationId, { logComplete: true, minutes: 0, failure: { reason: "infra", scenarioWorkStarted: false } });
  assert.equal(reserve(clean, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: c.reservationId }).calls, 2);
});

test("AH hard stop: a reservation that would pass US$7.50 is refused as a hard stop; exactly 7.50 is only stop-and-report", () => {
  // 5.11 + 1.56 + 0.835584 (breach allowance A) = 7.505584 passes the hard stop.
  const over = ahLedger({ canary: { passed: true }, est_cost_usd: 5.11 });
  assert.throws(() => reserve(over, { callId: "x", round: 2, worstCaseSeconds: 360 }), CampaignHardStop);
  // 5.104416 + 1.56 + 0.835584 = 7.5 exactly: not a hard stop, but past the US$6.50 stop line.
  const exact = ahLedger({ canary: { passed: true }, est_cost_usd: 5.104416 });
  assert.throws(() => reserve(exact, { callId: "x", round: 2, worstCaseSeconds: 360 }), CampaignStopAndReport);
  assert.throws(() => reserve(exact, { callId: "x", round: 2, worstCaseSeconds: 360 }), (e) => !(e instanceof CampaignHardStop));
});

test("AH minutes cap: 300 Gemini-active minutes fit; a reservation that would pass 300 is refused", () => {
  const fits = ahLedger({ canary: { passed: true }, minutes_used: 294 });
  assert.equal(reserve(fits, { callId: "x", round: 1, worstCaseSeconds: 360 }).calls, 1, "294 + 6 = 300 fits");
  const path = ahLedger({ canary: { passed: true }, minutes_used: 295 });
  assert.throws(() => reserve(path, { callId: "x", round: 1, worstCaseSeconds: 360 }), CampaignStopAndReport);
  assert.equal(readCounter(path).calls, 0);
});

test("AH minutes and cost are tracked from measured minutes, never above the reserved worst case", () => {
  const path = ahLedger();
  ahDone(path, { callId: "AH-01", round: 1, minutes: 2.5 });
  const s = summarizeAhLedger(path);
  assert.equal(s.minutes_used, 2.5);
  assert.equal(s.est_cost_usd, 0.0775, "max(measured 0.01, 2.5 min x rate 0.023) plus the Wren reserve 0.02");
  const r = reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 420 });
  assert.throws(() => ahFinish(path, r.reservationId, 7.5), /exceed the reserved worst case/);
  assert.equal(readCounter(path).history[1].status, IN_PROGRESS, "a refused finalize leaves the entry in progress");
});

test("AH FAILED-STOP still counts as a call, is charged, and halts the next reservation", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  finalizeAhReservation(path, r.reservationId, { status: FAILED_STOP, rule: STOP_RULE_NAMES[0], minutes: 1 });
  const s = summarizeAhLedger(path);
  assert.equal(s.calls, 1, "the failed stop counts");
  assert.equal(s.minutes_used, 1, "the failed stop is charged its minutes");
  assert.equal(s.est_cost_usd, 1.56, "and charged R when no usage is measured");
  assert.equal(s.halted, true);
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
});

test("AH finalize is by reservation id, refuses an unknown rule, and cannot finalize twice", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  assert.throws(() => finalizeAhReservation(path, "nope", { status: DONE }), /not found/);
  assert.throws(() => finalizeAhReservation(path, r.reservationId, { status: FAILED_STOP, rule: "made_up_rule" }), /unknown stop rule/);
  ahFinish(path, r.reservationId, 0);
  assert.throws(() => ahFinish(path, r.reservationId, 0), /not in progress/);
});

test("AH settle: a run whose log coverage is not established holds the call, charges the worst case and halts", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAh(path, r.reservationId, { logComplete: false, minutes: 1 });
  assert.equal(out.recorded, false);
  assert.equal(out.halted, true);
  assert.ok(existsSync(haltPathFor(path)), "halt marker written");
  const s = readCounter(path);
  assert.equal(s.history[0].status, IN_PROGRESS);
  assert.equal(s.history[0].charged_worst_case, true);
  assert.equal(s.minutes_used, 6, "the held call is charged at its worst case, not the measured minute");
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), /halt marker/);
});

test("AH settle: a held-at-worst entry cannot be finalized again, so the charge is never doubled", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAh(path, r.reservationId, { logComplete: false });
  assert.throws(() => ahFinish(path, r.reservationId, 0), /owner resolution/);
});

test("AH settle: a clean DONE run is recorded with the measured minutes", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAh(path, r.reservationId, { logComplete: true, minutes: 3, measuredUsd: 0.01, evidence: EV });
  assert.equal(out.recorded, true);
  assert.equal(summarizeAhLedger(path).minutes_used, 3);
});

test("AH settle with no measurement charges the reserved worst case (never an under-count) and halts for usage", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAh(path, r.reservationId, { logComplete: true });
  const s = readCounter(path);
  assert.equal(summarizeAhLedger(path).minutes_used, 6);
  assert.equal(s.est_cost_usd, 1.56);
  assert.equal(s.campaign_halt.kind, "usage-missing");
});

test("AH ledger refuses a malformed shape, a wrong cap, and a missing campaign name", () => {
  assert.throws(() => assertAhLedgerShape({ campaign: AH_CAMPAIGN.id, cap: 8, calls: 0, history: [], minutes_used: 0, est_cost_usd: 0 }), /cap is 8/);
  assert.throws(() => assertAhLedgerShape({ cap: 32, calls: 0, history: [], minutes_used: 0, est_cost_usd: 0 }), /not a acc-ah-protocol ledger/);
  assert.throws(() => assertAhLedgerShape({ campaign: AH_CAMPAIGN.id, cap: AH_CAMPAIGN.hardCalls, calls: 1, history: [], minutes_used: 0, est_cost_usd: 0 }), /inconsistent/);
  assert.throws(() => assertAhLedgerShape({ campaign: AH_CAMPAIGN.id, cap: AH_CAMPAIGN.hardCalls, calls: 0, history: [], minutes_used: -1, est_cost_usd: 0 }), /minutes_used/);
  assert.throws(() => assertAhLedgerShape({ campaign: AH_CAMPAIGN.id, cap: 32, calls: 0, history: [], minutes_used: 0, est_cost_usd: 0 }), /expected 34/, "the old 32 cap is refused");
});

test("AH ledger does not need call1: a fresh AH ledger reserves its first call (the canary)", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  assert.equal(r.calls, 1);
  assert.equal(r.worst.usd, 1.56);
});

test("archived acc-voice-phase1 ledger is intact: the legacy reserve still works, and the AH reserve refuses it", () => {
  const legacy = legacyAhLedger();
  const r = reserveCallRecord(legacy, "call2", 8);
  assert.equal(r.calls, 2);
  assert.throws(() => reserve(legacy, { callId: "AH-01", round: 1, worstCaseSeconds: 360 }), /not a acc-ah-protocol ledger/);
  const ah = ahLedger();
  assert.throws(() => reserveCallRecord(ah, "call1", 8), /refusing to reserve a call/);
  assert.equal(LEGACY_CAMPAIGN_ID, "acc-voice-phase1");
});

test("AH pre-work failure: settled as FAILED-STOP with no rule, failure_reason and scenario_work_started recorded", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAh(path, r.reservationId, { logComplete: true, minutes: 0, failure: { reason: "infra", scenarioWorkStarted: false } });
  assert.equal(out.recorded, true, "a pre-work failure is recorded, not held");
  assert.equal(out.halted, false, "no halt: an infra pre-work failure stays re-runnable (the canary keeps rerun_pending)");
  const e = readCounter(path).history[0];
  assert.equal(e.status, FAILED_STOP);
  assert.equal(e.stop_rule, null);
  assert.equal(e.failure_reason, "infra");
  assert.equal(e.scenario_work_started, false);
  assert.equal(summarizeAhLedger(path).halted, true, "the unresolved FAILED-STOP blocks the next reservation until re-run or review");
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), /FAILED-STOP/);
  const re = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId });
  assert.deepEqual(re.rerun, { of: r.reservationId, index: 1 }, "re-run only by the explicit reservation id");
});

test("AH pre-work failure: a stop rule wins, so no failure reason is recorded and the call is not re-runnable", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAh(path, r.reservationId, { stopRule: STOP_RULE_NAMES[0], logComplete: false, minutes: 0, failure: { reason: "infra", scenarioWorkStarted: false } });
  const e = readCounter(path).history[0];
  assert.equal(e.stop_rule, STOP_RULE_NAMES[0]);
  assert.equal(e.failure_reason, undefined, "a provider stop is never recorded as an infra failure");
  assert.equal(e.minutes, e.worst_case_minutes, "an unproven stop charges the worst case");
  assert.equal(readCounter(path).campaign_halt.kind, "HALTED", "an unproven stop records campaign_halt");
  assert.throws(() => reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId }), /halt|not an infra\/harness failure/);
});

test("AH pre-work failure: only infra or harness with scenario work not started may finalize without a stop rule", () => {
  for (const failure of [
    { reason: "receptionist", scenarioWorkStarted: false },
    { reason: "infra", scenarioWorkStarted: true },
    { reason: "infra" },
  ]) {
    const path = ahLedger();
    const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
    assert.throws(() => finalizeAhReservation(path, r.reservationId, { status: FAILED_STOP, rule: null, minutes: 0, failure }), /unknown stop rule/, JSON.stringify(failure));
    assert.equal(readCounter(path).history[0].status, IN_PROGRESS, "a refused finalize leaves the entry in progress");
  }
});

test("AH settle without a stop or a failure still holds an uncovered run (no pre-work record)", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAh(path, r.reservationId, { logComplete: false, minutes: 0, failure: null });
  assert.equal(out.recorded, false);
  assert.equal(readCounter(path).history[0].status, IN_PROGRESS);
});

// Coverage finding: a measured overrun is charged in full and halts whatever the coverage outcome.
test("settleAhRun: 8 min measured against a 6.5 min reservation with missing coverage charges 8 min and halts", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 390 });
  assert.equal(readCounter(path).history.find((h) => h.reservation_id === r.reservationId).worst_case_minutes, 6.5);
  const out = settleAh(path, r.reservationId, { logComplete: false, minutes: 8 });
  assert.equal(out.halt, HALTED);
  const state = readCounter(path);
  assert.equal(state.minutes_used, 8, "the measured 8 minutes are charged, not the 6.5 minute worst case and not clamped");
  assert.equal(state.history.find((h) => h.reservation_id === r.reservationId).minutes, 8);
  assert.equal(state.campaign_halt.kind, "HALTED");
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), /halted/i);
});

test("settleAhRun: an overrun on the pre-work failure path (no coverage) is also charged in full and halts", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 390 });
  const fin = settleAh(path, r.reservationId, { logComplete: false, minutes: 8, failure: { reason: "infra", scenarioWorkStarted: false } });
  assert.equal(fin.halt, HALTED);
  const state = readCounter(path);
  assert.equal(state.minutes_used, 8);
  assert.equal(state.campaign_halt.kind, "HALTED");
});

test("settleAhRun: missing coverage without an overrun still holds the reservation at worst case and halts", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 390 });
  const fin = settleAh(path, r.reservationId, { logComplete: false, minutes: 3 });
  assert.equal(fin.halt, HALTED);
  const state = readCounter(path);
  assert.equal(state.minutes_used, 6.5, "held at the worst case, which is at least the measured 3 minutes");
  assert.equal(state.history.find((h) => h.reservation_id === r.reservationId).charged_worst_case, true);
  assert.ok(state.campaign_halt);
});

test("AH stop rule with unproven shutdown or coverage: worst case charged, campaign_halt recorded, stop reason kept", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAh(path, r.reservationId, { stopRule: STOP_RULE_NAMES[0], logComplete: false, minutes: 1 });
  const s = readCounter(path);
  const e = s.history[0];
  assert.equal(e.status, "FAILED-STOP");
  assert.equal(e.stop_rule, STOP_RULE_NAMES[0], "the stop reason is kept");
  assert.equal(e.minutes, e.worst_case_minutes, "the sampled minutes are not charged; the worst case is");
  assert.equal(e.usd, e.worst_case_usd);
  assert.equal(s.campaign_halt.kind, "HALTED", "campaign_halt is persisted in the same locked write");
  assert.match(s.campaign_halt.reason, new RegExp(STOP_RULE_NAMES[0]));
  assert.equal(out.halted, true);
});

test("AH stop rule with proven shutdown and coverage keeps the measured minutes and records no halt", () => {
  const path = ahLedger();
  ahDone(path, { callId: "AH-01", round: 1 });
  const r = reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 });
  settleAh(path, r.reservationId, { stopRule: STOP_RULE_NAMES[0], logComplete: true, minutes: 1, measuredUsd: 0.01, evidence: EV });
  const s = readCounter(path);
  assert.equal(s.history[1].stop_rule, STOP_RULE_NAMES[0]);
  assert.ok(s.history[1].minutes < s.history[1].worst_case_minutes, "the measured minutes are charged");
  assert.equal(s.campaign_halt, undefined);
});

test("unproven shutdown before scenario work (held for review, no stop rule) records campaign_halt with the worst case", () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAh(path, r.reservationId, { logComplete: false, minutes: 0, failure: { reason: "infra", scenarioWorkStarted: false } });
  const s = readCounter(path);
  const e = s.history[0];
  assert.equal(e.held_for_review, true);
  assert.equal(e.minutes, e.worst_case_minutes, "the worst case is charged");
  assert.equal(s.campaign_halt.kind, "HALTED", "campaign_halt is written in the same update");
  assert.equal(s.campaign_halt.reservation_id, r.reservationId);
});

test("provider stop before reservation: persisted as campaign_halt, no call charged; the next invocation refuses (Sol r11 finding 1)", () => {
  const path = ahLedger();
  assert.deepEqual(recordAhProviderStop(path, { rule: "quota" }), { rule: "quota", recorded: true, haltId: readCounter(path).campaign_halt.id });
  assert.equal(readCounter(path).calls, 0, "no call slot is charged for a stop before reservation");
  assert.equal(readCounter(path).campaign_halt.kind, "provider-stop");
  assert.throws(() => reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
  assert.throws(() => reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
  assert.equal(readCounter(path).calls, 0);
});

test("provider stop: an unknown rule is refused and records nothing", () => {
  const path = ahLedger();
  assert.throws(() => recordAhProviderStop(path, { rule: "not-a-rule" }), /unknown stop rule/);
  assert.equal(readCounter(path).campaign_halt, undefined);
});

test("operator clear: needs a real resolution, is documented as the only way to continue, then the next reservation may proceed", () => {
  const path = ahLedger();
  recordAhProviderStop(path, { rule: "rate_limit" });
  assert.throws(() => clearAhCampaignHalt(path, "ok"), /at least 8 characters/);
  assert.throws(() => reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
  assert.deepEqual(clearAhCampaignHalt(path, "owner confirmed the quota reset on the provider console"), { cleared: true, halt: readCounter(path).campaign_halt });
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  assert.equal(r.calls, 1);
});

test("operator clear: with no campaign halt it clears nothing; a halt marker file blocks the clear", () => {
  const path = ahLedger();
  assert.deepEqual(clearAhCampaignHalt(path, "nothing to clear here"), { cleared: false, halt: null });
  recordAhProviderStop(path, { rule: "quota" });
  writeFileSync(haltPathFor(path), "{}\n");
  assert.throws(() => clearAhCampaignHalt(path, "owner confirmed the reset"), /halt marker file present/);
});

test("a finalized call whose measured cost passes the per-call ceiling persists campaign_halt, so the next call is refused", () => {
  const path = ahLedger({ canary: { passed: true }, est_cost_usd: 4 });
  const r = reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 });
  // 1.6 measured is above the US$1.54 per-call ceiling C: the call is charged 1.6 + 0.02 and the campaign halts.
  finalizeAhReservation(path, r.reservationId, { status: DONE, minutes: 1, measuredUsd: 1.6, evidence: EV });
  assert.equal(readCounter(path).campaign_halt.kind, "ceiling-breach");
  assert.throws(() => reserve(path, { callId: "AH-03", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
});

test("a settled call with a missing usage line halts the campaign: the reservation is kept and charged, and only an operator clear resumes", () => {
  const path = ahLedger();
  const canary = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAh(path, canary.reservationId, { logComplete: true, minutes: 0 });
  const state = readCounter(path);
  assert.equal(state.calls, 1, "the reservation is kept and counted");
  assert.equal(state.history[0].status, DONE);
  assert.equal(state.campaign_halt.kind, "usage-missing");
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
  acceptCanary(path, "owner accepts the canary without a usage line for this run");
  clearAhCampaignHalt(path, "owner reviewed the missing usage line and accepts the reserved cost");
  assert.equal(reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }).calls, 2);
});

test("legacy entry with no reconciliation marker refuses (UnreconciledEntry); a ledger that shows it reconciled admits", () => {
  const legacy = ahLedger({ canary: { passed: true }, calls: 1, est_cost_usd: 0.03, history: [{ call: "AH-01", reservation_id: "legacy-1", round: 1, status: DONE, minutes: 0, usd: 0.03, worst_case_usd: 1.56 }] });
  assert.throws(() => reserve(legacy, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), UnreconciledEntry);
  const shown = ahLedger({ canary: { passed: true }, calls: 1, est_cost_usd: 0.03, history: [{ call: "AH-01", reservation_id: "legacy-2", round: 1, status: DONE, minutes: 0, usd: 0.03, worst_case_usd: 1.56, usage_reconciled: true }] });
  assert.equal(reserve(shown, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }).calls, 2);
});

// ---- Sol round 2 (PR #120, findings 1 harness half, 2, 3, 4, 5) --------------------------------------------------------
const seededResolvedHalt = (extra = {}) => ahLedger({
  canary: { passed: true },
  campaign_halt: { kind: "provider-stop", reason: "older provider stop", id: "old-halt", at: "2026-12-18T00:00:00Z" },
  owner_resolution: "owner reviewed the older stop and proceeds",
  owner_resolution_for: "old-halt",
  ...extra,
});

test("F2: a shared reservation needs an enforceable bound; the free TTS model still needs an explicit maxUsd", () => {
  const path = ahLedger({ canary: { passed: true } });
  assert.throws(() => reserveAhSharedCost(path, { kind: "tts-lines", usd: 0.1, contextTokens: CTX }), /maxUsd/);
  assert.throws(() => reserveAhSharedCost(path, { kind: "wren-extra", maxUsd: 0.1, contextTokens: CTX }), /maxTokens/);
  assert.throws(() => reserveAhSharedCost(path, { kind: "wren-extra", maxTokens: 1000, contextTokens: CTX }), /OpenRouter rate/);
  // wren-extra (Opus r1 blocking 1): the bound is the real worst case, max tokens x rate, NEVER clamped; a maxUsd below it refuses.
  // (This replaces the old clamp assertions, which encoded the unsafe behaviour.)
  assert.equal(sharedCostBound({ kind: "wren-extra", maxTokens: 1000, ratePerMillionUsd: 5 }), 0.005);
  assert.equal(sharedCostBound({ kind: "wren-extra", maxTokens: 100000, ratePerMillionUsd: 5 }), 0.5);
  assert.equal(sharedCostBound({ kind: "wren-extra", maxTokens: 100000, ratePerMillionUsd: 5, maxUsd: 0.5 }), 0.5);
  assert.throws(() => sharedCostBound({ kind: "wren-extra", maxTokens: 100000, ratePerMillionUsd: 5, maxUsd: 0.1 }), /exceeds maxUsd/);
  const r = reserveAhSharedCost(path, { kind: "tts-lines", maxUsd: 0.1, contextTokens: CTX });
  assert.equal(r.boundUsd, 0.1, "the caller receives the bound it must enforce on the work");
  assert.equal(readCounter(path).shared_costs[0].bound_usd, 0.1);
});

test("F2: a US$0.10 shared reservation settled at US$8.00 halts (shared-overrun), writes the marker and refuses the next call", () => {
  const path = ahLedger({ canary: { passed: true } });
  const r = reserveAhSharedCost(path, { kind: "tts-lines", maxUsd: 0.1, contextTokens: CTX });
  const out = settleAhSharedCost(path, r.id, { measuredUsd: 8 });
  assert.equal(out.halt, "shared-overrun");
  assert.equal(out.charged, 8, "the measured amount is charged, never clamped");
  const s = readCounter(path);
  assert.equal(s.campaign_halt.kind, "shared-overrun");
  assert.equal(existsSync(haltPathFor(path)), true, "the breach writes the halt marker");
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
  assert.throws(() => clearAhCampaignHalt(path, "owner reviewed the shared overrun"), /halt marker/);
});

test("F2c: an older resolved halt does not hide a settlement that crosses US$6.50; the fresh halt drops the old resolution", () => {
  const sharedPath = seededResolvedHalt({ est_cost_usd: 6.48, shared_costs: [{ id: "sh1", kind: "tts-lines", usd: 0.05, status: IN_PROGRESS }] });
  const out = settleAhSharedCost(sharedPath, "sh1", { measuredUsd: 0.05 });
  assert.equal(out.halt, "stop-and-report");
  let s = readCounter(sharedPath);
  assert.equal(s.campaign_halt.kind, "stop-and-report");
  assert.equal(s.owner_resolution, undefined, "the old resolution is deleted");
  assert.equal(s.superseded_halts.length, 1);
  assert.throws(() => reserve(sharedPath, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
  // The same through a call finalize.
  const callPath = seededResolvedHalt({
    est_cost_usd: 5.0, calls: 1,
    history: [{ call: "AH-02", reservation_id: "res1", status: IN_PROGRESS, round: 1, worst_case_seconds: 360, worst_case_minutes: 6, worst_case_usd: 1.56, shared_reserve_usd: 0.02 }],
  });
  const fin = finalizeAhReservation(callPath, "res1", { status: DONE, minutes: 1, measuredUsd: 1.5, evidence: EV });
  assert.equal(fin.halt, "stop-and-report");
  s = readCounter(callPath);
  assert.equal(s.campaign_halt.kind, "stop-and-report");
  assert.equal(s.owner_resolution, undefined);
  assert.throws(() => reserve(callPath, { callId: "AH-03", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
});

test("F2c: a total above US$7.50 persists a fresh hard-cap halt and writes the marker", () => {
  const path = seededResolvedHalt({ est_cost_usd: 7.45, shared_costs: [{ id: "sh2", kind: "tts-lines", usd: 0.1, status: IN_PROGRESS }] });
  const out = settleAhSharedCost(path, "sh2", { measuredUsd: 0.1 });
  assert.equal(out.halt, "hard-cap-exceeded");
  assert.equal(existsSync(haltPathFor(path)), true);
  assert.equal(readCounter(path).owner_resolution, undefined);
});

test("F3: a resolved old provider halt plus a newly resolved marker still refuses AH-01 until its own --clear-campaign-halt", () => {
  const path = ahLedger();
  recordAhProviderStop(path, { rule: "quota" });
  clearAhCampaignHalt(path, "owner reviewed the first provider stop");
  assert.equal(reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 }).calls, 1, "the cleared halt lets the canary reserve");
  // Reset to an empty ledger holding the cleared halt, then a runner that died before the ledger write leaves only a marker.
  const path2 = ahLedger();
  recordAhProviderStop(path2, { rule: "quota" });
  clearAhCampaignHalt(path2, "owner reviewed the first provider stop");
  assert.equal(writeHaltMarker(path2, { reason: "provider-stop", rule: "rate-limit" }), true);
  resolveHaltMarker(path2, "owner reviewed the marker and recorded it");
  const s = readCounter(path2);
  assert.equal(s.campaign_halt.rule, "rate-limit", "the marker's halt replaced the resolved one");
  assert.equal(s.owner_resolution, undefined, "the prior resolution is deleted");
  assert.throws(() => reserve(path2, { callId: "AH-01", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
  clearAhCampaignHalt(path2, "owner reviewed the second provider stop");
  assert.equal(reserve(path2, { callId: "AH-01", round: 1, worstCaseSeconds: 360 }).calls, 1);
});

test("F3: a resolution bound to an older halt is not current for a newer halt", () => {
  const path = seededResolvedHalt({ campaign_halt: { kind: "stop-and-report", reason: "newer", id: "new-halt", at: "2026-12-18T01:00:00Z" } });
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
  assert.equal(summarizeAhLedger(path).halted, true);
});

test("F4: a halt marker written after the reservation stops the token mint and Connect; the durable check also sees a ledger halt", async () => {
  const path = ahLedger();
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  assert.equal(durableHaltReason(path), null);
  assert.equal(writeHaltMarker(path, { reason: "provider-stop", rule: "quota", by: "another runner" }), true);
  const calls = [];
  await assert.rejects(dispatchGuarded({
    stopped: () => false,
    durableHalt: () => durableHaltReason(path),
    mint: async () => { calls.push("mint"); return "t"; },
    fillUrl: async () => calls.push("url"),
    fillToken: async () => calls.push("token"),
    click: async () => calls.push("click"),
  }), /halt marker present/);
  assert.deepEqual(calls, [], "no mint and no Connect");
  // The reservation is finalized as not dispatched (a pre-work failure, no scenario work).
  const fin = settleAhRun(path, r.reservationId, { logComplete: true, minutes: 0, failure: { reason: "infra", scenarioWorkStarted: false }, measuredUsd: null, evidence: null });
  assert.equal(fin.recorded, true);
  assert.equal(readCounter(path).history[0].scenario_work_started, false);
  // A ledger campaign_halt written after the reservation is seen too, but a resolved one is not.
  const p2 = ahLedger();
  reserve(p2, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const st = readCounter(p2);
  writeFileSync(p2, JSON.stringify({ ...st, campaign_halt: { kind: "provider-stop", id: "h1", at: "x" } }));
  assert.match(durableHaltReason(p2), /campaign_halt/);
  writeFileSync(p2, JSON.stringify({ ...st, campaign_halt: { kind: "provider-stop", id: "h1", at: "x" }, owner_resolution: "owner reviewed it all", owner_resolution_for: "h1" }));
  assert.equal(durableHaltReason(p2), null);
});

test("F5: AH-01 settled at US$1.60 does not pass the canary; AH-02 stays refused after the halt is cleared until --accept-canary", () => {
  const path = ahLedger();
  const { out } = runCall(path, { callId: "AH-01", measuredUsd: 1.6 });
  assert.equal(out.halt, "ceiling-breach");
  const s = readCounter(path);
  assert.equal(s.canary.passed, false);
  assert.equal(existsSync(haltPathFor(path)), true, "the breach marker is written");
  resolveHaltMarker(path, "owner reviewed the ceiling breach marker");
  clearAhCampaignHalt(path, "owner reviewed the ceiling breach and proceeds");
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CanaryRequired);
  acceptCanary(path, "owner accepts the canary after Council review");
  assert.equal(reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }).calls, 2);
});

test("F5: a breach that coincides with an overrun still writes the breach marker", () => {
  const path = ahLedger({ canary: { passed: true } });
  const r = reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 });
  const out = settleAhRun(path, r.reservationId, { logComplete: true, minutes: 99, measuredUsd: 1.6, evidence: EV });
  assert.equal(out.halt, HALTED, "the overrun stays the primary halt");
  assert.equal(existsSync(haltPathFor(path)), true, "the breach marker is written anyway");
  assert.equal(JSON.parse(readFileSync(haltPathFor(path), "utf8")).reason, "ceiling-breach");
});

// Builds the canary evidence the way run-call does: through the watcher, measuredCallUsd and summarizeUsageEvidence.
const R1 = "acc-ah-r1";
const BUDGET_LINE = `2026-12-18 05:00:00,000 - INFO receptionist.spend - call budget: room=${R1} guard=on ceiling_usd=1.54 reserve_usd=0.147456 context_trigger_tokens=10000 context_cap_tokens=16384 max_output_tokens=2048 model_context_tokens=131072 max_turns=40 max_call_s=630`;
const turnLine = (n, { prompt = 1000, cum = 0.01, eventUsd = 0.01, audio = 1000, out = 100 } = {}) => `2026-12-18 05:00:0${n % 10},000 - INFO receptionist.spend - call usage turn: room=${R1} n=${n} gen=${n} prompt=${prompt} in_audio=${audio} in_text=0 in_cached=0 in_other=0 out_audio=${out} out_text=0 out_other=0 out_reasoning=0 event_usd=${eventUsd} cum_usd=${cum}`;
const finalLine = ({ llmIn = 1000, llmOut = 100, guard = 0.01, gens = 1 } = {}) => `2026-12-18 05:01:00,000 - INFO receptionist.usage - call usage: room=${R1} provider=gemini-live model=m duration_s=60.00 replies=1 llm_in=${llmIn} llm_in_audio=${llmIn} llm_in_text=0 llm_out=${llmOut} errors=none guard_cum_usd=${guard} guard_events=1 generations=${gens} unmetered_generations=0 unarmed_usage=0 max_prompt=1000`;
const watcherFrom = (lines) => { const w = createCallUsageWatcher(); w.bindRoom(R1); for (const l of lines) w.record(l); return w; };
const canaryFromWatcher = (path, w, minutes = 5) => {
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const evd = w.evidence;
  const measuredUsd = measuredCallUsd(evd, minutes);
  const out = settleAhRun(path, r.reservationId, { logComplete: true, minutes, measuredUsd, partialUsd: partialCallUsd(evd), evidence: summarizeUsageEvidence(evd) });
  return { out, measuredUsd };
};

test("F1 (harness, Opus r1 blocking 2): zero-token evidence with minutes > 0 does NOT pass the canary, even though measuredUsd > 0 via the minute floor", () => {
  const zero = watcherFrom([BUDGET_LINE, turnLine(1, { prompt: 0, cum: 0, eventUsd: 0, audio: 0, out: 0 }), finalLine({ llmIn: 0, llmOut: 0, guard: 0 })]);
  const path = ahLedger();
  const { out, measuredUsd } = canaryFromWatcher(path, zero);
  assert.ok(measuredUsd > 0, "the minute floor makes measuredUsd positive (the old vacuous check)");
  assert.equal(zero.evidence.harnessCum, 0);
  assert.equal(readCounter(path).canary.passed, false);
  assert.equal(readCounter(path).canary.rerun_pending, false);
  assert.equal(out.halt, "canary-failed");
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
  // Each token-based leg is needed on its own.
  const legs = {
    "no positive harness turn cost": [BUDGET_LINE, turnLine(1, { prompt: 0, cum: 0, eventUsd: 0, audio: 0, out: 0 }), finalLine()],
    "no final token cost and no guard total": [BUDGET_LINE, turnLine(1), finalLine({ llmIn: 0, llmOut: 0, guard: 0 })],
    "no positive llm_in": [BUDGET_LINE, turnLine(1), finalLine({ llmIn: 0, llmOut: 100 })],
    "no budget line": [turnLine(1), finalLine()],
    "no generation": [BUDGET_LINE, turnLine(1), finalLine({ gens: 0 })],
  };
  for (const [name, lines] of Object.entries(legs)) {
    const p = ahLedger();
    canaryFromWatcher(p, watcherFrom(lines));
    assert.equal(readCounter(p).canary.passed, false, name);
  }
  const ok = ahLedger();
  canaryFromWatcher(ok, watcherFrom([BUDGET_LINE, turnLine(1), finalLine()]));
  assert.equal(readCounter(ok).canary.passed, true, "positive token evidence passes");
});

// ---- Opus r1 (PR #120 at 5a2d6c8) ---------------------------------------------------------------------------------------
test("Opus r1 blocking 1: wren-extra is reserved at tokens x rate and refused (never clamped) when above maxUsd; shared work keeps the breach margin", () => {
  const path = ahLedger({ canary: { passed: true }, est_cost_usd: 6.4 });
  // 200k tokens x 10 = US$2.00 worst case: the old code admitted US$0.02; now it is refused.
  assert.throws(() => reserveAhSharedCost(path, { kind: "wren-extra", maxUsd: 0.02, maxTokens: 200000, ratePerMillionUsd: 10, contextTokens: CTX }), /exceeds maxUsd/);
  assert.throws(() => reserveAhSharedCost(path, { kind: "wren-extra", maxTokens: 200000, ratePerMillionUsd: 10, contextTokens: CTX }), CampaignHardStop);
  assert.equal(readCounter(path).shared_costs, undefined, "nothing reserved");
  // est + bound + A <= 7.50 and est + bound < 6.50 are both required.
  const p3 = ahLedger({ canary: { passed: true }, est_cost_usd: 6.0 });
  assert.throws(() => reserveAhSharedCost(p3, { kind: "tts-lines", maxUsd: 0.6, contextTokens: CTX }), CampaignStopAndReport, "est + bound = 6.6 is not < 6.50");
  const p5 = ahLedger({ canary: { passed: true }, est_cost_usd: 6.2 });
  assert.throws(() => reserveAhSharedCost(p5, { kind: "tts-lines", maxUsd: 0.5, contextTokens: CTX }), CampaignHardStop, "6.7 + A = 7.54 > 7.50");
  const p6 = ahLedger({ canary: { passed: true }, est_cost_usd: 6.0 });
  assert.equal(reserveAhSharedCost(p6, { kind: "tts-lines", maxUsd: 0.4, contextTokens: CTX }).boundUsd, 0.4, "6.4 < 6.50 and 6.4 + A <= 7.50");
  const p4 = ahLedger({ canary: { passed: true }, est_cost_usd: 5.0 });
  const r = reserveAhSharedCost(p4, { kind: "wren-extra", maxTokens: 100000, ratePerMillionUsd: 5, contextTokens: CTX });
  assert.equal(r.boundUsd, 0.5, "reserved at the full product");
});

test("Opus r1 blocking 3: no final line charges max(R, turn sums) plus shared, halts ceiling-breach and writes the marker", () => {
  const path = ahLedger();
  const w = watcherFrom([BUDGET_LINE, turnLine(1, { cum: 1.2, eventUsd: 1.2, audio: 100000, out: 100000 }), turnLine(2, { cum: 2.3, eventUsd: 1.1, audio: 100000, out: 100000 })]);
  const evd = w.evidence;
  assert.equal(measuredCallUsd(evd, 5), null, "no final line");
  assert.ok(evd.harnessCum > 1.56, "the harness turn sum is above R");
  const r = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAhRun(path, r.reservationId, { logComplete: true, minutes: 5, measuredUsd: null, partialUsd: partialCallUsd(evd), evidence: summarizeUsageEvidence(evd) });
  const s = readCounter(path);
  const charged = roundUsd(Math.max(evd.harnessCum, evd.workerCum) + (reservedCallUsd() - AH_SPEND.perCallCeilingUsd));
  assert.equal(s.est_cost_usd, charged, "charged the partial evidence plus shared, not R");
  assert.ok(s.est_cost_usd > 1.56);
  assert.equal(out.halt, "ceiling-breach");
  assert.equal(JSON.parse(readFileSync(haltPathFor(path), "utf8")).reason, "ceiling-breach");
  assert.ok(s.campaign_halt.also.includes("usage-missing"), "the other cause is recorded too");
  // Unproven coverage (logComplete false): same.
  const p2 = ahLedger();
  const r2 = reserve(p2, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out2 = settleAhRun(p2, r2.reservationId, { logComplete: false, minutes: 5, measuredUsd: measuredCallUsd(evd, 5), partialUsd: partialCallUsd(evd), evidence: summarizeUsageEvidence(evd) });
  assert.ok(readCounter(p2).est_cost_usd > 1.56);
  assert.equal(existsSync(haltPathFor(p2)), true);
  assert.ok(out2.halted);
  // Pre-work, usage-missing: also charged the partial and breach-halted.
  const p3 = ahLedger();
  const r3 = reserve(p3, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAhRun(p3, r3.reservationId, { logComplete: true, minutes: 0, failure: { reason: "infra", scenarioWorkStarted: false }, measuredUsd: null, partialUsd: partialCallUsd(evd), evidence: summarizeUsageEvidence(evd) });
  assert.ok(readCounter(p3).est_cost_usd > 1.56);
  assert.equal(readCounter(p3).campaign_halt.kind, "ceiling-breach");
  // Small partial: still R.
  const p4 = ahLedger();
  const r4 = reserve(p4, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAhRun(p4, r4.reservationId, { logComplete: true, minutes: 5, measuredUsd: null, partialUsd: 0.2, evidence: null });
  assert.equal(readCounter(p4).est_cost_usd, 1.56);
  // The worker stop's total is a candidate of measuredCallUsd.
  assert.equal(measuredCallUsd(ev({ llmIn: 0, llmOut: 0 }, { workerStop: { reason: "spend-ceiling", cumUsd: 1.7 } })), 1.7);
});

test("Opus r1 blocking 4: resolving an older breach marker never releases a newer provider stop; each needs its own clear", () => {
  const path = ahLedger({ canary: { passed: true } });
  const r = reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 });
  settleAhRun(path, r.reservationId, { logComplete: true, minutes: 1, measuredUsd: 1.6, evidence: EV });
  assert.equal(readCounter(path).campaign_halt.kind, "ceiling-breach");
  // A run started during the halt sees a provider stop; its marker is kept as a sidecar behind the breach marker.
  assert.equal(writeHaltMarker(path, { reason: "provider-stop", rule: "quota" }), true);
  recordAhProviderStop(path, { rule: "quota" });
  let s = readCounter(path);
  assert.equal(s.campaign_halt.kind, "provider-stop");
  assert.equal(s.pending_halts.length, 1, "the unresolved breach halt is kept, not dropped");
  resolveHaltMarker(path, "owner reviewed the breach and the stop markers");
  clearAhCampaignHalt(path, "owner reviewed the provider stop only");
  assert.throws(() => reserve(path, { callId: "AH-03", round: 1, worstCaseSeconds: 360 }), CampaignHalted, "the breach is still unresolved");
  s = readCounter(path);
  assert.equal(s.campaign_halt.kind, "ceiling-breach");
  assert.notEqual(durableHaltReason(path), null);
  clearAhCampaignHalt(path, "owner reviewed the ceiling breach as well");
  assert.equal(reserve(path, { callId: "AH-03", round: 1, worstCaseSeconds: 360 }).calls, 2);
});

test("Opus r1 halts: a clear naming another halt id is refused; a second marker stop is kept as a sidecar and resolved with the first", () => {
  const path = ahLedger({ canary: { passed: true } });
  recordAhProviderStop(path, { rule: "quota" });
  assert.throws(() => clearAhCampaignHalt(path, "owner reviewed this stop", { haltId: "some-other-id" }), /not some-other-id/);
  const p2 = ahLedger({ canary: { passed: true } });
  assert.equal(writeHaltMarker(p2, { reason: "ceiling-breach" }), true);
  assert.equal(writeHaltMarker(p2, { reason: "provider-stop", rule: "rate-limit" }), true, "the second stop is not dropped");
  resolveHaltMarker(p2, "owner reviewed both markers");
  const s = readCounter(p2);
  assert.equal(s.campaign_halt.kind, "ceiling-breach");
  assert.deepEqual(s.pending_halts.map((h) => h.kind), ["provider-stop"]);
  const first = clearAhCampaignHalt(p2, "owner reviewed the breach marker");
  assert.equal(first.promoted.kind, "provider-stop");
  assert.throws(() => reserve(p2, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
  clearAhCampaignHalt(p2, "owner reviewed the rate limit stop");
  assert.equal(reserve(p2, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }).calls, 1);
});

test("Opus r1 polish: acceptCanary promotes an unresolved stop that the canary-failed halt displaced instead of releasing it", () => {
  const p2 = ahLedger();
  const r = reserve(p2, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  recordAhProviderStop(p2, { rule: "quota" }); // another process records a stop while the canary is in progress
  settleAhRun(p2, r.reservationId, { logComplete: true, minutes: 1, measuredUsd: 0.01, evidence: { ...EV, llmIn: 0 } });
  let s = readCounter(p2);
  assert.equal(s.campaign_halt.kind, "canary-failed");
  assert.equal(s.pending_halts[0].kind, "provider-stop");
  acceptCanary(p2, "owner accepts the canary after Council review");
  s = readCounter(p2);
  assert.equal(s.campaign_halt.kind, "provider-stop", "the unresolved stop survives the acceptance");
  assert.throws(() => reserve(p2, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
});

test("Opus r1 polish: every applicable halt cause is recorded (also), including a 6.50 crossing behind another primary halt", () => {
  const path = ahLedger({ canary: { passed: true }, est_cost_usd: 5.0, calls: 1,
    history: [{ call: "AH-02", reservation_id: "res1", status: IN_PROGRESS, round: 1, worst_case_seconds: 360, worst_case_minutes: 6, worst_case_usd: 1.56, shared_reserve_usd: 0.02 }] });
  const out = finalizeAhReservation(path, "res1", { status: DONE, minutes: 1, measuredUsd: 1.6, evidence: EV, spendStop: "spend-ceiling" });
  assert.equal(out.halt, "ceiling-breach");
  assert.deepEqual(readCounter(path).campaign_halt.also, ["spend-stop", "stop-and-report"]);
});

test("Opus r1 polish: settling a shared cost without a measured value is refused and leaves the reservation open", () => {
  const path = ahLedger({ canary: { passed: true } });
  const r = reserveAhSharedCost(path, { kind: "tts-lines", maxUsd: 0.1, contextTokens: CTX });
  assert.throws(() => settleAhSharedCost(path, r.id), /measured cost/);
  assert.equal(readCounter(path).shared_costs[0].status, IN_PROGRESS);
  assert.equal(settleAhSharedCost(path, r.id, { measuredUsd: 0.05 }).charged, 0.05);
});

test("Opus r1 polish: recordAhProviderStop is retried 3 times, 250 ms apart", async () => {
  const path = ahLedger();
  const waits = [];
  const lock = `${path}.lock`;
  writeFileSync(lock, "x"); // a held lock makes an attempt throw
  let n = 0;
  const sleep = async (ms) => { waits.push(ms); n += 1; if (n === 2) unlinkSync(lock); };
  const res = await recordAhProviderStopRetrying(path, { rule: "quota" }, { sleep });
  assert.equal(res.recorded, true);
  assert.deepEqual(waits, [250, 250]);
  const p2 = ahLedger();
  writeFileSync(`${p2}.lock`, "x");
  await assert.rejects(recordAhProviderStopRetrying(p2, { rule: "quota" }, { sleep: async () => {} }));
});


test("a call that ended with unmetered generations halts for review (usage-missing) and cannot pass the canary", () => {
  const path = ahLedger();
  const canary = reserve(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = finalizeAhReservation(path, canary.reservationId, { status: DONE, minutes: 1, measuredUsd: 0.3, evidence: { ...EV, unmeteredGenerations: 1 } });
  assert.equal(out.halt, "usage-missing");
  const s = readCounter(path);
  assert.notEqual(s.canary?.passed, true, "unmetered generations never pass the canary");
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
});

// ---- Opus r2 harness polish (caps and halts lenses).
test("Opus r2 caps 1: a final line without numeric unmetered_generations or unarmed_usage is missing evidence (stale worker image)", () => {
  const stale = finalLine().replace(" unmetered_generations=0", "").replace(" unarmed_usage=0", "");
  assert.ok(!stale.includes("unmetered_generations"));
  const w = watcherFrom([BUDGET_LINE, turnLine(1), stale]);
  assert.equal(parseCallUsageLine(stale).unmeteredGenerations, null);
  assert.equal(measuredCallUsd(w.evidence, 5), null, "no measured usage from a stale image");
  // Either field missing alone is enough.
  assert.equal(measuredCallUsd(watcherFrom([BUDGET_LINE, turnLine(1), finalLine().replace(" unarmed_usage=0", "")]).evidence, 5), null);
  assert.equal(measuredCallUsd(watcherFrom([BUDGET_LINE, turnLine(1), finalLine().replace(" unmetered_generations=0", "")]).evidence, 5), null);
  assert.notEqual(measuredCallUsd(watcherFrom([BUDGET_LINE, turnLine(1), finalLine()]).evidence, 5), null, "a current line is measured");
  // Through the ledger: charged max(R, partial) with a usage-missing halt, and the canary cannot pass.
  const path = ahLedger();
  const { out } = canaryFromWatcher(path, w);
  const s = readCounter(path);
  assert.equal(out.halt, "usage-missing");
  assert.equal(s.history[0].usage_missing, true);
  assert.equal(s.canary.passed, false);
  assert.equal(s.est_cost_usd, reservedCallUsd());
});

test("Opus r2 caps 2: the coverage-unproven path records a ceiling breach and the 6.50 crossing, with an also list", () => {
  // A partial above C, coverage unproven (logComplete false, no stop rule).
  const p1 = ahLedger();
  const r1 = reserve(p1, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out1 = settleAhRun(p1, r1.reservationId, { logComplete: false, minutes: 5, partialUsd: 1.8 });
  const s1 = readCounter(p1);
  assert.equal(s1.campaign_halt.kind, HALTED, "the unproven halt stays primary");
  assert.deepEqual(s1.campaign_halt.also, ["ceiling-breach"]);
  assert.equal(s1.history[0].partial_usd, 1.8);
  assert.equal(s1.est_cost_usd, roundUsd(1.8 + (reservedCallUsd() - AH_SPEND.perCallCeilingUsd)));
  assert.equal(out1.recorded, false);
  assert.equal(existsSync(haltPathFor(p1)), true, "the finalize-failed marker is written");
  // A partial under C adds no ceiling-breach.
  const p2 = ahLedger();
  const r2 = reserve(p2, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAhRun(p2, r2.reservationId, { logComplete: false, minutes: 5, partialUsd: 0.5 });
  assert.equal(readCounter(p2).campaign_halt.also, undefined);
  // A new total at 6.50 or above adds the stop-and-report crossing; above 7.50 the hard-cap one.
  const p3 = ahLedger({ canary: { passed: true }, est_cost_usd: 4.9 });
  const r3 = reserve(p3, { callId: "AH-02", round: 1, worstCaseSeconds: 360 });
  settleAhRun(p3, r3.reservationId, { logComplete: false, minutes: 5, partialUsd: 1.6 });
  const h3 = readCounter(p3).campaign_halt;
  assert.equal(h3.kind, HALTED);
  assert.deepEqual(h3.also, ["ceiling-breach", "stop-and-report"]);
  const p4 = ahLedger({ canary: { passed: true }, est_cost_usd: 4.9 });
  const r4 = reserve(p4, { callId: "AH-02", round: 1, worstCaseSeconds: 360 });
  settleAhRun(p4, r4.reservationId, { logComplete: false, minutes: 5, partialUsd: 3.2 });
  assert.deepEqual(readCounter(p4).campaign_halt.also, ["ceiling-breach", "hard-cap-exceeded"]);
});

test("Opus r2 halts 3: a sidecar alone is a halt gate; resolve folds it in, even with no main marker, and re-scans after the rename", () => {
  const path = ahLedger({ canary: { passed: true } });
  const side = `${haltPathFor(path)}.extra-aaaa`;
  writeFileSync(side, JSON.stringify({ reason: "provider-stop", rule: "quota" }) + "\n");
  assert.equal(existsSync(haltPathFor(path)), false);
  assert.equal(durableHaltReason(path), "halt marker present", "a sidecar alone refuses");
  assert.throws(() => reserve(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
  assert.throws(() => clearAhCampaignHalt(path, "owner reviewed it all"), /halt marker file present/);
  const res = resolveHaltMarker(path, "owner reviewed the orphaned sidecar");
  assert.equal(res.resolved, true);
  assert.equal(existsSync(side), false, "the sidecar is renamed away");
  const s = readCounter(path);
  assert.equal(s.campaign_halt.kind, "provider-stop");
  assert.equal(s.halt_marker_history.length, 1);
  // Marker plus sidecar from two stops: both are folded in (the re-scan after the rename covers a late sidecar).
  const p2 = ahLedger({ canary: { passed: true } });
  writeHaltMarker(p2, { reason: "provider-stop", rule: "quota" });
  const orig = haltPathFor(p2);
  // A second stop that hit EEXIST on the marker leaves a sidecar; both are resolved in one run.
  const late = `${orig}.extra-late`;
  writeFileSync(late, JSON.stringify({ reason: "provider-stop", rule: "rate-limit" }) + "\n");
  resolveHaltMarker(p2, "owner reviewed both stops here");
  assert.equal(existsSync(late), false);
  assert.equal(existsSync(orig), false);
  const s2 = readCounter(p2);
  assert.equal(s2.halt_marker_history.length, 2);
  assert.equal(s2.pending_halts.length, 1);
});

test("Opus r2 halts 4: an empty or corrupt marker or sidecar is resolvable as an 'unreadable marker' halt, raw bytes kept", () => {
  const path = ahLedger({ canary: { passed: true } });
  writeFileSync(haltPathFor(path), "");
  writeFileSync(`${haltPathFor(path)}.extra-bad`, "{not json");
  const res = resolveHaltMarker(path, "owner reviewed the broken markers");
  assert.equal(res.resolved, true);
  const s = readCounter(path);
  assert.equal(s.campaign_halt.kind, "unreadable marker");
  assert.equal((s.pending_halts ?? []).length, 0, "the same unreadable kind is not queued twice");
  assert.equal(s.halt_marker_history.length, 2);
  assert.equal(s.halt_marker_history[0].raw, "");
  assert.equal(s.halt_marker_history[1].raw, "{not json");
  assert.equal(existsSync(haltPathFor(path)), false);
  assert.equal(durableHaltReason(path), "campaign_halt unreadable marker present", "the ledger halt still needs its own clear");
  clearAhCampaignHalt(path, "owner reviewed the unreadable markers");
  assert.equal(durableHaltReason(path), null);
});

test("Opus r2 halts 5: promotion keeps the queued halt's id, so --halt-id from the ledger stays valid; the summary lists the ids", () => {
  const path = ahLedger({ canary: { passed: true } });
  recordAhProviderStop(path, { rule: "quota" });
  writeHaltMarker(path, { reason: "provider-stop", rule: "rate-limit" });
  resolveHaltMarker(path, "owner reviewed the marker stop");
  const before = readCounter(path);
  const [pending] = before.pending_halts;
  const first = before.campaign_halt.id;
  const sum = summarizeAhLedger(path);
  assert.deepEqual(sum.campaign_halt_brief, { id: first, kind: "provider-stop", rule: "quota" });
  assert.deepEqual(sum.pending_halt_list, [{ id: pending.id, kind: "provider-stop", rule: "rate-limit" }]);
  const cleared = clearAhCampaignHalt(path, "owner reviewed stop number one", { haltId: first });
  assert.equal(cleared.promoted.id, pending.id, "the promoted halt keeps its id");
  assert.equal(readCounter(path).campaign_halt.id, pending.id);
  assert.throws(() => clearAhCampaignHalt(path, "owner reviewed stop number two", { haltId: first }), /not/);
  assert.equal(clearAhCampaignHalt(path, "owner reviewed stop number two", { haltId: pending.id }).cleared, true);
  assert.equal(durableHaltReason(path), null);
});

test("Opus r3 halts 1: the provider-stop steps name --resolve-halt-marker before the clear; the clear is refused until the marker is resolved", () => {
  const path = ahLedger({ canary: { passed: true } });
  writeHaltMarker(path, { reason: "provider-stop", rule: "quota" });
  const { haltId } = recordAhProviderStop(path, { rule: "quota" });
  const steps = haltClearSteps(haltId);
  assert.ok(steps.indexOf("--resolve-halt-marker") < steps.indexOf("--clear-campaign-halt"), steps);
  assert.match(steps, new RegExp(`--clear-campaign-halt "<note>" --halt-id ${haltId}$`));
  assert.throws(() => clearAhCampaignHalt(path, "owner reviewed this stop", { haltId }), /resolve it with --resolve-halt-marker first/);
  resolveHaltMarker(path, "owner reviewed the marker stop");
  assert.equal(clearAhCampaignHalt(path, "owner reviewed this stop", { haltId }).cleared, true, "the printed order works");
});

test("Opus r3 halts 3: a legacy campaign_halt without an id gets a stable id persisted on first read; --halt-id with that id clears it", () => {
  const legacyHalt = { kind: "provider-stop", reason: "legacy stop", rule: "quota", at: "2026-12-01T00:00:00.000Z" };
  const path = ahLedger({ canary: { passed: true }, campaign_halt: legacyHalt });
  assert.equal(assignLegacyHaltIds(path), true);
  const id = readCounter(path).campaign_halt.id;
  assert.equal(typeof id, "string");
  assert.equal(summarizeAhLedger(path).campaign_halt_brief.id, id, "the summary (show-halts) prints the persisted id");
  assert.equal(assignLegacyHaltIds(path), false, "a second read changes nothing");
  assert.throws(() => clearAhCampaignHalt(path, "owner reviewed the legacy stop", { haltId: "guessed-id" }), new RegExp(`the current halt is ${id}, not guessed-id`));
  assert.equal(clearAhCampaignHalt(path, "owner reviewed the legacy stop", { haltId: id }).cleared, true);
  // A refused --halt-id on a legacy halt also persists the id, so the next attempt names the same one.
  const p2 = ahLedger({ canary: { passed: true }, campaign_halt: legacyHalt });
  assert.throws(() => clearAhCampaignHalt(p2, "owner reviewed the legacy stop", { haltId: "first-try" }), /refusing to clear/);
  const persisted = readCounter(p2).campaign_halt.id;
  assert.equal(typeof persisted, "string");
  assert.equal(clearAhCampaignHalt(p2, "owner reviewed the legacy stop", { haltId: persisted }).cleared, true);
});

test("Opus r3 halts 4: clear and accept-canary re-check the halt marker inside the lock, not only before it", () => {
  const path = ahLedger({ canary: { passed: false, rounds: 1 } });
  recordAhProviderStop(path, { rule: "quota" });
  const before = readFileSync(path, "utf8");
  let fired = false;
  ahLedgerHooks.afterLock = (p) => { fired = true; writeHaltMarker(p, { reason: "ceiling-breach" }); };
  try {
    assert.throws(() => clearAhCampaignHalt(path, "owner reviewed this stop"), /halt marker file present/);
  } finally { ahLedgerHooks.afterLock = null; }
  assert.equal(fired, true, "the marker was written while the lock was held");
  assert.equal(readFileSync(path, "utf8"), before, "the refused clear leaves the ledger unchanged");
  unlinkSync(haltPathFor(path));
  fired = false;
  ahLedgerHooks.afterLock = (p) => { fired = true; writeHaltMarker(p, { reason: "ceiling-breach" }); };
  try {
    assert.throws(() => acceptCanary(path, "owner accepts the canary note"), /halt marker file present/);
  } finally { ahLedgerHooks.afterLock = null; }
  assert.equal(fired, true, "accept-canary also re-checks inside the lock");
  assert.equal(readFileSync(path, "utf8"), before, "the refused accept leaves the ledger unchanged");
});
