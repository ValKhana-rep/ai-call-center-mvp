// Hermetic tests: acc-ah-protocol ledger (34 dispatches = 32 protocol + 2 re-runs, sub-cap 8, 300 minutes, US$6.50 / US$7.50, worst-case refusal, FAILED-STOP, re-run rules),
// the archived acc-voice-phase1 ledger, per-scenario call caps, and the call-relative T+ clock. No network, no browser.
import { test, mock } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, appendFileSync, readFileSync, existsSync, unlinkSync, renameSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  reserveAhCall, finalizeAhReservation, settleAhRun, summarizeAhLedger, ahWorstCase, assertAhLedgerShape,
  CampaignStopAndReport, CampaignHardStop, RoundSubCapReached, CallCapReached,
  reserveCallRecord, readCounter, haltPathFor, FAILED_STOP, DONE, IN_PROGRESS, HALTED, CampaignHalted,
  recordAhProviderStop, clearAhCampaignHalt, recordAhMeasuredBound, NoMeasuredBound, reconcileAhUsage, haltAhUsageMissing,
} from "../lib/counter.mjs";
import { parseCallUsageLine, measuredCallUsd, createCallUsageWatcher } from "../lib/usage.mjs";
import { AH_CAMPAIGN, LEGACY_CAMPAIGN_ID } from "../lib/campaigns.mjs";
import { armHardClose, hardCloseBrowser, createBrowserShutdown, startTeardownNow, SHUTDOWN_GRACE } from "../lib/teardown.mjs";
import { gateBeforeMint, dispatchGuarded } from "../lib/gate.mjs";
import { EventEmitter } from "node:events";
import { STOP_RULE_NAMES, createLogTail, createCallLogWatcher, createStopWatcher, createMultiWatcher, waitForCallLog } from "../lib/stoprules.mjs";
import { createContainerLogReader } from "../lib/container-log.mjs";
import { makeRedactor } from "../lib/redact.mjs";
import { loadScenario, maxCallSecondsRange } from "../lib/scenario.mjs";
import { formatT, createCallClock, T_FORMAT } from "../lib/callclock.mjs";

// Ledger tests model settled calls with no usage deviation: each finalized entry is reconciled to its own charge, so the
// Sol r11 / Hydrogen r2 refusal (an unreconciled finalized entry) only fires in the tests that build that state on purpose.
const reconcileOwn = (path) => {
  for (const h of readCounter(path).history) {
    if (h && h.status !== IN_PROGRESS && h.usage_reconciled !== true) reconcileAhUsage(path, h.reservation_id, { measuredUsd: h.usd ?? 0 });
  }
};
const canaryUnreconciled = (path) => {
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  finalizeAhReservation(path, r.reservationId, { status: DONE, minutes: 0 });
  return r;
};
const finalizeAh = (path, id, opts) => { const r = finalizeAhReservation(path, id, opts); reconcileOwn(path); return r; };
const settleAh = (path, id, opts) => { const r = settleAhRun(path, id, opts); reconcileOwn(path); return r; };
const dir = () => mkdtempSync(join(tmpdir(), "ah-ledger-"));
const ahLedger = (extra = {}) => {
  const path = join(dir(), "call-counter.json");
  const state = { campaign: AH_CAMPAIGN.id, cap: AH_CAMPAIGN.hardCalls, calls: 0, history: [], minutes_used: 0, est_cost_usd: 0, ...extra };
  writeFileSync(path, JSON.stringify(state, null, 2) + "\n");
  return path;
};
const legacyLedger = () => {
  const path = join(dir(), "call-counter.json");
  const history = [{ call: "call1", reservation_id: "r0", reserved_at: "2026-11-18T00:00:00Z", status: DONE, finished_at: "2026-11-18T00:05:00Z" }];
  writeFileSync(path, JSON.stringify({ cap: 8, calls: 1, history }, null, 2) + "\n");
  return path;
};
// Reserve, then finalize DONE with the given measured minutes (default 0). Returns the reservation.
const runOne = (path, { callId = "AH-01", round = 1, seconds = 360, minutes = 0 } = {}) => {
  const r = reserveAhCall(path, { callId, round, worstCaseSeconds: seconds });
  finalizeAh(path, r.reservationId, { status: DONE, minutes });
  // The canary is followed by a zero measured bound (Sol r11 finding 2), so later reservations are not refused for lack of one.
  // A zero bound adds no charge: the planning rate and every earlier expectation stay unchanged.
  if (callId === "AH-01") recordAhMeasuredBound(path, r.reservationId, { callId, usd: 0, reservedMinutes: seconds / 60 + 0.5 });
  return r;
};
// Finalize a reservation as FAILED-STOP with a failure reason (the re-run eligibility record).
const failAh = (path, r, failure) => finalizeAh(path, r.reservationId, { status: FAILED_STOP, rule: STOP_RULE_NAMES[0], minutes: 0, failure });

test("AH worst case: a 6 minute cap costs 0.138 at the spike planning rate (US$0.023 per Gemini-active minute)", () => {
  const w = ahWorstCase({ worstCaseSeconds: 360 });
  assert.equal(w.minutes, 6);
  assert.equal(w.usd, 0.138);
  assert.equal(ahWorstCase({ worstCaseSeconds: 600, extraUsd: 0.05 }).usd, 0.28);
  assert.equal(AH_CAMPAIGN.usdPerActiveMinute, 0.023);
  // 300 minutes at 0.023 is 6.90, under the 7.50 hard stop (owner ruling 2026-12-18).
  assert.ok(300 * AH_CAMPAIGN.usdPerActiveMinute < AH_CAMPAIGN.hardStopUsd);
});

test("AH budget rulings 2026-12-18: US$6.50 stop-and-report, US$7.50 hard stop, 300 minutes, 32 protocol + 2 re-runs = 34", () => {
  assert.equal(AH_CAMPAIGN.stopAndReportUsd, 6.5);
  assert.equal(AH_CAMPAIGN.hardStopUsd, 7.5);
  assert.equal(AH_CAMPAIGN.geminiMinutesCap, 300);
  assert.equal(AH_CAMPAIGN.protocolCalls, 32);
  assert.equal(AH_CAMPAIGN.rerunReserve, 2);
  assert.equal(AH_CAMPAIGN.hardCalls, 34, "34 is the absolute maximum dispatches, failed stops included");
  assert.equal(AH_CAMPAIGN.roundSubCap, 8);
  assert.equal(AH_CAMPAIGN.usdPerActiveMinute, 0.023, "worst-case reservation rate is unchanged");
});

test("AH worst case refuses a reserved interval outside 6 minutes to 10 minutes plus the shutdown margin, and a negative bounded extra", () => {
  assert.throws(() => ahWorstCase({ worstCaseSeconds: 359 }), /360\.\.630/);
  assert.throws(() => ahWorstCase({ worstCaseSeconds: 631 }), /360\.\.630/);
  assert.throws(() => ahWorstCase({ worstCaseSeconds: 360.5 }), /360\.\.630/);
  assert.throws(() => ahWorstCase({ worstCaseSeconds: 360, extraUsd: -1 }), /non-negative/);
});

