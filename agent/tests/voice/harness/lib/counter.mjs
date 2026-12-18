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
// acc-ah-protocol only: the call ran past its reserved interval, or its shutdown could not be proven. The real measured
// minutes are charged (never clamped) and the ledger records campaign_halt for owner review.
export const HALTED = "HALTED";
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
// `est_cost_usd`. Every reservation is costed at its worst case before a token is minted. The reserved interval is the
// scenario cap PLUS the shutdown margin (AH_CAMPAIGN.shutdownMarginSeconds): the harness hard-closes the room and
// browser at the end of the scenario cap, and the margin is the time left for shutdown. Nothing here calls a provider.
//
// Round sub-cap (finding 2). Each round 1-4 holds at most AH_CAMPAIGN.roundSubCap (8) PROTOCOL reservations. A re-run is
// not a protocol slot: it counts only against the re-run reserve of 2, and it must repeat the failed entry's round AND
// call id, so changing the round in the environment cannot move it.
//
// Stop lines (finding 4). A reservation whose projected spend reaches US$6.50 (or passes US$7.50), or whose projected
// Gemini-active minutes pass 300, is refused, and the refusal is PERSISTED as `campaign_halt` under the ledger lock.
// Every later reservation is refused while campaign_halt is present and `owner_resolution` is not a non-empty string.
// The owner sets `owner_resolution` with `node run-call.mjs --clear-campaign-halt "<note>"` (clearAhCampaignHalt), or by
// editing the ledger file by hand.
//
// Settlement (findings 1 and 3). The measured minutes are the real elapsed time from the reservation to settlement and
// are never clamped to the reservation. Elapsed time beyond the reserved interval is HALTED: the real minutes are charged
// and campaign_halt is recorded. A run whose shutdown or log coverage cannot be proven charges the worst case, holds the
// reservation IN_PROGRESS, writes a halt marker, and records campaign_halt. A pre-work failure keeps re-run eligibility
// ONLY with positive stop-rule coverage (logComplete true and no stop seen). Otherwise it is FAILED-STOP with
// held_for_review true, and that entry can never be re-run.
//
// Re-runs (owner ruling 2026-12-18). A re-run is a dispatch that names the failed reservation it repeats (`rerunOf`).
// It is allowed ONLY when that entry is FAILED-STOP with `failure_reason` of `infra` or `harness`, `scenario_work_started
// === false`, not held_for_review, and it has not already been re-run. At most 2 re-runs.

// Refused because the reservation would reach the US$6.50 stop line or the 300-minute cap. The campaign pauses for an
// owner report. The call is not dispatched and is not counted. The refusal persists campaign_halt.
export class CampaignStopAndReport extends Error {}
// Refused because the reservation would pass the US$7.50 hard cap. Never reached through a reservation.
export class CampaignHardStop extends Error {}
// Refused because the round already holds the per-round sub-cap of protocol calls.
export class RoundSubCapReached extends Error {}
// Refused because the ledger holds campaign_halt and no owner_resolution has been set.
export class CampaignHalted extends Error {}

// Failure reasons that may be re-run, and only when no scenario work started and coverage was positive.
export const RERUN_REASONS = Object.freeze(new Set(["infra", "harness"]));
const isRerunEntry = (h) => Boolean(h) && h.rerun_of !== undefined && h.rerun_of !== null;
const isRerunEligible = (h) =>
  Boolean(h) && h.status === FAILED_STOP && RERUN_REASONS.has(h.failure_reason) && h.scenario_work_started === false
  && h.held_for_review !== true && !h.rerun_by;
const ownerResolved = (state) => typeof state.owner_resolution === "string" && state.owner_resolution.trim().length > 0;

const AH_RATE = AH_CAMPAIGN.usdPerActiveMinute;
const AH_RESERVED_MIN_SECONDS = AH_CAMPAIGN.minCallSeconds;
const AH_RESERVED_MAX_SECONDS = AH_CAMPAIGN.maxCallSeconds + AH_CAMPAIGN.shutdownMarginSeconds;

