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
