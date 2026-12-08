// AI Call Center Desk helpers (Gate B technical prep). Synthetic-data demo.
//
// * "Join call" on an HD Ticket with a pending handoff asks the EXISTING boundary-covered method
//   ai_call_center.api.handoff.request_grant (staff roles only, server-side checked) for a single-use
//   grant and shows the token once in a dialog so the staff member can paste it into the staff join
//   page. The token is never stored, logged, put in a URL or kept after the dialog closes.
// * "Open Nod" opens the configured Nod launch URL in a separate window with no opener and no referrer.
//   The URL comes from site config (validated server-side) and carries no credential.
(function () {
	"use strict";

	var GRANT_METHOD = "ai_call_center.api.handoff.request_grant";
	var PENDING = ["requested", "queued"]; // mirrors handoff.PENDING_HANDOFF

	function launchers() {
		return (frappe.boot && frappe.boot.acc_launchers) || {};
	}

	function openSeparateWindow(url) {
		window.open(url, "_blank", "noopener,noreferrer");
	}

	function copyToken(token) {
		if (!navigator.clipboard || !navigator.clipboard.writeText) {
			frappe.msgprint("Copy is not available here; select the token and copy it.");
			return;
		}
		navigator.clipboard.writeText(token).then(
			function () { frappe.show_alert({ message: "Token copied", indicator: "green" }); },
			function () { frappe.msgprint("The token could not be copied; select it and copy it."); }
		);
	}

	function showGrant(grant) {
		if (!grant || typeof grant.handoff_token !== "string") {
			return;
		}
		var token = grant.handoff_token;
		var joinUrl = launchers().staff_join;
		var dialog = new frappe.ui.Dialog({
			title: "Join call: single-use handoff token",
			fields: [
				{
					fieldtype: "HTML",
					options: "<p>Paste this token into the staff join page once. It expires at " +
						frappe.utils.escape_html(String(grant.expires_at || "the time shown by the server")) +
						". Desk does not keep it.</p>"
				},
				{ fieldtype: "Data", fieldname: "token", label: "Handoff token", read_only: 1, default: token }
			],
			primary_action_label: "Copy token",
			primary_action: function () { copyToken(token); },
			secondary_action_label: joinUrl ? "Open staff join page" : undefined,
			secondary_action: function () { if (joinUrl) { openSeparateWindow(joinUrl); } }
		});
		dialog.onhide = function () { token = null; };
		dialog.show();
	}

	function joinCall(frm) {
		frappe.call({
			method: GRANT_METHOD,
			type: "POST",
			args: { ticket_id: frm.doc.name },
			freeze: true,
			callback: function (r) { showGrant(r && r.message && r.message.data); }
		});
	}

	frappe.ui.form.on("HD Ticket", {
		refresh: function (frm) {
			if (frm.is_new()) {
				return;
			}
			var targets = launchers();
			if (targets.staff_join && PENDING.indexOf(frm.doc.ai_handoff_status) !== -1) {
				frm.add_custom_button("Join call", function () { joinCall(frm); }, "AI");
			}
			if (targets.nod) {
				frm.add_custom_button("Open Nod", function () { openSeparateWindow(targets.nod); }, "AI");
			}
		}
	});
})();
