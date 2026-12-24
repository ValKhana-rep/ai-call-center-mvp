// Desk ticket call panel (S2-2, W6; contract acc-receptionist/1: desk-methods.md, hold-capability.md,
// dom-contract.md §3). Builds the in-form call panel for an HD Ticket that has a live warm-transfer call.
// It renders NO page of its own: hd_ticket_join.js (doctype_js) mounts the element.
//
// Native reuse: the Room, microphone, timer, level meters, hold state and teardown come from the shared
// call core (window.AccCall). The grant release and the pagehide keepalive follow the call core's teardown rules.
//
// Rules this file keeps:
// - Hold, phase and state come ONLY from room metadata (through the call core and the metadata document
//   for the epoch). The panel never sets hold locally; Hold, Resume, Return to AI and Hang up ask the
//   server for a one-use capability, then post it to the worker, and the metadata decides what shows.
// - Join follows join_view: enabled only while the escalation is "waiting" (sent with its call_key and n),
//   disabled while "preparing", re-read on the form's ping and every 2 s for at most 30 s. The microphone is
//   published only after the server's publish grant. The rest of the panel follows the live call.
// - Hang up has its own confirmation dialog inside the panel. Return to AI keeps the call alive until the
//   server accepts it, then leaves the room.
// - Every server reply is read as data and rendered with textContent only. The grant id is held in memory
//   for this tab; the room token and capability live in local variables cleared after one use.
// - The grant is released on leave, on call end, on destroy and on pagehide (keepalive fetch).
"use strict";

