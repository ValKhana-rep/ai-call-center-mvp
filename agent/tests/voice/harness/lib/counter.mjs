// Global cap on live calls: ONE authoritative ledger for the whole campaign. The ledger path comes
// only from the ACC_VOICE_CALL_COUNTER environment variable (an absolute path to an EXISTING file).
// The harness never creates, initialises, or derives it from a run folder. A reservation is written
// BEFORE any token is minted, so a failed call still counts.
//
// Campaign binding: call 1 was already spent (ledger history[0] is the recorded call1 reservation).
// A ledger is accepted only when its first entry is that call1 reservation. A `campaign` field is
// optional on the existing file; when present it must equal CAMPAIGN_ID. A zeroed ledger, a ledger
// without call1, or a ledger for another campaign is refused.
//
// Reservation lifecycle. A reservation is written with a unique `reservation_id` and status IN_PROGRESS.
// It stays in progress (and blocks every other reservation) until finalizeReservation() names that id and
// sets DONE or FAILED-STOP. A finalize that cannot be written leaves the entry IN_PROGRESS and writes a
// durable halt marker next to the ledger (`<ledger>.halt`). Reservation refuses while a halt marker exists.
import { existsSync, readFileSync, renameSync, writeFileSync, openSync, closeSync, unlinkSync, statSync } from "node:fs";
import { isAbsolute } from "node:path";
import { randomUUID } from "node:crypto";
import { STOP_RULE_NAMES } from "./stoprules.mjs";
import { AH_CAMPAIGN, AH_COST_EPSILON, LEGACY_CAMPAIGN_ID, roundUsd, roundMinutes } from "./campaigns.mjs";

export class CallCapReached extends Error {}

export const LEDGER_ENV = "ACC_VOICE_CALL_COUNTER";
// Legacy campaign (acc-voice-phase1) only. The acc-ah-protocol campaign uses AH_CAMPAIGN (lib/campaigns.mjs).
export const DEFAULT_CALL_CAP = 8;
export const CAMPAIGN_ID = LEGACY_CAMPAIGN_ID;
export const FIRST_CALL_ID = "call1";
export const FAILED_STOP = "FAILED-STOP";
export const IN_PROGRESS = "IN_PROGRESS";
export const DONE = "DONE";
// The only rules that may mark a call. Derived from the one registry in lib/stoprules.mjs, so a rule the
// matcher can emit is always markable, and a markable rule is always one the matcher can emit.
export const STOP_RULES = new Set(STOP_RULE_NAMES);

export function resolveLedgerPath(env = process.env) {
  const raw = env[LEDGER_ENV];
  if (!raw) throw new Error(`${LEDGER_ENV} is required in live mode (absolute path to the existing call counter file)`);
  if (!isAbsolute(raw)) throw new Error(`${LEDGER_ENV} must be an absolute path`);
  if (!existsSync(raw) || !statSync(raw).isFile()) {
    throw new Error(`${LEDGER_ENV} does not name an existing file; the harness never creates the ledger`);
  }
  return raw;
}

// The halt marker sits beside the ledger. Its presence refuses every reservation until the owner removes it.
export const haltPathFor = (path) => `${path}.halt`;

// Read-only. A missing file is an error, never an implicit empty ledger.
export function readCounter(path) {
  if (!existsSync(path)) throw new Error("call counter file does not exist; refusing to reserve a call");
  return JSON.parse(readFileSync(path, "utf8"));
}

