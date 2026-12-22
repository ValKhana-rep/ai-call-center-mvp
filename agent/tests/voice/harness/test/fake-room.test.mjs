// Offline fake-room suite (S2-8, section 9.1). Runs the harness in a real browser against the fake site: no network beyond
// 127.0.0.1, no key, no reservation. Chrome or Edge is required; the suite fails (never skips) when none is found.
import { describe, it, before } from "node:test";
import assert from "node:assert/strict";
import { execFile, spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, readdirSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import YAML from "yaml";
import { writePlaceholders } from "../../wavs/gen_wavs.mjs";
import { CALL_KEY_RE } from "../lib/call-token-route.mjs";
import { mintAdmission } from "../lib/admission.mjs";
import { startFakeSite } from "../lib/fake-site.mjs";

const execFileP = promisify(execFile);
const HERE = dirname(fileURLToPath(import.meta.url));
const HARNESS = resolve(HERE, "..");
const RUN_CALL = join(HARNESS, "run-call.mjs");
const ROUND_MANIFEST = join(HARNESS, "round-manifest.mjs");
const RUN = "acc-ah-protocol-r1-20261218";
const JWT_RE = /[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}/;
const FAKE_ORIGIN_RE = /https?:\/\/127\.0\.0\.1:\d+/;
const LIVE_NAMES = /^(ACC_VOICE_|LIVEKIT_|ACC_WREN_URL$|ACC_DESK_URL$|ACC_ADMISSION_KEY_FILE$|ACC_WORKER_|ACC_SITE_CLOCK_URL$|ACC_ALLOWED_ORIGINS$|ACC_D05_|ACC_TEST_INBOX_|ACC_AH_WREN_CHAT$|ACC_AH_ROUND$|ACC_CHROME_PATH$)/;

// Chrome or Edge, in the S2-8 order (section 9.1). Never a skip: a missing browser fails the suite.
export function resolveTestChrome(env = process.env, exists = existsSync) {
  if (env.ACC_CHROME_PATH) return env.ACC_CHROME_PATH;
  const linux = ["/usr/bin/google-chrome", "/usr/bin/google-chrome-stable", "/usr/bin/chromium", "/usr/bin/chromium-browser"];
  for (const p of linux) if (exists(p)) return p;
  if (process.platform === "win32") {
    const pf = env.PROGRAMFILES ?? "";
    const pfx86 = env["PROGRAMFILES(X86)"] ?? "";
    const candidates = [
      `${pf}\\Google\\Chrome\\Application\\chrome.exe`,
      `${pfx86}\\Google\\Chrome\\Application\\chrome.exe`,
      `${pfx86}\\Microsoft\\Edge\\Application\\msedge.exe`,
    ];
    for (const p of candidates) if (p && exists(p)) return p;
  }
  return null;
}

const CHROME = resolveTestChrome();
const WAV_DIR = mkdtempSync(join(tmpdir(), "acc-fake-wavs-"));
const SHARED_ROOT = mkdtempSync(join(tmpdir(), "acc-fake-runs-"));
const NEVER_ROOT = mkdtempSync(join(tmpdir(), "acc-fake-never-"));
const BAD_ROOT = mkdtempSync(join(tmpdir(), "acc-fake-bad-"));
const SCRATCH = mkdtempSync(join(tmpdir(), "acc-fake-misc-"));

function baseEnv() {
  const env = {};
  for (const [k, v] of Object.entries(process.env)) {
    if (!LIVE_NAMES.test(k)) env[k] = v;
  }
  env.ACC_CHROME_PATH = CHROME ?? "";
  env.ACC_AH_RUN = RUN;
  return env;
}

// Runs the harness as the operator would. Returns the exit code and the captured output (never printed by the tests).
async function runCall(args, env = baseEnv()) {
  try {
    const { stdout, stderr } = await execFileP(process.execPath, [RUN_CALL, ...args], {
      cwd: HARNESS, env, timeout: 280000, windowsHide: true, maxBuffer: 8 * 1024 * 1024,
    });
    return { code: 0, stdout, stderr };
  } catch (err) {
    return { code: typeof err.code === "number" ? err.code : 1, stdout: err.stdout ?? "", stderr: err.stderr ?? "" };
  }
}

function bundleOf(root, scenario) {
  const name = readdirSync(root).find((n) => n.startsWith(`${scenario}-offline-`));
  assert.ok(name, `no bundle for ${scenario} in the run root`);
  return join(root, name);
}

function readJson(path) {
  return JSON.parse(readFileSync(path, "utf8"));
}

function readEvents(bundle) {
  return readFileSync(join(bundle, "events.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l));
}

// Consecutive-distinct guest states, in order.
function guestStates(events) {
  const out = [];
  for (const e of events) {
    if (e.kind !== "call_state" || e.role !== "guest") continue;
    if (out[out.length - 1] !== e.state) out.push(e.state);
  }
  return out;
}

function isSubsequence(want, have) {
  let i = 0;
  for (const h of have) {
    if (i < want.length && h === want[i]) i++;
  }
  return i === want.length;
}

function allFiles(dir) {
  const out = [];
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) out.push(...allFiles(p));
    else out.push(p);
  }
  return out;
}

function assertBundleClean(bundle) {
  for (const f of allFiles(bundle)) {
    const text = readFileSync(f, "utf8");
    assert.ok(!text.includes("fake-not-a-token"), `${f} holds the fake token`);
    assert.ok(!JWT_RE.test(text), `${f} holds a JWT-shaped value`);
    assert.ok(!FAKE_ORIGIN_RE.test(text), `${f} holds the fake origin`);
  }
  assert.ok(!existsSync(join(bundle, "REFUSED_LEAK")), "bundle carries a leak refusal");
  assert.ok(existsSync(join(bundle, "SHA256SUMS.txt")), "bundle has no SHA256SUMS.txt");
}

before(() => {
  writePlaceholders(WAV_DIR);
});

// The fake room must run on a real browser. Without one the whole suite fails (section 9.1).
const FAKE_ROOM_CASES = [
  { id: "AH-01", guest: null, staff: false },
  { id: "AH-02", guest: null, staff: false },
  { id: "AH-03", guest: null, staff: false },
  { id: "AH-04", guest: null, staff: false },
  { id: "AH-05", guest: ["transferred", "returned_to_ai", "ai_active"], staff: true },
  { id: "AH-06", guest: ["initial_hold", "transferred", "staff_hold", "transferred", "ended"], staff: true },
  { id: "AH-07", guest: ["initial_hold", "ai_recovery", "ai_active"], staff: false },
  { id: "AH-08", guest: ["initial_hold", "transferred", "ended"], staff: true },
];

describe("fake room runs (T-F1..T-F8)", { concurrency: 4 }, () => {
  for (const c of FAKE_ROOM_CASES) {
    const n = c.id.slice(-2);
    it(`T-F${Number(n)} ${c.id} runs end to end offline`, { timeout: 300000 }, async () => {
      assert.ok(CHROME, "no Chrome/Chromium found; set ACC_CHROME_PATH");
      const result = await runCall(["--fake-room", "--scenario", `scenarios/ah${n}.yaml`, "--wav-dir", WAV_DIR, "--run-root", SHARED_ROOT]);
      assert.equal(result.code, 0, `exit ${result.code}`);
      const bundle = bundleOf(SHARED_ROOT, c.id);
      const verdict = readJson(join(bundle, "verdict.json"));
      assert.equal(verdict.status, "FAKE_ROOM_PASS");
      assert.equal(verdict.connected, true);
      assert.match(verdict.call_key, CALL_KEY_RE);
      assert.equal(verdict.ah_run, RUN);
      for (const name of ["fake_no_unexpected_actions", "fake_admission_verified"]) {
        const check = verdict.checks.find((k) => k.name === name);
        assert.ok(check && check.ok, `${name} is not ok`);
      }
      const events = readEvents(bundle);
      if (c.guest) assert.ok(isSubsequence(c.guest, guestStates(events)), `guest states ${guestStates(events).join(" > ")}`);
      if (c.staff) {
        const joins = events.filter((e) => e.kind === "staff_action" && e.op === "join");
        assert.equal(joins.length, 1, "exactly one staff join");
        assert.ok(joins[0].claim_ms <= 20000, "claim within 20 s");
        assert.ok(events.some((e) => e.kind === "staff_publishing"), "staff microphone publishing logged");
      }
      if (c.id === "AH-08") assert.ok(events.some((e) => e.kind === "barge_in"), "barge_in logged");
      assertBundleClean(bundle);
    });
  }
});

describe("fake room checks (T-F9..T-F13)", () => {
  it("T-F9 AH-01 records a mid-clause pause with a boolean observation", () => {
    const bundle = bundleOf(SHARED_ROOT, "AH-01");
    const pause = readEvents(bundle).find((e) => e.kind === "mid_clause_pause");
    assert.ok(pause, "a mid_clause_pause event exists");
    assert.equal(typeof pause.ai_spoke_during_pause, "boolean");
  });

  it("T-F10 --fake-never-connect refuses to pass and runs no step", { timeout: 300000 }, async () => {
    const result = await runCall(["--fake-room", "--fake-never-connect", "--scenario", "scenarios/ah01.yaml", "--wav-dir", WAV_DIR, "--run-root", NEVER_ROOT]);
    assert.notEqual(result.code, 0, "exit must be non-zero");
    const verdict = readJson(join(bundleOf(NEVER_ROOT, "AH-01"), "verdict.json"));
    assert.equal(verdict.status, "FAKE_ROOM_NEVER_CONNECTED");
    assert.equal(verdict.connected, false);
    assert.ok(verdict.failures.some((f) => f.reason === "never connected"), "failure reason is never connected");
    assert.ok(verdict.pending_hub_steps.some((s) => /never-connected/.test(s)), "pending steps name the never-connected check");
    assert.equal(verdict.steps.length, 0, "no scenario step runs");
  });

  it("T-F11 an out-of-order staff action fails the run", { timeout: 300000 }, async () => {
    const doc = YAML.parse(readFileSync(join(HARNESS, "scenarios", "ah06.yaml"), "utf8"));
    const hold = doc.steps.findIndex((s) => s.do === "staff_hold");
    const resume = doc.steps.findIndex((s) => s.do === "staff_resume");
    [doc.steps[hold], doc.steps[resume]] = [doc.steps[resume], doc.steps[hold]];
    const bad = join(SCRATCH, "ah06-bad.yaml");
    writeFileSync(bad, YAML.stringify(doc));
    const result = await runCall(["--fake-room", "--scenario", bad, "--wav-dir", WAV_DIR, "--run-root", BAD_ROOT]);
    assert.notEqual(result.code, 0);
    const verdict = readJson(join(bundleOf(BAD_ROOT, "AH-06"), "verdict.json"));
    assert.equal(verdict.status, "FAIL");
    const unexpected = verdict.checks.find((k) => k.name === "fake_no_unexpected_actions");
    const failed = verdict.steps.some((s) => s.status === "failed");
    assert.ok((unexpected && !unexpected.ok) || failed, "the wrong order is caught");
  });

  it("T-F12 the round manifest lists the eight distinct call keys of the run root", () => {
    const out = join(SCRATCH, "manifest.json");
    const r = execFileSyncSafe(process.execPath, [ROUND_MANIFEST, "--run", RUN, "--site", "fake.example.test", "--run-root", SHARED_ROOT, "--out", out]);
    assert.equal(r.code, 0, "manifest CLI exits 0");
    const m = readJson(out);
    assert.equal(m.run, RUN);
    assert.equal(m.site, "fake.example.test");
    assert.equal(m.call_keys.length, 8);
    assert.equal(new Set(m.call_keys).size, 8);
    for (const k of m.call_keys) assert.match(k, CALL_KEY_RE);
  });

  it("T-F13 the fake site refuses a request without an admission and a replayed one", async () => {
    const site = await startFakeSite({ scenarioId: "AH-01", wavDir: WAV_DIR });
    try {
      const post = (body) => fetch(`${site.origin}/azure-haven/api/call-token`, { method: "POST", body: JSON.stringify(body) });
      const bare = await post({ v: 1, page: "/stay" });
      assert.equal(bare.status, 403);
      assert.equal((await bare.json()).error, "admission_invalid");
      const adm = mintAdmission({ key: site.admissionKey, run: RUN, round: 1, scenario: "AH-01", kind: "protocol", maxCallS: 360 });
      const first = await post({ v: 1, page: "/stay", admission: adm });
      assert.equal(first.status, 201);
      const replay = await post({ v: 1, page: "/stay", admission: adm });
      assert.equal(replay.status, 403);
      assert.equal((await replay.json()).error, "admission_used");
    } finally {
      await site.close();
    }
  });
});

// Synchronous run of the round-manifest CLI (the T-F12 test is synchronous by design).
function execFileSyncSafe(cmd, args) {
  const r = spawnSync(cmd, args, { encoding: "utf8", windowsHide: true });
  return { code: r.status ?? 1, stdout: r.stdout, stderr: r.stderr };
}
