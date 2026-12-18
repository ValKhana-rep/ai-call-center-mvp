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
import { existsSync, readFileSync, renameSync, writeFileSync, openSync, closeSync, unlinkSync, statSync, readdirSync } from "node:fs";
import { isAbsolute, dirname, basename, join } from "node:path";
import { randomUUID } from "node:crypto";
import { STOP_RULE_NAMES } from "./stoprules.mjs";
import { AH_CAMPAIGN, AH_COST_EPSILON, AH_SPEND, LEGACY_CAMPAIGN_ID, roundUsd, roundMinutes, reservedCallUsd, sharedReserveUsd, breachAllowanceUsd } from "./campaigns.mjs";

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
// A second stop that finds the marker already in place is NOT dropped (Opus r1 halts): it is written to a unique sidecar file
// (`<ledger>.halt.extra-<uuid>`) that resolveHaltMarker folds into the ledger together with the marker.
export function writeHaltMarker(path, info) {
  const halt = haltPathFor(path);
  const body = JSON.stringify({ ...info, halted_at: new Date().toISOString() }, null, 2) + "\n";
  try {
    writeFileSync(halt, body, { flag: "wx" });
    return true;
  } catch (err) {
    if (!(err && err.code === "EEXIST")) return false;
    try { writeFileSync(`${halt}.extra-${randomUUID()}`, body, { flag: "wx" }); } catch { /* the marker itself still blocks */ }
    return true;
  }
}

// The sidecar markers next to the halt marker (second stops that arrived while a marker existed).
function haltSidecars(path) {
  const halt = haltPathFor(path);
  try {
    return readdirSync(dirname(halt)).filter((n) => n.startsWith(`${basename(halt)}.extra-`)).map((n) => join(dirname(halt), n)).sort();
  } catch {
    return [];
  }
}

// True while the halt marker or any sidecar exists: either one blocks (a sidecar alone is a gate too).
function haltFilesPresent(path) {
  return existsSync(haltPathFor(path)) || haltSidecars(path).length > 0;
}

// Every halt file beside the ledger (the marker, then each sidecar) with its parsed reason and rule, for --show-halts.
// A file that does not parse, or has no reason, is listed as unreadable. Read-only.
export function haltFileReport(path) {
  const halt = haltPathFor(path);
  const files = [...(existsSync(halt) ? [halt] : []), ...haltSidecars(path)];
  return files.map((file) => {
    try {
      const m = JSON.parse(readFileSync(file, "utf8"));
      if (m && typeof m.reason === "string" && m.reason.length > 0) return { file, reason: m.reason, rule: m.rule ?? null, unreadable: false };
    } catch { /* reported as unreadable below */ }
    return { file, reason: null, rule: null, unreadable: true };
  });
}

// The operator order while a halt marker exists: the marker is resolved first, because a clear is refused until it is.
export const haltClearSteps = (haltId) => `resolve the marker first with --resolve-halt-marker "<note>", then clear with --clear-campaign-halt "<note>" --halt-id ${haltId}`;

// Test seam: runs inside the ledger lock, before the in-lock halt checks (a test writes a marker here to simulate a racing writer).
export const ahLedgerHooks = { afterLock: null };

