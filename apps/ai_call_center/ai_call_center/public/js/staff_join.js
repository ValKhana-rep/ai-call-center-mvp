// ACC staff join page (P2, HANDOFF-01). Served with www/ai-call-center/join.html.
//
// 1. The staff member's own Frappe session asks the server for a single-use handoff grant
//    (ai_call_center.api.handoff.request_grant). The server decides; a refusal is one message.
// 2. The grant token goes once to the worker's room-token endpoint, which mints a LiveKit token for
//    exactly this staff identity, this call's room, microphone only, at most five minutes.
// 3. The page joins with the microphone and shows the participants, mute/unmute and leave. Leave
//    also releases the grant so another eligible staff member can claim the call.
//
// Nothing is stored in the browser. The handoff token is held only in a local variable and dropped
// after one use. All server or caller text is written with textContent, never as HTML.
"use strict";

(() => {
  const LK = window.LivekitClient;
  const METHOD = "/api/method/ai_call_center.api.handoff.";
  const ROOM_TOKEN_ROUTE = "/handoff/room-token";

  const $ = (id) => document.getElementById(id);
  const show = (id, value) => {
    $(id).textContent = value === undefined || value === null ? "" : String(value);
  };
  const setError = (text) => show("error", text || "none");
  const errText = (err) => String((err && err.message) || "failed").slice(0, 200);
  const isObject = (value) => value !== null && typeof value === "object";

  let state = null;
  let room = null;
  let heldGrantId = null; // the one grant this tab holds; release is bound to it

  function readState() {
    try {
      return JSON.parse($("join-state").textContent);
    } catch {
      return null;
    }
  }

  function renderTicket(view) {
    show("t-id", view.ticket_id);
    show("t-subject", view.subject);
    show("t-status", view.status);
    show("t-priority", view.priority);
    show("t-team", view.team);
    show("t-customer", view.customer || "not linked");
    $("t-link").href = view.helpdesk_url;
  }

  // Server call helper: Frappe wraps every whitelisted reply in "message"; the boundary envelope
  // carries status ok with data, or a refusal. One text for every refusal.
  async function callMethod(name, body) {
    let response;
    try {
      response = await fetch(METHOD + name, {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json",
          "X-Frappe-CSRF-Token": state.csrf_token,
        },
        body: JSON.stringify(body),
      });
    } catch {
      throw new Error("the server could not be reached");
    }
    let reply = null;
    try {
      reply = await response.json();
    } catch {
      reply = null;
    }
    const envelope = reply && isObject(reply.message) ? reply.message : null;
    if (!response.ok || !envelope || envelope.status !== "ok") {
      throw new Error("not available: the call may have been taken or may not be assigned to you");
    }
    return envelope.data;
  }

  async function requestRoomToken(base, handoffToken, ticketId) {
    const url = new URL(ROOM_TOKEN_ROUTE, new URL(base).origin).toString();
    let response;
    try {
      response = await fetch(url, {
        method: "POST",
        mode: "cors",
        credentials: "omit",
        cache: "no-store",
        referrerPolicy: "no-referrer",
        headers: { "Content-Type": "application/json" },
        // ticket_id routes the request to the call that holds this ticket (the endpoint validates it).
        body: JSON.stringify({ handoff_token: handoffToken, ticket_id: ticketId }),
      });
    } catch {
      throw new Error("the call's audio server refused or could not be reached");
    }
    let reply = null;
    try {
      reply = await response.json();
    } catch {
      reply = null;
    }
    if (!response.ok || !isObject(reply) || reply.result !== "ok" || typeof reply.room_token !== "string") {
      throw new Error("refused: request the call again");
    }
    return reply;
  }

  function label(participant) {
    if (participant.kind === LK.ParticipantKind.AGENT) return "AI receptionist";
    return String(participant.name || "participant");
  }

  function refreshParticipants() {
    const list = $("participants");
    list.replaceChildren();
    const everyone = room ? [room.localParticipant, ...room.remoteParticipants.values()] : [];
    if (everyone.length === 0) {
      const item = document.createElement("li");
      item.textContent = "nobody yet";
      list.append(item);
      return;
    }
    for (const participant of everyone) {
      const item = document.createElement("li");
      const suffix = participant === (room && room.localParticipant) ? " (you)" : "";
      item.textContent = label(participant) + suffix + (participant.isMicrophoneEnabled ? "" : ", muted");
      list.append(item);
    }
  }

  function setCallControls(connected) {
    $("join").disabled = connected;
    $("mute").disabled = !connected;
    $("leave").disabled = !connected;
    if (!connected) {
      $("mute").textContent = "Mute";
      show("mic-state", "off");
      show("conn-state", "disconnected");
    }
  }

  function wire(r) {
    const E = LK.RoomEvent;
    r.on(E.ConnectionStateChanged, (s) => show("conn-state", s));
    r.on(E.Disconnected, () => {
      if (room === r) {
        room = null;
        try {
          $("audio-sink").replaceChildren();
        } catch {
          // a missing sink must not stop the controls from resetting
        }
        setCallControls(false);
        refreshParticipants();
      }
    });
    r.on(E.ParticipantConnected, refreshParticipants);
    r.on(E.ParticipantDisconnected, refreshParticipants);
    r.on(E.TrackMuted, refreshParticipants);
    r.on(E.TrackUnmuted, refreshParticipants);
    r.on(E.TrackSubscribed, (track) => {
      if (track.kind === LK.Track.Kind.Audio) $("audio-sink").append(track.attach());
    });
    r.on(E.TrackUnsubscribed, (track) => {
      for (const element of track.detach()) element.remove();
    });
    r.on(E.AudioPlaybackStatusChanged, () => {
      $("start-audio").hidden = r.canPlaybackAudio;
    });
  }

  async function join() {
    setError(null);
    if (!window.isSecureContext) {
      setError("the microphone needs https:// or localhost");
      return;
    }
    $("join").disabled = true;
    show("grant-state", "requesting");
    let handoffToken = null;
    let grant;
    try {
      grant = await callMethod("request_grant", { ticket_id: state.ticket_id });
      heldGrantId = grant.grant_id;
      handoffToken = grant.handoff_token;
      delete grant.handoff_token;
    } catch (err) {
      show("grant-state", "refused");
      setError(errText(err));
      $("join").disabled = false;
      return;
    }
    let roomGrant;
    try {
      roomGrant = await requestRoomToken(state.config.endpoint, handoffToken, state.ticket_id);
    } catch (err) {
      show("grant-state", "refused");
      setError(errText(err));
      await release();
      $("join").disabled = false;
      return;
    } finally {
      handoffToken = null;
    }
    show("grant-state", "room token received");
    const r = new LK.Room();
    room = r;
    wire(r);
    try {
      await r.connect(state.config.livekit_url, roomGrant.room_token);
      await r.localParticipant.setMicrophoneEnabled(true);
      show("mic-state", "on (publishing)");
      setCallControls(true);
      $("start-audio").hidden = r.canPlaybackAudio;
      refreshParticipants();
    } catch (err) {
      setError(`join failed: ${errText(err)}`);
      try {
        await r.disconnect();
      } catch {
        // The room is abandoned anyway; the grant and the controls below must still be given back.
      } finally {
        if (room === r) room = null;
        await release();
        setCallControls(false);
      }
    }
  }

  async function release() {
    const grantId = heldGrantId;
    heldGrantId = null;
    if (!grantId) return; // this tab holds no grant (the request was refused): nothing to give back
    try {
      await callMethod("release", { ticket_id: state.ticket_id, grant_id: grantId });
    } catch {
      // Nothing to release, or the grant already expired: the grant expires in five minutes anyway.
    }
  }

  function boot() {
    state = readState();
    if (!state) {
      $("unavailable").hidden = false;
      return;
    }
    if (!window.isSecureContext) $("insecure").hidden = false;
    if (!state.view) {
      $("unavailable").hidden = false;
      return;
    }
    if (!state.config) {
      $("unconfigured").hidden = false;
      return;
    }
    renderTicket(state.view);
    $("ticket-panel").hidden = false;
    $("call-panel").hidden = false;
    if (!window.isSecureContext) $("join").disabled = true;
    if (!LK) {
      setError("the audio library did not load; reload the page");
      $("join").disabled = true;
    }
  }

  $("join").addEventListener("click", join);

  $("mute").addEventListener("click", async () => {
    if (!room) return;
    const enabled = room.localParticipant.isMicrophoneEnabled;
    try {
      await room.localParticipant.setMicrophoneEnabled(!enabled);
      $("mute").textContent = enabled ? "Unmute" : "Mute";
      show("mic-state", enabled ? "off (muted)" : "on (publishing)");
      refreshParticipants();
    } catch (err) {
      setError(errText(err));
    }
  });

  $("leave").addEventListener("click", async () => {
    const r = room;
    try {
      if (r) await r.disconnect();
    } finally {
      await release(); // the call is given back even if disconnect or the UI cleanup threw
    }
    show("grant-state", "left the call");
  });

  $("start-audio").addEventListener("click", async () => {
    if (!room) return;
    try {
      await room.startAudio();
      $("start-audio").hidden = room.canPlaybackAudio;
    } catch (err) {
      setError(errText(err));
    }
  });

  // Closing the tab frees the claim: sendBeacon cannot carry the CSRF header, a keepalive fetch can
  // (best effort; the five-minute grant lifetime stays the bound).
  window.addEventListener("pagehide", () => {
    const grantId = heldGrantId;
    heldGrantId = null;
    if (grantId && state) {
      try {
        fetch(METHOD + "release", {
          method: "POST",
          keepalive: true,
          credentials: "same-origin",
          cache: "no-store",
          headers: {
            "Content-Type": "application/json",
            Accept: "application/json",
            "X-Frappe-CSRF-Token": state.csrf_token,
          },
          body: JSON.stringify({ ticket_id: state.ticket_id, grant_id: grantId }),
        }).catch(() => {});
      } catch {
        // the page is going away; the grant expires in five minutes anyway
      }
    }
    if (room) room.disconnect();
  });

  boot();
})();
