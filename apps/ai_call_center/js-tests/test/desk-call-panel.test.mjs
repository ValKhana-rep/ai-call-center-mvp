// Node tests for the Desk ticket call panel (S2-2, W6; contract acc-receptionist/1). Fake LiveKit namespace,
// fake DOM, fake Frappe call, fake fetch, manual clock and fake timers. No network, no DOM, no Frappe.
// Synthetic data only.
//
// The panel and the call core are loaded the way a classic script tag loads them: a vm context whose
// global is the browser stand-in, so the UMD wrappers set window.AccCall and window.AccDeskCallPanel.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const HERE = dirname(fileURLToPath(import.meta.url));
const PUBLIC_JS = join(HERE, "..", "..", "ai_call_center", "public", "js");
const CALL_JS = join(PUBLIC_JS, "call", "acc-call-core.js");
const PANEL_JS = join(PUBLIC_JS, "desk_call_panel.js");
const HD_TICKET_JS = join(PUBLIC_JS, "hd_ticket_join.js");
const PANEL_CSS = join(PUBLIC_JS, "..", "css", "desk_call_panel.css");
const HANDOFF_PY = join(HERE, "..", "..", "ai_call_center", "handoff.py");
const WORKER_ENDPOINT_PY = join(HERE, "..", "..", "..", "..", "agent", "src", "receptionist", "handoff_endpoint.py");

// The envelope code of a not-live escalation (request_grant answers 409 with it). Read from its source of
// truth, the server class CallNotLive, so this test cannot drift from the server. Fails clearly if it moves.
function serverNotLiveCode() {
  const source = readFileSync(HANDOFF_PY, "utf8");
  const start = source.indexOf("class CallNotLive(");
  if (start < 0) throw new Error("class CallNotLive not found in handoff.py: update this test with the server");
  const next = source.indexOf("\nclass ", start + 1);
  const body = source.slice(start, next < 0 ? undefined : next);
  const match = /\bcode\s*=\s*"([^"]+)"/.exec(body);
  if (!match) throw new Error("class CallNotLive has no code attribute in handoff.py: update this test");
  return match[1];
}
const NOT_LIVE_CODE = serverNotLiveCode();

// One of the worker's own limits (seconds), read from the worker source.
function workerSecondsMs(name) {
  const match = new RegExp(`^${name}: Final = ([0-9.]+)`, "m").exec(readFileSync(WORKER_ENDPOINT_PY, "utf8"));
  if (!match) throw new Error(`${name} not found in handoff_endpoint.py: update this test`);
  return Number(match[1]) * 1000;
}

const CSRF = "synthetic-csrf-token";
const LIVEKIT = "wss://livekit.invalid";
const TICKET = "HD-SYN-0001";
const ROOM_TOKEN_PATH = "/acc-worker/handoff/room-token";
const CALL_ACTION_PATH = "/acc-worker/handoff/call-action";

// The method names are the contract's (desk-methods.md §1-§2), written out so a rename breaks a test.
const P = "ai_call_center.api.call_panel.";
const H = "ai_call_center.api.handoff.";
const M = {
  JOIN_VIEW: `${P}join_view`,
  JOIN_CONFIG: `${P}join_config`,
  ISSUE: `${P}issue_capability`,
  GRANT: `${H}request_grant`,
  RELEASE: `${H}release`,
};

// ---- fake clock and timers ---------------------------------------------------------------------

function makeClock() {
  const clock = {
    t: 0,
    timers: new Map(),
    nextId: 1,
    now: () => clock.t,
    setInterval: (fn, ms) => {
      const id = clock.nextId++;
      clock.timers.set(id, { fn, ms });
      return id;
    },
    clearInterval: (id) => {
      clock.timers.delete(id);
    },
    // Join's wait limits. A separate map, so the poll counts above do not change.
    timeouts: new Map(),
    setTimeout: (fn, ms) => {
      const id = clock.nextId++;
      clock.timeouts.set(id, { fn, at: clock.t + ms });
      return id;
    },
    clearTimeout: (id) => {
      clock.timeouts.delete(id);
    },
  };
  return clock;
}

// ---- fake DOM ------------------------------------------------------------------------------------

class FakeElement {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.attributes = new Map();
    this.listeners = new Map();
    this._text = "";
    this.hidden = false;
    this.disabled = false;
    this.parent = null;
    this.style = {
      values: new Map(),
      setProperty: (name, value) => this.style.values.set(name, value),
    };
    const classes = new Set();
    this.classList = {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      toggle: (c, force) => {
        const on = force === undefined ? !classes.has(c) : Boolean(force);
        if (on) classes.add(c);
        else classes.delete(c);
        return on;
      },
      contains: (c) => classes.has(c),
      values: classes,
    };
  }
  get textContent() {
    return this._text;
  }
  set textContent(value) {
    this._text = String(value);
    for (const child of this.children) child.parent = null;
    this.children = [];
  }
  setAttribute(name, value) {
    this.attributes.set(name, String(value));
  }
  getAttribute(name) {
    return this.attributes.has(name) ? this.attributes.get(name) : null;
  }
  appendChild(child) {
    child.parent = this;
    this.children.push(child);
    return child;
  }
  replaceChildren(...nodes) {
    for (const child of this.children) child.parent = null;
    this.children = [];
    this._text = "";
    for (const node of nodes) this.appendChild(node);
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  async click() {
    const fns = this.listeners.get("click") || [];
    await Promise.all(fns.map((fn) => fn({ type: "click" })));
  }
  // every element in this subtree, depth first
  walk(out = []) {
    out.push(this);
    for (const child of this.children) child.walk(out);
    return out;
  }
  text() {
    return this._text;
  }
}

function fakeDocument() {
  return { createElement: (tag) => new FakeElement(tag) };
}

function byTestId(root, testid) {
  const hit = root.walk().find((node) => node.getAttribute("data-testid") === testid);
  if (!hit) throw new Error(`no element with data-testid ${testid}`);
  return hit;
}

// ---- fake LiveKit ----------------------------------------------------------------------------------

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

