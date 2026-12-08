// Stop rules for live runs. A quota, rate-limit (HTTP 429 / RESOURCE_EXHAUSTED) or model-access error
// in the worker log (or in the harness's own error text) ends the run at once. The run then marks its
// reserved call FAILED-STOP in the ledger, does not retry, and never falls back to another or a paid
// model. Only the fixed rule name is reported; the matching line is never echoed (it may hold a URL,
// a key fragment or a model name the operator did not intend to publish).
import { closeSync, openSync, readSync, statSync } from "node:fs";

// Every pattern is case-insensitive and covers the texts the Google GenAI, Python and gRPC SDKs print:
// RESOURCE_EXHAUSTED / ResourceExhausted, 429 Too Many Requests, PERMISSION_DENIED / PermissionDenied,
// HTTP 403, "models/<name> is not found", "... is not supported for bidiGenerateContent".
// Every rule needs a failure word, so a successful line that only names a model does not stop the run.
export const STOP_PATTERNS = [
  {
    rule: "http_429",
    re: /\b(?:http|status|status_code|code|error)\W{0,3}429\b|\bHTTP\/\d(?:\.\d)?\s+429\b|\b429\b\s*(?:too many|resource|rate|quota)|too many requests/i,
  },
  { rule: "resource_exhausted", re: /resource[ _]?exhausted/i },
  {
    rule: "quota",
    re: /quota[ _]?exceeded|\bquota\b[^\n]{0,120}\bexceeded\b|\bexceeded\b[^\n]{0,120}\bquota\b/i,
  },
  {
    rule: "rate_limit",
    re: /rate[ _-]?limit(?:ed|[ _]?exceeded|[ _]?error|[ _]?reached)\b|\brate[ _-]?limits?\b[^\n]{0,80}\b(?:exceeded|reached|hit)\b/i,
  },
  { rule: "permission_denied", re: /permission[ _]?denied/i },
  {
    rule: "http_403",
    re: /\b(?:http|status|status_code|code)\W{0,3}403\b|\b403\b\s+(?:forbidden|permission|denied|access)/i,
  },
  {
    rule: "model_access",
    re: new RegExp([
      // "model ... not found / not supported / access denied", and the reverse order.
      String.raw`\bmodel\b[^\n]{0,120}\b(?:not found|not supported|not available|unavailable|access denied|permission denied|no access)\b`,
      String.raw`\b(?:not found|access denied|permission denied|no access)\b[^\n]{0,120}\bmodel\b`,
      // Google GenAI: "models/gemini-x is not found for API version ...", and "model not found".
      String.raw`\bmodels\/[^\s'"]+\s+is not found`,
      String.raw`\bmodel\s+not\s+found\b`,
      // Google GenAI: "... is not supported for bidiGenerateContent" or "generateContent".
      String.raw`\bis not supported for\b[^\n]{0,40}generate ?content`,
      // A NOT_FOUND status that names a model.
      String.raw`\bNOT_FOUND\b[^\n]{0,200}\bmodels?\b|\bmodels?\b[^\n]{0,200}\bNOT_FOUND\b`,
      String.raw`\bdoes not have access\b`,
    ].join("|"), "i"),
  },
];

// Returns the first matching rule name for one line of text, or null. Never returns the line itself.
export function stopRuleForLine(line) {
  for (const p of STOP_PATTERNS) if (p.re.test(line)) return p.rule;
  return null;
}

// The process exit code for a finished run status. FAILED-STOP (a stop rule fired) exits 2, FAIL exits 1,
// and every other status exits 0. A stop is not an ordinary failure, so the two do not share a code.
export function exitCodeForStatus(status) {
  if (status === "FAILED-STOP") return 2;
  return status === "FAIL" ? 1 : 0;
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
