// Hermetic tests: acc-ah-protocol ledger (34 dispatches = 32 protocol + 2 re-runs, sub-cap 8, 300 minutes, US$6.50 / US$7.50, worst-case refusal, FAILED-STOP, re-run rules),
// the archived acc-voice-phase1 ledger, per-scenario call caps, and the call-relative T+ clock. No network, no browser.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, readFileSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  reserveAhCall, finalizeAhReservation, settleAhRun, summarizeAhLedger, ahWorstCase, assertAhLedgerShape,
  CampaignStopAndReport, CampaignHardStop, RoundSubCapReached, CallCapReached,
  reserveCallRecord, readCounter, haltPathFor, FAILED_STOP, DONE, IN_PROGRESS,
} from "../lib/counter.mjs";
import { AH_CAMPAIGN, LEGACY_CAMPAIGN_ID } from "../lib/campaigns.mjs";
import { STOP_RULE_NAMES } from "../lib/stoprules.mjs";
import { loadScenario, maxCallSecondsRange } from "../lib/scenario.mjs";
import { formatT, createCallClock, T_FORMAT } from "../lib/callclock.mjs";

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
  finalizeAhReservation(path, r.reservationId, { status: DONE, minutes });
  return r;
};
// Finalize a reservation as FAILED-STOP with a failure reason (the re-run eligibility record).
const failAh = (path, r, failure) => finalizeAhReservation(path, r.reservationId, { status: FAILED_STOP, rule: STOP_RULE_NAMES[0], minutes: 0, failure });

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

test("AH worst case refuses a scenario cap outside 6-10 minutes and a negative bounded extra", () => {
  assert.throws(() => ahWorstCase({ worstCaseSeconds: 359 }), /360\.\.600/);
  assert.throws(() => ahWorstCase({ worstCaseSeconds: 601 }), /360\.\.600/);
  assert.throws(() => ahWorstCase({ worstCaseSeconds: 360.5 }), /360\.\.600/);
  assert.throws(() => ahWorstCase({ worstCaseSeconds: 360, extraUsd: -1 }), /non-negative/);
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
  finalizeAhReservation(path, re.reservationId, { status: DONE, minutes: 0 });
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
    finalizeAhReservation(path, r.reservationId, { status: FAILED_STOP, rule: STOP_RULE_NAMES[0], minutes: 0, failure });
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
  finalizeAhReservation(path, r.reservationId, { status: DONE, minutes: 0 });
  const s = summarizeAhLedger(path);
  assert.equal(s.calls, 34);
  assert.equal(s.calls_remaining, 0);
  assert.equal(s.protocol_calls_remaining, 0);
  assert.equal(s.reruns_remaining, 0);
  assert.throws(() => reserveAhCall(path, { callId: "extra", round: 4, worstCaseSeconds: 360 }), CallCapReached);
  assert.equal(readCounter(path).calls, 34, "a refused 35th dispatch records nothing");
});

test("AH per-round sub-cap: round 1 refuses a 9th call, round 4 may take it", () => {
  const path = ahLedger();
  for (let i = 0; i < 8; i++) runOne(path, { callId: `A${i}`, round: 1 });
  assert.throws(() => reserveAhCall(path, { callId: "A8", round: 1, worstCaseSeconds: 360 }), RoundSubCapReached);
  assert.equal(readCounter(path).calls, 8);
  runOne(path, { callId: "B0", round: 4 });
  assert.equal(summarizeAhLedger(path).per_round[4], 1);
});

test("AH round must be 1-4; a missing or fractional round is refused", () => {
  const path = ahLedger();
  assert.throws(() => reserveAhCall(path, { callId: "x", round: 0, worstCaseSeconds: 360 }), /round must be 1\.\.4/);
  assert.throws(() => reserveAhCall(path, { callId: "x", round: 1.5, worstCaseSeconds: 360 }), /round must be 1\.\.4/);
  assert.throws(() => reserveAhCall(path, { callId: "x", round: undefined, worstCaseSeconds: 360 }), /round must be 1\.\.4/);
});

