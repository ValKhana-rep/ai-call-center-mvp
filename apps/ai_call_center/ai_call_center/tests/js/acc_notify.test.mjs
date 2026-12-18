// W7 staff notice client tests (node:test). The shipped browser files run unchanged inside a vm context with a
// fake `frappe` global. Run: node --test apps/ai_call_center/ai_call_center/tests/js/acc_notify.test.mjs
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

function makeFrappe() {
	const calls = { routes: [], listeners: {}, formOn: [], toastsCreated: 0, dismissed: [], getIndicator: [] };
	const toasts = new Map();
	const frappe = {
		ui: {
			toast(opts) {
				const existing = toasts.get(opts.id);
				if (existing) {
					existing.opts = { ...existing.opts, ...opts };
					return existing;
				}
				calls.toastsCreated += 1;
				const handle = {
					id: opts.id,
					opts: { ...opts },
					dismissed: false,
					dismiss() {
						this.dismissed = true;
						calls.dismissed.push(this.id);
						toasts.delete(this.id);
					},
				};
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
			on(event, cb) {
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

function load(frappe, files = [NOTIFY]) {
	const ctx = { frappe, __: (s) => s, console };
	ctx.window = ctx;
	vm.createContext(ctx);
	for (const file of files) {
		vm.runInContext(readFileSync(file, "utf8"), ctx, { filename: file });
	}
	return ctx;
}

const escalation = (over = {}) => ({ ticket_id: "1042", status: "waiting", epoch: 1, ...over });

test("waiting opens one persistent actionable toast on the Desk ticket", () => {
	const { frappe, calls, toasts } = makeFrappe();
	const ctx = load(frappe);
	const handle = ctx.AccNotify.handleEscalation(escalation());
	assert.ok(handle);
	const opts = handle.opts;
	assert.equal(opts.id, "acc-call-1042");
	assert.equal(opts.duration, 0);
	assert.equal(opts.type, "warning");
	assert.equal(opts.closable, true);
	assert.equal(opts.message, WAITING_TEXT);
	assert.equal(opts.description, "Ticket 1042");
	assert.equal(opts.action.label, "Open ticket");
	assert.equal(toasts.size, 1);
	opts.action.onclick();
	assert.deepEqual(plain(calls.routes), [["Form", "HD Ticket", "1042"]]);
});

test("payload text is never shown: the notice wording is fixed on the client", () => {
	const { frappe } = makeFrappe();
	const ctx = load(frappe);
	const handle = ctx.AccNotify.handleEscalation(
		escalation({ message: "<img src=x onerror=alert(1)> call Jane on 555", join_url: "https://x.example" })
	);
	assert.equal(handle.opts.message, WAITING_TEXT);
	assert.ok(!JSON.stringify(handle.opts).includes("onerror"));
	assert.ok(!JSON.stringify(handle.opts).includes("example"));
});

test("a re-notify for the same ticket updates the one toast in place", () => {
	const { frappe, calls, toasts } = makeFrappe();
	const ctx = load(frappe);
	const first = ctx.AccNotify.handleEscalation(escalation());
	const second = ctx.AccNotify.handleEscalation(escalation({ epoch: 2 }));
	assert.equal(first, second);
	assert.equal(calls.toastsCreated, 1);
	assert.equal(toasts.size, 1);
});

test("answered dismisses that ticket's toast", () => {
	const { frappe, calls, toasts } = makeFrappe();
	const ctx = load(frappe);
	ctx.AccNotify.handleEscalation(escalation());
	assert.equal(ctx.AccNotify.handleEscalation(escalation({ ticket_id: "9999", status: "answered" })), null);
	assert.equal(toasts.size, 1, "an answered event for another ticket leaves this toast alone");
	assert.equal(ctx.AccNotify.handleEscalation(escalation({ status: "answered" })), null);
	assert.deepEqual(plain(calls.dismissed), ["acc-call-1042"]);
	assert.equal(toasts.size, 0);
});

test("unanswered dismisses the toast and never opens an error toast", () => {
	const { frappe, calls, toasts } = makeFrappe();
	const ctx = load(frappe);
	ctx.AccNotify.handleEscalation(escalation());
	assert.equal(ctx.AccNotify.handleEscalation(escalation({ status: "unanswered" })), null);
	assert.deepEqual(plain(calls.dismissed), ["acc-call-1042"]);
	assert.equal(toasts.size, 0);
	assert.equal(calls.toastsCreated, 1);
});

test("unanswered with no open toast is a no-op", () => {
	const { frappe, calls } = makeFrappe();
	const ctx = load(frappe);
	assert.equal(ctx.AccNotify.handleEscalation(escalation({ status: "unanswered" })), null);
	assert.equal(calls.toastsCreated, 0);
	assert.equal(calls.dismissed.length, 0);
});

test("statuses outside waiting, answered and unanswered are ignored", () => {
	const { frappe, calls } = makeFrappe();
	const ctx = load(frappe);
	ctx.AccNotify.handleEscalation(escalation());
	for (const status of [undefined, "", "resolved", "WAITING", "state:answered", 7]) {
		assert.equal(ctx.AccNotify.handleEscalation(escalation({ status })), null, String(status));
	}
	assert.equal(calls.toastsCreated, 1);
	assert.equal(calls.dismissed.length, 0);
});

test("the old state field is not read: only status drives the toast", () => {
	const { frappe } = makeFrappe();
	const ctx = load(frappe);
	const ignored = ctx.AccNotify.handleEscalation({ ticket_id: "1042", state: "unanswered" });
	assert.equal(ignored, null);
});

test("malformed ticket ids never produce a toast", () => {
	const { frappe, calls } = makeFrappe();
	const ctx = load(frappe);
	const bad = [
		null,
		undefined,
		{},
		{ ticket_id: "" },
		{ ticket_id: "   " },
		{ ticket_id: 1042 },
		{ ticket_id: "../../app" },
		{ ticket_id: "10 42" },
		{ ticket_id: "<script>" },
		{ ticket_id: "x".repeat(141) },
	];
	for (const payload of bad) {
		assert.equal(ctx.AccNotify.handleEscalation({ ...payload, status: "waiting" }), null, JSON.stringify(payload));
	}
	assert.equal(calls.toastsCreated, 0);
});

test("dismiss of an unknown ticket is a no-op", () => {
	const { frappe, calls, toasts } = makeFrappe();
	const ctx = load(frappe);
	ctx.AccNotify.handleEscalation(escalation());
	assert.equal(ctx.AccNotify.dismiss("9999"), false);
	assert.equal(toasts.size, 1);
	assert.equal(ctx.AccNotify.dismiss("1042"), true);
	assert.equal(ctx.AccNotify.dismiss("1042"), false);
	assert.deepEqual(plain(calls.dismissed), ["acc-call-1042"]);
});

test("waiting again after an answered dismissal opens a fresh toast", () => {
	const { frappe, calls } = makeFrappe();
	const ctx = load(frappe);
	ctx.AccNotify.handleEscalation(escalation());
	ctx.AccNotify.handleEscalation(escalation({ status: "answered" }));
	ctx.AccNotify.handleEscalation(escalation());
	assert.equal(calls.toastsCreated, 2);
});

test("only the escalation event is subscribed; acc_call_resolved is not used", () => {
	const { frappe, calls, toasts } = makeFrappe();
	const ctx = load(frappe);
	// a second run in the same window (hot reload) must not double-register
	vm.runInContext(readFileSync(NOTIFY, "utf8"), ctx, { filename: NOTIFY });
	assert.deepEqual(Object.keys(calls.listeners), ["acc_call_escalation"]);
	assert.equal(calls.listeners["acc_call_escalation"].length, 1);
	calls.listeners["acc_call_escalation"][0](escalation());
	assert.equal(toasts.size, 1);
	calls.listeners["acc_call_escalation"][0](escalation({ status: "answered" }));
	assert.equal(toasts.size, 0);
	assert.equal(typeof ctx.AccNotify.register, "function");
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

test("the Desk-only files never write the protected field, call the server or use raw HTML", () => {
	for (const file of [NOTIFY, LIST]) {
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