// The durable halt state, read without the lock (F4). Returns a reason string when the halt marker file exists or the ledger holds a
// campaign_halt without a current owner resolution, or when the state cannot be read (fail closed); null when neither holds.
export function durableHaltReason(path) {
  if (!path) return null;
  if (haltFilesPresent(path)) return "halt marker present";
  try {
    const state = readCounter(path);
    if (state && state.campaign_halt && !ownerResolved(state)) return `campaign_halt ${String(state.campaign_halt.kind)} present`;
  } catch {
    return "ledger unreadable";
  }
  return null;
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
// A separate ledger shape: `campaign: "acc-ah-protocol"`, cap 34 (32 protocol calls + a re-run reserve of 2), no call1 binding,
// per-round counts, Gemini-active `minutes_used`, and `est_cost_usd`. Nothing here calls a provider.
//
// Spend cap (S2-7 Sol r12, spec section 1). Every reservation is R = C + shared (lib/campaigns.mjs reservedCallUsd, US$1.56).
// Admission requires, on the reserved worst case:
//   est + R < stopAndReportUsd (6.50)          the stop-and-report line, persisted as campaign_halt; and
//   est + R + A <= hardStopUsd (7.50)          the hard cap, with the breach allowance A (two full-window turns).
// est includes every open shared-cost reservation. A is null while the model's context window is unconfirmed, and then every
// reservation is refused (ContextWindowUnconfirmed). The charge of a settled call is max(measured call usage, minutes x rate)
// plus the shared reserve, in the same locked write that records the outcome and any halt. Missing evidence charges R.
//
// Canary gate (finding 2). Until the round-1 AH-01 canary has passed (state.canary.passed === true), the only admitted
// reservations are the canary itself (round 1, not a re-run) and a re-run of that canary after an infra/harness pre-work failure.
// Every other reservation throws CanaryRequired and records nothing. A failed canary with work started halts as canary-failed and
// needs acceptCanary (the owner's --accept-canary, after Council review).
//
// Provider stops (finding 4). The run writes the halt marker BEFORE any other side effect (writeHaltMarker, no lock). The
// reservation re-checks the marker inside the lock immediately before its write. resolveHaltMarker moves the marker into the
// ledger as campaign_halt and removes the file.
//
// Room binding (finding 3) is enforced by the caller: the usage and call-log watchers accept only records for the dispatched room.
//
// Stop lines and re-runs are as before: a re-run names the FAILED-STOP entry it repeats (rerunOf), it is allowed only for an
// infra/harness failure with no scenario work and positive coverage, and at most 2 re-runs are used.

// Refused because the reservation would reach the US$6.50 stop line. The campaign pauses for an owner report.
export class CampaignStopAndReport extends Error {}
// Refused because the reservation would pass the US$7.50 hard cap. Never reached through a reservation.
export class CampaignHardStop extends Error {}
// Refused because the round already holds the per-round sub-cap of protocol calls.
export class RoundSubCapReached extends Error {}
// Refused because the ledger holds campaign_halt and no owner_resolution has been set.
export class CampaignHalted extends Error {}
// Refused because the canary gate is closed: only the round-1 AH-01 canary (and its re-run) may reserve.
export class CanaryRequired extends Error {}
// Refused because the model's input context window (AH_SPEND.modelContextTokens) is not confirmed, so A is unknown.
export class ContextWindowUnconfirmed extends Error {}
// Refused because a finalized AH entry is not marked usage_reconciled (legacy entries only; every settle writes the marker).
export class UnreconciledEntry extends Error {}

// Failure reasons that may be re-run, and only when no scenario work started and coverage was positive.
export const RERUN_REASONS = Object.freeze(new Set(["infra", "harness"]));
const isRerunEntry = (h) => Boolean(h) && h.rerun_of !== undefined && h.rerun_of !== null;
const isRerunEligible = (h) =>
  Boolean(h) && h.status === FAILED_STOP && RERUN_REASONS.has(h.failure_reason) && h.scenario_work_started === false
  && h.held_for_review !== true && !h.rerun_by;
// An owner resolution counts only for the halt it resolved (F3): clearAhCampaignHalt binds it to the halt's id, and a resolution
// bound to another halt is never current. A hand-written resolution without a binding (the README allows it) still counts.
const currentResolved = (state) => typeof state.owner_resolution === "string" && state.owner_resolution.trim().length > 0
  && (state.owner_resolution_for === undefined || (Boolean(state.campaign_halt) && state.owner_resolution_for === state.campaign_halt.id));
// Every other unresolved halt waits in pending_halts (never dropped). The campaign is released only when the current halt is
// resolved AND no halt is pending: a clear resolves one halt and promotes the next pending one as a fresh halt.
const pendingHalts = (state) => (Array.isArray(state.pending_halts) ? state.pending_halts : []);
const ownerResolved = (state) => currentResolved(state) && pendingHalts(state).length === 0;
// What the CLI shows for a halt: its id (for --halt-id), kind and rule.
export const haltBrief = (h) => (h ? { id: h.id ?? null, kind: h.kind ?? null, rule: h.rule ?? null } : null);
// Installs a FRESH halt on `next`: it replaces any older halt (resolved or not) and drops every trace of an older owner resolution,
// so the new stop needs its own --clear-campaign-halt. The old halt is kept in superseded_halts as history.
// An older halt that is still UNRESOLVED is never dropped: it moves to pending_halts and needs its own clear.
function setFreshHalt(next, halt) {
  if (next.campaign_halt) {
    if (currentResolved(next)) next.superseded_halts = [...(Array.isArray(next.superseded_halts) ? next.superseded_halts : []), next.campaign_halt];
    else next.pending_halts = [...pendingHalts(next), { ...next.campaign_halt, id: next.campaign_halt.id ?? randomUUID() }];
  }
  next.campaign_halt = { ...halt, id: randomUUID() };
  delete next.owner_resolution;
  delete next.owner_resolution_at;
  delete next.owner_resolution_for;
  return next;
}

// Records a halt that must not displace the current one: when the current halt is unresolved, the new one is queued in
// pending_halts (skipped when the same kind and rule is already current or pending); otherwise it becomes the current halt.
function queueOrInstallHalt(next, halt) {
  const same = (h) => h && h.kind === halt.kind && (h.rule ?? null) === (halt.rule ?? null);
  if (next.campaign_halt && !currentResolved(next)) {
    if (same(next.campaign_halt) || pendingHalts(next).some(same)) return next;
    next.pending_halts = [...pendingHalts(next), { ...halt, id: randomUUID() }];
    return next;
  }
  return setFreshHalt(next, halt);
}

const AH_RATE = AH_CAMPAIGN.usdPerActiveMinute;
const AH_RESERVED_MIN_SECONDS = AH_CAMPAIGN.minCallSeconds;
const AH_RESERVED_MAX_SECONDS = AH_CAMPAIGN.maxCallSeconds + AH_CAMPAIGN.shutdownMarginSeconds;

// The worst case of one reserved interval (scenario cap plus shutdown margin): minutes, and R = C + shared in US$.
export function ahWorstCase({ worstCaseSeconds }) {
  if (!Number.isInteger(worstCaseSeconds) || worstCaseSeconds < AH_RESERVED_MIN_SECONDS || worstCaseSeconds > AH_RESERVED_MAX_SECONDS) {
    throw new Error(`reserved interval must be ${AH_RESERVED_MIN_SECONDS}..${AH_RESERVED_MAX_SECONDS} seconds for ${AH_CAMPAIGN.id} (scenario cap plus the ${AH_CAMPAIGN.shutdownMarginSeconds} s shutdown margin); refusing`);
  }
  const minutes = roundMinutes(worstCaseSeconds / 60);
  return { minutes, usd: reservedCallUsd(), callUsd: AH_SPEND.perCallCeilingUsd, sharedUsd: sharedReserveUsd() };
}

// The admission rule, pure. `estUsd` is the settled total plus every open shared reservation. Returns the verdict and the
// projections. Throws ContextWindowUnconfirmed when the breach allowance is unknown (no reservation can be admitted then).
export function admitAhProjection({ estUsd, reservedUsd = reservedCallUsd(), breachUsd = breachAllowanceUsd() }) {
  if (!Number.isFinite(breachUsd)) {
    throw new ContextWindowUnconfirmed("the model's input context window is not confirmed (AH_SPEND.modelContextTokens); every reservation is refused until it is cited");
  }
  const projected = roundUsd(estUsd + reservedUsd);
  const hard = roundUsd(projected + breachUsd);
  if (hard > AH_CAMPAIGN.hardStopUsd + AH_COST_EPSILON) return { verdict: "hard-stop", projected, hard };
  if (projected >= AH_CAMPAIGN.stopAndReportUsd - AH_COST_EPSILON) return { verdict: "stop-and-report", projected, hard };
  return { verdict: "admit", projected, hard };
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
  if (refuseHalt && haltFilesPresent(path)) throw new CampaignHalted("campaign halted (halt marker present); refusing");
  const release = acquireLock(path);
  try {
    if (ahLedgerHooks.afterLock) ahLedgerHooks.afterLock(path);
    // The same check again inside the lock: a marker or sidecar written while this runner waited for the lock still refuses.
    if (refuseHalt && haltFilesPresent(path)) throw new CampaignHalted("campaign halted (halt marker present); refusing");
    const state = readCounter(path);
    assertAhLedgerShape(state);
    return fn(state);
  } finally {
    release();
  }
}

// Open shared-cost reservations (IN_PROGRESS) and their total. They count in every projection and block call reservations.
const openShared = (state) => (Array.isArray(state.shared_costs) ? state.shared_costs : []).filter((s) => s && s.status === IN_PROGRESS);
const openSharedUsd = (state) => roundUsd(openShared(state).reduce((sum, s) => sum + s.usd, 0));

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
    open_shared_usd: openSharedUsd(state),
    stop_and_report_usd_remaining: roundUsd(AH_CAMPAIGN.stopAndReportUsd - state.est_cost_usd),
    canary_passed: state.canary?.passed === true,
    campaign_halt: state.campaign_halt ?? null,
    pending_halts: pendingHalts(state).length,
    pending_halt_list: pendingHalts(state).map(haltBrief),
    campaign_halt_brief: haltBrief(state.campaign_halt),
    owner_resolution: ownerResolved(state) ? state.owner_resolution : null,
    // A FAILED-STOP that a re-run has superseded (rerun_by set) no longer halts the campaign.
    halted: haltActive || state.history.some((h) => h && (h.status === IN_PROGRESS || (h.status === FAILED_STOP && !h.rerun_by))),
  };
}

