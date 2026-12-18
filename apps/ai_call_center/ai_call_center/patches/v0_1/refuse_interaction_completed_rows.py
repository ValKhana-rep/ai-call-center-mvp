"""S1-10 (Council C5, step 1): stop migrate while ``interaction.completed`` rows exist.

``interaction.completed`` was removed from the ``event_type`` Select of ``AI Event Delivery`` and
``AI Operation Event`` (docs/12 section 4: it has no emitter). A row holding it predates the removal.
This patch never deletes or rewrites a row. It counts them and raises, which stops ``bench migrate``
with the counts, so an operator resolves the rows on purpose and migrate is then run again.
"""

import frappe

EVENT_TYPE = "interaction.completed"
DOCTYPES = ("AI Event Delivery", "AI Operation Event")


def execute() -> None:
	found = {}
	for doctype in DOCTYPES:
		count = frappe.db.count(doctype, {"event_type": EVENT_TYPE})
		if count:
			found[doctype] = count
	if not found:
		return
	details = ", ".join(f"{doctype}: {count}" for doctype, count in found.items())
	frappe.throw(
		f"Migration stopped: rows with the removed event type {EVENT_TYPE} exist ({details}). "
		"Nothing was deleted. Resolve these rows, then run migrate again.",
		title="interaction.completed rows found",
	)
