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
// Each poll runs one docker logs call with --since set to the previous poll's start (the first poll uses the run start).
// Output is fed to the watcher as it arrives and is never stored. stop() ends the timer and reports whether a poll was
// still running; drain() adds the watcher flush and returns the coverage verdict. Counts only are kept, for the event log.
export function createContainerLogReader({
  container,
  startIso,
  watcher,
  intervalMs = 1000,
  spawnFn = spawn,
  dockerBin = "docker",
  onError = () => {},
}) {
  // Validate the name and the start value before any process exists (fail closed at creation).
  containerLogArgs({ container, since: startIso });
  if (!watcher || typeof watcher.feed !== "function" || typeof watcher.flush !== "function") {
    throw new Error("container log reader needs a line watcher with feed() and flush()");
  }
  let since = startIso;
  let timer = null;
  let running = false;
  let stopped = false;
  let child = null;
  let failed = false;
  const stats = { polls: 0, failed_polls: 0, bytes: 0 };
  const fail = (err) => { failed = true; stats.failed_polls++; onError(err); };
  const poll = () => {
    if (stopped || running) return; // never overlap polls, never poll after stop
    running = true;
    stats.polls++;
    const pollStart = new Date().toISOString();
    let args;
    try { args = containerLogArgs({ container, since }); } catch (err) { running = false; fail(err); return; }
    child = spawnFn(dockerBin, args, { windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
    // One decoder per stream, so a multi-byte character split across chunks survives. A late chunk after stop is dropped.
    const outDecoder = new StringDecoder("utf8");
    const errDecoder = new StringDecoder("utf8");
    const onChunk = (decoder) => (chunk) => {
      if (stopped) return;
      stats.bytes += chunk.length;
      watcher.feed(decoder.write(chunk));
    };
    child.stdout.on("data", onChunk(outDecoder));
    child.stderr.on("data", onChunk(errDecoder));
    child.on("error", (err) => { running = false; fail(err); });
    // Exit 0 completes the poll and moves `since` forward. A non-zero exit, or a signal the harness did not send
    // (stop() kills an in-flight poll and its exit is then expected), is a read failure: `since` stays put and the
    // failure is reported, so the run cannot finalise as covered.
    child.on("close", (code, signal) => {
      running = false;
      if (code === 0) { since = pollStart; return; }
      if (code === null && stopped) return; // our own kill at stop()
      fail(new Error("docker logs exited with " + (code ?? signal)));
    });
  };
  timer = setInterval(poll, intervalMs);
  timer.unref?.();
  return {
    // The timer polls. poll() is a no-op here so a caller that polls in a wait loop does not spawn docker each time.
    // tick() runs one poll now (the timer does the same); it is for tests and for the shutdown path.
    poll: () => true,
    tick: poll,
    stats: () => ({ ...stats, failed }),
    // Returns { complete }: false when a docker call was still running at stop (its tail never reached the watcher),
    // or when any poll failed during the run (coverage is then not established).
    stop() {
      const complete = !running && !failed;
      stopped = true;
      if (timer) clearInterval(timer);
      timer = null;
      if (running && child && typeof child.kill === "function") { try { child.kill(); } catch { /* already exited */ } }
      return { complete };
    },
    // Shutdown: stop, flush the watcher's unfinished last line, and report coverage like the file tail's drain().
    drain() {
      const { complete } = this.stop();
      watcher.flush();
      return { complete, stopped: watcher.stopped ?? null, readFailures: stats.failed_polls };
    },
  };
}
