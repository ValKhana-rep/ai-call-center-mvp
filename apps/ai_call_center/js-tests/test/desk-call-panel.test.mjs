// Node tests for the Desk ticket call panel (S2-2, W6). Fake LiveKit namespace, fake DOM, fake Frappe call,
// fake fetch, manual clock and fake timers. No network, no DOM, no Frappe. Synthetic data only.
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

const CSRF = "synthetic-csrf-token";
const ENDPOINT = "https://worker.invalid";
const LIVEKIT = "wss://livekit.invalid";
const TICKET = "HD-SYN-0001";
const METHOD = "ai_call_center.api.handoff.";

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
  append(...nodes) {
    for (const node of nodes) this.appendChild(node);
  }
  replaceChildren(...nodes) {
    for (const child of this.children) child.parent = null;
    this.children = [];
    this._text = "";
    for (const node of nodes) this.appendChild(node);
  }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this);
    this.parent = null;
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
    dispatch(type) {
      for (const fn of windowListeners.get(type) || []) fn({ type });
    },
  };
  const timers = clock;

  const sandbox = loadScripts({
    URL,
    performance: { now: clock.now },
    setInterval: clock.setInterval,
    clearInterval: clock.clearInterval,
  });

  // routes: method name (after the prefix) -> handler returning a boundary envelope or throwing
  const routes = {
    join_config: () => ({ status: "ok", data: { endpoint: ENDPOINT, livekit_url: LIVEKIT } }),
    join_view: () => ({ status: "ok", data: { ticket_id: TICKET, subject: "Synthetic subject", status: "transferred", priority: "Medium", team: "Synthetic team", customer: "", helpdesk_url: "/helpdesk/tickets/x", display_name: "Synthetic" } }),
    request_grant: () => ({ status: "ok", data: { grant_id: "GRANT-1", ticket_id: TICKET, handoff_token: "HANDOFF-SYN-1", expires_at: "2026-12-18T00:05:00Z" } }),
    release: () => ({ status: "ok", data: { ticket_id: TICKET, released: 1 } }),
    hold_capability: () => ({ status: "ok", data: { capability: "CAP-SYN-1" } }),
    ...(overrides.routes || {}),
  };

  const frappeCalls = [];
  const frappeCall = async (method, args) => {
    frappeCalls.push({ method, args: JSON.parse(JSON.stringify(args ?? null)) });
    const name = method.slice(METHOD.length);
    const handler = routes[name];
    if (!handler) throw new Error(`no route ${name}`);
    return handler(args);
  };

  const workerReplies = { room: { result: "ok", room_token: "ROOM-TOKEN-SYN" }, hold: { result: "ok" }, ...(overrides.workerReplies || {}) };
  const fetchCalls = [];
  const fetch = async (url, init) => {
    fetchCalls.push({ url, init });
    if (String(url).endsWith("/handoff/room-token")) {
      if (workerReplies.roomFails) throw new Error("network");
      return { ok: workerReplies.room.result === "ok", json: async () => workerReplies.room };
    }
    if (String(url).endsWith("/handoff/hold")) {
      const reply = workerReplies.hold;
      if (reply === "network") throw new Error("network");
      return { ok: reply.result === "ok", json: async () => reply };
    }
    if (String(url).includes(`${METHOD}release`)) return { ok: true, json: async () => ({}) };
    throw new Error(`unexpected fetch ${url}`);
  };

  const confirmAnswers = overrides.confirmAnswers || [];
  const confirms = [];
  const confirm = async (text) => {
    confirms.push(text);
    return confirmAnswers.length ? confirmAnswers.shift() : false;
  };

  const visibility = [];
  const panelModule = sandbox.AccDeskCallPanel;
  const panel = panelModule.createDeskCallPanel({
    AccCall: sandbox.AccCall,
    document: fakeDocument(),
    window: win,
    ticketId: TICKET,
    frappeCall,
    csrfToken: () => CSRF,
    fetch,
    confirm,
    LK,
    onVisibility: (v) => visibility.push(v),
  });

  return { sandbox, panel, win, LK, timers, clock, frappeCalls, fetchCalls, confirms, visibility, routes, workerReplies };
}

