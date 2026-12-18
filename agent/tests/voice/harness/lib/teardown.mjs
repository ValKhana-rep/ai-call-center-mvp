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

// Browser teardown for a live run. The browser is the caller's writer of the call: once its close has settled,
// the worker log can be drained as the run's last word. A close that rejects, or does not settle in time, means
// the run cannot prove it has finished, so the caller must treat log coverage as NOT established (never DONE).
// Returns true only for a close that resolved in time (or for no browser at all).
// Bounded forced termination of the browser process. It does not use the graceful browser.close(), so it works when that
// close rejects or hangs. Resolves true only when the process has exited within the grace period. A browser without a
// process handle cannot be terminated here, so it resolves false.
export async function forceTerminateBrowser(browser, graceMs) {
  const child = browser && typeof browser.process === "function" ? browser.process() : null;
  if (!child || typeof child.kill !== "function") return false;
  if (child.exitCode !== null || child.signalCode !== null) return true;
  return new Promise((resolve) => {
    const timer = setTimeout(() => resolve(false), graceMs);
    child.once("exit", () => { clearTimeout(timer); resolve(true); });
    try { child.kill("SIGKILL"); } catch { /* already exited */ }
  });
}

// Shutdown of one browser, bounded: a graceful close within closeGraceMs, then a forced termination within killGraceMs.
// `closed` is true ONLY for a graceful close that resolved (a confirmed shutdown). A forced kill is never a confirmed
// shutdown, so `closed` stays false and the caller must treat coverage as not established.
export async function hardCloseBrowser(browser, { closeGraceMs = 5000, killGraceMs = 5000 } = {}) {
  if (!browser) return { closed: true, killed: false };
  const closed = await closeBrowserForCoverage(browser, closeGraceMs);
  if (closed) return { closed: true, killed: false };
  const killed = await forceTerminateBrowser(browser, killGraceMs);
  return { closed: false, killed };
}

// Arms the deadline hard close. When `delayMs` elapses the hard close runs (onFire first), whatever the state of the
// graceful close. The timer is the caller's to clear, and it must be cleared only after a confirmed shutdown: state.result
// holds the hard close's outcome once it has run.
export function armHardClose({ browser, delayMs, closeGraceMs, killGraceMs, onFire = () => {} }) {
  const state = { fired: false, result: null };
  const timer = setTimeout(() => {
    state.fired = true;
    onFire();
    state.result = hardCloseBrowser(browser, { closeGraceMs, killGraceMs });
  }, delayMs);
  return { timer, state };
}

export async function closeBrowserForCoverage(browser, timeoutMs) {
  if (!browser) return true;
  let timer;
  const timedOut = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error("browser close timed out")), timeoutMs);
  });
  try {
    await Promise.race([browser.close(), timedOut]);
    return true;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}
