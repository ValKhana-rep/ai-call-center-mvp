// ACC W7 staff notice (Desk only; loaded through app_include_js).
//
// 1. Realtime toast: on acc_call_escalation with status "waiting", a persistent actionable toast opens on the
//    staff member's Desk (frappe.ui.toast, duration 0, same id per ticket so a re-notify updates it in place).
//    Its button opens the HD Ticket Desk form. Status "answered" or "unanswered" dismisses that ticket's toast
//    (notifications.md section 4). Any other status is ignored.
// 2. Form headline: while the protected acc_call_live field is set, the HD Ticket form shows "Customer on the
//    line". The field is read-only for every user; only the trusted runtime writes it.
//
// Text is written through frappe.ui.toast (HTML-escaped) and never taken from the payload: the notice wording is
// fixed on the client, so a payload cannot inject markup or change the wording. The Desk route is built with
// frappe.set_route, not a URL from the payload.
//
// Event and payload names follow acc-receptionist/1 (docs/receptionist/contracts/notifications.md).
(function () {
	"use strict";

	const root = typeof window !== "undefined" ? window : globalThis;

	const ESCALATION_EVENT = "acc_call_escalation"; // user-targeted; payload {ticket_id, status, epoch}
	const STATUS_WAITING = "waiting";
	const STATUS_ANSWERED = "answered";
	const STATUS_UNANSWERED = "unanswered";
	const LIVE_FIELD = "acc_call_live";
	const DOCTYPE = "HD Ticket";
	const TOAST_PREFIX = "acc-call-";
	const TICKET_ID_PATTERN = /^[A-Za-z0-9._-]{1,140}$/;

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

	// Desk copy for the waiting state (dom-contract.md section 4, Desk panel).
	function toastOptions(ticketId) {
		return {
			id: TOAST_PREFIX + ticketId,
			duration: 0,
			closable: true,
			type: "warning",
			message: translate("Caller waiting. Join to take the call."),
			description: `${translate("Ticket")} ${ticketId}`,
			action: {
				label: translate("Open ticket"),
				onclick: () => openTicket(ticketId),
			},
		};
	}

	// Re-notify with the same id updates the one toast in place (frappe.ui.toast contract).
	function showWaiting(ticketId) {
		const handle = frappe.ui.toast(toastOptions(ticketId));
		handles.set(ticketId, handle);
		return handle;
	}

	function dismiss(ticketId) {
		const handle = handles.get(ticketId);
		if (!handle) return false;
		handles.delete(ticketId);
		handle.dismiss();
		return true;
	}

	// Handles acc_call_escalation. Returns the toast handle for "waiting", otherwise null.
	function handleEscalation(payload) {
		const ticketId = ticketIdOf(payload);
		if (!ticketId) return null;
		if (payload.status === STATUS_WAITING) return showWaiting(ticketId);
		if (payload.status === STATUS_ANSWERED || payload.status === STATUS_UNANSWERED) {
			dismiss(ticketId);
		}
		return null;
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
			frappe.realtime.on(ESCALATION_EVENT, handleEscalation);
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
		LIVE_FIELD,
		DOCTYPE,
		ticketIdOf,
		toastOptions,
		handleEscalation,
		dismiss,
		isLive,
		applyHeadline,
		register,
	};

	register();
})();
