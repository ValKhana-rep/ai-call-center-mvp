#!/usr/bin/env node
// Token dry run. Mints one 15-minute participant token with the installed lk CLI, prints ONLY its
// non-secret claims (room, join flag, lifetime, dispatch flag), then discards the token.
// Local JWT signing only: no room is created or joined and no network call is made by this script.
//   node mint-token.mjs --dry-run --keys-file <absolute path>   (or set ACC_VOICE_ENV_FILE)
import { loadNamedKeys } from "./lib/env.mjs";
import { mintParticipantToken, decodeClaims } from "./lib/mint.mjs";
import { debugRefusal } from "./lib/guard.mjs";

const refusal = debugRefusal(process.env);
if (refusal) { console.error(`refused: ${refusal}`); process.exit(2); }
const args = process.argv.slice(2);
if (!args.includes("--dry-run")) {
  console.error("refused: only --dry-run is implemented here; live minting happens inside run-call.mjs");
  process.exit(2);
}
const envIdx = args.indexOf("--keys-file");
const envFile = envIdx >= 0 ? args[envIdx + 1] : process.env.ACC_VOICE_ENV_FILE;
if (!envFile) { console.error("refused: pass --keys-file <absolute path> or set ACC_VOICE_ENV_FILE"); process.exit(2); }

const secrets = {};
const { loaded, empty } = loadNamedKeys(envFile, secrets, ["LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"]);
console.log(`names loaded: ${loaded.join(", ") || "none"}; empty: ${empty.join(", ") || "none"}`);
if (loaded.length !== 3) process.exit(2);

const room = `acc-p1-dryrun-${Date.now()}`;
let token = await mintParticipantToken({
  room,
  identity: "autotest-dryrun",
  validFor: "15m",
  agent: "ai-receptionist",
  env: { ...process.env, LIVEKIT_URL: secrets.LIVEKIT_URL, LIVEKIT_API_KEY: secrets.LIVEKIT_API_KEY, LIVEKIT_API_SECRET: secrets.LIVEKIT_API_SECRET },
});
const claims = decodeClaims(token);
token = null; // discarded: never printed, never written
console.log(JSON.stringify({ minted: true, ...claims }, null, 2));
const ok = claims.room === room && claims.roomJoin && claims.ttl_seconds === 900 && claims.has_agent_dispatch;
console.log(ok ? "DRY RUN OK: 15-minute token, join for this room only, agent dispatch embedded" : "DRY RUN MISMATCH");
process.exit(ok ? 0 : 1);
