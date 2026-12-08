// Hermetic tests for the harness logic. No network, no browser, no LiveKit, no secrets.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { createHmac } from "node:crypto";
import { parseDotenv, loadNamedKeys } from "../lib/env.mjs";
import { makeRedactor } from "../lib/redact.mjs";
import { parseAgentState, parseRpcResult } from "../lib/state.mjs";
import { reserveCall, CallCapReached, readCounter } from "../lib/counter.mjs";
import { decodeClaims } from "../lib/mint.mjs";
import { loadScenario, ALLOWED_CLICKS } from "../lib/scenario.mjs";
import { describeWav } from "../lib/wavs.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const WAV_DIR = join(HERE, "..", "..", "wavs");
const HARNESS = join(HERE, "..");
const tmp = () => mkdtempSync(join(tmpdir(), "acc-harness-test-"));

test("dotenv parser keeps values, skips comments and blanks, strips quotes", () => {
  const out = parseDotenv('# c\n\nLIVEKIT_URL="wss://x.example"\nGOOGLE_API_KEY=abc=def\nEMPTY=\n');
  assert.equal(out.LIVEKIT_URL, "wss://x.example");
  assert.equal(out.GOOGLE_API_KEY, "abc=def");
  assert.equal(out.EMPTY, "");
});

test("loadNamedKeys loads only the named keys and reports names, not values", () => {
  const dir = tmp();
  const f = join(dir, "e.env");
  writeFileSync(f, "LIVEKIT_URL=wss://a\nLIVEKIT_API_KEY=k1\nFRAPPE_RECEPTIONIST_API_SECRET=never\n");
  const target = {};
  const r = loadNamedKeys(f, target, ["LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"]);
  assert.deepEqual(r.loaded, ["LIVEKIT_URL", "LIVEKIT_API_KEY"]);
  assert.deepEqual(r.empty, ["LIVEKIT_API_SECRET"]);
  assert.equal("FRAPPE_RECEPTIONIST_API_SECRET" in target, false);
});

test("redactor masks secret values, JWT shapes and e-mail addresses", () => {
  const r = makeRedactor(["sup3rSecretValue"]);
  const text = r.redact("key sup3rSecretValue; mail alex.rivera@example.test; tok aaaaaaaaaaaa.bbbbbbbbbbbb.cccccccccccc");
  assert.ok(!text.includes("sup3rSecretValue"));
  assert.ok(!text.includes("alex.rivera@example.test"));
  assert.ok(text.includes("[JWT-REDACTED]"));
  assert.throws(() => r.assertClean("still sup3rSecretValue here", "x"), /secret value/);
  assert.throws(() => r.assertClean("aaaaaaaaaaaa.bbbbbbbbbbbb.cccccccccccc", "y"), /token-shaped/);
  assert.doesNotThrow(() => r.assertClean("nothing sensitive", "z"));
});

test("redactor ignores very short values (avoids masking ordinary text)", () => {
  const r = makeRedactor(["abc"]);
  assert.equal(r.redact("abc def"), "abc def");
});

test("agent state is read from the trailing parenthesis of #agent-state", () => {
  assert.equal(parseAgentState("agent-AJ_x (listening)"), "listening");
  assert.equal(parseAgentState("agent-AJ_x (speaking)  "), "speaking");
  assert.equal(parseAgentState("not in the room yet (waiting for dispatch)"), null);
  assert.equal(parseAgentState("more than one agent participant: RPCs disabled"), null);
  assert.equal(parseAgentState(null), null);
});

test("RPC result is the last column of a log line", () => {
  assert.equal(parseRpcResult("10:01:02 AM  receptionist.verification.submit  verified"), "verified");
  assert.equal(parseRpcResult("nothing"), null);
});

test("call counter enforces the cap of 3 and writes before use", () => {
  const path = join(tmp(), "call-counter.json");
  assert.equal(reserveCall(path, "call1", 3), 1);
  assert.equal(reserveCall(path, "call2", 3), 2);
  assert.equal(reserveCall(path, "call3", 3), 3);
  assert.throws(() => reserveCall(path, "call4", 3), CallCapReached);
  const state = readCounter(path);
  assert.equal(state.calls, 3);
  assert.deepEqual(state.history.map((h) => h.call), ["call1", "call2", "call3"]);
});

test("counter refuses a cap other than 3", () => {
  const path = join(tmp(), "c.json");
  reserveCall(path, "call1", 3);
  assert.throws(() => reserveCall(path, "call2", 5), /counter cap is 3, expected 5/);
});

test("counter fails closed on a malformed calls field", () => {
  const cases = {
    missing: {},
    null: { calls: null },
    string: { calls: "1" },
    negative: { calls: -1 },
    fraction: { calls: 1.5 },
  };
  for (const [name, body] of Object.entries(cases)) {
    const path = join(tmp(), `${name}.json`);
    writeFileSync(path, JSON.stringify({ cap: 3, history: [], ...body }));
    assert.throws(() => reserveCall(path, "call1", 3), /refusing to reserve/, name);
    assert.deepEqual(JSON.parse(readFileSync(path, "utf8")), { cap: 3, history: [], ...body }, `${name} unchanged`);
  }
});