test("AH reservation covers the scenario cap PLUS the shutdown margin (finding 1)", () => {
  assert.equal(AH_CAMPAIGN.shutdownMarginSeconds, 30);
  // A 600 s scenario cap reserves 630 s, so it is the largest reservation; the scenario cap alone is not enough.
  assert.equal(ahWorstCase({ worstCaseSeconds: 600 + AH_CAMPAIGN.shutdownMarginSeconds }).minutes, 10.5);
  assert.equal(ahWorstCase({ worstCaseSeconds: 630 }).usd, 0.2415);
});

test("AH protocol cap 32: 24 calls in rounds 1-3 and 8 in round 4 are allowed; the 33rd protocol call is refused", () => {
  const path = ahLedger();
  for (let round = 1; round <= 3; round++) for (let i = 0; i < 8; i++) runOne(path, { callId: `R${round}-${i}`, round });
  for (let i = 0; i < 8; i++) runOne(path, { callId: `R4-${i}`, round: 4 });
  const s = summarizeAhLedger(path);
  assert.equal(s.calls, 32);
  assert.equal(s.protocol_calls_remaining, 0);
  assert.equal(s.reruns_remaining, 2);
  assert.throws(() => reserveAhCall(path, { callId: "extra", round: 4, worstCaseSeconds: 360 }), CallCapReached);
  assert.equal(readCounter(path).calls, 32, "a refused reservation records nothing");
});

test("AH re-run: allowed only for an infra or harness failure with no scenario work, and recorded", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  failAh(path, r, { reason: "infra", scenarioWorkStarted: false });
  // The failed call halts the campaign until it is re-run.
  assert.throws(() => reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), /FAILED-STOP/);
  const re = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId });
  assert.deepEqual(re.rerun, { of: r.reservationId, index: 1 });
  const h = readCounter(path).history;
  assert.equal(h[0].rerun_by, re.reservationId, "the failed entry is marked as re-run");
  assert.equal(h[1].rerun_of, r.reservationId);
  assert.equal(h[1].rerun_index, 1);
  finalizeAh(path, re.reservationId, { status: DONE, minutes: 0 });
  const s = summarizeAhLedger(path);
  assert.equal(s.calls, 2, "the failed call and its re-run both count");
  assert.equal(s.reruns_used, 1);
  assert.equal(s.reruns_remaining, 1);
  assert.equal(s.protocol_calls_remaining, 31);
  assert.equal(s.halted, false);
});

test("AH re-run: harness failure is also re-runnable", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  failAh(path, r, { reason: "harness", scenarioWorkStarted: false });
  assert.equal(reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId }).calls, 2);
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
    const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
    finalizeAh(path, r.reservationId, { status: FAILED_STOP, rule: STOP_RULE_NAMES[0], minutes: 0, failure });
    assert.throws(
      () => reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId }),
      /not an infra\/harness failure/,
      why,
    );
    assert.equal(readCounter(path).calls, 1, `${why}: a refused re-run records nothing`);
  }
});

test("AH re-run must repeat the same call id and name a recorded reservation", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  failAh(path, r, { reason: "infra", scenarioWorkStarted: false });
  assert.throws(() => reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId }), /same call id/);
  assert.throws(() => reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: "nope" }), /no recorded reservation/);
  assert.equal(readCounter(path).calls, 1);
});

test("AH re-run: a failed call is re-run at most once", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  failAh(path, r, { reason: "infra", scenarioWorkStarted: false });
  const re = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId });
  failAh(path, re, { reason: "infra", scenarioWorkStarted: false });
  assert.throws(() => reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId }), /not an infra\/harness failure/);
});

test("AH re-run reserve: 2 re-runs are allowed; the 3rd is refused", () => {
  const path = ahLedger();
  let r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  for (let i = 1; i <= 2; i++) {
    failAh(path, r, { reason: "infra", scenarioWorkStarted: false });
    r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId });
    assert.equal(r.rerun.index, i);
  }
  failAh(path, r, { reason: "infra", scenarioWorkStarted: false });
  assert.throws(() => reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId }), CallCapReached);
  const s = summarizeAhLedger(path);
  assert.equal(s.calls, 3, "the refused 3rd re-run is not counted");
  assert.equal(s.reruns_used, 2);
  assert.equal(s.reruns_remaining, 0);
});

test("AH absolute cap 34: 32 protocol calls plus 2 re-runs (failed stops counted); a 35th dispatch is refused", () => {
  const path = ahLedger();
  for (let round = 1; round <= 3; round++) for (let i = 0; i < 8; i++) runOne(path, { callId: `R${round}-${i}`, round });
  for (let i = 0; i < 7; i++) runOne(path, { callId: `R4-${i}`, round: 4 });
  // The 32nd protocol call fails for infra before any scenario work, then is re-run twice.
  let r = reserveAhCall(path, { callId: "R4-7", round: 4, worstCaseSeconds: 360 });
  failAh(path, r, { reason: "infra", scenarioWorkStarted: false });
  r = reserveAhCall(path, { callId: "R4-7", round: 4, worstCaseSeconds: 360, rerunOf: r.reservationId });
  failAh(path, r, { reason: "harness", scenarioWorkStarted: false });
  r = reserveAhCall(path, { callId: "R4-7", round: 4, worstCaseSeconds: 360, rerunOf: r.reservationId });
  finalizeAh(path, r.reservationId, { status: DONE, minutes: 0 });
  const s = summarizeAhLedger(path);
  assert.equal(s.calls, 34);
  assert.equal(s.calls_remaining, 0);
  assert.equal(s.protocol_calls_remaining, 0);
  assert.equal(s.reruns_remaining, 0);
  assert.throws(() => reserveAhCall(path, { callId: "extra", round: 4, worstCaseSeconds: 360 }), CallCapReached);
  assert.equal(readCounter(path).calls, 34, "a refused 35th dispatch records nothing");
});

test("AH per-round sub-cap: every round 1-4 refuses a 9th protocol call (finding 2)", () => {
  const path = ahLedger();
  for (let i = 0; i < 8; i++) runOne(path, { callId: `A${i}`, round: 1 });
  assert.throws(() => reserveAhCall(path, { callId: "A8", round: 1, worstCaseSeconds: 360 }), RoundSubCapReached);
  assert.equal(readCounter(path).calls, 8);
  for (let i = 0; i < 8; i++) runOne(path, { callId: `B${i}`, round: 4 });
  assert.throws(() => reserveAhCall(path, { callId: "B8", round: 4, worstCaseSeconds: 360 }), RoundSubCapReached, "round 4 has no remainder bypass");
  assert.equal(summarizeAhLedger(path).per_round[4], 8);
  assert.equal(readCounter(path).calls, 16);
});

