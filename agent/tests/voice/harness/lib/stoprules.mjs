// Stop rules for live runs. A quota, rate-limit (HTTP 429 / RESOURCE_EXHAUSTED), permission, model-access
// or invalid-key failure in the worker log (or in the harness's own error text) ends the run at once. The run
// then marks its reserved call FAILED-STOP in the ledger, does not retry, and never falls back to another or
// a paid model. Only the fixed rule name is reported; the matching line is never echoed (it may hold a URL,
// a key fragment or a model name the operator did not intend to publish).
//
// One registry: every rule that can be emitted is named here, and lib/counter.mjs derives its markable set
// from STOP_RULE_NAMES. A rule that is not markable cannot be emitted (the tests check both directions).
import { closeSync, fstatSync, openSync, readSync, statSync } from "node:fs";
import { createHash } from "node:crypto";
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
// HOST, or on a line that names no URL at all (the SDK's own wording, e.g. "429 Too Many Requests from the
// realtime endpoint"). When a line names a URL, only each URL's hostname is tested: a path or query that says
// "gemini" on the ACC backend (http://frappe.internal/api/resource/gemini) is never a provider stop. A URL that
// cannot be parsed counts as a provider stop (fail closed).
// The Gemini docs host is matched as a hostname, never as a substring: ai.google.dev, google.dev, or a subdomain
// of google.dev at a proper dot boundary. notgoogle.dev and google.dev.example.invalid are not provider hosts.
export const PROVIDER_HOST_RE = /googleapis\.com|\bgenerativelanguage\b|\bgemini\b|google[._]genai/i;
const GOOGLE_DEV_HOST_RE = /(^|\.)google\.dev$/i;
const URL_RE = /\b[a-z][a-z0-9+.-]*:\/\/[^\s'"]+/gi;
const providerScope = (line) => {
  const urls = line.match(URL_RE);
  if (!urls) return true;
  return urls.some((url) => {
    let host;
    try { host = new URL(url).hostname; } catch { return true; }
    return PROVIDER_HOST_RE.test(host) || GOOGLE_DEV_HOST_RE.test(host);
  });
};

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
      // Exclude key=unavailable telemetry (e.g. e2e_latency_mean_s=unavailable) via negative lookbehind.
      String.raw`\bmodel\b[^\n]{0,120}\b(?:not found|not supported|not available|(?<!=)unavailable|access denied|permission denied|no access)\b`,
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
// End-of-call usage telemetry from receptionist.usage when it reports errors=none.
// If errors=<anything else>, the line is not excluded; worker classify_error labels are evaluated
// explicitly via USAGE_ERROR_RULES, and any other text falls through to STOP_PATTERNS.
const BENIGN_USAGE_TELEMETRY = / - INFO receptionist\.usage - call usage:[^\n]*\berrors=none\b/i;
const USAGE_LINE_ERRORS = / - INFO receptionist\.usage - call usage:[^\n]*\berrors=([^\s]+)/i;
const USAGE_ERROR_RULES = Object.freeze({
  rate_limit: "rate_limit",
  auth: "auth_invalid",
  model_rejected: "model_access",
});
const STOP_REASON_FIELD = /\bstop_reason=([a-z_]+)\b/;

function usageErrorRuleForLine(line) {
  const m = USAGE_LINE_ERRORS.exec(line);
  if (!m || m[1] === "none") return null;
  for (const entry of m[1].split(",")) {
    const labelMatch = /^([a-z_]+)(?:\(fatal\))?(?::\d+)?$/i.exec(entry);
    if (!labelMatch) continue;
    const label = labelMatch[1].toLowerCase();
    if (Object.hasOwn(USAGE_ERROR_RULES, label)) return USAGE_ERROR_RULES[label];
  }
  return null;
}

// Returns the rule name for one line of text, or null. Never returns the line itself.
export function stopRuleForLine(line) {
  const field = STOP_REASON_FIELD.exec(line);
  if (field && Object.hasOwn(STOP_REASON_RULES, field[1])) return STOP_REASON_RULES[field[1]];
  const usageRule = usageErrorRuleForLine(line);
  if (usageRule) return usageRule;
  if (LOCAL_EXCLUSIONS.test(line)) return null;
  if (BENIGN_USAGE_TELEMETRY.test(line)) return null;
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

// Stop matcher. Two entry points over the same per-record rule (stopRuleForLine):
//   record(line)  ONE whole record (the docker reader's record model, lib/container-log.mjs). Nothing is buffered: the
//                 record is matched on its own, and no state is carried to the next record.
//   feed(chunk)   a continuous single-stream byte flow (the file tail): an unfinished last line is held until its newline
//                 arrives or flush() is called, then matched as one record.
// onStop(rule) is called once, on the first match. The stop is sticky: after it every input is ignored and `stopped` stays set.
export function createStopWatcher(onStop) {
  let pending = "";
  let stopped = null;
  const match = (line) => {
    if (stopped) return stopped;
    const rule = stopRuleForLine(line);
    if (rule) { stopped = rule; onStop(rule); }
    return stopped;
  };
  return {
    // The stop rule this watcher matched, or null. The run reads it to know a stop occurred.
    get stopped() { return stopped; },
    record(line) { return match(String(line)); },
    feed(chunk) {
      if (stopped) return stopped;
      pending += String(chunk);
      const lines = pending.split(/\r?\n/);
      pending = lines.pop();
      for (const line of lines) if (match(line)) return stopped;
      // Only complete lines are matched here; an unfinished line waits for its newline (or flush()).
      return null;
    },
    flush() {
      if (stopped || !pending) return stopped;
      const line = pending;
      pending = "";
      return match(line);
    },
  };
}

export const CALL_LOG_WAIT_MS = 90000;

// The worker logs each Frappe call as ONE log record: agent/src/receptionist/frappe_client.py emits
// logger.info("ai_call_center call", extra={"ai_method": method, "status": outcome.status, ...}) after every call (the
// calls.end_call_log write included). LiveKit's JsonFormatter writes a record as one JSON object on one line with the extras as
// top-level keys (agent/tests/test_log_redaction.py, test_ordinary_record_with_harmless_extras_is_unchanged), and neither the
// fixed message nor these scalar extras hold a newline, so the record is one line in any formatter. Both fields of the commit
// evidence are therefore always in the same record, and a match never needs a second record.
const CALL_LOG_METHOD_RE = /"ai_method"\s*:\s*"calls\.end_call_log"/;
const CALL_LOG_STATUS_RE = /"status"\s*:\s*"committed"/;

// True when ONE worker log record records a committed TP Call Log end (calls.end_call_log).
// The worker logs every Frappe call this way, so the end_session record is matched separately.
export function isCallLogCommittedLine(line) {
  return typeof line === "string" && !/[\r\n]/.test(line) && CALL_LOG_METHOD_RE.test(line) && CALL_LOG_STATUS_RE.test(line);
}

// True when ONE worker log record records a successful AI Session end (session.end_session). The
// method is unkeyed, so its success is status `ok` (the real fixture line 62), never `committed`. A refused or failed end does not count.
const SESSION_END_METHOD_RE = /"ai_method"\s*:\s*"session\.end_session"/;
const SESSION_END_STATUS_RE = /"status"\s*:\s*"ok"/;
export function isSessionEndOkLine(line) {
  return typeof line === "string" && !/[\r\n]/.test(line) && SESSION_END_METHOD_RE.test(line) && SESSION_END_STATUS_RE.test(line);
}

// Watcher for the worker's call end: the committed calls.end_call_log AND the ok session.end_session records. Same entry points as the stop matcher:
//   matches(line) pure test of ONE whole record (no state).
//   record(line)  accepts ONE whole record (the docker reader calls it only for a poll that exited 0).
//   feed / flush  the file tail's continuous single stream.
// The room a committed record names (its JSON "room" field), or null.
const RECORD_ROOM_RE = /"room"\s*:\s*"([^"\\]*)"/;
export function callLogRoomOf(line) {
  const m = RECORD_ROOM_RE.exec(String(line));
  return m ? m[1] : null;
}