// Fail closed: a ledger that is not an object with a non-negative integer `calls`, an array
// `history`, and `calls` equal to `history.length` cannot be trusted to enforce the cap. It must also
// hold the recorded call1 reservation as its first entry, and carry this campaign when it names one.
export function assertLedgerShape(state) {
  if (state === null || typeof state !== "object" || Array.isArray(state)) {
    throw new Error("call counter is malformed; refusing to reserve a call");
  }
  if (!Number.isInteger(state.calls) || state.calls < 0) {
    throw new Error("call counter 'calls' must be a non-negative integer; refusing to reserve a call");
  }
  if (!Array.isArray(state.history)) {
    throw new Error("call counter 'history' must be an array; refusing to reserve a call");
  }
  if (state.calls !== state.history.length) {
    throw new Error("call counter is inconsistent (calls differs from history length); refusing to reserve a call");
  }
  if (state.calls < 1 || state.history.length < 1) {
    throw new Error("call counter holds no recorded call1 reservation (zeroed ledger); refusing to reserve a call");
  }
  const first = state.history[0];
  if (!first || typeof first !== "object" || first.call !== FIRST_CALL_ID) {
    throw new Error(`call counter history must start with the recorded ${FIRST_CALL_ID} reservation; refusing to reserve a call`);
  }
  if (state.campaign !== undefined && state.campaign !== CAMPAIGN_ID) {
    throw new Error("call counter belongs to a different campaign; refusing to reserve a call");
  }
}

// Writes the halt marker with exclusive create. Returns true when the marker is in place (created now or
// already present), false when it could not be written. Never throws.
export function writeHaltMarker(path, info) {
  const halt = haltPathFor(path);
  try {
    writeFileSync(halt, JSON.stringify({ ...info, halted_at: new Date().toISOString() }, null, 2) + "\n", { flag: "wx" });
    return true;
  } catch (err) {
    return Boolean(err && err.code === "EEXIST");
  }
}

// Takes the exclusive lock file. Returns a release function. A held lock is refused and never removed.
function acquireLock(path) {
  const lock = `${path}.lock`;
  let fd;
  try {
    fd = openSync(lock, "wx");
  } catch (err) {
    if (err && err.code === "EEXIST") throw new Error("call counter is locked (lock file present); refusing");
    throw err;
  }
  return () => { closeSync(fd); unlinkSync(lock); };
}

function writeLedger(path, next) {
  const tmp = `${path}.${process.pid}.${randomUUID()}.tmp`;
  writeFileSync(tmp, JSON.stringify(next, null, 2) + "\n");
  renameSync(tmp, path);
}

// Reserves one call. Serialised by the lock file. Refuses when a halt marker exists, when any entry is
// still IN_PROGRESS (another run, or a run that did not finalize), when a FAILED-STOP entry exists, or
// when the cap is reached. Returns { calls, reservationId }; the reservation is IN_PROGRESS until finalized.
export function reserveCallRecord(path, callId, cap = DEFAULT_CALL_CAP) {
  if (!existsSync(path)) throw new Error("call counter file does not exist; refusing to reserve a call");
  if (existsSync(haltPathFor(path))) throw new Error("campaign halted (halt marker present); refusing to reserve a call");
  const release = acquireLock(path);
  try {
    const state = readCounter(path);
    assertLedgerShape(state);
    if (state.cap !== cap) throw new Error(`counter cap is ${state.cap}, expected ${cap}`);
    if (state.history.some((h) => h && h.status === IN_PROGRESS)) {
      throw new Error("a reservation is in progress (another runner, or a run that did not finalize); refusing to reserve a call");
    }
    if (state.calls >= cap) throw new CallCapReached(`call cap ${cap} reached; no further live calls`);
    // A FAILED-STOP entry halts the campaign until the owner reviews it: no further reservation.
    if (state.history.some((h) => h && h.status === FAILED_STOP)) {
      throw new Error("call counter holds a FAILED-STOP entry; campaign halted for owner review; refusing to reserve a call");
    }
    const reservationId = randomUUID();
    const next = {
      ...state,
      cap,
      calls: state.calls + 1,
      history: [...state.history, { call: callId, reservation_id: reservationId, reserved_at: new Date().toISOString(), status: IN_PROGRESS }],
    };
    writeLedger(path, next);
    return { calls: next.calls, reservationId };
  } finally {
    release();
  }
}

export function reserveCall(path, callId, cap = DEFAULT_CALL_CAP) {
  return reserveCallRecord(path, callId, cap).calls;
}

