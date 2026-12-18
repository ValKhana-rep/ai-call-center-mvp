// Desk HD Ticket call panel (S2-2, W6). Replaces the 16-line "Join AI call" new-tab button.
//
// The panel shows only while the server reports a live call for this ticket (join_view answers; the
// panel does not guess from ai_handoff_status, because Hold and Resume are needed after `transferred`).
// The call core and the panel load on demand through frappe.require, so Desk pages that never open a
// warm-transfer ticket never download the LiveKit bundle.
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
	let assets = null;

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

	function serverCall(method, args) {
		return new Promise((resolve, reject) => {
			frappe.call({
				method,
				args,
				freeze: false,
				callback: (r) => resolve(r && r.message),
				error: (err) => reject(err),
			});
		});
	}

	function confirmAction(text) {
		return new Promise((resolve) => {
			frappe.confirm(
				text,
				() => resolve(true),
				() => resolve(false)
			);
		});
	}

	// Puts the panel element into a Desk dashboard section, again if the dashboard re-rendered and removed it.
	function ensureSection(frm, panelState) {
		const body = panelState.body;
		if (body && document.body.contains(body[0])) return;
		const section = frm.dashboard.add_section("", SECTION_LABEL, "custom", true);
		panelState.body = $(section);
		panelState.body[0].appendChild(panelState.panel.element);
		panelState.holder = panelState.body.closest(".form-dashboard-section");
		if (!panelState.holder.length) panelState.holder = panelState.body;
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
			confirm: confirmAction,
			onVisibility: (visible) => {
				if (panelState.holder) panelState.holder.toggle(visible);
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
