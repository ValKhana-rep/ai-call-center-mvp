// Configuration for the web-journey suite (S3-8). Pure: no browser, no network, no file access.
// Journeys receive only environment key NAMES in errors, never values.
import { loadNamedKeys } from "../lib/env.mjs";

export const JOURNEY_IDS = Object.freeze(["WJ-01", "WJ-02", "WJ-03", "WJ-04", "WJ-05", "WJ-06"]);
export const REQUIRED_JOURNEYS = Object.freeze(["WJ-01", "WJ-02", "WJ-03", "WJ-05"]); // R3-SYNTHESIS: WJ-04/06 nice to have
export const LIVE_ORDER = Object.freeze(["WJ-03", "WJ-04", "WJ-05", "WJ-01", "WJ-02", "WJ-06"]); // read-only first, WJ-06 needs a run ticket
export const RUN_TAG_RE = /^acc-ah-protocol-r\d+-\d{8}$/;
export const SYNTHETIC_TAG = "synthetic";
export const BASELINE_TAG = "azure-haven-synthetic"; // never written by journeys (D5)
export const FRONT_DESK_TEAM = "Front Desk"; // expected-records.md section 1 (C1)
export const MAX_LIVE_WREN_POSTS = 1; // the suite's share of the S2-11 cap of 4 per deploy
export const DEFAULT_TIMEOUT_MS = 20000;
export const OUT_DIR_DEFAULT = "out-journeys";
export const JOURNEY_ENV_KEYS = Object.freeze([
  "ACC_JOURNEY_TARGET", // must equal "preview"
  "ACC_PREVIEW_FRAPPE_URL", // Frappe site origin (Desk, Helpdesk, /help)
  "ACC_PREVIEW_SITE_URL", // connected website root (same origin as Frappe for the reserve adapter)
  "ACC_PREVIEW_SITE_URL_INSECURE", // optional: an http, non-localhost URL of the same site (WJ-05)
  "ACC_GUEST_A_USER", "ACC_GUEST_A_PASSWORD",
  "ACC_GUEST_B_USER", "ACC_GUEST_B_PASSWORD",
  "ACC_STAFF_USER", "ACC_STAFF_PASSWORD", // D-05 Front Desk agent (S1-12)
]);
export const ROLE_KEYS = Object.freeze({
  guestA: Object.freeze(["ACC_GUEST_A_USER", "ACC_GUEST_A_PASSWORD"]),
  guestB: Object.freeze(["ACC_GUEST_B_USER", "ACC_GUEST_B_PASSWORD"]),
  staff: Object.freeze(["ACC_STAFF_USER", "ACC_STAFF_PASSWORD"]),
});
// Mirrors the `roles` export of each journeys/wj-0N.mjs. A test checks the two agree.
export const ROLES_BY_JOURNEY = Object.freeze({
  "WJ-01": Object.freeze(["guestA", "staff"]),
  "WJ-02": Object.freeze(["guestA", "staff"]),
  "WJ-03": Object.freeze(["guestA", "guestB"]),
  "WJ-04": Object.freeze(["guestA"]),
  "WJ-05": Object.freeze(["guestA"]),
  "WJ-06": Object.freeze(["staff"]),
});

const FLAGS_WITH_VALUE = Object.freeze({
  "--journeys": "journeys",
  "--run-tag": "runTag",
  "--env-file": "envFile",
  "--out": "outDir",
});

// The message names a flag or an environment key only. It never repeats a supplied value.
export class ConfigError extends Error {
  constructor(code, detail = null) {
    super(detail ? `refused: ${code} (${detail})` : `refused: ${code}`);
    this.name = "ConfigError";
    this.code = code;
    this.detail = detail;
  }
}

function flagLabel(token) {
  const name = String(token).split("=")[0];
  return /^--[a-z-]{1,30}$/.test(name) ? name : "unrecognized argument";
}

function takeValue(argv, index, flag) {
  const value = argv[index];
  if (value === undefined || value.startsWith("--")) throw new ConfigError("missing_value", flag);
  return value;
}

// ACC_CHROME_PATH is resolved by lib/portable.mjs; a relative value is refused here as a config error.
function chromeFrom(env) {
  const raw = env?.ACC_CHROME_PATH;
  if (raw === undefined || raw === "") return undefined;
  if (!/^(\/|[A-Za-z]:[\\/])/.test(raw)) throw new ConfigError("chrome_path_invalid", "ACC_CHROME_PATH");
  return raw;
}