// One-way cap upgrade. Raises `cap` to `newCap` without modifying `calls` or `history`, and records the
// upgrade in `cap_history`. Refuses to lower or keep the same cap, and refuses when halted or locked.
export function upgradeCap(path, newCap = DEFAULT_CALL_CAP, { reason = null, when = new Date().toISOString() } = {}) {
  if (!Number.isInteger(newCap) || newCap <= 0) {
    throw new Error("new cap must be a positive integer; refusing to upgrade");
  }
  if (newCap > DEFAULT_CALL_CAP) {
    throw new Error(`cannot raise call cap above ${DEFAULT_CALL_CAP} (got ${newCap}); refusing`);
  }
  if (!existsSync(path)) throw new Error("call counter file does not exist; refusing to upgrade");
  if (existsSync(haltPathFor(path))) throw new Error("campaign halted (halt marker present); refusing to upgrade");
  const release = acquireLock(path);
  try {
    const state = readCounter(path);
    assertLedgerShape(state);
    if (!Number.isInteger(state.cap) || state.cap <= 0) {
      throw new Error("call counter 'cap' must be a positive integer; refusing to upgrade");
    }
    if (newCap < state.cap) {
      throw new Error(`cannot lower call cap from ${state.cap} to ${newCap}; refusing`);
    }
    if (newCap === state.cap) {
      throw new Error(`call cap is already ${state.cap}; refusing no-op upgrade`);
    }
    const entry = { from: state.cap, to: newCap, upgraded_at: when, ...(reason ? { reason } : {}) };
    const next = {
      ...state,
      cap: newCap,
      cap_history: [...(Array.isArray(state.cap_history) ? state.cap_history : []), entry],
    };
    writeLedger(path, next);
    return { previousCap: state.cap, cap: newCap, calls: state.calls };
  } finally {
    release();
  }
}

// Finalizes ONE reservation, named by its unique reservation id (never by scenario id). status is DONE or
// FAILED-STOP. A FAILED-STOP needs a known stop rule and keeps the call counted. Refuses an unknown id, an
// entry that is not IN_PROGRESS (already finalized), or a rule outside the registry. Returns the call id.
export function finalizeReservation(path, reservationId, { status, rule = null, when = new Date().toISOString() }) {
  if (typeof reservationId !== "string" || reservationId.length === 0) throw new Error("reservation id is required");
  if (status !== DONE && status !== FAILED_STOP) throw new Error("unknown reservation status; refusing to finalize");
  if (status === FAILED_STOP && !STOP_RULES.has(rule)) throw new Error("unknown stop rule; refusing to mark the call");
  if (!existsSync(path)) throw new Error("call counter file does not exist; refusing to finalize");
  const release = acquireLock(path);
  try {
    const state = readCounter(path);
    assertLedgerShape(state);
    const idx = state.history.findIndex((h) => h && h.reservation_id === reservationId);
    if (idx < 0) throw new Error("reservation id not found; refusing to finalize");
    if (state.history[idx].status !== IN_PROGRESS) throw new Error("reservation is not in progress; refusing to finalize again");
    const entry = status === FAILED_STOP
      ? { ...state.history[idx], status, stopped_at: when, stop_rule: rule }
      : { ...state.history[idx], status, finished_at: when };
    const history = state.history.map((h, i) => (i === idx ? entry : h));
    writeLedger(path, { ...state, history });
    return entry.call;
  } finally {
    release();
  }
}

// Marks a reservation FAILED-STOP after a stop rule fired. Kept as the named entry point for the stop path.
export function markFailedStop(path, reservationId, rule, when = new Date().toISOString()) {
  return finalizeReservation(path, reservationId, { status: FAILED_STOP, rule, when });
}