test("AH re-run binds to the failed entry's round AND call id, so a changed round cannot charge it elsewhere (finding 2)", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 4, worstCaseSeconds: 360 });
  failAh(path, r, { reason: "infra", scenarioWorkStarted: false });
  assert.throws(() => reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId }), /same round/);
  assert.throws(() => reserveAhCall(path, { callId: "AH-02", round: 4, worstCaseSeconds: 360, rerunOf: r.reservationId }), /same call id/);
  assert.equal(readCounter(path).calls, 1, "refused re-runs record nothing");
  assert.equal(reserveAhCall(path, { callId: "AH-01", round: 4, worstCaseSeconds: 360, rerunOf: r.reservationId }).calls, 2);
});

test("AH re-run is not a protocol slot: it is outside the round's 8 and counts only against the re-run reserve (finding 2)", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "R1-0", round: 1, worstCaseSeconds: 360 });
  failAh(path, r, { reason: "infra", scenarioWorkStarted: false });
  const re = reserveAhCall(path, { callId: "R1-0", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId });
  finalizeAh(path, re.reservationId, { status: DONE, minutes: 0 });
  for (let i = 1; i < 8; i++) runOne(path, { callId: `R1-${i}`, round: 1 });
  const s = summarizeAhLedger(path);
  assert.equal(s.per_round[1], 8, "the failed call and seven more are the round's eight protocol slots");
  assert.equal(s.reruns_used, 1);
  assert.equal(s.protocol_calls_remaining, 32 - 8);
  assert.throws(() => reserveAhCall(path, { callId: "X", round: 1, worstCaseSeconds: 360 }), RoundSubCapReached);
});

test("AH round must be 1-4; a missing or fractional round is refused", () => {
  const path = ahLedger();
  assert.throws(() => reserveAhCall(path, { callId: "x", round: 0, worstCaseSeconds: 360 }), /round must be 1\.\.4/);
  assert.throws(() => reserveAhCall(path, { callId: "x", round: 1.5, worstCaseSeconds: 360 }), /round must be 1\.\.4/);
  assert.throws(() => reserveAhCall(path, { callId: "x", round: undefined, worstCaseSeconds: 360 }), /round must be 1\.\.4/);
});

test("AH worst-case refusal: a call that cannot fit under the US$6.50 stop line is refused, not skipped", () => {
  // 6.361 + 0.138 (6 min) = 6.499 fits; 6.361 + 0.161 (7 min) = 6.522 does not.
  const path = ahLedger({ calls: 1, est_cost_usd: 6.361, history: [{ call: "prev", reservation_id: "p", usage_reconciled: true, status: DONE, round: 1, minutes: 0, usd: 6.361 }] });
  reserveAhCall(path, { callId: "fits", round: 2, worstCaseSeconds: 360 });
  finalizeAh(path, readCounter(path).history[1].reservation_id, { status: DONE, minutes: 0 });
  assert.throws(() => reserveAhCall(path, { callId: "too-long", round: 2, worstCaseSeconds: 420 }), CampaignStopAndReport);
  assert.equal(readCounter(path).calls, 2, "the refused call is not counted");
});

test("AH stop-and-report at US$6.361 (finding 4): a 7-minute attempt is refused and persists campaign_halt; a following 6-minute attempt is ALSO refused", () => {
  const path = ahLedger({ calls: 1, est_cost_usd: 6.361, history: [{ call: "prev", reservation_id: "p", usage_reconciled: true, status: DONE, round: 1, minutes: 0, usd: 6.361 }] });
  assert.throws(() => reserveAhCall(path, { callId: "seven", round: 2, worstCaseSeconds: 420 }), CampaignStopAndReport);
  let s = readCounter(path);
  assert.equal(s.calls, 1, "the refused attempt is not counted");
  assert.equal(s.campaign_halt.kind, "stop-and-report", "the stop is persisted under the lock");
  assert.match(s.campaign_halt.reason, /6\.5/);
  // 6.361 + 0.138 = 6.499 is under the line by itself, but the persisted stop still refuses it.
  assert.throws(() => reserveAhCall(path, { callId: "six", round: 2, worstCaseSeconds: 360 }), CampaignHalted);
  assert.equal(readCounter(path).calls, 1);
  // Only an explicit owner resolution field (edited by the owner) lets reservations resume.
  const resolved = readCounter(path);
  writeFileSync(path, JSON.stringify({ ...resolved, owner_resolution: "owner reviewed the report; proceed" }, null, 2) + "\n");
  assert.equal(reserveAhCall(path, { callId: "six", round: 2, worstCaseSeconds: 360 }).calls, 2);
  s = readCounter(path);
  assert.equal(s.campaign_halt.kind, "stop-and-report", "the halt record stays as history");
});

test("AH stop line: a projection of exactly US$6.50 is refused (reaches, not only exceeds)", () => {
  // 6.362 + 0.138 = 6.500: reaches the stop line.
  const path = ahLedger({ calls: 1, est_cost_usd: 6.362, history: [{ call: "prev", reservation_id: "p", usage_reconciled: true, status: DONE, round: 1, minutes: 0, usd: 6.362 }] });
  assert.throws(() => reserveAhCall(path, { callId: "x", round: 2, worstCaseSeconds: 360 }), CampaignStopAndReport);
  assert.equal(readCounter(path).campaign_halt.kind, "stop-and-report");
});

test("AH overrun (finding 1): elapsed time past the reservation is HALTED, charged as measured (not clamped), and persisted", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAh(path, r.reservationId, { logComplete: true, minutes: 7.5 });
  assert.equal(out.recorded, true);
  assert.equal(out.halt, HALTED);
  const s = readCounter(path);
  assert.equal(s.history[0].status, HALTED);
  assert.equal(s.history[0].minutes, 7.5, "the real elapsed minutes are recorded, not the 6-minute reservation");
  assert.equal(s.minutes_used, 7.5, "the real elapsed minutes are charged");
  assert.equal(s.campaign_halt.kind, "HALTED");
  assert.equal(summarizeAhLedger(path).halted, true);
  assert.throws(() => reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
});

test("AH settle with elapsed time inside the reservation records DONE with the real minutes (no false halt)", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAh(path, r.reservationId, { logComplete: true, minutes: 5.9 });
  assert.equal(out.halt, null);
  assert.equal(readCounter(path).history[0].status, DONE);
  assert.equal(readCounter(path).campaign_halt, undefined);
});

test("AH uncertain shutdown (finding 1): the held run charges the worst case and persists campaign_halt", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAh(path, r.reservationId, { logComplete: false, minutes: 2 });
  assert.equal(out.halt, HALTED);
  const s = readCounter(path);
  assert.equal(s.history[0].charged_worst_case, true);
  assert.equal(s.campaign_halt.kind, "HALTED");
  assert.throws(() => reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), /halt marker/, "the halt marker refuses first; the persisted halt also refuses");
});

