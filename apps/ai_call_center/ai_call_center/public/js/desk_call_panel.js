// Desk ticket call panel (S2-2, W6). Builds the in-form call panel for an HD Ticket that has a live
// warm-transfer call. It renders NO page of its own: hd_ticket_join.js (doctype_js) mounts the element.
//
// Native reuse: the Room, microphone, timer, level meters, hold state and teardown come from the shared
// call core (window.AccCall, S2-1). The join flow, the CSRF-protected server calls, the grant release and
// the pagehide keepalive are adapted from public/js/staff_join.js (reuse map, S2-1 and S2-2 rows).
//
// Rules this file keeps:
// - Hold state is read ONLY from the call core (room metadata). The panel never sets hold locally; the
//   Hold/Resume button waits for the server (capability request, then worker), then the metadata decides.
// - Hang up (confirmed by the caller) and Return to AI are separate actions. Return to AI keeps the call
//   alive until the server accepts it, then leaves the room.
// - Every server reply is read as data and rendered with textContent only. Nothing is stored: the grant
//   id is held in memory for this tab, and the handoff and hold capability tokens live in local variables
//   that are cleared after one use.
// - The grant is released on leave, on call end and on pagehide (keepalive fetch, CSRF header).
// - Microphone use needs a secure context; the guard message is the call core's own text.
//
// Server contract assumptions (see the commit message): the methods live under
// ai_call_center.api.handoff.* and are mocked in tests until S1-6 / S1-9 land. Hold, Resume, Return to AI and
// Hang up each ask the server for a one-use capability (action names from call-state.vectors.json, cap.*),
// then post it to the worker at HOLD_ROUTE.
"use strict";

