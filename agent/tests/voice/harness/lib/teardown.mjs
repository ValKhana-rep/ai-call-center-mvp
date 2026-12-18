import { writeFileSync } from "node:fs";
import { join } from "node:path";

export const REMOTE_AUDIO_SAVE_TIMEOUT_MS = 8000;

// Stops each active remote-audio MediaRecorder on `page` and returns base64-encoded WebM payloads.
export async function collectRemoteTracks(page) {
  if (!page) return [];
  return page.evaluate(async () => {
    const list = window.__accRec ? window.__accRec.tracks : [];
    for (const t of list) {
      if (t.recorder && t.recorder.state !== "inactive") {
        await new Promise((r) => { t.recorder.addEventListener("stop", r, { once: true }); t.recorder.stop(); });
      }
    }
    const out = [];
    for (const t of list) {
      const bytes = new Uint8Array(await new Blob(t.chunks, { type: t.mimeType || "audio/webm" }).arrayBuffer());
      let bin = ""; for (let i = 0; i < bytes.length; i += 8192) bin += String.fromCharCode(...bytes.subarray(i, i + 8192));
      out.push({ index: t.index, error: t.error, bytes: bytes.length, webmB64: btoa(bin) });
    }
    return out;
  });
}

// Returns an idempotent async saver that persists remote tracks to `<runDir>/audio/` once.
// Safe to call from both an early stop handler (before browser.close()) and normal/finally teardown.
export function createRemoteAudioSaver({
  getPage,
  runDir,
  log,
  collect = collectRemoteTracks,
  timeoutMs = REMOTE_AUDIO_SAVE_TIMEOUT_MS,
}) {
  let promise = null;
  return () => {
    if (promise) return promise;
    const page = getPage();
    if (!page) return Promise.resolve([]);
    promise = (async () => {
      let timer;
      const timedOut = new Promise((resolve) => {
        timer = setTimeout(() => {
          log.event("audio_save_timed_out", { message: "audio save timed out", timeout_ms: timeoutMs });
          resolve(null);
        }, timeoutMs);
      });
      let tracks;
      try {
        tracks = await Promise.race([collect(page), timedOut]);
      } finally {
        clearTimeout(timer);
      }
      if (tracks === null) return [];
      for (const t of tracks) {
        if (t.bytes > 0) writeFileSync(join(runDir, "audio", `remote-track-${t.index}.webm`), Buffer.from(t.webmB64, "base64"));
        log.event("remote_track_captured", { index: t.index, bytes: t.bytes, error: t.error });
      }
      return tracks;
    })().catch((err) => {
      log.event("remote_track_save_failed", { error: err?.message ?? String(err) });
      return [];
    });
    return promise;
  };
}

// Browser teardown works on a BrowserServer (chromium.launchServer()), the only Playwright object with a process handle:
// server.close() is the graceful close, server.kill() terminates the process and waits for it, and server.process() is the
// child process. A Browser from chromium.connect() has none of these, so it is never passed here.
//
// ONE shutdown per browser: createBrowserShutdown returns an object whose run() is memoised. The stop handler, the deadline
// hard close and the normal teardown all call the same run(), so server.close() is called once, never a second time.
// A shutdown is clean ONLY when the graceful close resolves AND the process then exits by itself, with no kill. Any forced
// kill, a close that rejects or hangs, or a process still alive after the close is UNPROVEN (closed: false). The caller then
// takes the worst-case charge and campaign_halt, and never marks coverage as covered.

// Bounded forced termination. Resolves true only when the browser process has exited within graceMs (awaited, so the
// caller's verdict is sealed after the exit). A server without a process handle cannot be terminated here: resolves false.
export async function forceTerminateBrowser(server, graceMs) {
  const child = server && typeof server.process === "function" ? server.process() : null;
  if (!child) return false;
  if (child.exitCode !== null || child.signalCode !== null) return true;
  let timer;
  const bound = new Promise((resolve) => { timer = setTimeout(() => resolve(false), graceMs); });
  const exited = new Promise((resolve) => { child.once("exit", () => resolve(true)); });
  try {
    // kill() resolves once the process has exited; its rejection (already exited) is not an error here.
    Promise.resolve().then(() => server.kill()).catch(() => {});
    return await Promise.race([exited, bound]);
  } finally {
    clearTimeout(timer);
  }
}