test("AH pre-work failure with positive coverage is re-run eligible; without it the failure is held_for_review and never re-run (finding 3)", () => {
  const held = ahLedger();
  const h = reserveAhCall(held, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAh(held, h.reservationId, { logComplete: false, minutes: 0, failure: { reason: "infra", scenarioWorkStarted: false } });
  assert.equal(out.recorded, true);
  const e = readCounter(held).history[0];
  assert.equal(e.status, FAILED_STOP);
  assert.equal(e.held_for_review, true);
  assert.equal(e.minutes, 6, "held for review: charged at the worst case");
  assert.equal(readCounter(held).campaign_halt.kind, "HALTED", "the unproven held entry halts the ledger");
  assert.throws(() => reserveAhCall(held, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: h.reservationId }), /not an infra\/harness failure|halt/);

  const clean = ahLedger();
  const c = reserveAhCall(clean, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAh(clean, c.reservationId, { logComplete: true, minutes: 0, failure: { reason: "infra", scenarioWorkStarted: false } });
  assert.equal(reserveAhCall(clean, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: c.reservationId }).calls, 2);
});

test("AH hard stop: a reservation that would pass US$7.50 is refused as a hard stop; exactly 7.50 is only stop-and-report", () => {
  // 7.40 + 0.138 = 7.538 passes the hard stop.
  const over = ahLedger({ calls: 1, est_cost_usd: 7.4, history: [{ call: "prev", reservation_id: "p", usage_reconciled: true, status: DONE, round: 1, minutes: 0, usd: 7.4 }] });
  assert.throws(() => reserveAhCall(over, { callId: "x", round: 2, worstCaseSeconds: 360 }), CampaignHardStop);
  // 7.362 + 0.138 = 7.500 does not pass the hard stop, but it is past the US$6.50 stop line.
  const exact = ahLedger({ calls: 1, est_cost_usd: 7.362, history: [{ call: "prev", reservation_id: "p", usage_reconciled: true, status: DONE, round: 1, minutes: 0, usd: 7.362 }] });
  assert.throws(() => reserveAhCall(exact, { callId: "x", round: 2, worstCaseSeconds: 360 }), CampaignStopAndReport);
  assert.throws(() => reserveAhCall(exact, { callId: "x", round: 2, worstCaseSeconds: 360 }), (e) => !(e instanceof CampaignHardStop));
});

test("AH minutes cap: 300 Gemini-active minutes fit; a reservation that would pass 300 is refused", () => {
  const fits = ahLedger({ minutes_used: 294 });
  assert.equal(reserveAhCall(fits, { callId: "x", round: 1, worstCaseSeconds: 360 }).calls, 1, "294 + 6 = 300 fits");
  const path = ahLedger({ minutes_used: 295 });
  assert.throws(() => reserveAhCall(path, { callId: "x", round: 1, worstCaseSeconds: 360 }), CampaignStopAndReport);
  assert.equal(readCounter(path).calls, 0);
});

test("AH minutes and cost are tracked from measured minutes, never above the reserved worst case", () => {
  const path = ahLedger();
  runOne(path, { callId: "AH-01", round: 1, seconds: 360, minutes: 2.5 });
  let s = summarizeAhLedger(path);
  assert.equal(s.minutes_used, 2.5);
  assert.equal(s.est_cost_usd, 0.0575);
  const r = reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 420 });
  assert.throws(() => finalizeAh(path, r.reservationId, { status: DONE, minutes: 7.5 }), /exceed the reserved worst case/);
  assert.equal(readCounter(path).history[1].status, IN_PROGRESS, "a refused finalize leaves the entry in progress");
});

test("AH FAILED-STOP still counts as a call, is charged, and halts the next reservation", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  finalizeAh(path, r.reservationId, { status: FAILED_STOP, rule: STOP_RULE_NAMES[0], minutes: 1 });
  const s = summarizeAhLedger(path);
  assert.equal(s.calls, 1, "the failed stop counts");
  assert.equal(s.minutes_used, 1, "the failed stop is charged");
  assert.equal(s.halted, true);
  assert.throws(() => reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), /FAILED-STOP/);
});

test("AH finalize is by reservation id, refuses an unknown rule, and cannot finalize twice", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  assert.throws(() => finalizeAh(path, "nope", { status: DONE }), /not found/);
  assert.throws(() => finalizeAh(path, r.reservationId, { status: FAILED_STOP, rule: "made_up_rule" }), /unknown stop rule/);
  finalizeAh(path, r.reservationId, { status: DONE, minutes: 0 });
  assert.throws(() => finalizeAh(path, r.reservationId, { status: DONE, minutes: 0 }), /not in progress/);
});

test("AH settle: a run whose log coverage is not established holds the call, charges the worst case and halts", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAh(path, r.reservationId, { logComplete: false, minutes: 1 });
  assert.equal(out.recorded, false);
  assert.equal(out.halted, true);
  assert.ok(existsSync(haltPathFor(path)), "halt marker written");
  const s = readCounter(path);
  assert.equal(s.history[0].status, IN_PROGRESS);
  assert.equal(s.history[0].charged_worst_case, true);
  assert.equal(s.minutes_used, 6, "the held call is charged at its worst case, not the measured minute");
  assert.throws(() => reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), /halt marker/);
});

test("AH settle: a held-at-worst entry cannot be finalized again, so the charge is never doubled", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAh(path, r.reservationId, { logComplete: false });
  assert.throws(() => finalizeAh(path, r.reservationId, { status: DONE, minutes: 0 }), /owner resolution/);
});

test("AH settle: a clean DONE run is recorded with the measured minutes", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAh(path, r.reservationId, { logComplete: true, minutes: 3 });
  assert.equal(out.recorded, true);
  assert.equal(summarizeAhLedger(path).minutes_used, 3);
});

test("AH settle with no measurement charges the reserved worst case (never an under-count)", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAh(path, r.reservationId, { logComplete: true });
  assert.equal(summarizeAhLedger(path).minutes_used, 6);
});

test("AH ledger refuses a malformed shape, a wrong cap, and a missing campaign name", () => {
  assert.throws(() => assertAhLedgerShape({ campaign: AH_CAMPAIGN.id, cap: 8, calls: 0, history: [], minutes_used: 0, est_cost_usd: 0 }), /cap is 8/);
  assert.throws(() => assertAhLedgerShape({ cap: 32, calls: 0, history: [], minutes_used: 0, est_cost_usd: 0 }), /not a acc-ah-protocol ledger/);
  assert.throws(() => assertAhLedgerShape({ campaign: AH_CAMPAIGN.id, cap: AH_CAMPAIGN.hardCalls, calls: 1, history: [], minutes_used: 0, est_cost_usd: 0 }), /inconsistent/);
  assert.throws(() => assertAhLedgerShape({ campaign: AH_CAMPAIGN.id, cap: AH_CAMPAIGN.hardCalls, calls: 0, history: [], minutes_used: -1, est_cost_usd: 0 }), /minutes_used/);
  assert.throws(() => assertAhLedgerShape({ campaign: AH_CAMPAIGN.id, cap: 32, calls: 0, history: [], minutes_used: 0, est_cost_usd: 0 }), /expected 34/, "the old 32 cap is refused");
});

