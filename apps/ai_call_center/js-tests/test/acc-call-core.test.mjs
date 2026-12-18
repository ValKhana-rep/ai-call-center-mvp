// Unit tests for the ACC shared call core (S2-1). Fake Room, manual clock, no network, no DOM.
import { test } from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import AccCall, {
  STATES,
  createCall,
  formatElapsed,
  mapState,
  parseRoomMetadata,
  frappeCall,
  requestRoomToken,
} from "../../ai_call_center/public/js/call/acc-call-core.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const CALL_DIR = join(HERE, "..", "..", "ai_call_center", "public", "js", "call");
const VENDOR_DIR = join(CALL_DIR, "vendor");

// ---- fakes -----------------------------------------------------------------------------------

const EVENTS = {
  ConnectionStateChanged: "connectionStateChanged",
  Reconnecting: "reconnecting",
  SignalReconnecting: "signalReconnecting",
  Reconnected: "reconnected",
  Disconnected: "disconnected",
  ParticipantConnected: "participantConnected",
  ParticipantDisconnected: "participantDisconnected",
  ParticipantAttributesChanged: "participantAttributesChanged",
  RoomMetadataChanged: "roomMetadataChanged",
  ParticipantPermissionsChanged: "participantPermissionsChanged",
  TrackMuted: "trackMuted",
  TrackUnmuted: "trackUnmuted",
  LocalTrackPublished: "localTrackPublished",
  TrackSubscribed: "trackSubscribed",
  TrackUnsubscribed: "trackUnsubscribed",
  AudioPlaybackStatusChanged: "audioPlaybackChanged",
};

class FakeLocal {
  constructor() {
    this.identity = "staff-1";
    this.name = "Staff";
    this.kind = "standard";
    this.isMicrophoneEnabled = false;
    this.micCalls = [];
    this.permissions = { canPublish: false };
    this.rpcCalls = [];
    this.rpcReply = '{"result":"ok"}';
  }
  async setMicrophoneEnabled(on) {
    this.micCalls.push(on);
    this.isMicrophoneEnabled = on;
    return undefined;
  }
  async performRpc(request) {
    this.rpcCalls.push(request);
    return this.rpcReply;
  }
}

class FakeRoom {
  static instances = [];
  constructor(options) {
    this.options = options;
    this.handlers = new Map();
    this.metadata = "";
    this.canPlaybackAudio = true;
    this.remoteParticipants = new Map();
    this.localParticipant = new FakeLocal();
    this.calls = [];
    FakeRoom.instances.push(this);
  }
  on(name, fn) {
    if (!this.handlers.has(name)) this.handlers.set(name, []);
    this.handlers.get(name).push(fn);
    return this;
  }
  emit(name, ...args) {
    for (const fn of this.handlers.get(name) ?? []) fn(...args);
  }
  async prepareConnection(url) {
    this.calls.push(["prepareConnection", url]);
  }
  startAudio() {
    this.calls.push(["startAudio"]);
    return Promise.resolve();
  }
  async connect(url, token) {
    this.calls.push(["connect", url, token]);
    this.emit(EVENTS.ConnectionStateChanged, "connecting");
    this.emit(EVENTS.ConnectionStateChanged, "connected");
  }
  async disconnect() {
    this.calls.push(["disconnect"]);
    this.emit(EVENTS.Disconnected, "client");
  }
}

function fakeAgent(identity, state) {
  return {
    identity,
    kind: "agent",
    attributes: state === undefined ? {} : { "lk.agent.state": state },
    isMicrophoneEnabled: true,
  };
}

function makeLK() {
  const lk = {
    order: [],
    logLevels: [],
    setLogLevel(level, loggerName) {
      lk.order.push("setLogLevel");
      lk.logLevels.push({ level, loggerName });
    },
    Room: class extends FakeRoom {
      constructor(options) {
        lk.order.push("new Room");
        super(options);
      }
    },
    RoomEvent: EVENTS,
    ParticipantKind: { STANDARD: "standard", AGENT: "agent" },
    Track: { Kind: { Audio: "audio" }, Source: { Microphone: "microphone" } },
    analyserCalls: [],
    cleanups: 0,
    createAudioAnalyser(track, options) {
      lk.analyserCalls.push({ track, options });
      return {
        analyser: { frequencyBinCount: 16, getByteFrequencyData: (arr) => arr.fill(255) },
        cleanup: async () => {
          lk.cleanups += 1;
        },
      };
    },
  };
  return lk;
}

// Manual clock: now() and setInterval share one virtual time line.
function makeClock() {
  const clock = {
    t: 0,
    timers: new Map(),
    nextId: 1,
    now: () => clock.t,
    setInterval(fn, ms) {
      const id = clock.nextId++;
      clock.timers.set(id, { fn, ms, due: clock.t + ms });
      return id;
    },
    clearInterval(id) {
      clock.timers.delete(id);
    },
    advance(ms) {
      const target = clock.t + ms;
      for (;;) {
        let next = null;
        for (const [id, timer] of clock.timers) {
          if (timer.due <= target && (next === null || timer.due < next.timer.due)) next = { id, timer };
        }
        if (next === null) break;
        clock.t = next.timer.due;
        next.timer.due += next.timer.ms;
        next.timer.fn();
      }
      clock.t = target;
    },
  };
  return clock;
}

function setup(extra = {}) {
  FakeRoom.instances = [];
  const LK = makeLK();
  const clock = makeClock();
  const seen = { states: [], hold: [], ticks: [], levels: [], ended: [], audio: [], added: [], removed: [], leaves: 0 };
  const target = { listeners: new Map(), addEventListener(n, f) { this.listeners.set(n, f); }, removeEventListener(n) { this.listeners.delete(n); } };
  const call = createCall({
    LK,
    now: clock.now,
    setInterval: clock.setInterval,
    clearInterval: clock.clearInterval,
    isSecureContext: true,
    target,
    onAudioElement: (el) => seen.added.push(el),
    onAudioElementRemoved: (el) => seen.removed.push(el),
    onLeave: () => {
      seen.leaves += 1;
    },
    ...extra,
  });
  call.on("state", (s) => seen.states.push(s.state));
  call.on("hold", (h) => seen.hold.push(h));
  call.on("tick", (t) => seen.ticks.push(t));
  call.on("level", (l) => seen.levels.push(l));
  call.on("ended", (e) => seen.ended.push(e));
  call.on("audio", (a) => seen.audio.push(a));
  const room = () => FakeRoom.instances[FakeRoom.instances.length - 1];
  return { LK, clock, call, seen, target, room };
}