// Watcher for the worker's call end: the committed calls.end_call_log AND the ok session.end_session records. Same entry points as the stop matcher:
//   matches(line) pure test of ONE whole record (no state).
//   record(line)  accepts ONE whole record (the docker reader calls it only for a poll that exited 0).
//   feed / flush  the file tail's continuous single stream.
// S2-7 Sol r12 finding 3: a record is accepted only after bindRoom(room) and only when its room equals the bound room. A record
// for another room (or with no room) is counted in foreignCount and never accepted.
export function createCallLogWatcher(onCommitted) {
  let pending = "";
  let committed = false;
  let boundRoom = null;
  let foreignCount = 0;
  // Safe to stop only after BOTH records of the bound room: the committed call log end
  // (calls.end_call_log) and the ok AI session end (session.end_session). Either order is accepted.
  let sawLogEnd = false;
  let sawSessionEnd = false;
  const accept = (line) => {
    if (committed) return true;
    const logEnd = isCallLogCommittedLine(line);
    const sessionEnd = isSessionEndOkLine(line);
    if (!logEnd && !sessionEnd) return false;
    if (boundRoom === null || callLogRoomOf(line) !== boundRoom) { foreignCount += 1; return false; }
    if (logEnd) sawLogEnd = true;
    if (sessionEnd) sawSessionEnd = true;
    if (!(sawLogEnd && sawSessionEnd)) return false;
    committed = true;
    onCommitted?.();
    return committed;
  };
  return {
    bindRoom(room) {
      if (typeof room !== "string" || room.length === 0) throw new Error("room is required to bind the call-log watcher");
      if (boundRoom !== null) throw new Error("call-log watcher is already bound to a room");
      boundRoom = room;
    },
    matches: (line) => isCallLogCommittedLine(line) || isSessionEndOkLine(line),
    record(line) { return accept(line); },
    feed(chunk) {
      if (committed) return true;
      pending += String(chunk);
      const lines = pending.split(/\r?\n/);
      pending = lines.pop();
      for (const line of lines) if (accept(line)) return true;
      return false;
    },
    flush() {
      if (committed || !pending) return committed;
      const line = pending;
      pending = "";
      return accept(line);
    },
    get committed() { return committed; },
    // Read only: which of the bound room's two records have been accepted so far (P-315 a).
    get sawLogEnd() { return sawLogEnd; },
    get sawSessionEnd() { return sawSessionEnd; },
    get foreignCount() { return foreignCount; },
  };
}