const lastRoom = () => FakeRoom.instances[FakeRoom.instances.length - 1];

async function mountWithView(ctx) {
  await ctx.panel.refresh();
  return ctx.panel.element;
}

async function joinCall(ctx) {
  const root = await mountWithView(ctx);
  await byTestId(root, "desk-call-join").click();
  return root;
}

// ---- tests -----------------------------------------------------------------------------------------

test("the panel stays hidden and reports not visible when the server shows no live call", async () => {
  const ctx = setup({ routes: { join_view: () => ({ status: "refused", data: null }) } });
  await ctx.panel.refresh();
  assert.equal(ctx.panel.element.hidden, true);
  assert.deepEqual(ctx.visibility, [false]);
});

test("a live call shows the panel with the ticket context as text", async () => {
  const ctx = setup();
  const root = await mountWithView(ctx);
  assert.equal(root.hidden, false);
  assert.deepEqual(ctx.visibility, [true]);
  const ticket = byTestId(root, "desk-call-ticket");
  assert.equal(ticket.text(), `${TICKET} · Synthetic subject · transferred`);
  assert.equal(byTestId(root, "desk-call-state").text(), "Not in the call");
  assert.equal(byTestId(root, "desk-call-join").disabled, false);
  assert.equal(byTestId(root, "desk-call-hold").disabled, true);
});

test("the secure-context guard blocks the join with the core message and never asks for a grant", async () => {
  const ctx = setup({ isSecureContext: false });
  const root = await mountWithView(ctx);
  assert.equal(byTestId(root, "desk-call-secure").hidden, false);
  assert.match(byTestId(root, "desk-call-secure").text(), /https:\/\/ or localhost/);
  assert.equal(byTestId(root, "desk-call-join").disabled, true);
  await byTestId(root, "desk-call-join").click();
  assert.equal(ctx.frappeCalls.some((c) => c.method.endsWith("request_grant")), false);
  assert.match(byTestId(root, "desk-call-error").text(), /https:\/\/ or localhost/);
});

test("join asks for a grant over frappe, exchanges it once for a room token and connects", async () => {
  const ctx = setup();
  const root = await joinCall(ctx);
  const grantCall = ctx.frappeCalls.find((c) => c.method === `${METHOD}request_grant`);
  assert.deepEqual(grantCall.args, { ticket_id: TICKET });
  const tokenCall = ctx.fetchCalls.find((c) => c.url.endsWith("/handoff/room-token"));
  assert.equal(tokenCall.url, `${ENDPOINT}/handoff/room-token`);
  assert.deepEqual(JSON.parse(tokenCall.init.body), { handoff_token: "HANDOFF-SYN-1", ticket_id: TICKET });
  assert.equal(tokenCall.init.credentials, "omit");
  assert.deepEqual(lastRoom().calls.find((c) => c[0] === "connect"), ["connect", LIVEKIT, "ROOM-TOKEN-SYN"]);
  assert.equal(lastRoom().localParticipant.isMicrophoneEnabled, true);
  assert.equal(byTestId(root, "desk-call-state").text(), "Connected");
  assert.equal(byTestId(root, "desk-call-join").disabled, true);
  assert.equal(byTestId(root, "desk-call-mute").disabled, false);
  assert.equal(byTestId(root, "desk-call-hangup").disabled, false);
});

test("the timer follows the call clock and shows mm:ss", async () => {
  const ctx = setup();
  const root = await joinCall(ctx);
  ctx.clock.t = 65250;
  for (const timer of [...ctx.timers.timers.values()]) timer.fn();
  assert.equal(byTestId(root, "desk-call-timer").text(), "01:05");
});

test("mute toggles the microphone and the label follows the real state", async () => {
  const ctx = setup();
  const root = await joinCall(ctx);
  await byTestId(root, "desk-call-mute").click();
  assert.equal(lastRoom().localParticipant.isMicrophoneEnabled, false);
  assert.equal(byTestId(root, "desk-call-mute").text(), "Unmute");
});

