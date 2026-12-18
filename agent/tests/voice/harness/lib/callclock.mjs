// Call-relative clock for the harness evidence. Every recorder, events.jsonl entry and screenshot label is stamped
// with `T+mm:ss.mmm` measured from ONE performance.now() anchor taken at call start. The site clock (epoch ms,
// from the harness wall clock) stays as a secondary field, so the Hub-side ordering proof (lib/timing.mjs) is
// unchanged. Pure apart from the injected clock functions, so it is testable without a browser.

export const T_FORMAT = /^T\+\d{2,}:\d{2}\.\d{3}$/;

// Formats a call-relative offset in milliseconds as T+mm:ss.mmm. Negative or non-finite offsets are refused,
// because a stamp before the anchor means the anchor was taken too late.
export function formatT(ms) {
  if (!Number.isFinite(ms) || ms < 0) throw new Error("call-relative offset must be a non-negative finite number of ms");
  const total = Math.round(ms);
  const millis = total % 1000;
  const seconds = Math.floor(total / 1000) % 60;
  const minutes = Math.floor(total / 60000);
  return `T+${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}.${String(millis).padStart(3, "0")}`;
}

// The anchor is set once per call. A second anchor is refused so an event can never be re-based mid-call.
export function createCallClock({ perf = () => globalThis.performance.now(), wall = () => Date.now() } = {}) {
  let anchor = null;
  return {
    anchor() {
      if (anchor) throw new Error("call clock already anchored; refusing to re-base the call");
      anchor = { perfMs: perf(), wallMs: wall() };
      return { anchor_epoch_ms: anchor.wallMs };
    },
    isAnchored() { return anchor !== null; },
    // Stamp for one event. t_rel_ms is the exact offset; T is its display form; epoch_ms is the secondary site clock.
    stamp() {
      if (!anchor) throw new Error("call clock not anchored; call anchor() at call start");
      const rel = perf() - anchor.perfMs;
      const t_rel_ms = Math.max(0, Math.round(rel * 1000) / 1000);
      return { t_rel_ms, T: formatT(t_rel_ms), epoch_ms: wall() };
    },
  };
}
