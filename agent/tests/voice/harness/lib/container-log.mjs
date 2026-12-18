// Optional worker container-log reader. When ACC_WORKER_CONTAINER names a container, the harness runs
// `docker logs --since <ts> <container>` on a timer and on demand (check(), the dispatch gates). Its output is parsed IN
// MEMORY as discrete RECORDS (the record model):
//   - a record is one line of one stream (stdout or stderr). When the child closes, each stream's unterminated tail is that
//     stream's own final record. Records never merge across streams or across polls: every poll starts with fresh,
//     per-stream splitters, and nothing is carried into the next poll.
//   - the stop-rule matcher and the commit-evidence matcher each look at ONE whole record at a time and keep no state from
//     one record to the next (lib/stoprules.mjs record()/matches()).
//   - a stop record acts at once. Commit evidence is held for the poll and accepted only when that poll's child exits 0.
//   - a poll resolves only after every record of that poll, tails included, has been matched (the close handler matches
//     the tails before it resolves), so a dispatch gate that awaits check() sees every stop the read returned.
// Raw worker output is never written to disk: the evidence bundle holds only the sanitized events the run writes (finding 5).
// No shell is used; the container name and the since value are validated before any process is started.
import { spawn } from "node:child_process";
import { StringDecoder } from "node:string_decoder";

const CONTAINER_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/;
const SINCE_RE = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z|\d+(\.\d+)?[smh])$/;

export function containerLogArgs({ container, since }) {
  if (typeof container !== "string" || !CONTAINER_RE.test(container)) throw new Error("ACC_WORKER_CONTAINER is not a valid container name");
  if (typeof since !== "string" || !SINCE_RE.test(since)) throw new Error("docker --since value must be an RFC 3339 UTC time or a duration");
  return ["logs", "--since", since, container];
}

// One stream of one poll becomes records: its own UTF-8 decoder (a multi-byte character split across chunks survives) and its
// own partial-line buffer. A record is a line without its line ending ("\n" or "\r\n").
export function recordSplitter() {
  const decoder = new StringDecoder("utf8");
  let pending = "";
  const strip = (line) => (line.endsWith("\r") ? line.slice(0, -1) : line);
  return {
    // The complete records now available. The unfinished tail waits for its newline or for end().
    write(chunk) {
      const lines = (pending + decoder.write(chunk)).split("\n");
      pending = lines.pop();
      return lines.map(strip);
    },
    // The stream ended: its unterminated tail (with any incomplete UTF-8 sequence decoded as U+FFFD) is its final record.
    // Returns [] when the stream ended on a newline.
    end() {
      const rest = pending + decoder.end();
      pending = "";
      return rest ? [strip(rest)] : [];
    },
  };
}