// The SDK event carries no payload: the room metadata is read from room.metadata.
function setMetadata(ctx, raw) {
  ctx.room().metadata = raw;
  ctx.room().emit(EVENTS.RoomMetadataChanged);
}

async function joinCall(ctx, agentState) {
  const joined = ctx.call.join(async () => ({ url: "wss://lk.example.invalid", token: "t-1" }));
  await joined;
  if (agentState !== undefined) {
    const agent = fakeAgent("agent-1", agentState);
    ctx.room().remoteParticipants.set(agent.identity, agent);
    ctx.room().emit(EVENTS.ParticipantConnected, agent);
  }
  return joined;
}

// ---- pure helpers -----------------------------------------------------------------------------

test("formatElapsed renders mm:ss from milliseconds, flooring to whole seconds", () => {
  assert.equal(formatElapsed(0), "00:00");
  assert.equal(formatElapsed(999), "00:00");
  assert.equal(formatElapsed(59999), "00:59");
  assert.equal(formatElapsed(61000), "01:01");
  assert.equal(formatElapsed(3600000), "60:00");
  assert.equal(formatElapsed(-5), "00:00");
  assert.equal(formatElapsed(undefined), "00:00");
});

test("mapState follows the priority ended > reconnecting > on-hold > AI state", () => {
  assert.equal(mapState({}), STATES.IDLE);
  assert.equal(mapState({ connecting: true }), STATES.CONNECTING);
  assert.equal(mapState({ connected: true }), STATES.CONNECTED);
  assert.equal(mapState({ connected: true, agentState: "speaking" }), STATES.AI_SPEAKING);
  assert.equal(mapState({ connected: true, agentState: "listening" }), STATES.AI_LISTENING);
  assert.equal(mapState({ connected: true, agentState: "thinking" }), STATES.AI_LISTENING);
  assert.equal(mapState({ connected: true, agentState: "initializing" }), STATES.CONNECTED);
  assert.equal(mapState({ connected: true, onHold: true, agentState: "speaking" }), STATES.ON_HOLD);
  assert.equal(mapState({ connected: true, onHold: true, reconnecting: true }), STATES.RECONNECTING);
  assert.equal(mapState({ connected: true, onHold: true, reconnecting: true, ended: true }), STATES.ENDED);
});

test("parseRoomMetadata follows contract acc-receptionist/1: v 1, epoch 1..1000000, hold null|initial|staff", () => {
  assert.deepEqual(parseRoomMetadata('{"v":1,"epoch":3,"hold":"staff"}'), { epoch: 3, hold: "staff" });
  assert.deepEqual(parseRoomMetadata('{"v":1,"epoch":3,"hold":"initial"}'), { epoch: 3, hold: "initial" });
  assert.deepEqual(parseRoomMetadata('{"v":1,"epoch":1,"hold":null}'), { epoch: 1, hold: null });
  assert.deepEqual(parseRoomMetadata('{"v":1,"epoch":1000000}'), { epoch: 1000000, hold: null });
  // A boolean true and any value outside the enum are not a hold; the document still parses.
  assert.deepEqual(parseRoomMetadata('{"v":1,"epoch":2,"hold":true}'), { epoch: 2, hold: null });
  assert.deepEqual(parseRoomMetadata('{"v":1,"epoch":2,"hold":"true"}'), { epoch: 2, hold: null });
  assert.equal(parseRoomMetadata(""), null);
  assert.equal(parseRoomMetadata("not json"), null);
  assert.equal(parseRoomMetadata("[1,2]"), null);
  assert.equal(parseRoomMetadata('{"v":1,"hold":"staff"}'), null); // no epoch
  assert.equal(parseRoomMetadata('{"v":2,"epoch":1,"hold":"staff"}'), null); // unknown version
  assert.equal(parseRoomMetadata('{"epoch":1,"hold":"staff"}'), null); // no version
  assert.equal(parseRoomMetadata('{"v":1,"epoch":0,"hold":"staff"}'), null);
  assert.equal(parseRoomMetadata('{"v":1,"epoch":-1,"hold":"staff"}'), null);
  assert.equal(parseRoomMetadata('{"v":1,"epoch":1.5,"hold":"staff"}'), null);
  assert.equal(parseRoomMetadata('{"v":1,"epoch":1000001,"hold":"staff"}'), null);
  assert.equal(parseRoomMetadata(undefined), null);
});

test("the ESM entry exposes the same namespace as the IIFE global", () => {
  assert.equal(AccCall, globalThis.AccCall);
  assert.equal(createCall, AccCall.createCall);
  assert.equal(typeof AccCall.createCall, "function");
});

// ---- timer ------------------------------------------------------------------------------------

test("the call timer is drift-free: elapsed follows the clock, not the tick count", async () => {
  const ctx = setup();
  await joinCall(ctx);
  assert.equal(ctx.call.elapsedMs(), 0);
  ctx.clock.advance(61000); // one jump past many 250 ms ticks
  assert.equal(ctx.call.elapsedMs(), 61000);
  assert.equal(ctx.call.snapshot().elapsed, "01:01");
  assert.equal(ctx.seen.ticks.at(-1), "01:01");
});

test("ticks fire only when the mm:ss text changes", async () => {
  const ctx = setup();
  await joinCall(ctx);
  ctx.clock.advance(3000);
  assert.deepEqual(ctx.seen.ticks, ["00:01", "00:02", "00:03"]);
});

test("the timer freezes at hang up and stops its interval", async () => {
  const ctx = setup();
  await joinCall(ctx);
  ctx.clock.advance(5000);
  await ctx.call.hangUp();
  ctx.clock.advance(60000);
  assert.equal(ctx.call.elapsedMs(), 5000);
  assert.equal(ctx.clock.timers.size, 0);
});

// ---- mute -------------------------------------------------------------------------------------

