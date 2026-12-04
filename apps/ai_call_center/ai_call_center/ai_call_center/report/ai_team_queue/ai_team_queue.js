// AI Team Queue (NOD-02b, Nod tool team_queue_summary): the caller's own teams' HD Tickets.
frappe.query_reports["AI Team Queue"] = {
	filters: [
		{
			fieldname: "status_category",
			label: __("Status Category"),
			fieldtype: "Select",
			options: "Open\nPaused\nResolved",
			default: "Open",
			reqd: 1,
		},
		{
			fieldname: "team",
			label: __("Team"),
			fieldtype: "Link",
			options: "HD Team",
		},
		{
			fieldname: "priority",
			label: __("Priority"),
			fieldtype: "Link",
			options: "HD Ticket Priority",
		},
	],
};
