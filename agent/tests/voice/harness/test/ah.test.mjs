// AH protocol (S2-8) hermetic tests. No browser, no network beyond 127.0.0.1, no live key. Placeholder WAVs only.
import { test, describe } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, readFileSync, readdirSync, existsSync, mkdirSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createHash, createHmac, randomBytes } from "node:crypto";
import { spawnSync } from "node:child_process";
import YAML from "yaml";
import { loadScenario, assertLiveWavs } from "../lib/scenario.mjs";
import { liveWrenRefusal, modeRefusal, OFFLINE_ONLY_REFUSAL } from "../lib/ah-guards.mjs";
import { LISTED_METRICS, REQUIRED_COUNTS } from "../lib/baseline.mjs";
import { parseAllowedOrigins } from "../lib/portable.mjs";
import { checkAhBinding, hasMidClausePauseClip } from "../lib/ah-scenario.mjs";
import { CALL_TOKEN_PATH, CALL_KEY_RE, injectAdmission, installTokenRoute, parseTokenReply } from "../lib/call-token-route.mjs";
import { mintAdmission, readAdmissionKey, RUN_RE } from "../lib/admission.mjs";
import { WREN, DESK, WREN_LISTENING_COPY, agentStateOf, matchHistory, voiceActiveInWindow, wrongCode } from "../lib/panels.mjs";
import { buildRoundManifest, writeManifestAtomic } from "../lib/round-manifest.mjs";
import { createServer } from "node:http";
import { request as playwrightRequest } from "playwright-core";
import { openStaffContext } from "../lib/staff.mjs";
import { openTestInbox } from "../lib/inbox.mjs";
import { makeFrappeClient } from "../journeys/frappe.mjs";
import {
  ALL_AH_CLIPS, AH_LINES, ANCHORS, assertAnchorText, assertClipShape, composeWithPause, makePlaceholderWav, pcmOf,
  renderAnchors, writePlaceholders,
} from "../../wavs/gen_wavs.mjs";

const SCENARIOS_DIR = fileURLToPath(new URL("../scenarios/", import.meta.url));
const ROOT = new URL("../../../../../", import.meta.url);
const EXPECTED = fileURLToPath(new URL("docs/receptionist/contracts/expected-records.json", ROOT));
const CONTRACT_MD = fileURLToPath(new URL("docs/receptionist/contracts/dom-contract.md", ROOT));
const RUN_CALL = fileURLToPath(new URL("../run-call.mjs", import.meta.url));
const DESK_JS = fileURLToPath(new URL("apps/ai_call_center/ai_call_center/public/js/desk_call_panel.js", ROOT));
const expected = JSON.parse(readFileSync(EXPECTED, "utf8"));

const tmp = () => mkdtempSync(join(tmpdir(), "acc-ah-test-"));
const sharedWavs = tmp();
writePlaceholders(sharedWavs);
const ID_CHARS = "0123456789abcdefghjkmnpqrstvwxyz";
const ulid = () => Array.from(randomBytes(26), (b) => ID_CHARS[b % 32]).join("");
const KEY_SAMPLE = "acc-call-01jf3x8q2v7m4k9n6p5r3t2w1y";

