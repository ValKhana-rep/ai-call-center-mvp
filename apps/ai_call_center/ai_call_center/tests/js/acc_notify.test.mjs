// W7 staff notice client tests (node:test). The shipped browser files run unchanged inside a vm context with a
// fake `frappe` global and a fake clock. Run: node --test apps/ai_call_center/ai_call_center/tests/js/acc_notify.test.mjs
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

// Arrays created inside the vm realm have another prototype; compare plain copies.
const plain = (value) => JSON.parse(JSON.stringify(value));

const here = (rel) => fileURLToPath(new URL(rel, import.meta.url));
const NOTIFY = here("../../public/js/acc_call_notify.js");
const LIST = here("../../public/js/hd_ticket_list.js");
const HOOKS = here("../../hooks.py");
const PUBLIC_ROOT = here("../../public");

const WAITING_TEXT = "Caller waiting. Join to take the call.";
const JOIN_VIEW = "ai_call_center.api.call_panel.join_view";
const CK = "ck_abc";
const POLL = 15000;
const TIMEOUT = 20000;

function makeFrappe() {
	const calls = {
		routes: [],
		listeners: {},
		formOn: [],
		toastsCreated: 0,
		dismissed: [],
		getIndicator: [],
	};
	const toasts = new Map();
	const frappe = {
		ui: {
			// Models the pinned frappe.ui.toast: no onClose option; every render (create or same-id update) replaces the
			// close button with a fresh one bound only to the internal dismiss; the callers bind their own handlers after.
			toast(opts) {
				const existing = toasts.get(opts.id);
				if (existing) {
					existing.opts = { ...existing.opts, ...opts };
					existing.render();
					return existing;
				}
				calls.toastsCreated += 1;
				const handle = {
					id: opts.id,
					opts: { ...opts },
					dismissed: false,
					closeHandlers: [],
					dismiss() {
						this.dismissed = true;
						calls.dismissed.push(this.id);
						toasts.delete(this.id);
					},
					render() {
						this.closeHandlers = [() => this.dismiss()];
					},
					// The user clicks the close button: every handler bound to the current button runs, in order.
					clickClose() {
						for (const fn of [...this.closeHandlers]) fn();
					},
					$el: {
						find(selector) {
							return {
								on: (event, fn) => {
									if (selector === ".es-toast__close" && event === "click") handle.closeHandlers.push(fn);
								},
							};
						},
					},
				};
				handle.render();
				toasts.set(opts.id, handle);
				return handle;
			},
			form: {
				on(doctype, handlers) {
					calls.formOn.push({ doctype, handlers });
				},
			},
		},
		set_route(...args) {
			calls.routes.push(args);
		},
		realtime: {
			// Models the pinned RealTimeClient: no socket until init(), and on() ignores a listener while none exists.
			socket: null,
			init() {
				this.socket = {};
			},
			on(event, cb) {
				if (!this.socket) return;
				(calls.listeners[event] ||= []).push(cb);
			},
		},
		listview_settings: {},
		// Mirrors the Frappe flow: frappe.get_indicator consults listview_settings[doctype].get_indicator first and
		// falls back to its own default when that returns nothing (upstream model/indicator.js).
		get_indicator(doc, doctype) {
			calls.getIndicator.push(doctype);
			const settings = frappe.listview_settings[doctype];
			const fromList = settings && typeof settings.get_indicator === "function" ? settings.get_indicator(doc) : undefined;
			return fromList || [`default:${doctype}`, "blue", "status,=,Open"];
		},
	};
	return { frappe, calls, toasts };
}

// Fake clock: timers fire in due order when advance() moves time forward.
function fakeClock() {
	let now = 0;
	let nextId = 1;
	const timers = new Map();
	const clock = {
		setTimeout(fn, ms) {
			const id = nextId++;
			timers.set(id, { due: now + ms, fn, every: null });
			return id;
		},
		clearTimeout(id) {
			timers.delete(id);
		},
		setInterval(fn, ms) {
			const id = nextId++;
			timers.set(id, { due: now + ms, fn, every: ms });
			return id;
		},
		clearInterval(id) {
			timers.delete(id);
		},
		advance(ms) {
			const end = now + ms;
			for (;;) {
				let best = null;
				for (const [id, t] of timers) {
					if (t.due <= end && (best === null || t.due < timers.get(best).due || (t.due === timers.get(best).due && id < best))) {
						best = id;
					}
				}
				if (best === null) break;
				const t = timers.get(best);
				now = t.due;
				if (t.every) t.due += t.every;
				else timers.delete(best);
				t.fn();
			}
			now = end;
		},
		now: () => now,
		pending: () => timers.size,
	};
	return clock;
}

