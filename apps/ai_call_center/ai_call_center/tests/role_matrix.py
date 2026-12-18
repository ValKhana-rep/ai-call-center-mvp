"""S3-4 role and permission matrix: the data loader and the expectation resolver (not a test module).

The one table is ``tests/data/role_matrix.json`` (principal x surface x target x action). This module has no Frappe
import on purpose, so the rendering and the well-formedness checks run without a bench. The evaluator that asks
Frappe is in ``test_s3_4_role_matrix.py``.

Expectation rules:

* ``expect`` is ``allow``, ``deny`` or ``council``. A ``council`` cell resolves from ``council_defaults[council_key]``:
  allow when the value is true, deny when it is false. ``mixed_manager_flow_refused`` is the one inverted key (its name
  says what true means: the mixed-role Flow session is refused).
* ``status`` is ``enforced``, ``council`` (exactly the ``council`` expectations) or ``gap``. A gap cell asserts TODAY's
  behaviour, so it is a ratchet; ``gap_task`` names the task that closes it.
* ``TRANSCRIPT_ROWS`` is the S1-8 hook for the AI Call Transcript cells (A-7). They are evaluated with the JSON cells.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DATA_PATH = Path(__file__).resolve().parent / "data" / "role_matrix.json"
ANY = "any"  # a doctype-level check (``frappe.has_permission`` with no document)
ALLOW = "allow"
DENY = "deny"
COUNCIL = "council"
ENFORCED = "enforced"
GAP = "gap"
EXPECTS = frozenset({ALLOW, DENY, COUNCIL})
STATUSES = frozenset({ENFORCED, COUNCIL, GAP})
ACTIONS = frozenset(
	{
		"read",
		"write",
		"create",
		"delete",
		"export",
		"print",
		"list",
		"escalation_recipient",
		"join_call",
		"flow_role_eligible",
		"role_exists",
	}
)
CELL_KEYS = frozenset(
	{"principal", "surface", "target", "action", "expect", "status", "council_key", "gap_task", "note"}
)
INVERTED_COUNCIL_KEYS = frozenset({"mixed_manager_flow_refused"})

TRANSCRIPT_DOCTYPE = "AI Call Transcript"
# O7 (owner ruling 2026-12-18): Administrator, System Manager and Agent Manager (active HD Agent) MAY read
# transcript content; an Agent reads one only with write on its ticket; every other principal is denied.
# The rows are the S1-8 hook (A-7): they are evaluated only once the DocType exists.
TRANSCRIPT_READERS = frozenset({"agent_manager", "sysmgr", "administrator"})
TRANSCRIPT_PRINCIPALS = (
	"guest_a",
	"guest_b",
	"d05",
	"agent_other",
	"agent_manager",
	"supervisor",
	"mis_mgr",
	"sales",
	"sysmgr",
	"administrator",
	"ai_receptionist",
	"ai_runtime",
	"ai_automation",
	"sysmgr_ai",
)
# Per-record cells (the Agent rule): an Agent reads a transcript only with write on its ticket.
# TRANSCRIPT_RECORD is the transcript of ticket_a, created by S1-8; the test requires that fixture record
# before these rows are evaluated.
TRANSCRIPT_RECORD = "transcript_a"
TRANSCRIPT_EXPECT: dict[str, tuple[str, str]] = {
	principal: (ANY, ALLOW if principal in TRANSCRIPT_READERS else DENY)
	for principal in TRANSCRIPT_PRINCIPALS
}
TRANSCRIPT_EXPECT["d05"] = (TRANSCRIPT_RECORD, ALLOW)  # Front Desk agent with write on ticket_a
TRANSCRIPT_EXPECT["agent_other"] = (TRANSCRIPT_RECORD, DENY)  # no write on ticket_a
# Rule 3 (mixed AI role) is a document-level hook; a role-level check (target any) sees only
# the System Manager DocPerm and would allow, so this cell is evaluated against the record.
TRANSCRIPT_EXPECT["sysmgr_ai"] = (TRANSCRIPT_RECORD, DENY)
TRANSCRIPT_ROWS: list[dict] = [
	{
		"principal": principal,
		"surface": TRANSCRIPT_DOCTYPE,
		"target": target,
		"action": "read",
		"expect": expect,
		"status": GAP,
		"council_key": None,
		"gap_task": "S1-8",
		"note": "O7 and transcripts.md rules 3 and 5: S1-8 creates the DocType and the predicate",
	}
	for principal, (target, expect) in TRANSCRIPT_EXPECT.items()
]


def load_matrix(path: Path = DATA_PATH) -> dict[str, Any]:
	"""The parsed JSON table: ``council_defaults``, ``principals`` and ``cells``."""
	return json.loads(path.read_text(encoding="utf-8"))


def load_cells(path: Path = DATA_PATH) -> list[dict[str, Any]]:
	"""The JSON cells only (the view that docs/04 renders)."""
	return list(load_matrix(path)["cells"])


def all_cells(path: Path = DATA_PATH) -> list[dict[str, Any]]:
	"""Every cell the evaluator runs: the JSON cells plus the S1-8 transcript rows."""
	return load_cells(path) + [dict(row) for row in TRANSCRIPT_ROWS]


def resolve_expect(cell: dict[str, Any], defaults: dict[str, Any]) -> str:
	"""The expectation a cell asserts: ``allow`` or ``deny``. A council cell reads ``council_defaults``."""
	if cell["expect"] != COUNCIL:
		return str(cell["expect"])
	value = bool(defaults[cell["council_key"]])
	if cell["council_key"] in INVERTED_COUNCIL_KEYS:
		return DENY if value else ALLOW
	return ALLOW if value else DENY


def well_formed_problems(matrix: dict[str, Any], cells: list[dict[str, Any]]) -> list[str]:
	"""Every reason the table is not well formed (empty when it is). Names and keys only."""
	problems: list[str] = []
	defaults = matrix["council_defaults"]
	principals = matrix["principals"]
	seen: set[tuple[str, str, str, str]] = set()
	for index, cell in enumerate(cells):
		where = f"cell {index}"
		if set(cell) != CELL_KEYS:
			problems.append(f"{where}: keys {sorted(set(cell) ^ CELL_KEYS)} differ from the schema")
			continue
		if cell["principal"] not in principals:
			problems.append(f"{where}: unknown principal {cell['principal']}")
		if cell["action"] not in ACTIONS:
			problems.append(f"{where}: unknown action {cell['action']}")
		if cell["expect"] not in EXPECTS:
			problems.append(f"{where}: unknown expect {cell['expect']}")
		if cell["status"] not in STATUSES:
			problems.append(f"{where}: unknown status {cell['status']}")
		if cell["expect"] == COUNCIL:
			if cell["status"] != COUNCIL or cell["council_key"] not in defaults:
				problems.append(f"{where}: a council cell needs status council and a known council_key")
		elif cell["council_key"] is not None:
			problems.append(f"{where}: council_key is set on a non-council cell")
		if cell["status"] == GAP and not cell["gap_task"]:
			problems.append(f"{where}: a gap cell needs a gap_task")
		if cell["status"] != GAP and cell["gap_task"] is not None:
			problems.append(f"{where}: gap_task is set on a non-gap cell")
		key = (cell["principal"], cell["surface"], cell["target"], cell["action"])
		if key in seen:
			problems.append(f"{where}: duplicate {'/'.join(key)}")
		seen.add(key)
	return problems


def render_row(cell: dict[str, Any], principals: dict[str, str], defaults: dict[str, Any]) -> str:
	"""One markdown table row. Council and gap cells carry their marker in the Expected column."""
	resolved = resolve_expect(cell, defaults)
	if cell["status"] == COUNCIL:
		expected = f"{resolved} (pending Council: {cell['council_key']})"
	elif cell["status"] == GAP:
		expected = f"{resolved} (gap: {cell['gap_task']})"
	else:
		expected = resolved
	return (
		f"| {principals[cell['principal']]} | {cell['surface']} | {cell['target']} | {cell['action']} "
		f"| {expected} | {cell['status']} |"
	)


def render_markdown(matrix: dict[str, Any], cells: list[dict[str, Any]]) -> str:
	"""The docs view. ``scripts/render_role_matrix.mjs`` renders the same text; the test compares them."""
	rows = [render_row(cell, matrix["principals"], matrix["council_defaults"]) for cell in cells]
	lines = [
		"# Role and permission matrix",
		"",
		"Generated from role_matrix.json; do not edit. Regenerate with `node scripts/render_role_matrix.mjs`.",
		"",
		"| Principal | Surface | Target | Action | Expected | Status |",
		"| --- | --- | --- | --- | --- | --- |",
		*rows,
		"",
		"## Deferred to later tasks",
		"",
		"| Item | Deferred to |",
		"| --- | --- |",
		*[f"| {entry['item']} | {entry['deferred_to']} |" for entry in matrix.get("deferred", [])],
	]
	return "\n".join(lines) + "\n"