class FakeRoom {
  static instances = [];
  constructor(options) {
    this.options = options;
    this.handlers = new Map();
    this.metadata = "";
    this.canPlaybackAudio = true;
    this.remoteParticipants = new Map();
    this.localParticipant = {
      identity: "staff-synthetic",
      name: "Staff",
      kind: "standard",
      isMicrophoneEnabled: false,
      setMicrophoneEnabled: async (on) => {
        this.localParticipant.isMicrophoneEnabled = on;
      },
      performRpc: async () => "{}",
    };
    this.calls = [];
    FakeRoom.instances.push(this);
  }
  on(name, fn) {
    if (!this.handlers.has(name)) this.handlers.set(name, []);
    this.handlers.get(name).push(fn);
    return this;
  }
  emit(name, ...args) {
    for (const fn of this.handlers.get(name) || []) fn(...args);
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

function fakeLK() {
  return {
    setLogLevel() {},
    Room: FakeRoom,
    RoomEvent: EVENTS,
    ParticipantKind: { AGENT: "agent", STANDARD: "standard" },
    Track: { Kind: { Audio: "audio" }, Source: { Microphone: "microphone" } },
  };
}

// ---- load the browser files into a vm context --------------------------------------------------------

function loadScripts(globalExtras) {
  const sandbox = { ...globalExtras };
  vm.createContext(sandbox);
  vm.runInContext(readFileSync(CALL_JS, "utf8"), sandbox, { filename: "acc-call-core.js" });
  vm.runInContext(readFileSync(PANEL_JS, "utf8"), sandbox, { filename: "desk_call_panel.js" });
  return sandbox;
}

// ---- the harness -----------------------------------------------------------------------------------

const DEFAULT_CONFIG = { room_token_path: ROOM_TOKEN_PATH, call_action_path: CALL_ACTION_PATH, livekit_url: LIVEKIT };

function viewData(phase) {
  return {
    ticket_id: TICKET,
    subject: "Synthetic subject",
    status: "open",
    priority: "Medium",
    team: "Synthetic team",
    customer: "",
    display_name: "Synthetic",
    call: { phase, admitted: false, call_key: "acc-call-01SYNTHETIC", n: 1 },
  };
}

function setup(overrides = {}) {
  FakeRoom.instances = [];
  const clock = makeClock();
  const LK = fakeLK();
  const windowListeners = new Map();
  const win = {
    isSecureContext: overrides.isSecureContext === undefined ? true : overrides.isSecureContext,
    addEventListener(type, fn) {
      if (!windowListeners.has(type)) windowListeners.set(type, []);
      windowListeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      windowListeners.set(type, (windowListeners.get(type) || []).filter((f) => f !== fn));
    },
    dispatch(type) {
      for (const fn of [...(windowListeners.get(type) || [])]) fn({ type });
    },
    listenerCount(type) {
      return (windowListeners.get(type) || []).length;
    },
  };

  const sandbox = loadScripts({
    URL,
    performance: { now: clock.now },
    setInterval: clock.setInterval,
    clearInterval: clock.clearInterval,
  });

  // routes: contract method key -> handler returning a boundary envelope
  const routes = {
    JOIN_CONFIG: () => ({ status: "ok", data: DEFAULT_CONFIG }),
    JOIN_VIEW: () => ({ status: "ok", data: viewData("waiting") }),
    GRANT: () => ({ status: "ok", data: { grant_id: "GRANT-1", ticket_id: TICKET, handoff_token: "HANDOFF-SYN-1", expires_at: "2026-12-18T00:05:00Z" } }),
    RELEASE: () => ({ status: "ok", data: { ticket_id: TICKET, released: 1 } }),
    ISSUE: () => ({ status: "ok", data: { capability: "CAP-SYN-1", expires_at: "2026-12-18T00:01:00Z", action: "hold" } }),
    ...(overrides.routes || {}),
  };

  const frappeCalls = [];
  const frappeCall = async (method, args, httpMethod) => {
    frappeCalls.push({ method, args: JSON.parse(JSON.stringify(args ?? null)), httpMethod });
    const key = Object.keys(M).find((k) => M[k] === method);
    if (!key) throw new Error(`unknown method ${method}`);
    return routes[key](args);
  };

  const workerReplies = {
    room: { result: "ok", room_token: "ROOM-TOKEN-SYN" },
    action: { status: 200, body: {} },
    hangToken: false,
    ...(overrides.workerReplies || {}),
  };
  const fetchCalls = [];
  const fetch = async (url, init) => {
    fetchCalls.push({ url, init });
    if (String(url).endsWith(ROOM_TOKEN_PATH)) {
      if (workerReplies.hangToken) return new Promise(() => {});
      if (workerReplies.tokenGate) await workerReplies.tokenGate;
      const reply = workerReplies.room;
      return { ok: reply.result === "ok", status: reply.result === "ok" ? 200 : 409, json: async () => reply };
    }
    if (String(url).endsWith(CALL_ACTION_PATH)) {
      if (workerReplies.actionGate) await workerReplies.actionGate;
      const reply = workerReplies.action;
      return { ok: reply.status === 200, status: reply.status, json: async () => reply.body };
    }
    if (String(url).includes(`/api/method/${M.RELEASE}`)) return { ok: true, status: 200, json: async () => ({}) };
    throw new Error(`unexpected fetch ${url}`);
  };

  const visibility = [];
  const panel = sandbox.AccDeskCallPanel.createDeskCallPanel({
    AccCall: sandbox.AccCall,
    document: fakeDocument(),
    window: win,
    ticketId: TICKET,
    frappeCall,
    csrfToken: () => CSRF,
    fetch,
    now: clock.now,
    setInterval: clock.setInterval,
    clearInterval: clock.clearInterval,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    LK,
    onVisibility: (v) => visibility.push(v),
  });

  return { sandbox, panel, win, LK, clock, frappeCalls, fetchCalls, visibility, routes, workerReplies };
}

const lastRoom = () => FakeRoom.instances[FakeRoom.instances.length - 1];
const flush = () => new Promise((resolve) => setImmediate(resolve));
const callsTo = (ctx, method) => ctx.frappeCalls.filter((c) => c.method === method);
const postsTo = (ctx, path) => ctx.fetchCalls.filter((c) => String(c.url).endsWith(path));

// Writes a room-metadata document (contract room-metadata.md §2) and emits the change event.
function setMeta(ctx, fields) {
  const doc = {
    v: 1,
    epoch: 1,
    call_key: "acc-call-01SYNTHETIC",
    state: "transferred",
    floor: "staff",
    agent_phase: "live",
    hold: null,
    notice: null,
    escalations: { count: 0, max: 2 },
    invite_attempt: null,
    recovery_reason: null,
    grace: [],
    staff_present: true,
    end: null,
    clock: { call_elapsed_ms: 0, hold_elapsed_ms: 0, hold_warn_in_ms: 180000, hold_limit_in_ms: 300000, max_call_in_ms: 872000 },
    ...fields,
  };
  lastRoom().metadata = JSON.stringify(doc);
  lastRoom().emit(EVENTS.RoomMetadataChanged);
}

async function mountWithView(ctx) {
  await ctx.panel.refresh();
  return ctx.panel.element;
}

// Fires every wait limit that has come after moving the clock forward by ms (Join's grant and token waits).
function advance(ctx, ms) {
  ctx.clock.t += ms;
  for (const [id, timer] of [...ctx.clock.timeouts]) {
    if (timer.at > ctx.clock.t) continue;
    ctx.clock.timeouts.delete(id);
    timer.fn();
  }
}

// An answer the test releases by hand: the server or the worker has not answered yet.
function deferred() {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

const grantEnvelope = (grantId) => ({
  status: "ok",
  data: {
    grant_id: grantId,
    ticket_id: TICKET,
    handoff_token: `HANDOFF-${grantId}`,
    expires_at: "2026-12-18T00:05:00Z",
  },
});

// Lets Join run to its end (its awaits are promises only). Used instead of awaiting the click, so a red test
// fails on its assertion rather than hanging.
async function settle() {
  for (let i = 0; i < 10; i++) await flush();
}

// Joins, then gives the room a metadata document (the state the staff panel sees after admission).
async function joinCall(ctx, meta = {}) {
  const root = await mountWithView(ctx);
  await byTestId(root, "acc-call-join").click();
  grantPublish(ctx);
  setMeta(ctx, meta);
  return root;
}

// The server grants publish (T40): LiveKit reports ParticipantPermissionsChanged for the local participant.
function grantPublish(ctx, canPublish = true) {
  const room = lastRoom();
  room.localParticipant.permissions = { canPublish };
  room.emit(EVENTS.ParticipantPermissionsChanged, undefined, room.localParticipant);
}

// The Desk copy after a Hang up that the server did not accept.
const UNCONFIRMED_TEXT = "You left the call. The hang-up was not confirmed: the caller may still be connected, and the AI receptionist takes the caller back.";

// ---- tests: visibility and the view -------------------------------------------------------------------

test("join_view phase none keeps the panel hidden and reports not visible", async () => {
  const ctx = setup({ routes: { JOIN_VIEW: () => ({ status: "ok", data: viewData("none") }) } });
  await ctx.panel.refresh();
  assert.equal(ctx.panel.element.hidden, true);
  assert.deepEqual(ctx.visibility, [false]);
});

test("a waiting call shows the panel with Join only; hold, resume, return, hang up and mute stay hidden", async () => {
  const ctx = setup();
  const root = await mountWithView(ctx);
  assert.equal(root.hidden, false);
  assert.deepEqual(ctx.visibility, [true]);
  assert.equal(byTestId(root, "acc-call-ticket").text(), `${TICKET} · Synthetic subject · open`);
  assert.equal(byTestId(root, "acc-call-join").hidden, false);
  assert.equal(byTestId(root, "acc-call-join").disabled, false);
  for (const id of ["acc-call-hold", "acc-call-resume", "acc-call-return-to-ai", "acc-call-hangup", "acc-call-mute"]) {
    assert.equal(byTestId(root, id).hidden, true, `${id} is hidden before the call`);
  }
  assert.equal(byTestId(root, "acc-call-state").text(), "Not in the call");
  assert.equal(root.getAttribute("data-call-state"), "none");
  assert.equal(root.getAttribute("data-hold"), "none");
});

test("the view and config methods are read with GET, the grant and release with POST, the capability with POST", async () => {
  const ctx = setup();
  const root = await joinCall(ctx, { epoch: 1, state: "transferred" });
  await byTestId(root, "acc-call-hold").click();
  assert.deepEqual(callsTo(ctx, M.JOIN_CONFIG).map((c) => c.httpMethod), ["GET"]);
  assert.deepEqual(callsTo(ctx, M.JOIN_VIEW).map((c) => c.httpMethod), ["GET"]);
  assert.deepEqual(callsTo(ctx, M.JOIN_VIEW)[0].args, { ticket_id: TICKET });
  assert.deepEqual(callsTo(ctx, M.GRANT).map((c) => c.httpMethod), ["POST"]);
  assert.deepEqual(callsTo(ctx, M.ISSUE).map((c) => c.httpMethod), ["POST"]);
  assert.equal(ctx.frappeCalls.some((c) => /handoff\.(join_view|join_config|hold_capability)/.test(c.method)), false, "no old method names");
});

test("config must carry same-origin paths and a wss URL; without it Join is disabled and the notice shows", async () => {
  const ctx = setup({ routes: { JOIN_CONFIG: () => ({ status: "ok", data: { ...DEFAULT_CONFIG, room_token_path: "https://elsewhere.invalid/room" } }) } });
  const root = await mountWithView(ctx);
  assert.equal(byTestId(root, "acc-call-join").disabled, true);
  assert.equal(byTestId(root, "acc-call-unavailable").hidden, false);
  await byTestId(root, "acc-call-join").click();
  assert.equal(callsTo(ctx, M.GRANT).length, 0, "no grant without a usable config");
});

test("the secure-context guard blocks the join with the core message and never asks for a grant", async () => {
  const ctx = setup({ isSecureContext: false });
  const root = await mountWithView(ctx);
  assert.equal(byTestId(root, "acc-call-secure").hidden, false);
  assert.match(byTestId(root, "acc-call-secure").text(), /https:\/\/ or localhost/);
  assert.equal(byTestId(root, "acc-call-join").disabled, true);
  await byTestId(root, "acc-call-join").click();
  assert.equal(callsTo(ctx, M.GRANT).length, 0);
  assert.match(byTestId(root, "acc-call-error").text(), /https:\/\/ or localhost/);
});

// ---- tests: join and the call -------------------------------------------------------------------------

test("join asks for a grant with the call_key and n of the last join_view, exchanges it once for a room token and connects", async () => {
  const ctx = setup();
  const root = await mountWithView(ctx);
  await byTestId(root, "acc-call-join").click();
  assert.deepEqual(callsTo(ctx, M.GRANT)[0].args, { ticket_id: TICKET, call_key: "acc-call-01SYNTHETIC", n: 1 });
  const tokenCall = postsTo(ctx, ROOM_TOKEN_PATH)[0];
  assert.equal(tokenCall.url, ROOM_TOKEN_PATH, "the room token goes to the same-origin path from join_config");
  assert.deepEqual(JSON.parse(tokenCall.init.body), { handoff_token: "HANDOFF-SYN-1", ticket_id: TICKET });
  assert.equal(tokenCall.init.credentials, "omit");
  assert.deepEqual(lastRoom().calls.find((c) => c[0] === "connect"), ["connect", LIVEKIT, "ROOM-TOKEN-SYN"]);
  assert.equal(lastRoom().localParticipant.isMicrophoneEnabled, false, "connected without publishing");
  assert.equal(byTestId(root, "acc-call-state").text(), "Connected");
  assert.equal(byTestId(root, "acc-call-join").hidden, true);
  assert.equal(byTestId(root, "acc-call-mute").hidden, false);
  assert.equal(byTestId(root, "acc-call-hold").hidden, true, "Hold waits for the transferred metadata");
});

test("the timer follows the call clock, is not a live region, and has an accessible name", async () => {
  const ctx = setup();
  const root = await joinCall(ctx);
  ctx.clock.t = 65250;
  for (const timer of [...ctx.clock.timers.values()]) timer.fn();
  const timer = byTestId(root, "acc-call-timer");
  assert.equal(timer.text(), "01:05");
  assert.equal(timer.getAttribute("aria-hidden"), "false");
  assert.equal(timer.getAttribute("aria-label"), "Call time");
  assert.equal(timer.getAttribute("aria-live"), null);
});

test("mute toggles the microphone, the label follows the real state, and it is disabled on hold", async () => {
  const ctx = setup();
  const root = await joinCall(ctx);
  await byTestId(root, "acc-call-mute").click();
  assert.equal(lastRoom().localParticipant.isMicrophoneEnabled, false);
  assert.equal(byTestId(root, "acc-call-mute").text(), "Unmute");
  await byTestId(root, "acc-call-mute").click();
  setMeta(ctx, { epoch: 2, state: "staff_hold", hold: "staff" });
  assert.equal(byTestId(root, "acc-call-mute").disabled, true, "the server revoked the staff microphone on hold");
});

test("a refused grant from the server shows one message and never connects", async () => {
  const ctx = setup({ routes: { GRANT: () => ({ status: "refused", data: null }) } });
  const root = await mountWithView(ctx);
  await byTestId(root, "acc-call-join").click();
  assert.match(byTestId(root, "acc-call-error").text(), /Not available/);
  assert.equal(FakeRoom.instances.length, 0, "no room is created before the server grants the call");
});

test("a refused room token releases the grant and re-enables Join", async () => {
  const ctx = setup({ workerReplies: { room: { result: "refused" } } });
  const root = await mountWithView(ctx);
  await byTestId(root, "acc-call-join").click();
  assert.match(byTestId(root, "acc-call-error").text(), /join failed: .*audio server refused/);
  assert.equal(callsTo(ctx, M.RELEASE).length, 1);
  assert.equal(ctx.panel.grantHeld, false);
  assert.equal(byTestId(root, "acc-call-join").disabled, false);
});

test("Leave before admission: while the room token is pending, Leave releases the grant and never connects", async () => {
  const ctx = setup({ workerReplies: { hangToken: true } });
  const root = await mountWithView(ctx);
  const joining = byTestId(root, "acc-call-join").click();
  await flush();
  assert.equal(byTestId(root, "acc-call-leave").hidden, false, "Leave is offered while the grant is held and connecting");
  await byTestId(root, "acc-call-leave").click();
  // the core cancels the attempt; the pending token request never settles, so the join is not awaited
  assert.equal(callsTo(ctx, M.RELEASE).length, 1, "released exactly once");
  assert.equal(ctx.panel.grantHeld, false);
  assert.equal(lastRoom().calls.some((c) => c[0] === "connect"), false);
  assert.equal(byTestId(root, "acc-call-ended").text(), "You left the call.");
});

// Every room made after this rejects disconnect() and never emits Disconnected.
function rejectDisconnect(ctx) {
  ctx.LK.Room = class extends FakeRoom {
    async disconnect() {
      this.calls.push(["disconnect"]);
      throw new Error("synthetic disconnect failure");
    }
  };
}

test("Leave while disconnect() rejects: the grant is released exactly once and Join is offered again", async () => {
  let sendToken;
  const tokenGate = new Promise((resolve) => (sendToken = resolve));
  const ctx = setup({ workerReplies: { tokenGate } });
  rejectDisconnect(ctx);
  const root = await mountWithView(ctx);
  const joining = byTestId(root, "acc-call-join").click();
  await flush();
  await byTestId(root, "acc-call-leave").click();
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), true);
  assert.equal(callsTo(ctx, M.RELEASE).length, 1);
  // the late token reply ends the cancelled attempt, which disconnects (and rejects) again
  sendToken();
  await joining;
  await flush();
  assert.equal(callsTo(ctx, M.RELEASE).length, 1, "released exactly once");
  assert.equal(ctx.panel.grantHeld, false);
  assert.equal(lastRoom().calls.some((c) => c[0] === "connect"), false);
  assert.equal(byTestId(root, "acc-call-ended").text(), "You left the call.");
  assert.equal(byTestId(root, "acc-call-error").hidden, true);
  assert.equal(byTestId(root, "acc-call-leave").hidden, true);
  assert.equal(byTestId(root, "acc-call-join").hidden, false);
  assert.equal(byTestId(root, "acc-call-join").disabled, false);
});

test("a failed join with a rejecting disconnect() releases the grant and Join works again", async () => {
  const ctx = setup({ workerReplies: { room: { result: "refused" } } });
  rejectDisconnect(ctx);
  const root = await mountWithView(ctx);
  await byTestId(root, "acc-call-join").click();
  await flush();
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), true);
  assert.match(byTestId(root, "acc-call-error").text(), /join failed: .*audio server refused/);
  assert.equal(callsTo(ctx, M.RELEASE).length, 1);
  assert.equal(ctx.panel.grantHeld, false);
  assert.equal(byTestId(root, "acc-call-join").hidden, false);
  assert.equal(byTestId(root, "acc-call-join").disabled, false);
  ctx.workerReplies.room = { result: "ok", room_token: "ROOM-TOKEN-SYN" };
  await byTestId(root, "acc-call-join").click();
  assert.equal(callsTo(ctx, M.GRANT).length, 2);
  assert.equal(FakeRoom.instances.length, 2, "the second join uses a new room");
  assert.equal(lastRoom().calls.some((c) => c[0] === "connect"), true);
  assert.equal(ctx.panel.grantHeld, true);
  assert.equal(byTestId(root, "acc-call-error").hidden, true);
});

