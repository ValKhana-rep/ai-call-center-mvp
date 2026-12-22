// Simulated verification inbox (BL-01). Reading consumes a message, so nothing is fetched until asked
// (no load-time or timed refresh), and messages already shown stay on the page.
frappe.pages["ai-test-inbox"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("AI Test Inbox"),
		single_column: true,
	});
	const note = $('<p class="text-muted"></p>')
		.text(__("Each code is shown once. Copy it before you leave this page."))
		.appendTo(page.body);
	const table = $('<table class="table table-bordered"><thead><tr></tr></thead><tbody></tbody></table>');
	[__("Contact"), __("Challenge"), __("Code"), __("Expires (UTC offset shown)")].forEach((label) =>
		$("<th></th>").text(label).appendTo(table.find("thead tr"))
	);
	table.insertAfter(note);

	page.set_primary_action(__("Check messages"), () =>
		frappe.call({
			method: "ai_call_center.api.verification.list_test_messages",
			type: "POST",
			freeze: true,
			callback(r) {
				const messages = r.message.data.messages;
				if (!messages.length) {
					frappe.show_alert(__("No new messages"));
					return;
				}
				messages
					.slice()
					.reverse()
					.forEach((message) => {
						const row = $("<tr></tr>");
						["contact_hint", "challenge_id", "code", "expires_at"].forEach((key) =>
							$("<td></td>").text(message[key]).appendTo(row)
						);
						table.find("tbody").prepend(row);
					});
			},
		})
	);
};
