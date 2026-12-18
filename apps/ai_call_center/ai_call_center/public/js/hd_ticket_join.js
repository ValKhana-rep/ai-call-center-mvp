// Desk HD Ticket call panel (S2-2, W6). Replaces the 16-line "Join AI call" new-tab button.
//
// The panel shows only while the server reports a call for this ticket (call_panel.join_view answers with
// phase "waiting" or "transferred"; the panel does not guess from ai_handoff_status, because Hold and
// Resume are needed after `transferred`). The call core and the panel load on demand through frappe.require,
// so Desk pages that never open a warm-transfer ticket never download the LiveKit bundle.
//
// Frappe's frappe.call passes the CSRF token and the session; the panel only sees the reply envelope.
(() => {
	const ASSET = "/assets/ai_call_center/js/";
	const FILES = [
		`${ASSET}call/vendor/livekit-client.umd.js`,
		`${ASSET}call/acc-call-core.js`,
		`${ASSET}desk_call_panel.js`,
		"/assets/ai_call_center/css/desk_call_panel.css",
	];
	const SECTION_LABEL = __("AI receptionist call");
	const LEAVE_TEXT = __("Leave this ticket? Your connection to the caller ends and the caller goes back to the AI receptionist.");
	let assets = null;
	// The one mounted panel on screen: { name, panelState }. Used by the router guard below.
	let active = null;

	// Sequential on purpose: the core reads window.LivekitClient, and the panel reads window.AccCall.
	function loadAssets() {
		if (!assets) {
			assets = FILES.reduce((chain, file) => chain.then(() => frappe.require(file)), Promise.resolve()).catch((err) => {
				assets = null; // a later refresh may retry
				throw err;
			});
		}
		return assets;
	}

	// type is "GET" for the read-only view and config methods, "POST" otherwise.
	function serverCall(method, args, type) {
		return new Promise((resolve, reject) => {
			frappe.call({
				method,
				args,
				type: type || "POST",
				freeze: false,
				// silent: Frappe would otherwise show a red msgprint for the expected 404 (no call) and 403 replies
				// before the error callback runs. The callers handle every reply themselves.
				silent: true,
				callback: (r) => resolve(r && r.message),
				error: (err) => reject(err),
			});
		});
	}

	// Puts the panel element into a Desk dashboard section, again if the dashboard re-rendered and removed it.
	// hidden=false: the section is shown or hidden by the visibility toggle below (Frappe's hidden=true
	// adds the hide-control class, which the toggle would never remove).
	function ensureSection(frm, panelState) {
		const body = panelState.body;
		if (body && document.body.contains(body[0])) return;
		const section = frm.dashboard.add_section("", SECTION_LABEL, "custom", false);
		panelState.body = $(section);
		panelState.body[0].appendChild(panelState.panel.element);
		panelState.holder = panelState.body.closest(".form-dashboard-section");
		if (!panelState.holder.length) panelState.holder = panelState.body;
	}

	function destroyPanel(panelState) {
		const panel = panelState.panel;
		panelState.panel = null;
		panelState.body = null;
		panelState.holder = null;
		if (panel) panel.destroy();
	}

	// Leaving the ticket route (Desk SPA navigation) must not leave the call and the microphone running
	// without controls. In a call: confirm first; leaving is destroyed (hangs up and releases the grant), and
	// declining brings the user back to the ticket. Not in a call: the panel is simply torn down.
	function onRouteChange() {
		if (!active) return;
		const route = frappe.get_route ? frappe.get_route() : [];
		if (route && route[0] === "Form" && route[1] === "HD Ticket" && route[2] === active.name) return;
		const current = active;
		const panel = current.panelState.panel;
		if (!panel) {
			active = null;
			return;
		}
		if (!panel.inCall) {
			active = null;
			destroyPanel(current.panelState);
			return;
		}
		frappe.confirm(
			LEAVE_TEXT,
			() => {
				if (active === current) active = null;
				destroyPanel(current.panelState);
			},
			() => {
				frappe.set_route("Form", "HD Ticket", current.name);
			}
		);
	}
	if (frappe.router && typeof frappe.router.on === "function") frappe.router.on("change", onRouteChange);

	// The open form's realtime ping (acc_call_state, contentless): re-read join_view on the mounted panel.
	if (frappe.realtime && typeof frappe.realtime.on === "function") {
		frappe.realtime.on("acc_call_state", () => {
			if (active && active.panelState.panel) active.panelState.panel.ping();
		});
	}

	async function mount(frm, panelState) {
		await loadAssets();
		const Panel = window.AccDeskCallPanel;
		panelState.panel = Panel.createDeskCallPanel({
			AccCall: window.AccCall,
			document,
			window,
			ticketId: frm.doc.name,
			frappeCall: serverCall,
			csrfToken: () => frappe.csrf_token,
			onVisibility: (visible) => {
				if (panelState.holder) panelState.holder.toggleClass("hide-control", !visible);
			},
		});
		ensureSection(frm, panelState);
		await panelState.panel.refresh();
	}

	frappe.ui.form.on("HD Ticket", {
		refresh(frm) {
			if (frm.is_new()) return;
			if (frm.doc.ai_handoff_type !== "warm_transfer") return;
			frm.__acc_desk_call = frm.__acc_desk_call || {};
			const panelState = frm.__acc_desk_call;
			active = { name: frm.doc.name, panelState };
			if (!panelState.panel) {
				if (panelState.mounting) return;
				panelState.mounting = true;
				mount(frm, panelState)
					.catch(() => {
						// the assets did not load: the form works without the panel
					})
					.finally(() => {
						panelState.mounting = false;
					});
				return;
			}
			ensureSection(frm, panelState);
			panelState.panel.refresh();
		},
	});
})();
