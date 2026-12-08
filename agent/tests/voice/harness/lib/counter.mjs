// Global cap on live calls. The counter is written BEFORE any token is minted, so a failed
// call still counts. The cap is enforced by reading and writing the same file.
import { existsSync, readFileSync, renameSync, writeFileSync, mkdirSync } from "node:fs";
import { dirname } from "node:path";

export class CallCapReached extends Error {}

export function readCounter(path) {
  if (!existsSync(path)) return { cap: 3, calls: 0, history: [] };
  return JSON.parse(readFileSync(path, "utf8"));
}

export function reserveCall(path, callId, cap = 3) {
  mkdirSync(dirname(path), { recursive: true });
  const state = readCounter(path);
  if (state.cap !== cap) throw new Error(`counter cap is ${state.cap}, expected ${cap}`);
  if (state.calls >= cap) throw new CallCapReached(`call cap ${cap} reached; no further live calls`);
  const next = {
    cap,
    calls: state.calls + 1,
    history: [...state.history, { call: callId, reserved_at: new Date().toISOString() }],
  };
  const tmp = `${path}.tmp`;
  writeFileSync(tmp, JSON.stringify(next, null, 2) + "\n");
  renameSync(tmp, path);
  return next.calls;
}