// Finalizes after a run, and on any failure leaves the campaign halted: the ledger entry stays IN_PROGRESS
// (which refuses reservation) and a halt marker is written beside the ledger. Never throws.
// Returns { recorded, halted, ledgerMessage }. recorded=false means the ledger itself was not updated.
export function finishReservation(path, reservationId, outcome) {
  try {
    finalizeReservation(path, reservationId, outcome);
    return { recorded: true, halted: outcome.status === FAILED_STOP, haltMarker: null, ledgerMessage: `${outcome.status} recorded` };
  } catch (err) {
    const msg = String(err && err.message ? err.message : err).slice(0, 160);
    const halted = writeHaltMarker(path, { reason: "finalize failed", reservation_id: reservationId, outcome: outcome.status, stop_rule: outcome.rule ?? null });
    return { recorded: false, halted, haltMarker: halted ? haltPathFor(path) : null, ledgerMessage: `ledger NOT updated: ${msg}` };
  }
}

// Holds the run's reservation without finalizing it: the entry stays IN_PROGRESS and a halt marker is written,
// so the ledger refuses every further reservation until the operator resolves it. Never throws.
export function holdReservation(path, reservationId, reason) {
  const halted = writeHaltMarker(path, { reason, reservation_id: reservationId, outcome: "HELD" });
  return {
    recorded: false,
    halted,
    haltMarker: halted ? haltPathFor(path) : null,
    ledgerMessage: `ledger NOT finalized: ${reason}; reservation stays IN_PROGRESS`,
  };
}

// Settles the run's one reservation. A stop rule marks it FAILED-STOP. DONE is written only when the worker log
// was read to its end and no stop fired; when log coverage is not established, the reservation is held instead.
export function settleRun(path, reservationId, { stopRule = null, logComplete }) {
  if (stopRule) return finishReservation(path, reservationId, { status: FAILED_STOP, rule: stopRule });
  if (!logComplete) return holdReservation(path, reservationId, "worker log coverage not established");
  return finishReservation(path, reservationId, { status: DONE });
}

// ---- acc-ah-protocol campaign -------------------------------------------------------------------------
// A separate ledger shape: `campaign: "acc-ah-protocol"`, cap 34 (32 protocol calls + a re-run reserve of 2), no
// call1 binding (the Azure Haven campaign starts fresh), per-round counts, Gemini-active `minutes_used`, and
// `est_cost_usd`. Every reservation is costed at its worst case before a token is minted: the scenario's cap in
// minutes at the planning rate, plus any bounded extra charge. A reservation that would pass the US$6.50 stop line,
// the US$7.50 hard cap, the 300-minute cap, or the round sub-cap is REFUSED (never skipped). FAILED-STOP entries
// count as calls, toward the 34.
//
// Re-runs (owner ruling 2026-12-18). A re-run is a dispatch that names the failed reservation it repeats
// (`rerunOf`, same call id). It is allowed ONLY when that entry is FAILED-STOP with `failure_reason` of `infra` or
// `harness` AND `scenario_work_started === false`, and it has not already been re-run. At most 2 re-runs. A re-run
// is recorded (`rerun_of`, `rerun_index`) and reported in the summary. A non-re-run reservation may not exceed the
// 32 protocol calls, and no reservation may exceed 34 dispatches.
// Nothing here calls a provider.

// Refused because the reservation would reach the US$6.50 stop line or the 300-minute cap. The campaign pauses for an
// owner report. The call is not dispatched and is not counted.
export class CampaignStopAndReport extends Error {}
// Refused because the reservation would pass the US$7.50 hard cap. Never reached through a reservation.
export class CampaignHardStop extends Error {}
// Refused because rounds 1-3 already hold the per-round sub-cap of calls.
export class RoundSubCapReached extends Error {}

// Failure reasons that may be re-run, and only when no scenario work started.
export const RERUN_REASONS = Object.freeze(new Set(["infra", "harness"]));
const isRerunEligible = (h) =>
  Boolean(h) && h.status === FAILED_STOP && RERUN_REASONS.has(h.failure_reason) && h.scenario_work_started === false && !h.rerun_by;

const AH_RATE = AH_CAMPAIGN.usdPerActiveMinute;

