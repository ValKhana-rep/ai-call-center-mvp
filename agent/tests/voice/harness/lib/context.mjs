// The recovery context check (S1-5, expect_context_used). The worker logs ONE content-free line when a recovery session is
// seeded (agent/src/receptionist/recovery.py, logger "receptionist.recovery", event recovery.seeded). The harness keeps only
// the parsed fields, in memory. It never writes the raw worker line to the bundle, and it never judges whether the AI
// re-asks a fact: "no re-ask" is an audio review item recorded by this step (AH-06/AH-07).

// The fixed line shape: " - INFO receptionist.recovery - recovery.seeded key=value key=value ...".
export const CONTEXT_LINE_RE = / - INFO receptionist\.recovery - recovery\.seeded((?: [a-z_]+=[a-z0-9_]+)+)\s*$/;
export const CONTEXT_FIELDS = Object.freeze(["origin", "reason", "turns", "goal", "booking", "staff_marker", "verification", "seed_bytes"]);
export const VERIFICATION_VALUES = new Set(["verified", "lapsed", "not_verified", "unknown"]);
export const REASON_VALUES = new Set(["unanswered", "staff_left", "hold_limit", "returned_to_ai", "none"]);
const ORIGIN_VALUES = new Set(["pre", "post", "none"]);
const STEP_KEYS = new Set(["id", "do", "label", "origin", "reason", "goal", "staff_marker", "verification", "min_turns", "timeout_s"]);
const MAX_TURNS = 8;

// The parsed record of one seeded line, or null. Every CONTEXT_FIELDS key must appear exactly once, with a valid value, and
// no other key may appear.
export function parseContextLine(line) {
  const match = CONTEXT_LINE_RE.exec(String(line));
  if (!match) return null;
  const values = new Map();
  for (const pair of match[1].trim().split(" ")) {
    const eq = pair.indexOf("=");
    const key = pair.slice(0, eq);
    if (values.has(key)) return null;
    values.set(key, pair.slice(eq + 1));
  }
  if (values.size !== CONTEXT_FIELDS.length) return null;
  if (!CONTEXT_FIELDS.every((key) => values.has(key))) return null;
  const origin = values.get("origin");
  const reason = values.get("reason");
  const verification = values.get("verification");
  if (!ORIGIN_VALUES.has(origin) || !REASON_VALUES.has(reason) || !VERIFICATION_VALUES.has(verification)) return null;
  const turns = intValue(values.get("turns"));
  const seedBytes = intValue(values.get("seed_bytes"));
  const goal = boolValue(values.get("goal"));
  const booking = boolValue(values.get("booking"));
  const staffMarker = boolValue(values.get("staff_marker"));
  if (turns === null || seedBytes === null || goal === null || booking === null || staffMarker === null) return null;
  if (turns > MAX_TURNS) return null;
  return Object.freeze({
    origin,
    reason,
    turns,
    goal,
    booking,
    staff_marker: staffMarker,
    verification,
    seed_bytes: seedBytes,
  });
}

function intValue(text) {
  return /^[0-9]+$/.test(text) ? Number(text) : null;
}

function boolValue(text) {
  if (text === "1") return true;
  if (text === "0") return false;
  return null;
}

// A watcher that keeps parsed records of matching lines only. record() never returns a stop rule: a seeded line is not a stop.
export function createContextWatcher() {
  const records = [];
  return {
    matches(line) {
      return CONTEXT_LINE_RE.test(String(line));
    },
    record(line) {
      const parsed = parseContextLine(line);
      if (parsed) records.push(parsed);
      return null;
    },
    seen() {
      return Object.freeze(records.slice());
    },
  };
}

// A line feed for lib/stoprules.mjs createMultiWatcher (feed/flush), for the file-tail mode. Complete lines only; the
// unfinished tail waits for its newline or flush().
export function createContextLineFeed(watcher) {
  let pending = "";
  const take = (line) => {
    watcher.record(line);
    return null;
  };
  return {
    get stopped() {
      return null;
    },
    feed(chunk) {
      pending += String(chunk);
      const lines = pending.split(/\r?\n/);
      pending = lines.pop();
      for (const line of lines) take(line);
      return null;
    },
    flush() {
      if (!pending) return null;
      const line = pending;
      pending = "";
      return take(line);
    },
  };
}

// The container-mode record sink: the container reader calls record(line) on one watcher and reads its stopped rule. This
// fans each record out to the stop watcher and to the context watcher. Nothing in lib/stoprules.mjs changes.
function ruleMatches(step, record) {
  if (record.origin !== step.origin) return false;
  if (step.reason !== undefined && record.reason !== step.reason) return false;
  if (step.goal !== undefined && record.goal !== step.goal) return false;
  if (step.verification !== undefined && record.verification !== step.verification) return false;
  if (record.turns < (step.min_turns ?? 0)) return false;
  if (step.staff_marker !== undefined && record.staff_marker !== step.staff_marker) return false;
  return true;
}

// True when some seen record satisfies the step.
export function contextExpectationMet(step, seen) {
  return seen.some((record) => ruleMatches(step, record));
}

// Errors in one expect_context_used step (empty when valid).
export function validateContextStep(step) {
  const errors = [];
  if (!step || typeof step !== "object" || Array.isArray(step)) return ["step must be a mapping"];
  for (const key of Object.keys(step)) {
    if (!STEP_KEYS.has(key)) errors.push(`unknown key ${key}`);
  }
  if (typeof step.label !== "string" || step.label.trim() === "") errors.push("label must be a non-empty string");
  if (step.origin !== "post") errors.push("origin must be post (pre-origin recovery starts no new session)");
  if (step.reason !== undefined && (!REASON_VALUES.has(step.reason) || step.reason === "none")) errors.push("reason is not a recovery reason");
  if (step.goal !== undefined && typeof step.goal !== "boolean") errors.push("goal must be a boolean");
  if (step.staff_marker !== undefined && typeof step.staff_marker !== "boolean") errors.push("staff_marker must be a boolean");
  if (step.verification !== undefined && !VERIFICATION_VALUES.has(step.verification)) errors.push("verification is not a known value");
  if (step.min_turns !== undefined && !(Number.isInteger(step.min_turns) && step.min_turns >= 0 && step.min_turns <= MAX_TURNS)) {
    errors.push("min_turns must be an integer 0..8");
  }
  if (step.timeout_s !== undefined && !(Number.isInteger(step.timeout_s) && step.timeout_s >= 1 && step.timeout_s <= 120)) {
    errors.push("timeout_s must be an integer 1..120");
  }
  return errors;
}
