// Stop rules for live runs. A quota, rate-limit (HTTP 429 / RESOURCE_EXHAUSTED), permission, model-access
// or invalid-key failure in the worker log (or in the harness's own error text) ends the run at once. The run
// then marks its reserved call FAILED-STOP in the ledger, does not retry, and never falls back to another or
// a paid model. Only the fixed rule name is reported; the matching line is never echoed (it may hold a URL,
// a key fragment or a model name the operator did not intend to publish).
//
// One registry: every rule that can be emitted is named here, and lib/counter.mjs derives its markable set
// from STOP_RULE_NAMES. A rule that is not markable cannot be emitted (the tests check both directions).
import { closeSync, fstatSync, openSync, readSync, statSync } from "node:fs";
import { StringDecoder } from "node:string_decoder";

// The worker writes `stop_reason=<category>` in its redacted record (agent/src/receptionist/log_redaction.py),
// derived from the provider exception before its details are dropped. That field is the primary signal.
export const STOP_REASON_RULES = Object.freeze({
  quota: "quota",
  rate_limit: "rate_limit",
  permission: "permission_denied",
  model_access: "model_access",
  auth_invalid: "auth_invalid",
});

// Text patterns: for the harness's own errors and SDK wordings only. Every pattern is case-insensitive and
// needs a failure word, so a successful line that only names a model or a quota does not stop the run.
// The HTTP status patterns (http_429, http_403) are provider stops only on a line that names a Google / Gemini
// host, or on a line that names no URL host at all (the SDK's own wording, e.g. "429 Too Many Requests from the
// realtime endpoint"). A line that names any other host is the ACC backend's (Frappe) and is never a provider stop.
export const PROVIDER_HOST_RE = /googleapis\.com|\bgenerativelanguage\b|\bgemini\b|google[._]genai/i;
const NAMES_A_HOST_RE = /\b[a-z][a-z0-9+.-]*:\/\/[^\s/'"]+/i;
const providerScope = (line) => PROVIDER_HOST_RE.test(line) || !NAMES_A_HOST_RE.test(line);

export const STOP_PATTERNS = [
  {
    rule: "http_429",
    providerOnly: true,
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
    providerOnly: true,
    re: /\b(?:http|status|status_code|code)\W{0,3}403\b|\b403\b\s+(?:forbidden|permission|denied|access)/i,
  },
  {
    rule: "model_access",
    re: new RegExp([
      // "model ... not found / not supported / access denied", and the reverse order.
      String.raw`\bmodel\b[^\n]{0,120}\b(?:not found|not supported|not available|unavailable|access denied|permission denied|no access)\b`,
      String.raw`\b(?:not found|access denied|permission denied|no access)\b[^\n]{0,120}\bmodel\b`,
      // Google GenAI: "models/gemini-x is not found for API version ...".
      String.raw`\bmodels\/[^\s'"]+\s+is not found`,
      String.raw`\bmodel\s+not\s+found\b`,
      // Google GenAI: "... is not supported for bidiGenerateContent" or "generateContent".
      String.raw`\bis not supported for\b[^\n]{0,40}generate ?content`,
      // A NOT_FOUND status that names a model.
      String.raw`\bNOT_FOUND\b[^\n]{0,200}\bmodels?\b|\bmodels?\b[^\n]{0,200}\bNOT_FOUND\b`,
      String.raw`\bdoes not have access\b`,
      // A bare 404 on the Gemini model handshake (the realtime connect), not on any other endpoint.
      String.raw`\b(?:handshake|bidiGenerateContent)\b[^\n]{0,120}\b404\b`,
      String.raw`\b404\b[^\n]{0,120}\b(?:handshake|bidiGenerateContent)\b`,
    ].join("|"), "i"),
  },
  {
    // A WebSocket close 1008 (policy violation) or a key the provider refuses. Never a quota or model rule.
    rule: "auth_invalid",
    re: new RegExp([
      String.raw`\b(?:close|closed|code)\W{0,3}1008\b`,
      String.raw`\b1008\b[^\n]{0,60}\b(?:policy violation|api key|leaked)\b`,
      String.raw`\bapi[ _]?key[ _]?(?:not valid|invalid)\b`,
      String.raw`\breported as leaked\b`,
      String.raw`\bAPI_KEY_INVALID\b`,
      String.raw`\bUNAUTHENTICATED\b`,
    ].join("|"), "i"),
  },
];

// Every rule name that can be emitted, from the text patterns and from the worker's stop_reason values.
// lib/counter.mjs builds its markable set from this list, so the two cannot drift apart.
export const STOP_RULE_NAMES = Object.freeze([
  ...new Set([...STOP_PATTERNS.map((p) => p.rule), ...Object.values(STOP_REASON_RULES)]),
]);

// Local lines that look like provider failures but are not: file errors, local models and the VAD, and an
// exit status. They never stop the run through a text pattern (a worker stop_reason still counts).
const LOCAL_EXCLUSIONS = /\bErrno\b|model not found in cache|turn detector|silero|\bVAD\b|process exited with code/i;
const STOP_REASON_FIELD = /\bstop_reason=([a-z_]+)\b/;

// Returns the rule name for one line of text, or null. Never returns the line itself.
export function stopRuleForLine(line) {
  const field = STOP_REASON_FIELD.exec(line);
  if (field && Object.hasOwn(STOP_REASON_RULES, field[1])) return STOP_REASON_RULES[field[1]];
  if (LOCAL_EXCLUSIONS.test(line)) return null;
  for (const p of STOP_PATTERNS) {
    if (p.providerOnly && !providerScope(line)) continue;
    if (p.re.test(line)) return p.rule;
  }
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

// Incremental matcher. feed(chunk) takes new text, holds an unfinished last line until its newline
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

// Tails the worker log. Fail closed at creation: the path must be an existing, readable regular file, or
// the run refuses before any reservation. Tailing starts at the CURRENT end of file, so historical lines
// never count. If the file ends mid-line, the unfinished historical line is dropped up to its newline.
//
// File identity: every read goes through an open handle, and the handle's (dev, ino, birthtime) is compared
// with the identity the tail last read. A file that was replaced (a new inode, even one that is larger), or
// truncated, is read again from its first byte: everything in it was written after the run started, so it
// counts in full. A file that is gone (removed and not replaced) cannot be read, and the run reports that as
// coverage NOT established; the caller must then not finalize the reservation as DONE.
//
// poll() runs on a timer; drain() reads every byte up to EOF and flushes the last line before the verdict is
// sealed. Bytes are decoded with StringDecoder, so a multi-byte character split across reads survives.
export function assertReadableLogFile(path) {
  let st;
  try {
    st = statSync(path);
    closeSync(openSync(path, "r"));
  } catch {
    throw new Error("ACC_WORKER_LOG is not a readable file; refusing to reserve a call");
  }
  if (!st.isFile()) throw new Error("ACC_WORKER_LOG is not a regular file; refusing to reserve a call");
  return st;
}

const identityOf = (st) => `${st.dev}:${st.ino}:${st.birthtimeMs}`;

export function createLogTail(path, watcher, { intervalMs = 1000, chunkBytes = 65536 } = {}) {
  assertReadableLogFile(path); // fail closed first: a missing or non-regular log refuses the run

  let identity = null;
  let offset = 0;
  let skipPartial = false;
  let decoder = new StringDecoder("utf8");

  // Seed the tail at the current end of the file the handle names (history is never counted).
  {
    const fd = openSync(path, "r");
    try {
      const st = fstatSync(fd);
      identity = identityOf(st);
      offset = st.size;
      if (st.size > 0) {
        const last = Buffer.alloc(1);
        readSync(fd, last, 0, 1, st.size - 1);
        skipPartial = last[0] !== 0x0a;
      }
    } finally { closeSync(fd); }
  }

  // A new file (identity changed) or a truncated one: end the old line, then read the new file from byte 0.
  const restart = (id) => {
    watcher.feed(decoder.end() + "\n");
    decoder = new StringDecoder("utf8");
    identity = id;
    offset = 0;
    skipPartial = false;
  };

  // Reads from the saved offset up to the size of the file the handle names. Throws when the file cannot be
  // opened or read; the caller decides what that means (poll retries, drain reports coverage as not established).
  const readTo = () => {
    const fd = openSync(path, "r");
    try {
      const st = fstatSync(fd);
      const id = identityOf(st);
      if (id !== identity) restart(id);
      else if (st.size < offset) restart(id);
      while (offset < st.size) {
        const buf = Buffer.alloc(Math.min(chunkBytes, st.size - offset));
        const n = readSync(fd, buf, 0, buf.length, offset);
        if (n <= 0) throw new Error("short read");
        offset += n;
        let text = decoder.write(buf.subarray(0, n));
        if (skipPartial) {
          const nl = text.indexOf("\n");
          if (nl < 0) continue;
          text = text.slice(nl + 1);
          skipPartial = false;
        }
        watcher.feed(text);
      }
    } finally { closeSync(fd); }
  };

  let readFailures = 0;
  const poll = () => {
    try { readTo(); } catch { readFailures++; } // transient (briefly locked, rotating): the next tick retries
  };
  const timer = setInterval(poll, intervalMs);
  timer.unref?.();

  return {
    // Shutdown: stop polling, read every byte up to EOF, then decide the unfinished last line.
    // Returns { complete, stopped, readFailures }. complete is false when the file could not be read to its
    // end (removed, unreadable, or never reached): log coverage is then NOT established.
    drain() {
      clearInterval(timer);
      let complete = true;
      try { readTo(); } catch { complete = false; }
      try { watcher.feed(decoder.end()); } catch { complete = false; }
      watcher.flush();
      return { complete, stopped: watcher.stopped, readFailures };
    },
  };
}
