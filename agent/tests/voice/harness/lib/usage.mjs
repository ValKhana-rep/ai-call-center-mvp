// Measured per-call usage for the acc-ah-protocol spend gate (Sol r11 finding 2). The worker writes one telemetry line per call
// (agent/src/receptionist/usage.py, "call usage: k=v ..."). The harness reads it from the same worker log as the stop rules.
// Its token counts are whole-call totals: the SDK sums every model turn, so prior context re-billed on each turn is included.
import { AH_CAMPAIGN, roundUsd } from "./campaigns.mjs";

const USAGE_LINE = /receptionist\.usage - call usage:([^\r\n]*)/;

// The usage fields of one line, or null when the line is not a usage line or lacks the fields the bound needs.
export function parseCallUsageLine(line) {
  const m = USAGE_LINE.exec(String(line));
  if (!m) return null;
  const fields = {};
  for (const tok of m[1].trim().split(/\s+/)) {
    const eq = tok.indexOf("=");
    if (eq > 0) fields[tok.slice(0, eq)] = tok.slice(eq + 1);
  }
  const num = (key) => {
    const v = Number(fields[key]);
    return fields[key] !== undefined && Number.isFinite(v) && v >= 0 ? v : null;
  };
  const llmIn = num("llm_in");
  const llmOut = num("llm_out");
  const durationS = num("duration_s");
  if (llmIn === null || llmOut === null || durationS === null) return null;
  return { llmIn, llmOut, durationS };
}

// The measured cost of one call: the longer of the worker's duration and the harness's own elapsed time, at the audio-minute
// rate, plus every token at the text rates. Returns US$ rounded to the ledger's precision.
export function measuredCallUsd(usage, harnessMinutes = 0) {
  const minutes = Math.max(usage.durationS / 60, Number.isFinite(harnessMinutes) ? harnessMinutes : 0);
  return roundUsd(
    minutes * AH_CAMPAIGN.usdPerActiveMinute
    + usage.llmIn * AH_CAMPAIGN.usdPerMillionInputTokens / 1e6
    + usage.llmOut * AH_CAMPAIGN.usdPerMillionOutputTokens / 1e6,
  );
}

// A monitor-shaped watcher that keeps the LAST usage line of the call. It never stops a run (feed/flush return null).
// It follows the commit-record interface too (matches/record), so the docker reader accepts it only after a clean poll.
export function createCallUsageWatcher() {
  let pending = "";
  let usage = null;
  const accept = (line) => {
    const parsed = parseCallUsageLine(line);
    if (parsed) usage = parsed;
  };
  return {
    matches: (line) => parseCallUsageLine(line) !== null,
    record(line) { accept(String(line)); return null; },
    feed(chunk) {
      pending += String(chunk);
      const lines = pending.split(/\r?\n/);
      pending = lines.pop();
      for (const line of lines) accept(line);
      return null;
    },
    flush() {
      if (pending) { accept(pending); pending = ""; }
      return null;
    },
    get stopped() { return null; },
    get usage() { return usage; },
  };
}
