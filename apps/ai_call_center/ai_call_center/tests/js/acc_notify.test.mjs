// W7 staff notice client tests (node:test). The shipped browser files run unchanged inside a vm context with a
// fake `frappe` global. Run: node --test apps/ai_call_center/ai_call_center/tests/js/
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

// Arrays created inside the vm realm have another prototype; compare plain copies.
const plain = (value) => JSON.parse(JSON.stringify(value));

const here = (rel) => fileURLToPath(new URL(rel, import.meta.url));
const NOTIFY = here("../../public/js/acc_call_notify.js");
const LIST = here("../../public/js/hd_ticket_list.js");
const HOOKS = here("../../hooks.py");

function makeFrappe() {
	const calls = { routes: [], listeners: {}, formOn: [], toastsCreated: 0, dismissed: [] };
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
		get_indicator(doc, doctype) {
			return [`default:${doctype}`, "blue", "status,=,Open"];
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

const escalation = (over = {}) => ({ ticket_id: "1042", message: "ignored", join_url: "x", ...over });

test("escalation opens one persistent actionable toast on the Desk ticket", () => {
	const { frappe, calls, toasts } = makeFrappe();
	const ctx = load(frappe);
	const handle = ctx.AccNotify.showEscalation(escalation());
	assert.ok(handle);
	const opts = handle.opts;
	assert.equal(opts.id, "acc-call-1042");
	assert.equal(opts.duration, 0);
	assert.equal(opts.type, "warning");
	assert.equal(opts.closable, true);
	assert.equal(opts.message, "A caller is waiting for a human.");
	assert.equal(opts.description, "Ticket 1042");
	assert.equal(opts.action.label, "Open ticket");
	assert.equal(toasts.size, 1);
	opts.action.onclick();
	assert.deepEqual(plain(calls.routes), [["Form", "HD Ticket", "1042"]]);
});

test("payload text is never shown: the notice wording is fixed on the client", () => {
	const { frappe } = makeFrappe();
	const ctx = load(frappe);
	const handle = ctx.AccNotify.showEscalation(
		escalation({ message: "<img src=x onerror=alert(1)> call Jane on 555" })
	);
	assert.equal(handle.opts.message, "A caller is waiting for a human.");
	assert.ok(!JSON.stringify(handle.opts).includes("onerror"));
});

test("a re-notify for the same ticket updates the one toast in place", () => {
	const { frappe, calls, toasts } = makeFrappe();
	const ctx = load(frappe);
	const first = ctx.AccNotify.showEscalation(escalation());
	const second = ctx.AccNotify.showEscalation(escalation());
	assert.equal(first, second);
	assert.equal(calls.toastsCreated, 1);
	assert.equal(toasts.size, 1);
});

test("unanswered state turns the same toast into an error that says nobody joined", () => {
	const { frappe } = makeFrappe();
	const ctx = load(frappe);
	ctx.AccNotify.showEscalation(escalation());
	const handle = ctx.AccNotify.showEscalation(escalation({ state: "unanswered" }));
	assert.equal(handle.opts.type, "error");
	assert.equal(handle.opts.message, "Caller is still waiting. Nobody has joined the call.");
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
		assert.equal(ctx.AccNotify.showEscalation(payload), null, JSON.stringify(payload));
	}
	assert.equal(calls.toastsCreated, 0);
});

test("a resolved event dismisses that ticket's toast; unknown resolves are no-ops", () => {
	const { frappe, calls, toasts } = makeFrappe();
	const ctx = load(frappe);
	ctx.AccNotify.showEscalation(escalation());
	assert.equal(ctx.AccNotify.resolve({ ticket_id: "9999" }), false);
	assert.equal(toasts.size, 1);
	assert.equal(ctx.AccNotify.resolve({ ticket_id: "1042" }), true);
	assert.deepEqual(plain(calls.dismissed), ["acc-call-1042"]);
	assert.equal(toasts.size, 0);
	assert.equal(ctx.AccNotify.resolve({ ticket_id: "1042" }), false);
});

test("a re-notify after the staff member closed the toast opens a fresh one", () => {
	const { frappe, calls } = makeFrappe();
	const ctx = load(frappe);
	ctx.AccNotify.showEscalation(escalation());
	ctx.AccNotify.resolve(escalation());
	ctx.AccNotify.showEscalation(escalation());
	assert.equal(calls.toastsCreated, 2);
});

test("realtime listeners are registered once and route to the handlers", () => {
	const { frappe, calls, toasts } = makeFrappe();
	const ctx = load(frappe);
	// a second run in the same window (hot reload) must not double-register
	vm.runInContext(readFileSync(NOTIFY, "utf8"), ctx, { filename: NOTIFY });
	assert.equal(calls.listeners["acc_call_escalation"].length, 1);
	assert.equal(calls.listeners["acc_call_resolved"].length, 1);
	calls.listeners["acc_call_escalation"][0](escalation());
	assert.equal(toasts.size, 1);
	calls.listeners["acc_call_resolved"][0]({ ticket_id: "1042" });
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

test("the Desk list shows On the line for live calls and keeps the default otherwise", () => {
	const { frappe } = makeFrappe();
	load(frappe, [LIST]);
	const settings = frappe.listview_settings["HD Ticket"];
	assert.deepEqual(plain(settings.add_fields), ["acc_call_live"]);
	assert.deepEqual(plain(settings.get_indicator({ acc_call_live: 1 })), [
		"On the line",
		"orange",
		"acc_call_live,=,1",
	]);
	assert.deepEqual(plain(settings.get_indicator({ acc_call_live: 0, status: "Open" })), [
		"default:HD Ticket",
		"blue",
		"status,=,Open",
	]);
});

test("the list keeps a previously registered get_indicator and existing add_fields", () => {
	const { frappe } = makeFrappe();
	frappe.listview_settings["HD Ticket"] = {
		add_fields: ["subject", "acc_call_live"],
		get_indicator: () => ["Custom", "green", "x,=,1"],
	};
	load(frappe, [LIST]);
	const settings = frappe.listview_settings["HD Ticket"];
	assert.deepEqual(plain(settings.add_fields), ["subject", "acc_call_live"]);
	assert.deepEqual(plain(settings.get_indicator({ acc_call_live: 0 })), ["Custom", "green", "x,=,1"]);
	assert.deepEqual(settings.get_indicator({ acc_call_live: 1 })[2], "acc_call_live,=,1");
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

test("hooks.py wires the notice script as app_include_js and the list file for HD Ticket", () => {
	const hooks = readFileSync(HOOKS, "utf8");
	assert.match(hooks, /app_include_js\s*=\s*\["public\/js\/acc_call_notify\.js"\]/);
	assert.match(hooks, /doctype_list_js\s*=\s*\{"HD Ticket":\s*"public\/js\/hd_ticket_list\.js"\}/);
	assert.doesNotThrow(() => readFileSync(NOTIFY));
	assert.doesNotThrow(() => readFileSync(LIST));
});
