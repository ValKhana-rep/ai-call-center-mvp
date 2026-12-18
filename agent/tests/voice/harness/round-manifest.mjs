#!/usr/bin/env node
// Round call manifest CLI (S2-8, section 10). Run once per round, after the last call of the round.
// Usage: node round-manifest.mjs --run <acc-ah-protocol-rN-YYYYMMDD> --site <site> --run-root <abs dir> --out <abs file>
// Prints only a count line. Exit 0 on success, 1 on any refusal.
import { isAbsolute } from "node:path";
import { fileURLToPath } from "node:url";
import { buildRoundManifest, writeManifestAtomic } from "./lib/round-manifest.mjs";

function argValue(argv, name) {
  const i = argv.indexOf(name);
  return i >= 0 ? argv[i + 1] : undefined;
}

export function main(argv) {
  try {
    const run = argValue(argv, "--run");
    const site = argValue(argv, "--site");
    const runRoot = argValue(argv, "--run-root");
    const out = argValue(argv, "--out");
    if (!run || !site || !runRoot || !out) throw new Error("usage: --run --site --run-root --out");
    if (!isAbsolute(runRoot) || !isAbsolute(out)) throw new Error("--run-root and --out must be absolute");
    const { manifest, skipped } = buildRoundManifest({ run, site, runRoot });
    writeManifestAtomic(out, manifest);
    console.log(`round manifest: ${manifest.call_keys.length} call keys (${skipped} skipped)`);
    return 0;
  } catch {
    console.error("round manifest refused");
    return 1;
  }
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  process.exitCode = main(process.argv.slice(2));
}