test("toggleMute flips the microphone and reports the new state", async () => {
  const ctx = setup();
  await joinCall(ctx);
  assert.equal(ctx.room().localParticipant.isMicrophoneEnabled, true);
  assert.equal(await ctx.call.toggleMute(), false);
  assert.equal(ctx.room().localParticipant.isMicrophoneEnabled, false);
  assert.equal(ctx.call.snapshot().micOn, false);
  assert.equal(await ctx.call.toggleMute(), true);
});

test("toggleMute without a room does nothing", async () => {
  const ctx = setup();
  assert.equal(await ctx.call.toggleMute(), false);
});

// ---- join, unlock ordering and state mapping ---------------------------------------------------

test("startAudio is invoked synchronously in join, before the token is awaited", async () => {
  const ctx = setup();
  let resolveToken;
  const tokenPromise = new Promise((resolve) => {
    resolveToken = resolve;
  });
  const joined = ctx.call.join(() => tokenPromise);
  // Still synchronous: the room exists and startAudio has run before any await.
  assert.deepEqual(ctx.room().calls, [["startAudio"]]);
  resolveToken({ url: "wss://lk.example.invalid", token: "t-2" });
  await joined;
  assert.deepEqual(ctx.room().calls.slice(0, 1), [["startAudio"]]);
  assert.deepEqual(ctx.room().calls[1], ["connect", "wss://lk.example.invalid", "t-2"]);
});

test("the SDK log level is silenced before the first Room is constructed", async () => {
  const ctx = setup();
  await joinCall(ctx);
  assert.deepEqual(ctx.LK.order.slice(0, 2), ["setLogLevel", "new Room"]);
  assert.deepEqual(ctx.LK.logLevels, [{ level: "silent", loggerName: undefined }]);
});

test("createCall refuses a library that cannot silence its logs", () => {
  const LK = makeLK();
  delete LK.setLogLevel;
  assert.throws(() => createCall({ LK, isSecureContext: true, target: null }), /cannot silence its logs/);
});

test("join refuses an insecure context before any room is created", async () => {
  const ctx = setup({ isSecureContext: false });
  await assert.rejects(() => ctx.call.join(async () => ({ url: "x", token: "y" })), /https:\/\/ or localhost/);
  assert.equal(FakeRoom.instances.length, 0);
});

test("a token that arrives after hang up never enables the mic and the call stays ended", async () => {
  const ctx = setup();
  let resolveToken;
  const joined = ctx.call.join(() => new Promise((resolve) => (resolveToken = resolve)));
  const room = ctx.room();
  await ctx.call.hangUp();
  resolveToken({ url: "wss://lk.example.invalid", token: "late" });
  const snap = await joined;
  assert.equal(room.localParticipant.isMicrophoneEnabled, false);
  assert.equal(room.calls.some((c) => c[0] === "connect"), false);
  assert.equal(room.calls.some((c) => c[0] === "disconnect"), true);
  assert.equal(snap.state, STATES.ENDED);
  assert.equal(ctx.call.state, STATES.ENDED);
  assert.equal(ctx.call.room, null);
  assert.equal(ctx.seen.ended.length, 1);
});

test("a connect that resolves after hang up never enables the mic", async () => {
  const ctx = setup();
  let resolveConnect;
  const LKRoomConnect = FakeRoom.prototype.connect;
  FakeRoom.prototype.connect = function slowConnect(url, token) {
    this.calls.push(["connect", url, token]);
    return new Promise((resolve) => (resolveConnect = resolve));
  };
  try {
    const joined = ctx.call.join(async () => ({ url: "wss://lk.example.invalid", token: "t-3" }));
    const room = ctx.room();
    await new Promise((resolve) => setImmediate(resolve)); // the connect call is now pending
    await ctx.call.hangUp();
    resolveConnect();
    await joined;
    assert.equal(room.localParticipant.isMicrophoneEnabled, false);
    assert.equal(room.calls.some((c) => c[0] === "disconnect"), true);
    assert.equal(ctx.call.state, STATES.ENDED);
  } finally {
    FakeRoom.prototype.connect = LKRoomConnect;
  }
});

test("an old attempt that resolves after a new join began leaves the new call alone", async () => {
  const ctx = setup();
  let resolveOld;
  const oldJoin = ctx.call.join(() => new Promise((resolve) => (resolveOld = resolve)));
  const oldRoom = ctx.room();
  await ctx.call.hangUp();
  await ctx.call.join(async () => ({ url: "wss://lk.example.invalid", token: "t-new" }));
  const newRoom = ctx.room();
  assert.notEqual(newRoom, oldRoom);
  assert.equal(ctx.call.state, STATES.CONNECTED);
  resolveOld({ url: "wss://lk.example.invalid", token: "t-old" });
  const snap = await oldJoin;
  assert.equal(snap.state, STATES.CONNECTED);
  assert.equal(ctx.call.room, newRoom);
  assert.equal(ctx.call.state, STATES.CONNECTED);
  assert.equal(ctx.call.snapshot().micOn, true);
  assert.equal(newRoom.localParticipant.isMicrophoneEnabled, true);
  assert.equal(newRoom.calls.some((c) => c[0] === "disconnect"), false);
  assert.equal(oldRoom.calls.some((c) => c[0] === "connect"), false);
  assert.equal(oldRoom.calls.some((c) => c[0] === "disconnect"), true);
  assert.equal(ctx.seen.ended.length, 1);
});

test("prepare warms the connection with the URL only", async () => {
  const ctx = setup();
  await ctx.call.prepare("wss://lk.example.invalid");
  assert.deepEqual(ctx.room().calls, [["prepareConnection", "wss://lk.example.invalid"]]);
});

test("state moves through connecting, connected, the agent states, reconnecting and ended", async () => {
  const ctx = setup();
  await joinCall(ctx);
  ctx.room().emit(EVENTS.ParticipantConnected, fakeAgent("agent-1", "speaking"));
  ctx.room().remoteParticipants.set("agent-1", fakeAgent("agent-1", "speaking"));
  ctx.room().emit(EVENTS.ParticipantAttributesChanged, { "lk.agent.state": "speaking" }, fakeAgent("agent-1", "speaking"));
  assert.equal(ctx.call.state, STATES.AI_SPEAKING);

  ctx.room().remoteParticipants.set("agent-1", fakeAgent("agent-1", "listening"));
  ctx.room().emit(EVENTS.ParticipantAttributesChanged, {}, fakeAgent("agent-1", "listening"));
  assert.equal(ctx.call.state, STATES.AI_LISTENING);

  ctx.room().emit(EVENTS.Reconnecting);
  assert.equal(ctx.call.state, STATES.RECONNECTING);
  ctx.room().emit(EVENTS.Reconnected);
  assert.equal(ctx.call.state, STATES.AI_LISTENING);

  ctx.room().emit(EVENTS.Disconnected, "server");
  assert.equal(ctx.call.state, STATES.ENDED);
  assert.deepEqual(ctx.seen.ended, [{ reason: "server" }]);
  assert.equal(ctx.seen.states.at(-1), STATES.ENDED);
});