// Returns the worst-case minutes and US$ for one call. The scenario cap must sit inside the AH range (6-10 min).
export function ahWorstCase({ worstCaseSeconds, extraUsd = 0 }) {
  if (!Number.isInteger(worstCaseSeconds) || worstCaseSeconds < AH_CAMPAIGN.minCallSeconds || worstCaseSeconds > AH_CAMPAIGN.maxCallSeconds) {
    throw new Error(`scenario cap must be ${AH_CAMPAIGN.minCallSeconds}..${AH_CAMPAIGN.maxCallSeconds} seconds for ${AH_CAMPAIGN.id}; refusing`);
  }
  if (!Number.isFinite(extraUsd) || extraUsd < 0) throw new Error("bounded extra charge must be a non-negative number; refusing");
  const minutes = roundMinutes(worstCaseSeconds / 60);
  return { minutes, usd: roundUsd(minutes * AH_RATE + extraUsd), extraUsd: roundUsd(extraUsd) };
}

// Fail closed: the AH ledger must name the campaign, hold integer counts, and carry the AH cap.
export function assertAhLedgerShape(state) {
  if (state === null || typeof state !== "object" || Array.isArray(state)) {
    throw new Error("call counter is malformed; refusing");
  }
  if (state.campaign !== AH_CAMPAIGN.id) throw new Error(`call counter is not a ${AH_CAMPAIGN.id} ledger; refusing`);
  if (!Number.isInteger(state.calls) || state.calls < 0) throw new Error("call counter 'calls' must be a non-negative integer; refusing");
  if (!Array.isArray(state.history)) throw new Error("call counter 'history' must be an array; refusing");
  if (state.calls !== state.history.length) throw new Error("call counter is inconsistent (calls differs from history length); refusing");
  if (state.cap !== AH_CAMPAIGN.hardCalls) throw new Error(`counter cap is ${state.cap}, expected ${AH_CAMPAIGN.hardCalls}; refusing`);
  if (!Number.isFinite(state.minutes_used) || state.minutes_used < 0) throw new Error("call counter 'minutes_used' must be a non-negative number; refusing");
  if (!Number.isFinite(state.est_cost_usd) || state.est_cost_usd < 0) throw new Error("call counter 'est_cost_usd' must be a non-negative number; refusing");
}

function withAhLedger(path, { refuseHalt }, fn) {
  if (!existsSync(path)) throw new Error("call counter file does not exist; refusing");
  if (refuseHalt && existsSync(haltPathFor(path))) throw new Error("campaign halted (halt marker present); refusing");
  const release = acquireLock(path);
  try {
    const state = readCounter(path);
    assertAhLedgerShape(state);
    return fn(state);
  } finally {
    release();
  }
}

// Read-only summary for the campaign runner and the cost report. Never writes.
export function summarizeAhLedger(path) {
  const state = readCounter(path);
  assertAhLedgerShape(state);
  const perRound = {};
  for (let r = 1; r <= AH_CAMPAIGN.rounds; r++) perRound[r] = state.history.filter((h) => h && h.round === r).length;
  const reruns = state.history.filter((h) => h && h.rerun_of !== undefined && h.rerun_of !== null).length;
  return {
    campaign: AH_CAMPAIGN.id,
    calls: state.calls,
    calls_remaining: AH_CAMPAIGN.hardCalls - state.calls,
    protocol_calls_remaining: AH_CAMPAIGN.protocolCalls - (state.calls - reruns),
    reruns_used: reruns,
    reruns_remaining: AH_CAMPAIGN.rerunReserve - reruns,
    per_round: perRound,
    minutes_used: state.minutes_used,
    minutes_remaining: roundMinutes(AH_CAMPAIGN.geminiMinutesCap - state.minutes_used),
    est_cost_usd: state.est_cost_usd,
    stop_and_report_usd_remaining: roundUsd(AH_CAMPAIGN.stopAndReportUsd - state.est_cost_usd),
    // A FAILED-STOP that a re-run has superseded (rerun_by set) no longer halts the campaign.
    halted: state.history.some((h) => h && (h.status === IN_PROGRESS || (h.status === FAILED_STOP && !h.rerun_by))),
  };
}

