// Optional worker container-log reader. When ACC_WORKER_CONTAINER names a container, the harness runs
// `docker logs --since <ts> <container>` on a timer and APPENDS the output to a per-run file. The stop-rule tail then
// reads that file, exactly as it reads ACC_WORKER_LOG. The file is append-only: it is never truncated or rewritten.
// No shell is used; the container name and the since value are validated before any process is started.
import { spawn } from "node:child_process";
import { openSync, closeSync, writeSync } from "node:fs";

const CONTAINER_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/;
const SINCE_RE = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z|\d+(\.\d+)?[smh])$/;

export function containerLogArgs({ container, since }) {
  if (typeof container !== "string" || !CONTAINER_RE.test(container)) throw new Error("ACC_WORKER_CONTAINER is not a valid container name");
  if (typeof since !== "string" || !SINCE_RE.test(since)) throw new Error("docker --since value must be an RFC 3339 UTC time or a duration");
  return ["logs", "--since", since, container];
}

// Creates the per-run file if it is missing (append mode never truncates an existing file). Returns the file path.
export function ensureAppendOnly(outFile) {
  closeSync(openSync(outFile, "a"));
  return outFile;
}

// Starts the reader. `spawnFn` is injectable. Each poll runs one docker logs call with --since set to the previous
// poll's start (the first poll uses the run start). Output is appended as received. stop() ends the timer.
export function createContainerLogReader({
  container,
  outFile,
  startIso,
  intervalMs = 1000,
  spawnFn = spawn,
  dockerBin = "docker",
  onError = () => {},
}) {
  // Validate the name and the start value before any file or process exists (fail closed at creation).
  containerLogArgs({ container, since: startIso });
  ensureAppendOnly(outFile);
  let since = startIso;
  let timer = null;
  let running = false;
  let stopped = false;
  let child = null;
  const fd = openSync(outFile, "a");
  const poll = () => {
    if (stopped || running) return; // never overlap polls, never poll after stop
    running = true;
    const pollStart = new Date().toISOString();
    let args;
    try { args = containerLogArgs({ container, since }); } catch (err) { running = false; onError(err); return; }
    child = spawnFn(dockerBin, args, { windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
    // A late chunk after stop() is dropped, never written to a closed descriptor (that would throw in the event loop).
    const write = (chunk) => { if (!stopped) writeSync(fd, chunk); };
    child.stdout.on("data", write);
    child.stderr.on("data", write);
    child.on("error", (err) => { running = false; onError(err); });
    child.on("close", () => { running = false; since = pollStart; });
  };
  timer = setInterval(poll, intervalMs);
  timer.unref?.();
  return {
    poll,
    // Returns { complete }: false when a docker call was still running at stop, so its tail never reached the file.
    stop() {
      const complete = !running;
      stopped = true;
      if (timer) clearInterval(timer);
      timer = null;
      if (!complete && child && typeof child.kill === "function") { try { child.kill(); } catch { /* already exited */ } }
      try { closeSync(fd); } catch { /* already closed */ }
      return { complete };
    },
  };
}