test("Hold asks the server for a capability and posts it to the worker, and the label follows room metadata only", async () => {
  const ctx = setup();
  const root = await joinCall(ctx);
  await byTestId(root, "desk-call-hold").click();
  const cap = ctx.frappeCalls.find((c) => c.method === `${METHOD}hold_capability`);
  assert.deepEqual(cap.args, { ticket_id: TICKET, grant_id: "GRANT-1", action: "hold" });
  const post = ctx.fetchCalls.find((c) => c.url.endsWith("/handoff/hold"));
  assert.equal(post.url, `${ENDPOINT}/handoff/hold`);
  assert.deepEqual(JSON.parse(post.init.body), { capability: "CAP-SYN-1", action: "hold" });
  // the server accepted, but the label does not change until the room metadata says so
  assert.equal(byTestId(root, "desk-call-hold").text(), "Hold");
  lastRoom().metadata = JSON.stringify({ epoch: 1, hold: true });
  lastRoom().emit(EVENTS.RoomMetadataChanged);
  assert.equal(byTestId(root, "desk-call-hold").text(), "Resume");
  assert.equal(byTestId(root, "desk-call-state").text(), "Caller on hold");
  assert.equal(root.classList.contains("is-hold"), true);
  await byTestId(root, "desk-call-hold").click();
  const resume = ctx.frappeCalls.filter((c) => c.method === `${METHOD}hold_capability`)[1];
  assert.equal(resume.args.action, "resume");
});

test("on hold the mute toggle is disabled, because the server has revoked the staff microphone", async () => {
  const ctx = setup();
  const root = await joinCall(ctx);
  assert.equal(byTestId(root, "desk-call-mute").disabled, false);
  lastRoom().metadata = JSON.stringify({ epoch: 1, hold: true });
  lastRoom().emit(EVENTS.RoomMetadataChanged);
  assert.equal(byTestId(root, "desk-call-mute").disabled, true);
  assert.equal(byTestId(root, "desk-call-hold").disabled, false);
});

test("the stylesheet is loaded on demand and turns off motion for reduced-motion users", () => {
  const css = readFileSync(join(PUBLIC_JS, "..", "css", "desk_call_panel.css"), "utf8");
  assert.match(css, /@media \(prefers-reduced-motion: reduce\)/);
  assert.match(css, /\.acc-desk-call-panel\.is-speaking/);
  const source = readFileSync(HD_TICKET_JS, "utf8");
  assert.match(source, /\/assets\/ai_call_center\/css\/desk_call_panel\.css/);
});

test("a refused hold capability leaves the call and the label untouched", async () => {
  const ctx = setup({ routes: { hold_capability: () => ({ status: "refused", data: null }) } });
  const root = await joinCall(ctx);
  await byTestId(root, "desk-call-hold").click();
  assert.match(byTestId(root, "desk-call-error").text(), /Not available/);
  assert.equal(byTestId(root, "desk-call-hold").text(), "Hold");
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), false);
  assert.equal(byTestId(root, "desk-call-hold").disabled, false);
});

test("Return to AI is separate from Hang up: it posts return_to_ai and leaves only after the server accepts", async () => {
  const ctx = setup();
  const root = await joinCall(ctx);
  await byTestId(root, "desk-call-return-to-ai").click();
  const cap = ctx.frappeCalls.filter((c) => c.method === `${METHOD}hold_capability`);
  assert.equal(cap.length, 1);
  assert.equal(cap[0].args.action, "return_to_ai");
  assert.deepEqual(JSON.parse(ctx.fetchCalls.find((c) => c.url.endsWith("/handoff/hold")).init.body), { capability: "CAP-SYN-1", action: "return_to_ai" });
  assert.equal(ctx.confirms.length, 0, "Return to AI needs no hang-up confirmation");
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), true);
  const releases = ctx.frappeCalls.filter((c) => c.method === `${METHOD}release`);
  assert.equal(releases.length, 1);
  assert.deepEqual(releases[0].args, { ticket_id: TICKET, grant_id: "GRANT-1" });
  assert.equal(byTestId(root, "desk-call-state").text(), "You left the call.");
});