// Reserves one acc-ah-protocol call. Refuses (throws, records nothing) when: the halt marker exists, an entry is
// IN_PROGRESS, an unresolved FAILED-STOP entry exists (a re-run of exactly that entry is the only exception), the
// 34-dispatch cap is reached, the 32 protocol calls are used up (a non-re-run only), the re-run reserve of 2 is used
// up or the re-run names an entry that is not eligible, the round sub-cap is reached (rounds 1-3), the projected cost
// passes the US$6.50 stop line (CampaignStopAndReport) or the US$7.50 hard cap (CampaignHardStop), or the projected
// Gemini minutes pass 300 (CampaignStopAndReport).
// `rerunOf` is the reservation_id of the failed entry being repeated. Returns
// { calls, reservationId, worst: { minutes, usd }, minutesUsed, estCostUsd, rerun }.
export function reserveAhCall(path, { callId, round, worstCaseSeconds, extraUsd = 0, rerunOf = null, when = new Date().toISOString() }) {
  if (typeof callId !== "string" || callId.length === 0) throw new Error("call id is required; refusing");
  if (!Number.isInteger(round) || round < 1 || round > AH_CAMPAIGN.rounds) throw new Error(`round must be 1..${AH_CAMPAIGN.rounds}; refusing`);
  const worst = ahWorstCase({ worstCaseSeconds, extraUsd });
  const isRerun = rerunOf !== null && rerunOf !== undefined;
  if (isRerun && (typeof rerunOf !== "string" || rerunOf.length === 0)) throw new Error("re-run names no reservation id; refusing");
  return withAhLedger(path, { refuseHalt: true }, (state) => {
    if (state.history.some((h) => h && h.status === IN_PROGRESS)) {
      throw new Error("a reservation is in progress (another runner, or a run that did not finalize); refusing to reserve a call");
    }
    // Unresolved FAILED-STOP entries halt the campaign. Only a re-run of the single eligible entry gets past this.
    const unresolved = state.history.filter((h) => h && h.status === FAILED_STOP && !h.rerun_by);
    const reruns = state.history.filter((h) => h && h.rerun_of !== undefined && h.rerun_of !== null).length;
    let target = null;
    if (isRerun) {
      target = state.history.find((h) => h && h.reservation_id === rerunOf) ?? null;
      if (!target) throw new Error("re-run names no recorded reservation; refusing to reserve a call");
      if (!isRerunEligible(target)) {
        throw new Error("re-run refused: the failed call is not an infra/harness failure with no scenario work (owner ruling 2026-12-18); refusing to reserve a call");
      }
      if (target.call !== callId) throw new Error("re-run must repeat the same call id; refusing to reserve a call");
      if (reruns >= AH_CAMPAIGN.rerunReserve) {
        throw new CallCapReached(`re-run reserve of ${AH_CAMPAIGN.rerunReserve} used; no further re-runs`);
      }
      if (unresolved.some((h) => h !== target)) {
        throw new Error("call counter holds a FAILED-STOP entry; campaign halted for owner review; refusing to reserve a call");
      }
    } else {
      if (unresolved.length > 0) {
        throw new Error("call counter holds a FAILED-STOP entry; campaign halted for owner review; refusing to reserve a call");
      }
      if (state.calls - reruns >= AH_CAMPAIGN.protocolCalls) {
        throw new CallCapReached(`protocol calls ${AH_CAMPAIGN.protocolCalls} reached; only a re-run may dispatch; no further live calls`);
      }
    }
    if (state.calls >= AH_CAMPAIGN.hardCalls) throw new CallCapReached(`call cap ${AH_CAMPAIGN.hardCalls} reached; no further live calls`);
    if (round < AH_CAMPAIGN.rounds) {
      const used = state.history.filter((h) => h && h.round === round).length;
      if (used >= AH_CAMPAIGN.roundSubCap) {
        throw new RoundSubCapReached(`round ${round} sub-cap ${AH_CAMPAIGN.roundSubCap} reached; refusing (round ${AH_CAMPAIGN.rounds} may use the remainder)`);
      }
    }
    const projectedUsd = roundUsd(state.est_cost_usd + worst.usd);
    if (projectedUsd > AH_CAMPAIGN.hardStopUsd + AH_COST_EPSILON) {
      throw new CampaignHardStop(`projected cost passes the US$${AH_CAMPAIGN.hardStopUsd} hard cap; call refused, not dispatched`);
    }
    if (projectedUsd > AH_CAMPAIGN.stopAndReportUsd + AH_COST_EPSILON) {
      throw new CampaignStopAndReport(`projected cost reaches the US$${AH_CAMPAIGN.stopAndReportUsd} stop line; stop and report, call not dispatched`);
    }
    const projectedMinutes = roundMinutes(state.minutes_used + worst.minutes);
    if (projectedMinutes > AH_CAMPAIGN.geminiMinutesCap + AH_COST_EPSILON) {
      throw new CampaignStopAndReport(`projected Gemini-active minutes pass ${AH_CAMPAIGN.geminiMinutesCap}; stop and report, call not dispatched`);
    }
    const reservationId = randomUUID();
    const entry = {
      call: callId,
      reservation_id: reservationId,
      reserved_at: when,
      status: IN_PROGRESS,
      round,
      worst_case_seconds: worstCaseSeconds,
      worst_case_minutes: worst.minutes,
      worst_case_usd: worst.usd,
      extra_usd: worst.extraUsd,
      ...(isRerun ? { rerun_of: rerunOf, rerun_index: reruns + 1 } : {}),
    };
    // A re-run marks the failed entry as repeated, so it no longer halts the campaign.
    const history = state.history.map((h) => (target && h === target ? { ...h, rerun_by: reservationId } : h));
    const next = { ...state, calls: state.calls + 1, history: [...history, entry] };
    writeLedger(path, next);
    return {
      calls: next.calls,
      reservationId,
      worst: { minutes: worst.minutes, usd: worst.usd },
      minutesUsed: next.minutes_used,
      estCostUsd: next.est_cost_usd,
      rerun: isRerun ? { of: rerunOf, index: reruns + 1 } : null,
    };
  });
}