test("counter fails closed on a non-array history", () => {
  const path = join(tmp(), "c.json");
  writeFileSync(path, JSON.stringify({ cap: 3, calls: 0, history: "none" }));
  assert.throws(() => reserveCall(path, "call1", 3), /'history' must be an array/);
  writeFileSync(path, JSON.stringify({ cap: 3, calls: 0 }));
  assert.throws(() => reserveCall(path, "call1", 3), /'history' must be an array/);
});

test("token claims decode without the signature, and expose only non-secret fields", () => {
  const b64 = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
  const header = b64({ alg: "HS256", typ: "JWT" });
  const payload = b64({ video: { room: "acc-p1-c1-x", roomJoin: true }, sub: "autotest-caller-c1", iat: 1000, nbf: 1000, exp: 1900, roomConfig: { agents: [{ agentName: "ai-receptionist" }] } });
  const sig = createHmac("sha256", "test-only-key").update(`${header}.${payload}`).digest("base64url");
  const claims = decodeClaims(`${header}.${payload}.${sig}`);
  assert.deepEqual(claims, { room: "acc-p1-c1-x", roomJoin: true, identity: "autotest-caller-c1", ttl_seconds: 900, has_agent_dispatch: true });
  assert.ok(!JSON.stringify(claims).includes(sig));
});

test("scenarios validate: <=180 s, allowed actions, allowed click targets, manifest WAVs only", () => {
  const dir = tmp();
  const good = join(dir, "ok.yaml");
  writeFileSync(good, "id: t\nmax_seconds: 180\nsteps:\n  - {id: a, do: speak, wav: step02_opening_hours.wav}\n  - {id: b, do: click, selector: '#confirm'}\n");
  assert.equal(loadScenario(good, WAV_DIR).id, "t");
  const tooLong = join(dir, "long.yaml");
  writeFileSync(tooLong, "id: t\nmax_seconds: 200\nsteps:\n  - {id: a, do: hangup}\n");
  assert.throws(() => loadScenario(tooLong, WAV_DIR), /max_seconds/);
  const badClick = join(dir, "click.yaml");
  writeFileSync(badClick, "id: t\nmax_seconds: 60\nsteps:\n  - {id: a, do: click, selector: '#token'}\n");
  assert.throws(() => loadScenario(badClick, WAV_DIR), /selector not allowed/);
  const badWav = join(dir, "wav.yaml");
  writeFileSync(badWav, "id: t\nmax_seconds: 60\nsteps:\n  - {id: a, do: speak, wav: not_in_manifest.wav}\n");
  assert.throws(() => loadScenario(badWav, WAV_DIR), /not in manifest/);
  assert.ok(ALLOWED_CLICKS.has("#confirm") && !ALLOWED_CLICKS.has("#token") && !ALLOWED_CLICKS.has("#code"));
});

test("the three Phase 1 scenarios match the owner's call plan", () => {
  const c1 = loadScenario(join(HARNESS, "scenarios", "call1.yaml"), WAV_DIR);
  const c2 = loadScenario(join(HARNESS, "scenarios", "call2.yaml"), WAV_DIR);
  const c3 = loadScenario(join(HARNESS, "scenarios", "call3.yaml"), WAV_DIR);
  const speaks = (c) => c.steps.filter((s) => s.do === "speak").map((s) => s.run_sheet_step ?? s.id);
  assert.deepEqual(speaks(c1), ["1", "2"]);
  assert.ok(speaks(c2).includes("3") && speaks(c2).includes("5") && speaks(c2).includes("9") && speaks(c2).includes("10") && speaks(c2).includes("13"));
  assert.deepEqual(speaks(c3), ["19"]);
  for (const c of [c1, c2, c3]) assert.ok(c.max_seconds <= 180);
});

test("WAV description reads RIFF header and duration", () => {
  const d = describeWav(join(WAV_DIR, "step02_opening_hours.wav"));
  assert.equal(d.sampleRate, 16000);
  assert.equal(d.channels, 1);
  assert.equal(d.bits, 16);
  assert.ok(d.durationS > 1 && d.durationS < 10);
  assert.match(d.sha256, /^[0-9a-f]{64}$/);
});

test("the committed step 9 booking WAV is regenerated from the call 2 run params", () => {
  const m = JSON.parse(readFileSync(join(WAV_DIR, "manifest.json"), "utf8").replace(/^﻿/, ""));
  const s9 = m.wavs.find((w) => w.file === "step09_booking_request.wav");
  assert.equal(s9.placeholder, false);
  assert.equal(s9.date_source, "run-params:run-params-call2.json");
  assert.match(s9.text, /Wednesday, December 9, 2026/);
  // The manifest hash must match the file on disk, or a live run would refuse the WAV.
  assert.equal(s9.sha256, describeWav(join(WAV_DIR, "step09_booking_request.wav")).sha256);
  const params = JSON.parse(readFileSync(join(WAV_DIR, "run-params-call2.json"), "utf8"));
  assert.equal(params.weekday_date, "2026-12-09");
  assert.equal(m.wavs.find((w) => w.file === "step06_identity_email.wav").placeholder, false);
});