// ---- tests: hold, resume and the capability (desk-methods §2, hold-capability §2-§4) ----------------------

test("Hold asks for an epoch-bound capability, posts it to the call action path, and the labels follow room metadata only", async () => {
  const ctx = setup();
  const root = await joinCall(ctx, { epoch: 1, state: "transferred" });
  assert.equal(byTestId(root, "acc-call-hold").hidden, false, "Hold is shown in transferred");
  await byTestId(root, "acc-call-hold").click();
  assert.deepEqual(callsTo(ctx, M.ISSUE)[0].args, { ticket_id: TICKET, action: "hold", epoch: 1 });
  const post = postsTo(ctx, CALL_ACTION_PATH)[0];
  assert.equal(post.init.credentials, "same-origin");
  assert.deepEqual(JSON.parse(post.init.body), { capability: "CAP-SYN-1" });
  // the server accepted, but the panel does not change the labels from its own click
  assert.equal(byTestId(root, "acc-call-hold").hidden, false);
  setMeta(ctx, { epoch: 2, state: "staff_hold", hold: "staff" });
  assert.equal(byTestId(root, "acc-call-hold").hidden, true);
  assert.equal(byTestId(root, "acc-call-resume").hidden, false, "Resume is shown in staff_hold");
  assert.equal(byTestId(root, "acc-call-state").text(), "Caller on hold");
  assert.equal(root.getAttribute("data-hold"), "staff");
  assert.equal(root.getAttribute("data-call-state"), "staff_hold");
  assert.equal(root.getAttribute("data-epoch"), "2");
  assert.equal(root.classList.contains("is-hold"), true);
  await byTestId(root, "acc-call-resume").click();
  assert.deepEqual(callsTo(ctx, M.ISSUE)[1].args, { ticket_id: TICKET, action: "resume", epoch: 2 });
});

test("the capability carries the epoch from room metadata", async () => {
  const ctx = setup();
  const root = await joinCall(ctx, { epoch: 5, state: "transferred" });
  await byTestId(root, "acc-call-hold").click();
  assert.equal(callsTo(ctx, M.ISSUE)[0].args.epoch, 5);
  assert.equal(root.getAttribute("data-epoch"), "5");
});

test("a stale epoch refusal at the call action shows the stale copy and leaves the call up", async () => {
  const ctx = setup({ workerReplies: { action: { status: 409, body: { error: "stale_epoch" } } } });
  const root = await joinCall(ctx, { epoch: 3, state: "transferred" });
  await byTestId(root, "acc-call-hold").click();
  assert.match(byTestId(root, "acc-call-error").text(), /changed just now/);
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), false);
});

test("a refused capability (issue_capability) shows Not available and posts nothing to the worker", async () => {
  const ctx = setup({ routes: { ISSUE: () => ({ status: "refused", data: null }) } });
  const root = await joinCall(ctx, { epoch: 1, state: "transferred" });
  await byTestId(root, "acc-call-hold").click();
  assert.match(byTestId(root, "acc-call-error").text(), /Not available/);
  assert.equal(postsTo(ctx, CALL_ACTION_PATH).length, 0);
  assert.equal(byTestId(root, "acc-call-hold").hidden, false);
  assert.equal(byTestId(root, "acc-call-hold").disabled, false);
});

test("no capability is requested before the room metadata has an epoch", async () => {
  const ctx = setup();
  const root = await mountWithView(ctx);
  await byTestId(root, "acc-call-join").click();
  assert.equal(root.getAttribute("data-epoch"), "0", "no metadata document has been applied");
  assert.equal(byTestId(root, "acc-call-hold").hidden, true, "no metadata yet: Hold is hidden");
  await ctx.panel.refresh();
  assert.equal(callsTo(ctx, M.ISSUE).length, 0);
});

test("Return to AI is separate from Hang up: it posts return_to_ai and leaves only after the server accepts", async () => {
  const ctx = setup();
  const root = await joinCall(ctx, { epoch: 1, state: "transferred" });
  await byTestId(root, "acc-call-return-to-ai").click();
  assert.equal(callsTo(ctx, M.ISSUE)[0].args.action, "return_to_ai");
  assert.equal(byTestId(root, "acc-call-hangup-confirm").hidden, true, "Return to AI needs no hang-up confirmation");
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), true);
  const releases = callsTo(ctx, M.RELEASE);
  assert.equal(releases.length, 1);
  assert.deepEqual(releases[0].args, { ticket_id: TICKET, grant_id: "GRANT-1" });
  assert.equal(byTestId(root, "acc-call-ended").text(), "You left the call.");
});

test("a refused Return to AI keeps the staff member connected and holds the grant", async () => {
  const ctx = setup({ workerReplies: { action: { status: 409, body: { error: "action_not_allowed" } } } });
  const root = await joinCall(ctx, { epoch: 1, state: "transferred" });
  await byTestId(root, "acc-call-return-to-ai").click();
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), false);
  assert.equal(callsTo(ctx, M.RELEASE).length, 0);
  assert.equal(ctx.panel.grantHeld, true);
  assert.match(byTestId(root, "acc-call-error").text(), /not available now/);
});

test("Hang up opens an in-panel confirmation; No changes nothing; Yes posts hang_up, disconnects and releases once", async () => {
  const ctx = setup();
  const root = await joinCall(ctx, { epoch: 1, state: "transferred" });
  const dialog = byTestId(root, "acc-call-hangup-confirm");
  assert.equal(dialog.getAttribute("role"), "alertdialog");
  await byTestId(root, "acc-call-hangup").click();
  assert.equal(dialog.hidden, false, "the confirmation is shown");
  assert.equal(callsTo(ctx, M.ISSUE).length, 0, "nothing is requested before confirming");
  await byTestId(root, "acc-call-hangup-confirm-no").click();
  assert.equal(dialog.hidden, true);
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), false);
  await byTestId(root, "acc-call-hangup").click();
  await byTestId(root, "acc-call-hangup-confirm-yes").click();
  assert.equal(dialog.hidden, true);
  assert.equal(callsTo(ctx, M.ISSUE)[0].args.action, "hang_up");
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), true);
  assert.equal(callsTo(ctx, M.RELEASE).length, 1);
  assert.equal(ctx.panel.grantHeld, false);
});

test("Hang up still ends the staff side when the server refuses the hang_up capability", async () => {
  const ctx = setup({ routes: { ISSUE: () => ({ status: "refused", data: null }) } });
  const root = await joinCall(ctx, { epoch: 1, state: "transferred" });
  await byTestId(root, "acc-call-hangup").click();
  await byTestId(root, "acc-call-hangup-confirm-yes").click();
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), true);
  assert.equal(byTestId(root, "acc-call-ended").text(), UNCONFIRMED_TEXT);
});

test("the hold timer shows the hold elapsed and the time left before the AI takes the call back", async () => {
  const ctx = setup();
  const root = await joinCall(ctx);
  ctx.clock.t = 0;
  setMeta(ctx, { epoch: 2, state: "staff_hold", hold: "staff", clock: { call_elapsed_ms: 60000, hold_elapsed_ms: 60000, hold_warn_in_ms: 120000, hold_limit_in_ms: 300000, max_call_in_ms: 872000 } });
  assert.equal(byTestId(root, "acc-call-hold-timer").hidden, false);
  ctx.clock.t = 5000;
  for (const timer of [...ctx.clock.timers.values()]) timer.fn();
  assert.equal(byTestId(root, "acc-call-hold-timer").text(), "On hold 01:05 · AI takes the call back in 03:55");
});

test("notices come from fixed Desk copy keyed by the metadata notice, and the notice is a status region", async () => {
  const ctx = setup();
  const root = await joinCall(ctx, { epoch: 1, state: "transferred" });
  setMeta(ctx, { epoch: 2, state: "staff_hold", hold: "staff", notice: "hold_soft_warning" });
  const notice = byTestId(root, "acc-call-notice");
  assert.equal(notice.text(), "The caller has been on hold for 3 minutes.");
  assert.equal(notice.getAttribute("role"), "status");
  setMeta(ctx, { epoch: 3, state: "staff_hold", hold: "staff", notice: "<img src=x onerror=alert(1)>" });
  assert.equal(notice.text(), "Caller on hold.", "an unknown notice key never shows server text");
});

// ---- tests: the warning before the call limit ----------------------------------------------------------

