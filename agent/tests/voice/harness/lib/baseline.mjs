// Snapshot validation and the baseline match. Pure apart from reading the baseline file.
// A snapshot is the JSON written by acc_voice_records.py `hub-snapshot`: { counts, names, ... }.
// The runner accepts it only when every required count is a non-negative integer, every listed
// metric has a name list whose length equals its count, and (live pre-run) the counts equal the
// Q14 baseline recorded for the run in ACC_VOICE_BASELINE.
import { existsSync, readFileSync, statSync } from "node:fs";
import { isAbsolute } from "node:path";

export const BASELINE_ENV = "ACC_VOICE_BASELINE";
// Every count the record checks use, including the contact-scoped one (which has no name list).
export const REQUIRED_COUNTS = [
  "appointments",
  "events",
  "ai_confirmations",
  "hd_tickets",
  "call_logs",
  "handoff_grants",
  "verification_challenges",
  "appointments_for_synthetic_contact",
];
// Metrics that carry a name list. Each list must have exactly `count` non-empty string entries.
export const LISTED_METRICS = REQUIRED_COUNTS.filter((k) => k !== "appointments_for_synthetic_contact");

const isPlainObject = (v) => v !== null && typeof v === "object" && !Array.isArray(v);

// Returns a short fixed reason (no values), or null when the snapshot is complete and consistent.
export function snapshotProblem(snap) {
  if (!isPlainObject(snap)) return "snapshot is not an object";
  const { counts, names } = snap;
  if (!isPlainObject(counts)) return "counts is missing or not an object";
  for (const key of REQUIRED_COUNTS) {
    const value = counts[key];
    if (!Number.isInteger(value) || value < 0) return `count ${key} is not a non-negative integer`;
  }
  if (!isPlainObject(names)) return "names is missing or not an object";
  for (const key of LISTED_METRICS) {
    const list = names[key];
    if (!Array.isArray(list)) return `names ${key} is missing or not a list`;
    if (!list.every((n) => typeof n === "string" && n.length > 0)) return `names ${key} holds an entry that is not a name`;
    if (list.length !== counts[key]) return `names ${key} length differs from its count`;
  }
  // The same relation the Python check enforces: the synthetic contact's Appointments are a subset.
  if (counts.appointments_for_synthetic_contact > counts.appointments) {
    return "contact count appointments_for_synthetic_contact exceeds the total appointments";
  }
  return null;
}

// Returns the first metric whose count differs from the baseline, or null when all required counts match.
export function baselineMismatch(counts, baselineCounts) {
  for (const key of REQUIRED_COUNTS) {
    if (counts[key] !== baselineCounts[key]) return `count ${key} differs from the baseline`;
  }
  return null;
}

// Full check of a snapshot file's text. Returns a fixed reason, or null when the run may proceed.
export function snapshotFileProblem(text, baselineCounts = null) {
  let snap;
  try {
    snap = JSON.parse(text);
  } catch {
    return "snapshot is not valid JSON";
  }
  const problem = snapshotProblem(snap);
  if (problem) return problem;
  return baselineCounts ? baselineMismatch(snap.counts, baselineCounts) : null;
}

// Live mode only. ACC_VOICE_BASELINE must name an existing absolute file holding a valid snapshot.
// Returns that snapshot's counts. Throws (before any reservation, token or browser step) otherwise.
export function resolveBaselineCounts(env = process.env) {
  const raw = env[BASELINE_ENV];
  if (!raw) throw new Error(`${BASELINE_ENV} is required in live mode (absolute path to the Q14 baseline snapshot JSON)`);
  if (!isAbsolute(raw)) throw new Error(`${BASELINE_ENV} must be an absolute path`);
  if (!existsSync(raw) || !statSync(raw).isFile()) throw new Error(`${BASELINE_ENV} does not name an existing file`);
  const snap = JSON.parse(readFileSync(raw, "utf8"));
  const problem = snapshotProblem(snap);
  if (problem) throw new Error(`${BASELINE_ENV} is not a complete snapshot: ${problem}`);
  return snap.counts;
}

// Pre-run freshness. The pre-run snapshot is taken on the Hub just before the call, and carries
// `taken_at` (ISO 8601 with a zone). It is refused when it is missing, unparsable, in the future
// (beyond the 60 s clock allowance below) or NOT strictly younger than maxAgeMs (age must be < 30 min;
// exactly 30 min is already stale). The 60 s future allowance absorbs clock skew between the Hub and this
// machine; a stamp more than 60 s ahead of this clock is refused. Returns a fixed reason, or null.
export const PRERUN_MAX_AGE_MS = 30 * 60 * 1000;
export const PRERUN_FUTURE_SKEW_MS = 60 * 1000;
export function snapshotFreshProblem(snap, nowMs = Date.now(), maxAgeMs = PRERUN_MAX_AGE_MS) {
  if (!isPlainObject(snap) || typeof snap.taken_at !== "string") return "snapshot has no taken_at";
  if (!/(Z|[+-]\d{2}:\d{2})$/.test(snap.taken_at)) return "taken_at has no timezone";
  const t = Date.parse(snap.taken_at);
  if (!Number.isFinite(t)) return "taken_at is not a timestamp";
  if (t > nowMs + PRERUN_FUTURE_SKEW_MS) return "taken_at is in the future";
  if (nowMs - t >= maxAgeMs) return "pre-run snapshot is older than the freshness limit; take it again on the Hub";
  return null;
}