const flush = () => new Promise((resolve) => setImmediate(resolve));

// Fake fetch: each call is recorded; the test answers it with respond(status, body) or networkError(err).
function makeFetch() {
	const requests = [];
	const fetchFake = (url, init) =>
		new Promise((resolve, reject) => {
			requests.push({
				url,
				init,
				respond: (status, body) => resolve({ status, ok: status >= 200 && status < 300, json: async () => body }),
				networkError: (err) => reject(err),
			});
		});
	return { fetchFake, requests };
}

// Fake jQuery for the one call the notice makes: $(document).on("app_ready", fn). The app_ready handlers are
// recorded; startDesk() fires them the way Desk startup does after realtime.init().
function makeJquery() {
	const docEvents = {};
	const $ = () => ({
		on(event, fn) {
			(docEvents[event] ||= []).push(fn);
		},
	});
	const trigger = (event) => {
		for (const fn of [...(docEvents[event] || [])]) fn();
	};
	return { $, trigger, docEvents };
}

function load(frappe, files = [NOTIFY], clock = fakeClock(), fetchFake = undefined, jq = makeJquery()) {
	const ctx = { frappe, __: (s) => s, console, document: {}, $: jq.$ };
	ctx.window = ctx;
	ctx.setTimeout = clock.setTimeout;
	ctx.clearTimeout = clock.clearTimeout;
	ctx.setInterval = clock.setInterval;
	ctx.clearInterval = clock.clearInterval;
	if (fetchFake) ctx.fetch = fetchFake;
	vm.createContext(ctx);
	for (const file of files) {
		vm.runInContext(readFileSync(file, "utf8"), ctx, { filename: file });
	}
	return ctx;
}

// Desk startup: frappe.realtime.init() creates the socket, then app_ready fires.
function startDesk(s) {
	s.frappe.realtime.init();
	s.jq.trigger("app_ready");
}

// A Desk session: fake frappe, fake fetch, fake clock, and the notice script loaded once. By default the desk has
// started (realtime initialised, app_ready fired); started: false loads the script before startup, as a page does.
function setup({ started = true } = {}) {
	const fake = makeFrappe();
	const clock = fakeClock();
	const net = makeFetch();
	const jq = makeJquery();
	const ctx = load(fake.frappe, [NOTIFY], clock, net.fetchFake, jq);
	const s = { ...fake, clock, ctx, api: ctx.AccNotify, joins: net.requests, jq, frappe: fake.frappe };
	// The user clicks the close button of the toast with this id (frappe's own dismiss, then the notice's handler).
	s.userClose = (id) => {
		const handle = fake.toasts.get(id);
		handle.clickClose();
	};
	if (started) startDesk(s);
	return s;
}

// Answers join_view request number idx with a 200 envelope around body, then lets the promise chain run.
async function reply(s, idx, body) {
	s.joins[idx].respond(200, { message: { status: "ok", correlation_id: "c-test", data: body } });
	await flush();
}

// Fails join_view request number idx with an HTTP status (err.status or err.httpStatus), then lets the chain run.
async function fail(s, idx, err) {
	s.joins[idx].respond(err.status ?? err.httpStatus, {});
	await flush();
}

// Fails join_view request number idx at the network level (no HTTP status).
async function networkFail(s, idx) {
	s.joins[idx].networkError(new TypeError("Failed to fetch"));
	await flush();
}

const last = (s) => s.joins.length - 1;

const escalation = (over = {}) => ({ ticket_id: "1042", call_key: CK, n: 1, status: "waiting", epoch: 3, ...over });
const terminal = (status, over = {}) => escalation({ status, ...over });
const waitingBody = (over = {}) => ({ call: { phase: "waiting", call_key: CK, n: 1, ...over } });
const toastIdFor = (ticket, ck, n) => `acc-call-${ticket}-${ck}-${n}`;

