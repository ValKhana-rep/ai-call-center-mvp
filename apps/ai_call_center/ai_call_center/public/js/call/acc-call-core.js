// ACC shared call core (S2-1, W4). Renders NO DOM: pages and skins subscribe to events and draw.
//
// Used by the staff join page (public/js/staff_join.js), the Desk ticket panel (later) and the
// Wren website call panel (a hashed vendored copy, later). The same file is the IIFE used by
// classic script tags (window.AccCall) and, through acc-call-core.mjs, the ESM build.
//
// What it owns:
// - Frappe whitelisted calls with the CSRF header (frappeCall) and the worker room-token request
//   (requestRoomToken). Grants and handoff tokens stay with the caller; this file never stores them.
// - One livekit-client Room per join: startAudio() is called synchronously inside join(), before the
//   token is awaited; prepare(url) warms the connection after a chip click.
// - Microphone mute, hang up, a drift-free mm:ss timer (performance.now based), ~30 fps level meters
//   (createAudioAnalyser, fftSize 32, -90/-10 dB) and clean teardown of every analyser and timer.
// - A state mapping (idle, connecting, connected, ai-speaking, ai-listening, on-hold, reconnecting,
//   ended). The AI state comes from the agent participant attribute lk.agent.state. The hold state
//   comes ONLY from room metadata (parsed JSON with an epoch; stale epochs are ignored). Participant
//   attributes never change hold. The metadata follows contract acc-receptionist/1 (room-metadata.schema.json).
// - Agent RPC with the single-agent guard (callAgent).
//
// Test seams: LK (the livekit namespace), fetch, now, setInterval and clearInterval can be injected.
"use strict";

