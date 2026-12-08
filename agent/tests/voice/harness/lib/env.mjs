// Loads only the named keys from a dotenv-style file into a target environment object.
// Values are never returned to callers except through the target object, and never printed.
import { readFileSync } from "node:fs";

export const HARNESS_ENV_KEYS = Object.freeze([
  "LIVEKIT_URL",
  "LIVEKIT_API_KEY",
  "LIVEKIT_API_SECRET",
  "GOOGLE_API_KEY",
  "AGENT_VOICE_MODEL",
  "HANDOFF_STAFF_ORIGIN",
  "HANDOFF_ENDPOINT_PORT",
]);

export function parseDotenv(text) {
  const out = {};
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    const eq = line.indexOf("=");
    if (eq <= 0) continue;
    const key = line.slice(0, eq).trim();
    let value = line.slice(eq + 1).trim();
    if ((value.startsWith('"') && value.endsWith('"')) || (value.startsWith("'") && value.endsWith("'"))) {
      value = value.slice(1, -1);
    }
    out[key] = value;
  }
  return out;
}

// Returns the NAMES that were loaded and the count of empty ones. Values stay in `target`.
export function loadNamedKeys(envFilePath, target, keys = HARNESS_ENV_KEYS) {
  const parsed = parseDotenv(readFileSync(envFilePath, "utf8"));
  const loaded = [];
  const empty = [];
  for (const key of keys) {
    const value = parsed[key];
    if (value === undefined || value === "") {
      empty.push(key);
      continue;
    }
    target[key] = value;
    loaded.push(key);
  }
  return { loaded, empty };
}
