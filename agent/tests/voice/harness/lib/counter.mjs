// Global cap on live calls: ONE authoritative ledger for the whole campaign. The ledger path comes
// only from the ACC_VOICE_CALL_COUNTER environment variable (an absolute path to an EXISTING file).
// The harness never creates, initialises, or derives it from a run folder. A reservation is written
// BEFORE any token is minted, so a failed call still counts.
//
// Campaign binding: call 1 was already spent (ledger history[0] is the recorded call1 reservation).
// A ledger is accepted only when its first entry is that call1 reservation. A `campaign` field is
// optional on the existing file; when present it must equal CAMPAIGN_ID. A zeroed ledger, a ledger
// without call1, or a ledger for another campaign is refused.
import { existsSync, readFileSync, renameSync, writeFileSync, openSync, closeSync, unlinkSync, statSync } from "node:fs";
import { isAbsolute } from "node:path";
import { randomUUID } from "node:crypto";

export class CallCapReached extends Error {}

export const LEDGER_ENV = "ACC_VOICE_CALL_COUNTER";
export const CAMPAIGN_ID = "acc-voice-phase1";
export const FIRST_CALL_ID = "call1";
export const FAILED_STOP = "FAILED-STOP";
// The only rules that may mark a call (lib/stoprules.mjs). Each one is a quota, rate-limit or model-access stop.
export const STOP_RULES = new Set(["http_429", "resource_exhausted", "quota", "rate_limit", "permission_denied", "model_access"]);

export function resolveLedgerPath(env = process.env) {
  const raw = env[LEDGER_ENV];
  if (!raw) throw new Error(`${LEDGER_ENV} is required in live mode (absolute path to the existing call counter file)`);
  if (!isAbsolute(raw)) throw new Error(`${LEDGER_ENV} must be an absolute path`);
  if (!existsSync(raw) || !statSync(raw).isFile()) {
    throw new Error(`${LEDGER_ENV} does not name an existing file; the harness never creates the ledger`);
  }
  return raw;
}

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

// Serialised by an exclusive lock file (O_EXCL). A lock that already exists is refused, and the
// lock is removed in `finally` only when this call created it. Fields other than cap, calls and
// history (such as `campaign`) are carried forward unchanged.
export function reserveCall(path, callId, cap = 3) {
  if (!existsSync(path)) throw new Error("call counter file does not exist; refusing to reserve a call");
  const lock = `${path}.lock`;
  let fd;
  try {
    fd = openSync(lock, "wx");
  } catch (err) {
    if (err && err.code === "EEXIST") throw new Error("call counter is locked (lock file present); refusing to reserve a call");
    throw err;
  }
  try {
    const state = readCounter(path);
    assertLedgerShape(state);
    if (state.cap !== cap) throw new Error(`counter cap is ${state.cap}, expected ${cap}`);
    if (state.calls >= cap) throw new CallCapReached(`call cap ${cap} reached; no further live calls`);
    // A FAILED-STOP entry halts the campaign until the owner reviews it: no further reservation.
    if (state.history.some((h) => h && h.status === FAILED_STOP)) {
      throw new Error("call counter holds a FAILED-STOP entry; campaign halted for owner review; refusing to reserve a call");
    }
    const next = {
      ...state,
      cap,
      calls: state.calls + 1,
      history: [...state.history, { call: callId, reserved_at: new Date().toISOString() }],
    };
    const tmp = `${path}.${process.pid}.${randomUUID()}.tmp`;
    writeFileSync(tmp, JSON.stringify(next, null, 2) + "\n");
    renameSync(tmp, path);
    return next.calls;
  } finally {
    closeSync(fd);
    unlinkSync(lock);
  }
}

// Marks a reserved call FAILED-STOP after a stop rule fired (quota, rate limit or model access). The
// reservation stays counted: a stopped call is still a spent call. Only the fixed rule name is written.
// Refuses a call id that was never reserved, an unknown rule, or a call already marked.
export function markFailedStop(path, callId, rule, when = new Date().toISOString()) {
  if (!STOP_RULES.has(rule)) throw new Error("unknown stop rule; refusing to mark the call");
  if (!existsSync(path)) throw new Error("call counter file does not exist; refusing to mark the call");
  const lock = `${path}.lock`;
  let fd;
  try {
    fd = openSync(lock, "wx");
  } catch (err) {
    if (err && err.code === "EEXIST") throw new Error("call counter is locked; FAILED-STOP not recorded");
    throw err;
  }
  try {
    const state = readCounter(path);
    assertLedgerShape(state);
    const idx = state.history.findIndex((h) => h && h.call === callId);
    if (idx < 0) throw new Error("call was never reserved; refusing to mark it");
    if (state.history[idx].status === FAILED_STOP) throw new Error("call is already FAILED-STOP");
    const history = state.history.map((h, i) => (i === idx ? { ...h, status: FAILED_STOP, stopped_at: when, stop_rule: rule } : h));
    const tmp = `${path}.${process.pid}.${randomUUID()}.tmp`;
    writeFileSync(tmp, JSON.stringify({ ...state, history }, null, 2) + "\n");
    renameSync(tmp, path);
    return history[idx].call;
  } finally {
    closeSync(fd);
    unlinkSync(lock);
  }
}