describe("scenario format (ui: wren)", () => {
  test("T-A1 loadScenario accepts every ah0N.yaml with the right id", () => {
    for (let n = 1; n <= 8; n++) {
      const doc = loadScenario(join(SCENARIOS_DIR, `ah0${n}.yaml`), sharedWavs);
      assert.equal(doc.ui, "wren");
      assert.equal(doc.campaign, "acc-ah-protocol");
      assert.equal(doc.id, `AH-0${n}`);
    }
  });

  test("T-A2 ui: wren refusals name the offending step or field", () => {
    const base = { id: "AH-01", campaign: "acc-ah-protocol", ui: "wren", max_seconds: 360, objective: "o", persona: "p", chat: [], steps: [{ do: "hangup" }] };
    const cases = [
      [{ steps: [{ do: "click", selector: "#confirm" }] }, /click/],
      [{ steps: [{ do: "wait_agent", state: "listening" }] }, /wait_agent/],
      [{ steps: [{ do: "teleport" }] }, /unknown action teleport/],
      [{ objective: undefined }, /objective/],
      [{ chat: ["my code is 123"] }, /chat 1/],
      [{ room_prefix: "acc-x" }, /room_prefix/],
      [{ campaign: undefined }, /campaign/],
      [{ steps: [{ do: "expect_state", target: "guest" }] }, /needs one of state/],
      [{ steps: [{ do: "speak_over", wav: "ah_anchor_ah08_interrupt.wav", onset_delay_ms: 2000 }] }, /onset_delay_ms/],
      [{ steps: [{ do: "staff_join", max_claim_s: 30 }] }, /max_claim_s/],
    ];
    for (const [patch, re] of cases) {
      const doc = { ...base, ...patch };
      for (const k of Object.keys(doc)) if (doc[k] === undefined) delete doc[k];
      const file = join(tmp(), "bad.yaml");
      writeFileSync(file, JSON.stringify(doc));
      // YAML is a superset of JSON, so the loader reads this file directly.
      assert.throws(() => loadScenario(file, sharedWavs), re, JSON.stringify(patch));
    }
  });

  test("T-A3 legacy scenarios are refused: only ui: wren loads", () => {
    const file = join(tmp(), "call1.yaml");
    writeFileSync(file, "id: call1\nmax_seconds: 60\nsteps:\n  - {id: a, do: hangup}\n");
    assert.throws(() => loadScenario(file, sharedWavs), /legacy scenarios are retired/);
  });

  test("T-A4 every scenario is bound to expected-records.json (section 2.3)", () => {
    const docs = [];
    for (let n = 1; n <= 8; n++) {
      const file = join(SCENARIOS_DIR, `ah0${n}.yaml`);
      const doc = loadScenario(file, sharedWavs);
      docs.push(doc);
      assert.deepEqual(checkAhBinding(doc, expected), [], doc.id);
    }
    assert.ok(hasMidClausePauseClip(docs, (wav) => ALL_AH_CLIPS.find((c) => c.file === wav)?.pause_ms), "a 400..600 ms mid-clause pause is spoken");
  });

  test("T-A5 clip table: scenario wavs are listed; every line passes the digit rule; one parts clip with 500 ms", () => {
    const listed = new Set(ALL_AH_CLIPS.map((c) => c.file));
    for (let n = 1; n <= 8; n++) {
      const doc = loadScenario(join(SCENARIOS_DIR, `ah0${n}.yaml`), sharedWavs);
      for (const s of doc.steps) if (s.wav) assert.ok(listed.has(s.wav), s.wav);
    }
    for (const l of AH_LINES) assert.doesNotThrow(() => assertAnchorText(l.text), l.id);
    const parts = ALL_AH_CLIPS.filter((c) => c.parts);
    assert.equal(parts.length, 1);
    assert.equal(parts[0].pause_ms, 500);
    for (const c of ALL_AH_CLIPS) assert.doesNotThrow(() => assertClipShape(c), c.id);
  });

  test("T-A6 placeholder and composed clips: 500 ms gap, a + gap + b duration", () => {
    const a = makePlaceholderWav({ seconds: 0.6 });
    const b = makePlaceholderWav({ seconds: 0.6 });
    const composed = composeWithPause(a, b, 500);
    const sec = (buf) => pcmOf(buf).length / 2 / 16000;
    assert.ok(Math.abs(sec(composed) - (0.6 + 0.5 + 0.6)) <= 1 / 16000 + 1e-9);
    const pad = makePlaceholderWav({ seconds: 1.2, pauseMs: 500, pauseAtS: 0.6 });
    const samples = pcmOf(pad);
    let run = 0; let best = 0; let start = -1; let bestStart = -1;
    for (let i = 0; i < samples.length / 2; i++) {
      if (samples.readInt16LE(i * 2) === 0) { if (run === 0) start = i; run++; if (run > best) { best = run; bestStart = start; } } else run = 0;
    }
    assert.ok(Math.abs(best - 8000) <= 1, `gap of ${best} samples`);
    assert.ok(Math.abs(bestStart / 16000 - 0.6) <= 1 / 16000 + 1e-9);
    assert.throws(() => composeWithPause(Buffer.alloc(44), b, 500), /canonical|16 kHz|bad data size|44-byte/);
    const wav8k = Buffer.from(b);
    wav8k.writeUInt32LE(8000, 24);
    assert.throws(() => composeWithPause(wav8k, b, 500), /16 kHz/);
  });

  test("T-A13 round manifest: order, duplicate refusal, skip counts and atomic write", () => {
    const run = "acc-ah-protocol-r1-20261218";
    const root = tmp();
    const keys = [ulid(), ulid(), ulid()];
    const verdicts = [
      { key: keys[1], started: "2026-12-18T10:02:00Z", run },
      { key: keys[0], started: "2026-12-18T10:01:00Z", run },
      { key: keys[2], started: "2026-12-18T10:03:00Z", run },
    ];
    verdicts.forEach((v, i) => {
      const d = join(root, `call-${i}`);
      mkdirSync(d, { recursive: true });
      writeFileSync(join(d, "verdict.json"), JSON.stringify({ ah_run: v.run, call_key: `acc-call-${v.key}`, started_at: v.started }));
    });
    const other = join(root, "other");
    mkdirSync(other, { recursive: true });
    writeFileSync(join(other, "verdict.json"), JSON.stringify({ ah_run: "acc-ah-protocol-r2-20261218", call_key: `acc-call-${ulid()}`, started_at: "2026-12-18T09:00:00Z" }));
    const bad = join(root, "bad");
    mkdirSync(bad, { recursive: true });
    writeFileSync(join(bad, "verdict.json"), "{not json");
    const nokey = join(root, "nokey");
    mkdirSync(nokey, { recursive: true });
    writeFileSync(join(nokey, "verdict.json"), JSON.stringify({ ah_run: run, started_at: "2026-12-18T10:04:00Z" }));
    const { manifest, skipped } = buildRoundManifest({ run, site: "preview.example.test", runRoot: root });
    assert.deepEqual(manifest.call_keys, keys.map((k) => `acc-call-${k}`));
    assert.equal(skipped, 3, "other run, unreadable and keyless verdicts are skipped");
    assert.throws(() => buildRoundManifest({ run, site: "bad site!", runRoot: root }), /site/);
    const dupRoot = tmp();
    for (const name of ["a", "b"]) {
      mkdirSync(join(dupRoot, name));
      writeFileSync(join(dupRoot, name, "verdict.json"), JSON.stringify({ ah_run: run, call_key: `acc-call-${keys[0]}`, started_at: "2026-12-18T10:00:00Z" }));
    }
    assert.throws(() => buildRoundManifest({ run, site: "s.example", runRoot: dupRoot }), /duplicate call_key/);
    const out = join(tmp(), "manifest.json");
    writeManifestAtomic(out, manifest);
    assert.deepEqual(JSON.parse(readFileSync(out, "utf8")), manifest);
    assert.equal(readdirSync(join(out, "..")).filter((f) => f.endsWith(".tmp")).length, 0);
    assert.match(readFileSync(out, "utf8"), /\n  "run"/, "two-space indent");
  });
});

