// Leak scan for a sealed bundle. A text file that still holds a secret value or a token-shaped string
// is DELETED, and only its name and the rule it broke are returned. The content is never returned.
import { readFileSync, unlinkSync } from "node:fs";

export function purgeLeaks(files, runDir, assertClean) {
  const leaks = [];
  for (const f of files) {
    if (!/\.(json|jsonl|txt)$/.test(f)) continue;
    const text = readFileSync(f, "utf8");
    const name = f.slice(runDir.length + 1).replaceAll("\\", "/");
    try {
      assertClean(text, name);
    } catch (err) {
      const rule = /secret value/.test(String(err.message)) ? "secret value" : "token-shaped string";
      unlinkSync(f);
      leaks.push({ file: name, rule });
    }
  }
  return leaks;
}

// The only content written when a bundle is refused. Built fresh from the leak list: it never copies
// the in-memory verdict, so no reason, step or check text can reach the refusal report.
export function buildRefusalReport(scenarioId, mode, leaks) {
  return {
    scenario: scenarioId,
    mode,
    status: "REFUSED_LEAK",
    leaks: leaks.map(({ file, rule }) => ({ file, rule })),
  };
}