// The message for a call-end wait that ended without both records (run-call.mjs prints it). It names only the records the watcher
// has NOT seen, and only when the wait ran to its own timeout. A wait ended by a stop rule or a log failure checks nothing it can
// name, so it names no record.
export function callLogNotSeenMessage({ endedEarly = false, sawLogEnd = false, sawSessionEnd = false } = {}) {
  if (endedEarly || (sawLogEnd && sawSessionEnd)) {
    return "call log NOT seen; do not stop the worker yet (the wait ended early, at a stop rule or a log failure; which records are missing is not known)";
  }
  if (!sawLogEnd && !sawSessionEnd) {
    return "call log NOT seen; do not stop the worker yet (missing: calls.end_call_log committed and session.end_session ok)";
  }
  if (!sawLogEnd) return "call log NOT seen; do not stop the worker yet (missing: calls.end_call_log committed)";
  return "session end NOT seen; do not stop the worker yet (missing: session.end_session ok)";
}

// Fans out feed() and flush() across multiple line watchers on one createLogTail stream.
export function createMultiWatcher(...watchers) {
  return {
    feed(chunk) {
      let stopped = null;
      for (const w of watchers) {
        const res = w.feed(chunk);
        if (typeof res === "string" && !stopped) stopped = res;
      }
      return stopped;
    },
    flush() {
      let stopped = null;
      for (const w of watchers) {
        const res = w.flush();
        if (typeof res === "string" && !stopped) stopped = res;
      }
      return stopped;
    },
    get stopped() {
      for (const w of watchers) {
        if (w.stopped) return w.stopped;
      }
      return null;
    },
  };
}

