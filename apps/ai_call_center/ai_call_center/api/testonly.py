"""Test-only keyed mutation used to prove the journal on the pinned site (P2, docs/12 §3).

Disabled in production: the boundary answers ``not_found`` unless the site config has
``allow_tests`` (Frappe's own switch that ``bench run-tests`` requires). The domain write is a
native Frappe ``Note``; the method emits exactly one ``followup.requested`` event row (OC-13).
"""

from typing import Any

import frappe

from ai_call_center import journal
from ai_call_center.boundary import AI_RECEPTIONIST, Outcome, ai_method, text
from ai_call_center.sessions import OPTIONAL

KIND = "test.journal_probe"
EVENTS = ("followup.requested",)


def write_note(title: str) -> journal.DomainResult:
	note = frappe.get_doc(
		{"doctype": "Note", "title": title, "content": "<p>FND-02 test-only journal probe</p>"}
	).insert(ignore_permissions=True)
	return journal.DomainResult(
		data={"note": note.name, "title": title},
		target_doctype="Note",
		target_name=note.name,
		allowed_diff={"title": [None, title]},
	)


@ai_method(
	roles=(AI_RECEPTIONIST,),
	methods=("POST",),
	fields={"title": text(1, 140)},
	keyed=True,
	test_only=True,
	session=OPTIONAL,  # SEC-02b: bound to an AI Session when X-AI-Session is presented
)
def journal_probe(title: str) -> Outcome:
	payload: dict[str, Any] = {"title": title}
	return journal.run_keyed(kind=KIND, payload=payload, execute=lambda _op: write_note(title), events=EVENTS)
