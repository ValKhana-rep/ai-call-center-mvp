// Preflight report runner for the acc-ah-protocol campaign. Usage (all paths absolute):
//   node preflight-report.mjs --evidence-dir <folder> [--evidence <file.json>] [--budget <budget.json>] [--ledger <call-counter.json>]
// The evidence file defaults to <folder>/preflight-evidence.json. Writes <folder>/preflight-report.json and prints one line
// per row. Exit 0 only when every row is PASS (live dispatch allowed); exit 1 otherwise; exit 2 for bad input.
// The ledger defaults to ACC_VOICE_CALL_COUNTER. Key values are never read into output: presence is shown by NAME.
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { isAbsolute, join } from "node:path";
import { runPreflight, formatReport } from "./lib/preflight.mjs";

function arg(name) {
  const i = process.argv.indexOf(name);
  return i >= 0 && i + 1 < process.argv.length ? process.argv[i + 1] : null;
}

function readJsonFile(path, label) {
  try {
    return JSON.parse(readFileSync(path, "utf8"));
  } catch {
    console.error(`${label} could not be read as JSON; refusing`);
    process.exit(2);
  }
}

const evidenceDir = arg("--evidence-dir");
if (!evidenceDir || !isAbsolute(evidenceDir) || !existsSync(evidenceDir)) {
  console.error("--evidence-dir must name an existing absolute folder");
  process.exit(2);
}
const evidencePath = arg("--evidence") ?? join(evidenceDir, "preflight-evidence.json");
const budgetPath = arg("--budget");
const ledgerPath = arg("--ledger") ?? process.env.ACC_VOICE_CALL_COUNTER ?? null;
for (const [flag, p] of [["--evidence", evidencePath], ["--budget", budgetPath], ["--ledger", ledgerPath]]) {
  if (p !== null && !isAbsolute(p)) {
    console.error(`${flag} must be an absolute path; refusing`);
    process.exit(2);
  }
}

const evidence = existsSync(evidencePath) ? readJsonFile(evidencePath, "evidence file") : {};
if (budgetPath !== null && !existsSync(budgetPath)) {
  console.error("--budget names a file that does not exist; refusing");
  process.exit(2);
}
const budget = budgetPath !== null ? readJsonFile(budgetPath, "budget file") : null;

const report = runPreflight({ evidenceDir, evidence, budget, ledgerPath });
writeFileSync(join(evidenceDir, "preflight-report.json"), JSON.stringify(report, null, 2) + "\n");
console.log(formatReport(report));
process.exit(report.dispatch_allowed ? 0 : 1);
