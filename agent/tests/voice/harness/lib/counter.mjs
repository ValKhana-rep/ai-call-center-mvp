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

export class CallCapReached extends Error {}

export const LEDGER_ENV = "ACC_VOICE_CALL_COUNTER";
export const DEFAULT_CALL_CAP = 8;
export const CAMPAIGN_ID = "acc-voice-phase1";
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
