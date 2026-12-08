"""Desk boot extension (Gate B technical prep): hands the validated launch targets to the Desk script.

``extend_bootinfo`` runs for every Desk page load. It adds ``frappe.boot.acc_launchers`` with at most two
URLs (see :mod:`ai_call_center.launchers`), never a credential, a token or a session value. A refused
setting is logged once by rule code only and that button stays hidden.
"""

from __future__ import annotations

from typing import Any

import frappe

from ai_call_center import launchers


def extend_bootinfo(bootinfo: Any) -> None:
	if frappe.session.user in (None, "", "Guest"):
		return
	result = launchers.desk_launchers(frappe.conf)
	for problem in result["problems"]:
		frappe.logger("ai_call_center").warning(f"desk launcher setting refused: {problem}")
	bootinfo["acc_launchers"] = {"nod": result["nod"], "staff_join": result["staff_join"]}
