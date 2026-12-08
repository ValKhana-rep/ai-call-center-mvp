// Stop rules for live runs. A quota, rate-limit (HTTP 429 / RESOURCE_EXHAUSTED) or model-access error
// in the worker log (or in the harness's own error text) ends the run at once. The run then marks its
// reserved call FAILED-STOP in the ledger, does not retry, and never falls back to another or a paid
// model. Only the fixed rule name is reported; the matching line is never echoed (it may hold a URL,
// a key fragment or a model name the operator did not intend to publish).
import { closeSync, openSync, readSync, statSync } from "node:fs";

export const STOP_PATTERNS = [
  { rule: "http_429", re: /\b429\b/ },
  { rule: "resource_exhausted", re: /RESOURCE_EXHAUSTED/i },
  { rule: "quota", re: /\bquota\b/i },
  { rule: "rate_limit", re: /rate[ _-]?limit/i },
  { rule: "permission_denied", re: /PERMISSION_DENIED/ },
  {
    rule: "model_access",
    re: /\bmodel\b[^\n]{0,120}\b(not found|not supported|not available|unavailable|access denied|permission denied|no access)\b|\b(not found|access denied|permission denied|no access)\b[^\n]{0,120}\bmodel\b/i,
  },
];

// Returns the first matching rule name for one line of text, or null. Never returns the line itself.
export function stopRuleForLine(line) {
  for (const p of STOP_PATTERNS) if (p.re.test(line)) return p.rule;
  return null;
}

// Scans text line by line. Returns the first rule that matches, or null.
export function scanText(text) {
  for (const line of String(text).split(/\r?\n/)) {
    const rule = stopRuleForLine(line);
    if (rule) return rule;
  }
  return null;
}

// Incremental watcher. feed(chunk) takes new text, holds an unfinished last line until its newline
// arrives, and calls onStop(rule) once, on the first matching line. After a stop it ignores input.
export function createStopWatcher(onStop) {
  let pending = "";
  let stopped = null;
  return {
    feed(chunk) {
      if (stopped) return stopped;
      pending += String(chunk);
      const lines = pending.split(/\r?\n/);
      pending = lines.pop();
      for (const line of lines) {
        const rule = stopRuleForLine(line);
        if (rule) { stopped = rule; onStop(rule); return rule; }
      }
      // Only complete lines are matched here; an unfinished line waits for its newline (or flush()).
      return null;
    },
    flush() {
      if (stopped || !pending) return stopped;
      const rule = stopRuleForLine(pending);
      pending = "";
      if (rule) { stopped = rule; onStop(rule); }
      return stopped;
    },
    get stopped() { return stopped; },
  };
}

// Polls a log file from its last offset. Returns { stop() }. A missing file is not an error: the worker
// may not have written yet. The poll never reads the whole file again.
export function watchLogFile(path, watcher, intervalMs = 1000) {
  let offset = 0;
  const timer = setInterval(() => {
    try {
      const size = statSync(path).size;
      if (size < offset) offset = 0; // truncated or rotated: read from the start
      if (size === offset) return;
      const fd = openSync(path, "r");
      try {
        const buf = Buffer.alloc(size - offset);
        const n = readSync(fd, buf, 0, buf.length, offset);
        offset += n;
        watcher.feed(buf.subarray(0, n).toString("utf8"));
      } finally { closeSync(fd); }
    } catch { /* not yet present or briefly locked: try again on the next tick */ }
  }, intervalMs);
  timer.unref?.();
  return { stop() { clearInterval(timer); watcher.flush(); } };
}
