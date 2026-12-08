#!/usr/bin/env node
// Read-only, free: lists the Gemini API models with the key sent as a header. Never prints the key
// or the response body. Reports whether the configured voice model is listed and which methods it
// supports, and the field names the API exposes (tier fields, if any). No generate endpoint is called.
import https from "node:https";
import { loadNamedKeys } from "./lib/env.mjs";
import { debugRefusal } from "./lib/guard.mjs";

// This script sends the Gemini key over HTTPS: refuse when debug logging could echo it.
const refusal = debugRefusal(process.env);
if (refusal) { console.log(refusal); process.exit(2); }
// The env file is an explicit input (argument or ACC_VOICE_ENV_FILE); there is no workstation default.
const envFile = process.argv[2] || process.env.ACC_VOICE_ENV_FILE;
if (!envFile) { console.log("usage: node gemini-model-check.mjs <absolute path to env file> (or set ACC_VOICE_ENV_FILE)"); process.exit(2); }
const env = {};
const { loaded } = loadNamedKeys(envFile, env, ["GOOGLE_API_KEY", "AGENT_VOICE_MODEL"]);
if (!loaded.includes("GOOGLE_API_KEY")) { console.log("GOOGLE_API_KEY: absent or empty"); process.exit(2); }
const target = (loaded.includes("AGENT_VOICE_MODEL") ? env.AGENT_VOICE_MODEL : "gemini-3.8-live").replace(/^models\//, "");
console.log(`configured voice model id: ${target} (${loaded.includes("AGENT_VOICE_MODEL") ? "from AGENT_VOICE_MODEL" : "config default"})`);

const models = [];
const fieldNames = new Set();
let status = 0;
let errorStatus = null;
let pageToken = "";
do {
  const path = `/v1beta/models?pageSize=1000${pageToken ? `&pageToken=${encodeURIComponent(pageToken)}` : ""}`;
  const res = await get(path, env.GOOGLE_API_KEY);
  status = res.status;
  if (status !== 200) { errorStatus = res.error; break; }
  for (const m of res.body.models || []) {
    models.push(m);
    Object.keys(m).forEach((k) => fieldNames.add(k));
  }
  pageToken = res.body.nextPageToken || "";
} while (pageToken);

console.log(`HTTP ${status}${errorStatus ? ` (error status: ${errorStatus})` : ""}; models listed: ${models.length}`);
if (status === 200) {
  const hit = models.find((m) => m.name === `models/${target}`);
  console.log(`configured model listed: ${hit ? "yes" : "no"}`);
  if (hit) {
    const methods = hit.supportedGenerationMethods || [];
    console.log(`supportedGenerationMethods: ${methods.join(", ")}`);
    console.log(`supports bidiGenerateContent: ${methods.includes("bidiGenerateContent") ? "yes" : "no"}`);
  }
  console.log(`model object fields the API exposes: ${[...fieldNames].sort().join(", ")}`);
  const tierish = [...fieldNames].filter((f) => /tier|quota|billing|plan/i.test(f));
  console.log(`tier/quota/billing fields in this response: ${tierish.length ? tierish.join(", ") : "none"}`);
}
process.exit(status === 200 && models.length ? 0 : 1);

function get(path, key) {
  return new Promise((resolve, reject) => {
    const req = https.request({ host: "generativelanguage.googleapis.com", path, method: "GET", headers: { "x-goog-api-key": key, accept: "application/json" }, timeout: 20000 }, (res) => {
      let data = "";
      res.on("data", (d) => { data += d; });
      res.on("end", () => {
        let body = {};
        try { body = JSON.parse(data); } catch { /* non-JSON body is withheld */ }
        resolve({ status: res.statusCode, body, error: body?.error?.status ?? null });
      });
    });
    req.on("timeout", () => req.destroy(new Error("timeout")));
    req.on("error", (e) => reject(new Error(`request failed: ${e.code || "error"}`)));
    req.end();
  });
}
