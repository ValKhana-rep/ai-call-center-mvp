// Campaign admission minting for the AH protocol (S2-8, section 4.8). Node only; HS256 with a key read from a file.
// Nothing here logs the key, the admission or any value derived from them.
import { createHmac, randomBytes } from "node:crypto";
import { readFileSync } from "node:fs";
import { isAbsolute } from "node:path";
import { AH_CAMPAIGN } from "./campaigns.mjs";

export const RUN_RE = /^acc-ah-protocol-r([1-4])-(\d{8})$/;
export const SCENARIOS = Object.freeze(["AH-01", "AH-02", "AH-03", "AH-04", "AH-05", "AH-06", "AH-07", "AH-08", "canary"]);
const KINDS = Object.freeze(["protocol", "rerun", "canary"]);
const JTI_RE = /^[A-Za-z0-9_-]{22,64}$/;
const MIN_KEY_BYTES = 32;

export const b64url = (buf) => Buffer.from(buf).toString("base64url");

export function randomJti() {
  return randomBytes(24).toString("base64url");
}

// Reads the admission key from the file named by ACC_ADMISSION_KEY_FILE. Refuses a relative path, an unreadable file
// and a key shorter than 32 bytes after trimming. The key is returned as a Buffer and never logged.
export function readAdmissionKey(env = process.env, { readFile = readFileSync } = {}) {
  const p = env.ACC_ADMISSION_KEY_FILE;
  if (!p || !isAbsolute(p)) throw new Error("ACC_ADMISSION_KEY_FILE must be an absolute path");
  let raw;
  try {
    raw = readFile(p);
  } catch {
    throw new Error("ACC_ADMISSION_KEY_FILE is not readable");
  }
  const trimmed = Buffer.from(raw.toString("utf8").trim(), "utf8");
  if (trimmed.length < MIN_KEY_BYTES) throw new Error("admission key is shorter than 32 bytes");
  return trimmed;
}

// Compact JWS (HS256) for one call. Claims follow campaign-admission.claims.schema.json.
export function mintAdmission({ key, run, round, scenario, kind, maxCallS, now = Date.now, jti = randomJti() }) {
  const m = RUN_RE.exec(typeof run === "string" ? run : "");
  if (!m) throw new Error("run id is not an acc-ah-protocol run");
  const runRound = Number(m[1]);
  if (!Number.isInteger(round) || round < 0 || round > 4) throw new Error("round must be an integer 0..4");
  if (!SCENARIOS.includes(scenario)) throw new Error("scenario is not a protocol scenario");
  if (!KINDS.includes(kind)) throw new Error("kind is not protocol, rerun or canary");
  if (scenario === "canary") {
    if (round !== 0 || kind !== "canary") throw new Error("canary admissions carry round 0 and kind canary");
  } else if (round !== runRound) {
    throw new Error("round does not match the run");
  }
  if (!Number.isInteger(maxCallS) || maxCallS < 60 || maxCallS > 600) throw new Error("max_call_s must be 60..600");
  if (!JTI_RE.test(jti)) throw new Error("jti has the wrong shape");
  if (!Buffer.isBuffer(key) || key.length < MIN_KEY_BYTES) throw new Error("admission key must be a Buffer of at least 32 bytes");
  const iat = Math.floor(now() / 1000);
  const claims = {
    iss: "acc-harness", aud: "acc-call-admission", iat, nbf: iat, exp: iat + 120, jti,
    run, round, scenario, kind, max_call_s: maxCallS,
  };
  const header = b64url(JSON.stringify({ alg: "HS256", typ: "JWT" }));
  const body = b64url(JSON.stringify(claims));
  const signingInput = `${header}.${body}`;
  const sig = createHmac("sha256", key).update(signingInput).digest("base64url");
  return `${signingInput}.${sig}`;
}

export const ADMISSION_CAMPAIGN = AH_CAMPAIGN.id;