describe("admission and call token", () => {
  test("T-A8c connectWren mints kind rerun when --rerun-of is set, protocol otherwise", () => {
    const src = readFileSync(RUN_CALL, "utf8");
    assert.match(src, /kind: args\.rerunOf \? "rerun" : "protocol",/, "connectWren picks the kind from args.rerunOf");
    assert.doesNotMatch(src, /kind: "protocol",\s*\n\s*maxCallS: scenario\.max_seconds/, "no hardcoded protocol kind");
    const key = randomBytes(32);
    const base = { key, run: "acc-ah-protocol-r1-20261218", round: 1, scenario: "AH-02", maxCallS: 360, now: () => 1798761600000, jti: "abcdefghijklmnopqrstuv" };
    assert.doesNotThrow(() => mintAdmission({ ...base, kind: "rerun" }));
    assert.doesNotThrow(() => mintAdmission({ ...base, kind: "protocol" }));
  });

  test("T-A8 mintAdmission: header, claims, HMAC and refusals", () => {
    const key = randomBytes(32);
    const fixed = () => 1798761600000;
    const jti = "abcdefghijklmnopqrstuv";
    const tok = mintAdmission({ key, run: "acc-ah-protocol-r1-20261218", round: 1, scenario: "AH-02", kind: "protocol", maxCallS: 360, now: fixed, jti });
    const [h, b, s] = tok.split(".");
    assert.deepEqual(JSON.parse(Buffer.from(h, "base64url").toString()), { alg: "HS256", typ: "JWT" });
    const claims = JSON.parse(Buffer.from(b, "base64url").toString());
    assert.equal(claims.iss, "acc-harness");
    assert.equal(claims.aud, "acc-call-admission");
    assert.equal(claims.exp - claims.iat, 120);
    assert.equal(claims.max_call_s, 360);
    assert.equal(claims.scenario, "AH-02");
    assert.ok(RUN_RE.test(claims.run));
    assert.equal(s, createHmac("sha256", key).update(`${h}.${b}`).digest("base64url"));
    assert.match(claims.jti, /^[A-Za-z0-9_-]{22,64}$/);
    const base = { key, run: "acc-ah-protocol-r1-20261218", round: 1, scenario: "AH-02", kind: "protocol", maxCallS: 360, now: fixed, jti };
    assert.throws(() => mintAdmission({ ...base, run: "acc-ah-protocol-r5-20261218", round: 5 }), /run id/);
    assert.throws(() => mintAdmission({ ...base, round: 2 }), /round/);
    assert.throws(() => mintAdmission({ ...base, scenario: "AH-09" }), /scenario/);
    assert.throws(() => mintAdmission({ ...base, kind: "x" }), /kind/);
    assert.throws(() => mintAdmission({ ...base, maxCallS: 30 }), /max_call_s/);
    assert.throws(() => mintAdmission({ ...base, maxCallS: 700 }), /max_call_s/);
    assert.throws(() => mintAdmission({ ...base, key: randomBytes(16) }), /32 bytes/);
  });

  test("T-A8b readAdmissionKey refuses a relative path and a short file", () => {
    assert.throws(() => readAdmissionKey({ ACC_ADMISSION_KEY_FILE: "key.txt" }), /absolute/);
    const short = join(tmp(), "short.key");
    writeFileSync(short, "abc\n");
    assert.throws(() => readAdmissionKey({ ACC_ADMISSION_KEY_FILE: short }), /32 bytes/);
    const ok = join(tmp(), "ok.key");
    writeFileSync(ok, "x".repeat(40) + "\n");
    assert.equal(readAdmissionKey({ ACC_ADMISSION_KEY_FILE: ok }).length, 40);
  });

  test("T-A9 injectAdmission and parseTokenReply", () => {
    const out = JSON.parse(injectAdmission(JSON.stringify({ v: 1, page: "/stay" }), "tok"));
    assert.deepEqual(out, { v: 1, page: "/stay", admission: "tok" });
    assert.throws(() => injectAdmission(JSON.stringify({ v: 1, admission: "x" }), "tok"), /already carries/);
    assert.throws(() => injectAdmission(JSON.stringify({ v: 2 }), "tok"), /version 1/);
    const room = KEY_SAMPLE;
    const good = { room_name: room, call_key: room, participant_identity: `guest-${"01jf3x8q2v7m4k9n6p5r3t2w1y".slice(0, 26)}`, contract: "acc-receptionist/1", server_url: "wss://livekit.example.test", participant_token: "tok", max_call_s: 360 };
    assert.deepEqual(parseTokenReply(201, JSON.stringify(good), "livekit.example.test"), { ok: true, callKey: room });
    const reject = (patch) => parseTokenReply(201, JSON.stringify({ ...good, ...patch }), "livekit.example.test");
    assert.deepEqual(reject({ call_key: "acc-call-" + "0".repeat(26) }), { ok: false, error: "reply_invalid" });
    assert.deepEqual(reject({ room_name: "acc-call-" + "a".repeat(26) }), { ok: false, error: "reply_invalid" });
    assert.deepEqual(reject({ room_name: "acc-call-" + "u".repeat(26), call_key: "acc-call-" + "u".repeat(26) }), { ok: false, error: "reply_invalid" });
    assert.deepEqual(reject({ server_url: "wss://other.example.test" }), { ok: false, error: "reply_invalid" });
    assert.deepEqual(reject({ server_url: "ws://livekit.example.test" }), { ok: false, error: "reply_invalid" });
    assert.deepEqual(parseTokenReply(403, JSON.stringify({ error: "admission_used" }), "h"), { ok: false, error: "admission_used" });
    assert.deepEqual(parseTokenReply(500, "<html>boom</html>", "h"), { ok: false, error: "unreadable" });
    assert.equal(CALL_TOKEN_PATH, "/azure-haven/api/call-token");
    const result = JSON.stringify(parseTokenReply(201, JSON.stringify(good), "livekit.example.test"));
    assert.doesNotMatch(result, /participant_token|server_url|fake-not-a-token/);
  });
});