// Graceful close of the browser server, bounded. Resolves true only when it settled in time.
export async function closeBrowserForCoverage(server, timeoutMs) {
  if (!server) return true;
  let timer;
  const timedOut = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error("browser close timed out")), timeoutMs);
  });
  try {
    await Promise.race([server.close(), timedOut]);
    return true;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

// Exit evidence for one browser process. The 'exit' listener is attached BEFORE the graceful close, so the exit that the
// close causes is always seen. A process that had already exited before the listener was attached reports its state then.
// exitWithin(ms) resolves { code, signal } from the exit event (or the pre-attach state), or null when there is no
// exit event within ms (or no process handle at all).
function watchExit(child) {
  if (!child) return { exitWithin: async () => null };
  const preexisting = child.exitCode !== null || child.signalCode !== null
    ? { code: child.exitCode, signal: child.signalCode }
    : null;
  let seen = null;
  const waiters = [];
  if (!preexisting) {
    child.once("exit", (code, signal) => {
      seen = { code, signal };
      for (const wake of waiters.splice(0)) wake(seen);
    });
  }
  return {
    exitWithin(ms) {
      if (preexisting) return Promise.resolve(preexisting);
      if (seen) return Promise.resolve(seen);
      let timer;
      const bound = new Promise((resolve) => { timer = setTimeout(() => resolve(null), ms); });
      const exited = new Promise((resolve) => { waiters.push(resolve); });
      return Promise.race([exited, bound]).finally(() => clearTimeout(timer));
    },
  };
}

// Affirmative clean exit: code 0 and no signal. Anything else (a signal, a non-zero code, no exit event) is unproven.
export function isCleanExit(exit) {
  return Boolean(exit) && exit.code === 0 && exit.signal === null;
}

// The one shutdown of a browser. Clean ONLY with affirmative exit evidence after a resolved close. A close that resolves
// while the process is SIGKILLed is unproven (Playwright's close() can kill Chromium itself and still resolve).
async function performShutdown(server, { closeGraceMs, killGraceMs }) {
  const child = typeof server.process === "function" ? server.process() : null;
  const exit = watchExit(child); // attached before close()
  const closed = await closeBrowserForCoverage(server, closeGraceMs);
  if (closed) {
    const evidence = await exit.exitWithin(killGraceMs);
    if (isCleanExit(evidence)) return { closed: true, killed: false };
    // A signal ended the process: a kill that was not a clean exit. Unproven, and recorded as a kill.
    if (evidence && evidence.signal !== null) return { closed: false, killed: true };
    // A non-zero exit with no signal: unproven, and no kill was sent by the harness.
    if (evidence) return { closed: false, killed: false };
    // No exit event: the process is still alive after the close. Fall through to the forced termination.
  }
  // The close rejected or hung, or the process did not exit: force it down, which is never a clean shutdown.
  const killed = await forceTerminateBrowser(server, killGraceMs);
  return { closed: false, killed };
}

// Monitor loss: the shared shutdown starts at once. Audio capture is started first (it must reach the page before the page
// closes), but it is never awaited, so a slow or stuck capture cannot delay the teardown.
export function startTeardownNow(shutdown, saveAudio) {
  try { Promise.resolve(saveAudio()).catch(() => {}); } catch { /* the saver records its own failures */ }
  return shutdown.run();
}

// Grace periods. A graceful close gets 10 s: a slow but clean close on a loaded Windows machine must not be misread as a
// forced kill (that would halt the campaign). The forced kill gets 5 s. Worst case 15 s, inside the 30 s shutdown margin.
export const SHUTDOWN_GRACE = Object.freeze({ closeGraceMs: 10000, killGraceMs: 5000 });

export function createBrowserShutdown(getServer, { closeGraceMs = SHUTDOWN_GRACE.closeGraceMs, killGraceMs = SHUTDOWN_GRACE.killGraceMs } = {}) {
  const read = typeof getServer === "function" ? getServer : () => getServer;
  let pending = null;
  return {
    // Memoised: every caller awaits the same promise, so the close and any kill happen exactly once.
    run() {
      const server = read();
      // Before launch there is nothing to shut down. Not memoised, so the later teardown still shuts the browser down.
      if (!server) return Promise.resolve({ closed: true, killed: false });
      if (!pending) pending = performShutdown(server, { closeGraceMs, killGraceMs });
      return pending;
    },
  };
}

// Shutdown of one browser (kept for callers that need a single result). Same rules as createBrowserShutdown.
export function hardCloseBrowser(server, opts = {}) {
  return createBrowserShutdown(server, opts).run();
}

// Arms the deadline hard close. When `delayMs` elapses the shared shutdown runs (onFire first), whatever the state of a
// graceful close already in progress. The timer is the caller's to clear, and it must be cleared only after a confirmed
// shutdown: state.result holds the shutdown's outcome once it has run.
export function armHardClose({ shutdown, delayMs, onFire = () => {} }) {
  const state = { fired: false, result: null };
  const timer = setTimeout(() => {
    state.fired = true;
    onFire();
    state.result = shutdown.run();
  }, delayMs);
  return { timer, state };
}