test("the connecting state shows while join is pending", async () => {
  const ctx = setup();
  const joined = ctx.call.join(async () => ({ url: "x", token: "y" }));
  assert.equal(ctx.call.state, STATES.CONNECTING);
  await joined;
  assert.equal(ctx.call.state, STATES.CONNECTED);
});

test("a second agent participant leaves the AI state at connected, not a guessed one", async () => {
  const ctx = setup();
  await joinCall(ctx, "speaking");
  ctx.room().remoteParticipants.set("agent-2", fakeAgent("agent-2", "listening"));
  ctx.room().emit(EVENTS.ParticipantConnected, fakeAgent("agent-2", "listening"));
  assert.equal(ctx.call.state, STATES.CONNECTED);
});

test("a failed connect tears the room down and rethrows", async () => {
  const ctx = setup();
  const LKRoomConnect = FakeRoom.prototype.connect;
  FakeRoom.prototype.connect = async function failing() {
    this.calls.push(["connect-failed"]);
    throw new Error("network down");
  };
  try {
    await assert.rejects(() => ctx.call.join(async () => ({ url: "x", token: "y" })), /network down/);
    assert.equal(ctx.call.state, STATES.ENDED);
    assert.equal(ctx.call.room, null);
  } finally {
    FakeRoom.prototype.connect = LKRoomConnect;
  }
});

test("a connect the SDK reports as Disconnected before rejecting still rejects join", async () => {
  const ctx = setup();
  const LKRoomConnect = FakeRoom.prototype.connect;
  let failNext = true;
  // Mirrors the vendored SDK: it emits Disconnected first, then rejects connect().
  FakeRoom.prototype.connect = async function sdkOrderConnect(url, token) {
    this.calls.push(["connect", url, token]);
    if (!failNext) return this.emit(EVENTS.ConnectionStateChanged, "connected");
    this.emit(EVENTS.Disconnected, "transport");
    throw new Error("signal refused");
  };
  try {
    await assert.rejects(() => ctx.call.join(async () => ({ url: "x", token: "y" })), /signal refused/);
    assert.equal(ctx.call.state, STATES.ENDED);
    assert.equal(ctx.call.room, null);
    assert.equal(ctx.room().localParticipant.isMicrophoneEnabled, false);
    assert.deepEqual(ctx.seen.ended, [{ reason: "transport" }]);
    // The failure did not leave 'joining' stuck: a retry can join.
    failNext = false;
    await ctx.call.join(async () => ({ url: "x", token: "y" }));
    assert.equal(ctx.call.state, STATES.CONNECTED);
  } finally {
    FakeRoom.prototype.connect = LKRoomConnect;
  }
});

test("a hold listener that hangs up during join keeps the mic off", async () => {
  const ctx = setup();
  const LKRoomConnect = FakeRoom.prototype.connect;
  const LKSetMic = FakeLocal.prototype.setMicrophoneEnabled;
  const micCalls = [];
  FakeRoom.prototype.connect = async function connectWithHold(url, token) {
    this.calls.push(["connect", url, token]);
    this.metadata = '{"v":1,"epoch":4,"hold":"staff"}';
    this.emit(EVENTS.ConnectionStateChanged, "connected");
  };
  FakeLocal.prototype.setMicrophoneEnabled = async function spyMic(on) {
    micCalls.push(on);
    return LKSetMic.call(this, on);
  };
  try {
    ctx.call.on("hold", () => {
      void ctx.call.hangUp();
    });
    const snap = await ctx.call.join(async () => ({ url: "wss://lk.example.invalid", token: "t-hold" }));
    assert.deepEqual(micCalls, []);
    assert.equal(ctx.room().localParticipant.isMicrophoneEnabled, false);
    assert.equal(snap.state, STATES.ENDED);
    assert.equal(ctx.call.state, STATES.ENDED);
    assert.equal(ctx.call.room, null);
    assert.equal(ctx.seen.ended.length, 1);
  } finally {
    FakeRoom.prototype.connect = LKRoomConnect;
    FakeLocal.prototype.setMicrophoneEnabled = LKSetMic;
  }
});

// ---- join teardown ordering ------------------------------------------------------------------

// Mirrors the vendored SDK for a room that never connected: disconnect() resolves and emits nothing.
async function silentDisconnect() {
  this.calls.push(["disconnect"]);
}

test("a state listener that hangs up on the first connecting emit ends cleanly and never requests a token", async () => {
  const ctx = setup();
  const LKRoomDisconnect = FakeRoom.prototype.disconnect;
  FakeRoom.prototype.disconnect = silentDisconnect;
  let tokenRequests = 0;
  let hangUps = [];
  let fired = false;
  ctx.call.on("state", (s) => {
    if (s.state === STATES.CONNECTING && !fired) {
      fired = true;
      hangUps.push(ctx.call.hangUp());
    }
  });
  try {
    const snap = await ctx.call.join(async () => {
      tokenRequests += 1;
      return { url: "wss://lk.example.invalid", token: "t-cancelled" };
    });
    await Promise.all(hangUps);
    assert.equal(tokenRequests, 0);
    assert.equal(ctx.room().localParticipant.isMicrophoneEnabled, false);
    assert.equal(ctx.room().calls.some((c) => c[0] === "connect"), false);
    assert.equal(snap.state, STATES.ENDED);
    assert.equal(ctx.call.state, STATES.ENDED);
    assert.equal(ctx.call.room, null);
    assert.equal(ctx.seen.ended.length, 1);
    // joining is false: a later join is not refused as "already in a call" and it connects.
    const second = await ctx.call.join(async () => ({ url: "wss://lk.example.invalid", token: "t-2" }));
    assert.equal(second.state, STATES.CONNECTED);
    assert.equal(ctx.room().localParticipant.isMicrophoneEnabled, true);
  } finally {
    FakeRoom.prototype.disconnect = LKRoomDisconnect;
  }
});