describe("pure panel helpers", () => {
  test("T-A10 matchHistory, voiceActiveInWindow, agentStateOf and wrongCode", () => {
    const h = [
      { state: "initial_hold", hold: "none", floor: "ai", notice: "" },
      { state: "transferred", hold: "none", floor: "staff", notice: "" },
      { state: "transferred", hold: "staff", floor: "staff", notice: "" },
    ];
    assert.equal(matchHistory(h, 0, { state: "initial_hold" }), 0);
    assert.equal(matchHistory(h, 1, { state: "initial_hold" }), -1);
    assert.equal(matchHistory(h, 1, { state: "transferred" }), 1);
    assert.equal(matchHistory(h, 1, { hold: "staff" }), 2);
    assert.equal(matchHistory(h, 2, { state: "transferred" }), 2, "same entry may satisfy the next expectation");
    const v = [{ testid: "wren-call-voice", active: true, t: 100 }, { testid: "wren-call-voice", active: false, t: 900 }];
    assert.equal(voiceActiveInWindow(v, 150, 200), true);
    assert.equal(voiceActiveInWindow(v, 950, 1000), false);
    assert.equal(voiceActiveInWindow(v, 500, 600), true, "last entry before the window is active");
    assert.equal(agentStateOf({ voiceActive: true, label: "" }), "speaking");
    assert.equal(agentStateOf({ voiceActive: false, label: WREN_LISTENING_COPY[0] }), "listening");
    assert.equal(agentStateOf({ voiceActive: false, label: "other" }), null);
    assert.equal(wrongCode("123459"), "123450");
    assert.equal(wrongCode("000001"), "000002");
  });

  test("T-A11 every WREN and DESK testid is in dom-contract.md", () => {
    const md = readFileSync(CONTRACT_MD, "utf8");
    for (const id of [...Object.values(WREN), ...Object.values(DESK)]) {
      assert.ok(md.includes(id), `missing from dom-contract.md: ${id}`);
    }
  });

  test("T-A12 every DESK testid appears in the Desk panel script (needs S2-2)", () => {
    const js = readFileSync(DESK_JS, "utf8");
    for (const id of Object.values(DESK)) assert.ok(js.includes(id), `desk_call_panel.js lacks ${id}`);
  });

  test("CALL_KEY_RE accepts the contract example and rejects a bad alphabet", () => {
    assert.ok(CALL_KEY_RE.test(KEY_SAMPLE));
    assert.ok(!CALL_KEY_RE.test("acc-call-" + "u".repeat(26)));
  });
});