test("a refused Return to AI keeps the staff member connected and holds the grant", async () => {
  const ctx = setup({ workerReplies: { hold: { result: "refused" } } });
  const root = await joinCall(ctx);
  await byTestId(root, "desk-call-return-to-ai").click();
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), false);
  assert.equal(ctx.frappeCalls.some((c) => c.method === `${METHOD}release`), false);
  assert.equal(ctx.panel.grantHeld, true);
  assert.match(byTestId(root, "desk-call-error").text(), /audio server refused/);
});

test("Hang up asks for confirmation first, posts hang_up, then disconnects and releases the grant", async () => {
  const ctx = setup({ confirmAnswers: [true] });
  const root = await joinCall(ctx);
  await byTestId(root, "desk-call-hangup").click();
  assert.equal(ctx.confirms.length, 1);
  const cap = ctx.frappeCalls.filter((c) => c.method === `${METHOD}hold_capability`);
  assert.equal(cap[0].args.action, "hang_up");
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), true);
  assert.equal(ctx.frappeCalls.filter((c) => c.method === `${METHOD}release`).length, 1);
  assert.equal(ctx.panel.grantHeld, false);
});

test("declining the Hang up confirmation changes nothing", async () => {
  const ctx = setup({ confirmAnswers: [false] });
  const root = await joinCall(ctx);
  await byTestId(root, "desk-call-hangup").click();
  assert.equal(ctx.frappeCalls.some((c) => c.method === `${METHOD}hold_capability`), false);
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), false);
  assert.equal(byTestId(root, "desk-call-state").text(), "Connected");
});

test("Hang up still ends the staff side when the server refuses the hang_up capability", async () => {
  const ctx = setup({ confirmAnswers: [true], routes: { hold_capability: () => ({ status: "refused", data: null }) } });
  const root = await joinCall(ctx);
  await byTestId(root, "desk-call-hangup").click();
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), true);
  assert.equal(byTestId(root, "desk-call-state").text(), "You left the call.");
});

test("a refused room token releases the grant and re-enables Join", async () => {
  const ctx = setup({ workerReplies: { room: { result: "refused" } } });
  const root = await joinCall(ctx);
  assert.match(byTestId(root, "desk-call-error").text(), /join failed: .*audio server refused/);
  assert.equal(ctx.frappeCalls.filter((c) => c.method === `${METHOD}release`).length, 1);
  assert.equal(ctx.panel.grantHeld, false);
  assert.equal(byTestId(root, "desk-call-join").disabled, false);
});

test("a refused grant from the server shows one message and never opens a room", async () => {
  const ctx = setup({ routes: { request_grant: () => ({ status: "refused", data: null }) } });
  const root = await mountWithView(ctx);
  await byTestId(root, "desk-call-join").click();
  assert.match(byTestId(root, "desk-call-error").text(), /Not available/);
  assert.equal(FakeRoom.instances.length, 0, "no room is created before the server grants the call");
});

test("pagehide releases the grant with a keepalive fetch that carries the CSRF header and no body secrets", async () => {
  const ctx = setup();
  await joinCall(ctx);
  ctx.win.dispatch("pagehide");
  const keepalive = ctx.fetchCalls.find((c) => c.init && c.init.keepalive === true);
  assert.ok(keepalive, "a keepalive release was sent");
  assert.equal(keepalive.url, `/api/method/${METHOD}release`);
  assert.equal(keepalive.init.headers["X-Frappe-CSRF-Token"], CSRF);
  assert.deepEqual(JSON.parse(keepalive.init.body), { ticket_id: TICKET, grant_id: "GRANT-1" });
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), true);
  assert.equal(ctx.fetchCalls.filter((c) => c.init && c.init.keepalive === true).length, 1, "released exactly once");
});