(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && module.exports) module.exports = api;
  root.AccDeskCallPanel = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function (root) {
  // ---- constants (contract names live here) -----------------------------------------------------
  const METHODS = Object.freeze({
    JOIN_VIEW: "ai_call_center.api.call_panel.join_view",
    JOIN_CONFIG: "ai_call_center.api.call_panel.join_config",
    ISSUE_CAPABILITY: "ai_call_center.api.call_panel.issue_capability",
    REQUEST_GRANT: "ai_call_center.api.handoff.request_grant",
    RELEASE: "ai_call_center.api.handoff.release",
  });
  const ACTIONS = Object.freeze({
    HOLD: "hold",
    RESUME: "resume",
    RETURN_TO_AI: "return_to_ai",
    HANG_UP: "hang_up",
  });
  const TESTID = Object.freeze({
    root: "acc-call-panel",
    ticket: "acc-call-ticket",
    unavailable: "acc-call-unavailable",
    secure: "acc-call-secure",
    join: "acc-call-join",
    leave: "acc-call-leave",
    startAudio: "acc-call-start-audio",
    state: "acc-call-state",
    notice: "acc-call-notice",
    timer: "acc-call-timer",
    holdTimer: "acc-call-hold-timer",
    limitWarning: "acc-call-limit-warning",
    mute: "acc-call-mute",
    hold: "acc-call-hold",
    resume: "acc-call-resume",
    returnToAi: "acc-call-return-to-ai",
    hangUp: "acc-call-hangup",
    hangUpConfirm: "acc-call-hangup-confirm",
    hangUpConfirmYes: "acc-call-hangup-confirm-yes",
    hangUpConfirmNo: "acc-call-hangup-confirm-no",
    voice: "acc-call-voice",
    audioSink: "acc-call-audio-sink",
    ended: "acc-call-ended",
    participants: "acc-call-participants",
    error: "acc-call-error",
  });
  const STATE_TEXT = Object.freeze({
    idle: "Not in the call",
    connecting: "Connecting",
    connected: "Connected",
    "ai-speaking": "AI receptionist speaking",
    "ai-listening": "AI receptionist listening",
    "on-hold": "Caller on hold",
    reconnecting: "Reconnecting",
    ended: "Call ended",
  });
  // Fixed Desk copy, keyed by the room-metadata notice (dom-contract.md §4). Unknown keys show nothing.
  const DESK_NOTICE = Object.freeze({
    escalation_requested: "Caller waiting. Join to take the call.",
    initial_hold: "Caller waiting. Join to take the call.",
    staff_admitting: "Joining...",
    staff_joined: "You are connected.",
    hold_soft_warning: "The caller has been on hold for 3 minutes.",
    staff_reconnecting: "Reconnecting...",
    unanswered: "Missed: the caller was returned to the AI receptionist.",
    staff_left: "The call went back to the AI receptionist.",
    hold_limit: "The call went back to the AI receptionist.",
    returning_to_ai: "Handed back to the AI receptionist.",
  });
  const TEXT = Object.freeze({
    join: "Join call",
    leave: "Leave",
    mute: "Mute",
    unmute: "Unmute",
    hold: "Hold",
    resume: "Resume",
    returnToAi: "Return to AI",
    hangUp: "Hang up",
    hangUpConfirm: "End the call for the guest? The AI receptionist does not take the call back.",
    hangUpYes: "End the call",
    hangUpNo: "Keep the call",
    startAudio: "Enable audio",
    holdElapsed: "On hold",
    holdLeft: "AI takes the call back in",
    callerOnHold: "Caller on hold.",
    callEndsSoon: "This call will end soon. Offer the caller a callback.",
    noConfig: "The call's audio service is not configured. Ask an administrator.",
    unreachable: "The server could not be reached.",
    notAvailable: "Not available: the call may have been taken or may not be assigned to you.",
    preparing: "Preparing the call...",
    relay: "The audio server refused or did not answer. The call may have gone back to the AI receptionist.",
    actionRelay: "The call server refused or did not answer. Try again.",
    actionTimeout: "The server did not answer in time. The buttons show the call's real state: check it before you try again.",
    stale: "The call changed just now. Try again.",
    notAllowed: "That action is not available now.",
    left: "You left the call.",
    // Hang up without a confirmation: the worker then sees the staff member leave (call-state.md T54, T57).
    leftUnconfirmed: "You left the call. The hang-up was not confirmed: the caller may still be connected, and the AI receptionist takes the caller back.",
    ended: "Call ended.",
  });
  const LIVE_STATES = Object.freeze(["connecting", "connected", "ai-speaking", "ai-listening", "on-hold", "reconnecting"]);
  // "Preparing" re-read (notifications.md §2): every 2 s for at most 30 s from the first preparing answer.
  const POLL_MS = 2000;
  const POLL_WINDOW_MS = 30000;
  // Join's waits for the grant and for the room token. A stalled answer must not keep Join busy forever, and an
  // answer after the limit must never connect. The room-token limit is above the worker's READ_TIMEOUT plus
  // ROUTE_DEADLINE (5 s and 10 s, agent/src/receptionist/handoff_endpoint.py), so a slow answer is rarely cut off;
  // if it is, a new Join replaces the unused admission. The grant limit is the client's bound on one join_view
  // request (acc_call_notify.js, 20 s). action covers a call action's capability and worker request together.
  // followUp bounds the release and the re-read after an answered refusal.
  const WAIT_MS = Object.freeze({ grant: 20000, roomToken: 20000, followUp: 5000, action: 20000 });
  // The warning before the call limit (max_call_in_ms of the metadata clock): shown when this much is left.
  const LIMIT_WARNING_MS = 120000;
  // The envelope code of a not-live escalation (desk-methods.md; server: handoff.py, class CallNotLive). Only this
  // code from request_grant takes the quiet path. The desk test reads the server's value, so the two cannot drift.
  const NOT_LIVE_CODE = "conflict";
  const CANCELLED = "cancelled"; // a Join wait ended by leave or destroy
  const TIMEOUT = "timeout"; // a Join or a call action reached its limit
  const UNCONFIRMED = "unconfirmed"; // the server could not be reached, or gave no clear answer

  const isObject = (value) => value !== null && typeof value === "object";
  const errText = (err) => String((err && err.message) || "failed").slice(0, 200);
  const isPath = (value) => typeof value === "string" && value.startsWith("/") && !value.startsWith("//");

  // An error that keeps the server's code (desk-methods.md error envelope), so the caller can act on it.
  function coded(text, code) {
    const err = new Error(text);
    err.code = code || "";
    return err;
  }
  // The code comes from the boundary envelope ({status, code}), or from a rejected Frappe request.
  function refusalCode(source) {
    if (!isObject(source)) return "";
    if (typeof source.code === "string") return source.code;
    if (isObject(source.message) && typeof source.message.code === "string") return source.message.code;
    const body = source.responseJSON;
    if (isObject(body) && isObject(body.message) && typeof body.message.code === "string") return body.message.code;
    return "";
  }

  function formatMs(ms) {
    const total = Math.max(0, Math.floor((Number(ms) || 0) / 1000));
    return `${String(Math.floor(total / 60)).padStart(2, "0")}:${String(total % 60).padStart(2, "0")}`;
  }

  // Server config from join_config: same-origin paths and a wss:// LiveKit URL, or null.
  function validConfig(data) {
    if (!isObject(data)) return null;
    if (!isPath(data.room_token_path) || !isPath(data.call_action_path)) return null;
    if (typeof data.livekit_url !== "string" || !data.livekit_url.startsWith("wss://")) return null;
    return { roomTokenPath: data.room_token_path, callActionPath: data.call_action_path, livekitUrl: data.livekit_url };
  }

  // ---- factory ----------------------------------------------------------------------------------
  // options:
  //   AccCall        the shared call core (required)
  //   document       DOM document (required)
  //   window         the window (defaults to root): pagehide and isSecureContext
  //   ticketId       HD Ticket name (required)
  //   frappeCall     (method, args, httpMethod) -> Promise<message>, message is the Frappe reply's "message"
  //                  (the boundary envelope {status, data}); the Desk passes frappe.call through
  //   csrfToken      () -> string, read at call time (the Desk's frappe.csrf_token)
  //   fetch          fetch for the worker calls (defaults to window.fetch)
  //   now            () -> ms, the clock for the hold timer (defaults to window.performance.now)
  //   setInterval, clearInterval  the "preparing" re-read timer (default: the window's)
  //   setTimeout, clearTimeout    the Join wait limits (WAIT_MS; default: the window's)
  //   LK             optional livekit namespace for the call core (defaults to window.LivekitClient)
  //   onVisibility   (visible: boolean) -> void, so the host section can show or hide
  function createDeskCallPanel(options) {
    const AC = options.AccCall;
    const doc = options.document;
    const win = options.window || root;
    const ticketId = String(options.ticketId || "");
    const doFetch = options.fetch || (win && win.fetch && win.fetch.bind(win));
    const now = options.now || (() => win.performance.now());
    const setIntervalFn = options.setInterval || ((fn, ms) => win.setInterval(fn, ms));
    const clearIntervalFn = options.clearInterval || ((id) => win.clearInterval(id));
    const setTimeoutFn = options.setTimeout || ((fn, ms) => win.setTimeout(fn, ms));
    const clearTimeoutFn = options.clearTimeout || ((id) => win.clearTimeout(id));
    if (!AC || !doc || !ticketId) throw new Error("the desk call panel needs the call core, a document and a ticket");

    let config = null; // validConfig(join_config), or null
    let view = null; // join_view data, or null when the server shows no call
    let grantId = null; // the one grant this tab holds; release is bound to it
    let pageHiding = false;
    let busy = false;
    let leaveText = null; // the end text of the Leave that is hanging up right now, or null
    let joining = false; // a Join is under way (busy also covers the call actions)
    let joinSeq = 0; // raised by every Join: a join_view answer asked for before it is out of date
    let readSeq = 0; // the number of the latest join_view read asked for
    let appliedRead = 0; // the number of the latest read whose answer was used: an older one is never used after it
    let shown = false; // the visibility last given to the host section; null: give it again at the next render
    let destroyed = false;
    let endText = null; // "You left the call." / "Call ended.", the assertive end message
    let metaCache = null; // { room, epoch, parsed, receivedAt } for the metadata document of the applied epoch
    let limitAt = null; // now() at which this Join's call reaches its limit, or null while no document named one
    let limitWarned = null; // the joinSeq whose call got the call limit warning, or null: one warning per Join
    let canPublish = false; // the server's publish grant for this staff member (the core's "permissions" event)
    let pollTimer = null; // the "preparing" re-read timer, or null
    let preparingSince = null; // now() of the first preparing answer in the current preparing spell
    let call = null;
    const secureError = AC.secureContextError({ isSecureContext: win.isSecureContext });

    // Registered BEFORE the call core's own pagehide listener, so the release knows the page is leaving.
    const onPageHide = () => {
      pageHiding = true;
    };
    win.addEventListener("pagehide", onPageHide);

    // ---- DOM ------------------------------------------------------------------------------------
    const refs = {};
    function el(tag, testid, text) {
      const node = doc.createElement(tag);
      if (testid) node.setAttribute("data-testid", testid);
      if (text !== undefined) node.textContent = text;
      return node;
    }
    function button(testid, text, onClick) {
      const node = el("button", testid, text);
      node.setAttribute("type", "button");
      node.addEventListener("click", onClick);
      return node;
    }
    function build() {
      const panel = el("div");
      panel.setAttribute("data-testid", TESTID.root);
      panel.setAttribute("class", "acc-desk-call-panel");
      panel.setAttribute("data-call-state", "none");
      panel.setAttribute("data-floor", "none");
      panel.setAttribute("data-hold", "none");
      panel.setAttribute("data-epoch", "0");
      panel.hidden = true;

      refs.ticket = el("p", TESTID.ticket, "");
      refs.unavailable = el("p", TESTID.unavailable, TEXT.noConfig);
      refs.unavailable.hidden = true;
      refs.secure = el("p", TESTID.secure, secureError || "");
      refs.secure.hidden = !secureError;
      refs.state = el("p", TESTID.state, STATE_TEXT.idle);
      refs.state.setAttribute("aria-live", "polite");
      refs.notice = el("p", TESTID.notice, "");
      refs.notice.setAttribute("role", "status");
      refs.timer = el("span", TESTID.timer, "00:00");
      refs.timer.setAttribute("aria-hidden", "false");
      refs.timer.setAttribute("aria-label", "Call time");
      refs.holdTimer = el("p", TESTID.holdTimer, "");
      refs.holdTimer.hidden = true;
      refs.limitWarning = el("p", TESTID.limitWarning, "");
      refs.limitWarning.setAttribute("role", "status");
      refs.level = el("div", TESTID.voice, "");
      refs.level.setAttribute("class", "acc-desk-call-level");
      refs.level.setAttribute("aria-hidden", "true");
      refs.participants = el("ul", TESTID.participants, "");
      refs.error = el("p", TESTID.error, "");
      refs.error.setAttribute("role", "alert");
      refs.error.hidden = true;
      refs.ended = el("p", TESTID.ended, "");
      refs.ended.setAttribute("aria-live", "assertive");
      refs.sink = el("div", TESTID.audioSink, "");
      refs.sink.hidden = true;

      refs.join = button(TESTID.join, TEXT.join, () => join());
      refs.leave = button(TESTID.leave, TEXT.leave, () => leave());
      refs.startAudio = button(TESTID.startAudio, TEXT.startAudio, () => unlockAudio());
      refs.startAudio.hidden = true;
      refs.mute = button(TESTID.mute, TEXT.mute, () => toggleMute());
      refs.hold = button(TESTID.hold, TEXT.hold, () => runAction(ACTIONS.HOLD));
      refs.resume = button(TESTID.resume, TEXT.resume, () => runAction(ACTIONS.RESUME));
      refs.returnToAi = button(TESTID.returnToAi, TEXT.returnToAi, () => returnToAi());
      refs.hangUp = button(TESTID.hangUp, TEXT.hangUp, () => openHangUpConfirm());
      const controls = el("div", null, "");
      for (const node of [refs.join, refs.leave, refs.startAudio, refs.mute, refs.hold, refs.resume, refs.returnToAi, refs.hangUp]) {
        controls.appendChild(node);
      }

      refs.hangUpConfirm = el("section", TESTID.hangUpConfirm, "");
      refs.hangUpConfirm.setAttribute("role", "alertdialog");
      refs.hangUpConfirm.setAttribute("aria-label", TEXT.hangUp);
      refs.hangUpConfirm.hidden = true;
      const question = el("p", null, TEXT.hangUpConfirm);
      refs.hangUpYes = button(TESTID.hangUpConfirmYes, TEXT.hangUpYes, () => confirmHangUp());
      refs.hangUpNo = button(TESTID.hangUpConfirmNo, TEXT.hangUpNo, () => closeHangUpConfirm());
      refs.hangUpConfirm.appendChild(question);
      refs.hangUpConfirm.appendChild(refs.hangUpYes);
      refs.hangUpConfirm.appendChild(refs.hangUpNo);

      for (const node of [
        refs.ticket,
        refs.unavailable,
        refs.secure,
        refs.state,
        refs.notice,
        refs.timer,
        refs.holdTimer,
        refs.limitWarning,
        refs.level,
        refs.participants,
        controls,
        refs.hangUpConfirm,
        refs.error,
        refs.ended,
        refs.sink,
      ]) {
        panel.appendChild(node);
      }
      return panel;
    }
    refs.element = build();

    // ---- server calls -----------------------------------------------------------------------------
    async function serverCall(method, args, httpMethod) {
      let message;
      try {
        message = await options.frappeCall(method, args || {}, httpMethod || "POST");
      } catch (err) {
        throw coded(TEXT.unreachable, refusalCode(err) || UNCONFIRMED);
      }
      if (!isObject(message) || message.status !== "ok") throw coded(TEXT.notAvailable, refusalCode(message));
      return message.data;
    }

    // Worker calls. Same-origin paths from join_config. Returns the status and the parsed body; only a
    // network failure throws. The caller decides what a refusal means.
    async function postWorker(path, body, credentials, failure) {
      let response;
      try {
        response = await doFetch(path, {
          method: "POST",
          credentials,
          cache: "no-store",
          referrerPolicy: "no-referrer",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
      } catch {
        throw coded(failure, UNCONFIRMED);
      }
      let reply = null;
      try {
        reply = await response.json();
      } catch {
        reply = null;
      }
      return { ok: response.ok === true, status: response.status, body: reply };
    }

    async function postRoomToken(handoffToken) {
      // Plain request, no cookies: the handoff grant is the credential for the room token.
      const r = await postWorker(config.roomTokenPath, { handoff_token: handoffToken, ticket_id: ticketId }, "omit", TEXT.relay);
      if (!r.ok || !isObject(r.body) || r.body.result !== "ok" || typeof r.body.room_token !== "string") {
        throw coded(TEXT.relay, "room_token_refused");
      }
      return r.body;
    }

    // The call action: success is HTTP 200 with an empty object. Any other body is a refusal with an error code.
    async function postCallAction(token) {
      const r = await postWorker(config.callActionPath, { capability: token }, "same-origin", TEXT.actionRelay);
      if (r.status === 200 && isObject(r.body) && Object.keys(r.body).length === 0) return;
      const code = isObject(r.body) && typeof r.body.error === "string" ? r.body.error : "";
      if (code === "stale_epoch") throw new Error(TEXT.stale);
      if (code === "action_not_allowed" || code === "hold_window_exhausted" || code === "call_ended") throw new Error(TEXT.notAllowed);
      throw coded(TEXT.actionRelay, UNCONFIRMED);
    }

    // ---- metadata (the epoch and the clock come from the document of the applied epoch only) -----
    function live() {
      return call !== null && LIVE_STATES.includes(call.state);
    }
    function currentMeta() {
      if (!call || !Number.isInteger(call.epoch)) return null;
      // Another room may use the same epoch number, so the document belongs to its room. After the end there is no
      // room, and the last document stays the last known state.
      if (metaCache && metaCache.epoch === call.epoch && (!call.room || metaCache.room === call.room)) return metaCache.parsed;
      let parsed = null;
      try {
        const doc = JSON.parse(call.room ? call.room.metadata : "");
        if (isObject(doc) && doc.v === 1 && doc.epoch === call.epoch) parsed = doc;
      } catch {
        parsed = null;
      }
      metaCache = { room: call.room, epoch: call.epoch, parsed, receivedAt: now() };
      noteCallLimit(parsed, metaCache.receivedAt);
      return parsed;
    }
    function holdText(meta, holdKind) {
      if (!meta || holdKind === null || !isObject(meta.clock) || !metaCache) return "";
      const clock = meta.clock;
      const base = Number(clock.hold_elapsed_ms);
      const limit = Number(clock.hold_limit_in_ms);
      if (!Number.isFinite(base) || !Number.isFinite(limit)) return "";
      const elapsed = base + Math.max(0, now() - metaCache.receivedAt);
      const left = Math.max(0, limit - elapsed);
      return `${TEXT.holdElapsed} ${formatMs(elapsed)} · ${TEXT.holdLeft} ${formatMs(left)}`;
    }
    // The end of the call by its earliest document: one read late (after a lost connection) would move it later by
    // its own age. A missing or null limit is unknown, not zero: it names no end and erases none.
    function noteCallLimit(meta, receivedAt) {
      const limit = meta && isObject(meta.clock) ? meta.clock.max_call_in_ms : null;
      if (typeof limit !== "number" || !Number.isFinite(limit)) return;
      limitAt = limitAt === null ? receivedAt + limit : Math.min(limitAt, receivedAt + limit);
    }
    function limitNear() {
      return limitAt !== null && limitAt - now() <= LIMIT_WARNING_MS;
    }
    function noticeText(meta, holdKind) {
      const key = meta && typeof meta.notice === "string" ? meta.notice : null;
      if (key && Object.prototype.hasOwnProperty.call(DESK_NOTICE, key)) return DESK_NOTICE[key];
      if (holdKind === "staff") return TEXT.callerOnHold;
      return "";
    }
    function callVisible() {
      return isObject(view) && isObject(view.call) && view.call.phase !== "none";
    }

    // ---- state rendering ------------------------------------------------------------------------
    function setError(text) {
      refs.error.textContent = text || "";
      refs.error.hidden = !text;
    }
    function renderParticipants(list) {
      refs.participants.replaceChildren();
      if (!list || list.length === 0) {
        refs.participants.appendChild(el("li", null, "nobody yet"));
        return;
      }
      for (const p of list) {
        const who = p.isAgent ? "AI receptionist" : String(p.name || "participant");
        const suffix = p.isLocal ? " (you)" : "";
        refs.participants.appendChild(el("li", null, who + suffix + (p.micOn ? "" : ", muted")));
      }
    }
    // Once per Join, from the admission on. It then stays until the staff member is out of the call. The text is
    // written only when it changes, because a screen reader reads a status region again after every write.
    function renderLimitWarning(isLive, meta, inAdmission) {
      if (inAdmission && limitWarned !== joinSeq && limitNear()) limitWarned = joinSeq;
      const show = isLive && limitWarned === joinSeq && (inAdmission || meta === null);
      const text = show ? TEXT.callEndsSoon : "";
      if (refs.limitWarning.textContent !== text) refs.limitWarning.textContent = text;
    }
    // Always reads the core's current snapshot and the metadata of the applied epoch.
    function render() {
      if (destroyed) return;
      const snap = call ? call.snapshot() : null;
      const coreState = snap ? snap.state : "idle";
      const isLive = live();
      const holdKind = call ? call.holdKind : null;
      const meta = currentMeta();
      const metaState = meta ? meta.state : null;
      const waiting = waitingCall() !== null;
      const preparing = callVisible() && view.call.phase === "preparing";
      const admitted = isLive && metaState === "transferred";
      const onStaffHold = isLive && metaState === "staff_hold";
      const inAdmission = admitted || onStaffHold;

      refs.element.setAttribute("data-call-state", metaState || "none");
      refs.element.setAttribute("data-floor", meta ? String(meta.floor) : "none");
      refs.element.setAttribute("data-hold", holdKind || "none");
      refs.element.setAttribute("data-epoch", call && Number.isInteger(call.epoch) ? String(call.epoch) : "0");
      refs.element.classList.toggle("is-speaking", coreState === "ai-speaking");
      refs.element.classList.toggle("is-hold", holdKind !== null);

      refs.state.textContent = STATE_TEXT[coreState] || STATE_TEXT.idle;
      refs.state.setAttribute("data-state", coreState);
      refs.notice.textContent = noticeText(meta, holdKind) || (preparing && !isLive ? TEXT.preparing : "");
      refs.ended.textContent = endText || "";
      refs.timer.textContent = snap ? snap.elapsed : "00:00";
      refs.holdTimer.textContent = holdText(meta, holdKind);
      refs.holdTimer.hidden = !(isLive && refs.holdTimer.textContent);
      renderLimitWarning(isLive, meta, inAdmission);

      // Join is shown while the escalation is preparing (disabled) or waiting (enabled).
      refs.join.hidden = isLive || !(waiting || preparing);
      refs.join.disabled = busy || !waiting || Boolean(secureError) || !config;
      // The way out until the admission: also when connected, because the worker may never complete it. From then
      // on Hang up takes over, so exactly one of the two is offered while the grant is held.
      refs.leave.hidden = grantId === null || inAdmission;
      refs.leave.disabled = false;
      refs.mute.hidden = !isLive;
      refs.mute.textContent = snap && snap.micOn ? TEXT.mute : TEXT.unmute;
      // The microphone is available only after the server's publish grant; on hold the server has already
      // revoked the staff microphone (floor-control.md).
      refs.mute.disabled = busy || holdKind !== null || !canPublish;
      refs.hold.hidden = !admitted;
      refs.hold.disabled = busy;
      refs.resume.hidden = !onStaffHold;
      refs.resume.disabled = busy;
      refs.returnToAi.hidden = !inAdmission;
      refs.returnToAi.disabled = busy;
      refs.hangUp.hidden = !inAdmission;
      refs.hangUp.disabled = busy;
      refs.hangUpYes.disabled = busy;
      if (!inAdmission) refs.hangUpConfirm.hidden = true;

      // Never hidden while a Join is under way or the call is live, whatever join_view answered: the controls
      // (Leave above all) must stay in reach. The host section follows every change, not only a re-read.
      const visible = callVisible() || isLive || joining;
      refs.element.hidden = !visible;
      if (visible !== shown) {
        shown = visible;
        if (typeof options.onVisibility === "function") options.onVisibility(visible);
      }
      refs.unavailable.hidden = !(callVisible() && !config);
    }

    // ---- view and config ------------------------------------------------------------------------
    // The escalation Join may request: the call_key and n of the last join_view answer, only while it is
    // waiting. Null otherwise (Join stays disabled).
    function waitingCall() {
      if (!callVisible() || view.call.phase !== "waiting") return null;
      const c = view.call;
      if (typeof c.call_key !== "string" || c.call_key === "" || !Number.isInteger(c.n)) return null;
      return { callKey: c.call_key, n: c.n };
    }

    // Re-reads join_view only. Called by refresh(), by the realtime ping and by the preparing poll.
    async function refreshView() {
      if (destroyed) return;
      const seq = joinSeq;
      readSeq += 1;
      const read = readSeq;
      let answer;
      try {
        answer = await serverCall(METHODS.JOIN_VIEW, { ticket_id: ticketId }, "GET");
      } catch {
        answer = null; // not visible, not staff, or no live call: one identical answer, the panel hides
      }
      // Not used: an answer asked for before a Join that has started since, or before the last answer used. A
      // slow answer is still used while the newer reads have no answer (the 2 s poll must not starve it).
      if (seq === joinSeq && read > appliedRead) {
        appliedRead = read;
        view = isObject(answer) ? answer : null;
        if (view) {
          refs.ticket.textContent = `${String(view.ticket_id || ticketId)} · ${String(view.subject || "")} · ${String(view.status || "")}`;
        }
        trackPreparing();
      }
      shown = null; // the Desk may have rebuilt its section: every re-read gives the visibility again
      render();
    }

    async function refresh() {
      if (destroyed) return;
      try {
        config = validConfig(await serverCall(METHODS.JOIN_CONFIG, {}, "GET"));
      } catch {
        config = null;
      }
      await refreshView();
    }

    // "Preparing" (the escalation is committed, the worker has not reached T10): re-read join_view every 2 s
    // for at most 30 s from the first preparing answer. The window is not restarted by a later answer.
    function stopPoll() {
      if (pollTimer !== null) clearIntervalFn(pollTimer);
      pollTimer = null;
    }
    function trackPreparing() {
      const preparing = callVisible() && view.call.phase === "preparing";
      if (!preparing) {
        preparingSince = null;
        stopPoll();
        return;
      }
      if (preparingSince === null) preparingSince = now();
      if (pollTimer === null && now() - preparingSince < POLL_WINDOW_MS) pollTimer = setIntervalFn(pollTick, POLL_MS);
    }
    function pollTick() {
      if (destroyed || preparingSince === null || now() - preparingSince >= POLL_WINDOW_MS) {
        stopPoll();
        return;
      }
      refreshView();
    }
    // The form's realtime ping (acc_call_state): always safe, it only re-reads join_view.
    function ping() {
      return refreshView();
    }

    // ---- release --------------------------------------------------------------------------------
    async function releaseGrant() {
      const id = grantId;
      grantId = null;
      if (!id) return; // this tab holds no grant: nothing to give back
      if (pageHiding) {
        // Keepalive survives the unload (the grant expires in five minutes anyway).
        try {
          doFetch(`/api/method/${METHODS.RELEASE}`, {
            method: "POST",
            keepalive: true,
            credentials: "same-origin",
            cache: "no-store",
            headers: {
              "Content-Type": "application/json",
              Accept: "application/json",
              "X-Frappe-CSRF-Token": options.csrfToken(),
            },
            body: JSON.stringify({ ticket_id: ticketId, grant_id: id }),
          }).catch(() => {});
        } catch {
          // the page is going away; the grant expires in five minutes anyway
        }
        return;
      }
      try {
        await serverCall(METHODS.RELEASE, { ticket_id: ticketId, grant_id: id }, "POST");
      } catch {
        // Nothing to release, or the grant already expired: the grant expires in five minutes anyway.
      }
    }
    // A grant that arrives after Join gave up is given back by its own id. grantId is not touched, so this
    // release never gives back a grant held by a second Join.
    function releaseLateGrant(late) {
      if (!isObject(late) || typeof late.grant_id !== "string") return;
      serverCall(METHODS.RELEASE, { ticket_id: ticketId, grant_id: late.grant_id }, "POST").catch(() => {});
    }

    // ---- Join's waits ---------------------------------------------------------------------------
    const joinWaits = new Set(); // cancel functions of the Join waits in progress
    // Waits for one answer for at most ms. Gives up with a TIMEOUT error (text: failure), or with CANCELLED when
    // leave or destroy ends the wait. An answer after that is ignored here; the caller decides what it means.
    function bounded(promise, ms, failure) {
      return new Promise((resolve, reject) => {
        let done = false;
        let timer = null;
        const end = (settle, value) => {
          if (done) return;
          done = true;
          joinWaits.delete(cancel);
          if (timer !== null) clearTimeoutFn(timer);
          settle(value);
        };
        const cancel = () => end(reject, coded("", CANCELLED));
        joinWaits.add(cancel);
        timer = setTimeoutFn(() => end(reject, coded(failure, TIMEOUT)), ms);
        promise.then(
          (value) => end(resolve, value),
          (err) => end(reject, err),
        );
      });
    }
    // The release and the re-read after a failed Join may get no answer either: they never keep Join busy for
    // longer than their own limit. Never rejects.
    function followUp(promise) {
      return bounded(promise, WAIT_MS.followUp, "").catch(() => {});
    }
    // Leave and destroy end every Join wait at once, so Join is not busy until a limit.
    function cancelWaits() {
      for (const cancel of [...joinWaits]) cancel();
    }

    // ---- the call core --------------------------------------------------------------------------
    try {
      call = AC.createCall({
        LK: options.LK || win.LivekitClient,
        fetch: doFetch,
        target: win,
        isSecureContext: win.isSecureContext,
        disconnectOnPageLeave: true,
        // Connect without publishing: the microphone waits for ParticipantPermissionsChanged (T40 grant).
        publishOnGrant: true,
        onLeave: () => {
          releaseGrant();
        },
        onAudioElement: (element) => {
          refs.sink.hidden = false;
          refs.sink.appendChild(element);
        },
        onAudioElementRemoved: (element) => {
          if (element && typeof element.remove === "function") element.remove();
        },
      });
    } catch (err) {
      setError(errText(err));
    }
    if (call) {
      call.on("state", () => render());
      call.on("hold", () => render());
      call.on("metadata", () => render());
      call.on("tick", () => render());
      call.on("permissions", (event) => {
        canPublish = Boolean(event && event.canPublish);
        render();
      });
      call.on("participants", (list) => renderParticipants(list));
      call.on("level", (event) => {
        if (event && event.key === "remote") refs.level.style.setProperty("--level", String(Math.min(1, Math.max(0, event.volume))));
      });
      call.on("audio", (event) => {
        refs.startAudio.hidden = Boolean(event && event.canPlayback);
      });
      call.on("ended", () => {
        endAction(); // an action still pending is about the call that has just ended
        releaseGrant();
        canPublish = false;
        endText = leaveText || TEXT.ended; // a Leave says what it knows, never that the call ended
        setError(null);
        render();
      });
    }

    // ---- actions --------------------------------------------------------------------------------
    async function join() {
      setError(null);
      if (secureError) {
        setError(secureError);
        return;
      }
      if (!config || !call) {
        setError(TEXT.noConfig);
        return;
      }
      // Join asks for the escalation the last join_view answered as waiting, with its call_key and n.
      const target = waitingCall();
      if (!target) return;
      endText = null;
      joinSeq += 1;
      // Nothing of the last call's document or end belongs to this one, also when the epochs are equal.
      metaCache = null;
      limitAt = null;
      joining = true;
      busy = true;
      render();
      let handoffToken = null;
      // Until the grant is held, a failure is the grant step's. Only its not-live conflict is the quiet refusal.
      let fromGrant = true;
      try {
        const grantArgs = { ticket_id: ticketId, call_key: target.callKey, n: target.n };
        const pendingGrant = serverCall(METHODS.REQUEST_GRANT, grantArgs, "POST");
        let grant;
        try {
          grant = await bounded(pendingGrant, WAIT_MS.grant, TEXT.unreachable);
        } catch (err) {
          // An answer after the limit (or after leave or destroy) is never used; its grant is released by id.
          pendingGrant.then(releaseLateGrant, () => {});
          throw err;
        }
        if (!isObject(grant) || typeof grant.grant_id !== "string" || typeof grant.handoff_token !== "string") {
          throw new Error(TEXT.notAvailable);
        }
        grantId = grant.grant_id;
        handoffToken = grant.handoff_token;
        fromGrant = false;
        // A token after the limit never connects: the core connects only what its getToken resolves, and this
        // wait has already rejected. If the staff member leaves during the call, the core returns without throwing.
        await call.join(async () => {
          const reply = await bounded(postRoomToken(handoffToken), WAIT_MS.roomToken, TEXT.relay);
          return { url: config.livekitUrl, token: reply.room_token };
        });
      } catch (err) {
        const code = err && err.code;
        if (code === CANCELLED) {
          // Leave or destroy ended the wait: the staff member has already left, so there is nothing to show.
        } else if (fromGrant && code === NOT_LIVE_CODE) {
          // Not live (preparing, or the escalation moved on): no error copy; Join stays disabled until join_view
          // says waiting again.
          await followUp(refreshView());
        } else {
          setError(`join failed: ${errText(err)}`);
          const releasing = followUp(releaseGrant());
          if (code === TIMEOUT) {
            // The server is not answering: the release and the re-read are sent, and Join does not wait for them.
            followUp(refreshView());
          } else {
            // Any other refusal: the grant is released, and join_view is re-read so the panel shows the server's
            // state. An answer asked for before this Join was not used, so nothing else would correct the view.
            await releasing;
            await followUp(refreshView());
          }
        }
      } finally {
        handoffToken = null;
        joining = false;
        busy = false;
        render();
      }
    }

    // Leave before admission completes, or after it: the core hangs up locally and the grant is released.
    // The disconnect may still be running when the staff member joins again: from then on nothing here is about
    // the panel's current call, so its grant and its text are not touched.
    async function leave(text = TEXT.left) {
      const seq = joinSeq;
      try {
        if (call) {
          // The core drops a pending room token first (its attempt is cancelled), then the Join waits return.
          leaveText = text;
          let hanging;
          try {
            hanging = call.hangUp(); // the core says "ended" before this returns
          } finally {
            leaveText = null;
          }
          cancelWaits();
          releaseGrant(); // takes this call's grant now, before a new Join can hold another one
          await hanging;
        }
      } catch {
        // the room is abandoned either way
      } finally {
        if (seq === joinSeq) {
          await releaseGrant();
        }
        if (seq === joinSeq) {
          endText = text;
          setError(null);
        }
        render();
      }
    }

    async function unlockAudio() {
      if (!call) return;
      try {
        await call.unlockAudio();
        refs.startAudio.hidden = true;
      } catch (err) {
        setError(errText(err));
      }
    }

    async function toggleMute() {
      if (!call || !live() || !canPublish) return;
      try {
        await call.toggleMute();
      } catch (err) {
        setError(errText(err));
      }
      render();
    }

    // One capability per request: issued for the action and the epoch the panel last applied, posted once,
    // then dropped. The server decides; the room metadata (not this click) changes the labels.
    // wanted() is false once the action's limit has passed or its call has ended: a capability that arrives after
    // that is dropped, so a late action can never take effect.
    async function requestCapability(action, wanted) {
      if (!Number.isInteger(call.epoch)) throw new Error(TEXT.notAvailable);
      const data = await serverCall(METHODS.ISSUE_CAPABILITY, { ticket_id: ticketId, action, epoch: call.epoch }, "POST");
      let token = isObject(data) ? data.capability : null;
      if (typeof token !== "string" || token === "") throw new Error(TEXT.notAvailable);
      try {
        if (wanted()) await postCallAction(token);
      } finally {
        token = null;
        data.capability = null;
      }
    }

    // One action at a time, with one limit for its two requests. The outcome: "accepted", "refused",
    // "unconfirmed" (no answer in time, or no clear one), or "ended" (its call ended meanwhile). Nothing that
    // arrives after the outcome is used.
    let endAction = () => {}; // ends the pending action, if there is one
    async function runAction(action) {
      if (busy) return "refused";
      setError(null);
      if (!config || !call) {
        setError(TEXT.notAvailable);
        return "refused";
      }
      busy = true;
      render();
      let open = true;
      const callEnded = new Promise((resolve, reject) => {
        endAction = () => reject(coded("", CANCELLED));
      });
      try {
        const work = requestCapability(action, () => open);
        await bounded(Promise.race([work, callEnded]), WAIT_MS.action, TEXT.actionTimeout);
        return "accepted";
      } catch (err) {
        const code = err && err.code;
        if (code === CANCELLED) return "ended";
        setError(errText(err));
        return code === TIMEOUT || code === UNCONFIRMED ? "unconfirmed" : "refused";
      } finally {
        open = false;
        endAction = () => {};
        busy = false;
        render();
      }
    }

    // Return to AI: the server must accept before the staff member leaves the room.
    async function returnToAi() {
      if (!live()) return;
      const seq = joinSeq;
      const outcome = await runAction(ACTIONS.RETURN_TO_AI);
      if (seq === joinSeq && (outcome === "accepted" || outcome === "ended")) await leave();
    }

    function openHangUpConfirm() {
      if (!live()) return;
      refs.hangUpConfirm.hidden = false;
    }

    function closeHangUpConfirm() {
      refs.hangUpConfirm.hidden = true;
    }

    // Hang up: the server is told first (best effort, bounded), then the staff side leaves the room, whatever the
    // outcome. The end text says that it was not confirmed, unless the server accepted it or the call has ended.
    async function confirmHangUp() {
      closeHangUpConfirm();
      if (!live()) return;
      const seq = joinSeq;
      const outcome = await runAction(ACTIONS.HANG_UP);
      const meta = currentMeta(); // the last known state, also after the connection is gone
      const done = outcome === "accepted" || (meta !== null && meta.state === "ended");
      if (seq === joinSeq) await leave(done ? TEXT.left : TEXT.leftUnconfirmed);
    }

    function destroy() {
      if (destroyed) return;
      destroyed = true;
      stopPoll();
      if (typeof win.removeEventListener === "function") win.removeEventListener("pagehide", onPageHide);
      if (call) call.destroy(); // the core drops a pending room token first
      cancelWaits();
      releaseGrant();
    }

    render();
    return {
      element: refs.element,
      refresh,
      ping,
      destroy,
      get inCall() {
        return live();
      },
      get grantHeld() {
        return grantId !== null;
      },
      TESTID,
    };
  }

  return Object.freeze({
    createDeskCallPanel,
    METHODS,
    ACTIONS,
    TESTID,
    STATE_TEXT,
    WAIT_MS,
  });
});
