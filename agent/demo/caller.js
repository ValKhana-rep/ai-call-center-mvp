// Caller page for the REC-02 receptionist demo (R6). Synthetic data only.
//
// Talks to the worker's runtime-only caller channel (agent/src/receptionist/caller_channel.py)
// over room RPC. Everything received from the room is untrusted text: it is only ever written
// with textContent. Nothing here logs to the console or stores anything in the browser: the
// participant token lives in memory for this tab only (the Room object keeps it to reconnect).
"use strict";

(() => {
  const LK = window.LivekitClient;

  // Must match caller_channel.py (RPC_STATE, RPC_DELIVER, RPC_CODE, RPC_CHOICE and the payload
  // fields); tests/test_caller_page.py drives the real channel with these exact requests.
  const RPC = Object.freeze({
    state: "receptionist.state",
    deliver: "receptionist.verification.deliver",
    submit: "receptionist.verification.submit",
    answer: "receptionist.confirmation.answer",
  });
  const REQUEST = Object.freeze({
    state: () => ({}),
    deliver: () => ({}),
    submit: (code) => ({ "code": code }),
    answer: (ref, approved) => ({ "ref": ref, "approved": approved }),
  });
  const POLL_MS = 1500;
  const LOG_MAX = 50;

  const $ = (id) => document.getElementById(id);
  const show = (id, value) => {
    $(id).textContent = value === undefined || value === null ? "" : String(value);
  };
  const errText = (err) => String((err && err.message) || "failed").slice(0, 200);
  const setError = (text) => show("error", text || "none");
  const isObject = (value) => value !== null && typeof value === "object";

  let room = null;
  let pollTimer = null;
  let polling = false;
  let pendingRef = null;

  // The receptionist is the one participant whose kind is AGENT (not a name guess).
  function agentParticipants() {
    if (!room) return [];
    return [...room.remoteParticipants.values()].filter(
      (p) => p.kind === LK.ParticipantKind.AGENT,
    );
  }

  function agentParticipant() {
    const agents = agentParticipants();
    return agents.length === 1 ? agents[0] : null;
  }

  function refreshAgent() {
    const agents = agentParticipants();
    if (agents.length === 0) {
      show("agent-state", room ? "not in the room yet (waiting for dispatch)" : "not in the room");
    } else if (agents.length > 1) {
      show("agent-state", "more than one agent participant: RPCs disabled");
    } else {
      const state = agents[0].attributes["lk.agent.state"] || "unknown";
      show("agent-state", `${agents[0].identity} (${state})`);
    }
  }

  async function call(method, request) {
    const agent = agentParticipant();
    if (!room || !agent) throw new Error("no single agent participant in the room");
    const raw = await room.localParticipant.performRpc({
      destinationIdentity: agent.identity,
      method,
      payload: JSON.stringify(request),
    });
    let reply = null;
    try {
      reply = JSON.parse(raw);
    } catch {
      reply = null;
    }
    if (!isObject(reply) || typeof reply.result !== "string") throw new Error("malformed reply");
    return reply;
  }

  // Only the result field is shown; a reply's other fields (e.g. a delivered code) never are.
  function logResult(method, result) {
    const item = document.createElement("li");
    item.textContent = `${new Date().toLocaleTimeString()}  ${method}  ${result}`;
    const list = $("rpc-log");
    list.prepend(item);
    while (list.children.length > LOG_MAX) list.lastElementChild.remove();
  }

  function clearCode() {
    show("delivered-code", "");
    $("code").value = "";
  }

  function render(reply) {
    const verification = isObject(reply.verification) ? reply.verification : null;
    $("verification").hidden = verification === null;
    show("ver-expires", verification ? verification.expires_at : "");
    if (verification === null) clearCode();

    const confirmation = isObject(reply.confirmation) ? reply.confirmation : null;
    pendingRef = confirmation && typeof confirmation.ref === "string" ? confirmation.ref : null;
    $("confirmation").hidden = pendingRef === null;
    show("conf-action", confirmation ? confirmation.action : "");
    show("conf-summary", confirmation ? confirmation.summary : "");
    show("conf-expires", confirmation ? confirmation.expires_at : "");
  }

  async function poll() {
    if (polling || !room || !agentParticipant()) return;
    polling = true;
    try {
      const reply = await call(RPC.state, REQUEST.state());
      show("state-result", `${reply.result} at ${new Date().toLocaleTimeString()}`);
      if (reply.result === "ok") render(reply);
    } catch (err) {
      show("state-result", `error: ${errText(err)}`);
    } finally {
      polling = false;
    }
  }

  // Runs one button action with the button disabled; errors go to the status line.
  function action(buttonId, work) {
    $(buttonId).addEventListener("click", async () => {
      const button = $(buttonId);
      button.disabled = true;
      try {
        await work();
      } catch (err) {
        setError(errText(err));
      } finally {
        button.disabled = false;
      }
    });
  }

  action("deliver", async () => {
    const reply = await call(RPC.deliver, REQUEST.deliver());
    logResult(RPC.deliver, reply.result);
    if (reply.result === "delivered" && typeof reply.code === "string") {
      show("delivered-code", reply.code);
    }
  });

  action("submit", async () => {
    const code = $("code").value.trim();
    if (!code) throw new Error("enter the code first");
    const reply = await call(RPC.submit, REQUEST.submit(code));
    logResult(RPC.submit, reply.result);
    if (reply.result === "verified") clearCode();
    else $("code").value = "";
    await poll();
  });

  async function answer(approved) {
    const ref = pendingRef;
    if (ref === null) throw new Error("no proposal is pending");
    const reply = await call(RPC.answer, REQUEST.answer(ref, approved));
    logResult(RPC.answer, reply.result);
    await poll();
  }
  action("confirm", () => answer(true));
  action("decline", () => answer(false));

  function resetCall() {
    if (pollTimer !== null) clearInterval(pollTimer);
    pollTimer = null;
    room = null;
    pendingRef = null;
    clearCode();
    $("verification").hidden = true;
    $("confirmation").hidden = true;
    $("start-audio").hidden = true;
    $("audio-sink").replaceChildren();
    $("connect").disabled = false;
    $("disconnect").disabled = true;
    show("mic-state", "off");
    show("state-result", "not polling");
    show("conn-state", "disconnected");
    refreshAgent();
  }

  function wire(r) {
    const E = LK.RoomEvent;
    r.on(E.ConnectionStateChanged, (state) => show("conn-state", state));
    r.on(E.Disconnected, () => {
      if (room === r) resetCall();
    });
    r.on(E.ParticipantConnected, refreshAgent);
    r.on(E.ParticipantDisconnected, refreshAgent);
    r.on(E.ParticipantAttributesChanged, refreshAgent);
    r.on(E.TrackSubscribed, (track, _publication, participant) => {
      // The AI agent before a takeover, the admitted staff member after it: any remote audio,
      // never this page's own microphone (the SDK subscribes to remote tracks only).
      if (track.kind === LK.Track.Kind.Audio && participant !== r.localParticipant) {
        $("audio-sink").append(track.attach());
      }
    });
    r.on(E.TrackUnsubscribed, (track) => {
      for (const element of track.detach()) element.remove();
    });
    r.on(E.AudioPlaybackStatusChanged, () => {
      $("start-audio").hidden = r.canPlaybackAudio;
    });
  }

  $("connect").addEventListener("click", async () => {
    const url = $("url").value.trim();
    const token = $("token").value.trim();
    $("token").value = "";
    if (!url.startsWith("wss://")) {
      setError("the server URL must start with wss://");
      return;
    }
    if (!token) {
      setError("paste a participant token first");
      return;
    }
    setError(null);
    $("connect").disabled = true;
    const r = new LK.Room();
    room = r;
    wire(r);
    try {
      await r.connect(url, token);
      await r.localParticipant.setMicrophoneEnabled(true);
      show("mic-state", "on (publishing)");
      $("disconnect").disabled = false;
      $("start-audio").hidden = r.canPlaybackAudio;
      refreshAgent();
      pollTimer = setInterval(poll, POLL_MS);
    } catch (err) {
      setError(`connect failed: ${errText(err)}`);
      await r.disconnect();
      if (room === r) resetCall();
    }
  });

  $("disconnect").addEventListener("click", async () => {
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