const LIMIT_TEXT = "This call will end soon. Offer the caller a callback.";
const limitText = (root) => byTestId(root, "acc-call-limit-warning").text();
const limitClock = (maxCallInMs) => ({ call_elapsed_ms: 0, hold_elapsed_ms: 0, hold_warn_in_ms: 180000, hold_limit_in_ms: 300000, max_call_in_ms: maxCallInMs });

// Moves the clock to t and runs every interval once (the core's call timer then re-renders the panel).
function tickAt(ctx, t) {
  ctx.clock.t = t;
  for (const timer of [...ctx.clock.timers.values()]) timer.fn();
}

// Records every text written to a node from now on: a live region is announced again when it is written again.
function recordWrites(node) {
  const writes = [];
  Object.defineProperty(node, "textContent", {
    configurable: true,
    get: () => node._text,
    set: (value) => {
      writes.push(String(value));
      node._text = String(value);
    },
  });
  return writes;
}

test("the call limit warning appears two minutes before the end, in a status region", async () => {
  const ctx = setup();
  const root = await joinCall(ctx, { epoch: 1, clock: limitClock(300000) });
  assert.equal(byTestId(root, "acc-call-limit-warning").getAttribute("role"), "status");
  assert.equal(limitText(root), "");
  tickAt(ctx, 179000);
  assert.equal(limitText(root), "", "more than two minutes are left");
  tickAt(ctx, 180000);
  assert.equal(limitText(root), LIMIT_TEXT);
});

test("the call limit warning is written once: ticks, holds, metadata updates and a missing limit do not write it again", async () => {
  const ctx = setup();
  const root = await joinCall(ctx, { epoch: 1, clock: limitClock(130000) });
  const writes = recordWrites(byTestId(root, "acc-call-limit-warning"));
  tickAt(ctx, 10000);
  tickAt(ctx, 11000);
  setMeta(ctx, { epoch: 2, state: "staff_hold", hold: "staff", clock: limitClock(118000) });
  tickAt(ctx, 12000);
  setMeta(ctx, { epoch: 3, state: "transferred", clock: limitClock(null) });
  tickAt(ctx, 13000);
  await ctx.panel.ping();
  assert.deepEqual(writes, [LIMIT_TEXT]);
  assert.equal(limitText(root), LIMIT_TEXT, "it stays readable until the call ends");
});

test("staff who join with less than two minutes left see the call limit warning at once, also on hold", async () => {
  const late = setup();
  assert.equal(limitText(await joinCall(late, { epoch: 7, clock: limitClock(45000) })), LIMIT_TEXT);
  const onHold = setup();
  const root = await joinCall(onHold, { epoch: 7, state: "staff_hold", hold: "staff", clock: limitClock(45000) });
  assert.equal(limitText(root), LIMIT_TEXT);
});

test("no call limit warning when the limit is missing, null or not a number", async () => {
  const withoutLimit = limitClock(0);
  delete withoutLimit.max_call_in_ms;
  for (const clock of [limitClock(null), withoutLimit, limitClock("60000"), limitClock(false), null]) {
    const ctx = setup();
    const root = await joinCall(ctx, { epoch: 1, clock });
    tickAt(ctx, 900000);
    assert.equal(limitText(root), "", JSON.stringify(clock));
  }
});

test("no call limit warning before the admission", async () => {
  const ctx = setup();
  const root = await joinCall(ctx, { epoch: 1, state: "staff_admitting", clock: limitClock(60000) });
  tickAt(ctx, 1000);
  assert.equal(limitText(root), "");
  setMeta(ctx, { epoch: 2, state: "transferred", clock: limitClock(59000) });
  assert.equal(limitText(root), LIMIT_TEXT);
});

test("the call limit warning goes away with the call, and the next Join starts without it", async () => {
  const ctx = setup();
  const root = await joinCall(ctx, { epoch: 1, clock: limitClock(100000) });
  assert.equal(limitText(root), LIMIT_TEXT);
  lastRoom().emit(EVENTS.Disconnected, "server");
  assert.equal(limitText(root), "");
  await settle();
  ctx.clock.t = 290000;
  await byTestId(root, "acc-call-join").click();
  await settle();
  assert.equal(limitText(root), "", "nothing is known about the new call yet");
  // The same epoch number as the first call: the first call's clock must not be used for this one.
  setMeta(ctx, { epoch: 1, clock: limitClock(600000) });
  tickAt(ctx, 291000);
  assert.equal(limitText(root), "");
  tickAt(ctx, 770000);
  assert.equal(limitText(root), LIMIT_TEXT, "the next call gets its own warning");
});

test("the call limit warning keeps the earliest end: a later or missing limit does not move or erase it", async () => {
  // A document that is read late (after a lost connection) counts its own age as time still left.
  for (const later of [limitClock(300000), limitClock(null)]) {
    const ctx = setup();
    const root = await joinCall(ctx, { epoch: 1, clock: limitClock(300000) });
    tickAt(ctx, 100000);
    setMeta(ctx, { epoch: 2, clock: later });
    tickAt(ctx, 179000);
    assert.equal(limitText(root), "", "more than two minutes are left");
    tickAt(ctx, 180000);
    assert.equal(limitText(root), LIMIT_TEXT, JSON.stringify(later));
  }
});

test("a new Join starts with no metadata of the last call and no end time from it", async () => {
  let grants = 0;
  const gate = deferred();
  const ctx = setup({
    routes: {
      GRANT: async () => {
        grants += 1;
        if (grants === 2) await gate.promise;
        return grantEnvelope(`GRANT-${grants}`);
      },
    },
  });
  const root = await joinCall(ctx, { epoch: 1, clock: limitClock(300000) });
  const panel = byTestId(root, "acc-call-panel");
  lastRoom().emit(EVENTS.Disconnected, "server");
  await settle();
  const joining = byTestId(root, "acc-call-join").click();
  await settle();
  assert.equal(panel.getAttribute("data-call-state"), "none", "while the new grant is awaited");
  gate.resolve();
  await joining;
  await settle();
  // The same epoch number as the first call, and no limit: the first call's end is not this call's end.
  setMeta(ctx, { epoch: 1, clock: limitClock(null) });
  tickAt(ctx, 290000);
  assert.equal(limitText(root), "");
});

// ---- tests: state attributes and the DOM contract ------------------------------------------------------

test("the DOM contract attributes and live regions are present", async () => {
  const ctx = setup();
  const root = await mountWithView(ctx);
  assert.equal(byTestId(root, "acc-call-state").getAttribute("aria-live"), "polite");
  assert.equal(byTestId(root, "acc-call-ended").getAttribute("aria-live"), "assertive");
  assert.equal(byTestId(root, "acc-call-notice").getAttribute("role"), "status");
  assert.equal(byTestId(root, "acc-call-voice").getAttribute("aria-hidden"), "true");
  assert.equal(byTestId(root, "acc-call-timer").getAttribute("aria-hidden"), "false");
  for (const attr of ["data-call-state", "data-floor", "data-hold", "data-epoch"]) {
    assert.notEqual(root.getAttribute(attr), null, `${attr} is set on the panel root`);
  }
});

test("data-floor and data-call-state follow the metadata document", async () => {
  const ctx = setup();
  const root = await joinCall(ctx, { epoch: 4, state: "transferred", floor: "staff" });
  assert.equal(root.getAttribute("data-call-state"), "transferred");
  assert.equal(root.getAttribute("data-floor"), "staff");
  assert.equal(root.getAttribute("data-hold"), "none");
  assert.equal(root.getAttribute("data-epoch"), "4");
});

test("the agent is shown by role, never by a name it sends", async () => {
  const ctx = setup();
  const root = await joinCall(ctx);
  lastRoom().remoteParticipants.set("agent-x", { identity: "agent-x", name: "<img src=x onerror=alert(1)>", kind: "agent", isMicrophoneEnabled: true, attributes: {} });
  lastRoom().emit(EVENTS.ParticipantConnected);
  const items = byTestId(root, "acc-call-participants").walk().filter((n) => n.tagName === "li").map((n) => n.text());
  assert.ok(items.some((t) => t.startsWith("AI receptionist")));
  assert.ok(items.every((t) => !t.includes("<img")), "participant names are text, never markup");
});

test("audio the browser blocked shows Enable audio, and the click unlocks it", async () => {
  const ctx = setup();
  const root = await joinCall(ctx);
  lastRoom().canPlaybackAudio = false;
  lastRoom().emit(EVENTS.AudioPlaybackStatusChanged);
  assert.equal(byTestId(root, "acc-call-start-audio").hidden, false);
  await byTestId(root, "acc-call-start-audio").click();
  assert.equal(lastRoom().calls.some((c) => c[0] === "startAudio"), true);
});

test("a remote drop ends the call locally, shows the assertive end message and releases the grant", async () => {
  const ctx = setup();
  const root = await joinCall(ctx);
  lastRoom().emit(EVENTS.Disconnected, "server");
  assert.equal(callsTo(ctx, M.RELEASE).length, 1);
  assert.equal(byTestId(root, "acc-call-state").text(), "Call ended");
  assert.equal(byTestId(root, "acc-call-ended").text(), "Call ended.");
  assert.equal(byTestId(root, "acc-call-join").hidden, false, "a new join is offered while the call is still waiting");
});

test("pagehide releases the grant with a keepalive fetch that carries the CSRF header and no body secrets", async () => {
  const ctx = setup();
  await joinCall(ctx, { epoch: 1, state: "transferred" });
  ctx.win.dispatch("pagehide");
  const keepalive = ctx.fetchCalls.filter((c) => c.init && c.init.keepalive === true);
  assert.equal(keepalive.length, 1, "released exactly once");
  assert.equal(keepalive[0].url, `/api/method/${M.RELEASE}`);
  assert.equal(keepalive[0].init.headers["X-Frappe-CSRF-Token"], CSRF);
  assert.deepEqual(JSON.parse(keepalive[0].init.body), { ticket_id: TICKET, grant_id: "GRANT-1" });
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), true);
});

test("destroy hangs up, releases the grant once, and removes the pagehide listeners it added", async () => {
  const ctx = setup();
  await joinCall(ctx, { epoch: 1, state: "transferred" });
  assert.ok(ctx.win.listenerCount("pagehide") >= 1, "the panel and the core listen for pagehide while in a call");
  ctx.panel.destroy();
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), true);
  assert.equal(callsTo(ctx, M.RELEASE).length, 1);
  assert.equal(ctx.win.listenerCount("pagehide"), 0, "no pagehide listener is left behind");
  ctx.win.dispatch("pagehide");
  assert.equal(ctx.fetchCalls.filter((c) => c.init && c.init.keepalive === true).length, 0, "no keepalive after destroy");
  ctx.panel.destroy();
  assert.equal(callsTo(ctx, M.RELEASE).length, 1);
});

test("every data-testid hook is present after mount and follows the acc-call- prefix", async () => {
  const ctx = setup();
  const root = await mountWithView(ctx);
  const present = new Set(root.walk().map((n) => n.getAttribute("data-testid")).filter(Boolean));
  for (const testid of Object.values(ctx.panel.TESTID)) {
    assert.ok(present.has(testid), `missing ${testid}`);
    assert.match(testid, /^acc-call-/, `${testid} follows the prefix`);
  }
});