test("waiting asks join_view once and opens one toast only after the positive answer", async () => {
	const s = setup();
	assert.equal(s.api.handleEscalation(escalation()), true);
	assert.equal(s.joins.length, 1);
	assert.equal(s.joins[0].url, `/api/method/${JOIN_VIEW}?ticket_id=1042`);
	assert.deepEqual(plain(s.joins[0].init), {
		method: "GET",
		credentials: "same-origin",
		headers: { Accept: "application/json" },
	});
	assert.equal(s.toasts.size, 0, "no toast before join_view confirms the escalation");
	await reply(s, 0, waitingBody());
	assert.equal(s.toasts.size, 1);
	const opts = s.toasts.get(toastIdFor("1042", CK, 1)).opts;
	assert.equal(opts.id, "acc-call-1042-ck_abc-1");
	assert.equal(opts.duration, 0);
	assert.equal(opts.type, "warning");
	assert.equal(opts.closable, true);
	assert.equal(opts.message, WAITING_TEXT);
	assert.equal(opts.description, "Ticket 1042");
	assert.equal(opts.action.label, "Open ticket");
	assert.equal(opts.onClose, undefined, "the pinned frappe.ui.toast has no onClose option");
	opts.action.onclick();
	assert.deepEqual(plain(s.calls.routes), [["Form", "HD Ticket", "1042"]]);
});

test("no join_view request without a waiting ping, and malformed pings are ignored", () => {
	const s = setup();
	assert.equal(s.api.handleEscalation(escalation({ epoch: undefined })), false, "waiting needs an epoch");
	assert.equal(s.api.handleEscalation(escalation({ epoch: -1 })), false);
	assert.equal(s.api.handleEscalation(escalation({ call_key: "a|b" })), false);
	assert.equal(s.api.handleEscalation(escalation({ n: 0 })), false);
	assert.equal(s.api.handleEscalation(escalation({ ticket_id: "bad ticket" })), false);
	assert.equal(s.api.handleEscalation({ ticket_id: "1042", status: "other" }), false);
	assert.equal(s.joins.length, 0);
	assert.equal(s.toasts.size, 0);
});

test("payload text is never shown: the notice wording is fixed on the client", async () => {
	const s = setup();
	s.api.handleEscalation(escalation({ message: "<img src=x onerror=alert(1)> call Jane", join_url: "https://x.example" }));
	await reply(s, 0, waitingBody());
	const opts = s.toasts.get(toastIdFor("1042", CK, 1)).opts;
	assert.equal(opts.message, WAITING_TEXT);
	assert.ok(!JSON.stringify(opts).includes("onerror"));
	assert.ok(!JSON.stringify(opts).includes("example"));
});

test("a positive answer for another call_key or n creates no toast and ends the key", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	await reply(s, 0, waitingBody({ n: 2 }));
	assert.equal(s.toasts.size, 0);
	s.api.handleEscalation(escalation());
	assert.equal(s.joins.length, 1, "a tombstoned key issues no new request");
	s.api.handleEscalation(escalation({ call_key: "ck_other" }));
	await reply(s, 0, { call: { phase: "waiting", call_key: "ck_other", n: 1 } });
	assert.equal(s.toasts.size, 0);
});

test("terminal before waiting leaves no toast, in both orders", async () => {
	const early = setup();
	early.api.handleEscalation(terminal("unanswered"));
	early.api.handleEscalation(escalation());
	assert.equal(early.joins.length, 0, "the key is tombstoned: no request");
	assert.equal(early.toasts.size, 0);

	const late = setup();
	late.api.handleEscalation(escalation());
	assert.equal(late.joins.length, 1);
	late.api.handleEscalation(terminal("unanswered"));
	await reply(late, 0, waitingBody());
	assert.equal(late.toasts.size, 0, "the outstanding answer is ignored after the tombstone");
	assert.equal(late.joins.length, 1);
});

test("a late unanswered for escalation 1 leaves escalation 2's toast open", async () => {
	const s = setup();
	s.api.handleEscalation(escalation({ n: 1 }));
	await reply(s, 0, waitingBody({ n: 1 }));
	s.api.handleEscalation(escalation({ n: 2 }));
	await reply(s, 1, waitingBody({ n: 2 }));
	assert.equal(s.toasts.size, 2);
	s.api.handleEscalation(terminal("unanswered", { n: 1 }));
	assert.deepEqual([...s.toasts.keys()], [toastIdFor("1042", CK, 2)]);
	assert.deepEqual(plain(s.calls.dismissed), [toastIdFor("1042", CK, 1)]);
});