// Refuses while ANY finalized AH entry lacks the usage_reconciled marker (legacy entries only).
const isUnreconciled = (h) => Boolean(h) && h.status !== IN_PROGRESS && h.usage_reconciled !== true;
export function assertAhReconciled(state) {
  const h = state.history.find(isUnreconciled);
  if (h) throw new UnreconciledEntry(`reservation ${h.reservation_id} (call ${h.call}) is finalized without its usage record; refusing`);
}

// Persists a provider stop observed BEFORE any reservation as campaign_halt, with NO call slot charged. Every later invocation
// then refuses at reservation (CampaignHalted) until clearAhCampaignHalt names an owner resolution.
export function recordAhProviderStop(path, { rule, when = new Date().toISOString() }) {
  if (!STOP_RULES.has(rule)) throw new Error("unknown stop rule; refusing to record the provider stop");
  return withAhLedger(path, { refuseHalt: false }, (state) => {
    const next = setFreshHalt({ ...state }, { kind: "provider-stop", reason: `provider stop ${rule} observed before any reservation; no call was dispatched`, rule, at: when });
    writeLedger(path, next);
    return { rule, recorded: true, haltId: next.campaign_halt.id };
  });
}

// The same, retried: 3 attempts 250 ms apart (spec), because the ledger lock may be held briefly by another process.
export async function recordAhProviderStopRetrying(path, args, { attempts = 3, delayMs = 250, sleep = (ms) => new Promise((r) => setTimeout(r, ms)) } = {}) {
  let lastErr = null;
  for (let i = 0; i < attempts; i++) {
    try {
      return recordAhProviderStop(path, args);
    } catch (err) {
      lastErr = err;
      if (i < attempts - 1) await sleep(delayMs);
    }
  }
  throw lastErr;
}

// The explicit operator clear: sets owner_resolution on an existing campaign_halt. Refused when the halt marker file exists
// (that marker needs resolveHaltMarker first) and when a reservation is in progress. Never charges a call.
export function clearAhCampaignHalt(path, resolution, { when = new Date().toISOString(), haltId = null } = {}) {
  if (typeof resolution !== "string" || resolution.trim().length < 8) {
    throw new Error("owner resolution must be a sentence of at least 8 characters; refusing to clear the halt");
  }
  if (haltFilesPresent(path)) throw new Error("halt marker file present; resolve it with --resolve-halt-marker first; refusing to clear");
  return withAhLedger(path, { refuseHalt: false }, (state) => {
    // Re-checked inside the lock: a marker written while this command waited for the lock still refuses.
    if (haltFilesPresent(path)) throw new Error("halt marker file present; resolve it with --resolve-halt-marker first; refusing to clear");
    if (state.history.some((h) => h && h.status === IN_PROGRESS)) throw new Error("a reservation is in progress; refusing to clear");
    assertAhReconciled(state);
    if (!state.campaign_halt) return { cleared: false, halt: null };
    if (state.campaign_halt.id === undefined) { // legacy halt: bind its id now and persist it, so a refused --halt-id still leaves a stable id to read
      state = { ...state, campaign_halt: { ...state.campaign_halt, id: randomUUID() } };
      writeLedger(path, state);
    }
    // A clear resolves only the halt it names (haltId), or the current halt; it never releases another unresolved halt.
    if (haltId !== null && haltId !== state.campaign_halt.id) throw new Error(`the current halt is ${state.campaign_halt.id}, not ${haltId}; refusing to clear`);
    const resolved = state.campaign_halt;
    const queue = pendingHalts(state);
    if (queue.length > 0) {
      // Resolve this halt, then promote the next pending one as a FRESH halt: the campaign stays halted until it is cleared too.
      const [promoted, ...rest] = queue;
      const next = { ...state, superseded_halts: [...(Array.isArray(state.superseded_halts) ? state.superseded_halts : []), { ...resolved, resolution: resolution.trim(), resolved_at: when }], pending_halts: rest, campaign_halt: { ...promoted, id: promoted.id ?? randomUUID() } };
      delete next.owner_resolution;
      delete next.owner_resolution_at;
      delete next.owner_resolution_for;
      writeLedger(path, next);
      return { cleared: true, halt: resolved, promoted: next.campaign_halt, remaining: rest.length };
    }
    writeLedger(path, { ...state, owner_resolution: resolution.trim(), owner_resolution_at: when, owner_resolution_for: state.campaign_halt.id ?? null });
    return { cleared: true, halt: resolved };
  });
}

// Moves a provider stop from the halt marker file into the ledger (finding 4). The marker is recorded in
// state.halt_marker_history; campaign_halt is set from it when no unresolved campaign_halt exists; then the file is renamed.
// Refused without a note of at least 8 characters.
export function resolveHaltMarker(path, note, { when = new Date().toISOString() } = {}) {
  if (typeof note !== "string" || note.trim().length < 8) throw new Error("resolution note must be a sentence of at least 8 characters; refusing");
  const halt = haltPathFor(path);
  if (!haltFilesPresent(path)) return { resolved: false, marker: null };
  return withAhLedger(path, { refuseHalt: false }, (state) => {
    // An empty or corrupt file is a halt too (reason "unreadable marker"), its raw bytes kept in the ledger record: it never deadlocks.
    const readMarker = (p) => {
      let raw = "";
      try { raw = readFileSync(p, "utf8"); } catch { /* unreadable: treated as empty */ }
      try {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed;
      } catch { /* falls through */ }
      return { reason: "unreadable marker", raw };
    };
    const history = [...(Array.isArray(state.halt_marker_history) ? state.halt_marker_history : [])];
    const next = { ...state, halt_marker_history: history };
    const stamp = when.replace(/[^0-9A-Za-z]/g, "");
    // The marker is NOT assumed newer than the ledger's halt (Opus r1 halts): an UNRESOLVED halt already in the ledger stays primary
    // and the marker's halt is queued in pending_halts (or skipped when the same kind and rule is already there), so resolving
    // an older marker never releases a newer unreviewed stop. A resolved or absent halt is replaced by the marker's fresh halt.
    const fold = (m) => {
      history.push({ ...m, resolution: note.trim(), resolved_at: when });
      queueOrInstallHalt(next, { kind: String(m.reason ?? "halt-marker"), reason: `halt marker resolved into the ledger (${String(m.reason ?? "unknown")})`, rule: m.rule ?? null, at: when });
    };
    let first = null;
    let counter = 0;
    // Pass 1 takes the main marker and the sidecars present now; the sidecars are RE-SCANNED after the rename (a writer that hit
    // EEXIST just before it) and folded in too, until none is left. A sidecar with no main marker is resolved the same way.
    const seen = new Set();
    for (let pass = 0; pass < 5; pass++) {
      const files = [];
      if (pass === 0 && existsSync(halt)) files.push(halt);
      for (const p of haltSidecars(path)) if (!seen.has(p)) files.push(p);
      if (files.length === 0) break;
      for (const p of files) {
        seen.add(p);
        const m = readMarker(p);
        if (first === null) first = m;
        fold(m);
      }
      writeLedger(path, next);
      for (const p of files) {
        try { renameSync(p, p === halt ? `${halt}.resolved-${stamp}` : `${halt}.resolved-${stamp}-extra${counter++}`); } catch { /* idempotent on a re-run */ }
      }
    }
    return first === null ? { resolved: false, marker: null } : { resolved: true, marker: first, halt: next.campaign_halt ?? null, pending: pendingHalts(next).map(haltBrief) };
  });
}