test("a missing call core makes the panel fail loudly without a room", () => {
  const sandbox = loadScripts({ URL, performance: { now: () => 0 }, setInterval, clearInterval });
  const panel = sandbox.AccDeskCallPanel.createDeskCallPanel({
    AccCall: sandbox.AccCall,
    document: fakeDocument(),
    window: { isSecureContext: true, addEventListener() {}, removeEventListener() {} },
    ticketId: TICKET,
    frappeCall: async () => ({ status: "ok", data: null }),
    csrfToken: () => CSRF,
    fetch: async () => ({ ok: false, json: async () => ({}) }),
    LK: undefined,
  });
  assert.match(panel.element.children.find((c) => c.getAttribute("data-testid") === "acc-call-error").text(), /audio library did not load/);
});

test("the panel source uses textContent only and no inline HTML sinks", () => {
  const source = readFileSync(PANEL_JS, "utf8");
  assert.equal(/innerHTML|outerHTML|insertAdjacentHTML|document\.write/.test(source), false);
});

test("the stylesheet uses the acc-call state id and turns off motion for reduced-motion users", () => {
  const css = readFileSync(PANEL_CSS, "utf8");
  assert.match(css, /@media \(prefers-reduced-motion: reduce\)/);
  assert.match(css, /\.acc-desk-call-panel\.is-speaking/);
  assert.match(css, /data-testid="acc-call-state"/);
  assert.equal(css.includes("desk-call-state"), false);
  const source = readFileSync(HD_TICKET_JS, "utf8");
  assert.match(source, /\/assets\/ai_call_center\/css\/desk_call_panel\.css/);
});

// ---- tests: S2-2 contract follow-ups (dom-contract.md §3, notifications.md §2, desk-methods.md §2) -------------

test("publish: connected without publishing, a grant that lacks canPublish keeps the microphone off, the grant turns it on once", async () => {
  const ctx = setup();
  const root = await mountWithView(ctx);
  await byTestId(root, "acc-call-join").click();
  assert.equal(lastRoom().localParticipant.isMicrophoneEnabled, false);
  assert.equal(byTestId(root, "acc-call-mute").disabled, true, "Mute waits for the publish grant");
  grantPublish(ctx, false);
  await flush();
  assert.equal(lastRoom().localParticipant.isMicrophoneEnabled, false);
  assert.equal(byTestId(root, "acc-call-mute").disabled, true);
  grantPublish(ctx, true);
  await flush();
  assert.equal(lastRoom().localParticipant.isMicrophoneEnabled, true);
  assert.equal(byTestId(root, "acc-call-mute").disabled, false);
  await byTestId(root, "acc-call-mute").click();
  assert.equal(lastRoom().localParticipant.isMicrophoneEnabled, false, "the user can mute after the grant");
  grantPublish(ctx, true);
  await flush();
  assert.equal(lastRoom().localParticipant.isMicrophoneEnabled, false, "a repeated grant does not publish again");
});

test("publish: a Hold revoke unpublishes the track and the Resume grant publishes the microphone again", async () => {
  const ctx = setup();
  const root = await mountWithView(ctx);
  await byTestId(root, "acc-call-join").click();
  const local = lastRoom().localParticipant;
  const micCalls = [];
  const original = local.setMicrophoneEnabled.bind(local);
  local.setMicrophoneEnabled = async (on) => {
    micCalls.push(on);
    return original(on);
  };
  grantPublish(ctx, true);
  await flush();
  assert.deepEqual(micCalls, [true], "the first grant publishes the microphone");
  grantPublish(ctx, false);
  await flush();
  assert.deepEqual(micCalls, [true], "a revoke does not touch the microphone");
  grantPublish(ctx, true);
  await flush();
  assert.deepEqual(micCalls, [true, true], "the Resume grant publishes the microphone a second time");
  assert.equal(local.isMicrophoneEnabled, true);
  assert.equal(byTestId(root, "acc-call-mute").disabled, false);
});

test("preparing: Join is shown disabled with the preparing copy, join_view is re-read every 2 s for at most 30 s, then the poll stops", async () => {
  const ctx = setup({ routes: { JOIN_VIEW: () => ({ status: "ok", data: viewData("preparing") }) } });
  const root = await mountWithView(ctx);
  assert.equal(byTestId(root, "acc-call-join").hidden, false);
  assert.equal(byTestId(root, "acc-call-join").disabled, true);
  assert.equal(byTestId(root, "acc-call-notice").text(), "Preparing the call...");
  assert.equal(callsTo(ctx, M.JOIN_VIEW).length, 1);
  for (let t = 2000; t <= 30000; t += 2000) {
    ctx.clock.t = t;
    for (const timer of [...ctx.clock.timers.values()]) timer.fn();
  }
  assert.equal(callsTo(ctx, M.JOIN_VIEW).length, 15, "one read at mount and one every 2 s from 2 s to 28 s");
  assert.equal(ctx.clock.timers.size, 0, "no poll timer is left after the 30 s window");
});

test("preparing then waiting: the next re-read enables Join and stops the poll", async () => {
  let phase = "preparing";
  const ctx = setup({ routes: { JOIN_VIEW: () => ({ status: "ok", data: viewData(phase) }) } });
  const root = await mountWithView(ctx);
  phase = "waiting";
  ctx.clock.t = 2000;
  for (const timer of [...ctx.clock.timers.values()]) timer.fn();
  await flush();
  assert.equal(byTestId(root, "acc-call-join").disabled, false);
  assert.equal(ctx.clock.timers.size, 0, "the poll stops once the escalation is waiting");
});

test("the realtime ping re-reads join_view at once, so a waiting escalation enables Join without waiting for the poll", async () => {
  let phase = "preparing";
  const ctx = setup({ routes: { JOIN_VIEW: () => ({ status: "ok", data: viewData(phase) }) } });
  const root = await mountWithView(ctx);
  phase = "waiting";
  ctx.panel.ping();
  await flush();
  assert.equal(byTestId(root, "acc-call-join").disabled, false);
  assert.equal(callsTo(ctx, M.JOIN_VIEW).length, 2);
});

test("a 409 conflict (the not-live refusal) from request_grant shows no error, creates no room, keeps Join disabled while preparing and re-reads join_view", async () => {
  let phase = "waiting";
  const conflict = () => {
    throw Object.assign(new Error("conflict"), { responseJSON: { message: { status: "conflict", code: NOT_LIVE_CODE } } });
  };
  const ctx = setup({ routes: { JOIN_VIEW: () => ({ status: "ok", data: viewData(phase) }), GRANT: conflict } });
  const root = await mountWithView(ctx);
  phase = "preparing";
  await byTestId(root, "acc-call-join").click();
  assert.equal(callsTo(ctx, M.GRANT).length, 1);
  assert.equal(FakeRoom.instances.length, 0, "no room is created");
  assert.equal(callsTo(ctx, M.JOIN_VIEW).length, 2, "join_view is re-read once");
  assert.equal(byTestId(root, "acc-call-join").disabled, true);
  assert.equal(byTestId(root, "acc-call-error").hidden, true);
  assert.equal(ctx.clock.timers.size, 1, "the preparing re-read starts");
});

test("a refused room token releases the grant and re-reads join_view", async () => {
  const ctx = setup({ workerReplies: { room: { result: "refused" } } });
  const root = await mountWithView(ctx);
  await byTestId(root, "acc-call-join").click();
  assert.equal(callsTo(ctx, M.RELEASE).length, 1);
  assert.equal(callsTo(ctx, M.JOIN_VIEW).length, 2, "join_view is re-read after the refused token");
  assert.equal(byTestId(root, "acc-call-join").disabled, false, "the server still says waiting, so Join is enabled again");
});

// ---- tests: Join's refusals and its wait limits ------------------------------------------------------------

const { WAIT_MS } = loadScripts({}).AccDeskCallPanel;
const RELAY_TEXT_RE = /audio server refused or did not answer/;

test("a conflict from a step after the grant is not the quiet refusal: the error is shown and the grant is released", async () => {
  const ctx = setup();
  ctx.LK.Room = class extends FakeRoom {
    async connect() {
      throw Object.assign(new Error("synthetic connect failure"), { code: NOT_LIVE_CODE });
    }
  };
  const root = await mountWithView(ctx);
  await byTestId(root, "acc-call-join").click();
  assert.match(byTestId(root, "acc-call-error").text(), /join failed: /);
  assert.equal(callsTo(ctx, M.RELEASE).length, 1);
});

test("no answer to request_grant: the wait ends at its limit with an error, nothing is released, join_view is re-read and Join is usable again", async () => {
  const never = deferred();
  const ctx = setup({ routes: { GRANT: () => never.promise } });
  const root = await mountWithView(ctx);
  const click = byTestId(root, "acc-call-join").click();
  assert.equal(byTestId(root, "acc-call-join").disabled, true, "Join is busy while the grant is awaited");
  advance(ctx, WAIT_MS.grant - 1);
  await settle();
  assert.equal(byTestId(root, "acc-call-error").hidden, true, "no error before the limit");
  advance(ctx, 1);
  await click;
  assert.match(byTestId(root, "acc-call-error").text(), /join failed: .*could not be reached/);
  assert.equal(callsTo(ctx, M.RELEASE).length, 0, "no grant was held");
  assert.equal(callsTo(ctx, M.JOIN_VIEW).length, 2, "join_view is re-read");
  assert.equal(FakeRoom.instances.length, 0, "no room is created");
  assert.equal(postsTo(ctx, ROOM_TOKEN_PATH).length, 0, "no room token is asked for");
  assert.equal(byTestId(root, "acc-call-join").disabled, false, "busy is cleared");
});

test("a grant that arrives after the limit is released by its own id and never puts staff in the call", async () => {
  const late = deferred();
  const ctx = setup({ routes: { GRANT: () => late.promise } });
  const root = await mountWithView(ctx);
  const click = byTestId(root, "acc-call-join").click();
  advance(ctx, WAIT_MS.grant);
  await click;
  late.resolve(grantEnvelope("GRANT-1"));
  await settle();
  assert.deepEqual(callsTo(ctx, M.RELEASE).map((c) => c.args.grant_id), ["GRANT-1"]);
  assert.equal(postsTo(ctx, ROOM_TOKEN_PATH).length, 0, "no room token is asked for");
  assert.equal(FakeRoom.instances.length, 0, "no room is created");
  assert.equal(ctx.panel.grantHeld, false);
});

test("a late grant after a second Join releases only the late grant and keeps the newer one", async () => {
  const late = deferred();
  let grants = 0;
  const ctx = setup({
    routes: {
      GRANT: () => {
        grants += 1;
        return grants === 1 ? late.promise : grantEnvelope("GRANT-2");
      },
    },
  });
  const root = await mountWithView(ctx);
  const first = byTestId(root, "acc-call-join").click();
  advance(ctx, WAIT_MS.grant);
  await first;
  await byTestId(root, "acc-call-join").click();
  assert.equal(ctx.panel.grantHeld, true, "the second Join holds GRANT-2");
  late.resolve(grantEnvelope("GRANT-1"));
  await settle();
  const released = callsTo(ctx, M.RELEASE).map((c) => c.args.grant_id);
  assert.deepEqual(released, ["GRANT-1"], "only the late grant is released");
  assert.equal(ctx.panel.grantHeld, true, "the newer grant is still held");
  assert.equal(postsTo(ctx, ROOM_TOKEN_PATH).length, 1, "only the second Join asks for a room token");
});

