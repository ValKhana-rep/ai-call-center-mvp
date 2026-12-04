// AI Staffing Suggestion (MIS-02 DSS pilot). A planning estimate only; it changes no records.
frappe.query_reports["AI Staffing Suggestion"] = {
	filters: [
		{
			fieldname: "to_date",
			label: __("To Date (history ends before its week)"),
			fieldtype: "Date",
			default: frappe.datetime.get_today(),
			reqd: 1,
		},
		{
			fieldname: "shift_minutes",
			label: __("Shift Minutes"),
			fieldtype: "Int",
			default: 480,
			reqd: 1,
		},
		{
			fieldname: "target_utilization",
			label: __("Target Utilization (0-1]"),
			fieldtype: "Float",
			default: 0.75,
			reqd: 1,
		},
	],
};