export function parseJourneyArgs(argv, env = {}) {
  const values = {};
  let offline = false;
  let live = false;
  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i];
    if (token === "--offline") { offline = true; continue; }
    if (token === "--live") { live = true; continue; }
    const key = FLAGS_WITH_VALUE[token];
    if (!key) throw new ConfigError("unknown_flag", flagLabel(token));
    values[key] = takeValue(argv, i + 1, token);
    i += 1;
  }
  if (offline && live) throw new ConfigError("mode_conflict", "--offline, --live");

  let journeys = [...JOURNEY_IDS];
  if (values.journeys !== undefined) {
    const ids = values.journeys.split(",");
    const seen = new Set();
    for (const id of ids) {
      if (!JOURNEY_IDS.includes(id)) throw new ConfigError("unknown_journey", "--journeys");
      if (seen.has(id)) throw new ConfigError("duplicate_journey", "--journeys");
      seen.add(id);
    }
    journeys = ids;
  }

  const runTag = values.runTag ?? null;
  if (runTag !== null) {
    if (runTag === BASELINE_TAG || runTag === SYNTHETIC_TAG || !RUN_TAG_RE.test(runTag)) {
      throw new ConfigError("run_tag_invalid", "--run-tag");
    }
  }
  if (live && runTag === null) throw new ConfigError("run_tag_required", "--run-tag");

  return {
    mode: live ? "live" : "offline",
    journeys,
    runTag,
    envFile: values.envFile ?? null,
    outDir: values.outDir ?? OUT_DIR_DEFAULT,
    chrome: chromeFrom(env),
  };
}

export function rolesFor(journeys) {
  const roles = new Set();
  for (const id of journeys) for (const role of ROLES_BY_JOURNEY[id] ?? []) roles.add(role);
  return [...roles].sort();
}

// Loopback names only: localhost, the IPv4 loopback block and IPv6 loopback.
export function isLoopbackHost(hostname) {
  return hostname === "localhost" || hostname.startsWith("127.") || hostname === "[::1]" || hostname === "::1";
}

function parseSiteUrl(key, value, code) {
  let url;
  try {
    url = new URL(value);
  } catch {
    throw new ConfigError(code, key);
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") throw new ConfigError(code, key);
  if (url.username || url.password || url.search || url.hash) throw new ConfigError(code, key);
  return url;
}

function withTrailingSlash(url) {
  const href = url.href;
  return href.endsWith("/") ? href : `${href}/`;
}

export function resolveLiveConfig(env, journeys) {
  if (env.ACC_JOURNEY_TARGET !== "preview") throw new ConfigError("target_not_preview", "ACC_JOURNEY_TARGET");

  for (const key of ["ACC_PREVIEW_FRAPPE_URL", "ACC_PREVIEW_SITE_URL"]) {
    if (!env[key]) throw new ConfigError("missing_env", key);
  }
  const frappeUrl = parseSiteUrl("ACC_PREVIEW_FRAPPE_URL", env.ACC_PREVIEW_FRAPPE_URL, "url_invalid");
  const siteUrl = parseSiteUrl("ACC_PREVIEW_SITE_URL", env.ACC_PREVIEW_SITE_URL, "url_invalid");
  const frappeOrigin = frappeUrl.origin;
  if (siteUrl.origin !== frappeOrigin) throw new ConfigError("site_origin_mismatch", "ACC_PREVIEW_SITE_URL");

  let insecureSiteUrl = null;
  if (env.ACC_PREVIEW_SITE_URL_INSECURE) {
    const insecure = parseSiteUrl("ACC_PREVIEW_SITE_URL_INSECURE", env.ACC_PREVIEW_SITE_URL_INSECURE, "insecure_url_invalid");
    if (insecure.protocol !== "http:" || isLoopbackHost(insecure.hostname)) {
      throw new ConfigError("insecure_url_invalid", "ACC_PREVIEW_SITE_URL_INSECURE");
    }
    insecureSiteUrl = withTrailingSlash(insecure);
  }

  const creds = {};
  for (const role of rolesFor(journeys)) {
    const [userKey, passwordKey] = ROLE_KEYS[role];
    for (const key of [userKey, passwordKey]) {
      if (!env[key]) throw new ConfigError("missing_env", key);
    }
    creds[role] = { user: env[userKey], password: env[passwordKey] };
  }

  return {
    frappeOrigin,
    siteUrl: withTrailingSlash(siteUrl),
    insecureSiteUrl,
    creds,
  };
}

// Copies the journey keys from `env`, then overlays the named keys of an env file (the file wins).
// Values stay in the returned object and are never logged.
export function loadJourneyEnv(envFile, env = process.env) {
  const target = {};
  for (const key of JOURNEY_ENV_KEYS) {
    if (env[key] !== undefined) target[key] = env[key];
  }
  if (envFile) loadNamedKeys(envFile, target, JOURNEY_ENV_KEYS);
  return target;
}