test("AH ledger does not need call1: a fresh AH ledger reserves its first call", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  assert.equal(r.calls, 1);
  assert.equal(r.worst.usd, 0.138);
});

test("archived acc-voice-phase1 ledger is intact: the legacy reserve still works, and the AH reserve refuses it", () => {
  const legacy = legacyLedger();
  const r = reserveCallRecord(legacy, "call2", 8);
  assert.equal(r.calls, 2);
  assert.throws(() => reserveAhCall(legacy, { callId: "AH-01", round: 1, worstCaseSeconds: 360 }), /not a acc-ah-protocol ledger/);
  const ah = ahLedger();
  assert.throws(() => reserveCallRecord(ah, "call1", 8), /refusing to reserve a call/);
  assert.equal(LEGACY_CAMPAIGN_ID, "acc-voice-phase1");
});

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

test("AH pre-work failure: settled as FAILED-STOP with no rule, failure_reason and scenario_work_started recorded", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAh(path, r.reservationId, { logComplete: true, minutes: 0, failure: { reason: "infra", scenarioWorkStarted: false } });
  assert.equal(out.recorded, true, "a pre-work failure is recorded, not held");
  assert.equal(out.halted, true);
  const e = readCounter(path).history[0];
  assert.equal(e.status, FAILED_STOP);
  assert.equal(e.stop_rule, null);
  assert.equal(e.failure_reason, "infra");
  assert.equal(e.scenario_work_started, false);
  assert.equal(summarizeAhLedger(path).halted, true, "the campaign halts until the owner re-runs or reviews it");
  assert.throws(() => reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), /FAILED-STOP/);
  const re = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId });
  assert.deepEqual(re.rerun, { of: r.reservationId, index: 1 }, "re-run only by the explicit reservation id");
});

test("AH pre-work failure: a stop rule wins, so no failure reason is recorded and the call is not re-runnable", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAh(path, r.reservationId, { stopRule: STOP_RULE_NAMES[0], logComplete: false, minutes: 0, failure: { reason: "infra", scenarioWorkStarted: false } });
  const e = readCounter(path).history[0];
  assert.equal(e.stop_rule, STOP_RULE_NAMES[0]);
  assert.equal(e.failure_reason, undefined, "a provider stop is never recorded as an infra failure");
  assert.equal(e.minutes, e.worst_case_minutes, "an unproven stop charges the worst case");
  assert.equal(readCounter(path).campaign_halt.kind, "HALTED", "an unproven stop records campaign_halt");
  assert.throws(() => reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360, rerunOf: r.reservationId }), /halt|not an infra\/harness failure/);
});

test("AH pre-work failure: only infra or harness with scenario work not started may finalize without a stop rule", () => {
  for (const failure of [
    { reason: "receptionist", scenarioWorkStarted: false },
    { reason: "infra", scenarioWorkStarted: true },
    { reason: "infra" },
  ]) {
    const path = ahLedger();
    const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
    assert.throws(() => finalizeAh(path, r.reservationId, { status: FAILED_STOP, rule: null, minutes: 0, failure }), /unknown stop rule/, JSON.stringify(failure));
    assert.equal(readCounter(path).history[0].status, IN_PROGRESS, "a refused finalize leaves the entry in progress");
  }
});

test("AH settle without a stop or a failure still holds an uncovered run (no pre-work record)", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAh(path, r.reservationId, { logComplete: false, minutes: 0, failure: null });
  assert.equal(out.recorded, false);
  assert.equal(readCounter(path).history[0].status, IN_PROGRESS);
});

// Coverage finding: a measured overrun is charged in full and halts whatever the coverage outcome.
test("settleAhRun: 8 min measured against a 6.5 min reservation with missing coverage charges 8 min and halts", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 390 });
  assert.equal(readCounter(path).history.find((h) => h.reservation_id === r.reservationId).worst_case_minutes, 6.5);
  const fin = settleAh(path, r.reservationId, { logComplete: false, minutes: 8 });
  assert.equal(fin.recorded, true);
  assert.equal(fin.halt, HALTED);
  const state = readCounter(path);
  assert.equal(state.minutes_used, 8, "the measured 8 minutes are charged, not the 6.5 minute worst case and not clamped");
  assert.equal(state.history.find((h) => h.reservation_id === r.reservationId).minutes, 8);
  assert.equal(state.campaign_halt.kind, "HALTED");
  assert.throws(() => reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), /halted/i);
});

test("settleAhRun: an overrun on the pre-work failure path (no coverage) is also charged in full and halts", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 390 });
  const fin = settleAh(path, r.reservationId, { logComplete: false, minutes: 8, failure: { reason: "infra", scenarioWorkStarted: false } });
  assert.equal(fin.halt, HALTED);
  const state = readCounter(path);
  assert.equal(state.minutes_used, 8);
  assert.equal(state.campaign_halt.kind, "HALTED");
});

test("settleAhRun: missing coverage without an overrun still holds the reservation at worst case and halts", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 390 });
  const fin = settleAh(path, r.reservationId, { logComplete: false, minutes: 3 });
  assert.equal(fin.halt, HALTED);
  const state = readCounter(path);
  assert.equal(state.minutes_used, 6.5, "held at the worst case, which is at least the measured 3 minutes");
  assert.equal(state.history.find((h) => h.reservation_id === r.reservationId).charged_worst_case, true);
  assert.ok(state.campaign_halt);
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
test("AH stop rule with unproven shutdown or coverage: worst case charged, campaign_halt recorded, stop reason kept", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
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
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAh(path, r.reservationId, { stopRule: STOP_RULE_NAMES[0], logComplete: true, minutes: 1 });
  const s = readCounter(path);
  assert.equal(s.history[0].stop_rule, STOP_RULE_NAMES[0]);
  assert.ok(s.history[0].minutes < s.history[0].worst_case_minutes, "the measured minutes are charged");
  assert.equal(s.campaign_halt, undefined);
});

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
test("unproven shutdown before scenario work (held for review, no stop rule) records campaign_halt with the worst case", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAh(path, r.reservationId, { logComplete: false, minutes: 0, failure: { reason: "infra", scenarioWorkStarted: false } });
  const s = readCounter(path);
  const e = s.history[0];
  assert.equal(e.held_for_review, true);
  assert.equal(e.minutes, e.worst_case_minutes, "the worst case is charged");
  assert.equal(s.campaign_halt.kind, "HALTED", "campaign_halt is written in the same update");
  assert.equal(s.campaign_halt.reservation_id, r.reservationId);
});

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
  const callLog = createCallLogWatcher();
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
  assert.equal(r.redact("error opening /tmp/foo and https://ok.example.invalid/x"), "error opening [PATH]https://ok.example.invalid/x");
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
const COMMIT_LINE = JSON.stringify({ ai_method: "calls.log_call", status: "committed" });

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
  const callLog = createCallLogWatcher();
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
  const callLog = createCallLogWatcher();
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
  const callLog = createCallLogWatcher();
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
  const callLog = createCallLogWatcher();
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
    const callLog = createCallLogWatcher();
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