test("no answer to the room token: the wait ends at its limit, the grant is released, join_view is re-read and Join is usable again", async () => {
  const gate = deferred();
  const ctx = setup();
  ctx.workerReplies.tokenGate = gate.promise;
  const root = await mountWithView(ctx);
  const click = byTestId(root, "acc-call-join").click();
  await settle();
  assert.equal(postsTo(ctx, ROOM_TOKEN_PATH).length, 1, "the room token is asked for");
  advance(ctx, WAIT_MS.roomToken);
  await click;
  assert.match(byTestId(root, "acc-call-error").text(), RELAY_TEXT_RE);
  assert.equal(callsTo(ctx, M.RELEASE).length, 1, "the grant is released");
  assert.equal(callsTo(ctx, M.JOIN_VIEW).length, 2, "join_view is re-read");
  assert.equal(byTestId(root, "acc-call-join").disabled, false, "busy is cleared");
});

test("a room token that arrives after the limit never connects", async () => {
  const gate = deferred();
  const ctx = setup();
  ctx.workerReplies.tokenGate = gate.promise;
  const root = await mountWithView(ctx);
  const click = byTestId(root, "acc-call-join").click();
  await settle();
  advance(ctx, WAIT_MS.roomToken);
  await click;
  gate.resolve();
  await settle();
  assert.equal(postsTo(ctx, ROOM_TOKEN_PATH).length, 1);
  assert.equal(lastRoom().calls.some((c) => c[0] === "connect"), false, "the late token is never connected");
  assert.equal(byTestId(root, "acc-call-error").hidden, false, "the error from the limit stays");
});

test("leave during the room-token wait: the late token does not connect, the grant is released once, no error and Join is usable again", async () => {
  const gate = deferred();
  const ctx = setup();
  ctx.workerReplies.tokenGate = gate.promise;
  const root = await mountWithView(ctx);
  const click = byTestId(root, "acc-call-join").click();
  await settle();
  await byTestId(root, "acc-call-leave").click();
  await click;
  gate.resolve();
  await settle();
  assert.equal(lastRoom().calls.some((c) => c[0] === "connect"), false, "the late token does not connect");
  assert.equal(callsTo(ctx, M.RELEASE).length, 1, "the grant is released once");
  assert.equal(byTestId(root, "acc-call-error").hidden, true, "leaving shows no error");
  assert.equal(byTestId(root, "acc-call-join").disabled, false, "busy is cleared");
});

test("destroy during the room-token wait: the late token does not connect", async () => {
  const gate = deferred();
  const ctx = setup();
  ctx.workerReplies.tokenGate = gate.promise;
  const root = await mountWithView(ctx);
  const click = byTestId(root, "acc-call-join").click();
  await settle();
  ctx.panel.destroy();
  await click;
  gate.resolve();
  await settle();
  assert.equal(lastRoom().calls.some((c) => c[0] === "connect"), false, "the late token does not connect");
});

test("destroy during the grant wait: the late grant is released by its id and no room is created", async () => {
  const late = deferred();
  const ctx = setup({ routes: { GRANT: () => late.promise } });
  const root = await mountWithView(ctx);
  const click = byTestId(root, "acc-call-join").click();
  ctx.panel.destroy();
  await click;
  late.resolve(grantEnvelope("GRANT-1"));
  await settle();
  assert.deepEqual(callsTo(ctx, M.RELEASE).map((c) => c.args.grant_id), ["GRANT-1"]);
  assert.equal(FakeRoom.instances.length, 0, "no room is created");
  assert.equal(postsTo(ctx, ROOM_TOKEN_PATH).length, 0, "no room token is asked for");
});

test("the wait limits are named constants above the worker's own routing deadline, so a slow honest answer is not refused", () => {
  assert.ok(WAIT_MS && Number.isFinite(WAIT_MS.grant), "WAIT_MS.grant is exported");
  assert.ok(WAIT_MS && Number.isFinite(WAIT_MS.roomToken), "WAIT_MS.roomToken is exported");
  assert.ok(WAIT_MS.roomToken > workerSecondsMs("READ_TIMEOUT") + workerSecondsMs("ROUTE_DEADLINE"), "the room-token limit exceeds the worker's own limits");
});

test("the relay text never tells staff to request the call again, and says the call may have gone back to the AI", async () => {
  const ctx = setup({ workerReplies: { room: { result: "refused" } } });
  const root = await mountWithView(ctx);
  await byTestId(root, "acc-call-join").click();
  const text = byTestId(root, "acc-call-error").text();
  assert.match(text, /may have gone back to the AI receptionist/);
  assert.doesNotMatch(text, /request the call again/i);
});

test("a refused call action does not say that the call went back to the AI, because staff are still in the call", async () => {
  const ctx = setup();
  const root = await joinCall(ctx, { epoch: 1, state: "transferred" });
  ctx.workerReplies.action = { status: 500, body: {} };
  await byTestId(root, "acc-call-hold").click();
  const text = byTestId(root, "acc-call-error").text();
  assert.match(text, /refused or did not answer/);
  assert.doesNotMatch(text, /gone back to the AI|request the call again/i);
});

test("after a limit Join is usable again even when the release and the join_view re-read get no answer either", async () => {
  for (const step of ["grant", "roomToken"]) {
    const never = deferred();
    let views = 0;
    const routes = {
      JOIN_VIEW: () => (++views === 1 ? { status: "ok", data: viewData("waiting") } : never.promise),
      RELEASE: () => never.promise,
    };
    if (step === "grant") routes.GRANT = () => never.promise;
    const ctx = setup({ routes });
    if (step === "roomToken") ctx.workerReplies.tokenGate = never.promise;
    const root = await mountWithView(ctx);
    byTestId(root, "acc-call-join").click();
    await settle();
    advance(ctx, WAIT_MS[step]);
    await settle();
    assert.equal(byTestId(root, "acc-call-error").hidden, false, `${step}: the error is shown`);
    assert.equal(byTestId(root, "acc-call-join").disabled, false, `${step}: Join is not busy`);
    assert.equal(callsTo(ctx, M.JOIN_VIEW).length, 2, `${step}: join_view is re-read`);
    assert.equal(callsTo(ctx, M.RELEASE).length, step === "roomToken" ? 1 : 0, `${step}: a held grant is released`);
  }
});

test("an answered refusal does not leave Join busy when the follow-up calls get no answer", async () => {
  const never = deferred();
  let views = 0;
  const routes = {
    JOIN_VIEW: () => (++views === 1 ? { status: "ok", data: viewData("waiting") } : never.promise),
    RELEASE: () => never.promise,
  };
  const ctx = setup({ routes, workerReplies: { room: { result: "refused" } } });
  const root = await mountWithView(ctx);
  byTestId(root, "acc-call-join").click();
  await settle();
  advance(ctx, WAIT_MS.followUp);
  await settle();
  advance(ctx, WAIT_MS.followUp);
  await settle();
  assert.equal(byTestId(root, "acc-call-join").disabled, false, "Join is not busy");
});

test("the quiet conflict path does not leave Join busy when its join_view re-read gets no answer", async () => {
  const never = deferred();
  let views = 0;
  const routes = {
    JOIN_VIEW: () => (++views === 1 ? { status: "ok", data: viewData("waiting") } : never.promise),
    GRANT: () => {
      throw Object.assign(new Error("conflict"), { responseJSON: { message: { status: "conflict", code: NOT_LIVE_CODE } } });
    },
  };
  const ctx = setup({ routes });
  const root = await mountWithView(ctx);
  byTestId(root, "acc-call-join").click();
  await settle();
  assert.equal(byTestId(root, "acc-call-join").disabled, true, "Join waits for the re-read");
  advance(ctx, WAIT_MS.followUp);
  await settle();
  assert.equal(byTestId(root, "acc-call-join").disabled, false, "Join is not busy after the limit");
  assert.equal(byTestId(root, "acc-call-error").hidden, true, "the path stays quiet");
});

const lastShown = (ctx) => ctx.visibility[ctx.visibility.length - 1];
const REFUSED_VIEW = { status: "refused", data: null };

test("a join_view answer from before a second Join never hides the section, during that Join or in the live call", async () => {
  for (const when of ["during the grant wait", "in the live call"]) {
    const oldView = deferred();
    const secondGrant = deferred();
    let views = 0;
    let grants = 0;
    const ctx = setup({
      routes: {
        JOIN_VIEW: () => (++views === 2 ? oldView.promise : { status: "ok", data: viewData("waiting") }),
        GRANT: () => (++grants === 1 ? deferred().promise : secondGrant.promise),
      },
    });
    const root = await mountWithView(ctx);
    const first = byTestId(root, "acc-call-join").click();
    advance(ctx, WAIT_MS.grant);
    await first;
    const second = byTestId(root, "acc-call-join").click();
    await settle();
    if (when === "during the grant wait") {
      oldView.resolve(REFUSED_VIEW);
      await settle();
      assert.equal(root.hidden, false, `${when}: the panel is shown`);
      assert.equal(lastShown(ctx), true, `${when}: the section is shown`);
    }
    secondGrant.resolve(grantEnvelope("GRANT-2"));
    await second;
    oldView.resolve(REFUSED_VIEW);
    await settle();
    assert.equal(ctx.panel.inCall, true);
    assert.equal(root.hidden, false, `${when}: the panel is shown in the call`);
    assert.equal(lastShown(ctx), true, `${when}: the section is shown in the call`);
  }
});

test("Leave stays visible when a ping's join_view re-read fails while the room token is awaited", async () => {
  const gate = deferred();
  let views = 0;
  const ctx = setup({ routes: { JOIN_VIEW: () => (++views === 1 ? { status: "ok", data: viewData("waiting") } : REFUSED_VIEW) } });
  ctx.workerReplies.tokenGate = gate.promise;
  const root = await mountWithView(ctx);
  const click = byTestId(root, "acc-call-join").click();
  await settle();
  await ctx.panel.ping();
  await settle();
  assert.equal(root.hidden, false);
  assert.equal(lastShown(ctx), true);
  assert.equal(byTestId(root, "acc-call-leave").hidden, false, "Leave is visible");
  gate.resolve();
  await click;
  assert.equal(lastShown(ctx), true, "still shown in the live call");
});

test("a ping's failed re-read while the grant is awaited hides nothing, and the live call shows the section", async () => {
  const grant = deferred();
  let views = 0;
  const ctx = setup({
    routes: { JOIN_VIEW: () => (++views === 1 ? { status: "ok", data: viewData("waiting") } : REFUSED_VIEW), GRANT: () => grant.promise },
  });
  const root = await mountWithView(ctx);
  const click = byTestId(root, "acc-call-join").click();
  await ctx.panel.ping();
  await settle();
  assert.equal(root.hidden, false);
  assert.equal(lastShown(ctx), true);
  grant.resolve(grantEnvelope("GRANT-1"));
  await click;
  assert.equal(ctx.panel.inCall, true);
  assert.equal(root.hidden, false);
  assert.equal(lastShown(ctx), true);
});