test("a re-notify while the request is in flight is coalesced; an open toast updates in place", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	s.api.handleEscalation(escalation({ epoch: 4 }));
	assert.equal(s.joins.length, 1, "waiting during an in-flight request issues nothing");
	await reply(s, 0, waitingBody());
	assert.equal(s.toasts.size, 1);
	s.api.handleEscalation(escalation({ epoch: 5 }));
	assert.equal(s.joins.length, 2, "an open toast re-checks on a waiting ping");
	await reply(s, 1, waitingBody());
	assert.equal(s.calls.toastsCreated, 1, "one toast, updated in place");
	assert.equal(s.toasts.size, 1);
});

test("an open toast re-checks every 15 s and closes at the first negative answer", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	await reply(s, 0, waitingBody());
	s.clock.advance(POLL);
	assert.equal(s.joins.length, 2);
	await reply(s, 1, { call: { phase: "none" } });
	assert.equal(s.toasts.size, 0);
	assert.deepEqual(plain(s.calls.dismissed), [toastIdFor("1042", CK, 1)]);
	s.api.handleEscalation(escalation());
	assert.equal(s.joins.length, 2, "the negative key is tombstoned: a later waiting is ignored");
	s.clock.advance(3 * POLL);
	assert.equal(s.joins.length, 2, "no poll timer survives the dismissal");
});

test("terminal event lost: ticks during a request issue nothing, and the first negative answer dismisses", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	await reply(s, 0, waitingBody()); // t = 0, open
	s.clock.advance(POLL); // t = 15: request A
	assert.equal(s.joins.length, 2);
	s.clock.advance(POLL); // t = 30: tick while A is in flight
	assert.equal(s.joins.length, 2, "coalesced: no two requests in flight");
	await reply(s, 1, waitingBody()); // A answers positive (read the state before the close)
	assert.equal(s.toasts.size, 1, "a current positive keeps the toast");
	s.clock.advance(POLL); // t = 45: request B
	assert.equal(s.joins.length, 3);
	await reply(s, 2, { call: { phase: "none" } }); // B negative: the escalation closed
	assert.equal(s.toasts.size, 0);
	s.api.handleEscalation(escalation());
	assert.equal(s.joins.length, 3);
});

test("timeout window: a late positive for a timed-out request is dropped, the next tick answers normally", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	await reply(s, 0, waitingBody()); // t = 0, open
	s.clock.advance(POLL); // t = 15: request s = 2, timeout at t = 35
	assert.equal(s.joins.length, 2);
	s.clock.advance(TIMEOUT); // t = 35: the client timeout retires s = 2 (the t = 30 tick was coalesced)
	assert.equal(s.joins.length, 2);
	await reply(s, 1, waitingBody()); // late positive for s = 2
	assert.equal(s.toasts.size, 1, "toast unchanged");
	s.clock.advance(10000); // t = 45: tick, request s = 3
	assert.equal(s.joins.length, 3);
	await reply(s, 2, { call: { phase: "none" } });
	assert.equal(s.toasts.size, 0);
});

test("timeout window: a late negative for a timed-out request still dismisses and tombstones", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	await reply(s, 0, waitingBody());
	s.clock.advance(POLL);
	s.clock.advance(TIMEOUT); // t = 35: s = 2 retired
	await reply(s, 1, { call: { phase: "preparing", call_key: CK, n: 1 } }); // late negative
	assert.equal(s.toasts.size, 0);
	s.clock.advance(3 * POLL);
	assert.equal(s.joins.length, 2, "tombstoned: no more polling");
});

test("pending: a timeout returns the key to none, a late positive creates no toast, a later waiting asks again", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	s.clock.advance(TIMEOUT);
	await reply(s, 0, waitingBody()); // late positive for the retired seq
	assert.equal(s.toasts.size, 0);
	s.api.handleEscalation(escalation());
	assert.equal(s.joins.length, 2);
	await reply(s, 1, waitingBody());
	assert.equal(s.toasts.size, 1);
});

test("a 16 s answer is accepted; the 20 s client timeout is the only cut-off", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	s.clock.advance(16000);
	await reply(s, 0, waitingBody());
	assert.equal(s.toasts.size, 1);
});

