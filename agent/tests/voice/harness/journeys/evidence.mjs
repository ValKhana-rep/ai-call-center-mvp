// Evidence for one run: step records, masked screenshots (no video) and the sealed report.
// Steps hold names, counts, statuses, booleans and reason codes only. Leak handling reuses lib/leaks.mjs and lib/portable.mjs.
import { mkdirSync, writeFileSync, existsSync } from "node:fs";
import { join } from "node:path";
import { purgeLeaks, buildRefusalReport } from "../lib/leaks.mjs";
import { walkTree, restrictRunFolder } from "../lib/portable.mjs";
import { LEAK_REFUSAL_EXIT } from "../lib/exit.mjs";
import { REQUIRED_JOURNEYS } from "./config.mjs";

export const MASKED_TESTIDS = Object.freeze(["wren-call-verify", "wren-call-confirm", "wren-call-verify-input"]);
export const JOURNEY_BLOCKED_EXIT = 5;
const DETAIL_TEXT_MAX = 200;
const LABEL_RE = /^[a-z0-9-]{1,40}$/;

function cleanDetail(detail) {
  const out = {};
  for (const [key, value] of Object.entries(detail ?? {})) {
    if (typeof value === "string") {
      out[key] = value.length > DETAIL_TEXT_MAX || /^https?:\/\//i.test(value) ? "[omitted]" : value;
    } else if (typeof value === "number" || typeof value === "boolean" || value === null) {
      out[key] = value;
    } else if (Array.isArray(value)) {
      out[key] = value.length;
    }
  }
  return out;
}

// Exit code for a finished run. Any FAIL wins. A BLOCKED required journey comes next. NOT_REACHABLE variants do not change it.
export function exitFor(results) {
  if (results.some((r) => r.status === "FAIL")) return 1;
  const requiredBlocked = results.some((r) => r.status === "BLOCKED" && (r.required ?? REQUIRED_JOURNEYS.includes(r.id)));
  if (requiredBlocked) return JOURNEY_BLOCKED_EXIT;
  return 0;
}

export function createEvidence({ runDir, redactor, log = () => {} }) {
  const steps = [];
  const shotsDir = join(runDir, "shots");

  function step(journeyId, name, ok, detail = {}) {
    steps.push({ journey: journeyId, step: name, ok: Boolean(ok), t_iso: new Date().toISOString(), detail: cleanDetail(detail) });
  }

  async function shot(driver, journeyId, label) {
    const safeLabel = LABEL_RE.test(label) ? label : "step";
    try {
      mkdirSync(shotsDir, { recursive: true });
      const page = driver.raw;
      await page.screenshot({
        path: join(shotsDir, `${journeyId}-${safeLabel}.png`),
        mask: MASKED_TESTIDS.map((testid) => page.getByTestId(testid)),
      });
      step(journeyId, `shot_${safeLabel}`, true);
    } catch (err) {
      step(journeyId, `shot_${safeLabel}`, false, { error: String(err?.name ?? "Error") });
      log(`screenshot step failed for ${journeyId}`);
    }
  }

  function finalize(results, meta = {}) {
    const mode = meta.mode ?? "offline";
    const reportPath = join(runDir, "report.json");
    const report = redactor.redactObject({
      schema: "acc-web-journeys/1",
      run_tag: meta.run_tag ?? null,
      mode,
      results,
      steps,
      budgets: meta.budgets ?? {},
      guards: meta.guards ?? {},
    });
    writeFileSync(reportPath, `${JSON.stringify(report, null, 2)}\n`);

    const files = walkTree(runDir).filter((entry) => !entry.isDir).map((entry) => entry.path);
    const leaks = purgeLeaks(files, runDir, redactor.assertClean);
    if (leaks.length > 0) {
      writeFileSync(reportPath, `${JSON.stringify(buildRefusalReport("web-journeys", mode, leaks), null, 2)}\n`);
      return { exit: LEAK_REFUSAL_EXIT, reportPath: existsSync(reportPath) ? reportPath : null };
    }
    restrictRunFolder(runDir);
    return { exit: exitFor(results), reportPath: existsSync(reportPath) ? reportPath : null };
  }

  return { step, shot, finalize };
}
