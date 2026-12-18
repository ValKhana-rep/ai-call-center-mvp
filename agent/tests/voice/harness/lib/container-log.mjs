// Optional worker container-log reader. When ACC_WORKER_CONTAINER names a container, the harness runs
// `docker logs --since <ts> <container>` on a timer and feeds the output IN MEMORY to a line watcher (the stop-rule
// matcher and the call-log matcher). Raw worker output is never written to disk: the evidence bundle holds only the
// sanitized events the run writes (finding 5). No shell is used; the container name and the since value are validated
// before any process is started.
import { spawn } from "node:child_process";
import { StringDecoder } from "node:string_decoder";

const CONTAINER_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/;
const SINCE_RE = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z|\d+(\.\d+)?[smh])$/;

export function containerLogArgs({ container, since }) {
  if (typeof container !== "string" || !CONTAINER_RE.test(container)) throw new Error("ACC_WORKER_CONTAINER is not a valid container name");
  if (typeof since !== "string" || !SINCE_RE.test(since)) throw new Error("docker --since value must be an RFC 3339 UTC time or a duration");
  return ["logs", "--since", since, container];
}

// Starts the reader. `watcher` is any object with feed(text) and flush() (lib/stoprules.mjs). `spawnFn` is injectable.
// Each poll runs one docker logs call with --since set to the last SUCCESSFUL poll's start (the first poll uses the run
// start), so output written between polls is not skipped. Output is fed to the watcher as it arrives and is never stored.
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
  commitWatcher = null, // call-log commit evidence: buffered per poll, released only when that poll's child exits 0
}) {
  // Validate the name and the start value before any process exists (fail closed at creation).
  containerLogArgs({ container, since: startIso });
  if (!watcher || typeof watcher.feed !== "function" || typeof watcher.flush !== "function") {
    throw new Error("container log reader needs a line watcher with feed() and flush()");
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
    // Commit evidence of THIS poll. It reaches commitWatcher only if the child exits 0 (see close below).
    let commitBuf = "";
    inFlight = new Promise((resolve) => {
      let settled = false;
      const child = spawnFn(dockerBin, args, { windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
      slot.child = child;
      // One decoder per stream, so a multi-byte character split across chunks survives. A late chunk after stop is dropped.
      const outDecoder = new StringDecoder("utf8");
      const errDecoder = new StringDecoder("utf8");
      // Stop-rule lines act at once. The same text is buffered as commit evidence for this poll only.
      const onChunk = (decoder) => (chunk) => {
        if (stopped) return;
        stats.bytes += chunk.length;
        const text = decoder.write(chunk);
        watcher.feed(text);
        if (commitWatcher) commitBuf += text;
      };
      child.stdout.on("data", onChunk(outDecoder));
      child.stderr.on("data", onChunk(errDecoder));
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
        if (settled) return;
        // A child the harness abandoned at a read's own deadline (see settledRead) exits by our kill: not a failure.
        if (slot.abandoned && code === null) { settled = true; resolve(false); return; }
        settled = true;
        if (code === 0) {
          since = pollStart;
          // The poll completed: its buffered commit evidence is now eligible.
          if (commitWatcher && commitBuf) commitWatcher.feed(commitBuf);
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
    // poll is read, then flush the watcher's unfinished last line. complete is true only when the run had at least one
    // poll, the initial read succeeded, no poll failed, and the final read succeeded.
    async finalRead({ timeoutMs = 10000 } = {}) {
      if (timer) clearInterval(timer);
      timer = null;
      const finalOk = await settledRead(timeoutMs);
      stopped = true;
      watcher.flush();
      const complete = stats.polls > 0 && initialOk && !failed && finalOk;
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