test("a re-entrant emit is queued: every subscriber gets connecting then ended, in order", async () => {
  const ctx = setup();
  const LKRoomDisconnect = FakeRoom.prototype.disconnect;
  FakeRoom.prototype.disconnect = silentDisconnect;
  // First subscriber hangs up on the connecting emit; the teardown emits ended while that dispatch runs.
  let hungUp = false;
  ctx.call.on("state", (s) => {
    if (s.state === STATES.CONNECTING && !hungUp) {
      hungUp = true;
      void ctx.call.hangUp();
    }
  });
  // Second subscriber must receive connecting before ended, even though the hang up happened first.
  const delivered = [];
  ctx.call.on("state", (s) => delivered.push(s.state));
  try {
    await ctx.call.join(async () => ({ url: "wss://lk.example.invalid", token: "t-queue" }));
    assert.deepEqual(delivered, [STATES.CONNECTING, STATES.ENDED]);
    assert.deepEqual(ctx.seen.states, [STATES.CONNECTING, STATES.ENDED]);
    assert.equal(ctx.call.state, STATES.ENDED);
    assert.equal(ctx.room().localParticipant.isMicrophoneEnabled, false);
  } finally {
    FakeRoom.prototype.disconnect = LKRoomDisconnect;
  }
});

test("a reconnect re-reads room metadata: a newer epoch without a hold clears the staff hold", async () => {
  const ctx = setup();
  await joinCall(ctx);
  setMetadata(ctx, '{"v":1,"epoch":1,"hold":"staff"}');
  assert.equal(ctx.call.state, STATES.ON_HOLD);
  assert.equal(ctx.call.epoch, 1);
  // The metadata changes while the signal is down: only Reconnected is emitted, no metadata event.
  ctx.room().metadata = '{"v":1,"epoch":2,"hold":null}';
  ctx.room().emit(EVENTS.Reconnecting);
  ctx.room().emit(EVENTS.Reconnected);
  assert.equal(ctx.call.epoch, 2);
  assert.equal(ctx.call.hold, false);
  assert.equal(ctx.call.holdKind, null);
  assert.equal(ctx.call.state, STATES.CONNECTED);
  assert.deepEqual(ctx.seen.hold.at(-1), { hold: false, holdKind: null, epoch: 2 });
});

test("page hide during a pending token fetch ends the call locally and a new join succeeds", async () => {
  const ctx = setup();
  const LKRoomDisconnect = FakeRoom.prototype.disconnect;
  FakeRoom.prototype.disconnect = silentDisconnect;
  try {
    let resolveToken;
    const first = ctx.call.join(() => new Promise((resolve) => (resolveToken = resolve)));
    const firstRoom = ctx.room();
    ctx.target.listeners.get("pagehide")();
    // Ended now, without waiting for a Disconnected event the unconnected SDK room never emits.
    assert.equal(ctx.call.state, STATES.ENDED);
    assert.equal(ctx.call.room, null);
    resolveToken({ url: "wss://lk.example.invalid", token: "late" });
    const snap = await first;
    assert.equal(snap.state, STATES.ENDED);
    assert.equal(firstRoom.calls.some((c) => c[0] === "connect"), false);
    assert.equal(firstRoom.localParticipant.isMicrophoneEnabled, false);
    const second = await ctx.call.join(async () => ({ url: "wss://lk.example.invalid", token: "t-2" }));
    assert.equal(second.state, STATES.CONNECTED);
  } finally {
    FakeRoom.prototype.disconnect = LKRoomDisconnect;
  }
});

test("an ended listener that hangs up during an SDK connect failure still rejects join", async () => {
  const ctx = setup();
  const LKRoomConnect = FakeRoom.prototype.connect;
  let hangUp = null;
  // Mirrors the vendored SDK: Disconnected first (the listeners run), then connect() rejects.
  FakeRoom.prototype.connect = async function sdkFailsThenListenerCancels(url, token) {
    this.calls.push(["connect", url, token]);
    this.emit(EVENTS.Disconnected, "transport");
    throw new Error("signal refused");
  };
  ctx.call.on("ended", () => {
    hangUp = ctx.call.hangUp();
  });
  try {
    await assert.rejects(() => ctx.call.join(async () => ({ url: "x", token: "y" })), /signal refused/);
    await hangUp;
    assert.equal(ctx.call.state, STATES.ENDED);
    assert.equal(ctx.call.room, null);
    assert.equal(ctx.room().localParticipant.isMicrophoneEnabled, false);
  } finally {
    FakeRoom.prototype.connect = LKRoomConnect;
  }
});

// ---- hold from room metadata ------------------------------------------------------------------

test("hold comes from room metadata: staff and initial are holds, null is not, and the kind is exposed", async () => {
  const ctx = setup();
  await joinCall(ctx, "speaking");
  setMetadata(ctx, '{"v":1,"epoch":1,"hold":"initial"}');
  assert.equal(ctx.call.hold, true);
  assert.equal(ctx.call.holdKind, "initial");
  assert.equal(ctx.call.epoch, 1);
  assert.equal(ctx.call.state, STATES.ON_HOLD);
  assert.deepEqual(ctx.seen.hold, [{ hold: true, holdKind: "initial", epoch: 1 }]);
  assert.equal(ctx.call.snapshot().holdKind, "initial");

  // A change of kind is a change of hold: the UI can tell the AI's hold from a staff hold.
  setMetadata(ctx, '{"v":1,"epoch":2,"hold":"staff"}');
  assert.equal(ctx.call.holdKind, "staff");
  assert.equal(ctx.call.state, STATES.ON_HOLD);
  assert.deepEqual(ctx.seen.hold[1], { hold: true, holdKind: "staff", epoch: 2 });

  setMetadata(ctx, '{"v":1,"epoch":3,"hold":null}');
  assert.equal(ctx.call.hold, false);
  assert.equal(ctx.call.holdKind, null);
  assert.equal(ctx.call.state, STATES.AI_SPEAKING);
  assert.deepEqual(ctx.seen.hold[2], { hold: false, holdKind: null, epoch: 3 });
});