// Polls `logTail` after hangup until `callLogWatcher.committed` is true, `shouldStop()` is true, or `timeoutMs` elapses.
export async function waitForCallLog(
  logTail,
  callLogWatcher,
  {
    timeoutMs = CALL_LOG_WAIT_MS,
    pollMs = 250,
    shouldStop = () => false,
    now = () => Date.now(),
    sleepFn = (ms) => new Promise((r) => setTimeout(r, ms)),
  } = {},
) {
  if (!logTail || !callLogWatcher) return false;
  // The monitor is checked after EVERY poll, before a commit is accepted: a commit read from a replacement file (the same
  // poll that latched the loss) is never accepted.
  const lost = () => Boolean(logTail.failure && logTail.failure()) || shouldStop();
  logTail.poll();
  if (lost()) return false;
  if (callLogWatcher.committed) return true;
  const deadline = now() + timeoutMs;
  while (now() < deadline) {
    await sleepFn(pollMs);
    logTail.poll();
    if (lost()) return false;
    if (callLogWatcher.committed) return true;
  }
  return false;
}

// Tails the worker log. Fail closed at creation: the path must be an existing, readable regular file, or
// the run refuses before any reservation. Tailing starts at the CURRENT end of file, so historical lines
// never count. If the file ends mid-line, the unfinished historical line is dropped up to its newline.
//
// Coverage (continuity). Every read goes through an open handle. The tail keeps the file's (dev, ino, birthtime),
// the offset it has consumed, and a SHA-256 of the bytes it consumed since its start, together with the
// ANCHOR_BYTES before its start. Each read re-checks them. Coverage stays established only while all of this
// still holds. When it does not, the tail sets `continuous` to false for the rest of the run: a replaced file
// (new identity), a truncated one (size below the offset), or a file whose consumed bytes no longer match
// (truncated and regrown past the offset). The unread bytes of the old content can no longer be read, so the run
// cannot prove it saw every stop line. The tail still reads the new content from byte 0 and matches it for stop
// lines, but drain() then reports complete: false, and the caller holds the reservation (never DONE).
// Known limit: a rewrite that reproduces the consumed bytes exactly is not distinguishable from an append, so the
// worker log must not be rotated or truncated during a call (any rotation holds the campaign; see the README).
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
// The bytes before the tail's start that are part of its continuity proof (a rewrite there is detected too).
const ANCHOR_BYTES = 4096;

// Feeds sha256 input for bytes [start, end) of an open file into `hash`. A short read throws (fail closed).
function hashRange(fd, start, end, hash) {
  const buf = Buffer.alloc(Math.max(1, Math.min(65536, end - start)));
  for (let pos = start; pos < end;) {
    const n = readSync(fd, buf, 0, Math.min(buf.length, end - pos), pos);
    if (n <= 0) throw new Error("short read");
    hash.update(buf.subarray(0, n));
    pos += n;
  }
  return hash;
}

