// Panel selectors and pure state helpers for the Wren (guest) and Desk (staff) call panels (S2-8, section 3.1).
// Testids come from docs/receptionist/contracts/dom-contract.md. Nothing here reads a transcript or a token.

export const WREN = Object.freeze({
  start: "wren-call-start", panel: "wren-call-panel", state: "wren-call-state", notice: "wren-call-notice",
  timer: "wren-call-timer", mute: "wren-call-mute", hangup: "wren-call-hangup", enableAudio: "wren-call-enable-audio",
  holdBanner: "wren-call-hold-banner", voice: "wren-call-voice", verify: "wren-call-verify", verifyInput: "wren-call-verify-input",
  verifySubmit: "wren-call-verify-submit", verifyResult: "wren-call-verify-result", confirm: "wren-call-confirm",
  confirmSummary: "wren-call-confirm-summary", confirmYes: "wren-call-confirm-yes", confirmNo: "wren-call-confirm-no",
  ended: "wren-call-ended", audioSink: "wren-call-audio-sink",
});
// Website chat ids (azure-haven site, tools/qa/wren-ai.e2e.mjs); not part of dom-contract.md.
export const WREN_CHAT = Object.freeze({ launcher: "wren-launcher", panel: "wren-panel", input: "wren-input", send: "wren-send", thinking: "wren-thinking" });
export const DESK = Object.freeze({
  panel: "acc-call-panel", join: "acc-call-join", leave: "acc-call-leave", state: "acc-call-state",
  notice: "acc-call-notice", timer: "acc-call-timer", mute: "acc-call-mute", hold: "acc-call-hold", resume: "acc-call-resume",
  returnToAi: "acc-call-return-to-ai", hangup: "acc-call-hangup", hangupConfirm: "acc-call-hangup-confirm",
  hangupConfirmYes: "acc-call-hangup-confirm-yes", hangupConfirmNo: "acc-call-hangup-confirm-no", holdTimer: "acc-call-hold-timer",
  voice: "acc-call-voice", audioSink: "acc-call-audio-sink", ended: "acc-call-ended",
});
export const tid = (id) => `[data-testid="${id}"]`;

// One DOM read, no waiting: visible and enabled flags of a selector. Never throws on a missing element.
export function probe(page, selector) {
  return page.evaluate((sel) => {
    const el = document.querySelector(sel);
    if (!el) return { present: false, visible: false, enabled: false };
    const visible = !el.hidden && el.getClientRects().length > 0;
    return { present: true, visible, enabled: !el.disabled };
  }, selector);
}
// Guest label copy (website wren-call.js STATE_COPY). Used only for turn-taking.
export const WREN_LISTENING_COPY = Object.freeze(["Connected. The AI receptionist is listening.", "The AI receptionist is listening."]);
export const WREN_SPEAKING_COPY = Object.freeze(["The AI receptionist is speaking."]);

// Passed to page.evaluate. Self-contained: no closure variables, so the testid strings are repeated inside.
export function readPanelState(kind) {
  const ids = kind === "wren"
    ? { panel: "wren-call-panel", state: "wren-call-state", notice: "wren-call-notice", voice: "wren-call-voice", ended: "wren-call-ended", verify: "wren-call-verify", confirm: "wren-call-confirm", mute: "wren-call-mute", join: null }
    : { panel: "acc-call-panel", state: "acc-call-state", notice: "acc-call-notice", voice: "acc-call-voice", ended: "acc-call-ended", verify: null, confirm: "acc-call-hangup-confirm", mute: "acc-call-mute", join: "acc-call-join" };
  const root = document.querySelector(`[data-testid="${ids.panel}"]`);
  const at = (id) => (id ? document.querySelector(`[data-testid="${id}"]`) : null);
  const visible = (el) => Boolean(el) && !el.hidden && el.getClientRects().length > 0;
  const enabled = (el) => Boolean(el) && !el.disabled;
  const voiceEl = at(ids.voice);
  const stateEl = at(ids.state);
  const noticeEl = at(ids.notice);
  const endedEl = at(ids.ended);
  return {
    present: Boolean(root),
    hidden: root ? Boolean(root.hidden) : true,
    state: root?.dataset.callState ?? null,
    floor: root?.dataset.floor ?? null,
    hold: root?.dataset.hold ? root.dataset.hold : "none",
    epoch: root?.dataset.epoch ?? null,
    notice: noticeEl ? noticeEl.textContent.trim() : "",
    label: stateEl ? stateEl.textContent.trim() : "",
    voiceActive: voiceEl ? voiceEl.dataset.active === "true" : false,
    ended: endedEl ? endedEl.textContent.trim().length > 0 : false,
    verifyVisible: visible(at(ids.verify)),
    confirmVisible: visible(at(ids.confirm)),
    muteEnabled: enabled(at(ids.mute)),
    joinEnabled: ids.join ? enabled(at(ids.join)) : false,
    tracks: window.__accRec ? window.__accRec.tracks.length : 0,
  };
}

