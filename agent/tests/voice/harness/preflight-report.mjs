// Preflight report runner for the acc-ah-protocol campaign. Usage (all paths absolute):
//   node preflight-report.mjs --evidence-dir <folder> [--evidence <file.json>] [--budget <file.json>]
// The evidence file defaults to <folder>/preflight-evidence.json. The budget file defaults to <folder>/budget.json when that
// file exists; an explicit --budget that does not exist is refused. The ledger comes from ACC_VOICE_CALL_COUNTER (read only).
// Writes <folder>/preflight-report.json and prints one line per row. Exit 0 only when dispatch is allowed (every blocking row
// passes); exit 1 after a report that blocks dispatch; exit 2 for bad input. Key values are never read into output: presence
// is shown by NAME.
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

function readJsonObject(path, label) {
  let value;
  try {
    value = JSON.parse(readFileSync(path, "utf8"));
  } catch {
    refuse(`${label} could not be read as JSON; refusing`);
  }
  if (value === null || typeof value !== "object" || Array.isArray(value)) refuse(`${label} must hold a JSON object; refusing`);
  return value;
}

const evidenceDir = arg("--evidence-dir");
if (!evidenceDir || !isAbsolute(evidenceDir) || !existsSync(evidenceDir)) refuse("--evidence-dir must name an existing absolute folder");
const evidencePath = arg("--evidence") ?? join(evidenceDir, "preflight-evidence.json");
if (!isAbsolute(evidencePath)) refuse("--evidence must be an absolute path; refusing");
const evidence = existsSync(evidencePath) ? readJsonObject(evidencePath, "evidence file") : {};

const budgetArg = arg("--budget");
if (budgetArg !== null && !isAbsolute(budgetArg)) refuse("--budget must be an absolute path; refusing");
if (budgetArg !== null && !existsSync(budgetArg)) refuse("--budget names a file that does not exist; refusing");
const budgetPath = budgetArg ?? join(evidenceDir, "budget.json");
const budget = existsSync(budgetPath) ? readJsonObject(budgetPath, "budget file") : null;

const report = runPreflight({ evidenceDir, evidence, budget });
writeFileSync(join(evidenceDir, "preflight-report.json"), JSON.stringify(report, null, 2) + "\n");
console.log(formatReport(report));
process.exit(report.dispatch_allowed ? 0 : 1);