// Finalizes one AH reservation by id. `minutes` is the measured Gemini-active time and is capped at the reserved
// worst case. The charge is minutes x planning rate plus the reserved bounded extra. A FAILED-STOP keeps the call
// counted and halts the campaign. A held entry (charged worst case) cannot be finalized here; the owner resolves it.
// A FAILED-STOP may also record `failure: { reason, scenarioWorkStarted }`. Only reason `infra` or `harness` with
// scenarioWorkStarted === false makes the failed call re-runnable (see reserveAhCall).
export function finalizeAhReservation(path, reservationId, { status, rule = null, minutes = null, failure = null, when = new Date().toISOString() }) {
  if (typeof reservationId !== "string" || reservationId.length === 0) throw new Error("reservation id is required");
  if (status !== DONE && status !== FAILED_STOP) throw new Error("unknown reservation status; refusing to finalize");
  if (status === FAILED_STOP && !STOP_RULES.has(rule)) throw new Error("unknown stop rule; refusing to mark the call");
  if (failure !== null && status !== FAILED_STOP) throw new Error("a failure reason is only recorded on a FAILED-STOP; refusing to finalize");
  if (failure !== null && (typeof failure !== "object" || typeof failure.reason !== "string" || failure.reason.length === 0
    || (failure.scenarioWorkStarted !== undefined && typeof failure.scenarioWorkStarted !== "boolean"))) {
    throw new Error("failure must name a reason and a boolean scenarioWorkStarted; refusing to finalize");
  }
  if (minutes !== null && minutes !== undefined && (!Number.isFinite(minutes) || minutes < 0)) {
    throw new Error("measured minutes must be a non-negative number; refusing to finalize");
  }
  return withAhLedger(path, { refuseHalt: false }, (state) => {
    const idx = state.history.findIndex((h) => h && h.reservation_id === reservationId);
    if (idx < 0) throw new Error("reservation id not found; refusing to finalize");
    const held = state.history[idx];
    if (held.status !== IN_PROGRESS) throw new Error("reservation is not in progress; refusing to finalize again");
    if (held.charged_worst_case === true) throw new Error("reservation was held at worst case; owner resolution required, refusing to finalize");
    // No measurement (null) charges the full reserved worst case: never an under-count.
    const measured = minutes ?? held.worst_case_minutes;
    if (measured > held.worst_case_minutes + AH_COST_EPSILON) throw new Error("measured minutes exceed the reserved worst case; refusing to finalize");
    const m = roundMinutes(measured);
    const usd = roundUsd(m * AH_RATE + held.extra_usd);
    const stamp = status === FAILED_STOP
      ? {
        stopped_at: when,
        stop_rule: rule,
        ...(failure ? { failure_reason: failure.reason, scenario_work_started: failure.scenarioWorkStarted ?? null } : {}),
      }
      : { finished_at: when };
    const entry = { ...held, status, minutes: m, usd, ...stamp };
    const next = {
      ...state,
      history: state.history.map((h, i) => (i === idx ? entry : h)),
      minutes_used: roundMinutes(state.minutes_used + m),
      est_cost_usd: roundUsd(state.est_cost_usd + usd),
    };
    writeLedger(path, next);
    return { call: entry.call, minutes: m, usd, minutesUsed: next.minutes_used, estCostUsd: next.est_cost_usd };
  });
}