// Sol r11 finding 1: a provider stop observed before any reservation is persisted in the ledger, with no call slot charged.
// Two successive invocations share the ledger: the second refuses at reservation, before any Connect.
test("provider stop before reservation: persisted as campaign_halt, no call charged; the next invocation refuses (Sol r11 finding 1)", () => {
  const path = ahLedger();
  assert.deepEqual(recordAhProviderStop(path, { rule: "quota" }), { rule: "quota", recorded: true });
  assert.equal(readCounter(path).calls, 0, "no call slot is charged for a stop before reservation");
  assert.equal(readCounter(path).campaign_halt.kind, "provider-stop");
  // Invocation 1 (after the stop, a new process) and invocation 2 both refuse before any reservation or Connect.
  assert.throws(() => reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
  assert.throws(() => reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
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
  assert.throws(() => reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
  assert.deepEqual(clearAhCampaignHalt(path, "owner confirmed the quota reset on the provider console"), { cleared: true, halt: readCounter(path).campaign_halt });
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  assert.equal(r.calls, 1);
});

test("operator clear: with no campaign halt it clears nothing; a halt marker file blocks the clear", () => {
  const path = ahLedger();
  assert.deepEqual(clearAhCampaignHalt(path, "nothing to clear here"), { cleared: false, halt: null });
  recordAhProviderStop(path, { rule: "quota" });
  writeFileSync(haltPathFor(path), "{}\n");
  assert.throws(() => clearAhCampaignHalt(path, "owner confirmed the reset"), /halt marker file present/);
});

// The canary reserved and finalized DONE, with NO measured bound recorded yet.
const canaryWithoutBound = (path) => {
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  finalizeAh(path, r.reservationId, { status: DONE, minutes: 0 });
  return r;
};

// Sol r11 finding 2: after the counted canary, no call is refused for lack of a bound only when the bound is in the ledger.
test("after the canary: a later call is refused with no measured per-call bound, and nothing is charged (Sol r11 finding 2)", () => {
  const path = ahLedger();
  canaryWithoutBound(path);
  assert.throws(() => reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), NoMeasuredBound);
  assert.equal(readCounter(path).calls, 1);
  assert.equal(readCounter(path).history.some((h) => h.call === "AH-02"), false);
});

test("the canary itself reserves at the planning rate before any bound exists", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  assert.equal(r.worst.usd, 0.138);
});

test("measured bound is used by every later reservation, not the planning rate (Sol r11 finding 2)", () => {
  const path = ahLedger();
  const canary = canaryWithoutBound(path);
  assert.deepEqual(recordAhMeasuredBound(path, canary.reservationId, { callId: "AH-01", usd: 0.5, reservedMinutes: 6.5 }), { recorded: true, usd: 0.5 });
  // A 6.5 minute reserved interval: the measured US$0.50 replaces the planning rate (US$0.1495).
  const r = reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 390 });
  finalizeAh(path, r.reservationId, { status: DONE, minutes: 0 });
  assert.equal(r.worst.usd, 0.5);
  assert.equal(readCounter(path).history.at(-1).worst_case_usd, 0.5);
  assert.equal(readCounter(path).history.at(-1).extra_usd, 0.3505);
  // A longer reserved interval (10.5 minutes) scales the bound up linearly, never down.
  const longer = reserveAhCall(path, { callId: "AH-03", round: 1, worstCaseSeconds: 630 });
  assert.equal(readCounter(path).history.length, 3);
  assert.equal(longer.worst.usd, 0.807692);
});

test("measured bound: a second recording does not overwrite the first; only the DONE canary can record it", () => {
  const path = ahLedger();
  const canary = canaryWithoutBound(path);
  assert.equal(recordAhMeasuredBound(path, canary.reservationId, { callId: "AH-01", usd: 0.4, reservedMinutes: 6.5 }).usd, 0.4);
  assert.deepEqual(recordAhMeasuredBound(path, canary.reservationId, { callId: "AH-01", usd: 9, reservedMinutes: 6.5 }), { recorded: false, usd: 0.4, reason: "measured bound already recorded" });
  assert.throws(() => recordAhMeasuredBound(path, canary.reservationId, { callId: "AH-02", usd: 0.4, reservedMinutes: 6.5 }), /canary only/);
  // A canary that is not DONE (still in progress here) cannot record the bound.
  const inProgress = ahLedger();
  const pending = reserveAhCall(inProgress, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  assert.throws(() => recordAhMeasuredBound(inProgress, pending.reservationId, { callId: "AH-01", usd: 0.4, reservedMinutes: 6.5 }), /DONE canary/);
});

test("measured bound that would cross US$6.50 is refused as stop-and-report; the stop is persisted", () => {
  const path = ahLedger();
  const canary = canaryWithoutBound(path);
  recordAhMeasuredBound(path, canary.reservationId, { callId: "AH-01", usd: 6.6, reservedMinutes: 6.5 });
  assert.throws(() => reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignStopAndReport);
  assert.equal(readCounter(path).calls, 1, "refused, not dispatched and not counted");
  assert.ok(readCounter(path).campaign_halt, "campaign_halt persisted");
});

test("measured bound that would cross US$7.50 is refused as a hard stop", () => {
  const path = ahLedger();
  const canary = canaryWithoutBound(path);
  recordAhMeasuredBound(path, canary.reservationId, { callId: "AH-01", usd: 7.6, reservedMinutes: 6.5 });
  assert.throws(() => reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHardStop);
});

test("measured bound under US$6.50 is accepted (no false stop)", () => {
  const path = ahLedger();
  const canary = canaryWithoutBound(path);
  recordAhMeasuredBound(path, canary.reservationId, { callId: "AH-01", usd: 6.4, reservedMinutes: 6.5 });
  assert.equal(reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }).worst.usd, 6.4);
});

// Usage telemetry for the measured bound (lib/usage.mjs).
const USAGE = "2026-12-18 05:00:00,000 - INFO receptionist.usage - call usage: provider=gemini-live model=gemini-3.8-live duration_s=60.00 replies=2 llm_in=1000000 llm_in_audio=900000 llm_in_text=100000 llm_out=0 errors=none cost_usd=unavailable";

