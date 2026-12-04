// Staff join page for the HANDOFF-01 demo. Synthetic data only.
//
// Presents the staff member's single-use handoff token to the worker's opt-in endpoint
// (agent/src/receptionist/handoff_endpoint.py), receives a room token for exactly that staff
// identity and joins the call with the microphone. Everything received is untrusted text: it is
// only ever written with textContent. Nothing here logs to the console or stores anything in the
// browser: the handoff token is cleared from its field at once and the room token lives only in
// this tab's memory (the Room object keeps it to reconnect).
"use strict";

(() => {
  const LK = window.LivekitClient;

  // Must match handoff_endpoint.py (ROUTE, the request field and the reply fields);
  // tests/test_staff_page.py drives the real endpoint logic with this exact request.
  const ENDPOINT = Object.freeze({
    route: "/handoff/room-token",
  });
  const REQUEST = Object.freeze({
    roomToken: (token) => ({ "handoff_token": token }),
  });

  const $ = (id) => document.getElementById(id);
  const show = (id, value) => {
    $(id).textContent = value === undefined || value === null ? "" : String(value);
  };
  const errText = (err) => String((err && err.message) || "failed").slice(0, 200);
  const setError = (text) => show("error", text || "none");
  const isObject = (value) => value !== null && typeof value === "object";

  let room = null;

  function endpointUrl(base) {
    const parsed = new URL(base);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      throw new Error("the worker endpoint must be an http(s) address");
    }
    return new URL(ENDPOINT.route, parsed.origin).toString();
  }

  // One refusal text for everything: the endpoint itself says nothing more.
  async function requestRoomToken(base, handoffToken) {
    let response;
    try {
      response = await fetch(endpointUrl(base), {
        method: "POST",
        mode: "cors",
        credentials: "omit",
        cache: "no-store",
        referrerPolicy: "no-referrer",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(REQUEST.roomToken(handoffToken)),
      });
    } catch {
      throw new Error("the worker endpoint refused or could not be reached");
    }
    let reply = null;
    try {
      reply = await response.json();
    } catch {
      reply = null;
    }
    if (!response.ok || !isObject(reply) || reply.result !== "ok" || typeof reply.room_token !== "string") {
      throw new Error("refused: ask for a new handoff token and try again");
    }
    return reply;
  }

  function refreshOthers() {
    if (!room) {
      show("others", 0);
      show("agent-state", "no");
      return;
    }
    const others = [...room.remoteParticipants.values()];
    show("others", others.length);
    show(
      "agent-state",
      others.some((p) => p.kind === LK.ParticipantKind.AGENT) ? "yes" : "no",
    );
  }

  function resetCall() {
    room = null;
    $("audio-sink").replaceChildren();
    $("join-call").disabled = false;
    $("leave").disabled = true;
    $("start-audio").hidden = true;
    show("mic-state", "off");
    show("conn-state", "disconnected");
    show("identity", "nobody");
    refreshOthers();
  }

  function wire(r) {
    const E = LK.RoomEvent;
    r.on(E.ConnectionStateChanged, (state) => show("conn-state", state));
    r.on(E.Disconnected, () => {
      if (room === r) resetCall();
    });
    r.on(E.ParticipantConnected, refreshOthers);
    r.on(E.ParticipantDisconnected, refreshOthers);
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

  $("join-call").addEventListener("click", async () => {
    const url = $("url").value.trim();
    const base = $("endpoint").value.trim();
    const handoffToken = $("token").value.trim();
    $("token").value = "";
    if (!url.startsWith("wss://")) {
      setError("the LiveKit server URL must start with wss://");
      return;
    }
    if (!base || !handoffToken) {
      setError("enter the worker endpoint and paste the handoff token");
      return;
    }
    setError(null);
    $("join-call").disabled = true;
    show("grant-state", "requesting a room token");
    let grant;
    try {
      grant = await requestRoomToken(base, handoffToken);
    } catch (err) {
      show("grant-state", "refused");
      setError(errText(err));
      $("join-call").disabled = false;
      return;
    }
    show("grant-state", "room token received");
    const r = new LK.Room();
    room = r;
    wire(r);
    try {
      await r.connect(url, grant.room_token);
      await r.localParticipant.setMicrophoneEnabled(true);
      show("identity", typeof grant.name === "string" ? grant.name : "you");
      show("mic-state", "on (publishing)");
      $("leave").disabled = false;
      $("start-audio").hidden = r.canPlaybackAudio;
      refreshOthers();
    } catch (err) {
      setError(`join failed: ${errText(err)}`);
      await r.disconnect();
      if (room === r) resetCall();
    }
  });

  $("leave").addEventListener("click", async () => {
    if (room) await room.disconnect();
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

  window.addEventListener("pagehide", () => {
    if (room) room.disconnect();
  });
})();