// Charges the held reservation at its worst case and marks it, so an unresolved call is never under-counted.
// Best effort: returns false when the ledger cannot be written (the halt marker is then the only protection).
function chargeWorstCaseBestEffort(path, reservationId) {
  try {
    return withAhLedger(path, { refuseHalt: false }, (state) => {
      const idx = state.history.findIndex((h) => h && h.reservation_id === reservationId);
      if (idx < 0 || state.history[idx].status !== IN_PROGRESS || state.history[idx].charged_worst_case === true) return false;
      const held = state.history[idx];
      const entry = { ...held, charged_worst_case: true };
      writeLedger(path, {
        ...state,
        history: state.history.map((h, i) => (i === idx ? entry : h)),
        minutes_used: roundMinutes(state.minutes_used + held.worst_case_minutes),
        est_cost_usd: roundUsd(state.est_cost_usd + held.worst_case_usd),
      });
      return true;
    });
  } catch {
    return false;
  }
}

// Settles the run's one AH reservation. A stop rule marks it FAILED-STOP. DONE requires log coverage and no stop.
// Any other outcome, or a ledger that cannot be written, holds the reservation: the worst case is charged, a halt
// marker is written, and the ledger refuses every later reservation. Never throws.
export function settleAhRun(path, reservationId, { stopRule = null, logComplete, minutes, when = new Date().toISOString() }) {
  const status = stopRule ? FAILED_STOP : (logComplete ? DONE : null);
  try {
    if (status === null) throw new Error("worker log coverage not established");
    const fin = finalizeAhReservation(path, reservationId, { status, rule: stopRule, minutes: minutes ?? null, when });
    return { recorded: true, halted: status === FAILED_STOP, haltMarker: null, ledgerMessage: `${status} recorded (${fin.minutes} min, US$${fin.usd})` };
  } catch (err) {
    const msg = String(err && err.message ? err.message : err).slice(0, 160);
    const charged = chargeWorstCaseBestEffort(path, reservationId);
    const halted = writeHaltMarker(path, { reason: "finalize failed", reservation_id: reservationId, outcome: status ?? "HELD", stop_rule: stopRule });
    return {
      recorded: false,
      halted,
      haltMarker: halted ? haltPathFor(path) : null,
      ledgerMessage: `ledger NOT finalized: ${msg}; reservation stays IN_PROGRESS; worst case ${charged ? "charged" : "NOT charged (ledger unwritable)"}`,
    };
  }
}