test("a boolean hold true is not a hold under the contract", async () => {
  const ctx = setup();
  await joinCall(ctx);
  setMetadata(ctx, '{"v":1,"epoch":1,"hold":true}');
  assert.equal(ctx.call.hold, false);
  assert.equal(ctx.call.holdKind, null);
  assert.equal(ctx.call.state, STATES.CONNECTED);
  assert.deepEqual(ctx.seen.hold, []);
});

test("metadata already on hold at connect time applies immediately after join", async () => {
  const ctx = setup();
  const LKRoomConnect = FakeRoom.prototype.connect;
  FakeRoom.prototype.connect = async function connectWithHold(url, token) {
    this.calls.push(["connect", url, token]);
    this.metadata = '{"v":1,"epoch":3,"hold":"staff"}';
    this.emit(EVENTS.ConnectionStateChanged, "connected");
  };
  try {
    await joinCall(ctx);
  } finally {
    FakeRoom.prototype.connect = LKRoomConnect;
  }
  assert.equal(ctx.call.hold, true);
  assert.equal(ctx.call.holdKind, "staff");
  assert.equal(ctx.call.epoch, 3);
  assert.equal(ctx.call.state, STATES.ON_HOLD);
  assert.deepEqual(ctx.seen.hold, [{ hold: true, holdKind: "staff", epoch: 3 }]);
});

test("stale and duplicate epochs and unusable metadata are ignored", async () => {
  const ctx = setup();
  await joinCall(ctx);
  setMetadata(ctx, '{"v":1,"epoch":5,"hold":"staff"}');
  setMetadata(ctx, '{"v":1,"epoch":4,"hold":null}'); // stale
  setMetadata(ctx, '{"v":1,"epoch":5,"hold":null}'); // duplicate epoch: the contract applies only greater epochs
  assert.equal(ctx.call.holdKind, "staff");
  setMetadata(ctx, "garbage");
  setMetadata(ctx, '{"v":1,"hold":null}'); // no epoch
  setMetadata(ctx, '{"v":2,"epoch":9,"hold":null}'); // unknown version
  assert.equal(ctx.call.holdKind, "staff");
  assert.equal(ctx.call.epoch, 5);
});

test("a metadata event carries each accepted document once: stale, duplicate and unusable ones emit nothing", async () => {
  const ctx = setup();
  const docs = [];
  ctx.call.on("metadata", (doc) => docs.push(doc));
  await joinCall(ctx);
  setMetadata(ctx, '{"v":1,"epoch":5,"hold":"staff"}');
  setMetadata(ctx, '{"v":1,"epoch":4,"hold":null}'); // stale
  setMetadata(ctx, '{"v":1,"epoch":5,"hold":null}'); // duplicate
  setMetadata(ctx, "garbage");
  setMetadata(ctx, '{"v":1,"epoch":6,"hold":null}');
  assert.deepEqual(docs, [
    { v: 1, epoch: 5, hold: "staff" },
    { v: 1, epoch: 6, hold: null },
  ]);
});

test("finish keeps the last metadata: a newer document that arrived without an event is captured on hang up", async () => {
  const ctx = setup();
  const docs = [];
  ctx.call.on("metadata", (doc) => docs.push(doc));
  await joinCall(ctx);
  setMetadata(ctx, '{"v":1,"epoch":3,"hold":null}');
  // The room changes its metadata with no RoomMetadataChanged event before the call ends.
  ctx.room().metadata = '{"v":1,"epoch":4,"hold":null,"end":{"reason":"agent_done"}}';
  await ctx.call.hangUp();
  assert.equal(docs.length, 2);
  assert.equal(docs.at(-1).epoch, 4);
  assert.equal(docs.at(-1).end.reason, "agent_done");
});

test("participant attributes never change hold, even when they say hold", async () => {
  const ctx = setup();
  await joinCall(ctx, "listening");
  const staff = { identity: "guest-1", kind: "standard", attributes: { hold: "true", "acc.hold": "true" } };
  ctx.room().remoteParticipants.set("guest-1", staff);
  ctx.room().emit(EVENTS.ParticipantAttributesChanged, { hold: "true" }, staff);
  ctx.room().emit(EVENTS.ParticipantConnected, staff);
  assert.equal(ctx.call.hold, false);
  assert.equal(ctx.call.state, STATES.AI_LISTENING);
  assert.deepEqual(ctx.seen.hold, []);
});

// ---- audio sink, meters, playback ------------------------------------------------------------

test("remote audio is attached through the caller's sink and removed on unsubscribe", async () => {
  const ctx = setup();
  await joinCall(ctx);
  const element = { removed: 0, remove() { this.removed += 1; } };
  const track = { kind: "audio", sid: "TR_1", attach: () => element, detach: () => [element] };
  ctx.room().emit(EVENTS.TrackSubscribed, track, {}, { kind: "standard" });
  assert.deepEqual(ctx.seen.added, [element]);
  ctx.room().emit(EVENTS.TrackUnsubscribed, track);
  assert.deepEqual(ctx.seen.removed, [element]);
  assert.equal(element.removed, 1);
});

test("an unsubscribe removes the element once; a second unsubscribe and hang up do not remove it again", async () => {
  const ctx = setup();
  await joinCall(ctx);
  const element = { removed: 0, remove() { this.removed += 1; } };
  const track = { kind: "audio", sid: "TR_6", attach: () => element, detach: () => [] };
  ctx.room().emit(EVENTS.TrackSubscribed, track, {}, { kind: "standard" });
  ctx.room().emit(EVENTS.TrackUnsubscribed, track);
  ctx.room().emit(EVENTS.TrackUnsubscribed, track);
  await ctx.call.hangUp();
  assert.equal(element.removed, 1);
  assert.deepEqual(ctx.seen.removed, [element]);
});

test("hang up removes remote audio the SDK no longer reports as attached", async () => {
  const ctx = setup();
  await joinCall(ctx);
  const element = { removed: 0, remove() { this.removed += 1; } };
  // detach() returns [] here, as it does in the SDK after it has detached the track.
  const track = { kind: "audio", sid: "TR_7", attach: () => element, detach: () => [] };
  ctx.room().emit(EVENTS.TrackSubscribed, track, {}, { kind: "standard" });
  await ctx.call.hangUp();
  assert.equal(element.removed, 1);
  assert.deepEqual(ctx.seen.removed, [element]);
});