test("usage line: parses the whole-call totals, the modality split and the duration; other lines are not usage", () => {
  assert.deepEqual(parseCallUsageLine(USAGE), { llmIn: 1000000, llmOut: 0, durationS: 60, llmInAudio: 900000, llmInText: 100000, llmOutAudio: null, llmOutText: null, llmOutReasoning: null });
  assert.equal(parseCallUsageLine("2026-12-18 INFO receptionist.worker - call usage is not this line"), null);
  assert.equal(parseCallUsageLine(USAGE.replace("llm_out=0", "llm_out=abc")), null, "a malformed field is not a usage line");
});

// Rates (PRICING-2026-12-18.md lines 11-12): input US$0.75 text / US$3.00 audio, output US$4.50 text / US$12.00 audio per 1M.
const tokenLine = (fields) => ({ llmIn: 0, llmOut: 0, durationS: 0, llmInAudio: null, llmInText: null, llmOutAudio: null, llmOutText: null, llmOutReasoning: null, ...fields });

test("measured cost, text-only usage: text tokens at the text rates", () => {
  // 1M text in at US$0.75 plus 1M text out at US$4.50.
  assert.equal(measuredCallUsd(tokenLine({ llmIn: 1e6, llmInAudio: 0, llmInText: 1e6, llmOut: 1e6, llmOutAudio: 0, llmOutText: 1e6 })), 5.25);
});

test("measured cost, audio-only usage: audio tokens at the audio rates", () => {
  // 1M audio in at US$3.00 plus 1M audio out at US$12.00.
  assert.equal(measuredCallUsd(tokenLine({ llmIn: 1e6, llmInAudio: 1e6, llmInText: 0, llmOut: 1e6, llmOutAudio: 1e6, llmOutText: 0 })), 15);
});

test("measured cost, mixed usage: each modality at its own rate, the unaccounted remainder at the audio rate", () => {
  // In: 500k audio (1.50) + 500k text (0.375). Out: 1M text (4.50) plus 200k unaccounted at the audio rate (2.40).
  assert.equal(measuredCallUsd(tokenLine({ llmIn: 1e6, llmInAudio: 5e5, llmInText: 5e5, llmOut: 1.2e6, llmOutAudio: 0, llmOutText: 1e6 })), 8.775);
});

test("measured cost, unsplit usage: every input and output token at the audio rates (conservative)", () => {
  // The line carries no modality split: 1M in at US$3.00 and 1M out at US$12.00.
  assert.equal(measuredCallUsd(tokenLine({ llmIn: 1e6, llmOut: 1e6 })), 15);
});

test("measured cost: reasoning tokens are added at the audio output rate", () => {
  // 1M output tokens unaccounted by the split (US\$12 at the audio rate) plus 1M reasoning tokens (US\$12).
  assert.equal(measuredCallUsd(tokenLine({ llmIn: 0, llmOut: 1e6, llmOutAudio: 0, llmOutText: 0, llmOutReasoning: 1e6 })), 24);
});

test("measured cost: the larger of the token cost and the audio-minute cost is taken, never their sum", () => {
  // Tokens are tiny (US$0.00075); 10 minutes at US$0.023 a minute (US$0.23) is the larger.
  assert.equal(measuredCallUsd(tokenLine({ llmIn: 1000, llmOut: 0, llmInAudio: 0, llmInText: 1000, durationS: 600 })), 0.23);
  // Tokens dominate: 1M audio input (US$3.00) against a 1-minute minute cost (US$0.023).
  assert.equal(measuredCallUsd(tokenLine({ llmIn: 1e6, llmInAudio: 1e6, llmInText: 0, durationS: 60 })), 3);
  // The harness elapsed time counts when it is longer than the worker duration.
  assert.equal(measuredCallUsd(tokenLine({ durationS: 60 }), 2), 0.046);
});

test("usage watcher: keeps the last usage line across chunks and never stops a run", () => {
  const w = createCallUsageWatcher();
  assert.equal(w.feed(USAGE.slice(0, 40)), null);
  assert.equal(w.usage, null, "an unfinished line is not yet a usage record");
  assert.equal(w.feed(USAGE.slice(40) + "\n"), null);
  assert.equal(w.usage.llmIn, 1000000);
  assert.equal(w.stopped, null);
});

// The canary id is the real AH scenario id format (S2-8 spec: AH-01..AH-08 equal the expected-records scenario id).
test("canary id matches the AH scenario id format (S2-8: AH-01..AH-08)", () => {
  assert.match(AH_CAMPAIGN.canaryCallId, /^AH-0[1-8]$/);
  assert.equal(AH_CAMPAIGN.canaryCallId, "AH-01");
});


// Hydrogen r1 blocker: the measured cost of EVERY settled call is reconciled into the ledger total (max of reserved and measured).
const readEst = (path) => readCounter(path).est_cost_usd;
test("Hydrogen r1: canary measured at US$3.00 is reconciled into the total; AH-02 admitted (3.00 + 3.00 < 6.50), AH-03 refused", () => {
  const path = ahLedger();
  const canary = canaryUnreconciled(path); // planned at US$0.138, charged 0 minutes
  assert.equal(reconcileAhUsage(path, canary.reservationId, { measuredUsd: 3.0 }).usd, 3);
  assert.equal(readEst(path), 3, "the total is raised to the measured canary cost");
  recordAhMeasuredBound(path, canary.reservationId, { callId: "AH-01", usd: 3.0, reservedMinutes: 6.5 });
  const ah2 = reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }); // projected 3.00 + 3.00 = 6.00 < 6.50
  assert.equal(ah2.worst.usd, 3);
  finalizeAhReservation(path, ah2.reservationId, { status: DONE, minutes: 0 });
  // AH-02 was charged its bound-derived extra (2.862) at finalize, so reconciling to 3.00 adds only 0.138.
  assert.equal(reconcileAhUsage(path, ah2.reservationId, { measuredUsd: 3.0 }).delta, 0.138);
  assert.equal(readEst(path), 6, "AH-02 measured at 3.00 brings the total to 6.00");
  assert.throws(() => reserveAhCall(path, { callId: "AH-03", round: 1, worstCaseSeconds: 360 }), CampaignHardStop, "6.00 + 3.00 = 9.00 passes the 7.50 hard cap (and so the 6.50 stop line)");
  assert.equal(readCounter(path).calls, 2, "AH-03 is refused, not dispatched or counted");
});

test("a later call whose measured cost exceeds its reservation raises the total; a lower measure never lowers it", () => {
  const path = ahLedger();
  runOne(path, { callId: "AH-01", seconds: 360, minutes: 6 }); // charged 0.138 (6 min at the planning rate)
  const ah2 = reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 });
  finalizeAhReservation(path, ah2.reservationId, { status: DONE, minutes: 6 }); // charged 0.138
  assert.equal(readEst(path), 0.276);
  assert.equal(reconcileAhUsage(path, ah2.reservationId, { measuredUsd: 2.0 }).delta, 1.862);
  assert.equal(readEst(path), 2.138, "the total rises to the measured 2.00 for AH-02");
  assert.equal(readCounter(path).history.at(-1).usd, 2, "the entry records the reconciled cost");
  assert.deepEqual(reconcileAhUsage(path, ah2.reservationId, { measuredUsd: 9 }), { reconciled: false, usd: 2, estCostUsd: 2.138 }, "a second reconciliation changes nothing");
});

