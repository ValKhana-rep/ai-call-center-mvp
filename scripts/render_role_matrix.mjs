#!/usr/bin/env node
// Renders the S3-4 role and permission matrix (apps/ai_call_center/ai_call_center/tests/data/role_matrix.json)
// to docs/generated/ROLE_MATRIX.md. The Python test test_markdown_view_matches_matrix compares the committed file
// with the same rendering, so run this after every change to the JSON.
//
// Usage: node scripts/render_role_matrix.mjs          write the markdown
//        node scripts/render_role_matrix.mjs --check  exit 1 when the committed markdown is stale

import { mkdirSync, readFileSync, writeFileSync, existsSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const source = join(root, "apps", "ai_call_center", "ai_call_center", "tests", "data", "role_matrix.json");
const target = join(root, "docs", "generated", "ROLE_MATRIX.md");
const INVERTED = new Set(["mixed_manager_flow_refused"]);

function resolveExpect(cell, defaults) {
	if (cell.expect !== "council") return cell.expect;
	const value = Boolean(defaults[cell.council_key]);
	if (INVERTED.has(cell.council_key)) return value ? "deny" : "allow";
	return value ? "allow" : "deny";
}

function renderRow(cell, principals, defaults) {
	const resolved = resolveExpect(cell, defaults);
	let expected = resolved;
	if (cell.status === "council") expected = `${resolved} (pending Council: ${cell.council_key})`;
	else if (cell.status === "gap") expected = `${resolved} (gap: ${cell.gap_task})`;
	return `| ${principals[cell.principal]} | ${cell.surface} | ${cell.target} | ${cell.action} | ${expected} | ${cell.status} |`;
}

function render(matrix) {
	const rows = matrix.cells.map((cell) => renderRow(cell, matrix.principals, matrix.council_defaults));
	const lines = [
		"# Role and permission matrix",
		"",
		"Generated from role_matrix.json; do not edit. Regenerate with `node scripts/render_role_matrix.mjs`.",
		"",
		"| Principal | Surface | Target | Action | Expected | Status |",
		"| --- | --- | --- | --- | --- | --- |",
		...rows,
		"",
		"## Deferred to later tasks",
		"",
		"| Item | Deferred to |",
		"| --- | --- |",
		...(matrix.deferred ?? []).map((entry) => `| ${entry.item} | ${entry.deferred_to} |`),
	];
	return lines.join("\n") + "\n";
}

const matrix = JSON.parse(readFileSync(source, "utf8"));
const text = render(matrix);

if (process.argv.includes("--check")) {
	const committed = existsSync(target) ? readFileSync(target, "utf8") : "";
	if (committed !== text) {
		console.error(`render_role_matrix: ${target} is stale; run node scripts/render_role_matrix.mjs`);
		process.exit(1);
	}
	console.log("render_role_matrix: up to date");
} else {
	mkdirSync(dirname(target), { recursive: true });
	writeFileSync(target, text, "utf8");
	console.log(`render_role_matrix: wrote ${matrix.cells.length} rows`);
}