test("errors: pending falls back to none, an open toast stays and the next tick retries", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	await fail(s, 0, { status: 500 });
	assert.equal(s.toasts.size, 0);
	s.api.handleEscalation(escalation());
	assert.equal(s.joins.length, 2, "pending fell back to none: a waiting asks again");
	await reply(s, 1, waitingBody());
	s.clock.advance(POLL);
	await fail(s, 2, { httpStatus: 500 });
	assert.equal(s.toasts.size, 1, "an error keeps the open toast");
	s.clock.advance(POLL);
	assert.equal(s.joins.length, 4, "the next tick retries");
	await reply(s, 3, { call: { phase: "none" } });
	assert.equal(s.toasts.size, 0);
});

test("403 and 404 answers are negative: they dismiss and tombstone", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	await reply(s, 0, waitingBody());
	s.clock.advance(POLL);
	await fail(s, 1, { httpStatus: 403 });
	assert.equal(s.toasts.size, 0);
	s.api.handleEscalation(escalation());
	assert.equal(s.joins.length, 2);

	const t = setup();
	t.api.handleEscalation(escalation());
	await reply(t, 0, waitingBody());
	t.clock.advance(POLL);
	await fail(t, 1, { exc_type: "x", status: 404 });
	assert.equal(t.toasts.size, 0);
});

test("a user close tombstones the key; a later waiting for the same key issues nothing", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	await reply(s, 0, waitingBody());
	s.userClose(toastIdFor("1042", CK, 1)); // the user closed the toast
	assert.equal(s.toasts.size, 0);
	s.api.handleEscalation(escalation());
	s.clock.advance(3 * POLL);
	assert.equal(s.joins.length, 1, "no request, no poll after a user close");
	assert.equal(s.calls.toastsCreated, 1);
});

test("no eviction: after a user close, 200 other keys are tombstoned, then a waiting for the closed key issues nothing", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	await reply(s, 0, waitingBody());
	s.userClose(toastIdFor("1042", CK, 1));
	for (let i = 0; i < 200; i += 1) {
		s.api.handleEscalation(terminal("answered", { ticket_id: `t${i}`, call_key: `ck${i}` }));
	}
	s.api.handleEscalation(escalation());
	assert.equal(s.joins.length, 1);
	assert.equal(s.toasts.size, 0);
});

test("the answered event dismisses that escalation's open toast and tombstones it", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	await reply(s, 0, waitingBody());
	assert.equal(s.api.handleEscalation(terminal("answered", { ticket_id: "9999" })), true);
	assert.equal(s.toasts.size, 1, "an answered event for another ticket leaves this toast alone");
	s.api.handleEscalation(terminal("answered"));
	assert.deepEqual(plain(s.calls.dismissed), [toastIdFor("1042", CK, 1)]);
	assert.equal(s.toasts.size, 0);
	s.api.handleEscalation(escalation());
	assert.equal(s.joins.length, 1, "answered tombstones: a later waiting does not reopen it");
});

test("unanswered dismisses the toast and never opens an error toast", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	await reply(s, 0, waitingBody());
	s.api.handleEscalation(terminal("unanswered"));
	assert.deepEqual(plain(s.calls.dismissed), [toastIdFor("1042", CK, 1)]);
	assert.equal(s.toasts.size, 0);
	assert.equal(s.calls.toastsCreated, 1);
});

test("statuses outside waiting, answered and unanswered are ignored", () => {
	const s = setup();
	assert.equal(s.api.handleEscalation(escalation({ status: "resolved" })), false);
	assert.equal(s.joins.length, 0);
});

test("the old state field is not read: only status drives the toast", () => {
	const s = setup();
	assert.equal(s.api.handleEscalation({ ...escalation(), status: undefined, state: "waiting" }), false);
	assert.equal(s.joins.length, 0);
});

test("classifyAnswer: only phase waiting for the same call_key and n is positive", () => {
	const { classifyAnswer, classifyFailure } = load(makeFrappe().frappe).AccNotify;
	assert.equal(classifyAnswer({ call: { phase: "waiting", call_key: CK, n: 1 } }, CK, 1), "positive");
	assert.equal(classifyAnswer({ call: { phase: "preparing", call_key: CK, n: 1 } }, CK, 1), "negative");
	assert.equal(classifyAnswer({ call: { phase: "waiting", call_key: CK, n: 2 } }, CK, 1), "negative");
	assert.equal(classifyAnswer(undefined, CK, 1), "negative");
	assert.equal(classifyFailure({ status: 403 }), "negative");
	assert.equal(classifyFailure({ httpStatus: 404 }), "negative");
	assert.equal(classifyFailure({ status: 401 }), "error");
	assert.equal(classifyFailure({ status: 500 }), "error");
	assert.equal(classifyFailure(undefined), "error");
});