test("reconciliation never lowers the total below the reserved amount", () => {
  const path = ahLedger();
  runOne(path, { callId: "AH-01", seconds: 360, minutes: 6 });
  const before = readEst(path);
  const r = reconcileAhUsage(path, readCounter(path).history[0].reservation_id, { measuredUsd: 0.01 });
  assert.equal(r.usd, 0.138);
  assert.equal(readEst(path), before);
});

test("reconciliation refuses an entry that is not finalized", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  assert.throws(() => reconcileAhUsage(path, r.reservationId, { measuredUsd: 1 }), /not finalized/);
});

test("a reconciled total that reaches the stop line persists campaign_halt, so the next call is refused", () => {
  const path = ahLedger();
  const canary = canaryUnreconciled(path);
  reconcileAhUsage(path, canary.reservationId, { measuredUsd: 6.6 });
  assert.equal(readCounter(path).campaign_halt.kind, "stop-and-report");
  assert.throws(() => reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
});

test("a settled call with a missing usage line halts the campaign: the reservation is kept and charged, and only an operator clear resumes", () => {
  const path = ahLedger();
  const canary = canaryUnreconciled(path);
  assert.deepEqual(haltAhUsageMissing(path, canary.reservationId), { halted: true });
  const state = readCounter(path);
  assert.equal(state.calls, 1, "the reservation is kept and counted");
  assert.equal(state.history[0].status, DONE);
  assert.equal(state.campaign_halt.kind, "usage-missing");
  assert.throws(() => reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
  clearAhCampaignHalt(path, "owner reviewed the missing usage line and accepts the reserved cost");
  recordAhMeasuredBound(path, canary.reservationId, { callId: "AH-01", usd: 0.138, reservedMinutes: 6.5 });
  assert.equal(reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }).calls, 2);
});

// Hydrogen r2: a crash between settle and reconcile leaves a finalized entry unreconciled. The ledger itself refuses.
import { UnreconciledEntry, recoverAhEntry } from "../lib/counter.mjs";
test("crash after settle before reconcile: the relaunch refuses, naming the entry and the remedy; the clear refuses too", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAhRun(path, r.reservationId, { stopRule: null, logComplete: true, minutes: 6, usageUsd: 2 }); // finalized, NOT reconciled (the "crash")
  assert.equal(readCounter(path).history[0].usage_reconciled, false, "settle writes the unreconciled marker in the same write");
  assert.equal(readCounter(path).history[0].usage_evidence_usd, 2, "the usage evidence is saved with the settle");
  assert.throws(() => reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), (e) => {
    assert.ok(e instanceof UnreconciledEntry);
    assert.match(e.message, new RegExp(r.reservationId));
    assert.match(e.message, /--reconcile /);
    return true;
  });
  assert.throws(() => clearAhCampaignHalt(path, "owner note that is long enough"), UnreconciledEntry);
  assert.equal(readCounter(path).calls, 1, "nothing was charged or counted by the refusal");
});

test("recovery with saved usage evidence: reconciles from the evidence, then the campaign admits calls again", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAhRun(path, r.reservationId, { stopRule: null, logComplete: true, minutes: 6, usageUsd: 2 });
  const out = recoverAhEntry(path, r.reservationId);
  assert.deepEqual(out, { recovered: true, mode: "evidence", usd: 2, estCostUsd: 2 });
  assert.equal(readCounter(path).history[0].usage_reconciled, true);
  assert.equal(readCounter(path).campaign_halt, undefined, "evidence recovery adds no halt");
  recordAhMeasuredBound(path, r.reservationId, { callId: "AH-01", usd: 2, reservedMinutes: 6.5 });
  assert.equal(reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }).calls, 2);
});

test("recovery without usage evidence is conservative: charged at the reserved worst case, halted until an operator clear", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  finalizeAhReservation(path, r.reservationId, { status: DONE, minutes: 0 }); // no usage evidence
  const out = recoverAhEntry(path, r.reservationId);
  assert.equal(out.mode, "conservative");
  assert.equal(out.usd, 0.138, "charged at its reserved worst case");
  const s = readCounter(path);
  assert.equal(s.campaign_halt.kind, "usage-missing");
  assert.equal(s.history[0].usage_source, "conservative-worst-case");
  assert.throws(() => reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), CampaignHalted);
  clearAhCampaignHalt(path, "owner reviewed the conservative recovery and accepts it");
  recordAhMeasuredBound(path, r.reservationId, { callId: "AH-01", usd: 0.138, reservedMinutes: 6.5 });
  assert.equal(reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }).calls, 2);
});

test("duplicate reconcile is idempotent: the second reconciliation and a recovery of a reconciled entry change nothing", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  finalizeAhReservation(path, r.reservationId, { status: DONE, minutes: 0 });
  assert.equal(reconcileAhUsage(path, r.reservationId, { measuredUsd: 1.5 }).delta, 1.5);
  const after = readCounter(path);
  assert.deepEqual(reconcileAhUsage(path, r.reservationId, { measuredUsd: 9 }), { reconciled: false, usd: 1.5, estCostUsd: 1.5 });
  assert.deepEqual(recoverAhEntry(path, r.reservationId), { recovered: false, mode: null, usd: 1.5, estCostUsd: 1.5 });
  assert.deepEqual(readCounter(path), after, "the ledger file is unchanged by the duplicate calls");
});

test("legacy entry with no reconciliation marker is unreconciled and refuses; a ledger that shows it reconciled admits", () => {
  const legacy = ahLedger({ calls: 1, est_cost_usd: 0.138, history: [{ call: "AH-01", reservation_id: "legacy-1", round: 1, status: DONE, minutes: 6, usd: 0.138, worst_case_usd: 0.138 }] });
  assert.throws(() => reserveAhCall(legacy, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), UnreconciledEntry);
  // Operator recovery of the legacy entry: no saved evidence, so it is charged conservatively and the campaign is halted.
  assert.equal(recoverAhEntry(legacy, "legacy-1").mode, "conservative");
  assert.equal(readCounter(legacy).campaign_halt.kind, "usage-missing");
  const shown = ahLedger({ calls: 1, est_cost_usd: 0.138, history: [{ call: "AH-01", reservation_id: "legacy-2", round: 1, status: DONE, minutes: 6, usd: 0.138, worst_case_usd: 0.138, usage_reconciled: true }] });
  recordAhMeasuredBound(shown, "legacy-2", { callId: "AH-01", usd: 0.138, reservedMinutes: 6.5 });
  assert.equal(reserveAhCall(shown, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }).calls, 2);
});
