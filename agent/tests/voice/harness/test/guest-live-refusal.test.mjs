// S1-3 and S2-10: a harness run is refused with the call-token message (live) or the retired-page message
// (offline), placed before any folder, clock sample, reservation or token. Hermetic: no process is started
// against a live system.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { LEGACY_PAGE_REFUSAL, LIVE_TOKEN_REFUSAL, liveTokenRefusal } from "../lib/guard.mjs";

const HERE = join(dirname(fileURLToPath(import.meta.url)), "..");

test("a live run is refused with the call-token message", () => {
  assert.equal(liveTokenRefusal({ offline: false }), LIVE_TOKEN_REFUSAL);
  assert.equal(LIVE_TOKEN_REFUSAL, "live tokens come from the worker call-token endpoint");
});

test("an offline run on a legacy path is refused with the retired-page message", () => {
  assert.equal(liveTokenRefusal({ offline: true }), LEGACY_PAGE_REFUSAL);
  assert.equal(liveTokenRefusal({ offline: true }, { wren: false }), LEGACY_PAGE_REFUSAL);
  assert.equal(LEGACY_PAGE_REFUSAL, "the legacy caller page is retired; only ui: wren calls started from the call chip run");
});

test("a live run on a legacy path stays refused unless the wren flag is exactly true", () => {
  assert.equal(liveTokenRefusal({ offline: false }, { wren: false }), LIVE_TOKEN_REFUSAL);
  assert.equal(liveTokenRefusal({ offline: false }, {}), LIVE_TOKEN_REFUSAL);
  assert.equal(liveTokenRefusal({ offline: false }, { wren: "yes" }), LIVE_TOKEN_REFUSAL);
});

test("a live ui: wren run is allowed (the site asks the call-token endpoint)", () => {
  assert.equal(liveTokenRefusal({ offline: false }, { wren: true }), null);
});

test("an offline ui: wren run is allowed by this guard; an offline legacy run is refused", () => {
  assert.equal(liveTokenRefusal({ offline: true }, { wren: true }), null);
  assert.equal(liveTokenRefusal({ offline: true }, { wren: false }), LEGACY_PAGE_REFUSAL);
});

test("run-call.mjs passes the wren flag to the guard", () => {
  const src = readFileSync(join(HERE, "run-call.mjs"), "utf8");
  assert.match(src, /liveTokenRefusal\(args, \{ wren \}\)/);
  assert.match(src, /const wren = scenario\.ui === "wren";/);
});

test("the offline check path still runs without the live refusal", () => {
  const result = spawnSync(
    process.execPath,
    [join(HERE, "run-call.mjs"), "--offline", "--check-only", "--scenario", "scenarios/call1.yaml"],
    { cwd: HERE, env: { PATH: process.env.PATH ?? "" }, encoding: "utf8", timeout: 20000 },
  );
  assert.equal(result.status, 0, result.stderr);
  assert.doesNotMatch(result.stderr, /call-token endpoint/);
  assert.doesNotMatch(result.stderr, /legacy caller page is retired/);
});

test("the ui: wren path never deletes the room with lk (it loads no LiveKit API key)", () => {
  const src = readFileSync(new URL("../run-call.mjs", import.meta.url), "utf8");
  assert.match(src, /function deleteSpendRoom\(\) \{\n\s+if \(wren \|\| !spendRoom/);
});