(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && module.exports) module.exports = api;
  root.AccCall = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function (root) {
  const DEFAULT_FRAPPE_PREFIX = "/api/method/ai_call_center.api.handoff.";
  const DEFAULT_ROOM_TOKEN_ROUTE = "/handoff/room-token";
  const LEVEL_FPS = 30;
  const TICK_MS = 250;
  const LEVEL_ANALYSER = Object.freeze({ fftSize: 32, smoothingTimeConstant: 0, minDecibels: -90, maxDecibels: -10 });

  const STATES = Object.freeze({
    IDLE: "idle",
    CONNECTING: "connecting",
    CONNECTED: "connected",
    AI_SPEAKING: "ai-speaking",
    AI_LISTENING: "ai-listening",
    ON_HOLD: "on-hold",
    RECONNECTING: "reconnecting",
    ENDED: "ended",
  });

  const isObject = (value) => value !== null && typeof value === "object";

  // ---- pure helpers (unit-tested) ------------------------------------------------------------

  // mm:ss from milliseconds; floors to whole seconds; minutes may exceed 59.
  function formatElapsed(ms) {
    const total = Math.max(0, Math.floor((Number(ms) || 0) / 1000));
    const minutes = Math.floor(total / 60);
    const seconds = total % 60;
    return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
  }

  // Maps the inputs to one UI state. Priority: ended > reconnecting > on-hold > AI/connected.
  function mapState(input) {
    if (input.ended) return STATES.ENDED;
    if (input.reconnecting) return STATES.RECONNECTING;
    if (input.onHold) return STATES.ON_HOLD;
    if (input.connected) {
      if (input.agentState === "speaking") return STATES.AI_SPEAKING;
      if (input.agentState === "listening" || input.agentState === "thinking") return STATES.AI_LISTENING;
      return STATES.CONNECTED;
    }
    if (input.connecting) return STATES.CONNECTING;
    return STATES.IDLE;
  }

  // Room metadata is the only source of hold. Contract acc-receptionist/1 (room-metadata.schema.json):
  // v is 1, epoch is an integer 1..1000000, hold is null | "initial" | "staff". Any other hold value
  // (a missing field, true, or a string not in the enum) means no hold. A document with a bad v or
  // epoch is ignored whole.
  const METADATA_EPOCH_MAX = 1000000;
  function parseRoomMetadata(raw) {
    if (typeof raw !== "string" || raw === "") return null;
    let parsed;
    try {
      parsed = JSON.parse(raw);
    } catch {
      return null;
    }
    if (!isObject(parsed) || Array.isArray(parsed)) return null;
    if (parsed.v !== 1) return null;
    if (!Number.isSafeInteger(parsed.epoch) || parsed.epoch < 1 || parsed.epoch > METADATA_EPOCH_MAX) return null;
    const hold = parsed.hold === "initial" || parsed.hold === "staff" ? parsed.hold : null;
    return { epoch: parsed.epoch, hold };
  }

  // Frappe wraps whitelisted replies in "message"; the boundary envelope is status ok with data.
  async function frappeCall({ fetch: doFetch, csrfToken, prefix = DEFAULT_FRAPPE_PREFIX, name, body }) {
    let response;
    try {
      response = await doFetch(prefix + name, {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json",
          "X-Frappe-CSRF-Token": csrfToken,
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

  // The worker mints a LiveKit token for one staff identity from a single-use handoff grant.
  async function requestRoomToken({ fetch: doFetch, base, route = DEFAULT_ROOM_TOKEN_ROUTE, handoffToken, ticketId }) {
    const url = new URL(route, new URL(base).origin).toString();
    let response;
    try {
      response = await doFetch(url, {
        method: "POST",
        mode: "cors",
        credentials: "omit",
        cache: "no-store",
        referrerPolicy: "no-referrer",
        headers: { "Content-Type": "application/json" },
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

  // Returns an error text, or null when the page may use the microphone.
  function secureContextError(ctx = root) {
    return ctx && ctx.isSecureContext ? null : "the microphone needs https:// or localhost";
  }

  const DEFAULT_RECONNECT_POLICY = Object.freeze({
    // Exponential back-off capped at 8 s; gives up after 60 s of failed reconnects.
    nextRetryDelayInMs(context) {
      if (context.elapsedMs > 60000) return null;
      return Math.min(1000 * 2 ** context.retryCount, 8000);
    },
  });

  // Events are delivered in emit order to every listener. An emit made while a dispatch is running (a
  // listener that hangs up, or a teardown inside a state listener) is queued and delivered after the
  // current dispatch finishes, so no listener sees a later event before an earlier one. One queue covers
  // every event name, so the order across names holds too.
  function createEmitter() {
    const listeners = new Map();
    const queue = [];
    let dispatching = false;
    function drain() {
      while (queue.length > 0) {
        const { name, payload } = queue.shift();
        const set = listeners.get(name);
        if (!set) continue;
        for (const fn of [...set]) {
          try {
            fn(payload);
          } catch {
            // a failing skin must not stop the call core
          }
        }
      }
    }
    return {
      on(name, fn) {
        if (!listeners.has(name)) listeners.set(name, new Set());
        listeners.get(name).add(fn);
        return () => listeners.get(name).delete(fn);
      },
      emit(name, payload) {
        queue.push({ name, payload });
        if (dispatching) return;
        dispatching = true;
        try {
          drain();
        } finally {
          dispatching = false;
        }
      },
      clear() {
        queue.length = 0;
        listeners.clear();
      },
    };
  }

  // ---- the controller ------------------------------------------------------------------------

  function createCall(options = {}) {
    const LK = options.LK || (root && root.LivekitClient);
    if (!LK) throw new Error("the audio library did not load; reload the page");
    const doFetch = options.fetch || (root && root.fetch && root.fetch.bind(root));
    const now = options.now || (() => root.performance.now());
    const setIntervalFn = options.setInterval || ((fn, ms) => root.setInterval(fn, ms));
    const clearIntervalFn = options.clearInterval || ((id) => root.clearInterval(id));
    const emitter = createEmitter();
    if (typeof options.onChange === "function") emitter.on("state", options.onChange);
    if (typeof LK.setLogLevel !== "function") throw new Error("the audio library cannot silence its logs; reload the page");

    let room = null;
    let joining = false;
    // Bumped by every join attempt and by every teardown (hang up, finish, page hide, destroy). An attempt
    // that finds the value changed is stale: it frees its own room and leaves all shared state alone.
    let attemptSeq = 0;
    // The attempt an explicit cancel (hangUp, destroy, page hide) would stop. Set only by join().
    let currentAttempt = null;
    let remoteMeterSid = null; // the agent audio track SID the remote meter is bound to
    let ended = false;
    let connection = "disconnected";
    let reconnecting = false;
    let connectedOnce = false;
    let agentState;
    let holdKind = null; // null | "initial" | "staff", the contract's hold field
    let lastEpoch = null;
    // publishOnGrant only: the microphone is turned on once per join, after the server's publish grant.
    let micRequested = false;
    let state = STATES.IDLE;
    let startedAt = null;
    let frozenMs = null;
    let tickId = null;
    let lastTick = null;
    let destroyed = false;
    const levels = new Map(); // key -> { timer, cleanup }
    const elements = new Map(); // remote track sid -> audio elements
    const pageHideHandler = () => {
      // The page is going away: cancel, free the room locally (disconnectOnPageLeave does the same at the
      // SDK) and release the caller's grant. The grant check runs before finish clears 'joining'.
      cancelAttempt();
      const shouldLeave = connectedOnce || joining;
      const r = room;
      if (r) {
        startDisconnect(r);
        finish(r, "pagehide");
      }
      if (shouldLeave) notifyLeave();
    };
    const target = options.target !== undefined ? options.target : root;
    const secure = options.isSecureContext !== undefined ? options.isSecureContext : root && root.isSecureContext;
    if (target && typeof target.addEventListener === "function") target.addEventListener("pagehide", pageHideHandler);

    function notifyLeave() {
      try {
        if (typeof options.onLeave === "function") options.onLeave();
      } catch {
        // releasing the grant must not break teardown
      }
    }

    function elapsedMs() {
      if (startedAt === null) return 0;
      if (frozenMs !== null) return frozenMs;
      return now() - startedAt;
    }

    function recompute() {
      const next = mapState({
        ended,
        reconnecting: reconnecting || connection === "reconnecting" || connection === "signalReconnecting",
        onHold: holdKind !== null,
        connected: connection === "connected",
        connecting: joining || connection === "connecting",
        agentState,
      });
      if (next !== state) {
        const previous = state;
        state = next;
        emitter.emit("state", snapshot(previous));
      }
    }

    function snapshot(previous) {
      return {
        state,
        previous: previous === undefined ? state : previous,
        hold: holdKind !== null,
        holdKind,
        epoch: lastEpoch,
        elapsed: formatElapsed(elapsedMs()),
        micOn: room ? room.localParticipant.isMicrophoneEnabled === true : false,
      };
    }

    function startTimer() {
      if (startedAt !== null) return; // reconnects keep the call clock running
      startedAt = now();
      lastTick = formatElapsed(0);
      tickId = setIntervalFn(() => {
        const text = formatElapsed(elapsedMs());
        if (text !== lastTick) {
          lastTick = text;
          emitter.emit("tick", text);
        }
      }, TICK_MS);
    }

    function stopTimer() {
      if (tickId !== null) clearIntervalFn(tickId);
      tickId = null;
      if (startedAt !== null && frozenMs === null) frozenMs = now() - startedAt;
    }

    // Accepts a metadata document by the epoch rule and emits 'metadata' with the parsed document. Returns null when
    // the document is not applied (no usable document, or an epoch that is not greater).
    function acceptMetadata(raw) {
      const parsed = parseRoomMetadata(raw);
      if (parsed === null) return null; // no usable document: keep the last known state
      // The contract applies only a greater epoch; an equal one is a duplicate (connect plus event).
      if (lastEpoch !== null && parsed.epoch <= lastEpoch) return null;
      lastEpoch = parsed.epoch;
      emitter.emit("metadata", JSON.parse(raw));
      return parsed;
    }

    function applyMetadata(raw) {
      const parsed = acceptMetadata(raw);
      if (parsed === null) return;
      if (parsed.hold !== holdKind) {
        holdKind = parsed.hold;
        emitter.emit("hold", { hold: holdKind !== null, holdKind, epoch: lastEpoch });
      }
      recompute();
      // Every applied document, including one that changes only other fields (state, floor, notice), so a
      // skin that shows those fields can redraw. Read the document through snapshot() or room.metadata.
      emitter.emit("metadata", { epoch: lastEpoch });
    }

    function agentParticipantsOf(r) {
      if (!r) return [];
      return [...r.remoteParticipants.values()].filter((p) => p.kind === LK.ParticipantKind.AGENT);
    }

    function refreshAgent() {
      const agents = agentParticipantsOf(room);
      agentState = agents.length === 1 ? agents[0].attributes["lk.agent.state"] : undefined;
      emitter.emit("participants", participants());
      recompute();
    }

    function participants() {
      if (!room) return [];
      const local = { identity: room.localParticipant.identity, name: room.localParticipant.name, kind: room.localParticipant.kind, isLocal: true, micOn: room.localParticipant.isMicrophoneEnabled === true };
      const remote = [...room.remoteParticipants.values()].map((p) => ({ identity: p.identity, name: p.name, kind: p.kind, isLocal: false, micOn: p.isMicrophoneEnabled === true, isAgent: p.kind === LK.ParticipantKind.AGENT }));
      return [local, ...remote];
    }

    function startLevel(key, track) {
      if (!track || !track.mediaStreamTrack || typeof LK.createAudioAnalyser !== "function") return;
      stopLevel(key);
      let analysis;
      try {
        analysis = LK.createAudioAnalyser(track, LEVEL_ANALYSER);
      } catch {
        return; // no Web Audio here: the meter stays off, the call does not
      }
      const data = new Uint8Array(analysis.analyser.frequencyBinCount);
      const timer = setIntervalFn(() => {
        analysis.analyser.getByteFrequencyData(data);
        let sum = 0;
        for (let i = 0; i < data.length; i++) sum += data[i] * data[i];
        emitter.emit("level", { key, volume: Math.sqrt(sum / data.length) / 255 });
      }, 1000 / LEVEL_FPS);
      levels.set(key, { timer, cleanup: analysis.cleanup });
    }

    function stopLevel(key) {
      if (key === "remote") remoteMeterSid = null;
      const entry = levels.get(key);
      if (!entry) return;
      levels.delete(key);
      clearIntervalFn(entry.timer);
      Promise.resolve()
        .then(() => entry.cleanup())
        .catch(() => {});
    }

    function stopAllLevels() {
      for (const key of [...levels.keys()]) stopLevel(key);
    }

    // The one removal path for remote audio (TrackUnsubscribed, a re-subscribe, call end, destroy).
    // The core's own record is the source of truth: the SDK detaches a track before it emits
    // TrackUnsubscribed, so track.detach() returns [] by then and cannot be used.
    function removeRemoteElement(sid) {
      if (!elements.has(sid)) return;
      const element = elements.get(sid);
      elements.delete(sid);
      if (element) element.remove?.();
      if (element && typeof options.onAudioElementRemoved === "function") {
        try {
          options.onAudioElementRemoved(element);
        } catch {
          // a failing sink must not break teardown
        }
      }
    }

    function removeAllRemoteElements() {
      for (const sid of [...elements.keys()]) removeRemoteElement(sid);
    }

    function wire(r) {
      const E = LK.RoomEvent;
      r.on(E.ConnectionStateChanged, (s) => {
        if (room !== r) return;
        connection = s;
        if (s === "connected") {
          connectedOnce = true;
          startTimer();
        }
        emitter.emit("connection", s);
        recompute();
      });
      r.on(E.Reconnecting, () => {
        if (room !== r) return;
        reconnecting = true;
        recompute();
      });
      r.on(E.SignalReconnecting, () => {
        if (room !== r) return;
        reconnecting = true;
        recompute();
      });
      r.on(E.Reconnected, () => {
        if (room !== r) return;
        reconnecting = false;
        // Contract acc-receptionist/1: after a reconnect the client re-reads room.metadata and applies it by
        // the epoch rule. Metadata may have changed while the signal was down, with no metadata event.
        applyMetadata(r.metadata);
        recompute();
      });
      r.on(E.Disconnected, (reason) => {
        if (room !== r) return;
        markTeardown("sdk");
        finish(r, reason);
      });
      r.on(E.ParticipantConnected, () => {
        if (room === r) refreshAgent();
      });
      r.on(E.ParticipantDisconnected, () => {
        if (room === r) refreshAgent();
      });
      r.on(E.ParticipantAttributesChanged, (_changed, participant) => {
        // Only the agent's lk.agent.state is read from attributes. Hold never comes from here.
        if (room === r && participant && participant.kind === LK.ParticipantKind.AGENT) refreshAgent();
      });
      r.on(E.RoomMetadataChanged, () => {
        if (room === r) applyMetadata(r.metadata);
      });
      r.on(E.ParticipantPermissionsChanged, (_previous, participant) => {
        if (room !== r || !participant) return;
        if (participant !== r.localParticipant && participant.isLocal !== true) return;
        emitter.emit("permissions", { canPublish: canPublishNow(r) });
        if (options.publishOnGrant !== true) return;
        // A revoke (Hold) makes the server unpublish the track, so the next grant (Resume) must publish again.
        if (!canPublishNow(r)) {
          micRequested = false;
          return;
        }
        if (micRequested) return;
        const refresh = () => {
          if (room === r) {
            emitter.emit("participants", participants());
            recompute();
          }
        };
        publishMicrophone(r).then(refresh, refresh);
      });
      r.on(E.TrackMuted, () => room === r && emitter.emit("participants", participants()));
      r.on(E.TrackUnmuted, () => room === r && emitter.emit("participants", participants()));
      r.on(E.LocalTrackPublished, (publication) => {
        if (room === r && publication && publication.source === LK.Track.Source.Microphone) startLevel("local", publication.track);
      });
      r.on(E.TrackSubscribed, (track, _publication, participant) => {
        if (room !== r || track.kind !== LK.Track.Kind.Audio) return;
        removeRemoteElement(track.sid); // a re-subscribe must not orphan the earlier element
        const attached = track.attach();
        elements.set(track.sid, attached);
        if (typeof options.onAudioElement === "function") options.onAudioElement(attached, { remote: true });
        if (participant && participant.kind === LK.ParticipantKind.AGENT) {
          startLevel("remote", track);
          remoteMeterSid = track.sid;
        }
      });
      r.on(E.TrackUnsubscribed, (track) => {
        if (room !== r) return;
        removeRemoteElement(track.sid);
        // Only the agent track the meter is bound to stops it; any other track leaves it running.
        if (remoteMeterSid !== null && remoteMeterSid === track.sid) stopLevel("remote");
      });
      r.on(E.AudioPlaybackStatusChanged, () => {
        if (room === r) emitter.emit("audio", { canPlayback: r.canPlaybackAudio === true });
      });
    }

    // Records the FIRST teardown cause of the attempt in flight, before any listener runs. 'cancel' is an
    // explicit hangUp, page hide or destroy; 'sdk' is the SDK's Disconnected. A later cause never overrides
    // an earlier one, so an 'ended' listener that cancels during an SDK failure cannot mask the rejection.
    function markTeardown(cause) {
      if (currentAttempt && currentAttempt.teardown === null) currentAttempt.teardown = cause;
    }

    function cancelAttempt() {
      markTeardown("cancel");
      attemptSeq += 1;
    }

    // Starts the SDK disconnect and does not wait for it. The SDK may never emit Disconnected for a room
    // that never connected, so every caller frees its own state locally and does not depend on the event.
    function startDisconnect(r) {
      try {
        return Promise.resolve(r.disconnect()).catch(() => {});
      } catch {
        return Promise.resolve();
      }
    }

    // Disconnected (remote drop, hang up, or failed join): one place that frees everything.
    function finish(r, reason) {
      if (room !== r) return;
      // Capture the last metadata (end.reason included) while the room still exists: the ended render reads it.
      acceptMetadata(r.metadata);
      attemptSeq += 1;
      removeAllRemoteElements();
      room = null;
      ended = true;
      connection = "disconnected";
      reconnecting = false;
      joining = false;
      agentState = undefined;
      stopTimer();
      stopAllLevels();
      emitter.emit("participants", []);
      emitter.emit("ended", { reason });
      recompute();
    }

    function ensureRoom() {
      if (room) return room;
      // Before any Room exists: the SDK logs at info by default and can print SDP (ICE credentials,
      // addresses) and participant identities. 'silent' with no logger name covers every SDK logger.
      LK.setLogLevel("silent");
      const r = new LK.Room({
        reconnectPolicy: options.reconnectPolicy || DEFAULT_RECONNECT_POLICY,
        disconnectOnPageLeave: options.disconnectOnPageLeave !== false,
      });
      room = r;
      wire(r);
      return r;
    }

    function resetForJoin() {
      ended = false;
      connectedOnce = false;
      frozenMs = null;
      startedAt = null;
      holdKind = null;
      lastEpoch = null;
      micRequested = false;
      reconnecting = false;
      agentState = undefined;
    }

    // Warms the connection after the chip click; no token yet.
    async function prepare(url) {
      if (destroyed) throw new Error("the call has ended");
      const r = ensureRoom();
      await r.prepareConnection(url);
    }

    // startAudio() is invoked synchronously inside the user's click, before the token is awaited.
    // getToken resolves to { url, token } (the caller obtains the grant and room token).
    async function join(getToken) {
      if (destroyed) throw new Error("the call has ended");
      const contextError = secureContextError({ isSecureContext: secure });
      if (contextError) throw new Error(contextError);
      if (joining || (room && connection !== "disconnected")) throw new Error("already in a call");
      resetForJoin();
      joining = true;
      // Each await below re-checks this attempt. Teardown bumps attemptSeq before it runs, so a stale
      // attempt can never enable the mic or change the state of a newer call.
      const attempt = (attemptSeq += 1);
      const mine = { teardown: null }; // first teardown cause, see markTeardown
      currentAttempt = mine;
      const isCurrent = () => attempt === attemptSeq && !destroyed;
      // The room exists before the first state emit: a listener that hangs up on 'connecting' finds this
      // room and tears it down, so no token is requested and no microphone is touched.
      const r = ensureRoom();
      // A stale attempt frees its own room locally and returns the current snapshot. The SDK may never
      // emit Disconnected for a room that never connected, so nothing here waits for that event.
      const discardStale = async () => {
        const disconnecting = startDisconnect(r);
        if (room === r) finish(r, "hangUp");
        await disconnecting;
        return snapshot();
      };
      recompute();
      // A listener may have cancelled during the first 'connecting' emit: stop before the token is requested.
      if (!isCurrent()) return discardStale();
      // Synchronous on purpose: browsers only allow audio playback inside the user's gesture.
      // Not awaited: startAudio only unlocks playback and never touches the microphone.
      let unlocked;
      try {
        unlocked = r.startAudio();
      } catch (err) {
        unlocked = Promise.reject(err);
      }
      Promise.resolve(unlocked).catch(() => {});
      let credentials;
      try {
        credentials = await getToken();
        if (!isCurrent()) return discardStale();
        await r.connect(credentials.url, credentials.token);
        if (!isCurrent()) return discardStale();
        // RoomMetadataChanged does not fire for metadata already set at connect time, so apply it now.
        applyMetadata(r.metadata);
        // applyMetadata emits 'hold' synchronously; a listener may hang up in that event.
        if (!isCurrent()) return discardStale();
        if (options.publishOnGrant === true) {
          // Connected without publishing: the microphone waits for the server's publish grant.
          emitter.emit("permissions", { canPublish: canPublishNow(r) });
          if (canPublishNow(r)) await publishMicrophone(r);
        } else {
          await r.localParticipant.setMicrophoneEnabled(true);
        }
        if (!isCurrent()) return discardStale();
        joining = false;
        refreshAgent(); // emits 'participants' and 'state'; a listener may hang up in either
        if (!isCurrent()) return discardStale();
        emitter.emit("audio", { canPlayback: r.canPlaybackAudio === true });
        recompute();
        return snapshot();
      } catch (err) {
        // The FIRST teardown cause decides, recorded before listeners ran. A cancel that came first resolves
        // as cancelled. An SDK teardown that came first is a genuine failure: it rethrows below, even when a
        // listener cancelled during the 'ended' event that the SDK teardown caused.
        if (mine.teardown === "cancel") return discardStale();
        if (room === r) {
          try {
            await r.disconnect();
          } catch {
            // the room is abandoned; the caller still gets the error below
          } finally {
            if (room === r) finish(r, "failed");
          }
        }
        if (isCurrent()) joining = false; // a newer attempt may own 'joining' by now
        throw err;
      }
    }

    function unlockAudio() {
      if (!room) return Promise.resolve();
      return room.startAudio();
    }

    // The server's publish permission for this participant (LiveKit ParticipantPermission.canPublish).
    function canPublishNow(r) {
      const permissions = r && r.localParticipant ? r.localParticipant.permissions : null;
      return Boolean(permissions && permissions.canPublish === true);
    }

    // Turns the microphone on once per join. A failed enable leaves it off; the mute button can try again.
    async function publishMicrophone(r) {
      if (micRequested || room !== r) return;
      micRequested = true;
      await r.localParticipant.setMicrophoneEnabled(true);
    }

    async function setMicrophone(on) {
      if (!room) return false;
      await room.localParticipant.setMicrophoneEnabled(on === true);
      emitter.emit("participants", participants());
      recompute();
      return room.localParticipant.isMicrophoneEnabled === true;
    }

    function toggleMute() {
      if (!room) return Promise.resolve(false);
      return setMicrophone(!room.localParticipant.isMicrophoneEnabled);
    }

    async function hangUp() {
      cancelAttempt();
      const r = room;
      const disconnecting = r ? startDisconnect(r) : Promise.resolve();
      // Local teardown does not wait for the SDK, so the state ends even if it never emits Disconnected.
      if (r && room === r) finish(r, "hangUp");
      notifyLeave();
      await disconnecting;
    }

    // RPC to the single agent participant (the agent is the one participant whose kind is AGENT).
    async function callAgent(method, payloadObject) {
      const agents = agentParticipantsOf(room);
      if (!room || agents.length !== 1) throw new Error("no single agent participant in the room");
      const raw = await room.localParticipant.performRpc({
        destinationIdentity: agents[0].identity,
        method,
        payload: JSON.stringify(payloadObject || {}),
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

    function destroy() {
      if (destroyed) return;
      destroyed = true;
      cancelAttempt();
      if (target && typeof target.removeEventListener === "function") target.removeEventListener("pagehide", pageHideHandler);
      stopTimer();
      stopAllLevels();
      removeAllRemoteElements(); // before the room is dropped, so the sink still sees a live call
      const r = room;
      room = null;
      if (r) Promise.resolve(r.disconnect()).catch(() => {});
      emitter.clear();
    }

    return {
      STATES,
      join,
      prepare,
      unlockAudio,
      hangUp,
      setMicrophone,
      toggleMute,
      callAgent,
      destroy,
      on: emitter.on,
      snapshot: () => snapshot(),
      get state() {
        return state;
      },
      get hold() {
        return holdKind !== null;
      },
      get holdKind() {
        return holdKind;
      },
      get epoch() {
        return lastEpoch;
      },
      elapsedMs,
      participants,
      get room() {
        return room;
      },
    };
  }

  return Object.freeze({
    STATES,
    createCall,
    formatElapsed,
    mapState,
    parseRoomMetadata,
    frappeCall,
    requestRoomToken,
    secureContextError,
    DEFAULT_FRAPPE_PREFIX,
    DEFAULT_ROOM_TOKEN_ROUTE,
  });
});
