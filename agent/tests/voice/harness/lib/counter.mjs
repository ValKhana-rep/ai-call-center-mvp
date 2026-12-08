// Global cap on live calls: ONE authoritative ledger. The ledger path comes only from the
// ACC_VOICE_CALL_COUNTER environment variable (an absolute path to an EXISTING file). The harness
// never creates, initialises, or derives it from a run folder. A reservation is written BEFORE any
// token is minted, so a failed call still counts.
import { existsSync, readFileSync, renameSync, writeFileSync, openSync, closeSync, unlinkSync, statSync } from "node:fs";
import { isAbsolute } from "node:path";
import { randomUUID } from "node:crypto";

export class CallCapReached extends Error {}

export const LEDGER_ENV = "ACC_VOICE_CALL_COUNTER";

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
// `history`, and `calls` equal to `history.length` cannot be trusted to enforce the cap.
function assertCounterShape(state) {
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
}

// Serialised by an exclusive lock file (O_EXCL). A lock that already exists is refused, and the
// lock is removed in `finally` only when this call created it.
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
    assertCounterShape(state);
    if (state.cap !== cap) throw new Error(`counter cap is ${state.cap}, expected ${cap}`);
    if (state.calls >= cap) throw new CallCapReached(`call cap ${cap} reached; no further live calls`);
    const next = {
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
