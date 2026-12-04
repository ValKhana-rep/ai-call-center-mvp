// AI Operations KPIs (MIS-02). Range is [From Date, To Date) in America/Jamaica.
frappe.query_reports["AI Operations KPIs"] = {
	filters: [
		{
			fieldname: "from_date",
			label: __("From Date"),
			fieldtype: "Date",
			default: frappe.datetime.add_days(frappe.datetime.get_today(), -7),
			reqd: 1,
		},
		{
			fieldname: "to_date",
			label: __("To Date (exclusive)"),
			fieldtype: "Date",
			default: frappe.datetime.get_today(),
			reqd: 1,
		},
		{
			fieldname: "grouping",
			label: __("Grouping"),
			fieldtype: "Select",
			options: "day\nweek\ntotal",
			default: "day",
			reqd: 1,
		},
	],
};