test("after a refused Join whose re-read shows no call, the panel and the section hide", async () => {
  let views = 0;
  const ctx = setup({
    routes: { JOIN_VIEW: () => (++views === 1 ? { status: "ok", data: viewData("waiting") } : REFUSED_VIEW) },
    workerReplies: { room: { result: "refused" } },
  });
  const root = await mountWithView(ctx);
  await byTestId(root, "acc-call-join").click();
  assert.equal(root.hidden, true, "the server no longer shows a call");
  assert.equal(lastShown(ctx), false, "the section follows");
});

test("a refused grant re-reads join_view, so Join is not left enabled for a call that is gone", async () => {
  // A ping's "no call" answer is dropped because a Join has started since; the refusal must read the view again.
  const pinged = deferred();
  let views = 0;
  const ctx = setup({
    routes: {
      JOIN_VIEW: () => {
        views += 1;
        if (views === 1) return { status: "ok", data: viewData("waiting") };
        return views === 2 ? pinged.promise : REFUSED_VIEW;
      },
      GRANT: () => ({ status: "refused", code: "not_found", data: null }),
    },
  });
  const root = await mountWithView(ctx);
  const ping = ctx.panel.ping();
  const click = byTestId(root, "acc-call-join").click();
  pinged.resolve(REFUSED_VIEW);
  await ping;
  await click;
  await settle();
  assert.equal(root.hidden, true, "the panel hides");
  assert.equal(lastShown(ctx), false, "the section hides");
});

test("a call action that gets no answer does not keep the section shown after the call ended", async () => {
  const never = deferred();
  let views = 0;
  const ctx = setup({
    routes: { JOIN_VIEW: () => (++views === 1 ? { status: "ok", data: viewData("waiting") } : REFUSED_VIEW), ISSUE: () => never.promise },
  });
  const root = await joinCall(ctx, { epoch: 1, state: "transferred" });
  byTestId(root, "acc-call-hold").click();
  await settle();
  lastRoom().emit(ctx.LK.RoomEvent.Disconnected);
  await ctx.panel.ping();
  await settle();
  assert.equal(ctx.panel.inCall, false);
  assert.equal(lastShown(ctx), false, "the section hides");
});

test("an old join_view answer is not applied during a second Join, also when that Join then fails", async () => {
  const oldView = deferred();
  const secondGrant = deferred();
  const never = deferred();
  let views = 0;
  let grants = 0;
  const ctx = setup({
    routes: {
      JOIN_VIEW: () => {
        views += 1;
        if (views === 1) return { status: "ok", data: viewData("waiting") };
        return views === 2 ? oldView.promise : never.promise;
      },
      GRANT: () => (++grants === 1 ? never.promise : secondGrant.promise),
    },
  });
  const root = await mountWithView(ctx);
  const first = byTestId(root, "acc-call-join").click();
  advance(ctx, WAIT_MS.grant);
  await first;
  const second = byTestId(root, "acc-call-join").click();
  oldView.resolve(REFUSED_VIEW);
  await settle();
  advance(ctx, WAIT_MS.grant);
  await second;
  assert.equal(byTestId(root, "acc-call-join").hidden, false, "the old answer did not remove the call");
  assert.equal(root.hidden, false);
});

test("connected but not admitted yet: Leave is visible and works, Hang up is hidden; after admission it is the other way round", async () => {
  const connect = async () => {
    const ctx = setup();
    const root = await mountWithView(ctx);
    await byTestId(root, "acc-call-join").click();
    await settle();
    return { ctx, root };
  };
  const shows = (root, leave, hangUp, when) => {
    assert.equal(byTestId(root, "acc-call-leave").hidden, !leave, `${when}: Leave`);
    assert.equal(byTestId(root, "acc-call-hangup").hidden, !hangUp, `${when}: Hang up`);
  };

  const { ctx, root } = await connect();
  assert.equal(ctx.panel.inCall, true);
  assert.equal(root.hidden, false);
  shows(root, true, false, "no metadata");
  setMeta(ctx, { epoch: 1, state: "staff_admitting" });
  shows(root, true, false, "staff_admitting");
  setMeta(ctx, { epoch: 2, state: "transferred" });
  shows(root, false, true, "transferred");
  setMeta(ctx, { epoch: 3, state: "staff_hold", hold: { kind: "staff" } });
  shows(root, false, true, "staff_hold");
  let epoch = 3;
  for (const state of ["returned_to_ai", "ai_recovery", "ended"]) {
    epoch += 1;
    setMeta(ctx, { epoch, state });
    shows(root, true, false, `${state} while still connected`);
  }

  const other = await connect();
  await byTestId(other.root, "acc-call-leave").click();
  await settle();
  assert.equal(other.ctx.panel.inCall, false, "Leave hangs up");
  assert.equal(callsTo(other.ctx, M.RELEASE).length, 1, "the grant is released once");
  assert.equal(other.ctx.panel.grantHeld, false);
  assert.equal(byTestId(other.root, "acc-call-ended").text(), "You left the call.");
});

test("two reads inside one Join: an older waiting answer that lands after a newer no-call answer is not used", async () => {
  const pinged = deferred();
  const grant = deferred();
  let views = 0;
  const ctx = setup({
    routes: {
      JOIN_VIEW: () => {
        views += 1;
        if (views === 1) return { status: "ok", data: viewData("waiting") };
        return views === 2 ? pinged.promise : REFUSED_VIEW;
      },
      GRANT: () => grant.promise,
    },
  });
  const root = await mountWithView(ctx);
  const click = byTestId(root, "acc-call-join").click();
  const ping = ctx.panel.ping(); // read 2, asked during the Join
  grant.resolve({ status: "refused", code: "not_found", data: null });
  await click; // read 3 answered: no call
  assert.equal(root.hidden, true);
  pinged.resolve({ status: "ok", data: viewData("waiting") });
  await ping;
  await settle();
  assert.equal(root.hidden, true, "the older answer does not bring the call back");
  assert.equal(byTestId(root, "acc-call-join").hidden, true, "Join stays unavailable");
  assert.equal(lastShown(ctx), false);
});

test("a slow read is still used when newer reads have been asked but not answered", async () => {
  const slow = deferred();
  const never = deferred();
  let views = 0;
  const ctx = setup({ routes: { JOIN_VIEW: () => (++views === 1 ? REFUSED_VIEW : views === 2 ? slow.promise : never.promise) } });
  const root = await mountWithView(ctx);
  ctx.panel.ping();
  ctx.panel.ping();
  slow.resolve({ status: "ok", data: viewData("waiting") });
  await settle();
  assert.equal(byTestId(root, "acc-call-join").hidden, false, "the slow answer is applied");
});

test("a Leave that is still disconnecting never touches the next Join: its grant, its controls and its text", async () => {
  const hangingUp = deferred();
  let grants = 0;
  const ctx = setup({ routes: { GRANT: () => grantEnvelope(`GRANT-${(grants += 1)}`) } });
  let rooms = 0;
  ctx.LK.Room = class extends FakeRoom {
    constructor(...args) {
      super(...args);
      rooms += 1;
      this.slow = rooms === 1; // only the first room's disconnect is slow
    }
    async disconnect() {
      if (this.slow) await hangingUp.promise;
      return super.disconnect();
    }
  };
  const root = await mountWithView(ctx);
  await byTestId(root, "acc-call-join").click();
  await settle();
  const leaving = byTestId(root, "acc-call-leave").click();
  await settle();
  assert.deepEqual(callsTo(ctx, M.RELEASE).map((c) => c.args.grant_id), ["GRANT-1"], "the left call's grant is released at once");
  await byTestId(root, "acc-call-join").click();
  await settle();
  assert.equal(ctx.panel.inCall, true, "the second call is connected");
  hangingUp.resolve();
  await leaving;
  await settle();
  assert.deepEqual(callsTo(ctx, M.RELEASE).map((c) => c.args.grant_id), ["GRANT-1"], "the second grant is kept");
  assert.equal(ctx.panel.grantHeld, true);
  assert.equal(byTestId(root, "acc-call-leave").hidden, false, "Leave is offered in the second call");
  assert.equal(byTestId(root, "acc-call-ended").text(), "", "no end text in the second call");
});

// ---- tests: call actions with no answer -------------------------------------------------------------------

const ACTION_CASES = [
  { name: "Hold", button: "acc-call-hold", state: "transferred" },
  { name: "Resume", button: "acc-call-resume", state: "staff_hold" },
  { name: "Return to AI", button: "acc-call-return-to-ai", state: "transferred" },
];
const inState = (state) => ({ epoch: 1, state, ...(state === "staff_hold" ? { hold: { kind: "staff" } } : {}) });
// A new object each time: the panel clears the capability after use.
const capability = () => ({ status: "ok", data: { capability: "CAP-LATE", expires_at: "2026-12-18T00:01:00Z", action: "hold" } });
async function clickHangUp(root) {
  await byTestId(root, "acc-call-hangup").click();
  return byTestId(root, "acc-call-hangup-confirm-yes").click();
}

test("a call action with no answer ends at one limit: a message, the buttons work again, staff stay in the call, no retry", async () => {
  for (const step of ["capability", "worker"]) {
    for (const c of ACTION_CASES) {
      const when = `${c.name}, no answer from the ${step}`;
      const gate = deferred();
      const ctx = setup(step === "capability" ? { routes: { ISSUE: () => gate.promise } } : {});
      if (step === "worker") ctx.workerReplies.actionGate = gate.promise;
      const root = await joinCall(ctx, inState(c.state));
      byTestId(root, c.button).click();
      await settle();
      assert.equal(byTestId(root, "acc-call-hangup").disabled, true, `${when}: busy`);
      advance(ctx, WAIT_MS.action);
      await settle();
      assert.equal(byTestId(root, "acc-call-hangup").disabled, false, `${when}: Hang up works again`);
      assert.equal(byTestId(root, c.button).disabled, false, `${when}: the button works again`);
      assert.match(byTestId(root, "acc-call-error").text(), /did not answer/, when);
      const posts = postsTo(ctx, CALL_ACTION_PATH).length;
      // The late answer: nothing is sent to the worker, no message, no state change.
      const text = byTestId(root, "acc-call-error").text();
      gate.resolve(capability());
      await settle();
      assert.equal(postsTo(ctx, CALL_ACTION_PATH).length, posts, `${when}: a late capability is not used`);
      assert.equal(byTestId(root, "acc-call-error").text(), text, `${when}: no new message`);
      assert.equal(ctx.panel.inCall, true, `${when}: still in the call`);
      assert.equal(ctx.panel.grantHeld, true, when);
      assert.equal(callsTo(ctx, M.ISSUE).length, 1, `${when}: no retry`);
    }
  }
});

test("the limit covers the capability and the worker request together", async () => {
  const capabilityGate = deferred();
  const ctx = setup({ routes: { ISSUE: () => capabilityGate.promise } });
  ctx.workerReplies.actionGate = deferred().promise;
  const root = await joinCall(ctx, inState("transferred"));
  byTestId(root, "acc-call-hold").click();
  await settle();
  advance(ctx, WAIT_MS.action - 1);
  capabilityGate.resolve(capability());
  await settle();
  assert.equal(postsTo(ctx, CALL_ACTION_PATH).length, 1);
  advance(ctx, 1);
  await settle();
  assert.equal(byTestId(root, "acc-call-hold").disabled, false);
});