// Gives every id-less halt (the current campaign_halt and any pending halt, written before ids existed) a stable id, persisted under
// the lock, so --show-halts prints an id that --clear-campaign-halt --halt-id accepts. Returns true when the ledger changed.
export function assignLegacyHaltIds(path) {
  return withAhLedger(path, { refuseHalt: false }, (state) => {
    const legacyCurrent = Boolean(state.campaign_halt) && state.campaign_halt.id === undefined;
    const legacyPending = pendingHalts(state).some((h) => h.id === undefined);
    if (!legacyCurrent && !legacyPending) return false;
    const next = { ...state };
    if (legacyCurrent) next.campaign_halt = { ...state.campaign_halt, id: randomUUID() };
    if (legacyPending) next.pending_halts = pendingHalts(state).map((h) => (h.id === undefined ? { ...h, id: randomUUID() } : h));
    writeLedger(path, next);
    return true;
  });
}

// Explicit owner acceptance of a failed canary (spec section 3.4, --accept-canary). Sets canary.passed and clears only the
// canary-failed halt. Refused while a reservation is in progress or the halt marker exists.
export function acceptCanary(path, note, { when = new Date().toISOString() } = {}) {
  if (typeof note !== "string" || note.trim().length < 8) throw new Error("accept-canary note must be a sentence of at least 8 characters; refusing");
  if (haltFilesPresent(path)) throw new Error("halt marker file present; resolve it first; refusing to accept the canary");
  return withAhLedger(path, { refuseHalt: false }, (state) => {
    // Re-checked inside the lock: a marker written while this command waited for the lock still refuses.
    if (haltFilesPresent(path)) throw new Error("halt marker file present; resolve it first; refusing to accept the canary");
    if (!state.canary) throw new Error("no canary is recorded in the ledger; refusing to accept");
    if (state.history.some((h) => h && h.status === IN_PROGRESS)) throw new Error("a reservation is in progress; refusing to accept the canary");
    const next = { ...state, canary: { ...state.canary, passed: true, owner_acceptance: { note: note.trim(), at: when } } };
    if (state.campaign_halt?.kind === "canary-failed") {
      // Only the canary-failed halt is removed. An unresolved halt it displaced (kept in pending_halts) is promoted, never released.
      const [promoted, ...rest] = pendingHalts(state);
      delete next.campaign_halt;
      delete next.owner_resolution;
      delete next.owner_resolution_at;
      delete next.owner_resolution_for;
      if (promoted) { next.campaign_halt = { ...promoted, id: promoted.id ?? randomUUID() }; next.pending_halts = rest; }
    }
    writeLedger(path, next);
    return { accepted: true, canary: next.canary };
  });
}

// Shared one-time costs (spec section 3.5). A shared reservation is IN_PROGRESS until settled, counts in every projection and
// blocks call reservations. Settling charges the measured cost, or the full reserve when none is measured.
export const SHARED_COST_KINDS = Object.freeze(new Set(["tts-lines", "wren-extra"]));
// F2: a shared reservation needs an ENFORCEABLE upper bound, computed from the work's own hard limits, and the caller must pass
// the returned boundUsd to the work so the work stops at it.
//   tts-lines : the free TTS model costs 0, but the reservation still needs an explicit `maxUsd` bound (the reserved amount).
//   wren-extra: `maxTokens` x the configured OpenRouter rate (`ratePerMillionUsd`), the work's real worst case. It is never
//               clamped; `maxUsd`, when given, must not be below it (otherwise the reservation is refused).
// A call without a positive bound is refused. Returns { id, usd, boundUsd } (usd === boundUsd).
export function sharedCostBound({ kind, maxUsd = null, maxTokens = null, ratePerMillionUsd = null }) {
  if (kind === "tts-lines") {
    if (!Number.isFinite(maxUsd) || maxUsd <= 0) throw new Error("tts-lines needs an explicit positive maxUsd bound (the free TTS model costs 0 but is still bounded); refusing");
    return roundUsd(maxUsd);
  }
  if (kind === "wren-extra") {
    if (!Number.isInteger(maxTokens) || maxTokens <= 0) throw new Error("wren-extra needs maxTokens (the work's hard token limit); refusing");
    if (!Number.isFinite(ratePerMillionUsd) || ratePerMillionUsd <= 0) throw new Error("wren-extra needs the configured OpenRouter rate (ratePerMillionUsd); refusing");
    // The bound is the work's ACTUAL worst case, tokens x rate; it is never clamped to a smaller figure (a smaller figure would not
    // be enforced by anything). A maxUsd below that worst case refuses.
    const worst = (maxTokens * ratePerMillionUsd) / 1e6;
    if (maxUsd !== null && maxUsd !== undefined) {
      if (!Number.isFinite(maxUsd) || maxUsd <= 0) throw new Error("wren-extra maxUsd must be positive; refusing");
      if (worst > maxUsd + AH_COST_EPSILON) throw new Error(`wren-extra worst case US$${roundUsd(worst)} (maxTokens x rate) exceeds maxUsd US$${maxUsd}; lower maxTokens or raise maxUsd; refusing`);
    }
    return roundUsd(Math.max(worst, 1e-6));
  }
  throw new Error("unknown shared cost kind; refusing");
}