// Returns the worst-case minutes and US$ for one reserved interval (scenario cap plus shutdown margin).
export function ahWorstCase({ worstCaseSeconds, extraUsd = 0 }) {
  if (!Number.isInteger(worstCaseSeconds) || worstCaseSeconds < AH_RESERVED_MIN_SECONDS || worstCaseSeconds > AH_RESERVED_MAX_SECONDS) {
    throw new Error(`reserved interval must be ${AH_RESERVED_MIN_SECONDS}..${AH_RESERVED_MAX_SECONDS} seconds for ${AH_CAMPAIGN.id} (scenario cap plus the ${AH_CAMPAIGN.shutdownMarginSeconds} s shutdown margin); refusing`);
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

// The next ledger state for one finalized entry. A halt replaces campaign_halt and clears any earlier owner_resolution,
// so a new halt always needs a fresh owner resolution.
function nextAhState(state, idx, entry, { minutesDelta, usdDelta, halt = null }) {
  const next = {
    ...state,
    history: state.history.map((h, i) => (i === idx ? entry : h)),
    minutes_used: roundMinutes(state.minutes_used + minutesDelta),
    est_cost_usd: roundUsd(state.est_cost_usd + usdDelta),
  };
  if (halt) {
    next.campaign_halt = halt;
    delete next.owner_resolution;
  }
  return next;
}

// Read-only summary for the campaign runner and the cost report. Never writes.
export function summarizeAhLedger(path) {
  const state = readCounter(path);
  assertAhLedgerShape(state);
  const perRound = {};
  for (let r = 1; r <= AH_CAMPAIGN.rounds; r++) perRound[r] = state.history.filter((h) => h && h.round === r && !isRerunEntry(h)).length;
  const reruns = state.history.filter(isRerunEntry).length;
  const haltActive = Boolean(state.campaign_halt) && !ownerResolved(state);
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
    campaign_halt: state.campaign_halt ?? null,
    owner_resolution: ownerResolved(state) ? state.owner_resolution : null,
    // A FAILED-STOP that a re-run has superseded (rerun_by set) no longer halts the campaign.
    halted: haltActive || state.history.some((h) => h && (h.status === IN_PROGRESS || (h.status === FAILED_STOP && !h.rerun_by))),
  };
}

// Sol r11 / Hydrogen r1-r2. A finalized AH entry is RECONCILED only when it carries usage_reconciled === true. Every finalize
// writes usage_reconciled: false in the same write (legacy entries have no marker and are therefore unreconciled). A
// reconciled entry's cost is the larger of the charged amount and its measured usage cost, never lower.
export class UnreconciledEntry extends Error {}
const isUnreconciled = (h) => Boolean(h) && h.status !== IN_PROGRESS && h.usage_reconciled !== true;
const unreconciledRemedy = (h) => `reservation ${h.reservation_id} (call ${h.call}) is finalized but not reconciled to its measured usage; run: node run-call.mjs --reconcile ${h.reservation_id}`;
// Refuses while ANY finalized AH entry is unreconciled (a crash between settle and reconcile leaves one), naming the entry.
export function assertAhReconciled(state) {
  const h = state.history.find(isUnreconciled);
  if (h) throw new UnreconciledEntry(`${unreconciledRemedy(h)}; refusing`);
}
// The usage stamp a finalize writes: unreconciled, with the measured usage kept as evidence when the run had it.
export const usageStamp = (usageUsd) => ({
  usage_reconciled: false,
  ...(typeof usageUsd === "number" && Number.isFinite(usageUsd) && usageUsd >= 0 ? { usage_evidence_usd: roundUsd(usageUsd) } : {}),
});

// One entry's reconciled state. The stop line is checked on the reconciled total (campaign_halt persisted).
function reconciledState(state, idx, { usd, when, extra = {} }) {
  const held = state.history[idx];
  const charged = held.usd ?? 0;
  const target = roundUsd(Math.max(charged, usd));
  const delta = roundUsd(target - charged);
  const entry = { ...held, usd: target, usage_reconciled: true, ...extra };
  const next = { ...state, history: state.history.map((h, i) => (i === idx ? entry : h)), est_cost_usd: roundUsd(state.est_cost_usd + delta) };
  if (next.est_cost_usd >= AH_CAMPAIGN.stopAndReportUsd - AH_COST_EPSILON && !next.campaign_halt) {
    next.campaign_halt = {
      kind: "stop-and-report",
      reason: `reconciled cost US$${next.est_cost_usd} reaches the US$${AH_CAMPAIGN.stopAndReportUsd} stop line after measured usage of ${held.call}`,
      call: held.call,
      at: when,
    };
    delete next.owner_resolution;
  }
  return { next, target, delta };
}

// Reconciles one finalized AH call to its MEASURED cost: the total becomes max(charged, measuredUsd). Idempotent per entry.
export function reconcileAhUsage(path, reservationId, { measuredUsd, when = new Date().toISOString() }) {
  if (typeof reservationId !== "string" || reservationId.length === 0) throw new Error("reservation id is required");
  if (!Number.isFinite(measuredUsd) || measuredUsd < 0) throw new Error("measured cost must be a non-negative number; refusing");
  return withAhLedger(path, { refuseHalt: false }, (state) => {
    const idx = state.history.findIndex((h) => h && h.reservation_id === reservationId);
    if (idx < 0) throw new Error("reservation id not found; refusing to reconcile");
    const held = state.history[idx];
    if (held.status === IN_PROGRESS) throw new Error("reservation is not finalized; refusing to reconcile");
    if (held.usage_reconciled === true) return { reconciled: false, usd: held.usd, estCostUsd: state.est_cost_usd };
    const { next, target, delta } = reconciledState(state, idx, { usd: measuredUsd, when, extra: { measured_usd: roundUsd(measuredUsd) } });
    writeLedger(path, next);
    return { reconciled: true, usd: target, delta, estCostUsd: next.est_cost_usd };
  });
}

// Fail closed (owner): a settled AH call whose usage line is missing keeps its reservation as finalized and counted, charges
// what was reserved, marks the entry reconciled as usage_missing and records campaign_halt (kind usage-missing).
export function haltAhUsageMissing(path, reservationId, { when = new Date().toISOString() } = {}) {
  if (typeof reservationId !== "string" || reservationId.length === 0) throw new Error("reservation id is required");
  return withAhLedger(path, { refuseHalt: false }, (state) => {
    const idx = state.history.findIndex((h) => h && h.reservation_id === reservationId);
    if (idx < 0) throw new Error("reservation id not found; refusing to halt");
    const held = state.history[idx];
    if (held.usage_reconciled === true) return { halted: false };
    const entry = { ...held, usage_reconciled: true, usage_missing: true };
    const next = {
      ...state,
      history: state.history.map((h, i) => (i === idx ? entry : h)),
      campaign_halt: { kind: "usage-missing", reason: `no measured usage line for ${held.call}; cost is the reserved amount, the campaign is halted until an operator clear`, call: held.call, reservation_id: reservationId, at: when },
    };
    delete next.owner_resolution;
    writeLedger(path, next);
    return { halted: true };
  });
}

// Operator recovery for an unreconciled entry (a crash between settle and reconcile, or a legacy entry). With the usage evidence
// the run saved at settle, the entry reconciles exactly as reconcileAhUsage would. Without it, the CONSERVATIVE choice: the
// entry is charged at the larger of its charge and its reserved worst case, marked usage_missing, and the campaign is halted
// until an operator clear. Idempotent: a reconciled entry changes nothing.
export function recoverAhEntry(path, reservationId, { when = new Date().toISOString() } = {}) {
  if (typeof reservationId !== "string" || reservationId.length === 0) throw new Error("reservation id is required");
  return withAhLedger(path, { refuseHalt: false }, (state) => {
    const idx = state.history.findIndex((h) => h && h.reservation_id === reservationId);
    if (idx < 0) throw new Error("reservation id not found; refusing to recover");
    const held = state.history[idx];
    if (held.status === IN_PROGRESS) throw new Error("reservation is not finalized; refusing to recover");
    if (held.usage_reconciled === true) return { recovered: false, mode: null, usd: held.usd, estCostUsd: state.est_cost_usd };
    if (typeof held.usage_evidence_usd === "number") {
      const { next, target } = reconciledState(state, idx, { usd: held.usage_evidence_usd, when, extra: { measured_usd: held.usage_evidence_usd, usage_source: "saved-evidence" } });
      writeLedger(path, next);
      return { recovered: true, mode: "evidence", usd: target, estCostUsd: next.est_cost_usd };
    }
    const worst = held.worst_case_usd ?? held.usd ?? 0;
    const { next, target } = reconciledState(state, idx, { usd: worst, when, extra: { usage_missing: true, usage_source: "conservative-worst-case" } });
    next.campaign_halt = { kind: "usage-missing", reason: `no saved usage evidence for ${held.call}; charged at its reserved worst case and halted until an operator clear`, call: held.call, reservation_id: reservationId, at: when };
    delete next.owner_resolution;
    writeLedger(path, next);
    return { recovered: true, mode: "conservative", usd: target, estCostUsd: next.est_cost_usd };
  });
}

// Refused because a call after the canary has no measured per-call bound in the ledger (Sol r11 finding 2).
export class NoMeasuredBound extends Error {}

// Sol r11 finding 2. The extra charge (above the planning rate) that a reservation must carry, from the measured bound of the
// counted canary. The bound is scaled up linearly for a longer reserved interval (never down). Inside the lock.
function measuredExtraUsd(state, callId, worstCaseSeconds, extraUsd) {
  const afterCanary = callId !== AH_CAMPAIGN.canaryCallId && state.history.some((h) => h && h.call === AH_CAMPAIGN.canaryCallId);
  if (!state.measured_bound) {
    if (afterCanary) throw new NoMeasuredBound("no measured per-call cost bound in the ledger after the canary; the call is refused, not dispatched");
    return extraUsd;
  }
  const b = state.measured_bound;
  const scale = Math.max(1, (worstCaseSeconds / 60) / b.reserved_minutes);
  const boundUsd = roundUsd(b.usd * scale);
  const planning = ahWorstCase({ worstCaseSeconds, extraUsd: 0 }).usd;
  return Math.max(extraUsd, roundUsd(Math.max(0, boundUsd - planning)));
}

// Sol r11 finding 1. Persists a provider stop observed BEFORE any reservation as campaign_halt, with NO call slot charged.
// Every later invocation then refuses at reservation (CampaignHalted) until clearAhCampaignHalt names an owner resolution.
export function recordAhProviderStop(path, { rule, when = new Date().toISOString() }) {
  if (!STOP_RULES.has(rule)) throw new Error("unknown stop rule; refusing to record the provider stop");
  return withAhLedger(path, { refuseHalt: false }, (state) => {
    const next = {
      ...state,
      campaign_halt: { kind: "provider-stop", reason: `provider stop ${rule} observed before any reservation; no call was dispatched`, rule, at: when },
    };
    delete next.owner_resolution; // a new halt always needs a fresh owner resolution
    writeLedger(path, next);
    return { rule, recorded: true };
  });
}

// The explicit operator clear (Sol r11 finding 1): sets owner_resolution on an existing campaign_halt. Refused when the
// halt marker file exists (that marker needs its own review) and when a reservation is in progress. Never charges a call.
export function clearAhCampaignHalt(path, resolution, { when = new Date().toISOString() } = {}) {
  if (typeof resolution !== "string" || resolution.trim().length < 8) {
    throw new Error("owner resolution must be a sentence of at least 8 characters; refusing to clear the halt");
  }
  if (existsSync(haltPathFor(path))) throw new Error("halt marker file present; review and remove it first; refusing to clear");
  return withAhLedger(path, { refuseHalt: false }, (state) => {
    if (state.history.some((h) => h && h.status === IN_PROGRESS)) throw new Error("a reservation is in progress; refusing to clear");
    assertAhReconciled(state);
    if (!state.campaign_halt) return { cleared: false, halt: null };
    writeLedger(path, { ...state, owner_resolution: resolution.trim(), owner_resolution_at: when });
    return { cleared: true, halt: state.campaign_halt };
  });
}

// Sol r11 finding 2. Records the MEASURED per-call bound from the DONE canary (AH-01) and its recorded usage. Written once:
// a second call returns the existing bound. The bound is never below the canary's own charge.
export function recordAhMeasuredBound(path, reservationId, { callId, usd, reservedMinutes, when = new Date().toISOString() }) {
  if (callId !== AH_CAMPAIGN.canaryCallId) throw new Error(`measured bound is recorded from the ${AH_CAMPAIGN.canaryCallId} canary only; refusing`);
  if (!Number.isFinite(usd) || usd < 0) throw new Error("measured bound must be a non-negative number; refusing");
  if (!Number.isFinite(reservedMinutes) || reservedMinutes <= 0) throw new Error("reserved minutes must be positive; refusing");
  return withAhLedger(path, { refuseHalt: false }, (state) => {
    if (state.measured_bound) return { recorded: false, usd: state.measured_bound.usd, reason: "measured bound already recorded" };
    const held = state.history.find((h) => h && h.reservation_id === reservationId);
    if (!held || held.call !== AH_CAMPAIGN.canaryCallId || held.status !== DONE) {
      throw new Error("measured bound needs the DONE canary reservation; refusing");
    }
    const bound = roundUsd(Math.max(usd, held.usd ?? 0));
    writeLedger(path, {
      ...state,
      measured_bound: { usd: bound, reserved_minutes: roundMinutes(reservedMinutes), source_call: AH_CAMPAIGN.canaryCallId, source_reservation: reservationId, at: when },
    });
    return { recorded: true, usd: bound };
  });
}

// Reserves one acc-ah-protocol call. Refuses (throws, records nothing) when: the halt marker exists, campaign_halt is
// present without owner_resolution (CampaignHalted), an entry is IN_PROGRESS, an unresolved FAILED-STOP entry exists (a
// re-run of exactly that entry is the only exception), the 34-dispatch cap is reached, the 32 protocol calls are used up
// (a non-re-run only), the re-run reserve of 2 is used up or the re-run names an entry that is not eligible or is not the
// same call id AND round, the round already holds 8 protocol calls (non-re-runs, every round 1-4), the projected cost
// reaches US$6.50 (CampaignStopAndReport) or passes US$7.50 (CampaignHardStop), or the projected Gemini minutes pass 300
// (CampaignStopAndReport). The stop-and-report and hard-stop refusals also persist campaign_halt under the lock.
// `worstCaseSeconds` is the RESERVED interval: the scenario cap plus the shutdown margin.
// `rerunOf` is the reservation_id of the failed entry being repeated. Returns
// { calls, reservationId, worst: { minutes, usd }, minutesUsed, estCostUsd, rerun }.
export function reserveAhCall(path, { callId, round, worstCaseSeconds, extraUsd = 0, rerunOf = null, when = new Date().toISOString() }) {
  if (typeof callId !== "string" || callId.length === 0) throw new Error("call id is required; refusing");
  if (!Number.isInteger(round) || round < 1 || round > AH_CAMPAIGN.rounds) throw new Error(`round must be 1..${AH_CAMPAIGN.rounds}; refusing`);
  ahWorstCase({ worstCaseSeconds, extraUsd }); // argument check only: the costed value is set under the lock (measured bound)
  const isRerun = rerunOf !== null && rerunOf !== undefined;
  if (isRerun && (typeof rerunOf !== "string" || rerunOf.length === 0)) throw new Error("re-run names no reservation id; refusing");
  return withAhLedger(path, { refuseHalt: true }, (state) => {
    if (state.campaign_halt && !ownerResolved(state)) {
      throw new CampaignHalted(`campaign halted in the ledger (${state.campaign_halt.kind}: ${state.campaign_halt.reason}); owner resolution required; refusing to reserve a call`);
    }
    if (state.history.some((h) => h && h.status === IN_PROGRESS)) {
      throw new Error("a reservation is in progress (another runner, or a run that did not finalize); refusing to reserve a call");
    }
    assertAhReconciled(state);
    // Unresolved FAILED-STOP entries halt the campaign. Only a re-run of the single eligible entry gets past this.
    const unresolved = state.history.filter((h) => h && h.status === FAILED_STOP && !h.rerun_by);
    const reruns = state.history.filter(isRerunEntry).length;
    let target = null;
    if (isRerun) {
      target = state.history.find((h) => h && h.reservation_id === rerunOf) ?? null;
      if (!target) throw new Error("re-run names no recorded reservation; refusing to reserve a call");
      if (!isRerunEligible(target)) {
        throw new Error("re-run refused: the failed call is not an infra/harness failure with no scenario work and positive coverage (owner ruling 2026-12-18); refusing to reserve a call");
      }
      if (target.call !== callId) throw new Error("re-run must repeat the same call id; refusing to reserve a call");
      if (target.round !== round) throw new Error("re-run must repeat the same round as the failed call; refusing to reserve a call");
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
      // Every round 1-4 holds at most roundSubCap protocol calls. A re-run is not a protocol slot (checked above).
      const protocolInRound = state.history.filter((h) => h && h.round === round && !isRerunEntry(h)).length;
      if (protocolInRound >= AH_CAMPAIGN.roundSubCap) {
        throw new RoundSubCapReached(`round ${round} sub-cap ${AH_CAMPAIGN.roundSubCap} protocol calls reached; refusing`);
      }
    }
    if (state.calls >= AH_CAMPAIGN.hardCalls) throw new CallCapReached(`call cap ${AH_CAMPAIGN.hardCalls} reached; no further live calls`);
    // Sol r11 finding 2: after the canary, every reservation is costed with the MEASURED per-call bound (never the planning
    // rate alone). Refused with no bound in the ledger; nothing is recorded on that refusal.
    const worst = ahWorstCase({ worstCaseSeconds, extraUsd: measuredExtraUsd(state, callId, worstCaseSeconds, extraUsd) });
    // Stop-and-report triggers persist campaign_halt under this lock before the refusal is thrown.
    const persistHalt = (reason) => {
      const next = { ...state, campaign_halt: { kind: "stop-and-report", reason, call: callId, at: new Date().toISOString() } };
      delete next.owner_resolution; // a new halt always needs a fresh owner resolution
      writeLedger(path, next);
    };
    const projectedUsd = roundUsd(state.est_cost_usd + worst.usd);
    if (projectedUsd > AH_CAMPAIGN.hardStopUsd + AH_COST_EPSILON) {
      const reason = `projected cost US$${projectedUsd} passes the US$${AH_CAMPAIGN.hardStopUsd} hard stop`;
      persistHalt(reason);
      throw new CampaignHardStop(`${reason}; call refused, not dispatched`);
    }
    // Reaches OR exceeds the stop line: a projection of exactly US$6.50 is refused.
    if (projectedUsd >= AH_CAMPAIGN.stopAndReportUsd - AH_COST_EPSILON) {
      const reason = `projected cost US$${projectedUsd} reaches the US$${AH_CAMPAIGN.stopAndReportUsd} stop line`;
      persistHalt(reason);
      throw new CampaignStopAndReport(`${reason}; stop and report, call not dispatched`);
    }
    const projectedMinutes = roundMinutes(state.minutes_used + worst.minutes);
    if (projectedMinutes > AH_CAMPAIGN.geminiMinutesCap + AH_COST_EPSILON) {
      const reason = `projected Gemini-active minutes ${projectedMinutes} pass ${AH_CAMPAIGN.geminiMinutesCap}`;
      persistHalt(reason);
      throw new CampaignStopAndReport(`${reason}; stop and report, call not dispatched`);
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

// Finalizes one AH reservation by id. `minutes` is the measured Gemini-active time. It is NOT clamped to the reservation:
// a measurement above the reserved worst case is refused, unless `overrunHalt` is set. With `overrunHalt`, the real
// minutes are charged, the entry becomes HALTED and campaign_halt is recorded. No measurement (null) charges the full
// reserved worst case. The charge is minutes x planning rate plus the reserved bounded extra. A FAILED-STOP keeps the call
// counted and halts the campaign. `failure: { reason, scenarioWorkStarted, heldForReview }` may accompany a FAILED-STOP:
// only reason `infra` or `harness`, scenarioWorkStarted === false and not heldForReview makes the call re-runnable.
// A pre-work failure with no stop rule is the one FAILED-STOP that has no rule. Any other FAILED-STOP needs a rule.
export function finalizeAhReservation(path, reservationId, { status, rule = null, minutes = null, failure = null, overrunHalt = false, haltReason = null, usageUsd = null, when = new Date().toISOString() }) {
  if (typeof reservationId !== "string" || reservationId.length === 0) throw new Error("reservation id is required");
  if (status !== DONE && status !== FAILED_STOP) throw new Error("unknown reservation status; refusing to finalize");
  if (failure !== null && (typeof failure !== "object" || typeof failure.reason !== "string" || failure.reason.length === 0
    || (failure.scenarioWorkStarted !== undefined && typeof failure.scenarioWorkStarted !== "boolean")
    || (failure.heldForReview !== undefined && typeof failure.heldForReview !== "boolean"))) {
    throw new Error("failure must name a reason and a boolean scenarioWorkStarted; refusing to finalize");
  }
  const preWork = failure !== null && rule === null && RERUN_REASONS.has(failure.reason) && failure.scenarioWorkStarted === false;
  if (status === FAILED_STOP && !(preWork || STOP_RULES.has(rule))) throw new Error("unknown stop rule; refusing to mark the call");
  if (failure !== null && status !== FAILED_STOP) throw new Error("a failure reason is only recorded on a FAILED-STOP; refusing to finalize");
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
    const overrun = measured > held.worst_case_minutes + AH_COST_EPSILON;
    if (overrun && !overrunHalt) throw new Error("measured minutes exceed the reserved worst case; refusing to finalize");
    const m = roundMinutes(measured);
    const usd = roundUsd(m * AH_RATE + held.extra_usd);
    if (overrun) {
      // Finding 1: elapsed time past the reserved interval is charged as measured (not clamped) and halts the campaign.
      const reason = `measured ${m} min exceeds the reserved ${held.worst_case_minutes} min; the call ran past its reservation`;
      // The provider stop (rule) stays on the entry: the ledger then shows both the stop and the overrun.
      const entry = { ...held, status: HALTED, minutes: m, usd, halted_at: when, halt_reason: reason, ...(rule ? { stop_rule: rule } : {}), ...usageStamp(usageUsd) };
      const halt = { kind: "HALTED", reason, call: held.call, reservation_id: reservationId, at: when };
      writeLedger(path, nextAhState(state, idx, entry, { minutesDelta: m, usdDelta: usd, halt }));
      return { call: held.call, minutes: m, usd, status: HALTED, minutesUsed: roundMinutes(state.minutes_used + m), estCostUsd: roundUsd(state.est_cost_usd + usd) };
    }
    const stamp = status === FAILED_STOP
      ? {
        stopped_at: when,
        stop_rule: rule,
        ...(failure ? {
          failure_reason: failure.reason,
          scenario_work_started: failure.scenarioWorkStarted ?? null,
          ...(failure.heldForReview === true ? { held_for_review: true } : {}),
        } : {}),
      }
      : { finished_at: when };
    const entry = { ...held, status, minutes: m, usd, ...stamp, ...usageStamp(usageUsd) };
    // A halt reason records campaign_halt in the same locked write; the stop rule stays on the entry.
    const halt = haltReason ? { kind: HALTED, reason: haltReason, call: held.call, reservation_id: reservationId, at: when } : null;
    const next = nextAhState(state, idx, entry, { minutesDelta: m, usdDelta: usd, halt });
    writeLedger(path, next);
    return { call: entry.call, minutes: m, usd, status, minutesUsed: next.minutes_used, estCostUsd: next.est_cost_usd };
  });
}

// Charges the held reservation at its worst case, marks it, and persists campaign_halt, so an unresolved call is never
// under-counted and the campaign cannot continue. Best effort: returns false when the ledger cannot be written (the
// halt marker is then the only protection).
function chargeWorstCaseBestEffort(path, reservationId, reason) {
  try {
    return withAhLedger(path, { refuseHalt: false }, (state) => {
      const idx = state.history.findIndex((h) => h && h.reservation_id === reservationId);
      if (idx < 0 || state.history[idx].status !== IN_PROGRESS || state.history[idx].charged_worst_case === true) return false;
      const held = state.history[idx];
      const entry = { ...held, charged_worst_case: true };
      const halt = { kind: "HALTED", reason, call: held.call, reservation_id: reservationId, at: new Date().toISOString() };
      writeLedger(path, nextAhState(state, idx, entry, { minutesDelta: held.worst_case_minutes, usdDelta: held.worst_case_usd, halt }));
      return true;
    });
  } catch {
    return false;
  }
}

// Records a measured overrun on the held reservation, whatever the coverage outcome: the real minutes are charged (never
// clamped to the reservation) and campaign_halt is written. Returns the HALTED result, or null when the reservation is not
// held in progress or the measured minutes do not pass its worst case (nothing is written then).
export function recordAhOverrun(path, reservationId, { minutes, stopRule = null, usageUsd = null, when = new Date().toISOString() }) {
  if (typeof reservationId !== "string" || reservationId.length === 0) throw new Error("reservation id is required");
  if (!Number.isFinite(minutes) || minutes < 0) throw new Error("measured minutes must be a non-negative number; refusing");
  return withAhLedger(path, { refuseHalt: false }, (state) => {
    const idx = state.history.findIndex((h) => h && h.reservation_id === reservationId);
    if (idx < 0) throw new Error("reservation id not found; refusing to record");
    const held = state.history[idx];
    if (held.status !== IN_PROGRESS || held.charged_worst_case === true) return null;
    const m = roundMinutes(minutes);
    if (!(m > held.worst_case_minutes + AH_COST_EPSILON)) return null;
    const usd = roundUsd(m * AH_RATE + held.extra_usd);
    const reason = `measured ${m} min exceeds the reserved ${held.worst_case_minutes} min; the call ran past its reservation`;
    const entry = { ...held, status: HALTED, minutes: m, usd, halted_at: when, halt_reason: reason, ...(stopRule ? { stop_rule: stopRule } : {}), ...usageStamp(usageUsd) };
    const halt = { kind: "HALTED", reason, call: held.call, reservation_id: reservationId, at: when };
    writeLedger(path, nextAhState(state, idx, entry, { minutesDelta: m, usdDelta: usd, halt }));
    return { call: held.call, minutes: m, usd, status: HALTED, minutesUsed: roundMinutes(state.minutes_used + m), estCostUsd: roundUsd(state.est_cost_usd + usd) };
  });
}

// Settles the run's one AH reservation. A stop rule marks it FAILED-STOP. A pre-work failure (`failure` with reason infra
// or harness and scenarioWorkStarted false, and no stop rule) is FAILED-STOP with no rule. It is re-runnable ONLY with
// positive coverage (logComplete true). Without it, it is held_for_review: FAILED-STOP, charged at worst case, never
// re-runnable. DONE requires log coverage and no stop. `minutes` is the real elapsed time (never clamped): above the
// reservation it is HALTED. Any other outcome, or a ledger that cannot be written, holds the reservation at worst case,
// writes a halt marker and records campaign_halt, so the ledger refuses every later reservation. Never throws.
export function settleAhRun(path, reservationId, { stopRule = null, logComplete, minutes, failure = null, usageUsd = null, when = new Date().toISOString() }) {
  // Overrun first: a measured time past the reservation is recorded as HALTED with the real minutes before any
  // missing-coverage outcome is chosen, so no coverage outcome can erase it. A ledger error here falls through to the
  // normal path below, which fails the same way and takes the worst-case hold.
  if (Number.isFinite(minutes)) {
    let overrun = null;
    try { overrun = recordAhOverrun(path, reservationId, { minutes, stopRule, usageUsd, when }); } catch { overrun = null; }
    if (overrun) {
      return { recorded: true, halted: true, halt: HALTED, haltMarker: null, ledgerMessage: `HALTED: ${overrun.minutes} min measured against the reservation; campaign_halt recorded (US$${overrun.usd})` };
    }
  }
  const preWorkFailure = !stopRule && failure !== null;
  const status = stopRule || preWorkFailure ? FAILED_STOP : (logComplete ? DONE : null);
  const heldForReview = preWorkFailure && logComplete !== true;
  // A stop rule with unproven shutdown or log coverage (logComplete is not true) charges the worst case and records
  // campaign_halt; the stop rule stays on the entry. A proven stop keeps the measured minutes and records no halt.
  // Every unproven outcome (a stop rule or a pre-work failure, shutdown or coverage not proven) records campaign_halt in
  // the same locked update as the worst-case charge. The stop rule, when there is one, stays on the entry.
  const unprovenOutcome = logComplete !== true;
  const haltText = stopRule
    ? `stop rule ${stopRule} fired and shutdown or log coverage was not proven; worst case charged`
    : "pre-work failure with shutdown or log coverage not proven; worst case charged";
  try {
    if (status === null) throw new Error("worker log coverage not established");
    const fin = finalizeAhReservation(path, reservationId, {
      usageUsd,
      status,
      rule: stopRule,
      // Held for review and an unproven stop: the worst case is charged, not the measured minutes of an unproven run.
      minutes: heldForReview || unprovenOutcome ? null : (minutes ?? null),
      failure: preWorkFailure ? { ...failure, heldForReview } : null,
      overrunHalt: true,
      haltReason: unprovenOutcome ? haltText : null,
      when,
    });
    if (fin.status === HALTED) {
      return { recorded: true, halted: true, halt: HALTED, haltMarker: null, ledgerMessage: `HALTED: ${fin.minutes} min measured against the reservation; campaign_halt recorded (US$${fin.usd})` };
    }
    return {
      recorded: true,
      halted: status === FAILED_STOP,
      halt: unprovenOutcome ? HALTED : null,
      haltMarker: null,
      ledgerMessage: `${status} recorded (${fin.minutes} min, US$${fin.usd})${heldForReview ? "; held_for_review, not re-runnable" : ""}${unprovenOutcome ? "; worst case charged, campaign_halt recorded" : ""}`,
    };
  } catch (err) {
    const msg = String(err && err.message ? err.message : err).slice(0, 160);
    const charged = chargeWorstCaseBestEffort(path, reservationId, `shutdown or log coverage not proven (${status ?? "no outcome"})`);
    const halted = writeHaltMarker(path, { reason: "finalize failed", reservation_id: reservationId, outcome: status ?? "HELD", stop_rule: stopRule });
    return {
      recorded: false,
      halted,
      halt: HALTED,
      haltMarker: halted ? haltPathFor(path) : null,
      ledgerMessage: `ledger NOT finalized: ${msg}; reservation stays IN_PROGRESS; worst case ${charged ? "charged" : "NOT charged (ledger unwritable)"}`,
    };
  }
}