test("Hang up that is not confirmed (no answer, or no server) leaves locally once and says that the caller may still be connected", async () => {
  const cases = {
    "no answer": { ISSUE: () => deferred().promise },
    "server unreachable": { ISSUE: () => Promise.reject(new Error("offline")) },
  };
  for (const [when, routes] of Object.entries(cases)) {
    const ctx = setup({ routes });
    const root = await joinCall(ctx, inState("transferred"));
    const click = clickHangUp(root);
    await settle();
    advance(ctx, WAIT_MS.action);
    await click;
    assert.equal(ctx.panel.inCall, false, `${when}: staff have left`);
    assert.equal(lastRoom().calls.filter((c) => c[0] === "disconnect").length, 1, `${when}: one disconnect`);
    assert.equal(callsTo(ctx, M.RELEASE).length, 1, `${when}: one release`);
    const text = byTestId(root, "acc-call-ended").text();
    assert.match(text, /You left the call/, when);
    assert.match(text, /caller may still be connected/, when);
  }
});

test("an unconfirmed Hang up never says that the call ended, also while the disconnect is still running", async () => {
  const disconnecting = deferred();
  const ctx = setup({ routes: { ISSUE: () => Promise.reject(new Error("offline")) } });
  ctx.LK.Room = class extends FakeRoom {
    async disconnect() {
      await disconnecting.promise;
      return super.disconnect();
    }
  };
  const root = await joinCall(ctx, inState("transferred"));
  const click = clickHangUp(root);
  await settle();
  const ended = () => byTestId(root, "acc-call-ended").text();
  assert.doesNotMatch(ended(), /Call ended/, "while disconnecting");
  assert.match(ended(), /caller may still be connected/, "while disconnecting");
  disconnecting.resolve();
  await click;
  assert.match(ended(), /caller may still be connected/);
});

test("Hang up with no clear answer from the worker is unconfirmed too: a failed request, or a 500", async () => {
  for (const when of ["failed request", "500"]) {
    const ctx = setup();
    const root = await joinCall(ctx, inState("transferred"));
    if (when === "500") ctx.workerReplies.action = { status: 500, body: {} };
    else ctx.workerReplies.actionGate = Promise.reject(new Error("offline"));
    await clickHangUp(root);
    assert.equal(ctx.panel.inCall, false, when);
    assert.match(byTestId(root, "acc-call-ended").text(), /caller may still be connected/, when);
  }
});

test("a Hang up that is refused says that it was not confirmed and that the caller may still be connected (P-312)", async () => {
  const cases = {
    "the worker refuses: stale epoch": (ctx) => { ctx.workerReplies.action = { status: 409, body: { error: "stale_epoch" } }; },
    "the worker refuses: not allowed": (ctx) => { ctx.workerReplies.action = { status: 409, body: { error: "action_not_allowed" } }; },
    "the server refuses the capability": (ctx) => { ctx.refuseIssue = true; },
  };
  for (const [when, refuse] of Object.entries(cases)) {
    const ctx = setup({ routes: { ISSUE: () => (ctx.refuseIssue ? { status: "refused", data: null } : capability()) } });
    const root = await joinCall(ctx, inState("transferred"));
    refuse(ctx);
    await clickHangUp(root);
    assert.equal(ctx.panel.inCall, false, `${when}: staff have left`);
    assert.equal(byTestId(root, "acc-call-ended").text(), UNCONFIRMED_TEXT, when);
  }
});

test("a connection that drops while a Hang up is pending says that it was not confirmed, also while the release has no answer (P-311)", async () => {
  for (const state of ["transferred", "staff_hold"]) {
    const ctx = setup({ routes: { ISSUE: () => deferred().promise, RELEASE: () => deferred().promise } });
    const root = await joinCall(ctx, inState(state));
    clickHangUp(root);
    await settle();
    lastRoom().emit(EVENTS.Disconnected, "server");
    await settle();
    assert.equal(ctx.panel.inCall, false, state);
    assert.equal(byTestId(root, "acc-call-ended").text(), UNCONFIRMED_TEXT, state);
  }
});

test("a Hang up that worked says only that staff left, also when the room closes before the answer arrives", async () => {
  const accepted = setup();
  const acceptedRoot = await joinCall(accepted, inState("transferred"));
  await clickHangUp(acceptedRoot);
  assert.equal(byTestId(acceptedRoot, "acc-call-ended").text(), "You left the call.", "accepted");

  // The worker ends the call for everyone and removes the staff member (T53); its answer is still on the way.
  const ctx = setup();
  ctx.workerReplies.actionGate = deferred().promise;
  const root = await joinCall(ctx, inState("transferred"));
  clickHangUp(root);
  await settle();
  setMeta(ctx, { epoch: 2, state: "ended", end: { reason: "staff_hangup", by: "staff" } });
  lastRoom().emit(EVENTS.Disconnected, "server");
  await settle();
  assert.equal(byTestId(root, "acc-call-ended").text(), "You left the call.", "the last state is ended");
});

test("a late answer of an old call's action never touches a newer Join", async () => {
  for (const action of ["hang up", "return to AI"]) {
    const late = deferred();
    let issues = 0;
    let grants = 0;
    const ctx = setup({
      routes: { ISSUE: () => (++issues === 1 ? late.promise : capability()), GRANT: () => grantEnvelope(`GRANT-${(grants += 1)}`) },
    });
    const root = await joinCall(ctx, inState("transferred"));
    const click = action === "hang up" ? clickHangUp(root) : byTestId(root, "acc-call-return-to-ai").click();
    await settle();
    // The call ends from the other side while the action is pending: Join is usable at once.
    lastRoom().emit(EVENTS.Disconnected, "server");
    await settle();
    await byTestId(root, "acc-call-join").click();
    await settle();
    assert.equal(ctx.panel.inCall, true, `${action}: the second call is connected`);
    const released = callsTo(ctx, M.RELEASE).length;
    const posts = postsTo(ctx, CALL_ACTION_PATH).length;
    late.resolve(capability());
    advance(ctx, WAIT_MS.action);
    await click;
    await settle();
    assert.equal(ctx.panel.inCall, true, `${action}: still in the second call`);
    assert.equal(ctx.panel.grantHeld, true, action);
    assert.equal(callsTo(ctx, M.RELEASE).length, released, `${action}: the second grant is kept`);
    assert.equal(postsTo(ctx, CALL_ACTION_PATH).length, posts, `${action}: nothing is sent for the old call`);
    assert.equal(byTestId(root, "acc-call-error").hidden, true, `${action}: no message in the new call`);
    assert.equal(byTestId(root, "acc-call-ended").text(), "", action);
  }
});

test("one action at a time: the hang-up confirmation cannot start a second one while an action is pending", async () => {
  const ctx = setup({ routes: { ISSUE: () => deferred().promise } });
  const root = await joinCall(ctx, inState("transferred"));
  await byTestId(root, "acc-call-hangup").click();
  byTestId(root, "acc-call-return-to-ai").click();
  await settle();
  assert.equal(byTestId(root, "acc-call-hangup-confirm-yes").disabled, true);
  advance(ctx, WAIT_MS.action);
  await settle();
  assert.equal(byTestId(root, "acc-call-hangup-confirm-yes").disabled, false);
});

test("no wait timer is left running after a join, a leave or a destroy", async () => {
  const ctx = setup();
  const root = await joinCall(ctx, { epoch: 1, state: "transferred" });
  assert.equal(ctx.clock.timeouts.size, 0, "after a successful join");
  assert.equal(byTestId(root, "acc-call-error").hidden, true);
  const gate = deferred();
  const left = setup();
  left.workerReplies.tokenGate = gate.promise;
  const leftRoot = await mountWithView(left);
  const leaving = byTestId(leftRoot, "acc-call-join").click();
  await settle();
  await byTestId(leftRoot, "acc-call-leave").click();
  await leaving;
  assert.equal(left.clock.timeouts.size, 0, "after a leave");
  const other = setup();
  other.workerReplies.tokenGate = gate.promise;
  const otherRoot = await mountWithView(other);
  const click = byTestId(otherRoot, "acc-call-join").click();
  await settle();
  assert.equal(other.clock.timeouts.size, 1, "the token wait has its limit");
  other.panel.destroy();
  await click;
  assert.equal(other.clock.timeouts.size, 0, "after a destroy");
});

test("Resume right after Hold is valid: Resume is enabled on the hold metadata and posts resume with the new epoch", async () => {
  const ctx = setup();
  const root = await joinCall(ctx, { epoch: 1, state: "transferred" });
  await byTestId(root, "acc-call-hold").click();
  setMeta(ctx, { epoch: 2, state: "staff_hold", hold: "staff" });
  const resume = byTestId(root, "acc-call-resume");
  assert.equal(resume.hidden, false);
  assert.equal(resume.disabled, false);
  await resume.click();
  assert.deepEqual(callsTo(ctx, M.ISSUE)[1].args, { ticket_id: TICKET, action: "resume", epoch: 2 });
  assert.equal(postsTo(ctx, CALL_ACTION_PATH).length, 2);
});

// ---- tests: the Desk bootstrap (hd_ticket_join.js) -----------------------------------------------------

test("the Desk bootstrap uses frappe.call with the GET or POST type, the Desk CSRF token and no HTML sinks", () => {
  const source = readFileSync(HD_TICKET_JS, "utf8");
  assert.equal(/innerHTML|outerHTML|insertAdjacentHTML/.test(source), false);
  assert.match(source, /frappe\.call\(/);
  assert.match(source, /type: type \|\| "POST"/);
  assert.match(source, /silent: true/, "expected 404 and 403 replies must not show Frappe's red msgprint");
  assert.match(source, /frappe\.csrf_token/);
  assert.match(source, /warm_transfer/);
  assert.equal(/confirmAction/.test(source), false, "the unused confirmAction helper is removed");
});

test("the Desk bootstrap pings the mounted panel on the form realtime event acc_call_state", () => {
  const source = readFileSync(HD_TICKET_JS, "utf8");
  assert.match(source, /frappe\.realtime\.on\("acc_call_state"/);
  assert.match(source, /active\.panelState\.panel\.ping\(\)/);
});

test("the Desk bootstrap keeps the section visibility in the hide-control toggle, never a hidden flag", () => {
  const source = readFileSync(HD_TICKET_JS, "utf8");
  assert.match(source, /add_section\("", SECTION_LABEL, "custom", false\)/);
  assert.equal(/add_section\([^)]*, true\)/.test(source), false, "hidden=true is never passed");
  assert.match(source, /toggleClass\("hide-control", !visible\)/);
});

test("the Desk bootstrap guards SPA navigation away from a live call with frappe.router, a confirmation and destroy", () => {
  const source = readFileSync(HD_TICKET_JS, "utf8");
  assert.match(source, /frappe\.router\.on\("change", onRouteChange\)/);
  assert.match(source, /frappe\.confirm\(\s*LEAVE_TEXT/);
  assert.match(source, /destroyPanel\(current\.panelState\)/);
  assert.match(source, /if \(!panel\.inCall\)/);
  assert.match(source, /frappe\.set_route\("Form", "HD Ticket", current\.name\)/);
});

test("the hang-up confirmation uses the copy named in dom-contract.md section 3", () => {
  const source = readFileSync(new URL("../../ai_call_center/public/js/desk_call_panel.js", import.meta.url), "utf8");
  assert.match(source, /hangUpConfirm: "End the call for the guest\? The AI receptionist does not take the call back\."/);
  assert.equal(/for everyone/.test(source), false);
});
