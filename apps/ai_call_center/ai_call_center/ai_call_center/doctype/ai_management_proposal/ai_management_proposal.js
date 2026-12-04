// Desk approval UI for Nod management proposals (docs/12 §3 "NOD-02c").
// The decision is made only through ai_call_center.api.management.approve_action, which accepts an
// interactive Desk login session (sid cookie + CSRF token) and refuses API keys and OAuth tokens.
// The approval ID is shown once and never stored; the approver hands it to the requester.

frappe.ui.form.on("AI Management Proposal", {
	refresh(frm) {
		if (frm.doc.status !== "proposed" || frm.doc.principal_id === frappe.session.user) {
			return;
		}
		frm.add_custom_button(__("Approve"), () => decide(frm, true));
		frm.add_custom_button(__("Reject"), () => decide(frm, false));
	},
});

function decide(frm, approve) {
	frappe.call({
		method: "ai_call_center.api.management.approve_action",
		args: { proposal_id: frm.doc.name, approve: approve ? 1 : 0 },
		headers: { "Idempotency-Key": `desk-decide-${frm.doc.name}-${approve ? "a" : "r"}` },
		freeze: true,
		callback(r) {
			const data = (r.message && r.message.data) || {};
			if (approve && data.approval_id) {
				frappe.msgprint({
					title: __("Approved"),
					message: __(
						"Approval ID (shown once; give it to the requester to execute before {0}): {1}",
						[frappe.datetime.str_to_user(data.expires_at), `<code>${data.approval_id}</code>`]
					),
				});
			}
			frm.reload_doc();
		},
	});
}
