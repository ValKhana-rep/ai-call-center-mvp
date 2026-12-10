// P2 staff join: on the Desk HD Ticket form, offer "Join AI call" while a warm transfer is pending.
// The button only opens the ACC join page (same site, login required); the server decides the rest.
frappe.ui.form.on("HD Ticket", {
	refresh(frm) {
		if (frm.is_new()) return;
		const pending = ["requested", "queued"].includes(frm.doc.ai_handoff_status);
		if (!pending || frm.doc.ai_handoff_type !== "warm_transfer") return;
		frm.add_custom_button(__("Join AI call"), () => {
			window.open(
				`/ai-call-center/join?ticket=${encodeURIComponent(frm.doc.name)}`,
				"_blank",
				"noopener"
			);
		});
	},
});
