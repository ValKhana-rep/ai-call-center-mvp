// ACC W7 staff notice (Desk only; loaded through app_include_js).
//
// 1. Realtime toast: when a call needs a human, a persistent actionable toast opens on the staff member's
//    Desk (frappe.ui.toast, duration 0, same id per ticket so a re-notify updates it in place). Its button opens
//    the HD Ticket Desk form. A resolved event dismisses it.
// 2. Form headline: while the protected acc_call_live field is set, the HD Ticket form shows "Customer on the
//    line". The field is read-only for every user; only the trusted runtime writes it.
//
// Text is written through frappe.ui.toast (HTML-escaped) and never taken from the payload: the caller-facing
// notice text is fixed on the client, so a payload cannot inject markup or change the wording. The Desk
// route is built with frappe.set_route, not a URL from the payload.
//
// Event names and payload fields are the W7 contract assumptions listed in the commit message; confirm them
// against S1-9 before merge.
(function () {
	"use strict";

	const root = typeof window !== "undefined" ? window : globalThis;

	const ESCALATION_EVENT = "acc_call_escalation"; // user-targeted; payload {ticket_id, state?, message?, join_url?}
	const RESOLVED_EVENT = "acc_call_resolved"; // user-targeted; payload {ticket_id}
	const LIVE_FIELD = "acc_call_live";
	const DOCTYPE = "HD Ticket";
	const TOAST_PREFIX = "acc-call-";
	const TICKET_ID_PATTERN = /^[A-Za-z0-9._-]{1,140}$/;
	const UNANSWERED = "unanswered";

	const handles = new Map(); // ticket id -> toast handle, for dismissal

	const translate = (text) => (typeof __ === "function" ? __(text) : text);

	function ticketIdOf(payload) {
		if (!payload || typeof payload.ticket_id !== "string") return null;
		const id = payload.ticket_id.trim();
		return TICKET_ID_PATTERN.test(id) ? id : null;
	}

	function openTicket(ticketId) {
		frappe.set_route("Form", DOCTYPE, ticketId);
	}

	function toastOptions(ticketId, unanswered) {
		return {
			id: TOAST_PREFIX + ticketId,
			duration: 0,
			closable: true,
			type: unanswered ? "error" : "warning",
			message: unanswered
				? translate("Caller is still waiting. Nobody has joined the call.")
				: translate("A caller is waiting for a human."),
			description: `${translate("Ticket")} ${ticketId}`,
			action: {
				label: translate("Open ticket"),
				onclick: () => openTicket(ticketId),
			},
		};
	}

	// Re-notify with the same id updates the one toast in place (frappe.ui.toast contract).
	function showEscalation(payload) {
		const ticketId = ticketIdOf(payload);
		if (!ticketId) return null;
		const unanswered = payload.state === UNANSWERED;
		const handle = frappe.ui.toast(toastOptions(ticketId, unanswered));
		handles.set(ticketId, handle);
		return handle;
	}

	function resolve(payload) {
		const ticketId = ticketIdOf(payload);
		if (!ticketId) return false;
		const handle = handles.get(ticketId);
		if (!handle) return false;
		handles.delete(ticketId);
		handle.dismiss();
		return true;
	}

	function isLive(doc) {
		return Boolean(doc && doc[LIVE_FIELD]);
	}

	// Shows the headline only while the call is live, and clears only the headline this script set.
	function applyHeadline(frm) {
		if (!frm || !frm.doc) return;
		if (typeof frm.is_new === "function" && frm.is_new()) return;
		if (isLive(frm.doc)) {
			frm.dashboard.set_headline_alert(translate("Customer on the line"), "orange", true);
			frm.__acc_call_headline = true;
		} else if (frm.__acc_call_headline) {
			frm.dashboard.clear_headline();
			frm.__acc_call_headline = false;
		}
	}

	function register() {
		if (typeof frappe === "undefined") return false;
		if (frappe.realtime && !root.__accCallNotifyListening) {
			root.__accCallNotifyListening = true;
			frappe.realtime.on(ESCALATION_EVENT, showEscalation);
			frappe.realtime.on(RESOLVED_EVENT, resolve);
		}
		if (frappe.ui && frappe.ui.form && !root.__accCallNotifyForm) {
			root.__accCallNotifyForm = true;
			frappe.ui.form.on(DOCTYPE, {
				refresh: applyHeadline,
			});
		}
		return true;
	}

	root.AccNotify = {
		ESCALATION_EVENT,
		RESOLVED_EVENT,
		LIVE_FIELD,
		DOCTYPE,
		ticketIdOf,
		toastOptions,
		showEscalation,
		resolve,
		isLive,
		applyHeadline,
		register,
	};

	register();
})();
