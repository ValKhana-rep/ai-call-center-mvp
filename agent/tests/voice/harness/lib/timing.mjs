// Ordering evidence for the post-call Hub-side proof (council X-10, option a; see README "Ordering proof").
// Pure functions, except fetchClockSample (a single HEAD request, live runs only). No browser, no keys.
//
// Clock: the site's HTTP Date header gives whole seconds, so the server time behind a sample lies in
// [date, date + 1000 ms). The estimate is the middle of that second. Offset = server - harness, both UTC epoch ms.
// A sample brackets the request: harness time is the midpoint of send and receive.
//
// Tolerance T (TOLERANCE_S = 3 s, inside the register's 2-5 s band). It is used for: the largest allowed
// start-to-end clock drift, the largest allowed round trip, and the margin inside which a harness-vs-server
// ordering is INCONCLUSIVE (which the checker treats as FAIL). The spoken "yes" to confirm click gap is at least
// 3 x T = 9 s (min_gap_from in a scenario). No ui: wren scenario sets it at present, so the harness does not
// enforce it in AH runs and the ordering dry run does not exercise it (backlog P-146).

export const TOLERANCE_S = 3;
export const TOLERANCE_MS = TOLERANCE_S * 1000;
export const MIN_GAP_MS = 3 * TOLERANCE_MS;
export const CAPTURE_SCHEMA = "acc-voice-ordering-capture/2";
// A clock sample whose round trip is longer than this is unusable: the Date header could be from anywhere in it.
export const RTT_CAP_MS = 1000;
// Whole-second Date header: the server time lies in [date, date + 1000 ms), so the centre estimate carries 500 ms.
const DATE_HALF_SECOND_MS = 500;

// Marker name -> how it is found in the event log. The checker reads these by name.
export const MARKER_NAMES = [
  "run_start",
  "step9_prompt",
  "yes_end",
  "confirm_click",
  "after_step13",
  "after_step19",
  "after_call4",
  "after_call5",
  "after_call6",
  "after_call7",
  "after_call7b",
  "after_call8",
  "hangup",
  "run_end",
];

// Event kinds that produce ordering markers in buildMarkers (plus confirmation_panel).
export const MARKER_EVENT_KINDS = new Set([
  "run_start",
  "confirmation_panel",
  "speak_end",
  "click",
  "snapshot_taken",
  "hangup",
  "run_end",
]);

// Real-time wait so the next ordering-marker event is recorded in a strictly later millisecond.
export async function waitNextMs(
  afterMs,
  { now = () => Date.now(), sleepFn = (ms) => new Promise((r) => setTimeout(r, ms)) } = {},
) {
  if (!Number.isFinite(afterMs)) return now();
  let t = now();
  while (t <= afterMs) {
    await sleepFn(1);
    t = now();
  }
  return t;
}

// Pure: milliseconds still to wait so that `nowMs` is at least MIN_GAP_MS after the spoken yes.
export function gapRemainingMs(yesEndMs, nowMs, requiredMs = MIN_GAP_MS) {
  if (!Number.isFinite(yesEndMs) || !Number.isFinite(nowMs)) throw new Error("gap needs both times");
  return Math.max(0, yesEndMs + requiredMs - nowMs);
}

// One clock sample from a request's send and receive times and the response's Date header.
export function offsetSample({ phase, tSendMs, tRecvMs, dateHeader }) {
  const base = { phase, t_send_ms: tSendMs, t_recv_ms: tRecvMs, date_header: typeof dateHeader === "string" ? dateHeader : null };
  const serverStart = typeof dateHeader === "string" ? Date.parse(dateHeader) : NaN;
  if (!Number.isFinite(serverStart)) return { ...base, error: "no usable Date header" };
  const rtt = tRecvMs - tSendMs;
  if (!Number.isFinite(rtt) || rtt < 0) return { ...base, error: "invalid round trip" };
  const mid = (tSendMs + tRecvMs) / 2;
  const serverEstimate = serverStart + DATE_HALF_SECOND_MS; // centre of the whole second the header names
  return {
    ...base,
    rtt_ms: rtt,
    server_ms: serverStart,
    offset_ms: Math.round(serverEstimate - mid),
    uncertainty_ms: DATE_HALF_SECOND_MS + Math.round(rtt / 2),
  };
}

// A sample is usable for the start of a run only when its raw evidence is present and its round trip is within the cap.
// Returns null when usable, else a fixed reason. Called BEFORE the call is reserved: an unusable start spends nothing.
export function startSampleProblem(sample) {
  if (!sample || sample.error) return "clock sample missing";
  if (typeof sample.date_header !== "string") return "Date header missing";
  if (!Number.isFinite(sample.rtt_ms) || sample.rtt_ms > RTT_CAP_MS) return "clock sample round trip above the cap";
  return null;
}

