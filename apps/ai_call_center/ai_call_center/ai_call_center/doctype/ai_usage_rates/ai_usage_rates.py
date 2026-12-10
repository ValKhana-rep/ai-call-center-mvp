"""``AI Usage Rates`` (I4b): the versioned, bounded price table behind the AI cost estimate.

Saving validates every row (``operating_metrics.validate_rate_rows``: at most ``MAX_RATE_ROWS`` rows, one row
per model and effective-from date, every rate finite, non-negative and within its bound) and stamps each row
with its price version. A refused save changes nothing.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document

from ai_call_center import operating_metrics


class AIUsageRates(Document):
	def validate(self) -> None:
		rows = list(self.get("rates") or [])
		try:
			normalized = operating_metrics.validate_rate_rows(
				{
					"model": row.model,
					"effective_from": row.effective_from,
					**{field: row.get(field) for field in operating_metrics.RATE_FIELDS},
				}
				for row in rows
			)
		except operating_metrics.PriceRejected as exc:
			frappe.throw(_("AI Usage Rates: the price table is not valid ({0}).").format(exc.code))
		for row, item in zip(rows, normalized, strict=True):
			row.effective_from = item["effective_from"]
			row.price_version = item["price_version"]
