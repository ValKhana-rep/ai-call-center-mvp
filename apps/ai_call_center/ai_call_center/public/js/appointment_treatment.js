// The "Treatment" field of the Desk Appointment form (staff_service_code). The Select stores codes; staff see the
// catalogue names, sent at boot by booking_setup.boot_treatments. The field is required on a new booking and stays
// required once a saved booking has one: the form rule is mandatory_depends_on (booking_setup.custom_fields), which
// reads __treatment_was_set. Nothing here is enforced on the server.
frappe.ui.form.on("Appointment", {
	refresh(frm) {
		const options = (frappe.boot.acc_treatments || []).map(([value, label]) => ({
			value,
			label: __(label),
		}));
		frm.set_df_property("staff_service_code", "options", [{ value: "", label: "" }, ...options]);
		frm.doc.__treatment_was_set = !frm.is_new() && Boolean(frm.doc.staff_service_code);
		frm.layout.refresh_dependency();
	},
});
