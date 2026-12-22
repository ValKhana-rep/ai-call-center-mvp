// S1-3 and S2-10b: a harness run without ui: wren is refused with the call-token message, placed before any
// folder, clock sample, reservation or token. The legacy caller page is gone (S2-10b), so only the wren flag
// passes. Hermetic: no process is started against a live system.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { LIVE_TOKEN_REFUSAL, liveTokenRefusal } from "../lib/guard.mjs";

const HERE = join(dirname(fileURLToPath(import.meta.url)), "..");

test("a run without the wren flag is refused with the call-token message", () => {
  assert.equal(liveTokenRefusal(), LIVE_TOKEN_REFUSAL);
  assert.equal(liveTokenRefusal({ wren: false }), LIVE_TOKEN_REFUSAL);
  assert.equal(LIVE_TOKEN_REFUSAL, "live tokens come from the worker call-token endpoint");
});

test("a run without the wren flag stays refused unless the flag is exactly true", () => {
  assert.equal(liveTokenRefusal({}), LIVE_TOKEN_REFUSAL);
  assert.equal(liveTokenRefusal({ wren: "yes" }), LIVE_TOKEN_REFUSAL);
});

test("a ui: wren run is allowed by this guard (the site asks the call-token endpoint)", () => {
  assert.equal(liveTokenRefusal({ wren: true }), null);
});

test("run-call.mjs passes the wren flag to the guard", () => {
  const src = readFileSync(join(HERE, "run-call.mjs"), "utf8");
  assert.match(src, /liveTokenRefusal\(\{ wren \}\)/);
  assert.match(src, /const wren = scenario\.ui === "wren";/);
});

test("the offline check path still runs without the live refusal", () => {
  const result = spawnSync(
    process.execPath,
    [join(HERE, "run-call.mjs"), "--check-only", "--scenario", "test/fixtures/ah-quiet.yaml"],
    { cwd: HERE, env: { PATH: process.env.PATH ?? "" }, encoding: "utf8", timeout: 20000 },
  );
  assert.equal(result.status, 0, result.stderr);
  assert.doesNotMatch(result.stderr, /call-token endpoint/);
});

test("the legacy caller page and its static server are gone from the harness", () => {
  const src = readFileSync(join(HERE, "run-call.mjs"), "utf8");
  assert.doesNotMatch(src, /caller\.html/);
  assert.doesNotMatch(src, /startStaticServer|mintParticipantToken|reserveCallRecord/);
});