test("only the escalation event is subscribed; acc_call_resolved is not used", async () => {
	const s = setup();
	// a second run in the same window (hot reload) must not double-register
	vm.runInContext(readFileSync(NOTIFY, "utf8"), s.ctx, { filename: NOTIFY });
	assert.deepEqual(Object.keys(s.calls.listeners), ["acc_call_escalation"]);
	assert.equal(s.calls.listeners["acc_call_escalation"].length, 1);
	s.calls.listeners["acc_call_escalation"][0](escalation());
	await reply(s, 0, waitingBody());
	assert.equal(s.toasts.size, 1);
	s.calls.listeners["acc_call_escalation"][0](terminal("answered"));
	assert.equal(s.toasts.size, 0);
	assert.equal(typeof s.ctx.AccNotify.register, "function");
});

test("loaded before realtime init: nothing subscribes until the socket exists, then waiting asks join_view", async () => {
	// Desk order: the notice script runs as a synchronous tag, before frappe.realtime.init() and app_ready.
	const s = setup({ started: false });
	assert.equal(s.calls.listeners.acc_call_escalation, undefined);
	assert.equal(s.ctx.__accCallNotifyListening, undefined);
	// app_ready before init(): still no socket, so no subscription and no flag.
	s.jq.trigger("app_ready");
	assert.equal(s.calls.listeners.acc_call_escalation, undefined);
	assert.equal(s.ctx.__accCallNotifyListening, undefined);
	// Startup: init() creates the socket, app_ready fires; the subscription is made once.
	startDesk(s);
	assert.equal(s.ctx.__accCallNotifyListening, true);
	assert.equal(s.calls.listeners.acc_call_escalation.length, 1);
	s.jq.trigger("app_ready");
	assert.equal(s.calls.listeners.acc_call_escalation.length, 1, "a second app_ready does not double-subscribe");
	s.calls.listeners.acc_call_escalation[0](escalation());
	assert.equal(s.joins.length, 1, "waiting issues one join_view request");
	await reply(s, 0, waitingBody());
	assert.equal(s.toasts.size, 1);
	assert.equal(s.toasts.get(toastIdFor("1042", CK, 1)).opts.message, WAITING_TEXT);
});