test("destroy removes remote audio through the sink while the room is still set", async () => {
  const removedWithRoom = [];
  const ctx = setup({
    onAudioElementRemoved: (el) => removedWithRoom.push({ el, roomAlive: ctx.call.room !== null }),
  });
  await joinCall(ctx);
  const element = { removed: 0, remove() { this.removed += 1; } };
  const track = { kind: "audio", sid: "TR_8", attach: () => element, detach: () => [] };
  ctx.room().emit(EVENTS.TrackSubscribed, track, {}, { kind: "standard" });
  ctx.call.destroy();
  assert.equal(element.removed, 1);
  assert.equal(removedWithRoom.length, 1);
  assert.equal(removedWithRoom[0].el, element);
  assert.equal(removedWithRoom[0].roomAlive, true);
  assert.equal(ctx.call.room, null);
});

test("an unrelated track unsubscribing leaves the agent meter running", async () => {
  const ctx = setup();
  await joinCall(ctx);
  const agentTrack = { kind: "audio", sid: "TR_AGENT", mediaStreamTrack: {}, attach: () => ({ remove() {} }), detach: () => [] };
  const guestTrack = { kind: "audio", sid: "TR_GUEST", mediaStreamTrack: {}, attach: () => ({ remove() {} }), detach: () => [] };
  ctx.room().emit(EVENTS.TrackSubscribed, agentTrack, {}, { kind: "agent" });
  ctx.room().emit(EVENTS.TrackSubscribed, guestTrack, {}, { kind: "standard" });
  ctx.room().emit(EVENTS.TrackUnsubscribed, guestTrack);
  ctx.clock.advance(101);
  assert.equal(ctx.seen.levels.length, 3);
  assert.equal(ctx.LK.cleanups, 0);
  ctx.room().emit(EVENTS.TrackUnsubscribed, agentTrack);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(ctx.LK.cleanups, 1);
  ctx.clock.advance(200);
  assert.equal(ctx.seen.levels.length, 3);
});

test("the agent audio track starts a 30 fps level meter with the RMS settings", async () => {
  const ctx = setup();
  await joinCall(ctx);
  const track = { kind: "audio", sid: "TR_2", mediaStreamTrack: {}, attach: () => ({ remove() {} }), detach: () => [] };
  ctx.room().emit(EVENTS.TrackSubscribed, track, {}, { kind: "agent" });
  assert.equal(ctx.LK.analyserCalls.length, 1);
  assert.deepEqual(ctx.LK.analyserCalls[0].options, { fftSize: 32, smoothingTimeConstant: 0, minDecibels: -90, maxDecibels: -10 });
  ctx.clock.advance(101); // three 30 fps frames
  assert.equal(ctx.seen.levels.length, 3);
  assert.equal(ctx.seen.levels[0].key, "remote");
  assert.equal(ctx.seen.levels[0].volume, 1);
});

test("hang up and teardown clean every analyser", async () => {
  const ctx = setup();
  await joinCall(ctx);
  const track = { kind: "audio", sid: "TR_3", mediaStreamTrack: {}, attach: () => ({ remove() {} }), detach: () => [] };
  ctx.room().emit(EVENTS.TrackSubscribed, track, {}, { kind: "agent" });
  await ctx.call.hangUp();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(ctx.LK.cleanups, 1);
  assert.equal(ctx.clock.timers.size, 0);
  assert.equal(ctx.seen.leaves, 1);
});

test("the audio playback event reports whether audio may play", async () => {
  const ctx = setup();
  await joinCall(ctx);
  ctx.room().canPlaybackAudio = false;
  ctx.room().emit(EVENTS.AudioPlaybackStatusChanged);
  assert.deepEqual(ctx.seen.audio.at(-1), { canPlayback: false });
});

// ---- teardown ---------------------------------------------------------------------------------

test("destroy disconnects, clears timers and meters, removes the page-hide listener", async () => {
  const ctx = setup();
  await joinCall(ctx);
  const track = { kind: "audio", sid: "TR_4", mediaStreamTrack: {}, attach: () => ({ remove() {} }), detach: () => [] };
  ctx.room().emit(EVENTS.TrackSubscribed, track, {}, { kind: "agent" });
  assert.equal(ctx.target.listeners.has("pagehide"), true);
  ctx.call.destroy();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(ctx.target.listeners.has("pagehide"), false);
  assert.equal(ctx.clock.timers.size, 0);
  assert.equal(ctx.LK.cleanups, 1);
  assert.ok(ctx.room().calls.some((c) => c[0] === "disconnect"));
  await assert.rejects(() => ctx.call.join(async () => ({ url: "x", token: "y" })), /has ended/);
});

test("page hide disconnects the room and calls the leave hook once", async () => {
  const ctx = setup();
  await joinCall(ctx);
  ctx.target.listeners.get("pagehide")();
  assert.ok(ctx.room().calls.some((c) => c[0] === "disconnect"));
  assert.equal(ctx.seen.leaves, 1);
});

// ---- agent RPC guard --------------------------------------------------------------------------

test("callAgent needs exactly one agent participant", async () => {
  const ctx = setup();
  await joinCall(ctx);
  await assert.rejects(() => ctx.call.callAgent("receptionist.state", {}), /no single agent/);
  ctx.room().remoteParticipants.set("agent-1", fakeAgent("agent-1", "idle"));
  ctx.room().remoteParticipants.set("agent-2", fakeAgent("agent-2", "idle"));
  await assert.rejects(() => ctx.call.callAgent("receptionist.state", {}), /no single agent/);
});

test("callAgent sends the RPC to the single agent and checks the reply shape", async () => {
  const ctx = setup();
  await joinCall(ctx);
  ctx.room().remoteParticipants.set("agent-1", fakeAgent("agent-1", "idle"));
  const reply = await ctx.call.callAgent("receptionist.state", { a: 1 });
  assert.deepEqual(reply, { result: "ok" });
  assert.deepEqual(ctx.room().localParticipant.rpcCalls[0], {
    destinationIdentity: "agent-1",
    method: "receptionist.state",
    payload: '{"a":1}',
  });
  ctx.room().localParticipant.rpcReply = "[]";
  await assert.rejects(() => ctx.call.callAgent("receptionist.state", {}), /malformed reply/);
});