export function reserveAhSharedCost(path, { kind, maxUsd = null, maxTokens = null, ratePerMillionUsd = null, contextTokens = AH_SPEND.modelContextTokens, when = new Date().toISOString() }) {
  if (!SHARED_COST_KINDS.has(kind)) throw new Error("unknown shared cost kind; refusing");
  const reserved = sharedCostBound({ kind, maxUsd, maxTokens, ratePerMillionUsd });
  if (!(reserved > 0)) throw new Error("shared cost bound must be a positive number; refusing");
  return withAhLedger(path, { refuseHalt: true }, (state) => {
    if (state.campaign_halt && !ownerResolved(state)) throw new CampaignHalted(`campaign halted (${state.campaign_halt.kind}); owner resolution required; refusing`);
    if (state.history.some((h) => h && h.status === IN_PROGRESS)) throw new Error("a call reservation is in progress; refusing a shared cost");
    if (openShared(state).length > 0) throw new Error("a shared cost is already in progress; refusing");
    assertAhReconciled(state);
    const { verdict, projected } = admitAhProjection({ estUsd: roundUsd(state.est_cost_usd), reservedUsd: reserved, breachUsd: breachAllowanceUsd(contextTokens) });
    if (verdict !== "admit") {
      writeLedger(path, setFreshHalt({ ...state }, { kind: "stop-and-report", reason: `shared cost ${kind} projected US$${projected}: ${verdict}`, at: when }));
      throw verdict === "hard-stop" ? new CampaignHardStop("shared cost passes the hard stop; refused") : new CampaignStopAndReport("shared cost reaches the stop line; refused");
    }
    const id = randomUUID();
    writeLedger(path, { ...state, shared_costs: [...(state.shared_costs ?? []), { id, kind, usd: reserved, bound_usd: reserved, status: IN_PROGRESS, reserved_at: when }] });
    return { id, usd: reserved, boundUsd: reserved };
  });
}

// The halt a settlement or finalize owes for its new total, or null: above the hard cap, or at the stop line. Always a FRESH halt.
function crossingHalt(newEst, base) {
  if (newEst > AH_CAMPAIGN.hardStopUsd + AH_COST_EPSILON) return { kind: "hard-cap-exceeded", reason: `total US$${newEst} exceeds the US$${AH_CAMPAIGN.hardStopUsd} hard cap`, ...base };
  if (newEst >= AH_CAMPAIGN.stopAndReportUsd - AH_COST_EPSILON) return { kind: "stop-and-report", reason: `total US$${newEst} reaches the US$${AH_CAMPAIGN.stopAndReportUsd} stop line`, ...base };
  return null;
}

// Measured above the reserved bound is a breach (F2b): the measured amount is charged, a FRESH shared-overrun halt is persisted
// (replacing any older, even resolved, halt and its resolution) and the halt marker is written. A crossing of 6.50 or 7.50 also
// persists a fresh halt (F2c).
export function settleAhSharedCost(path, id, { measuredUsd = null, when = new Date().toISOString() } = {}) {
  return withAhLedger(path, { refuseHalt: false }, (state) => {
    const list = Array.isArray(state.shared_costs) ? state.shared_costs : [];
    const idx = list.findIndex((s) => s && s.id === id);
    if (idx < 0) throw new Error("shared cost id not found; refusing to settle");
    const held = list[idx];
    if (held.status !== IN_PROGRESS) throw new Error("shared cost is not in progress; refusing to settle again");
    // No measured value: refused (the reservation stays open). Silently charging the reserve would under-record a real overrun.
    if (measuredUsd === null || !Number.isFinite(measuredUsd) || measuredUsd < 0) throw new Error("a measured cost (US$, non-negative) is required to settle a shared cost; refusing");
    const charge = roundUsd(measuredUsd);
    const overrun = charge > held.usd + AH_COST_EPSILON;
    const est = roundUsd(state.est_cost_usd + charge);
    const next = {
      ...state,
      est_cost_usd: est,
      shared_costs: list.map((s, i) => (i === idx ? { ...held, status: DONE, measured_usd: measuredUsd, charged_usd: charge, ...(overrun ? { overrun: true } : {}), settled_at: when } : s)),
    };
    const base = { shared_cost_id: id, at: when };
    const crossing = crossingHalt(est, base);
    // Every applicable cause is recorded: the first is primary, the rest are listed in `also`.
    const causes = [];
    if (overrun) causes.push({ kind: "shared-overrun", reason: `shared cost ${held.kind} measured US$${charge} above its reserved bound US$${held.usd}; the campaign is halted for review`, ...base });
    if (crossing) causes.push(crossing);
    const halt = causes.length > 0 ? { ...causes[0], ...(causes.length > 1 ? { also: causes.slice(1).map((c) => c.kind) } : {}) } : null;
    if (halt) setFreshHalt(next, halt);
    writeLedger(path, next);
    const markerReasons = [overrun ? "shared-overrun" : null, crossing && crossing.kind === "hard-cap-exceeded" ? "hard-cap-exceeded" : null].filter(Boolean);
    if (markerReasons.length > 0) writeHaltMarker(path, { reason: markerReasons[0], reasons: markerReasons, shared_cost_id: id });
    return { charged: charge, estCostUsd: est, halt: halt?.kind ?? null };
  });
}