test("the Desk notice client reads join_view with one same-origin GET and never writes or renders raw HTML", () => {
	const src = readFileSync(NOTIFY, "utf8");
	assert.equal(src.match(/fetch\(/g).length, 1, "one server read: join_view");
	assert.ok(!src.includes("frappe.call("), "frappe.call error handlers hide the HTTP status: not used");
	assert.match(src, /method: "GET"/);
	assert.match(src, /\/api\/method\/\$\{JOIN_VIEW_METHOD\}/);
	for (const banned of ["set_value", "frappe.db", "innerHTML", "insertAdjacentHTML", "document.write", "eval(", "localStorage", "sessionStorage", "XMLHttpRequest", "console."]) {
		assert.ok(!src.includes(banned), `${NOTIFY} must not use ${banned}`);
	}
	assert.ok(!/acc_call_live\s*=[^=]/.test(src), `${NOTIFY} must not assign acc_call_live`);
});

test("the HD Ticket form headline shows while acc_call_live is set and clears only what it set", () => {
	const { frappe, calls } = makeFrappe();
	const ctx = load(frappe);
	assert.equal(calls.formOn.length, 1);
	assert.equal(calls.formOn[0].doctype, "HD Ticket");
	const refresh = calls.formOn[0].handlers.refresh;

	const headline = [];
	const cleared = [];
	const dashboard = {
		set_headline_alert: (...a) => headline.push(a),
		clear_headline: () => cleared.push(true),
	};
	const live = { doc: { acc_call_live: 1 }, dashboard, is_new: () => false };
	refresh(live);
	assert.deepEqual(plain(headline), [["Customer on the line", "orange", true]]);
	assert.equal(live.__acc_call_headline, true);

	const ended = { doc: { acc_call_live: 0 }, dashboard, __acc_call_headline: true, is_new: () => false };
	refresh(ended);
	assert.equal(cleared.length, 1);
	assert.equal(ended.__acc_call_headline, false);

	const untouched = { doc: { acc_call_live: 0 }, dashboard, is_new: () => false };
	refresh(untouched);
	assert.equal(cleared.length, 1, "a headline this script did not set is left alone");
	assert.equal(headline.length, 1);
});

test("an unsaved ticket gets no headline", () => {
	const { frappe } = makeFrappe();
	const ctx = load(frappe);
	const seen = [];
	const frm = {
		doc: { acc_call_live: 1 },
		is_new: () => true,
		dashboard: { set_headline_alert: (...a) => seen.push(a), clear_headline() {} },
	};
	ctx.AccNotify.applyHeadline(frm);
	assert.equal(seen.length, 0);
});

test("the Desk list shows On the line for live calls", () => {
	const { frappe } = makeFrappe();
	load(frappe, [LIST]);
	const settings = frappe.listview_settings["HD Ticket"];
	assert.deepEqual(plain(settings.add_fields), ["acc_call_live"]);
	assert.deepEqual(plain(settings.get_indicator({ acc_call_live: 1 })), [
		"On the line",
		"orange",
		"acc_call_live,=,1",
	]);
});

test("a non-live ticket with no previous indicator returns undefined and does not call frappe.get_indicator", () => {
	const { frappe, calls } = makeFrappe();
	load(frappe, [LIST]);
	const settings = frappe.listview_settings["HD Ticket"];
	assert.equal(settings.get_indicator({ acc_call_live: 0, status: "Open" }), undefined);
	assert.equal(settings.get_indicator({ status: "Open" }), undefined);
	assert.equal(calls.getIndicator.length, 0);
});

test("recursion regression: frappe.get_indicator for a non-live ticket falls back to the default", () => {
	const { frappe, calls } = makeFrappe();
	load(frappe, [LIST]);
	// Before the fix, listview get_indicator called frappe.get_indicator, which called listview get_indicator again
	// until the stack overflowed. The fake frappe.get_indicator above calls back into listview_settings.
	const result = plain(frappe.get_indicator({ acc_call_live: 0, status: "Open" }, "HD Ticket"));
	assert.deepEqual(result, ["default:HD Ticket", "blue", "status,=,Open"]);
	assert.deepEqual(calls.getIndicator, ["HD Ticket"]);
});

test("recursion regression: frappe.get_indicator for a live ticket shows On the line without recursing", () => {
	const { frappe, calls } = makeFrappe();
	load(frappe, [LIST]);
	const result = plain(frappe.get_indicator({ acc_call_live: 1 }, "HD Ticket"));
	assert.deepEqual(result, ["On the line", "orange", "acc_call_live,=,1"]);
	assert.equal(calls.getIndicator.length, 1);
});

test("the list keeps a previously registered get_indicator and existing add_fields", () => {
	const { frappe, calls } = makeFrappe();
	frappe.listview_settings["HD Ticket"] = {
		add_fields: ["subject", "acc_call_live"],
		get_indicator: () => ["Custom", "green", "x,=,1"],
	};
	load(frappe, [LIST]);
	const settings = frappe.listview_settings["HD Ticket"];
	assert.deepEqual(plain(settings.add_fields), ["subject", "acc_call_live"]);
	assert.deepEqual(plain(settings.get_indicator({ acc_call_live: 0 })), ["Custom", "green", "x,=,1"]);
	assert.deepEqual(settings.get_indicator({ acc_call_live: 1 })[2], "acc_call_live,=,1");
	assert.deepEqual(plain(frappe.get_indicator({ acc_call_live: 0 }, "HD Ticket")), ["Custom", "green", "x,=,1"]);
	assert.equal(calls.getIndicator.length, 1);
});

test("the Desk list file never writes the protected field, calls the server or uses raw HTML", () => {
	for (const file of [LIST]) {
		const src = readFileSync(file, "utf8");
		for (const banned of [
			"set_value",
			"frappe.call",
			"frappe.db",
			"innerHTML",
			"insertAdjacentHTML",
			"document.write",
			"eval(",
			"localStorage",
			"sessionStorage",
			"fetch(",
			"XMLHttpRequest",
			"console.",
		]) {
			assert.ok(!src.includes(banned), `${file} must not use ${banned}`);
		}
		assert.ok(!/acc_call_live\s*=[^=]/.test(src), `${file} must not assign acc_call_live`);
	}
});

test("hooks.py wires the notice script by its served /assets path and the list file for HD Ticket", () => {
	const hooks = readFileSync(HOOKS, "utf8");
	const served = "/assets/ai_call_center/js/acc_call_notify.js";
	assert.match(hooks, /app_include_js\s*=\s*\["\/assets\/ai_call_center\/js\/acc_call_notify\.js"\]/);
	assert.doesNotMatch(hooks, /app_include_js\s*=\s*\["public\//);
	assert.match(hooks, /doctype_list_js\s*=\s*\{"HD Ticket":\s*"public\/js\/hd_ticket_list\.js"\}/);
	// Frappe serves <app>/public/<path> at /assets/<app>/<path>, so the served path must map onto a shipped file.
	const rel = served.replace("/assets/ai_call_center/", "");
	assert.ok(existsSync(join(PUBLIC_ROOT, rel)), `${served} must map to a file under public/`);
	assert.doesNotThrow(() => readFileSync(NOTIFY));
	assert.doesNotThrow(() => readFileSync(LIST));
});

test("pending: a late positive or error with an older seq is dropped while the current request stays in flight", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	s.clock.advance(TIMEOUT); // seq 1 retired, key back to none
	s.api.handleEscalation(escalation()); // seq 2 in flight
	assert.equal(s.joins.length, 2);
	await reply(s, 0, waitingBody()); // stale positive for seq 1
	assert.equal(s.toasts.size, 0);
	await fail(s, 0, { status: 500 }); // stale error for seq 1 (the same request, once more)
	s.api.handleEscalation(escalation());
	assert.equal(s.joins.length, 2, "seq 2 is still the request in flight: a waiting is coalesced");
	await reply(s, 1, waitingBody());
	assert.equal(s.toasts.size, 1, "the current positive answer still applies");
});

test("open: a stale error with an older seq changes nothing while the current request is in flight", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	await reply(s, 0, waitingBody()); // seq 1 positive, open
	s.clock.advance(POLL); // seq 2 in flight
	s.clock.advance(TIMEOUT); // seq 2 retired at 35 s; tick at 45 s issues seq 3
	s.clock.advance(POLL);
	assert.equal(s.joins.length, 3);
	await fail(s, 1, { status: 500 }); // stale error for retired seq 2
	assert.equal(s.toasts.size, 1, "the open toast stays");
	s.clock.advance(0);
	s.api.handleEscalation(escalation());
	assert.equal(s.joins.length, 3, "seq 3 still in flight: coalesced");
	await reply(s, 2, { call: { phase: "none" } });
	assert.equal(s.toasts.size, 0);
});

test("a network error or a non-ok envelope is an error: pending falls back to none, no toast", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	await networkFail(s, 0);
	assert.equal(s.toasts.size, 0);
	s.api.handleEscalation(escalation());
	assert.equal(s.joins.length, 2, "pending fell back to none after the network error");
	s.joins[1].respond(200, { message: { status: "error", data: { call: { phase: "waiting", call_key: CK, n: 1 } } } });
	await flush();
	assert.equal(s.toasts.size, 0, "an envelope that is not status ok never confirms a toast");
	s.clock.advance(TIMEOUT);
	assert.equal(s.joins.length, 2);
});

test("401 is an error: an open toast stays and polling continues", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	await reply(s, 0, waitingBody());
	s.clock.advance(POLL);
	await fail(s, 1, { status: 401 });
	assert.equal(s.toasts.size, 1, "an unauthorised read is not a terminal answer for the escalation");
	s.clock.advance(POLL);
	assert.equal(s.joins.length, 3, "the next tick retries");
});

test("a toast re-rendered by a re-check keeps the user close: closing it tombstones the key", async () => {
	const s = setup();
	s.api.handleEscalation(escalation());
	await reply(s, 0, waitingBody());
	s.api.handleEscalation(escalation({ epoch: 5 }));
	await reply(s, 1, waitingBody()); // same id: the toast is re-rendered with a fresh close button
	assert.equal(s.calls.toastsCreated, 1);
	s.userClose(toastIdFor("1042", CK, 1));
	assert.equal(s.toasts.size, 0, "the user close removes the toast");
	s.clock.advance(3 * POLL);
	assert.equal(s.joins.length, 2, "the user close tombstoned the key: no poll after it");
	s.api.handleEscalation(escalation());
	assert.equal(s.joins.length, 2, "a later waiting for the closed key issues nothing");
});
