// S1-3: a live harness run is refused with the call-token message, placed before any folder, clock
// sample, reservation or token. Hermetic: no process is started against a live system.
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { LIVE_TOKEN_REFUSAL, liveTokenRefusal } from "../lib/guard.mjs";

const HERE = join(dirname(fileURLToPath(import.meta.url)), "..");

test("a live run is refused with the call-token message", () => {
  assert.equal(liveTokenRefusal({ offline: false }), LIVE_TOKEN_REFUSAL);
  assert.equal(LIVE_TOKEN_REFUSAL, "live tokens come from the worker call-token endpoint");
});

test("an offline run is not refused by this guard", () => {
  assert.equal(liveTokenRefusal({ offline: true }), null);
});

test("the offline check path still runs without the live refusal", () => {
  const result = spawnSync(
    process.execPath,
    [join(HERE, "run-call.mjs"), "--offline", "--check-only", "--scenario", "scenarios/call1.yaml"],
    { cwd: HERE, env: { PATH: process.env.PATH ?? "" }, encoding: "utf8", timeout: 20000 },
  );
  assert.equal(result.status, 0, result.stderr);
  assert.doesNotMatch(result.stderr, /call-token endpoint/);
});