// Credential requests refuse redirects: staff login, test inbox and the Frappe client. Server A answers with a 307 or
// 308 whose Location points at server B, which records every request. The real Playwright request context runs with no
// browser launched; the fake browser supplies only what the functions call before the login.
describe("credential requests refuse redirects", () => {
  const LOGIN = "/api/method/login";
  const LIST = "/api/method/ai_call_center.api.verification.list_test_messages";
  const NO_ADDRESS = /127\.0\.0\.1|localhost|https?:|:\d{2,5}\b/;
  const listen = (handler) => new Promise((resolve) => {
    const server = createServer(handler);
    server.listen(0, "127.0.0.1", () => resolve({ server, origin: `http://127.0.0.1:${server.address().port}` }));
  });
  const stop = (server) => new Promise((resolve) => { server.closeAllConnections(); server.close(() => resolve()); });
  const ok200 = (res, body, headers = {}) => {
    res.writeHead(200, { "content-type": "application/json", ...headers });
    res.end(body);
  };
  const redirect = (res, status, location) => { res.writeHead(status, { location }); res.end(); };
  const notFound = (res) => { res.writeHead(404); res.end(); };
  const recorder = async () => {
    const hits = [];
    const srv = await listen((req, res) => {
      hits.push(`${req.method} ${req.url}`);
      ok200(res, '{"message":"Logged In"}');
    });
    return { ...srv, hits };
  };
  const logSink = () => {
    const events = [];
    return { events, event: (name, data) => { events.push({ name, data }); } };
  };
  const fakePage = () => {
    let at = "about:blank";
    return { setDefaultTimeout() {}, async goto(url) { at = url; }, url: () => at };
  };
  const fakeBrowser = (request) => ({
    async newContext() {
      return {
        request,
        grantPermissions: async () => {},
        addInitScript: async () => {},
        newPage: async () => fakePage(),
        close: async () => {},
      };
    },
  });

  for (const status of [307, 308]) {
    test(`staff login refuses a ${status} and never contacts the redirect target`, async () => {
      const b = await recorder();
      const a = await listen((req, res) => {
        if (req.method === "POST" && req.url === LOGIN) return redirect(res, status, `${b.origin}${LOGIN}`);
        return notFound(res);
      });
      const ctx = await playwrightRequest.newContext();
      const log = logSink();
      try {
        await assert.rejects(
          openStaffContext({
            browser: fakeBrowser(ctx), deskOrigin: a.origin, user: "example-staff", password: "example-pass",
            initScripts: [], applyPolicy: async () => {}, log,
          }),
          (err) => {
            assert.equal(err.message, "staff login failed");
            assert.doesNotMatch(err.message, NO_ADDRESS);
            return true;
          },
        );
        assert.deepEqual(b.hits, []);
        assert.deepEqual(log.events, [{ name: "staff_login", data: { ok: false } }]);
      } finally {
        await ctx.dispose();
        await stop(a.server);
        await stop(b.server);
      }
    });
  }

  test("staff login with a 200 answer goes through and logs ok", async () => {
    const a = await listen((req, res) => {
      if (req.method === "POST" && req.url === LOGIN) {
        return ok200(res, '{"message":"Logged In"}', { "set-cookie": "sid=example-session; Path=/; HttpOnly" });
      }
      return notFound(res);
    });
    const ctx = await playwrightRequest.newContext();
    const log = logSink();
    try {
      const staff = await openStaffContext({
        browser: fakeBrowser(ctx), deskOrigin: a.origin, user: "example-staff", password: "example-pass",
        initScripts: [], applyPolicy: async () => {}, log,
      });
      assert.equal(staff.page.url(), `${a.origin}/app`);
      assert.deepEqual(log.events, [{ name: "staff_login", data: { ok: true } }]);
      await staff.context.close();
    } finally {
      await ctx.dispose();
      await stop(a.server);
    }
  });

  for (const status of [307, 308]) {
    test(`test inbox login refuses a ${status} and never contacts the redirect target`, async () => {
      const b = await recorder();
      const a = await listen((req, res) => {
        if (req.method === "POST" && req.url === LOGIN) return redirect(res, status, `${b.origin}${LOGIN}`);
        return notFound(res);
      });
      const ctx = await playwrightRequest.newContext();
      try {
        await assert.rejects(
          openTestInbox({
            browser: fakeBrowser(ctx), deskOrigin: a.origin, user: "example-inbox", password: "example-pass",
            log: logSink(),
          }),
          (err) => {
            assert.equal(err.message, "test inbox login failed");
            assert.doesNotMatch(err.message, NO_ADDRESS);
            return true;
          },
        );
        assert.deepEqual(b.hits, []);
      } finally {
        await ctx.dispose();
        await stop(a.server);
        await stop(b.server);
      }
    });
  }

  test("test inbox read refuses a 307 from the list path and never contacts the target", async () => {
    const b = await recorder();
    const a = await listen((req, res) => {
      if (req.method === "POST" && req.url === LOGIN) {
        return ok200(res, '{"message":"Logged In"}', { "set-cookie": "sid=example-inbox; Path=/; HttpOnly" });
      }
      if (req.method === "POST" && req.url === LIST) return redirect(res, 307, `${b.origin}${LIST}`);
      return notFound(res);
    });
    const ctx = await playwrightRequest.newContext();
    try {
      const inbox = await openTestInbox({
        browser: fakeBrowser(ctx), deskOrigin: a.origin, user: "example-inbox", password: "example-pass",
        log: logSink(),
      });
      await assert.rejects(
        inbox.newestCode(),
        (err) => {
          assert.equal(err.message, "test inbox refused: HTTP 307");
          assert.doesNotMatch(err.message, NO_ADDRESS);
          return true;
        },
      );
      assert.deepEqual(b.hits, []);
      await inbox.close();
    } finally {
      await ctx.dispose();
      await stop(a.server);
      await stop(b.server);
    }
  });

  test("test inbox reads the newest code on a 200 answer", async () => {
    const a = await listen((req, res) => {
      if (req.method === "POST" && req.url === LOGIN) return ok200(res, '{"message":"Logged In"}');
      if (req.method === "POST" && req.url === LIST) {
        return ok200(res, '{"message":{"data":{"messages":[{"code":"481516"}]}}}');
      }
      return notFound(res);
    });
    const ctx = await playwrightRequest.newContext();
    try {
      const inbox = await openTestInbox({
        browser: fakeBrowser(ctx), deskOrigin: a.origin, user: "example-inbox", password: "example-pass",
        log: logSink(),
      });
      assert.equal(await inbox.newestCode(), "481516");
      await inbox.close();
    } finally {
      await ctx.dispose();
      await stop(a.server);
    }
  });

  test("the Frappe client reports a login redirect as its status and does not follow it", async () => {
    const b = await recorder();
    const a = await listen((req, res) => {
      if (req.method === "POST" && req.url === LOGIN) return redirect(res, 307, `${b.origin}${LOGIN}`);
      return notFound(res);
    });
    const ctx = await playwrightRequest.newContext();
    try {
      const res = await makeFrappeClient(ctx, a.origin).login("example-user", "example-pass");
      assert.equal(res.status, 307);
      assert.deepEqual(b.hits, []);
    } finally {
      await ctx.dispose();
      await stop(a.server);
      await stop(b.server);
    }
  });

  for (const status of [301, 302, 303, 307, 308]) {
    test(`the call-token relay refuses a ${status}: nothing is followed, captured or handed to the page`, async () => {
      let handler = null;
      const fetches = [];
      const outcomes = [];
      const captured = [];
      const relay = installTokenRoute(
        { route: (_match, fn) => { handler = fn; } },
        { expectedHost: "livekit.example.test", log: logSink(), onCapture: (key) => captured.push(key) },
      );
      relay.arm("example.admission.value");
      await handler(
        {
          fetch: async (options) => { fetches.push(options); return { status: () => status, text: async () => "" }; },
          abort: async (code) => { outcomes.push(["abort", code]); },
          fulfill: async () => { outcomes.push(["fulfill"]); },
          continue: async () => { outcomes.push(["continue"]); },
        },
        { method: () => "POST", postData: () => '{"v":1}' },
      );
      assert.equal(fetches.length, 1);
      assert.equal(fetches[0].maxRedirects, 0);
      assert.deepEqual(outcomes, [["abort", "blockedbyclient"]]);
      assert.deepEqual(captured, []);
      assert.deepEqual(await relay.result(1000), { ok: false, error: "call-token refused: redirect" });
    });
  }
});

