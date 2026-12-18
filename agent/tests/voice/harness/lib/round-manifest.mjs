// Round call manifest (S2-8, section 10). Lists every call key minted in one round so the Hub reset can cover them all.
import { readdirSync, readFileSync, renameSync, statSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { CALL_KEY_RE } from "./call-token-route.mjs";
import { RUN_RE } from "./admission.mjs";

export const SITE_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,139}$/;

export function buildRoundManifest({ run, site, runRoot }) {
  if (!RUN_RE.test(run)) throw new Error("run id is not an acc-ah-protocol run");
  if (!SITE_RE.test(site)) throw new Error("site name is malformed");
  const found = [];
  let skipped = 0;
  for (const name of readdirSync(runRoot)) {
    const dir = join(runRoot, name);
    try {
      if (!statSync(dir).isDirectory()) continue;
      const v = JSON.parse(readFileSync(join(dir, "verdict.json"), "utf8"));
      if (v.ah_run !== run || typeof v.call_key !== "string" || !CALL_KEY_RE.test(v.call_key)) {
        skipped++;
        continue;
      }
      found.push({ key: v.call_key, started: String(v.started_at ?? "") });
    } catch {
      skipped++;
    }
  }
  found.sort((a, b) => (a.started < b.started ? -1 : a.started > b.started ? 1 : 0));
  const keys = found.map((f) => f.key);
  if (new Set(keys).size !== keys.length) throw new Error("duplicate call_key in round");
  return { manifest: { run, site, call_keys: keys }, skipped };
}

// Writes JSON to a temp file in the same folder and renames it into place (atomic on one volume).
export function writeManifestAtomic(path, manifest) {
  const tmp = `${path}.${process.pid}.tmp`;
  writeFileSync(tmp, JSON.stringify(manifest, null, 2) + "\n");
  renameSync(tmp, path);
}
