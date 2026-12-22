// Preflight report runner for the acc-ah-protocol campaign. Usage (all paths absolute):
//   node preflight-report.mjs --evidence-dir <folder> [--evidence <file.json>]
// The evidence file defaults to <folder>/preflight-evidence.json. Writes <folder>/preflight-report.json and prints one
// line per row. Dispatch is always refused until the S2-9b reconciliation lands: exit 1 after a report, exit 2 for bad
// input. Key values are never read into output: presence is shown by NAME.
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { isAbsolute, join } from "node:path";
import { runPreflight, formatReport } from "./lib/preflight.mjs";

function arg(name) {
  const i = process.argv.indexOf(name);
  return i >= 0 && i + 1 < process.argv.length ? process.argv[i + 1] : null;
}

function refuse(message) {
  console.error(message);
  process.exit(2);
}

const evidenceDir = arg("--evidence-dir");
if (!evidenceDir || !isAbsolute(evidenceDir) || !existsSync(evidenceDir)) refuse("--evidence-dir must name an existing absolute folder");
const evidencePath = arg("--evidence") ?? join(evidenceDir, "preflight-evidence.json");
if (!isAbsolute(evidencePath)) refuse("--evidence must be an absolute path; refusing");

let evidence = {};
if (existsSync(evidencePath)) {
  try {
    evidence = JSON.parse(readFileSync(evidencePath, "utf8"));
  } catch {
    refuse("evidence file could not be read as JSON; refusing");
  }
}

if (evidence === null || typeof evidence !== "object" || Array.isArray(evidence)) refuse("evidence file must hold a JSON object; refusing");

const report = runPreflight({ evidenceDir, evidence });
writeFileSync(join(evidenceDir, "preflight-report.json"), JSON.stringify(report, null, 2) + "\n");
console.log(formatReport(report));
process.exit(1);