// Reserves one acc-ah-protocol call. Refuses (throws, records nothing) when: the model's context window is unconfirmed
// (ContextWindowUnconfirmed); the halt marker exists; campaign_halt is present without owner_resolution (CampaignHalted); a
// reservation or a shared cost is IN_PROGRESS; the canary gate is closed and this is not the canary or its re-run (CanaryRequired);
// an unresolved FAILED-STOP exists (a re-run of exactly that entry is the only exception); the 34-dispatch cap, the 32 protocol
// calls, the re-run reserve or the round sub-cap is used up; a re-run names an entry that is not eligible; the projection
// reaches US$6.50 (CampaignStopAndReport) or passes US$7.50 with the breach allowance (CampaignHardStop); or the projected
// Gemini minutes pass 300 (CampaignStopAndReport). The stop refusals persist campaign_halt under the lock.
// `worstCaseSeconds` is the RESERVED interval: the scenario cap plus the shutdown margin. `rerunOf` names the failed entry.
export function reserveAhCall(path, { callId, round, worstCaseSeconds, rerunOf = null, contextTokens = AH_SPEND.modelContextTokens, when = new Date().toISOString() }) {
  if (typeof callId !== "string" || callId.length === 0) throw new Error("call id is required; refusing");
  if (!Number.isInteger(round) || round < 1 || round > AH_CAMPAIGN.rounds) throw new Error(`round must be 1..${AH_CAMPAIGN.rounds}; refusing`);
  ahWorstCase({ worstCaseSeconds }); // argument check; the costed value is the fixed R
  const breachUsd = breachAllowanceUsd(contextTokens);
  if (breachUsd === null) {
    throw new ContextWindowUnconfirmed("the model's input context window is not confirmed (AH_SPEND.modelContextTokens); every reservation is refused");
  }
  const isRerun = rerunOf !== null && rerunOf !== undefined;
  if (isRerun && (typeof rerunOf !== "string" || rerunOf.length === 0)) throw new Error("re-run names no reservation id; refusing");
  return withAhLedger(path, { refuseHalt: true }, (state) => {
    if (state.campaign_halt && !ownerResolved(state)) {
      throw new CampaignHalted(`campaign halted in the ledger (${state.campaign_halt.kind}: ${state.campaign_halt.reason}); owner resolution required; refusing to reserve a call`);
    }
    if (state.history.some((h) => h && h.status === IN_PROGRESS)) {
      throw new Error("a reservation is in progress (another runner, or a run that did not finalize); refusing to reserve a call");
    }
    if (openShared(state).length > 0) throw new Error("a shared cost is in progress; refusing to reserve a call");
    assertAhReconciled(state);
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
      if (reruns >= AH_CAMPAIGN.rerunReserve) throw new CallCapReached(`re-run reserve of ${AH_CAMPAIGN.rerunReserve} used; no further re-runs`);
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
      const protocolInRound = state.history.filter((h) => h && h.round === round && !isRerunEntry(h)).length;
      if (protocolInRound >= AH_CAMPAIGN.roundSubCap) {
        throw new RoundSubCapReached(`round ${round} sub-cap ${AH_CAMPAIGN.roundSubCap} protocol calls reached; refusing`);
      }
    }
    if (state.calls >= AH_CAMPAIGN.hardCalls) throw new CallCapReached(`call cap ${AH_CAMPAIGN.hardCalls} reached; no further live calls`);
    // Canary gate (finding 2). While the canary has not passed, only the canary (round 1, first non-re-run AH-01) or its authorized
    // re-run may reserve. Nothing is recorded on a refusal.
    if (state.canary?.passed !== true) {
      const canaryFirst = callId === AH_CAMPAIGN.canaryCallId && round === 1 && !isRerun
        && !state.history.some((h) => h && h.call === AH_CAMPAIGN.canaryCallId && h.round === 1 && !isRerunEntry(h));
      const canaryRerun = isRerun && target !== null && target.call === AH_CAMPAIGN.canaryCallId && target.round === 1;
      if (!canaryFirst && !canaryRerun) {
        throw new CanaryRequired("the canary has not passed: only the round-1 AH-01 canary (or its authorized re-run) may reserve; refusing");
      }
    }
    const worst = ahWorstCase({ worstCaseSeconds });
    const persistHalt = (reason) => {
      writeLedger(path, setFreshHalt({ ...state }, { kind: "stop-and-report", reason, call: callId, at: new Date().toISOString() }));
    };
    const { verdict, projected, hard } = admitAhProjection({ estUsd: roundUsd(state.est_cost_usd + openSharedUsd(state)), reservedUsd: worst.usd, breachUsd });
    if (verdict === "hard-stop") {
      const reason = `projected cost US$${projected} with breach allowance US$${hard} passes the US$${AH_CAMPAIGN.hardStopUsd} hard stop`;
      persistHalt(reason);
      throw new CampaignHardStop(`${reason}; call refused, not dispatched`);
    }
    if (verdict === "stop-and-report") {
      const reason = `projected cost US$${projected} reaches the US$${AH_CAMPAIGN.stopAndReportUsd} stop line`;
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
      ceiling_usd: worst.callUsd,
      shared_reserve_usd: worst.sharedUsd,
      breach_allowance_usd: breachUsd,
      ...(isRerun ? { rerun_of: rerunOf, rerun_index: reruns + 1 } : {}),
    };
    const history = state.history.map((h) => (target && h === target ? { ...h, rerun_by: reservationId } : h));
    const next = { ...state, calls: state.calls + 1, history: [...history, entry] };
    // Finding 4: the reservation re-checks the halt marker inside the lock, immediately before its write.
    if (existsSync(haltPathFor(path))) throw new CampaignHalted("halt marker appeared while reserving; refusing to reserve a call");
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

// The canary record and its pass rule (finding 2). Passed only for a DONE canary with a measured call usage, no stop, no spend
// stop, no overrun, no missing usage, a prompt within the cap and generations within the turn limit. A pre-work infra or harness
// failure keeps the canary re-runnable (no halt); any other failed canary halts as canary-failed.
function canaryOutcome({ call, round, status, rule, hasUsage, measuredUsd, breach, spendStop, overrun, unproven, evidence, failure, heldForReview }) {
  if (call !== AH_CAMPAIGN.canaryCallId || round !== 1) return null;
  // F1 (harness half): positive usage evidence is required. At least one Gemini generation and one turn event, a measured usage
  // above zero, and the room's budget line. An all-zero final or zero turn events never passes. F5: a ceiling breach never passes.
  // The evidence is TOKEN based (Opus r1): measuredUsd always includes the audio-minute floor, so it proves nothing. The harness's own
  // turn-token cost must be positive, the final line's token cost or the guard total must be positive, and llm_in must be positive.
  const positiveEvidence = hasUsage && (evidence?.events ?? 0) >= 1 && (evidence?.generations ?? 0) >= 1 && evidence?.budgetSeen === true
    && (evidence?.harnessCumUsd ?? 0) > 0 && ((evidence?.finalTokenUsd ?? 0) > 0 || (evidence?.guardCumUsd ?? 0) > 0) && (evidence?.llmIn ?? 0) > 0
    && (evidence?.unmeteredGenerations ?? 0) === 0;
  const passed = status === DONE && !rule && positiveEvidence && !breach && !spendStop && !overrun && !unproven
    && (evidence?.maxPrompt ?? Infinity) <= AH_SPEND.contextCapTokens
    && (evidence?.generations ?? Infinity) <= AH_SPEND.maxModelTurns;
  const rerunnable = status === FAILED_STOP && !rule && failure !== null && RERUN_REASONS.has(failure.reason)
    && failure.scenarioWorkStarted === false && !heldForReview && !breach;
  return { passed, rerunnable };
}

// Finalizes one AH reservation by id, in ONE locked write (spec section 3.4). `minutes` is the measured Gemini-active time, not
// clamped to the reservation: above it the entry is HALTED when `overrunHalt` is set (otherwise refused). `measuredUsd` is the
// room-bound measured call usage (null when none): the call is charged max(measuredUsd, minutes x rate) plus the shared reserve;
// without it the reserved worst case R is charged and the entry is usage_missing. `spendStop` is the worker's guard reason.
// Halts recorded in the same write, first that applies: HALTED (overrun or unproven), ceiling-breach (call charge above C),
// usage-missing (no usage evidence, for a run that started scenario work), spend-stop, canary-failed, stop-and-report (total at or
// above 6.50). A FAILED-STOP keeps the call counted. `failure: { reason, scenarioWorkStarted, heldForReview }` accompanies a FAILED-STOP.
export function finalizeAhReservation(path, reservationId, { status, rule = null, minutes = null, failure = null, overrunHalt = false, haltReason = null, measuredUsd = null, partialUsd = null, spendStop = null, evidence = null, when = new Date().toISOString() }) {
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
  if (measuredUsd !== null && (!Number.isFinite(measuredUsd) || measuredUsd < 0)) throw new Error("measured usage must be a non-negative number; refusing to finalize");
  return withAhLedger(path, { refuseHalt: false }, (state) => {
    const idx = state.history.findIndex((h) => h && h.reservation_id === reservationId);
    if (idx < 0) throw new Error("reservation id not found; refusing to finalize");
    const held = state.history[idx];
    if (held.status !== IN_PROGRESS) throw new Error("reservation is not in progress; refusing to finalize again");
    if (held.charged_worst_case === true) throw new Error("reservation was held at worst case; owner resolution required, refusing to finalize");
    const measured = minutes ?? held.worst_case_minutes;
    const overrun = measured > held.worst_case_minutes + AH_COST_EPSILON;
    if (overrun && !overrunHalt) throw new Error("measured minutes exceed the reserved worst case; refusing to finalize");
    const unproven = Boolean(haltReason);
    // An unproven run (haltReason) is charged its reserved minutes unless it overran, which records the real minutes (finding 1).
    const m = roundMinutes(unproven && !overrun ? held.worst_case_minutes : measured);
    const sharedUsd = held.shared_reserve_usd ?? sharedReserveUsd();
    const hasUsage = measuredUsd !== null;
    // Without a whole-call measurement the call is charged the larger of R and the partial room-bound evidence (turn sums, worker
    // totals) plus the shared reserve, and a partial above C is a ceiling breach all the same.
    const partial = !hasUsage && Number.isFinite(partialUsd) && partialUsd > 0 ? roundUsd(partialUsd) : 0;
    const callUsd = hasUsage ? roundUsd(Math.max(measuredUsd, m * AH_RATE)) : null;
    const usd = hasUsage ? roundUsd(callUsd + sharedUsd) : roundUsd(Math.max(held.worst_case_usd, partial > 0 ? partial + sharedUsd : 0));
    const usageMissing = !hasUsage;
    const heldForReview = failure?.heldForReview === true;
    const usageStamp = { usage_reconciled: true, ...(hasUsage ? { measured_usd: callUsd } : {}), ...(usageMissing ? { usage_missing: true } : {}), ...(partial > 0 ? { partial_usd: partial } : {}) };
    const evidenceStamp = evidence ? {
      evidence: {
        max_prompt: evidence.maxPrompt ?? null,
        generations: evidence.generations ?? null,
        events: evidence.events ?? null,
        budget_seen: evidence.budgetSeen === true,
        foreign_records: evidence.foreignRecords ?? 0,
        worker_stop: spendStop ?? null,
      },
    } : {};
    // Every applicable halt cause is collected in order; the first is primary and the others are listed in halt.also.
    const causes = [];
    let entry;
    if (overrun) {
      const reason = `measured ${m} min exceeds the reserved ${held.worst_case_minutes} min; the call ran past its reservation`;
      entry = { ...held, status: HALTED, minutes: m, usd, halted_at: when, halt_reason: reason, ...(rule ? { stop_rule: rule } : {}), ...usageStamp, ...evidenceStamp };
      causes.push({ kind: HALTED, reason, call: held.call, reservation_id: reservationId, at: when });
    } else {
      entry = {
        ...held,
        status,
        minutes: m,
        usd,
        ...(status === FAILED_STOP
          ? {
            stopped_at: when,
            stop_rule: rule,
            ...(failure ? {
              failure_reason: failure.reason,
              scenario_work_started: failure.scenarioWorkStarted ?? null,
              ...(heldForReview ? { held_for_review: true } : {}),
            } : {}),
          }
          : { finished_at: when }),
        ...usageStamp,
        ...evidenceStamp,
      };
      if (unproven) causes.push({ kind: HALTED, reason: haltReason, call: held.call, reservation_id: reservationId, at: when });
    }
    // F5: the breach is computed on its own; it is the primary halt only when nothing else halted, but its marker is always written.
    const breachUsd = hasUsage ? callUsd : partial;
    const breach = breachUsd > AH_SPEND.perCallCeilingUsd + AH_COST_EPSILON;
    if (breach) {
      causes.push({ kind: "ceiling-breach", reason: `measured call cost US$${breachUsd} is above the per-call ceiling US$${AH_SPEND.perCallCeilingUsd}; the campaign is halted for review`, call: held.call, reservation_id: reservationId, at: when });
    }
    // Missing usage halts a run that started scenario work. A pre-work failure that never reached the model is charged R but is
    // not halted, so its authorized re-run stays possible (README: a deliberate deviation for Council review).
    const scenarioStarted = failure === null || failure.scenarioWorkStarted !== false;
    if (usageMissing && scenarioStarted) {
      causes.push({ kind: "usage-missing", reason: `no measured usage for ${held.call}; the reserved worst case is charged and the campaign is halted for review`, call: held.call, reservation_id: reservationId, at: when });
    }
    // A call that ended with generations still unmetered had usage the worker never saw: charged at the full window by the
    // worker, but the metering failed, so the campaign halts for review (and the canary cannot pass).
    if ((evidence?.unmeteredGenerations ?? 0) > 0) {
      causes.push({ kind: "usage-missing", reason: `${held.call} ended with ${evidence.unmeteredGenerations} unmetered generation(s); halted for review`, call: held.call, reservation_id: reservationId, at: when });
    }
    if (spendStop) {
      causes.push({ kind: "spend-stop", reason: `the worker's spend guard stopped ${held.call} (${spendStop}); stop and report`, call: held.call, reservation_id: reservationId, at: when });
    }
    const newEst = roundUsd(state.est_cost_usd + usd);
    const next = {
      ...state,
      history: state.history.map((h, i) => (i === idx ? entry : h)),
      minutes_used: roundMinutes(state.minutes_used + m),
      est_cost_usd: newEst,
    };
    const outcome = canaryOutcome({ call: held.call, round: held.round, status, rule, hasUsage, measuredUsd, breach, spendStop, overrun, unproven, evidence, failure, heldForReview });
    if (outcome) {
      next.canary = {
        reservation_id: reservationId,
        status,
        measured_usd: hasUsage ? callUsd : null,
        max_prompt: evidence?.maxPrompt ?? null,
        generations: evidence?.generations ?? null,
        passed: outcome.passed,
        rerun_pending: !outcome.passed && outcome.rerunnable,
        at: when,
      };
      if (!outcome.passed && !outcome.rerunnable) {
        causes.push({ kind: "canary-failed", reason: `the round-1 ${AH_CAMPAIGN.canaryCallId} canary did not pass; owner acceptance (--accept-canary) is required`, call: held.call, reservation_id: reservationId, at: when });
      }
    }
    // F2c: a total at the stop line or above the hard cap persists a FRESH halt, replacing any older (even resolved) halt.
    const crossing = crossingHalt(newEst, { call: held.call, reservation_id: reservationId, at: when });
    if (crossing) causes.push(crossing);
    const halt = causes.length > 0 ? { ...causes[0], ...(causes.length > 1 ? { also: causes.slice(1).map((c) => c.kind) } : {}) } : null;
    if (halt) setFreshHalt(next, halt);
    writeLedger(path, next);
    // Spec 3.4 and F5: every breach (a ceiling breach, or a total above the hard cap) also writes the halt marker, after the
    // ledger write, even when another halt is the primary one, so the owner must review it.
    const markerReasons = [breach ? "ceiling-breach" : null, crossing && crossing.kind === "hard-cap-exceeded" ? "hard-cap-exceeded" : null].filter(Boolean);
    if (markerReasons.length > 0) writeHaltMarker(path, { reason: markerReasons[0], reasons: markerReasons, reservation_id: reservationId, call: held.call });
    return { call: entry.call, minutes: m, usd, status: entry.status, minutesUsed: next.minutes_used, estCostUsd: newEst, halt: halt?.kind ?? null, haltId: halt ? next.campaign_halt.id : null };
  });
}

// Charges the held reservation at its worst case, marks it, and persists campaign_halt, so an unresolved call is never
// under-counted and the campaign cannot continue. Best effort: returns false when the ledger cannot be written.
// A measured overrun (more minutes than the reservation) is charged in full, never clamped to the worst case (finding 1).
function chargeWorstCaseBestEffort(path, reservationId, reason, measuredMinutes = null, partialUsd = null) {
  try {
    return withAhLedger(path, { refuseHalt: false }, (state) => {
      const idx = state.history.findIndex((h) => h && h.reservation_id === reservationId);
      if (idx < 0 || state.history[idx].status !== IN_PROGRESS || state.history[idx].charged_worst_case === true) return false;
      const held = state.history[idx];
      const m = roundMinutes(Math.max(held.worst_case_minutes, Number.isFinite(measuredMinutes) ? measuredMinutes : 0));
      const at = new Date().toISOString();
      const partial = Number.isFinite(partialUsd) && partialUsd > 0 ? roundUsd(partialUsd) : 0;
      const usd = roundUsd(Math.max(held.worst_case_usd, partial > 0 ? partial + (held.shared_reserve_usd ?? sharedReserveUsd()) : 0));
      const entry = { ...held, minutes: m, charged_worst_case: true, usage_reconciled: true, usage_missing: true, ...(partial > 0 ? { partial_usd: partial } : {}) };
      // The same cause list as finalize: the unproven halt is primary, a partial above C is a ceiling breach, a crossing of 6.50 or
      // 7.50 is a stop-and-report or hard-cap-exceeded halt; the others are listed in `also`.
      const causes = [{ kind: HALTED, reason, call: held.call, reservation_id: reservationId, at }];
      if (partial > AH_SPEND.perCallCeilingUsd + AH_COST_EPSILON) {
        causes.push({ kind: "ceiling-breach", reason: `partial call cost US$${partial} is above the per-call ceiling US$${AH_SPEND.perCallCeilingUsd}; the campaign is halted for review`, call: held.call, reservation_id: reservationId, at });
      }
      const newEst = roundUsd(state.est_cost_usd + usd);
      const crossing = crossingHalt(newEst, { call: held.call, reservation_id: reservationId, at });
      if (crossing) causes.push(crossing);
      const halt = { ...causes[0], ...(causes.length > 1 ? { also: causes.slice(1).map((c) => c.kind) } : {}) };
      writeLedger(path, setFreshHalt({
        ...state,
        history: state.history.map((h, i) => (i === idx ? entry : h)),
        minutes_used: roundMinutes(state.minutes_used + m),
        est_cost_usd: newEst,
      }, halt));
      return true;
    });
  } catch {
    return false;
  }
}

// Settles the run's one AH reservation (spec section 3.4), in one locked write. Precedence: an overrun first (HALTED with the real
// minutes), then a stop rule or a pre-work failure (FAILED-STOP), then DONE. A run whose shutdown or log coverage is not proven
// charges the worst case and records campaign_halt. A ledger that cannot be written holds the reservation at worst case and
// writes the halt marker. Never throws. `measuredUsd` is the room-bound measured usage (null when none) and `spendStop` the
// worker guard's stop reason, both from lib/usage.mjs.
export function settleAhRun(path, reservationId, { stopRule = null, logComplete, minutes, failure = null, measuredUsd = null, partialUsd = null, spendStop = null, evidence = null, when = new Date().toISOString() }) {
  const preWorkFailure = !stopRule && failure !== null;
  const status = stopRule || preWorkFailure ? FAILED_STOP : (logComplete ? DONE : null);
  const heldForReview = preWorkFailure && logComplete !== true;
  const unprovenOutcome = logComplete !== true;
  const haltText = stopRule
    ? `stop rule ${stopRule} fired and shutdown or log coverage was not proven; worst case charged`
    : "pre-work failure with shutdown or log coverage not proven; worst case charged";
  try {
    if (status === null) throw new Error("worker log coverage not established");
    const fin = finalizeAhReservation(path, reservationId, {
      status,
      rule: stopRule,
      // An unproven run is charged its worst case (finalize does that); a measured overrun is still charged in full (finding 1).
      minutes: minutes ?? null,
      failure: preWorkFailure ? { ...failure, heldForReview } : null,
      overrunHalt: true,
      haltReason: unprovenOutcome ? haltText : null,
      measuredUsd: heldForReview || unprovenOutcome ? null : measuredUsd,
      partialUsd,
      spendStop,
      evidence,
      when,
    });
    return {
      recorded: true,
      halted: fin.halt !== null,
      halt: fin.halt,
      haltMarker: null,
      ledgerMessage: `${fin.status} recorded (${fin.minutes} min, US$${fin.usd})${heldForReview ? "; held_for_review, not re-runnable" : ""}${fin.halt ? `; campaign_halt ${fin.halt} (id ${fin.haltId}; see --show-halts)` : ""}`,
    };
  } catch (err) {
    const msg = String(err && err.message ? err.message : err).slice(0, 160);
    const charged = chargeWorstCaseBestEffort(path, reservationId, `shutdown or log coverage not proven (${status ?? "no outcome"})`, minutes, partialUsd);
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