test("AH worst-case refusal: a call that cannot fit under the US$6.50 stop line is refused, not skipped", () => {
  // 6.362 + 0.138 (6 min) = 6.500 fits; 6.362 + 0.161 (7 min) = 6.523 does not.
  const path = ahLedger({ calls: 1, est_cost_usd: 6.362, history: [{ call: "prev", reservation_id: "p", status: DONE, round: 1, minutes: 0, usd: 6.362 }] });
  reserveAhCall(path, { callId: "fits", round: 2, worstCaseSeconds: 360 });
  finalizeAhReservation(path, readCounter(path).history[1].reservation_id, { status: DONE, minutes: 0 });
  assert.throws(() => reserveAhCall(path, { callId: "too-long", round: 2, worstCaseSeconds: 420 }), CampaignStopAndReport);
  assert.equal(readCounter(path).calls, 2, "the refused call is not counted");
});

test("AH hard stop: a reservation that would pass US$7.50 is refused as a hard stop; exactly 7.50 is only stop-and-report", () => {
  // 7.40 + 0.138 = 7.538 passes the hard stop.
  const over = ahLedger({ calls: 1, est_cost_usd: 7.4, history: [{ call: "prev", reservation_id: "p", status: DONE, round: 1, minutes: 0, usd: 7.4 }] });
  assert.throws(() => reserveAhCall(over, { callId: "x", round: 2, worstCaseSeconds: 360 }), CampaignHardStop);
  // 7.362 + 0.138 = 7.500 does not pass the hard stop, but it is past the US$6.50 stop line.
  const exact = ahLedger({ calls: 1, est_cost_usd: 7.362, history: [{ call: "prev", reservation_id: "p", status: DONE, round: 1, minutes: 0, usd: 7.362 }] });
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
  assert.throws(() => finalizeAhReservation(path, r.reservationId, { status: DONE, minutes: 7.5 }), /exceed the reserved worst case/);
  assert.equal(readCounter(path).history[1].status, IN_PROGRESS, "a refused finalize leaves the entry in progress");
});

test("AH FAILED-STOP still counts as a call, is charged, and halts the next reservation", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  finalizeAhReservation(path, r.reservationId, { status: FAILED_STOP, rule: STOP_RULE_NAMES[0], minutes: 1 });
  const s = summarizeAhLedger(path);
  assert.equal(s.calls, 1, "the failed stop counts");
  assert.equal(s.minutes_used, 1, "the failed stop is charged");
  assert.equal(s.halted, true);
  assert.throws(() => reserveAhCall(path, { callId: "AH-02", round: 1, worstCaseSeconds: 360 }), /FAILED-STOP/);
});

test("AH finalize is by reservation id, refuses an unknown rule, and cannot finalize twice", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  assert.throws(() => finalizeAhReservation(path, "nope", { status: DONE }), /not found/);
  assert.throws(() => finalizeAhReservation(path, r.reservationId, { status: FAILED_STOP, rule: "made_up_rule" }), /unknown stop rule/);
  finalizeAhReservation(path, r.reservationId, { status: DONE, minutes: 0 });
  assert.throws(() => finalizeAhReservation(path, r.reservationId, { status: DONE, minutes: 0 }), /not in progress/);
});

test("AH settle: a run whose log coverage is not established holds the call, charges the worst case and halts", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAhRun(path, r.reservationId, { logComplete: false, minutes: 1 });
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
  settleAhRun(path, r.reservationId, { logComplete: false });
  assert.throws(() => finalizeAhReservation(path, r.reservationId, { status: DONE, minutes: 0 }), /owner resolution/);
});

test("AH settle: a clean DONE run is recorded with the measured minutes", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  const out = settleAhRun(path, r.reservationId, { logComplete: true, minutes: 3 });
  assert.equal(out.recorded, true);
  assert.equal(summarizeAhLedger(path).minutes_used, 3);
});

test("AH settle with no measurement charges the reserved worst case (never an under-count)", () => {
  const path = ahLedger();
  const r = reserveAhCall(path, { callId: "AH-01", round: 1, worstCaseSeconds: 360 });
  settleAhRun(path, r.reservationId, { logComplete: true });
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