// The live WAV gate (scenario.mjs assertLiveWavs) runs before any live call. Each refusal is asserted on the
// function itself; the fixture is a real ui: wren scenario (AH-01) with a temp WAV folder and its manifest.json.
describe("live WAV gate (assertLiveWavs)", () => {
  const AH01_WAVS = [
    "ah_anchor_opening.wav", "ah01_amenities.wav", "ah01_rates.wav",
    "ah01_availability_pause.wav", "ah01_decline.wav", "ah_common_goodbye.wav",
  ];
  const AH08_WAVS = ["ah_anchor_opening.wav", "ah08_report.wav", "ah_anchor_ah08_interrupt.wav"];
  const sha = (bytes) => createHash("sha256").update(bytes).digest("hex");
  // Writes one WAV per clip of the scenario and a manifest for them; `placeholder` names the one clip flagged as a placeholder.
  function liveFixture({ placeholder = null, scenario = "ah01.yaml", clips = AH01_WAVS } = {}) {
    const dir = tmp();
    const wavs = clips.map((file) => {
      const bytes = Buffer.from(`RIFF-live-${file}`);
      writeFileSync(join(dir, file), bytes);
      return { file, sha256: sha(bytes), placeholder: file === placeholder };
    });
    writeFileSync(join(dir, "manifest.json"), JSON.stringify({ synthetic: true, wavs }));
    return { dir, wavs, doc: loadScenario(join(SCENARIOS_DIR, scenario), dir) };
  }
  // A dated step-9 clip bound to a run-params file. `boundText` is the text the manifest hashes; `paramsText` is
  // what the file holds on disk. The doc is hand-built: assertLiveWavs reads only doc.steps.
  function datedFixture({ paramsText, boundText = paramsText, bound = true, dateSource = "run-params:params.json" }) {
    const dir = tmp();
    const clip = Buffer.from("RIFF-dated-step09");
    writeFileSync(join(dir, "step09_booking_request.wav"), clip);
    writeFileSync(join(dir, "params.json"), paramsText);
    const entry = { file: "step09_booking_request.wav", sha256: sha(clip), placeholder: false };
    if (dateSource !== null) entry.date_source = dateSource;
    if (bound) entry.run_params_sha256 = sha(Buffer.from(boundText));
    writeFileSync(join(dir, "manifest.json"), JSON.stringify({ synthetic: true, wavs: [entry] }));
    return { dir, doc: { steps: [{ do: "speak", wav: "step09_booking_request.wav" }] } };
  }
  const NOW = new Date("2026-12-10T15:00:00Z");

  test("accepts a scenario whose WAVs are non-placeholder and match their pinned sha256", () => {
    const { dir, doc } = liveFixture();
    assert.doesNotThrow(() => assertLiveWavs(doc, dir));
  });

  test("refuses a speak step whose WAV is flagged as a placeholder", () => {
    const { dir, doc } = liveFixture({ placeholder: "ah01_rates.wav" });
    assert.throws(() => assertLiveWavs(doc, dir), /ah01_rates\.wav is a placeholder/);
  });

  test("refuses a speak step whose WAV no longer matches its pinned sha256", () => {
    const { dir, doc } = liveFixture();
    writeFileSync(join(dir, "ah01_decline.wav"), Buffer.from("RIFF-edited-after-manifest"));
    assert.throws(() => assertLiveWavs(doc, dir), /ah01_decline\.wav does not match its pinned sha256/);
  });

  test("refuses a speak step whose WAV has no entry in the manifest", () => {
    const { dir, wavs, doc } = liveFixture();
    const kept = wavs.filter((w) => w.file !== "ah01_rates.wav");
    writeFileSync(join(dir, "manifest.json"), JSON.stringify({ synthetic: true, wavs: kept }));
    assert.throws(() => assertLiveWavs(doc, dir), /ah01_rates\.wav is not in the manifest/);
  });

  test("refuses a speak_over step whose WAV is flagged as a placeholder (ah08)", () => {
    const { dir, doc } = liveFixture({
      scenario: "ah08.yaml", clips: AH08_WAVS, placeholder: "ah_anchor_ah08_interrupt.wav",
    });
    assert.throws(() => assertLiveWavs(doc, dir), /ah_anchor_ah08_interrupt\.wav is a placeholder/);
  });

  test("refuses a WAV whose manifest entry has no pinned sha256", () => {
    const { dir, doc } = liveFixture();
    const manifest = JSON.parse(readFileSync(join(dir, "manifest.json"), "utf8"));
    delete manifest.wavs.find((w) => w.file === "ah01_rates.wav").sha256;
    writeFileSync(join(dir, "manifest.json"), JSON.stringify(manifest));
    assert.throws(() => assertLiveWavs(doc, dir), /ah01_rates\.wav has no pinned sha256/);
  });

  test("refuses a dated WAV with no date_source naming a run-params file", () => {
    const { dir, doc } = datedFixture({ paramsText: '{"weekday_date":"2026-12-15"}', dateSource: null, bound: false });
    assert.throws(() => assertLiveWavs(doc, dir, NOW), /names no run-params file/);
  });

  test("refuses a dated WAV whose run-params file is not bound by run_params_sha256", () => {
    const { dir, doc } = datedFixture({ paramsText: '{"weekday_date":"2026-12-15"}', bound: false });
    assert.throws(() => assertLiveWavs(doc, dir, NOW), /not bound to its run params/);
  });

  test("refuses a dated WAV whose run-params file was edited after it was hashed", () => {
    const { dir, doc } = datedFixture({
      paramsText: '{"weekday_date":"2026-12-16"}', boundText: '{"weekday_date":"2026-12-15"}',
    });
    assert.throws(() => assertLiveWavs(doc, dir, NOW), /generated from different run params/);
  });

  test("refuses a dated WAV whose bound run-params file is not valid JSON", () => {
    const { dir, doc } = datedFixture({ paramsText: "not json" });
    assert.throws(() => assertLiveWavs(doc, dir, NOW), /run params are not valid JSON/);
  });

  test("accepts a dated WAV bound to run params with a weekday inside the booking window", () => {
    const { dir, doc } = datedFixture({ paramsText: '{"weekday_date":"2026-12-15"}' });
    assert.doesNotThrow(() => assertLiveWavs(doc, dir, NOW));
  });

  test("refuses a dated WAV whose weekday_date is outside the 14-day booking window", () => {
    const { dir, doc } = datedFixture({ paramsText: '{"weekday_date":"2026-12-30"}' });
    assert.throws(() => assertLiveWavs(doc, dir, NOW), /outside the 14-day booking window/);
  });
});