// The agent turn state from the guest label and voice flag. Pure.
export function agentStateOf(s) {
  if (s.voiceActive || WREN_SPEAKING_COPY.includes(s.label)) return "speaking";
  if (WREN_LISTENING_COPY.includes(s.label)) return "listening";
  return null;
}

// First index i >= cursor where every key given in `want` equals history[i][key]; -1 when none. Pure.
export function matchHistory(history, cursor, want) {
  const keys = ["state", "hold", "floor", "notice"].filter((k) => want[k] !== undefined);
  for (let i = cursor; i < history.length; i++) {
    if (keys.every((k) => history[i][k] === want[k])) return i;
  }
  return -1;
}

// True when a voice entry is active inside [startMs, endMs], or the last entry before startMs is active. Pure.
export function voiceActiveInWindow(history, startMs, endMs) {
  const voice = history.filter((e) => e.testid === "wren-call-voice" && typeof e.active === "boolean");
  if (voice.some((e) => e.active === true && e.t >= startMs && e.t <= endMs)) return true;
  let last = null;
  for (const e of voice) {
    if (e.t < startMs) last = e;
  }
  return Boolean(last && last.active === true);
}

// Digit-changed copy of a six-digit-or-longer code: the last digit moves to (d+1) mod 10. Pure.
export function wrongCode(code) {
  const last = Number(code[code.length - 1]);
  return code.slice(0, -1) + String((last + 1) % 10);
}

// Passed to page.evaluate. Returns the page's recorded states. With `sample`, it first takes one sampling pass of the call
// panels (inject.mjs window.__accSampleStates), in the same page call, so a change the 50 ms interval has not reached yet
// is in the array that is returned. A page without the recorder returns the empty list.
export function readRecorded(sample) {
  if (sample && typeof window.__accSampleStates === "function") window.__accSampleStates();
  return window.__accStates || [];
}

// Polls readPanelState every 250 ms (the current view), and logs one call_state event per recorded change. The changes come
// from the page's own state recorder (inject.mjs), so a transition that lasts less than one poll is still logged.
export function createPanelMonitor({ page, kind, role, log }) {
  const testid = kind === "wren" ? "wren-call-panel" : "acc-call-panel";
  let current = null;
  let consumed = 0;
  let timer = null;
  // Ticks and flushes run one after another. Each read then sees a snapshot at least as new as the last one logged; an
  // overlapping stale snapshot would move `consumed` back and log the same entries again.
  let queue = Promise.resolve();
  const serial = (job) => {
    const run = queue.then(job);
    queue = run.catch(() => {});
    return run.catch(() => {});
  };
  const logNew = (all) => {
    if (all.length < consumed) consumed = 0; // a navigation reset the page's history
    for (let i = consumed; i < all.length; i++) {
      const e = all[i];
      if (e.testid !== testid) continue;
      log.event("call_state", { role, state: e.state, hold: e.hold, floor: e.floor, epoch: e.epoch, notice: e.notice });
    }
    consumed = all.length;
  };
  const poll = (sample) => serial(async () => {
    current = await page.evaluate(readPanelState, kind);
    logNew(await page.evaluate(readRecorded, sample));
  });
  let polling = false; // a due poll is dropped while one runs, so a slow page builds no backlog for the flush to wait for
  timer = setInterval(() => {
    if (polling) return;
    polling = true;
    poll(false).then(() => { polling = false; });
  }, 250);
  return {
    current: () => current,
    history: async (fromIdx = 0) => {
      const all = await page.evaluate(() => window.__accStates || []);
      return all.slice(fromIdx);
    },
    // Refreshes current(), samples the panels once more and logs whatever the page recorded since the last log (call before stop, so the last
    // transition is kept even when the 50 ms interval has not reached it).
    flush: () => poll(true),
    stop: () => { if (timer) clearInterval(timer); timer = null; },
  };
}
