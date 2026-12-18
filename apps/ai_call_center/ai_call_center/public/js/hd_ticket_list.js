// ACC W7 Desk list indicator for HD Ticket (loaded through doctype_list_js; Desk only).
//
// A ticket whose protected acc_call_live field is set shows an "On the line" pill with a filter that lists
// only live calls. Other tickets keep the indicator they had: the previous get_indicator if one is registered,
// otherwise undefined, so Frappe falls back to its default. Do not call frappe.get_indicator here: it calls
// listview_settings.get_indicator again, which recurses. The field is added to add_fields so the list query
// loads it. Helpdesk SPA lists are not changed.
(function () {
	"use strict";

	const root = typeof window !== "undefined" ? window : globalThis;
	const LIVE_FIELD = "acc_call_live";
	const DOCTYPE = "HD Ticket";

	const translate = (text) => (typeof __ === "function" ? __(text) : text);

	function registerListSettings(fr) {
		fr.listview_settings = fr.listview_settings || {};
		const current = fr.listview_settings[DOCTYPE] || {};
		const previous = current.get_indicator;
		const addFields = Array.isArray(current.add_fields) ? current.add_fields.slice() : [];
		if (!addFields.includes(LIVE_FIELD)) addFields.push(LIVE_FIELD);

		fr.listview_settings[DOCTYPE] = Object.assign({}, current, {
			add_fields: addFields,
			get_indicator(doc) {
				if (doc && doc[LIVE_FIELD]) {
					return [translate("On the line"), "orange", `${LIVE_FIELD},=,1`];
				}
				if (typeof previous === "function") return previous.call(this, doc);
				return undefined;
			},
		});
		return fr.listview_settings[DOCTYPE];
	}

	if (typeof frappe !== "undefined") {
		registerListSettings(frappe);
	}

	root.AccNotifyList = { LIVE_FIELD, DOCTYPE, registerListSettings };
})();