// The tail is a monitor with the same interface as the docker reader (lib/container-log.mjs): failure() returns the sticky
// latched Error once continuity is lost or a read fails, and onError is called once at that moment.
export function createLogTail(path, watcher, { intervalMs = 1000, chunkBytes = 65536, onError = () => {} } = {}) {
  assertReadableLogFile(path); // fail closed first: a missing or non-regular log refuses the run

  let identity = null;
  let offset = 0; // bytes of the current file consumed (seeded to the file's end at start)
  let anchor = 0; // first byte covered by `digest`
  let digest = createHash("sha256"); // covers [anchor, offset): the continuity proof
  let continuous = true; // sticky: once lost, coverage is not established for the rest of the run
  let latched = null; // the sticky monitor failure (an Error). The first failure is kept and reported once.
  const latch = (reason) => { if (!latched) { latched = new Error(reason); onError(latched); } };
  let skipPartial = false;
  let decoder = new StringDecoder("utf8");

  // Seed the tail at the current end of the file the handle names (history is never counted).
  {
    const fd = openSync(path, "r");
    try {
      const st = fstatSync(fd);
      identity = identityOf(st);
      offset = st.size;
      anchor = Math.max(0, st.size - ANCHOR_BYTES);
      hashRange(fd, anchor, offset, digest);
      if (st.size > 0) {
        const last = Buffer.alloc(1);
        readSync(fd, last, 0, 1, st.size - 1);
        skipPartial = last[0] !== 0x0a;
      }
    } finally { closeSync(fd); }
  }

  // The file changed under the tail: end the old line, and read the new content from byte 0.
  const restart = (id) => {
    watcher.feed(decoder.end() + "\n");
    decoder = new StringDecoder("utf8");
    identity = id;
    offset = 0;
    anchor = 0;
    digest = createHash("sha256");
    skipPartial = false;
  };

  // Continuity against what was consumed: identity (dev, ino, birthtime), size not below the offset, and the SHA-256 of the
  // consumed range (plus the anchor) unchanged. Returns the reason for a loss, or null. mtime is not used: appends change it.
  const continuityProblem = (fd, st) => {
    if (identityOf(st) !== identity) return "worker log file was replaced";
    if (st.size < offset) return "worker log file was truncated";
    if (offset > anchor && hashRange(fd, anchor, offset, createHash("sha256")).digest("hex") !== digest.copy().digest("hex")) {
      return "worker log file was rewritten";
    }
    return null;
  };

  // Reads from the saved offset up to the size of the file the handle names. Throws when the file cannot be
  // opened or read; the caller decides what that means (poll retries, drain reports coverage as not established).
  const readTo = () => {
    const fd = openSync(path, "r");
    try {
      const st = fstatSync(fd);
      const id = identityOf(st);
      const problem = continuityProblem(fd, st);
      if (problem) {
        continuous = false; // lost: the old unread bytes are gone, or the consumed bytes were rewritten
        latch(problem);
        restart(id);
      }
      while (offset < st.size) {
        const buf = Buffer.alloc(Math.min(chunkBytes, st.size - offset));
        const n = readSync(fd, buf, 0, buf.length, offset);
        if (n <= 0) throw new Error("short read");
        offset += n;
        digest.update(buf.subarray(0, n));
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
  // A failed read is a lost monitor, like a failed docker poll: it is latched at once, and the gates refuse to go on.
  const poll = () => {
    try { readTo(); } catch { readFailures++; latch("worker log read failed"); }
  };
  const timer = setInterval(poll, intervalMs);
  timer.unref?.();

  return {
    poll() {
      try { readTo(); return true; } catch { readFailures++; latch("worker log read failed"); return false; }
    },
    // The sticky monitor failure, or null while the monitor is healthy.
    failure: () => latched,
    // On demand (the dispatch gates call this before every step): read the file NOW, like the docker reader's check(). The
    // continuity check runs first (a loss latches), then every new complete line reaches the stop matcher before this
    // returns, so a stop written since the last timer poll is seen by the gate. A file that cannot be read is a lost monitor.
    async check() {
      try { readTo(); } catch { readFailures++; latch("worker log cannot be read"); }
      return latched;
    },
    // Shutdown: stop polling, read every byte up to EOF, then decide the unfinished last line.
    // Returns { complete, stopped, readFailures }. complete is false when the file could not be read to its
    // end (removed, unreadable, or never reached) or its continuity was lost (replaced, truncated, rewritten):
    // log coverage is then NOT established.
    drain() {
      clearInterval(timer);
      let complete = true;
      try { readTo(); } catch { complete = false; }
      try { watcher.feed(decoder.end()); } catch { complete = false; }
      watcher.flush();
      // Any latched failure during the run keeps coverage not established, whatever the file looks like at the drain.
      return { complete: complete && continuous && latched === null, stopped: watcher.stopped, readFailures };
    },
  };
}
