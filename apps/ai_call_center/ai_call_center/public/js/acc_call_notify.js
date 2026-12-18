// ACC W7 staff notice (Desk only; loaded through app_include_js).
//
// 1. Realtime toast: a waiting ping on acc_call_escalation (sent by calls.set_call_live after its commit, with its
//    epoch) only starts a per-escalation check. A toast keyed acc-call-<ticket>-<call_key>-<n> opens only when
//    call_panel.join_view answers phase "waiting" for that same call_key and n (notifications.md section 5). An open
//    toast re-checks join_view every 15 s and closes at the first negative answer. answered and unanswered dismiss
//    the toast with that exact key, and every dismissal tombstones the key for the page session.
// 2. Form headline: while the protected acc_call_live field is set, the HD Ticket form shows "Customer on the
//    line". The field is read-only for every user; only the trusted runtime writes it.
//
// The toast is a hint, never the authority: Join sends the call_key and n from join_view to request_grant.
// Text is written through frappe.ui.toast (HTML-escaped) and never taken from the payload. The Desk route is built
// with frappe.set_route, not a URL from the payload. The only server call is the GET join_view read.
//
// Event and payload names follow acc-receptionist/1 (docs/receptionist/contracts/notifications.md).
(function () {
	"use strict";

	const root = typeof window !== "undefined" ? window : globalThis;

	const ESCALATION_EVENT = "acc_call_escalation"; // user-targeted; payload {ticket_id, call_key, n, status, epoch}
	const STATUS_WAITING = "waiting";
	const STATUS_ANSWERED = "answered";
	const STATUS_UNANSWERED = "unanswered";
	const LIVE_FIELD = "acc_call_live";
	const DOCTYPE = "HD Ticket";
	const TOAST_PREFIX = "acc-call-";
	const JOIN_VIEW_METHOD = "ai_call_center.api.call_panel.join_view";
	const POLL_MS = 15000; // open toasts re-check join_view this often (notifications.md section 5)
	const JOIN_VIEW_TIMEOUT_MS = 20000; // client timeout of one join_view request
	const TICKET_ID_PATTERN = /^[A-Za-z0-9._-]{1,140}$/;
	const CALL_KEY_PATTERN = /^[A-Za-z0-9_-]{1,80}$/;

	// Per-key states (notifications.md section 5, "Per-key state").
	const NONE = "none";
	const PENDING = "pending";
	const OPEN = "open";
	const TOMBSTONED = "tombstoned";

	// Answers to one join_view request.
	const POSITIVE = "positive";
	const NEGATIVE = "negative";
	const ERROR = "error";

	const translate = (text) => (typeof __ === "function" ? __(text) : text);

	function ticketIdOf(payload) {
		if (!payload || typeof payload.ticket_id !== "string") return null;
		const id = payload.ticket_id.trim();
		return TICKET_ID_PATTERN.test(id) ? id : null;
	}

	function callKeyOf(payload) {
		if (!payload || typeof payload.call_key !== "string") return null;
		return CALL_KEY_PATTERN.test(payload.call_key) ? payload.call_key : null;
	}

	function escalationNumberOf(payload) {
		return payload && Number.isSafeInteger(payload.n) && payload.n >= 1 ? payload.n : null;
	}

	function isEpoch(value) {
		return Number.isSafeInteger(value) && value >= 0;
	}

	function openTicket(ticketId) {
		frappe.set_route("Form", DOCTYPE, ticketId);
	}

	function toastIdOf(ticketId, callKey, n) {
		return `${TOAST_PREFIX}${ticketId}-${callKey}-${n}`;
	}

	// Desk copy for the waiting state (dom-contract.md section 4, Desk panel).
	function toastOptions(ticketId, callKey, n) {
		return {
			id: toastIdOf(ticketId, callKey, n),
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

	// The pinned frappe.ui.toast has no onClose option: its close button only runs the internal dismiss. Frappe
	// re-renders the toast on every update, so the close button is bound again after each call.
	function bindUserClose(handle, onUserClose) {
		if (!handle || !handle.$el) return;
		handle.$el.find(".es-toast__close").on("click", onUserClose);
	}

	// Maps a join_view answer for escalation (callKey, n) to positive or negative. Only a 200 answer is classified
	// here; failures go through classifyFailure.
	function classifyAnswer(body, callKey, n) {
		const call = body && body.call;
		if (call && call.phase === "waiting" && call.call_key === callKey && Number(call.n) === n) return POSITIVE;
		return NEGATIVE; // any other answer from the server (another phase, another escalation)
	}

	// 403 and 404 are negative (the escalation is not visible or not waiting for this user); other failures are errors.
	function classifyFailure(err) {
		const status = err && (err.status ?? err.httpStatus);
		if (status === 403 || status === 404) return NEGATIVE;
		return ERROR;
	}

	// Per-key state machine. deps: joinView(ticket) -> Promise of the join_view body (rejects with {status} on a
	// failure), showToast(options) -> handle with dismiss(), scheduler {setTimeout, clearTimeout, setInterval,
	// clearInterval}, optional pollMs and timeoutMs. Keys are kept for the whole page session (no eviction).
	function createNotifyMachine(deps) {
		const sched = deps.scheduler;
		const pollMs = deps.pollMs ?? POLL_MS;
		const timeoutMs = deps.timeoutMs ?? JOIN_VIEW_TIMEOUT_MS;
		const keys = new Map();

		function entryFor(ticket, callKey, n) {
			const k = `${ticket}|${callKey}|${n}`;
			let e = keys.get(k);
			if (!e) {
				e = {
					ticket,
					callKey,
					n,
					state: NONE,
					seq: 0,
					inFlight: 0, // seq of the join_view request in flight; 0 when none
					requestTimer: null,
					pollTimer: null,
					handle: null,
				};
				keys.set(k, e);
			}
			return e;
		}

		function clearRequest(e) {
			if (e.requestTimer !== null) {
				sched.clearTimeout(e.requestTimer);
				e.requestTimer = null;
			}
			e.inFlight = 0;
		}

		function stopPoll(e) {
			if (e.pollTimer !== null) {
				sched.clearInterval(e.pollTimer);
				e.pollTimer = null;
			}
		}

		function startPoll(e) {
			if (e.pollTimer === null) e.pollTimer = sched.setInterval(() => tick(e), pollMs);
		}

		// Terminal for the key: the state is set first, so the toast's own close callback is a no-op.
		function tombstone(e) {
			clearRequest(e);
			stopPoll(e);
			e.state = TOMBSTONED;
			const handle = e.handle;
			e.handle = null;
			if (handle) handle.dismiss();
		}

		function showToast(e) {
			e.handle = deps.showToast(toastOptions(e.ticket, e.callKey, e.n));
			bindUserClose(e.handle, () => userClosed(e));
		}

		function settle(e, seq, answer) {
			if (answer === NEGATIVE) {
				// A negative answer applies whatever its seq: the closure of the key is terminal on the server.
				if (e.state !== TOMBSTONED) tombstone(e);
				return;
			}
			// A positive or error answer applies only while its request is the one in flight.
			if (e.inFlight !== seq) return;
			clearRequest(e);
			if (answer === POSITIVE) {
				if (e.state === PENDING) {
					showToast(e);
					e.state = OPEN;
					startPoll(e);
				} else if (e.state === OPEN) {
					showToast(e); // same id: updates the toast in place
				}
				return;
			}
			// error: pending falls back to none; an open toast stays and the next tick retries.
			if (e.state === PENDING) e.state = NONE;
		}

		function issue(e) {
			e.seq += 1;
			const seq = e.seq;
			e.inFlight = seq;
			e.requestTimer = sched.setTimeout(() => {
				e.requestTimer = null;
				timedOut(e, seq);
			}, timeoutMs);
			let request;
			try {
				request = Promise.resolve(deps.joinView(e.ticket));
			} catch (err) {
				request = Promise.reject(err);
			}
			request.then(
				(body) => settle(e, seq, classifyAnswer(body, e.callKey, e.n)),
				(err) => settle(e, seq, classifyFailure(err)),
			);
		}

		// Client timeout: retires the seq, so its late answer is stale (a late negative still applies).
		function timedOut(e, seq) {
			if (e.inFlight !== seq) return;
			clearRequest(e);
			if (e.state === PENDING) e.state = NONE;
		}

		function tick(e) {
			if (e.state === OPEN && e.inFlight === 0) issue(e);
		}

		function waiting(ticket, callKey, n) {
			const e = entryFor(ticket, callKey, n);
			if (e.state === NONE) {
				issue(e);
				e.state = PENDING;
			} else if (e.state === OPEN) {
				if (e.inFlight === 0) issue(e); // otherwise coalesced into the request in flight
			}
			// PENDING: coalesced. TOMBSTONED: nothing.
		}

		function terminal(ticket, callKey, n) {
			const e = entryFor(ticket, callKey, n);
			if (e.state !== TOMBSTONED) tombstone(e);
		}

		// The user closed the toast: only an open toast can be closed by the user.
		function userClosed(e) {
			if (e.state !== OPEN) return;
			e.handle = null;
			tombstone(e);
		}

		return {
			waiting,
			terminal,
			userClosed: (ticket, callKey, n) => {
				const e = keys.get(`${ticket}|${callKey}|${n}`);
				if (e) userClosed(e);
			},
			snapshot: (ticket, callKey, n) => {
				const e = keys.get(`${ticket}|${callKey}|${n}`);
				return e ? { state: e.state, seq: e.seq, inFlight: e.inFlight } : { state: NONE, seq: 0, inFlight: 0 };
			},
		};
	}

	function browserScheduler() {
		return {
			setTimeout: (fn, ms) => root.setTimeout(fn, ms),
			clearTimeout: (id) => root.clearTimeout(id),
			setInterval: (fn, ms) => root.setInterval(fn, ms),
			clearInterval: (id) => root.clearInterval(id),
		};
	}

	// One GET to join_view through the caller's own permissions (same-origin session). Resolves with the data of the
	// boundary envelope; rejects with {status}: the HTTP status, or null when the body is not an ok envelope. fetch is
	// used because the pinned frappe.call error handlers for 401, 403, 404 and 5xx pass no status to the caller.
	function requestJoinView(ticket) {
		const url = `/api/method/${JOIN_VIEW_METHOD}?ticket_id=${encodeURIComponent(ticket)}`;
		return fetch(url, { method: "GET", credentials: "same-origin", headers: { Accept: "application/json" } })
			.then((response) => {
				if (response.status !== 200) return Promise.reject({ status: response.status });
				return response.json();
			})
			.then((body) => {
				const envelope = body && body.message;
				if (!envelope || envelope.status !== "ok" || !envelope.data) return Promise.reject({ status: null });
				return envelope.data;
			});
	}

	let machine = null;

	function ensureMachine() {
		if (!machine) {
			machine = createNotifyMachine({
				joinView: requestJoinView,
				showToast: (options) => frappe.ui.toast(options),
				scheduler: browserScheduler(),
			});
		}
		return machine;
	}

	// Handles acc_call_escalation. "waiting" needs a valid epoch; "answered" and "unanswered" end the key.
	function handleEscalation(payload) {
		const ticketId = ticketIdOf(payload);
		const callKey = callKeyOf(payload);
		const n = escalationNumberOf(payload);
		if (!ticketId || !callKey || n === null) return false;
		if (payload.status === STATUS_WAITING) {
			if (!isEpoch(payload.epoch)) return false;
			ensureMachine().waiting(ticketId, callKey, n);
			return true;
		}
		if (payload.status === STATUS_ANSWERED || payload.status === STATUS_UNANSWERED) {
			ensureMachine().terminal(ticketId, callKey, n);
			return true;
		}
		return false;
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

	// This script loads before frappe.realtime.init() (which startup runs), and RealTimeClient.on() ignores a listener
	// while no socket exists. Subscribe only once the socket is there; the flag is set only after a real subscription.
	function listenRealtime() {
		if (root.__accCallNotifyListening) return true;
		const realtime = typeof frappe !== "undefined" ? frappe.realtime : null;
		if (!realtime || !realtime.socket) return false;
		realtime.on(ESCALATION_EVENT, handleEscalation);
		root.__accCallNotifyListening = true;
		return true;
	}

	function register() {
		if (typeof frappe === "undefined") return false;
		if (!listenRealtime() && !root.__accCallNotifyAppReady && typeof $ === "function") {
			// app_ready fires after frappe.realtime.init() in Desk startup.
			root.__accCallNotifyAppReady = true;
			$(document).on("app_ready", listenRealtime);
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
		JOIN_VIEW_METHOD,
		POLL_MS,
		JOIN_VIEW_TIMEOUT_MS,
		ticketIdOf,
		toastIdOf,
		toastOptions,
		classifyAnswer,
		classifyFailure,
		createNotifyMachine,
		handleEscalation,
		isLive,
		applyHeadline,
		register,
	};

	register();
})();