// Start and end samples -> the offset to correct harness times by, and whether it can be trusted.
// Status: OK, MISSING (a sample absent, or without a Date header), UNRELIABLE (round trip above the cap), DRIFT (start and
// end differ by more than T). Anything but OK fails the run. band_ms is the comparison band for every harness-against-server
// ordering: max(T, uncertainty + drift), with the WORST uncertainty of the two samples (never averaged away). The checker
// (acc_voice_records.py) recomputes all of this from the raw evidence and does not trust these numbers.
export function summarizeClock(start, end, toleranceMs = TOLERANCE_MS) {
  for (const [name, sample] of [["start", start], ["end", end]]) {
    if (!sample || sample.error || !Number.isFinite(sample.offset_ms) || typeof sample.date_header !== "string") {
      return { status: "MISSING", reason: `${name} clock sample missing`, tolerance_ms: toleranceMs };
    }
  }
  if (start.rtt_ms > RTT_CAP_MS || end.rtt_ms > RTT_CAP_MS) {
    return { status: "UNRELIABLE", reason: "clock sample round trip above the cap", tolerance_ms: toleranceMs };
  }
  const drift = Math.abs(end.offset_ms - start.offset_ms);
  const offset = Math.round((start.offset_ms + end.offset_ms) / 2);
  const uncertainty = Math.max(start.uncertainty_ms, end.uncertainty_ms);
  const band = Math.max(toleranceMs, uncertainty + drift);
  if (drift > toleranceMs) {
    return { status: "DRIFT", reason: "start and end clock offsets differ by more than tolerance", offset_ms: offset, drift_ms: drift, uncertainty_ms: uncertainty, band_ms: band, tolerance_ms: toleranceMs };
  }
  return { status: "OK", offset_ms: offset, drift_ms: drift, uncertainty_ms: uncertainty, band_ms: band, tolerance_ms: toleranceMs };
}

// One HEAD request to the site, timed. A failure returns a sample with an error and never the URL.
export async function fetchClockSample(url, phase, { fetchFn = globalThis.fetch, now = () => Date.now(), timeoutMs = 5000 } = {}) {
  const tSendMs = now();
  let response;
  try {
    response = await fetchFn(url, { method: "HEAD", redirect: "manual", cache: "no-store", signal: AbortSignal.timeout(timeoutMs) });
  } catch {
    return { phase, t_send_ms: tSendMs, error: "clock request failed" };
  }
  const tRecvMs = now();
  return offsetSample({ phase, tSendMs, tRecvMs, dateHeader: response.headers.get("date") });
}

// Pure: marker times (harness UTC epoch ms, or null) from the run's event log. Events carry `kind`, `epoch_ms`,
// and the scenario step that was running (`step`), plus `label`, `selector` or `visible` where used.
export function buildMarkers(events) {
  const first = (pred) => events.find(pred)?.epoch_ms ?? null;
  const yesEnd = first((e) => e.kind === "speak_end" && (e.step_id === "step9_spoken_yes_no_click" || e.step_id === "c5_spoken_yes_no_click"));
  return {
    run_start: first((e) => e.kind === "run_start"),
    step9_prompt: first((e) => e.kind === "confirmation_panel" && e.visible === true && (yesEnd === null || e.epoch_ms <= yesEnd)),
    yes_end: yesEnd,
    confirm_click: first((e) => e.kind === "click" && e.selector === "#confirm"),
    after_step13: first((e) => e.kind === "snapshot_taken" && e.label === "after-step13"),
    after_step19: first((e) => e.kind === "snapshot_taken" && e.label === "after-step19"),
    after_call4: first((e) => e.kind === "snapshot_taken" && e.label === "after-call4"),
    after_call5: first((e) => e.kind === "snapshot_taken" && e.label === "after-call5"),
    after_call6: first((e) => e.kind === "snapshot_taken" && e.label === "after-call6"),
    after_call7: first((e) => e.kind === "snapshot_taken" && e.label === "after-call7"),
    after_call7b: first((e) => e.kind === "snapshot_taken" && e.label === "after-call7b"),
    after_call8: first((e) => e.kind === "snapshot_taken" && e.label === "after-call8"),
    hangup: first((e) => e.kind === "hangup"),
    run_end: first((e) => e.kind === "run_end"),
  };
}

// The capture the checker reads. `clockStart` / `clockEnd` are samples (or null when not taken).
export function buildOrderingCapture({ scenario, mode, runId, events, clockStart, clockEnd, clockNote = null }) {
  const clock = clockNote && !clockStart && !clockEnd
    ? { status: "NOT_SAMPLED", reason: clockNote, start: null, end: null }
    : { ...summarizeClock(clockStart, clockEnd), start: clockStart ?? null, end: clockEnd ?? null };
  return {
    schema: CAPTURE_SCHEMA,
    scenario,
    mode,
    run_id: runId ?? null,
    tolerance_s: TOLERANCE_S,
    min_gap_ms: MIN_GAP_MS,
    clock,
    markers: buildMarkers(events),
  };
}