// ---- Frappe and room-token helpers ------------------------------------------------------------

test("frappeCall sends the CSRF header and returns the envelope data", async () => {
  let seen;
  const fetch = async (url, init) => {
    seen = { url, init };
    return { ok: true, json: async () => ({ message: { status: "ok", data: { grant_id: "g1" } } }) };
  };
  const data = await frappeCall({ fetch, csrfToken: "csrf-x", name: "request_grant", body: { ticket_id: "T-1" } });
  assert.deepEqual(data, { grant_id: "g1" });
  assert.match(seen.url, /\/api\/method\/ai_call_center\.api\.handoff\.request_grant$/);
  assert.equal(seen.init.headers["X-Frappe-CSRF-Token"], "csrf-x");
  assert.equal(seen.init.credentials, "same-origin");
});

test("frappeCall gives one generic refusal and a network message", async () => {
  const refused = async () => ({ ok: true, json: async () => ({ message: { status: "refused" } }) });
  await assert.rejects(() => frappeCall({ fetch: refused, csrfToken: "c", name: "x", body: {} }), /not available/);
  const down = async () => {
    throw new Error("offline");
  };
  await assert.rejects(() => frappeCall({ fetch: down, csrfToken: "c", name: "x", body: {} }), /could not be reached/);
});

test("requestRoomToken posts to the route on the base origin with no credentials", async () => {
  let seen;
  const fetch = async (url, init) => {
    seen = { url, init };
    return { ok: true, json: async () => ({ result: "ok", room_token: "rt" }) };
  };
  const reply = await requestRoomToken({
    fetch,
    base: "https://audio.example.invalid/path/ignored",
    handoffToken: "h",
    ticketId: "T-2",
  });
  assert.equal(reply.room_token, "rt");
  assert.equal(seen.url, "https://audio.example.invalid/handoff/room-token");
  assert.equal(seen.init.credentials, "omit");
  assert.deepEqual(JSON.parse(seen.init.body), { handoff_token: "h", ticket_id: "T-2" });
});

// ---- publishOnGrant (Desk panel: connect without publishing) -----------------------------------

function grant(ctx, canPublish) {
  const local = ctx.room().localParticipant;
  local.permissions = { canPublish };
  ctx.room().emit(EVENTS.ParticipantPermissionsChanged, {}, local);
}

test("publishOnGrant: no microphone before the server grant, and the panel reports canPublish false", async () => {
  const ctx = setup({ publishOnGrant: true });
  const permissions = [];
  ctx.call.on("permissions", (p) => permissions.push(p));
  await joinCall(ctx, "listening");
  assert.deepEqual(ctx.room().localParticipant.micCalls, []);
  assert.equal(ctx.room().localParticipant.isMicrophoneEnabled, false);
  assert.deepEqual(permissions, [{ canPublish: false }]);
});

test("publishOnGrant: exactly one publish when the grant arrives", async () => {
  const ctx = setup({ publishOnGrant: true });
  await joinCall(ctx, "listening");
  grant(ctx, true);
  assert.deepEqual(ctx.room().localParticipant.micCalls, [true]);
  assert.equal(ctx.room().localParticipant.isMicrophoneEnabled, true);
});

test("publishOnGrant: a second grant with no revoke in between does not publish again", async () => {
  const ctx = setup({ publishOnGrant: true });
  await joinCall(ctx, "listening");
  grant(ctx, true);
  grant(ctx, true);
  assert.deepEqual(ctx.room().localParticipant.micCalls, [true]);
});

test("publishOnGrant: a grant already in place at connect publishes once, and a later grant does not republish", async () => {
  const ctx = setup({ publishOnGrant: true });
  const original = FakeRoom.prototype.connect;
  FakeRoom.prototype.connect = async function (url, token) {
    this.localParticipant.permissions = { canPublish: true };
    return original.call(this, url, token);
  };
  try {
    await joinCall(ctx, "listening");
  } finally {
    FakeRoom.prototype.connect = original;
  }
  assert.deepEqual(ctx.room().localParticipant.micCalls, [true]);
  grant(ctx, true);
  assert.deepEqual(ctx.room().localParticipant.micCalls, [true]);
});

test("publishOnGrant: a revoke (Hold) followed by a new grant (Resume) publishes the microphone again", async () => {
  const ctx = setup({ publishOnGrant: true });
  await joinCall(ctx, "listening");
  grant(ctx, true);
  grant(ctx, false);
  grant(ctx, true);
  assert.deepEqual(ctx.room().localParticipant.micCalls, [true, true]);
});

test("publishOnGrant: a grant for another participant does nothing", async () => {
  const ctx = setup({ publishOnGrant: true });
  await joinCall(ctx, "listening");
  ctx.room().localParticipant.permissions = { canPublish: true };
  ctx.room().emit(EVENTS.ParticipantPermissionsChanged, {}, fakeAgent("agent-1", "listening"));
  assert.deepEqual(ctx.room().localParticipant.micCalls, []);
});

test("guest default unchanged: without publishOnGrant the microphone is enabled during join, with no grant", async () => {
  const ctx = setup();
  await joinCall(ctx, "listening");
  assert.deepEqual(ctx.room().localParticipant.micCalls, [true]);
  assert.equal(ctx.room().localParticipant.isMicrophoneEnabled, true);
  grant(ctx, true);
  assert.deepEqual(ctx.room().localParticipant.micCalls, [true]);
});

// ---- vendored bundle and licence --------------------------------------------------------------

const sha256 = (path) => createHash("sha256").update(readFileSync(path)).digest("hex");

test("the vendored livekit-client 2.26.2 UMD bundle matches its pinned SHA-256", () => {
  assert.equal(sha256(join(VENDOR_DIR, "livekit-client.umd.js")), "98f28b9999472f45fb933b1ee566fefb6abed399f8154345642fce8de4aa2494");
});

test("the vendored Apache-2.0 licence text matches the upstream LICENSE", () => {
  assert.equal(sha256(join(VENDOR_DIR, "LICENSE-livekit-client")), "09e8a9bcec8067104652c168685ab0931e7868f9c8284b66f5ae6edae5f1130b");
});
