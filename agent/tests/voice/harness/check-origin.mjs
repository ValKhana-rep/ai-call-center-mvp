#!/usr/bin/env node
// Compares HANDOFF_STAFF_ORIGIN (agent env file) with the origin the staff page is served from in
// the harness. Prints only MATCH or MISMATCH and, on a mismatch, WHICH component differs. The value
// itself is never printed (the env file rule for this run).
import { loadNamedKeys } from "./lib/env.mjs";

const envFile = process.argv[2] || process.env.ACC_VOICE_ENV_FILE;
if (!envFile) { console.log("usage: node check-origin.mjs <absolute path to env file> (or set ACC_VOICE_ENV_FILE)"); process.exit(2); }
const HARNESS_STAFF_ORIGIN = "http://127.0.0.1:5173"; // legacy staff origin: the harness no longer serves demo/ (S2-10b); MATCH check only

const env = {};
const { loaded, empty } = loadNamedKeys(envFile, env, ["HANDOFF_STAFF_ORIGIN"]);
if (loaded.length === 0) {
  console.log(`HANDOFF_STAFF_ORIGIN: ${empty.length ? "present but empty" : "absent"}; cannot compare`);
  process.exit(2);
}
const configured = env.HANDOFF_STAFF_ORIGIN;
const want = new URL(HARNESS_STAFF_ORIGIN);
let got;
try {
  got = new URL(configured);
} catch {
  console.log("MISMATCH: configured value is not a URL");
  process.exit(1);
}
const diffs = [];
if (got.protocol !== want.protocol) diffs.push("scheme");
if (got.hostname.toLowerCase() !== want.hostname.toLowerCase()) diffs.push("host");
if ((got.port || defaultPort(got.protocol)) !== (want.port || defaultPort(want.protocol))) diffs.push("port");
if (got.pathname !== "/" && got.pathname !== "") diffs.push("path (must be an origin, no path)");
if (got.search || got.hash || got.username) diffs.push("query/fragment/userinfo");
if (diffs.length === 0) {
  console.log(`MATCH: configured staff origin equals the harness origin ${HARNESS_STAFF_ORIGIN}`);
  process.exit(0);
}
console.log(`MISMATCH: differs in ${diffs.join(", ")} (values withheld)`);
process.exit(1);

function defaultPort(protocol) {
  return protocol === "https:" ? "443" : protocol === "http:" ? "80" : "";
}