// P-400: every scenario that reads the simulated test inbox sends that login to ACC_DESK_URL, with or without staff steps.
describe("the test inbox login goes to an allowed https origin only (P-400)", () => {
  const INBOX_IDS = ["ah02", "ah03", "ah04", "ah07"];
  const DESK_ORIGIN = "https://desk.example.test";
  const ALLOWED = `https://wren.example.test,${DESK_ORIGIN},http://127.0.0.1:8099`;
  const BAD_ADDRESSES = [
    ["missing", undefined],
    ["empty", ""],
    ["http", "http://desk.example.test"],
    ["http on a listed loopback origin", "http://127.0.0.1:8099"],
    ["foreign", "https://desk-foreign.example.test"],
    ["allowed host on another port", `${DESK_ORIGIN}:8443`],
    ["not a URL", "desk.example.test"],
  ];
  const doc = (id) => YAML.parse(readFileSync(join(SCENARIOS_DIR, `${id}.yaml`), "utf8"));
  const wrenEnv = (desk) => ({
    ACC_WREN_URL: "https://wren.example.test/",
    ACC_ALLOWED_ORIGINS: ALLOWED,
    ACC_AH_RUN: "acc-ah-protocol-r1-20261222",
    ACC_AH_ROUND: "1",
    ACC_ADMISSION_KEY_FILE: join(tmpdir(), "admission.key"),
    ACC_AH_WREN_CHAT: "allow",
    ...(desk === undefined ? {} : { ACC_DESK_URL: desk }),
  });
  const refusal = (id, desk) => liveWrenRefusal({ env: wrenEnv(desk), scenario: doc(id), extraOrigins: parseAllowedOrigins(ALLOWED) });

  // Starts the real run-call.mjs with every other live input valid and a login file that does NOT exist. Reading the login is
  // then visible as ENOENT, so a run that ends on another message never read it. No browser is started and nothing is sent.
  function startRun(id, desk) {
    const dir = tmp();
    const file = (name, text) => { writeFileSync(join(dir, name), text); return join(dir, name); };
    const scenario = doc(id);
    scenario.steps = scenario.steps.filter((s) => s.do !== "speak" && s.do !== "speak_over"); // the live WAVs are not in the repository
    const runRoot = join(dir, "runs");
    const loginFile = join(dir, "no-such-login.env");
    const env = {
      PATH: process.env.PATH ?? "",
      SYSTEMROOT: process.env.SYSTEMROOT ?? "",
      ...wrenEnv(desk),
      ACC_ADMISSION_KEY_FILE: file("admission.key", "k".repeat(48)),
      ACC_VOICE_CALL_COUNTER: file("ledger.json", "{}"),
      ACC_VOICE_BASELINE: file("baseline.json", JSON.stringify({
        counts: Object.fromEntries(REQUIRED_COUNTS.map((k) => [k, 0])),
        names: Object.fromEntries(LISTED_METRICS.map((k) => [k, []])),
      })),
      ACC_WORKER_LOG: file("worker.log", ""),
      ACC_SITE_CLOCK_URL: "https://site.example.test",
      ACC_VOICE_RUN_ID: "p400-test",
    };
    const args = [RUN_CALL, "--scenario", file("scenario.yaml", YAML.stringify(scenario)), "--keys-file", loginFile, "--run-root", runRoot];
    const res = spawnSync(process.execPath, args, { env, encoding: "utf8", timeout: 20000 });
    return { status: res.status, stderr: res.stderr, output: res.stdout + res.stderr, runRoot };
  }

  test("exactly AH-02, AH-03, AH-04 and AH-07 read the test inbox", () => {
    const ids = readdirSync(SCENARIOS_DIR).filter((f) => f.endsWith(".yaml")).map((f) => f.slice(0, -5)).sort();
    assert.deepEqual(ids.filter((id) => doc(id).steps.some((s) => s.do === "verify_code")), INBOX_IDS);
  });

  for (const id of INBOX_IDS) {
    for (const [name, desk] of BAD_ADDRESSES) {
      test(`${id}: ${name} Desk address is refused, by name and never by value`, () => {
        const message = refusal(id, desk);
        assert.match(message ?? "no refusal", /^ACC_DESK_URL must be an https origin listed in ACC_ALLOWED_ORIGINS/);
        assert.doesNotMatch(message, /example\.test|127\.0\.0\.1/);
      });
    }

    test(`${id}: the allowed Desk address passes`, () => {
      assert.equal(refusal(id, DESK_ORIGIN), null);
    });

    for (const [name, desk] of [["missing", undefined], ["http", "http://desk.example.test"], ["foreign", "https://desk-foreign.example.test"]]) {
      test(`${id}: a run with a ${name} Desk address ends before the login is read`, () => {
        const res = startRun(id, desk);
        assert.equal(res.status, 2, res.stderr);
        assert.match(res.stderr, /ACC_DESK_URL must be an https origin/);
        assert.doesNotMatch(res.output, /ENOENT/, "the login file was never opened");
        assert.doesNotMatch(res.output, /example\.test/, "the address is not echoed");
        assert.equal(existsSync(res.runRoot), false, "refused before the run folder, so before any browser");
      });
    }

    test(`${id}: a run with the allowed Desk address goes on to read the login`, () => {
      const res = startRun(id, DESK_ORIGIN);
      assert.equal(res.status, 2, res.stderr);
      assert.match(res.stderr, /ENOENT.*no-such-login\.env/);
    });
  }

  test("a scenario without the inbox and without staff steps needs no Desk address", () => {
    for (const [, desk] of BAD_ADDRESSES) assert.equal(refusal("ah01", desk), null);
    assert.match(startRun("ah01", undefined).stderr, /ENOENT.*no-such-login\.env/);
  });

  test("a staff scenario without the inbox keeps its own reason", () => {
    for (const id of ["ah05", "ah06", "ah08"]) {
      assert.match(refusal(id, undefined), /the scenario has staff steps/);
      assert.equal(refusal(id, DESK_ORIGIN), null);
    }
  });

  test("an offline run that is not fake never starts for an inbox scenario", () => {
    for (const id of INBOX_IDS) {
      assert.equal(modeRefusal({ scenario: doc(id), args: { offline: true, fakeRoom: false } }), OFFLINE_ONLY_REFUSAL);
    }
  });
});