test("a remote drop ends the call locally and releases the grant", async () => {
  const ctx = setup();
  const root = await joinCall(ctx);
  lastRoom().emit(EVENTS.Disconnected, "server");
  assert.equal(ctx.frappeCalls.filter((c) => c.method === `${METHOD}release`).length, 1);
  assert.equal(byTestId(root, "desk-call-state").text(), "Call ended");
  assert.equal(byTestId(root, "desk-call-join").disabled, false);
});

test("the agent is shown by role, never by a name it sends", async () => {
  const ctx = setup();
  const root = await joinCall(ctx);
  lastRoom().remoteParticipants.set("agent-x", { identity: "agent-x", name: "<img src=x onerror=alert(1)>", kind: "agent", isMicrophoneEnabled: true, attributes: {} });
  lastRoom().emit(EVENTS.ParticipantConnected);
  const items = byTestId(root, "desk-call-participants").walk().filter((n) => n.tagName === "li").map((n) => n.text());
  assert.ok(items.some((t) => t.startsWith("AI receptionist")));
  assert.ok(items.every((t) => !t.includes("<img")), "participant names are text, never markup");
});

test("audio the browser blocked shows Enable audio, and the click unlocks it", async () => {
  const ctx = setup();
  const root = await joinCall(ctx);
  lastRoom().canPlaybackAudio = false;
  lastRoom().emit(EVENTS.AudioPlaybackStatusChanged);
  assert.equal(byTestId(root, "desk-call-start-audio").hidden, false);
  await byTestId(root, "desk-call-start-audio").click();
  assert.equal(lastRoom().calls.some((c) => c[0] === "startAudio"), true);
});

test("destroy disconnects the room and releases the grant once", async () => {
  const ctx = setup();
  await joinCall(ctx);
  ctx.panel.destroy();
  assert.equal(lastRoom().calls.some((c) => c[0] === "disconnect"), true);
  assert.equal(ctx.frappeCalls.filter((c) => c.method === `${METHOD}release`).length, 1);
  ctx.panel.destroy();
  assert.equal(ctx.frappeCalls.filter((c) => c.method === `${METHOD}release`).length, 1);
});

test("every data-testid hook is present after mount", async () => {
  const ctx = setup();
  const root = await mountWithView(ctx);
  const present = new Set(root.walk().map((n) => n.getAttribute("data-testid")).filter(Boolean));
  for (const testid of Object.values(ctx.panel.TESTID)) {
    assert.ok(present.has(testid), `missing ${testid}`);
  }
});

test("a missing call core makes the panel fail loudly without a room", () => {
  const sandbox = loadScripts({ URL, performance: { now: () => 0 }, setInterval, clearInterval });
  const panel = sandbox.AccDeskCallPanel.createDeskCallPanel({
    AccCall: sandbox.AccCall,
    document: fakeDocument(),
    window: { isSecureContext: true, addEventListener() {} },
    ticketId: TICKET,
    frappeCall: async () => ({ status: "ok", data: null }),
    csrfToken: () => CSRF,
    fetch: async () => ({ ok: false, json: async () => ({}) }),
    LK: undefined,
  });
  assert.match(panel.element.children.find((c) => c.getAttribute("data-testid") === "desk-call-error").text(), /audio library did not load/);
});

test("the panel source uses textContent only and no inline HTML sinks", () => {
  const source = readFileSync(PANEL_JS, "utf8");
  assert.equal(/innerHTML|outerHTML|insertAdjacentHTML|document\.write/.test(source), false);
});

test("the Desk bootstrap uses frappe.call, the Desk CSRF token and no HTML sinks", () => {
  const source = readFileSync(HD_TICKET_JS, "utf8");
  assert.equal(/innerHTML|outerHTML|insertAdjacentHTML/.test(source), false);
  assert.match(source, /frappe\.call\(/);
  assert.match(source, /frappe\.csrf_token/);
  assert.match(source, /warm_transfer/);
});