// Starts the reader. `watcher` is the stop matcher: record(line) matches ONE whole record (lib/stoprules.mjs createStopWatcher).
// `commitWatcher` (optional) is the call-log matcher: matches(line) tests one whole record, record(line) accepts it
// (createCallLogWatcher). `spawnFn` is injectable.
// Each poll runs one docker logs call with --since set to the last SUCCESSFUL poll's start (the first poll uses the run
// start), so output written between polls is not skipped. check() is an on-demand bounded read for the dispatch gates.
// Output is never stored beyond the poll that read it.
// Every poll is bounded from spawn by pollTimeoutMs. A poll that times out, exits non-zero or fails to spawn is a failed
// read: it is counted, coverage is lost for the run, and onError is signalled AT ONCE (the caller ends the call). A timed
// out child is killed, and no further poll starts until that child has exited.
// Coverage is established only by all of: a successful initial read before dispatch (initialRead), no failed poll
// during the run, and a successful bounded final read after teardown (finalRead). Counts only are kept, for the event log.
export function createContainerLogReader({
  container,
  startIso,
  watcher,
  intervalMs = 1000,
  pollTimeoutMs = 10000,
  spawnFn = spawn,
  dockerBin = "docker",
  onError = () => {},
  commitWatcher = null, // call-log commit evidence: held per poll, accepted only when that poll's child exits 0
  contextWatcher = null, // S1-5 seeded-context records: record(line) for every whole record, parsed in memory only
}) {
  // Validate the name and the start value before any process exists (fail closed at creation).
  containerLogArgs({ container, since: startIso });
  if (!watcher || typeof watcher.record !== "function") {
    throw new Error("container log reader needs a line watcher with record()");
  }
  if (commitWatcher && (typeof commitWatcher.matches !== "function" || typeof commitWatcher.record !== "function")) {
    throw new Error("container log reader needs a commit watcher with matches() and record()");
  }
  let since = startIso;
  let timer = null;
  let running = false; // true from spawn until the child has exited (a killed child still holds the slot until it exits)
  let inFlight = null;
  let current = null; // { child, abandoned } of the poll in flight
  let stopped = false;
  let failed = false;
  let latched = null; // the first monitor failure. Sticky: nothing later clears it.
  let initialOk = false;
  const stats = { polls: 0, failed_polls: 0, bytes: 0 };
  // Monitoring is lost: recorded at once, and the caller is told so it can end the active call.
  const fail = (err) => { failed = true; if (!latched) latched = err; stats.failed_polls++; onError(err); };
  // One docker logs call, bounded by timeoutMs. Resolves true only when it exits 0 (its output has been fed and `since`
  // moved forward). Resolves false at once on a timeout, without waiting for the killed child to exit.
  const poll = (timeoutMs = pollTimeoutMs) => {
    if (stopped || running) return Promise.resolve(false); // never overlap polls, never poll after stop
    running = true;
    stats.polls++;
    const pollStart = new Date().toISOString();
    let args;
    try { args = containerLogArgs({ container, since }); } catch (err) { running = false; fail(err); return Promise.resolve(false); }
    const slot = { child: null, abandoned: false };
    current = slot;
    // Commit records of THIS poll (whole records that matched on their own). They reach commitWatcher only if the child
    // exits 0 (see close below); otherwise they are dropped with the poll.
    const commitRecords = [];
    // One whole record: the stop matcher first (a stop latches at once, before anything else runs), then the commit matcher.
    // Neither keeps state between records. After the final read (stopped) late records are dropped.
    const matchRecord = (rec) => {
      if (stopped || !rec) return;
      watcher.record(rec);
      if (contextWatcher) contextWatcher.record(rec);
      if (commitWatcher && commitWatcher.matches(rec)) commitRecords.push(rec);
    };
    inFlight = new Promise((resolve) => {
      let settled = false;
      const child = spawnFn(dockerBin, args, { windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
      slot.child = child;
      // One splitter per stream, created for this poll only: stdout and stderr never share a partial record, and no partial
      // record survives into the next poll.
      const outRecords = recordSplitter();
      const errRecords = recordSplitter();
      const onChunk = (splitter) => (chunk) => {
        if (stopped) return;
        stats.bytes += chunk.length;
        for (const rec of splitter.write(chunk)) matchRecord(rec);
      };
      child.stdout?.on("data", onChunk(outRecords));
      child.stderr?.on("data", onChunk(errRecords));
      const pollTimer = setTimeout(() => {
        if (settled) return;
        settled = true;
        fail(new Error(`docker logs poll timed out after ${timeoutMs} ms`));
        try { if (typeof child.kill === "function") child.kill(); } catch { /* already exited */ }
        resolve(false);
      }, timeoutMs);
      child.on("error", (err) => {
        clearTimeout(pollTimer);
        // A spawn that never produced a process frees the slot now; otherwise the child's close event does.
        if (child.pid === undefined) running = false;
        if (settled) return;
        settled = true;
        fail(err);
        resolve(false);
      });
      // Exit 0 completes the poll and moves `since` forward. Any other exit is a read failure, so the run cannot finalise as
      // covered. The slot is released only here, so a killed child keeps it until it has really exited.
      child.on("close", (code, signal) => {
        clearTimeout(pollTimer);
        running = false;
        // Each stream's unterminated tail is its own final record, matched NOW, before the poll resolves: a stop in a tail
        // latches before any gate awaiting this read continues. Tails are matched even when the poll already settled (a
        // timed-out or abandoned child), so a stop record is never lost while its read is still being matched. Once a
        // timed-out final read has set `stopped`, late tails are intentionally dropped (matchRecord returns early): the
        // stop has already latched and acted, so nothing later is read. Their commit part is dropped with that poll.
        for (const rec of [...outRecords.end(), ...errRecords.end()]) matchRecord(rec);
        if (settled) return;
        // A child the harness abandoned at a read's own deadline (see settledRead) exits by our kill: not a failure.
        if (slot.abandoned && code === null) { settled = true; resolve(false); return; }
        settled = true;
        if (code === 0) {
          since = pollStart;
          // The poll completed: its commit records, each a whole record that matched on its own, are now accepted.
          if (commitWatcher) for (const rec of commitRecords) commitWatcher.record(rec);
          resolve(true);
          return;
        }
        fail(new Error("docker logs exited with " + (code ?? signal)));
        resolve(false);
      });
    });
    return inFlight;
  };
  // A read: an in-flight timer poll is waited out first (itself bounded), so two reads never overlap.
  // The wait for an in-flight poll is bounded by the caller's timeout. A poll still running after that is abandoned: its
  // child is killed by the harness, and the read reports false (coverage not established).
  const settledRead = async (timeoutMs) => {
    if (running && inFlight) {
      let wait;
      await Promise.race([inFlight, new Promise((resolve) => { wait = setTimeout(resolve, timeoutMs); })]);
      clearTimeout(wait);
      if (running && current && current.child && !current.abandoned) {
        current.abandoned = true;
        try { if (typeof current.child.kill === "function") current.child.kill(); } catch { /* already exited */ }
      }
    }
    if (running) return false;
    return poll(timeoutMs);
  };
  timer = setInterval(() => { poll(); }, intervalMs);
  timer.unref?.(); // the periodic timer never keeps the process alive by itself
  return {
    // Before dispatch: one successful read from the run start. A false result means the caller must not reserve or mint.
    async initialRead({ timeoutMs = 10000 } = {}) {
      // A latched failure is never cleared by a later read: a monitor that has failed cannot start a call.
      if (failed) return false;
      initialOk = await settledRead(timeoutMs);
      return initialOk;
    },
    // Shutdown: stop the timer, settle any in-flight poll, then one bounded final read so output written since the last
    // poll is read (its tails are matched as records when its child closes; nothing is pending afterwards). complete is
    // true only when the run had at least one poll, the initial read succeeded, no poll failed, and the final read succeeded.
    async finalRead({ timeoutMs = 10000 } = {}) {
      if (timer) clearInterval(timer);
      timer = null;
      const finalOk = await settledRead(timeoutMs);
      stopped = true;
      // A stop observed during the run (a stop rule read from the worker output) is never complete coverage.
      const complete = stats.polls > 0 && initialOk && !failed && finalOk && !watcher.stopped;
      return { complete, stopped: watcher.stopped ?? null, readFailures: stats.failed_polls };
    },
    // The timer polls. poll() is a no-op here, so a caller that polls in a wait loop does not spawn docker each time.
    poll: () => true,
    // One read now, without waiting for the timer (tests use it).
    tick: (timeoutMs) => poll(timeoutMs),
    // The latched monitor failure (an Error), or null while the monitor has not failed.
    failure: () => latched,
    // The same check() as the file tail: the docker reader's state is already current (its polls are the checks).
    // Bounded and on demand: reads the source now (the in-flight poll if there is one, otherwise a new bounded read). A
    // failed, timed-out or inconclusive read latches before this returns.
    check: async () => {
      if (!latched && !stopped) {
        const ok = await settledRead(pollTimeoutMs);
        if (!ok && !latched) fail(new Error("docker logs check was inconclusive"));
      }
      return latched;
    },
    stats: () => ({ ...stats, failed }),
  };
}