(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && module.exports) module.exports = api;
  root.AccDeskCallPanel = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function (root) {
  // ---- constants (one block; contract names live here) ----------------------------------------
  const METHOD_PREFIX = "ai_call_center.api.handoff.";
  const METHODS = Object.freeze({
    JOIN_VIEW: "join_view",
    JOIN_CONFIG: "join_config",
    REQUEST_GRANT: "request_grant",
    RELEASE: "release",
    HOLD_CAPABILITY: "hold_capability",
  });
  const ACTIONS = Object.freeze({
    HOLD: "hold",
    RESUME: "resume",
    RETURN_TO_AI: "return_to_ai",
    HANG_UP: "hang_up",
  });
  const HOLD_ROUTE = "/handoff/hold";
  const ROOM_TOKEN_ROUTE = "/handoff/room-token";
  const TESTID = Object.freeze({
    root: "desk-call-panel",
    ticket: "desk-call-ticket",
    unavailable: "desk-call-unavailable",
    secure: "desk-call-secure",
    state: "desk-call-state",
    timer: "desk-call-timer",
    level: "desk-call-agent-level",
    participants: "desk-call-participants",
    error: "desk-call-error",
    join: "desk-call-join",
    startAudio: "desk-call-start-audio",
    mute: "desk-call-mute",
    hold: "desk-call-hold",
    returnToAi: "desk-call-return-to-ai",
    hangUp: "desk-call-hangup",
    audioSink: "desk-call-audio-sink",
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
  const TEXT = Object.freeze({
    join: "Join call",
    mute: "Mute",
    unmute: "Unmute",
    hold: "Hold",
    resume: "Resume",
    returnToAi: "Return to AI",
    hangUp: "Hang up",
    startAudio: "Enable audio",
    hangUpConfirm: "End the call for everyone? The caller's call ends and the AI receptionist does not take it back.",
    noConfig: "The call's audio service is not configured. Ask an administrator.",
    unreachable: "The server could not be reached.",
    notAvailable: "Not available: the call may have been taken or may not be assigned to you.",
    relay: "The audio server refused or could not be reached. Request the call again.",
    left: "You left the call.",
  });

  const isObject = (value) => value !== null && typeof value === "object";
  const errText = (err) => String((err && err.message) || "failed").slice(0, 200);

  // ---- factory ----------------------------------------------------------------------------------
  // options:
  //   AccCall        the shared call core (required)
  //   document       DOM document (required)
  //   window         the window (defaults to root): pagehide and isSecureContext
  //   ticketId       HD Ticket name (required)
  //   frappeCall     (method, args) -> Promise<message> where message is the Frappe reply's "message"
  //                  (the boundary envelope {status, data}); the Desk passes frappe.call through
  //   csrfToken      () -> string, read at call time (the Desk's frappe.csrf_token)
  //   fetch          fetch for the worker calls (defaults to window.fetch)
  //   confirm        (text) -> Promise<boolean>, the Hang up confirmation (Desk passes frappe.confirm)
  //   LK             optional livekit namespace for the call core (defaults to window.LivekitClient)
  //   onVisibility   (visible: boolean) -> void, so the host section can show or hide
  function createDeskCallPanel(options) {
    const AC = options.AccCall;
    const doc = options.document;
    const win = options.window || root;
    const ticketId = String(options.ticketId || "");
    const doFetch = options.fetch || (win && win.fetch && win.fetch.bind(win));
    if (!AC || !doc || !ticketId) throw new Error("the desk call panel needs the call core, a document and a ticket");

    let config = null; // { endpoint, livekit_url } from join_config, or null
    let view = null; // read-only ticket context from join_view, or null when the server shows no call
    let grantId = null; // the one grant this tab holds; release is bound to it
    let pageHiding = false;
    let inCall = false;
    let busy = false;
    let destroyed = false;
    let notice = null; // a one-line status that outlives re-renders (for example "You left the call.")
    const secureError = AC.secureContextError({ isSecureContext: win.isSecureContext });

    // Registered BEFORE the call core's own pagehide listener, so the release below knows the page is leaving.
    win.addEventListener("pagehide", () => {
      pageHiding = true;
    });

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
      const root_ = el("div");
      root_.setAttribute("data-testid", TESTID.root);
      root_.setAttribute("class", "acc-desk-call-panel");
      root_.hidden = true;
      refs.ticket = el("p", TESTID.ticket, "");
      refs.unavailable = el("p", TESTID.unavailable, TEXT.noConfig);
      refs.unavailable.hidden = true;
      refs.secure = el("p", TESTID.secure, secureError || "");
      refs.secure.hidden = !secureError;
      refs.state = el("p", TESTID.state, STATE_TEXT.idle);
      refs.state.setAttribute("aria-live", "polite");
      refs.timer = el("span", TESTID.timer, "00:00");
      refs.level = el("div", TESTID.level, "");
      refs.level.setAttribute("class", "acc-desk-call-level");
      refs.participants = el("ul", TESTID.participants, "");
      refs.error = el("p", TESTID.error, "");
      refs.error.setAttribute("role", "alert");
      refs.error.hidden = true;
      refs.sink = el("div", TESTID.audioSink, "");
      refs.sink.hidden = true;
      refs.join = button(TESTID.join, TEXT.join, () => join());
      refs.startAudio = button(TESTID.startAudio, TEXT.startAudio, () => unlockAudio());
      refs.startAudio.hidden = true;
      refs.mute = button(TESTID.mute, TEXT.mute, () => toggleMute());
      refs.hold = button(TESTID.hold, TEXT.hold, () => toggleHold());
      refs.returnToAi = button(TESTID.returnToAi, TEXT.returnToAi, () => returnToAi());
      refs.hangUp = button(TESTID.hangUp, TEXT.hangUp, () => hangUp());
      const controls = el("div", null, "");
      for (const node of [refs.join, refs.startAudio, refs.mute, refs.hold, refs.returnToAi, refs.hangUp]) {
        controls.appendChild(node);
      }
      for (const node of [refs.ticket, refs.unavailable, refs.secure, refs.state, refs.timer, refs.level, refs.participants, controls, refs.error, refs.sink]) {
        root_.appendChild(node);
      }
      return root_;
    }
    refs.element = build();

    // ---- server calls -----------------------------------------------------------------------------
    async function serverCall(name, args) {
      let message;
      try {
        message = await options.frappeCall(METHOD_PREFIX + name, args || {});
      } catch {
        throw new Error(TEXT.unreachable);
      }
      if (!isObject(message) || message.status !== "ok") throw new Error(TEXT.notAvailable);
      return message.data;
    }

    // Worker calls. Plain fetch, no cookies: the capability and the room token are the credentials.
    async function postToWorker(base, route, body, failure) {
      let response;
      try {
        response = await doFetch(new URL(route, new URL(base).origin).toString(), {
          method: "POST",
          mode: "cors",
          credentials: "omit",
          cache: "no-store",
          referrerPolicy: "no-referrer",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
      } catch {
        throw new Error(failure);
      }
      let reply = null;
      try {
        reply = await response.json();
      } catch {
        reply = null;
      }
      if (!response.ok || !isObject(reply) || reply.result !== "ok") throw new Error(failure);
      return reply;
    }

    // ---- state rendering ------------------------------------------------------------------------
    function setError(text) {
      refs.error.textContent = text || "";
      refs.error.hidden = !text;
    }
    function renderParticipants(list) {
      refs.participants.replaceChildren();
      if (!list || list.length === 0) {
        const item = el("li", null, "nobody yet");
        refs.participants.appendChild(item);
        return;
      }
      for (const p of list) {
        const who = p.isAgent ? "AI receptionist" : String(p.name || "participant");
        const suffix = p.isLocal ? " (you)" : "";
        const item = el("li", null, who + suffix + (p.micOn ? "" : ", muted"));
        refs.participants.appendChild(item);
      }
    }
    // Always reads the core's current snapshot, so labels follow the real state (mute and hold included).
    function render() {
      if (destroyed) return;
      const current = call ? call.snapshot() : { state: "idle", hold: false, micOn: false, elapsed: "00:00" };
      const live = current.state !== "idle" && current.state !== "ended";
      inCall = live;
      refs.state.textContent = notice || STATE_TEXT[current.state] || STATE_TEXT.idle;
      refs.state.setAttribute("data-state", current.state);
      refs.timer.textContent = current.elapsed || "00:00";
      refs.mute.textContent = current.micOn ? TEXT.mute : TEXT.unmute;
      refs.hold.textContent = current.hold ? TEXT.resume : TEXT.hold;
      refs.join.disabled = live || busy || Boolean(secureError) || !config || !view;
      // On hold the server has already revoked the staff microphone (floor-control.md), so mute is disabled.
      refs.mute.disabled = !live || busy || current.hold === true;
      refs.hold.disabled = !live || busy;
      refs.returnToAi.disabled = !live || busy;
      refs.hangUp.disabled = !live || busy;
      refs.element.classList.toggle("is-speaking", current.state === "ai-speaking");
      refs.element.classList.toggle("is-hold", current.state === "on-hold" || current.hold === true);
      refs.element.hidden = !(view || live);
      refs.unavailable.hidden = !(view && !config);
    }

    // ---- view and config ------------------------------------------------------------------------
    async function refresh() {
      if (destroyed) return;
      try {
        config = await serverCall(METHODS.JOIN_CONFIG, {});
      } catch {
        config = null;
      }
      try {
        view = await serverCall(METHODS.JOIN_VIEW, { ticket_id: ticketId });
      } catch {
        view = null; // not visible, not staff, or no live call: one identical answer, the panel hides
      }
      if (isObject(view)) {
        refs.ticket.textContent = `${String(view.ticket_id || ticketId)} · ${String(view.subject || "")} · ${String(view.status || "")}`;
      }
      if (typeof options.onVisibility === "function") options.onVisibility(Boolean(view || inCall));
      render();
    }

    // ---- release --------------------------------------------------------------------------------
    async function releaseGrant() {
      const id = grantId;
      grantId = null;
      if (!id) return; // this tab holds no grant: nothing to give back
      if (pageHiding) {
        // Keepalive survives the unload (the grant expires in five minutes anyway).
        try {
          doFetch(`/api/method/${METHOD_PREFIX}${METHODS.RELEASE}`, {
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
        await serverCall(METHODS.RELEASE, { ticket_id: ticketId, grant_id: id });
      } catch {
        // Nothing to release, or the grant already expired: the grant expires in five minutes anyway.
      }
    }

    // ---- the call core --------------------------------------------------------------------------
    let call = null;
    try {
      call = AC.createCall({
        LK: options.LK || win.LivekitClient,
        fetch: doFetch,
        target: win,
        isSecureContext: win.isSecureContext,
        disconnectOnPageLeave: true,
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
      call.on("tick", (text) => {
        refs.timer.textContent = text;
      });
      call.on("participants", (list) => renderParticipants(list));
      call.on("level", (event) => {
        if (event && event.key === "remote") refs.level.style.setProperty("--level", String(Math.min(1, Math.max(0, event.volume))));
      });
      call.on("audio", (event) => {
        refs.startAudio.hidden = Boolean(event && event.canPlayback);
      });
      call.on("ended", () => {
        releaseGrant();
        setError(null);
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
      notice = null;
      busy = true;
      render();
      let handoffToken = null;
      try {
        const grant = await serverCall(METHODS.REQUEST_GRANT, { ticket_id: ticketId });
        grantId = grant.grant_id;
        handoffToken = grant.handoff_token;
        await call.join(async () => {
          const reply = await postToWorker(config.endpoint, ROOM_TOKEN_ROUTE, { handoff_token: handoffToken, ticket_id: ticketId }, TEXT.relay);
          return { url: config.livekit_url, token: reply.room_token };
        });
        inCall = true;
      } catch (err) {
        setError(`join failed: ${errText(err)}`);
        await releaseGrant();
      } finally {
        handoffToken = null;
        busy = false;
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
      if (!call || !inCall) return;
      try {
        await call.toggleMute();
      } catch (err) {
        setError(errText(err));
      }
      render();
    }

    // One capability per request: asked for by action, posted once, then dropped. Resolves on success.
    async function requestCapability(action) {
      const capability = await serverCall(METHODS.HOLD_CAPABILITY, { ticket_id: ticketId, grant_id: grantId, action });
      const token = isObject(capability) ? capability.capability : null;
      if (typeof token !== "string" || token === "") throw new Error(TEXT.notAvailable);
      try {
        await postToWorker(config.endpoint, HOLD_ROUTE, { capability: token, action }, TEXT.relay);
      } finally {
        capability.capability = null;
      }
    }

    async function runAction(action) {
      setError(null);
      notice = null;
      if (!config || !grantId) {
        setError(TEXT.notAvailable);
        return false;
      }
      busy = true;
      render();
      try {
        await requestCapability(action);
        return true;
      } catch (err) {
        setError(errText(err));
        return false;
      } finally {
        busy = false;
        render();
      }
    }

    // Hold and Resume: the button text follows the room metadata, never this click.
    async function toggleHold() {
      if (!call || !inCall) return;
      const action = call.hold ? ACTIONS.RESUME : ACTIONS.HOLD;
      await runAction(action);
    }

    // Return to AI: the server must accept before the staff member leaves the room.
    async function returnToAi() {
      if (!call || !inCall) return;
      const accepted = await runAction(ACTIONS.RETURN_TO_AI);
      if (accepted) await leave();
    }

    async function hangUp() {
      if (!call || !inCall) return;
      let confirmed = false;
      try {
        confirmed = typeof options.confirm === "function" ? await options.confirm(TEXT.hangUpConfirm) : false;
      } catch {
        confirmed = false;
      }
      if (!confirmed) return;
      // The server is told first, best effort: a refusal must not keep the staff member in the call.
      if (grantId) {
        try {
          await runAction(ACTIONS.HANG_UP);
        } catch {
          // ignored on purpose: the disconnect below still ends the staff side
        }
      }
      await leave();
    }

    async function leave() {
      try {
        await call.hangUp();
      } catch {
        // the room is abandoned either way
      } finally {
        await releaseGrant();
        inCall = false;
        setError(null);
        notice = TEXT.left;
        render();
      }
    }

    function destroy() {
      if (destroyed) return;
      destroyed = true;
      if (call) call.destroy();
      releaseGrant();
    }

    render();
    return {
      element: refs.element,
      refresh,
      destroy,
      get inCall() {
        return inCall;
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
    HOLD_ROUTE,
    TESTID,
    STATE_TEXT,
  });
});
