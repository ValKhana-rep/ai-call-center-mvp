// Panel state recorder and monitor flush (P-308). No Chrome: the real recorder source (inject.mjs INIT_SCRIPTS) runs in a
// node vm context standing in for the page, and the real createPanelMonitor (panels.mjs) reads it through a stand-in
// page.evaluate. The test controls the recorder's 50 ms sampler and the monitor's 250 ms interval, so a change can happen
// before the sampler has seen it: the race that lost the guest's last "ended" state.
import { test } from "node:test";
import assert from "node:assert/strict";
import vm from "node:vm";
import { INIT_SCRIPTS } from "../lib/inject.mjs";
import { createPanelMonitor } from "../lib/panels.mjs";

const RECORDER = INIT_SCRIPTS.find((script) => script.includes("__accStates"));
const PANEL = { wren: "wren-call-panel", desk: "acc-call-panel" };
const nextTurn = () => new Promise((resolve) => setImmediate(resolve));

// A stand-in page with one call panel. Page code runs at call time, as in a real page call; its answer comes back after
// `delay(fn, arg)` turns (default 1), so answers can arrive out of call order.
function fakePage({ kind = "wren", recorder = true, delay = () => 1 } = {}) {
  const panel = {
    getAttribute: () => PANEL[kind],
    dataset: { callState: "", hold: "", floor: "", epoch: "" },
    hidden: false, disabled: false, textContent: "", getClientRects: () => [{}],
  };
  const pick = (selector) => (selector.includes(PANEL[kind]) ? [panel] : []);
  const samplers = [];
  const ctx = {
    document: { querySelector: (s) => pick(s)[0] ?? null, querySelectorAll: pick },
    performance: { now: () => 0 },
    setInterval: (fn) => samplers.push(fn),
    clearInterval: () => {},
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  if (recorder) vm.runInContext(RECORDER, ctx);
  const compiled = new Map();
  const page = {
    async evaluate(fn, arg) {
      if (!compiled.has(fn)) compiled.set(fn, vm.runInContext(`(${fn.toString()})`, ctx));
      const out = compiled.get(fn)(arg);
      const json = out === undefined ? "null" : JSON.stringify(out); // taken at call time, as in a page
      for (let turns = delay(fn, arg); turns > 0; turns--) await nextTurn();
      return JSON.parse(json);
    },
  };
  return {
    page, panel, ctx,
    fireSampler: () => samplers[0](),
    recorded: () => JSON.parse(JSON.stringify(ctx.__accStates ?? [])),
  };
}

function monitorFor(p, kind, role) {
  const events = [];
  const log = { event: (name, data) => events.push({ name, ...data }) };
  const monitor = createPanelMonitor({ page: p.page, kind, role, log });
  const states = () => events.filter((e) => e.name === "call_state").map((e) => e.state);
  return { events, monitor, states };
}

for (const [kind, role] of [["wren", "guest"], ["desk", "staff"]]) {
  test(`${role} flush logs a change the sampler has not seen yet, once`, async (t) => {
    t.mock.timers.enable({ apis: ["setInterval"] });
    const p = fakePage({ kind });
    const { monitor, states, events } = monitorFor(p, kind, role);
    p.panel.dataset.callState = "listening";
    p.fireSampler();
    p.panel.dataset.callState = "ended"; // the sampler's next 50 ms pass has not run
    await monitor.flush();
    monitor.stop();
    assert.deepEqual(states(), ["listening", "ended"]);
    assert.deepEqual([...new Set(events.map((e) => e.role))], [role]);
  });
}

test("a flush with no change logs nothing new; a flush after the sampler saw ended logs it once", async (t) => {
  t.mock.timers.enable({ apis: ["setInterval"] });
  const p = fakePage();
  const { monitor, states } = monitorFor(p, "wren", "guest");
  p.panel.dataset.callState = "listening";
  p.fireSampler();
  await monitor.flush();
  await monitor.flush();
  assert.deepEqual(states(), ["listening"]);
  p.panel.dataset.callState = "ended";
  p.fireSampler();
  t.mock.timers.tick(250); // the monitor's own poll also runs before the flush
  await monitor.flush();
  await monitor.flush();
  monitor.stop();
  assert.deepEqual(states(), ["listening", "ended"]);
});

test("an interval poll that overlaps a flush logs each change once", async (t) => {
  t.mock.timers.enable({ apis: ["setInterval"] });
  // The poll's read of the recorded states (argument false: no sampling) answers after the flush has logged "ended".
  const p = fakePage({ delay: (fn, arg) => (arg === false ? 6 : 1) });
  const { monitor, states } = monitorFor(p, "wren", "guest");
  p.panel.dataset.callState = "listening";
  p.fireSampler();
  t.mock.timers.tick(250);
  await nextTurn();
  p.panel.dataset.callState = "ended";
  await monitor.flush();
  for (let i = 0; i < 10; i++) await nextTurn(); // the poll's late answer arrives before the log is read
  monitor.stop();
  assert.deepEqual(states(), ["listening", "ended"]);
});

test("the sampling pass is exposed, idempotent, and shared with the interval", () => {
  const p = fakePage();
  assert.equal(typeof p.ctx.__accSampleStates, "function");
  p.panel.dataset.callState = "listening";
  p.ctx.__accSampleStates();
  p.ctx.__accSampleStates();
  p.fireSampler();
  assert.equal(p.recorded().length, 1);
});

test("the cap and the overflow flag hold through flush", async (t) => {
  t.mock.timers.enable({ apis: ["setInterval"] });
  const p = fakePage();
  const { monitor, states } = monitorFor(p, "wren", "guest");
  for (let i = 0; i < 5002; i++) {
    p.panel.dataset.epoch = String(i);
    p.fireSampler();
  }
  await monitor.flush();
  p.panel.dataset.epoch = "past-the-cap";
  await monitor.flush(); // a change past the cap is neither recorded nor logged
  monitor.stop();
  assert.equal(p.recorded().length, 5000);
  assert.equal(states().length, 5000);
  assert.equal(p.ctx.__accStatesOverflow, true);
});

test("flush on a page without the recorder logs nothing and does not throw", async (t) => {
  t.mock.timers.enable({ apis: ["setInterval"] });
  const p = fakePage({ recorder: false });
  const { monitor, events } = monitorFor(p, "wren", "guest");
  await monitor.flush();
  monitor.stop();
  assert.deepEqual(events, []);
});

test("flush refreshes current(), which run-call.mjs reads next to decide on Hang up", async (t) => {
  t.mock.timers.enable({ apis: ["setInterval"] });
  const p = fakePage();
  const { monitor } = monitorFor(p, "wren", "guest");
  p.panel.dataset.callState = "ended"; // no poll has run yet
  await monitor.flush();
  monitor.stop();
  assert.equal(monitor.current()?.state, "ended");
});

test("polls do not pile up on a slow page: a flush waits for one running poll at most", async (t) => {
  t.mock.timers.enable({ apis: ["setInterval"] });
  let calls = 0;
  const p = fakePage({ delay: () => { calls += 1; return 3; } });
  const { monitor, states } = monitorFor(p, "wren", "guest");
  p.panel.dataset.callState = "ended";
  for (let i = 0; i < 20; i++) t.mock.timers.tick(250); // 20 polls are due while the first has not answered
  await monitor.flush();
  monitor.stop();
  assert.deepEqual(states(), ["ended"]);
  assert.ok(calls <= 4, `page calls: ${calls}`);
});
