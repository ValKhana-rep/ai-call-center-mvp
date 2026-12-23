// Hermetic tests for deploy/hub-https: argument handling for secure-context.mjs (including the route gate, with an
// injected fake browser), the mount helpers copied from RUNBOOK.md (run against a fake tailscale), and the argument,
// env-file, port, Serve, listener, nginx, service and report behaviour of check.sh. No network, no browser, no real
// Tailscale. check.sh runs against a fake `tailscale` and a fake `ss` placed first on PATH; they return fixtures.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync, existsSync, readdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname, delimiter } from "node:path";
import { fileURLToPath } from "node:url";
import { spawn, spawnSync } from "node:child_process";
import { createServer } from "node:http";
import { parseArgs, UsageError, routeMatches, runCheck } from "../secure-context.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const CHECK_SH = join(HERE, "..", "check.sh");
const SECURE_CONTEXT = join(HERE, "..", "secure-context.mjs");
const RUNBOOK = join(HERE, "..", "RUNBOOK.md");
const BASH = process.env.BASH_BIN || "bash";

function toBashPath(p) {
  return p.replace(/\\/g, "/");
}

const shq = (p) => `'${toBashPath(p)}'`;

// Fake `tailscale` (serve/funnel status only; any other call fails, so nothing is mutated) and fake `ss`
// (prints the fixture listing, or fails). Both live in one directory placed first on PATH.
function makeShim({ serve = "{}", serveFail = false, funnel = "", funnelFail = false, ss = "", ssFail = false } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "hub-https-shim-"));
  const serveFile = join(dir, "serve.json");
  const funnelFile = join(dir, "funnel.txt");
  const ssFile = join(dir, "ss.txt");
  writeFileSync(serveFile, serve);
  writeFileSync(funnelFile, funnel);
  writeFileSync(ssFile, ss);
  const body = [
    "#!/usr/bin/env bash",
    'if [ "$1 $2" = "serve status" ]; then',
    serveFail ? "  exit 1" : `  cat ${shq(serveFile)}; exit 0`,
    "fi",
    'if [ "$1 $2" = "funnel status" ]; then',
    funnelFail ? "  exit 1" : `  cat ${shq(funnelFile)}; exit 0`,
    "fi",
    "exit 1",
    "",
  ].join("\n");
  writeFileSync(join(dir, "tailscale"), body, { mode: 0o755 });
  const ssBody = ssFail ? "#!/usr/bin/env bash\nexit 1\n" : `#!/usr/bin/env bash\ncat ${shq(ssFile)}\n`;
  writeFileSync(join(dir, "ss"), ssBody, { mode: 0o755 });
  return dir;
}

function shimEnv(shimDir, extra = {}) {
  const env = { ...process.env, ...extra };
  const key = Object.keys(env).find((k) => k.toUpperCase() === "PATH") || "PATH";
  env[key] = shimDir + delimiter + (env[key] || "");
  return env;
}

function runBash(args, { shimDir = makeShim() } = {}) {
  return spawnSync(BASH, args, { encoding: "utf8", env: shimEnv(shimDir), timeout: 60000 });
}

// Async spawn: the http server used by one test lives in this process and must keep serving while bash runs.
function runCheckAsync(args, shimDir = makeShim()) {
  return new Promise((resolve, reject) => {
    const child = spawn(BASH, [toBashPath(CHECK_SH), ...args], { env: shimEnv(shimDir) });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (d) => (stdout += d));
    child.stderr.on("data", (d) => (stderr += d));
    const timer = setTimeout(() => child.kill(), 60000);
    child.on("error", reject);
    child.on("close", (status) => {
      clearTimeout(timer);
      resolve({ status, stdout, stderr });
    });
  });
}

function envDir() {
  return mkdtempSync(join(tmpdir(), "hub-https-test-"));
}

function writeEnv(dir, entries, name = "hub-https.env") {
  const file = join(dir, name);
  writeFileSync(file, entries.map(([k, v]) => `${k}=${v}`).join("\n") + "\n");
  return toBashPath(file);
}

function parseReport(r) {
  assert.ok(r.stdout.trim().length > 0, `no report on stdout; stderr length ${r.stderr.length}`);
  return JSON.parse(r.stdout); // throws (fails the test) on invalid JSON
}

function checkBefore(env, shimDir) {
  return parseReport(runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", env], { shimDir }));
}

function checkAfter(env, shimDir) {
  return parseReport(runBash([toBashPath(CHECK_SH), "--phase", "after", "--env", env], { shimDir }));
}

// Serve status JSON as tailscale reports it. Web keys are "host:port" with Handlers path -> { Proxy }. TCP keys are
// ports: { HTTPS: true } for a Serve HTTPS listener, or { TCPForward } for a TCP forward. Foreground sessions sit
// under Foreground, each with its own Web and TCP.
function serveJson({ hub = "localhost", acc = "59871", mounts = null, accTcp, t3 = null, t3Tcp = true, fg = null } = {}) {
  const doc = { TCP: {}, Web: {}, AllowFunnel: {} };
  if (mounts) {
    doc.Web[`${hub}:${acc}`] = { Handlers: Object.fromEntries(mounts.map(([p, t]) => [p, { Proxy: t }])) };
    doc.TCP[acc] = accTcp === undefined ? { HTTPS: true } : accTcp;
  }
  if (accTcp !== undefined && !mounts) doc.TCP[acc] = accTcp;
  if (t3) {
    doc.Web[`${t3.host}:443`] = { Handlers: { "/": { Proxy: t3.target } } };
    if (t3Tcp) doc.TCP["443"] = { HTTPS: true };
  }
  if (fg) doc.Foreground = { sess: fg };
  return JSON.stringify(doc);
}

const T3 = { host: "old.example.test", target: "http://127.0.0.1:3000" };

const ACC_MOUNTS = [
  ["/", "http://127.0.0.1:8101"],
  ["/azure", "http://127.0.0.1:8102"],
  ["/handoff", "http://127.0.0.1:8103/handoff"],
  ["/token", "http://127.0.0.1:8105/azure-haven/api/call-token"],
];

const ACC_ENTRIES = [
  ["HUB_TAILNET_NAME", "localhost"],
  ["ACC_HTTPS_PORT", "59871"],
  ["ACC_HTTPS_ORIGIN", "https://localhost:59871"],
  ["PREVIEW_DESK_TARGET", "http://127.0.0.1:8101"],
  ["AZURE_HAVEN_PATH", "/azure"],
  ["AZURE_HAVEN_TARGET", "http://127.0.0.1:8102"],
  ["WORKER_HANDOFF_PATH", "/handoff"],
  ["WORKER_HANDOFF_TARGET", "http://127.0.0.1:8103/handoff"],
  ["WORKER_TOKEN_PATH", "/token"],
  ["WORKER_TOKEN_TARGET", "http://127.0.0.1:8105/azure-haven/api/call-token"],
];

// Same mount plan without the origin: the Serve tests then skip the network checks, so they run fast.
const SERVE_ENTRIES = ACC_ENTRIES.filter(([k]) => k !== "ACC_HTTPS_ORIGIN");

const WORKER_ENTRIES = [
  ["WORKER_HANDOFF_TARGET", "http://127.0.0.1:8095/handoff"],
  ["WORKER_TOKEN_TARGET", "http://127.0.0.1:8097/azure-haven/api/call-token"],
];

const LOOPBACK_LISTING = "LISTEN 0 128 127.0.0.1:8095 0.0.0.0:*\nLISTEN 0 128 127.0.0.1:8097 0.0.0.0:*\n";

// ---- secure-context.mjs argument handling ------------------------------------------------------

test("parseArgs keeps the full URL path and normalises the origin", () => {
  const r = parseArgs(["https://example.test:8443/some/path"]);
  assert.equal(r.url, "https://example.test:8443/some/path");
  assert.equal(r.origin, "https://example.test:8443");
  assert.equal(r.allowHttp, false);
});

test("parseArgs drops the fragment and keeps the path", () => {
  const r = parseArgs(["https://example.test/azure/#section"]);
  assert.equal(r.url, "https://example.test/azure/");
});

test("parseArgs rejects plain http unless --allow-http is given", () => {
  assert.throws(() => parseArgs(["http://example.test"]), UsageError);
  const r = parseArgs(["http://example.test", "--allow-http"]);
  assert.equal(r.origin, "http://example.test");
  assert.equal(r.allowHttp, true);
});

test("parseArgs rejects zero or several positional URLs", () => {
  assert.throws(() => parseArgs([]), UsageError);
  assert.throws(() => parseArgs(["https://a.test", "https://b.test"]), UsageError);
});

test("parseArgs rejects unknown options and non-URL input", () => {
  assert.throws(() => parseArgs(["https://a.test", "--headed"]), UsageError);
  assert.throws(() => parseArgs(["not a url"]), UsageError);
  assert.throws(() => parseArgs(["ftp://a.test"]), UsageError);
});

test("parseArgs rejects URLs that carry credentials", () => {
  assert.throws(() => parseArgs(["https://user:pass@a.test"]), UsageError);
});

test("secure-context.mjs exits 2 on a usage error and prints no argument value", () => {
  const secret = "https://marker-value.invalid";
  const r = spawnSync(process.execPath, [SECURE_CONTEXT, secret, "--bogus"], { encoding: "utf8", timeout: 30000 });
  assert.equal(r.status, 2);
  assert.equal(r.stdout, "");
  assert.ok(!r.stderr.includes("marker-value"), "usage message must not echo the URL");
});

// ---- finding 5: the route gate runs before the secure-context and microphone checks ------------------

test("routeMatches passes only a 2xx response whose final URL is exactly the expected URL", () => {
  const u = "https://h.test:59871/azure";
  assert.equal(routeMatches({ expectedUrl: u, status: 200, finalUrl: u }), true);
  assert.equal(routeMatches({ expectedUrl: u, status: 204, finalUrl: u }), true);
  assert.equal(routeMatches({ expectedUrl: u, status: 404, finalUrl: u }), false, "a 404 page is never the route");
  assert.equal(routeMatches({ expectedUrl: u, status: 302, finalUrl: u }), false, "a redirect is never the route");
  assert.equal(routeMatches({ expectedUrl: u, status: 401, finalUrl: u }), false);
  assert.equal(routeMatches({ expectedUrl: u, status: 200, finalUrl: "https://h.test:59871/login" }), false);
  assert.equal(routeMatches({ expectedUrl: u, status: 200, finalUrl: u + "/" }), false, "a trailing slash is a different route");
  assert.equal(routeMatches({ expectedUrl: u, status: 0, finalUrl: u }), false, "no response is not a route");
});

// Fake browser: records whether the page was evaluated (the secure-context and microphone checks).
function fakeChromium({ status, finalUrl, evalResult = { isSecureContext: true, getUserMedia: true, errorName: "" } }) {
  const log = { evaluated: 0, closed: 0 };
  const page = {
    goto: async () => ({ status: () => status }),
    url: () => finalUrl,
    evaluate: async () => {
      log.evaluated += 1;
      return evalResult;
    },
  };
  const context = { grantPermissions: async () => {}, newPage: async () => page };
  const browser = { newContext: async () => context, close: async () => { log.closed += 1; } };
  return { chromium: { launch: async () => browser }, log };
}

test("runCheck refuses a 404 before the secure-context and microphone checks run", async () => {
  const url = "https://h.test:59871/";
  const { chromium, log } = fakeChromium({ status: 404, finalUrl: url });
  const r = await runCheck(url, { chromium });
  assert.equal(r.routeOk, false);
  assert.equal(r.isSecureContext, false);
  assert.equal(log.evaluated, 0, "the browser checks must not run on a failed route");
  assert.equal(log.closed, 1, "the browser is still closed");
});

test("runCheck refuses a login redirect (final URL differs) before the browser checks run", async () => {
  const url = "https://h.test:59871/azure";
  const { chromium, log } = fakeChromium({ status: 200, finalUrl: "https://h.test:59871/login?redirect=/azure" });
  const r = await runCheck(url, { chromium });
  assert.equal(r.routeOk, false);
  assert.equal(log.evaluated, 0);
});

test("runCheck runs the browser checks only on the exact 2xx route", async () => {
  const url = "https://h.test:59871/azure";
  const { chromium, log } = fakeChromium({ status: 200, finalUrl: url });
  const r = await runCheck(url, { chromium });
  assert.equal(log.evaluated, 1);
  assert.equal(r.routeOk, true);
  assert.equal(r.isSecureContext, true);
  assert.equal(r.getUserMedia, true);
});

// ---- check.sh: syntax, argument and env-file handling -----------------------------------------

test("check.sh passes a bash syntax check", () => {
  const r = runBash(["-n", toBashPath(CHECK_SH)]);
  assert.equal(r.status, 0, r.stderr);
});

test("check.sh refuses a missing or invalid --phase", () => {
  const r = runBash([toBashPath(CHECK_SH), "--env", "/dev/null"]);
  assert.equal(r.status, 2);
  assert.match(r.stderr, /--phase must be before or after/);
});

test("check.sh rejects an unknown env key without echoing its value", () => {
  const dir = envDir();
  const envFile = join(dir, "hub-https.env");
  writeFileSync(envFile, "NOT_A_KEY=marker-secret-value-123\n");
  const r = runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", toBashPath(envFile)]);
  assert.equal(r.status, 2);
  assert.ok(!r.stderr.includes("marker-secret-value-123"));
  assert.ok(!r.stdout.includes("marker-secret-value-123"));
});

test("check.sh rejects a malformed env line without echoing it", () => {
  const dir = envDir();
  const envFile = join(dir, "hub-https.env");
  writeFileSync(envFile, "this line has no equals marker-line-value\n");
  const r = runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", toBashPath(envFile)]);
  assert.equal(r.status, 2);
  assert.match(r.stderr, /line 1 is not KEY=VALUE/);
  assert.ok(!r.stderr.includes("marker-line-value"));
});

test("hub-https.env.example keys match the check.sh allowlist exactly and hold placeholders only", () => {
  // The two worker mount paths are fixed values: they follow from the worker's own routes, not from the host.
  const example = readFileSync(join(HERE, "..", "hub-https.env.example"), "utf8");
  const exampleEntries = example
    .split("\n")
    .map((l) => l.match(/^([A-Z][A-Z0-9_]*)=(.*)$/))
    .filter(Boolean);
  const script = readFileSync(CHECK_SH, "utf8");
  const block = script.match(/ALLOWED_KEYS=\(([\s\S]*?)\n\)/);
  assert.ok(block, "ALLOWED_KEYS block not found");
  const allowed = block[1].split(/\s+/).filter(Boolean).sort();
  const keys = exampleEntries.map((m) => m[1]).sort();
  assert.deepEqual(keys, allowed);
  for (const [, key, value] of exampleEntries) {
    const fixed = (key === "WORKER_HANDOFF_PATH" && value === "/acc-worker/handoff") ||
      (key === "WORKER_TOKEN_PATH" && value === "/azure-haven/api/call-token");
    const ok = /CHANGE_ME/.test(value) || value === "" || /^(not-run|14)$/.test(value) || fixed;
    assert.ok(ok, `${key} must be a placeholder or a documented default`);
  }
});

test("check.sh --print-key prints one allowed value and refuses unknown keys without echoing", () => {
  const dir = envDir();
  const env = writeEnv(dir, [["ACC_HTTPS_PORT", "59871"]]);
  const ok = runBash([toBashPath(CHECK_SH), "--env", env, "--print-key", "ACC_HTTPS_PORT"]);
  assert.equal(ok.status, 0, ok.stderr);
  assert.equal(ok.stdout, "59871\n");
  const bad = runBash([toBashPath(CHECK_SH), "--env", env, "--print-key", "NOT_A_KEY"]);
  assert.equal(bad.status, 2);
  assert.equal(bad.stdout, "");
});

test("check.sh is read-only: no tailscale serve or funnel change, and the env file is never sourced", () => {
  const script = readFileSync(CHECK_SH, "utf8");
  const mutations = [...script.matchAll(/tailscale\s+(serve|funnel)\s+(\S+)/g)].filter((m) => m[2] !== "status");
  assert.deepEqual(mutations.map((m) => m[0]), []);
  assert.doesNotMatch(script, /^\s*(source|\.)\s/m);
  assert.doesNotMatch(script, /\breset\b/);
});

test("every curl call uses -q (no config file) and passes the URL after --", () => {
  const lines = readFileSync(CHECK_SH, "utf8").split("\n").filter((l) => /\bcurl\s/.test(l) && !/^\s*#/.test(l));
  assert.ok(lines.length >= 2);
  for (const l of lines) {
    assert.match(l, /\bcurl -q\b/, `curl without -q: ${l.trim()}`);
    assert.match(l, /--\s/, `curl without -- before the URL: ${l.trim()}`);
  }
});

// ---- finding 1: --print-key validates the ACC port, mount paths and loopback targets ------------------

test("finding 1: --print-key refuses ACC_HTTPS_PORT 443, non-numeric, out-of-range and empty values", () => {
  const dir = envDir();
  for (const [value, label] of [["443", "443"], ["0443", "443 with a leading zero"], ["abc", "non-numeric"], ["70000", "out of range"], ["", "empty"]]) {
    const env = writeEnv(dir, [["ACC_HTTPS_PORT", value]], `port-${label.replace(/\W/g, "")}.env`);
    const r = runBash([toBashPath(CHECK_SH), "--env", env, "--print-key", "ACC_HTTPS_PORT"]);
    assert.equal(r.status, 2, `${label} must exit 2`);
    assert.equal(r.stdout, "", `${label} must print nothing`);
    if (value !== "") assert.ok(!r.stderr.includes(value), "the refused value is not echoed");
  }
});

test("finding 1: --print-key refuses an invalid mount path, the root for a non-desk key, and a public target", () => {
  const dir = envDir();
  for (const [key, value] of [
    ["AZURE_HAVEN_PATH", "/a/../b"],
    ["AZURE_HAVEN_PATH", "/"],
    ["WORKER_HANDOFF_PATH", "/x/"],
    ["WORKER_TOKEN_PATH", "/a//b"],
    ["WORKER_HANDOFF_TARGET", "http://public.example.test:8103"],
    ["WORKER_HANDOFF_TARGET", "http://127.0.0.1:99999"],
    ["PREVIEW_DESK_TARGET", "https://127.0.0.1:8101"],
  ]) {
    const env = writeEnv(dir, [[key, value]], `${key}-${value.replace(/\W/g, "")}.env`);
    const r = runBash([toBashPath(CHECK_SH), "--env", env, "--print-key", key]);
    assert.equal(r.status, 2, `${key}=${value} must be refused`);
    assert.equal(r.stdout, "", `${key} must print nothing when refused`);
  }
  const good = writeEnv(dir, [["AZURE_HAVEN_PATH", "/azure"], ["AZURE_HAVEN_TARGET", "http://127.0.0.1:8103/"]], "good.env");
  const ok1 = runBash([toBashPath(CHECK_SH), "--env", good, "--print-key", "AZURE_HAVEN_PATH"]);
  assert.equal(ok1.stdout, "/azure\n");
  const ok2 = runBash([toBashPath(CHECK_SH), "--env", good, "--print-key", "AZURE_HAVEN_TARGET"]);
  assert.equal(ok2.stdout, "http://127.0.0.1:8103/\n");
});

test("finding 1: the runbook preflight gates every Serve command, and the journal is only ever appended to", () => {
  const runbook = readFileSync(RUNBOOK, "utf8");
  const gate = runbook.indexOf("PREFLIGHT_OK=1");
  assert.ok(gate > 0, "preflight must set PREFLIGHT_OK=1");
  const firstCall = runbook.match(/^\s*acc_add_mount .*$/m);
  assert.ok(firstCall, "the runbook must call acc_add_mount");
  assert.ok(gate < firstCall.index, "the preflight must come before the first acc_add_mount call");
  assert.doesNotMatch(runbook, /(^|[^>])>\s*"?\$(\{?SNAP_DIR\}?\/acc-mounts|ACC_JOURNAL)/m, "the journal is never truncated");
  assert.doesNotMatch(runbook, /^\s*tailscale serve reset\b/m, "reset is named only in prose, never as a command");
  assert.doesNotMatch(runbook, /--https="?\$ACC_HTTPS_PORT"? off\n/, "no port-wide off");
  assert.doesNotMatch(runbook, /T3_HTTPS_PORT|WORKER_LOOPBACK_PORTS/, "port 443 and the worker list are not settings");
});

// The runbook's helper block, run for real against a fake tailscale.
function runbookHelperBlock() {
  const md = readFileSync(RUNBOOK, "utf8");
  const blocks = [...md.matchAll(/```bash\n([\s\S]*?)```/g)].map((m) => m[1]);
  const block = blocks.find((b) => b.includes("acc_add_mount()"));
  assert.ok(block, "helper block not found in the runbook");
  return block;
}

// Runs `script` after the helper block, with a fake tailscale that logs its arguments.
//   status: what `tailscale serve status --json` prints. tsFail: a path whose `off` fails.
// badJournal: the journal sits in a directory that does not exist, so every append fails.
function helperRun(script, { port = "59871", preflight = "1", journal = "", status = "{}", tsFail = "", noJournal = false, badJournal = false } = {}) {
  const dir = envDir();
  const helpers = join(dir, "helpers.sh");
  writeFileSync(helpers, runbookHelperBlock());
  const journalFile = badJournal ? join(dir, "no-such-dir", "journal.txt") : join(dir, "journal.txt");
  if (!noJournal && !badJournal) writeFileSync(journalFile, journal);
  const statusFile = join(dir, "status.json");
  writeFileSync(statusFile, status);
  const logFile = join(dir, "ts.log");
  const shimDir = mkdtempSync(join(tmpdir(), "hub-https-ts-"));
  writeFileSync(join(shimDir, "tailscale"), [
    "#!/usr/bin/env bash",
    `echo "$*" >> ${shq(logFile)}`,
    `if [ "$1 $2" = "serve status" ]; then cat ${shq(statusFile)}; exit $?; fi`,
    'if [ -n "$TS_FAIL" ] && [[ "$*" == *" $TS_FAIL off"* ]]; then exit 1; fi',
    "exit 0",
    "",
  ].join("\n"), { mode: 0o755 });
  const pre = `export PREFLIGHT_OK=${preflight} ACC_HTTPS_PORT=${port} ACC_JOURNAL=${shq(journalFile)}; . ${shq(helpers)}; `;
  const r = spawnSync(BASH, ["-c", pre + script], {
    encoding: "utf8",
    timeout: 60000,
    env: shimEnv(shimDir, { TS_FAIL: tsFail }),
  });
  return {
    r,
    log: () => (existsSync(logFile) ? readFileSync(logFile, "utf8") : ""),
    journal: () => (existsSync(journalFile) ? readFileSync(journalFile, "utf8") : null),
  };
}

test("finding 1: the add helper refuses port 443 and a non-numeric port before any tailscale call", () => {
  for (const port of ["443", "0443", "abc"]) {
    const h = helperRun("acc_add_mount / http://127.0.0.1:8101", { port });
    assert.notEqual(h.r.status, 0, `port ${port} must be refused`);
    assert.equal(h.log(), "", `port ${port} must never reach tailscale`);
    assert.match(h.r.stderr, /refused/);
  }
});

test("finding 1: the add helper refuses an invalid path or a non-loopback target before any tailscale call", () => {
  for (const [path, target] of [
    ["/a/../b", "http://127.0.0.1:8101"],
    ["/x/", "http://127.0.0.1:8101"],
    ["/ok", "http://public.example.test:8101"],
    ["", "http://127.0.0.1:8101"],
    ["/ok", ""],
  ]) {
    const h = helperRun(`acc_add_mount "${path}" "${target}"`);
    assert.notEqual(h.r.status, 0, `${path} ${target} must be refused`);
    assert.equal(h.log(), "", `${path} ${target} must never reach tailscale`);
  }
});

test("finding 1: the helpers refuse everything when the preflight did not pass", () => {
  const add = helperRun("acc_add_mount /ok http://127.0.0.1:8101", { preflight: "0" });
  assert.notEqual(add.r.status, 0);
  assert.equal(add.log(), "");
  const rm = helperRun("acc_remove_mounts", { preflight: "0", journal: "/ok\n" });
  assert.notEqual(rm.r.status, 0);
  assert.equal(rm.log(), "");
});

test("finding 1: a successful add is journaled by appending; the earlier journal is kept", () => {
  const h = helperRun("acc_add_mount /new http://127.0.0.1:8102", { journal: "/old\n" });
  assert.equal(h.r.status, 0, h.r.stderr);
  assert.equal(h.journal(), "/old\n/new\n", "the journal is appended to, never truncated");
  assert.match(h.log(), /^serve --bg --https=59871 --set-path \/new http:\/\/127\.0\.0\.1:8102$/m);
});

test("finding 1: rollback skips blank and whitespace-only lines, offs only paths Serve still has, and never resets", () => {
  const status = JSON.stringify({ Web: { "localhost:59871": { Handlers: { "/": { Proxy: "http://127.0.0.1:8101" }, "/token": { Proxy: "http://127.0.0.1:8105" } } } } });
  const journal = "/\n\n   \n/token\n/gone\n";
  const h = helperRun("acc_remove_mounts", { journal, status });
  assert.equal(h.r.status, 0, h.r.stderr);
  const lines = h.log().split("\n").filter(Boolean);
  assert.ok(lines.filter((l) => l.startsWith("serve status")).every((l) => l === "serve status --json"), "only status reads are logged as status");
  assert.deepEqual(
    lines.filter((l) => !l.startsWith("serve status")).sort(),
    ["serve --https=59871 --set-path / off", "serve --https=59871 --set-path /token off"].sort(),
    "blank lines are skipped, /gone is absent so it is skipped, and each present path gets its own off",
  );
  assert.doesNotMatch(h.log(), /reset/);
  assert.equal(h.journal(), journal, "rollback leaves the journal as it was");
});

test("finding 1: rollback keeps going after one off fails, and then reports the failure", () => {
  const status = JSON.stringify({ Web: { "localhost:59871": { Handlers: { "/": { Proxy: "http://127.0.0.1:8101" }, "/token": { Proxy: "http://127.0.0.1:8105" } } } } });
  const h = helperRun("acc_remove_mounts", { journal: "/\n/token\n", status, tsFail: "/" });
  assert.notEqual(h.r.status, 0, "a failed off must make the rollback fail");
  assert.match(h.log(), /set-path \/token off/, "the later path is still attempted");
});

test("finding 1: rollback stops with nothing removed when Serve status cannot be read", () => {
  const h = helperRun("acc_remove_mounts", { journal: "/\n", status: "not json at all" });
  assert.notEqual(h.r.status, 0);
  assert.equal(h.log().includes(" off"), false, "no off command runs on an unreadable status");
});

test("finding 1: rollback refuses when the journal is missing", () => {
  const h = helperRun("acc_remove_mounts", { noJournal: true });
  assert.notEqual(h.r.status, 0);
  assert.equal(h.log(), "");
});

// ---- finding 2: the nginx source is the template, snapshotted and mounted, and verified before app mounts --

test("finding 2: the runbook snapshots and mounts the real nginx template, not the rendered file", () => {
  const runbook = readFileSync(RUNBOOK, "utf8");
  assert.match(runbook, /--capture-dump "\$SNAP_DIR\/nginx-template\.before\.conf" -- "\$\{FRAPPE_COMPOSE\[@\]\}" exec -T frontend cat \/templates\/nginx\/frappe\.conf\.template/);
  assert.match(runbook, /- \$\{HOME\}\/acc-hub-https\/nginx\/frappe\.conf\.template:\/templates\/nginx\/frappe\.conf\.template:ro/);
  assert.match(runbook, /FRAPPE_COMPOSE\+=\(-f "\$HDR_OVERLAY"\)/);
  assert.match(runbook, /plain restart does not add a mount/);
  // The restore goes to the same source, never to the default.conf file the earlier draft used.
  assert.doesNotMatch(runbook, /default\.conf/);
  assert.match(runbook, /cp "\$SNAP_DIR\/nginx-template\.before\.conf" "\$HOME\/acc-hub-https\/nginx\/frappe\.conf\.template"/);
});

test("finding 2: the nginx dump is verified (header gate) before the first application mount", () => {
  const runbook = readFileSync(RUNBOOK, "utf8");
  const snapshot = runbook.indexOf("nginx-template.before.conf");
  const dump = runbook.indexOf('--capture-dump "$SNAP_DIR/nginx-effective.conf"');
  const recreate = runbook.indexOf('up -d --no-deps frontend');
  const gate = runbook.indexOf("**(d) Header gate");
  const firstAppMount = runbook.match(/^\s*acc_add_mount \/ "\$PREVIEW_DESK_TARGET"/m);
  assert.ok(snapshot > 0 && dump > 0 && recreate > 0 && gate > 0, "every step must exist");
  assert.ok(firstAppMount, "the Preview Desk mount must exist");
  assert.ok(snapshot < recreate && recreate < dump && dump < gate, "snapshot, recreate, dump and gate run in that order");
  assert.ok(gate < firstAppMount.index, "the header gate runs before any application mount");
  assert.match(runbook.slice(gate, firstAppMount.index), /proxy_locations_failing/);
});

test("finding 2: a location that inherits X-Forwarded-For or an identity header fails the nginx check", () => {
  const dir = envDir();
  const conf = join(dir, "inherit.conf");
  writeFileSync(conf, "server {\n  location /a {\n    proxy_pass http://127.0.0.1:1;\n    proxy_set_header Tailscale-User-Login \"\";\n  }\n}\n");
  const report = parseReport(runBash([toBashPath(CHECK_SH), "--phase", "after", "--env", writeEnv(dir, [["NGINX_LIVE_CONF_FILE", toBashPath(conf)]])]));
  assert.equal(report.checks.nginx_forwarded_for.ok, false);
  assert.equal(report.checks.nginx_forwarded_for.details.proxy_locations_failing, 1);
});

// ---- finding 3: Serve verification: occupied ports, the 443 handler, HTTPS transport and foreground sessions ----

test("finding 3: a TCP forward on the ACC port is a port conflict in the before phase", () => {
  const dir = envDir();
  const env = writeEnv(dir, SERVE_ENTRIES);
  const shim = makeShim({ serve: serveJson({ acc: "59871", accTcp: { TCPForward: "127.0.0.1:9" } }) });
  const report = checkBefore(env, shim);
  assert.equal(report.checks.acc_serve_handlers.ok, false);
  assert.ok(report.checks.acc_serve_handlers.details.acc_port_handlers > 0);
  assert.equal(report.overall_ok, false);
});

test("finding 3: a foreground web handler on the ACC port is a port conflict in the before phase", () => {
  const dir = envDir();
  const env = writeEnv(dir, SERVE_ENTRIES);
  const fg = { Web: { "localhost:59871": { Handlers: { "/x": { Proxy: "http://127.0.0.1:9" } } } } };
  const report = checkBefore(env, makeShim({ serve: serveJson({ fg }) }));
  assert.equal(report.checks.acc_serve_handlers.ok, false);
  assert.equal(report.checks.acc_serve_handlers.details.foreground_on_acc_port, 1);
});

test("finding 3: a foreground handler on the ACC port fails the exact mount map in the after phase", () => {
  const dir = envDir();
  const before = join(dir, "before-fg.json");
  writeFileSync(before, serveJson({ t3: T3 }));
  const env = writeEnv(dir, SERVE_ENTRIES.concat([["SERVE_BEFORE_JSON", toBashPath(before)]]), "fg-after.env");
  const fg = { Web: { "localhost:59871": { Handlers: { "/x": { Proxy: "http://127.0.0.1:9" } } } } };
  const report = checkAfter(env, makeShim({ serve: serveJson({ t3: T3, mounts: ACC_MOUNTS, fg }) }));
  assert.equal(report.checks.acc_serve_handlers.ok, false);
  assert.equal(report.checks.acc_serve_handlers.details.mounts_match_env, false);
});

test("finding 3: the ACC port must use HTTPS transport: a TCP forward with the exact mounts fails", () => {
  const dir = envDir();
  const before = join(dir, "before-tcp.json");
  writeFileSync(before, serveJson({ t3: T3 }));
  const env = writeEnv(dir, SERVE_ENTRIES.concat([["SERVE_BEFORE_JSON", toBashPath(before)]]), "tcp-after.env");
  const report = checkAfter(env, makeShim({ serve: serveJson({ t3: T3, mounts: ACC_MOUNTS, accTcp: { TCPForward: "127.0.0.1:9" } }) }));
  assert.equal(report.checks.acc_serve_handlers.ok, false);
  assert.equal(report.checks.acc_serve_handlers.details.https_transport, false);
  assert.equal(report.checks.acc_serve_handlers.details.mounts_match_env, false);
});

test("finding 3: the ACC port must have an HTTPS listener entry at all", () => {
  const dir = envDir();
  const before = join(dir, "before-notls.json");
  writeFileSync(before, serveJson({ t3: T3 }));
  const env = writeEnv(dir, SERVE_ENTRIES.concat([["SERVE_BEFORE_JSON", toBashPath(before)]]), "notls-after.env");
  const doc = JSON.parse(serveJson({ t3: T3, mounts: ACC_MOUNTS }));
  delete doc.TCP["59871"];
  const report = checkAfter(env, makeShim({ serve: JSON.stringify(doc) }));
  assert.equal(report.checks.acc_serve_handlers.ok, false);
  assert.equal(report.checks.acc_serve_handlers.details.https_transport, false);
});

test("finding 3: the 443 handler must EXIST in the before snapshot", () => {
  const dir = envDir();
  const before = join(dir, "before-no443.json");
  writeFileSync(before, serveJson({ mounts: ACC_MOUNTS }));
  const env = writeEnv(dir, SERVE_ENTRIES.concat([["SERVE_BEFORE_JSON", toBashPath(before)]]), "no443before.env");
  const report = checkAfter(env, makeShim({ serve: serveJson({ t3: T3, mounts: ACC_MOUNTS }) }));
  assert.equal(report.checks.t3_443_unchanged.ok, false);
  assert.equal(report.checks.t3_443_unchanged.details.matches_before_snapshot, false);
});

test("finding 3: the 443 handler must EXIST now, in both phases", () => {
  const dir = envDir();
  const before = join(dir, "before-t3.json");
  writeFileSync(before, serveJson({ t3: T3 }));
  const env = writeEnv(dir, SERVE_ENTRIES.concat([["SERVE_BEFORE_JSON", toBashPath(before)]]), "no443now.env");
  const after = checkAfter(env, makeShim({ serve: serveJson({ mounts: ACC_MOUNTS }) }));
  assert.equal(after.checks.t3_443_unchanged.ok, false);
  assert.equal(after.checks.t3_443_unchanged.details.matches_before_snapshot, "handler-missing");
  const pre = checkBefore(writeEnv(dir, SERVE_ENTRIES, "no443pre.env"), makeShim({ serve: serveJson({ mounts: null }) }));
  assert.equal(pre.checks.t3_443_unchanged.ok, false);
});

test("finding 3: a foreground handler on 443 changes the 443 digest and fails the check", () => {
  const dir = envDir();
  const before = join(dir, "before-fg443.json");
  writeFileSync(before, serveJson({ t3: T3 }));
  const env = writeEnv(dir, SERVE_ENTRIES.concat([["SERVE_BEFORE_JSON", toBashPath(before)]]), "fg443.env");
  const fg = { Web: { "localhost:443": { Handlers: { "/y": { Proxy: "http://127.0.0.1:9" } } } } };
  const report = checkAfter(env, makeShim({ serve: serveJson({ t3: T3, mounts: ACC_MOUNTS, fg }) }));
  assert.equal(report.checks.t3_443_unchanged.ok, false);
  assert.equal(report.checks.t3_443_unchanged.details.matches_before_snapshot, false);
});

test("finding 3: a complete correct after state passes both the 443 and the ACC checks", () => {
  const dir = envDir();
  const before = join(dir, "before-good.json");
  writeFileSync(before, serveJson({ t3: T3 }));
  const env = writeEnv(dir, SERVE_ENTRIES.concat([["SERVE_BEFORE_JSON", toBashPath(before)]]), "good-after.env");
  const report = checkAfter(env, makeShim({ serve: serveJson({ t3: T3, mounts: ACC_MOUNTS }) }));
  assert.equal(report.checks.t3_443_unchanged.ok, true);
  assert.equal(report.checks.t3_443_unchanged.details.matches_before_snapshot, true);
  assert.equal(report.checks.acc_serve_handlers.ok, true);
  assert.equal(report.checks.acc_serve_handlers.details.https_transport, true);
});

test("finding 3: the pinned 443 is not configurable: T3_HTTPS_PORT is an unknown key", () => {
  const dir = envDir();
  const env = writeEnv(dir, [["T3_HTTPS_PORT", "8443"]], "t3key.env");
  const r = runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", env]);
  assert.equal(r.status, 2);
  assert.equal(r.stdout, "");
});

// ---- finding 4: worker ports come from the two worker targets, and every listener read must succeed ----

test("finding 4: an unreadable socket table fails every worker check", () => {
  const dir = envDir();
  const env = writeEnv(dir, WORKER_ENTRIES, "ss-fail.env");
  const report = checkBefore(env, makeShim({ ssFail: true }));
  assert.equal(report.checks.listeners.ok, false);
  assert.equal(report.checks.listeners.details.socket_table_readable, false);
  for (const j of [1, 2]) assert.equal(report.checks.listeners.details[`worker_${j}_listening`], false);
});

test("finding 4: each worker target port needs a loopback listener, and passes when all are loopback", () => {
  const dir = envDir();
  const env = writeEnv(dir, WORKER_ENTRIES, "ss-ok.env");
  const report = checkBefore(env, makeShim({ ss: LOOPBACK_LISTING }));
  assert.equal(report.checks.listeners.ok, true);
  for (const j of [1, 2]) {
    assert.equal(report.checks.listeners.details[`worker_${j}_listening`], true);
    assert.equal(report.checks.listeners.details[`worker_${j}_loopback_only`], true);
  }
});

test("finding 4: a non-loopback listener on a worker port fails that worker", () => {
  const dir = envDir();
  const env = writeEnv(dir, WORKER_ENTRIES, "ss-public.env");
  const ss = LOOPBACK_LISTING + "LISTEN 0 128 0.0.0.0:8097 0.0.0.0:*\n";
  const report = checkBefore(env, makeShim({ ss }));
  assert.equal(report.checks.listeners.ok, false);
  assert.equal(report.checks.listeners.details.worker_2_loopback_only, false);
  assert.equal(report.checks.listeners.details.worker_1_loopback_only, true);
});

test("finding 4: a worker port with no listener fails", () => {
  const dir = envDir();
  const env = writeEnv(dir, WORKER_ENTRIES, "ss-missing.env");
  const ss = LOOPBACK_LISTING.split("\n").filter((l) => !l.includes(":8097")).join("\n") + "\n";
  const report = checkBefore(env, makeShim({ ss }));
  assert.equal(report.checks.listeners.ok, false);
  assert.equal(report.checks.listeners.details.worker_2_listening, false);
});

test("finding 4: WORKER_LOOPBACK_PORTS is removed, so an env file that still sets it is refused", () => {
  const dir = envDir();
  const env = writeEnv(dir, [["WORKER_LOOPBACK_PORTS", "8095"]], "old-worker.env");
  const r = runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", env]);
  assert.equal(r.status, 2);
  assert.equal(r.stdout, "");
});

test("finding 4: a worker target with an out-of-range port exits 2 before any check runs", () => {
  const dir = envDir();
  const env = writeEnv(dir, [["WORKER_HANDOFF_TARGET", "http://127.0.0.1:99999"]], "worker-port.env");
  const r = runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", env]);
  assert.equal(r.status, 2);
  assert.equal(r.stdout, "");
});

// ---- finding 5: the browser runs only on the planned route paths; the runbook names the Chromium prerequisite ---

test("finding 5: a Desk URL that is not the exact root route never starts the browser", () => {
  const dir = envDir();
  const env = writeEnv(dir, ACC_ENTRIES.concat([
    ["SECURE_CONTEXT_DESK_URL", "https://localhost:59871"],
    ["SECURE_CONTEXT_WEBSITE_URL", "https://localhost:59871/azure"],
  ]), "desk-route.env");
  const report = checkAfter(env, makeShim({ serve: serveJson({ mounts: ACC_MOUNTS }) }));
  assert.equal(report.checks.secure_context_browser.ok, false);
  assert.equal(report.checks.secure_context_browser.details.desk.ran, false, "the Desk URL has no trailing slash, so no browser run");
  assert.equal(report.checks.secure_context_browser.details.desk.route_matches_config, false);
  assert.equal(report.checks.secure_context_browser.details.website.ran, true, "the website URL matches its route");
});

test("finding 5: a website URL with a trailing slash does not match the planned route and never runs", () => {
  const dir = envDir();
  const env = writeEnv(dir, ACC_ENTRIES.concat([
    ["SECURE_CONTEXT_DESK_URL", "https://localhost:59871/"],
    ["SECURE_CONTEXT_WEBSITE_URL", "https://localhost:59871/azure/"],
  ]), "web-route.env");
  const report = checkAfter(env, makeShim({ serve: serveJson({ mounts: ACC_MOUNTS }) }));
  assert.equal(report.checks.secure_context_browser.ok, false);
  assert.equal(report.checks.secure_context_browser.details.website.ran, false);
  assert.equal(report.checks.secure_context_browser.details.desk.ran, true);
});

test("finding 5: the runbook names Chromium or CHROMIUM_EXECUTABLE_PATH as a prerequisite of the browser check", () => {
  const runbook = readFileSync(RUNBOOK, "utf8");
  assert.match(runbook, /CHROMIUM_EXECUTABLE_PATH/);
  assert.match(runbook, /playwright-core install chromium/);
  assert.match(runbook, /\*\*Prerequisites:\*\*/);
});

// ---- check.sh report behaviour ----------------------------------------------------------------------

test("check.sh emits valid JSON when ACC_HTTPS_PORT is empty and other port lists are set", () => {
  const dir = envDir();
  const env = writeEnv(dir, [
    ["ACC_HTTPS_PORT", ""],
    ["PLAIN_HTTP_PORTS", "8090,8091"],
  ].concat(WORKER_ENTRIES));
  const report = checkBefore(env, makeShim({ ss: LOOPBACK_LISTING }));
  const listeners = report.checks.listeners.details;
  assert.equal(typeof listeners.plain_http_1_listening, "boolean");
  assert.equal(typeof listeners.plain_http_2_listening, "boolean");
  assert.equal(typeof listeners.worker_1_listening, "boolean");
  assert.ok(!("acc_https_listening" in listeners));
});

test("check.sh valid JSON with an ACC port and plain ports listed after it", () => {
  const dir = envDir();
  const env = writeEnv(dir, [
    ["ACC_HTTPS_PORT", "59871"],
    ["PLAIN_HTTP_PORTS", "8090"],
  ].concat(WORKER_ENTRIES));
  const report = checkBefore(env, makeShim({ ss: LOOPBACK_LISTING }));
  assert.equal(report.checks.listeners.details.acc_https_listening, false);
  assert.equal(typeof report.checks.listeners.details.plain_http_1_listening, "boolean");
});

test("before phase skips origin-dependent checks when the ACC origin is not active", () => {
  const dir = envDir();
  // Port 59871 is not listening; the origin is a reserved .invalid name, so no network is needed or used.
  const env = writeEnv(dir, [
    ["ACC_HTTPS_PORT", "59871"],
    ["ACC_HTTPS_ORIGIN", "https://acc-origin.invalid:59871"],
    ["SAME_ORIGIN_PATHS", "/handoff|200,/token|200"],
  ]);
  const report = checkBefore(env);
  for (const name of ["certificate", "same_origin_paths", "socketio_https"]) {
    const c = report.checks[name];
    assert.equal(c.ok, true, `${name} must pass in the before phase`);
    assert.equal(c.details.skipped, true, `${name} must report skipped`);
    assert.equal(c.details.phase, "before", `${name} must record the before phase`);
  }
});

test("after phase fails t3_443_unchanged when SERVE_BEFORE_JSON is missing", () => {
  const dir = envDir();
  const env = writeEnv(dir, [["SERVE_BEFORE_JSON", toBashPath(join(dir, "no-such-serve-before.json"))]]);
  const report = checkAfter(env, makeShim({ serve: serveJson({ t3: T3 }) }));
  assert.equal(report.checks.t3_443_unchanged.ok, false);
  assert.equal(report.checks.t3_443_unchanged.details.matches_before_snapshot, "missing-before-snapshot");
});

test("after phase fails t3_443_unchanged when SERVE_BEFORE_JSON is not set", () => {
  const dir = envDir();
  const env = writeEnv(dir, [["SERVE_BEFORE_JSON", ""]]);
  const report = checkAfter(env, makeShim({ serve: serveJson({ t3: T3 }) }));
  assert.equal(report.checks.t3_443_unchanged.ok, false);
});

test("before phase reports t3_443_unchanged as n/a-before and passes when the 443 handler exists", () => {
  const dir = envDir();
  const env = writeEnv(dir, [["SERVE_BEFORE_JSON", ""]]);
  const report = checkBefore(env, makeShim({ serve: serveJson({ t3: T3 }) }));
  assert.equal(report.checks.t3_443_unchanged.ok, true);
  assert.equal(report.checks.t3_443_unchanged.details.matches_before_snapshot, "n/a-before");
});

test("san_has_dns accepts only an exact DNS entry", () => {
  const script = readFileSync(CHECK_SH, "utf8");
  const fn = script.match(/^san_has_dns\(\) \{[\s\S]*?^\}$/m);
  assert.ok(fn, "san_has_dns function not found");
  const cases = [
    ["X509v3 Subject Alternative Name:\n    DNS:hub.example.test", "hub.example.test", 0],
    ["DNS:a.example.test, DNS:hub.example.test", "hub.example.test", 0],
    ["DNS:hub.example.test.evil.example, DNS:other.example.test", "hub.example.test", 1],
    ["DNS:xhub.example.test", "hub.example.test", 1],
    ["DNS:hub.example.test-x", "hub.example.test", 1],
    ["", "hub.example.test", 1],
  ];
  for (const [san, host, expected] of cases) {
    const r = spawnSync(BASH, ["-c", `${fn[0]}\nsan_has_dns "$1" "$2"`, "san", san, host], { encoding: "utf8", timeout: 30000 });
    assert.equal(r.status, expected, `san=${JSON.stringify(san)} host=${host}`);
  }
});

test("after phase same-origin paths: a 500 fails and the expected 200 passes, with ordinal keys", async () => {
  const server = createServer((req, res) => {
    res.statusCode = req.url === "/boom" ? 500 : 200;
    res.end("x");
  });
  await new Promise((resolve) => server.listen(0, "localhost", resolve));
  const origin = `http://localhost:${server.address().port}`;
  try {
    const dir = envDir();
    const failEnv = writeEnv(dir, [
      ["ACC_HTTPS_ORIGIN", origin],
      ["SAME_ORIGIN_PATHS", "/ok|200,/boom|200"],
    ]);
    const failing = parseReport(await runCheckAsync(["--phase", "after", "--env", failEnv]));
    assert.equal(failing.checks.same_origin_paths.ok, false);
    assert.equal(failing.checks.same_origin_paths.details.path_2.http_code, "500");
    assert.equal(failing.checks.same_origin_paths.details.path_2.match, false);
    assert.ok(!("/boom" in failing.checks.same_origin_paths.details), "paths are not used as keys");

    const passEnv = writeEnv(dir, [
      ["ACC_HTTPS_ORIGIN", origin],
      ["SAME_ORIGIN_PATHS", "/ok|200"],
    ], "pass.env");
    const passing = parseReport(await runCheckAsync(["--phase", "after", "--env", passEnv]));
    assert.equal(passing.checks.same_origin_paths.ok, true);
  } finally {
    server.close();
  }
});

test("same-origin paths never accept a redirect or an auth error, even when configured", async () => {
  const server = createServer((req, res) => {
    if (req.url === "/redir") {
      res.statusCode = 302;
      res.setHeader("Location", "/login");
    } else {
      res.statusCode = 401;
    }
    res.end("x");
  });
  await new Promise((resolve) => server.listen(0, "localhost", resolve));
  const origin = `http://localhost:${server.address().port}`;
  try {
    const dir = envDir();
    // A 3xx expectation is not a valid expectation at all.
    const redirEnv = writeEnv(dir, [["ACC_HTTPS_ORIGIN", origin], ["SAME_ORIGIN_PATHS", "/redir|302"]]);
    const invalid = parseReport(await runCheckAsync(["--phase", "after", "--env", redirEnv]));
    assert.equal(invalid.checks.same_origin_paths.ok, false);
    assert.equal(invalid.checks.same_origin_paths.details.path_1.valid, false);

    // A 401 answer never matches a 200 expectation.
    const authEnv = writeEnv(dir, [["ACC_HTTPS_ORIGIN", origin], ["SAME_ORIGIN_PATHS", "/auth|200"]], "auth.env");
    const auth = parseReport(await runCheckAsync(["--phase", "after", "--env", authEnv]));
    assert.equal(auth.checks.same_origin_paths.ok, false);
    assert.equal(auth.checks.same_origin_paths.details.path_1.http_code, "401");
  } finally {
    server.close();
  }
});

// ---- ACC port validation, plan and the 443 hostname ---------------------------------------------------

test("ACC port 443, non-numeric and out-of-range ports are refused with exit 2", () => {
  const dir = envDir();
  for (const [entries, label] of [
    [[["ACC_HTTPS_PORT", "443"]], "443"],
    [[["ACC_HTTPS_PORT", "abc"]], "non-numeric"],
    [[["ACC_HTTPS_PORT", "70000"]], "out of range"],
    [[["ACC_HTTPS_PORT", "0"]], "zero"],
  ]) {
    const r = runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", writeEnv(dir, entries, `${label.replace(/\W/g, "")}.env`)]);
    assert.equal(r.status, 2, `${label} must exit 2`);
    assert.equal(r.stdout, "", `${label} must print no report`);
  }
});

test("a used ACC port fails the before phase (existing Serve handler)", () => {
  const dir = envDir();
  const env = writeEnv(dir, SERVE_ENTRIES);
  const shim = makeShim({ serve: serveJson({ hub: "localhost", acc: "59871", mounts: [["/", "http://127.0.0.1:9"]] }) });
  const report = checkBefore(env, shim);
  assert.equal(report.checks.acc_serve_handlers.ok, false);
  assert.ok(report.checks.acc_serve_handlers.details.acc_port_handlers > 0);
  assert.equal(report.overall_ok, false);
});

test("acc_plan requires distinct, normalised mount paths and a loopback origin matching the hub name", () => {
  const dir = envDir();
  const dup = checkBefore(writeEnv(dir, ACC_ENTRIES.map(([k, v]) => (k === "WORKER_TOKEN_PATH" ? [k, "/handoff"] : [k, v])), "dup.env"));
  assert.equal(dup.checks.acc_plan.ok, false);
  assert.equal(dup.checks.acc_plan.details.mount_paths_distinct, false);

  const trailing = checkBefore(writeEnv(dir, ACC_ENTRIES.map(([k, v]) => (k === "WORKER_TOKEN_PATH" ? [k, "/token/"] : [k, v])), "slash.env"));
  assert.equal(trailing.checks.acc_plan.details.mount_paths_valid, false);

  const otherHub = checkBefore(writeEnv(dir, ACC_ENTRIES.map(([k, v]) => (k === "HUB_TAILNET_NAME" ? [k, "other.example.test"] : [k, v])), "hub.env"));
  assert.equal(otherHub.checks.acc_plan.details.origin_matches_hub, false);

  const publicTarget = checkBefore(writeEnv(dir, ACC_ENTRIES.map(([k, v]) => (k === "WORKER_TOKEN_TARGET" ? [k, "http://public.example.test:8105/azure-haven/api/call-token"] : [k, v])), "pub.env"));
  assert.equal(publicTarget.checks.acc_plan.details.targets_loopback, false);
});

test("a 443 handler under a different hostname fails t3_443_unchanged", () => {
  const dir = envDir();
  const before = join(dir, "before-443.json");
  writeFileSync(before, serveJson({ t3: T3 }));
  const env = writeEnv(dir, [["SERVE_BEFORE_JSON", toBashPath(before)]]);

  const renamed = checkAfter(env, makeShim({ serve: serveJson({ t3: { host: "new.example.test", target: T3.target } }) }));
  assert.equal(renamed.checks.t3_443_unchanged.ok, false, "a handler identical under another hostname must fail");
  assert.equal(renamed.checks.t3_443_unchanged.details.matches_before_snapshot, false);

  const same = checkAfter(env, makeShim({ serve: serveJson({ t3: T3 }) }));
  assert.equal(same.checks.t3_443_unchanged.ok, true);
  assert.equal(same.checks.t3_443_unchanged.details.matches_before_snapshot, true);
});

// ---- nginx: every proxy location, identity headers, access log ---------------------

const GOOD_LOCATION = (path, port) => `  location ${path} {
    proxy_pass http://127.0.0.1:${port};
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header Tailscale-User-Login "";
    proxy_set_header Tailscale-User-Name "";
    proxy_set_header Tailscale-User-Profile-Pic "";
  }
`;

test("every proxy_pass location is checked, not just one line", () => {
  const dir = envDir();
  const bad = join(dir, "two-locations.conf");
  writeFileSync(bad, "server {\n" + GOOD_LOCATION("/a", 1) +
    "  location /static/ {\n    root /srv;\n  }\n" +
    "  location /b {\n    proxy_pass http://127.0.0.1:2;\n    proxy_set_header X-Forwarded-For $remote_addr;\n  }\n}\n");
  const report = parseReport(runBash([toBashPath(CHECK_SH), "--phase", "after", "--env", writeEnv(dir, [["NGINX_LIVE_CONF_FILE", toBashPath(bad)]])]));
  assert.equal(report.checks.nginx_forwarded_for.ok, false);
  assert.equal(report.checks.nginx_forwarded_for.details.proxy_locations, 2);
  assert.equal(report.checks.nginx_forwarded_for.details.proxy_locations_failing, 1);
});

test("a proxy location that appends X-Forwarded-For fails even when another location is correct", () => {
  const dir = envDir();
  const conf = join(dir, "append.conf");
  writeFileSync(conf, "server {\n" + GOOD_LOCATION("/a", 1) +
    "  location /b {\n    proxy_pass http://127.0.0.1:2;\n    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n" +
    '    proxy_set_header Tailscale-User-Login "";\n    proxy_set_header Tailscale-User-Name "";\n    proxy_set_header Tailscale-User-Profile-Pic "";\n  }\n}\n');
  const report = parseReport(runBash([toBashPath(CHECK_SH), "--phase", "after", "--env", writeEnv(dir, [["NGINX_LIVE_CONF_FILE", toBashPath(conf)]])]));
  assert.equal(report.checks.nginx_forwarded_for.ok, false);
  assert.equal(report.checks.nginx_forwarded_for.details.proxy_locations_failing, 1);
});

test("nginx check passes when every proxy location is correct and no log names the identity headers", () => {
  const dir = envDir();
  const good = join(dir, "good.conf");
  writeFileSync(good, "log_format main '$remote_addr $status';\nserver {\n" + GOOD_LOCATION("/a", 1) + GOOD_LOCATION("/b", 2) + "}\n");
  const report = parseReport(runBash([toBashPath(CHECK_SH), "--phase", "after", "--env", writeEnv(dir, [["NGINX_LIVE_CONF_FILE", toBashPath(good)]])]));
  assert.equal(report.checks.nginx_forwarded_for.ok, true);
  assert.equal(report.checks.nginx_forwarded_for.details.proxy_locations, 2);
  assert.equal(report.checks.nginx_forwarded_for.details.identity_headers_logged, false);

  const logged = join(dir, "logged.conf");
  writeFileSync(logged, "log_format main '$http_tailscale_user_login $status';\nserver {\n" + GOOD_LOCATION("/a", 1) + "}\n");
  const leaky = parseReport(runBash([toBashPath(CHECK_SH), "--phase", "after", "--env", writeEnv(dir, [["NGINX_LIVE_CONF_FILE", toBashPath(logged)]], "logged.env")]));
  assert.equal(leaky.checks.nginx_forwarded_for.ok, false);
  assert.equal(leaky.checks.nginx_forwarded_for.details.identity_headers_logged, true);
});

// ---- numeric validation, valid JSON on failure, fail-closed Serve and Funnel ----

test("numeric configuration is validated before arithmetic and an invalid value exits 2", () => {
  const dir = envDir();
  for (const [entries, label] of [
    [[["CERT_MIN_DAYS", "x1"]], "cert-days"],
    [[["PLAIN_HTTP_PORTS", "80a"]], "plain-port"],
    [[["WORKER_HANDOFF_TARGET", "http://127.0.0.1:99999"]], "worker-port"],
  ]) {
    const r = runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", writeEnv(dir, entries, `${label}.env`)]);
    assert.equal(r.status, 2, `${label} must exit 2`);
    assert.equal(r.stdout, "", `${label} must print no report`);
  }
  // A leading zero is still a valid whole number, so the run proceeds to a report.
  const zero = runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", writeEnv(dir, [["CERT_MIN_DAYS", "08"]], "zero.env")]);
  assert.notEqual(zero.status, 2);
  assert.equal(parseReport(zero).phase, "before");
});

test("an unreachable service reports a string code and reachable false, and the JSON stays valid", () => {
  const dir = envDir();
  const env = writeEnv(dir, [["HTTP_SERVICES", "svc_marker_name|http://127.0.0.1:1/,bad name|http://127.0.0.1:1/"]]);
  const report = checkBefore(env);
  const services = report.checks.services;
  assert.equal(services.ok, false);
  assert.deepEqual(services.details.service_1, { http_code: "000", reachable: false });
  assert.equal(services.details.service_2.valid, false);
  // Operator labels never reach the report.
  assert.ok(!JSON.stringify(report).includes("svc_marker_name"));
});

test("unreadable Serve status fails the Serve, 443, ACC and Funnel checks (never a default pass)", () => {
  const dir = envDir();
  const env = writeEnv(dir, SERVE_ENTRIES.concat([["SERVE_BEFORE_JSON", toBashPath(join(dir, "missing.json"))]]), "unreadable.env");
  const failing = makeShim({ serveFail: true });
  const after = checkAfter(env, failing);
  assert.equal(after.checks.serve_status.ok, false);
  assert.equal(after.checks.funnel_off.ok, false, "funnel must not default to off");
  assert.equal(after.checks.t3_443_unchanged.ok, false);
  assert.equal(after.checks.acc_serve_handlers.ok, false);

  const before = checkBefore(writeEnv(dir, SERVE_ENTRIES, "unreadable-before.env"), makeShim({ serve: "not json at all" }));
  assert.equal(before.checks.serve_status.ok, false);
  assert.equal(before.checks.funnel_off.ok, false);
  assert.equal(before.checks.acc_serve_handlers.ok, false);
  assert.equal(before.overall_ok, false);
});

test("a failed funnel status read fails funnel_off, and 'funnel on' text fails it too", () => {
  const dir = envDir();
  const env = writeEnv(dir, [["SERVE_BEFORE_JSON", ""]]);
  const funnelFail = checkBefore(env, makeShim({ funnelFail: true }));
  assert.equal(funnelFail.checks.serve_status.ok, true);
  assert.equal(funnelFail.checks.funnel_off.ok, false);

  const funnelOn = checkBefore(env, makeShim({ funnel: "Funnel on for https://localhost\n" }));
  assert.equal(funnelOn.checks.funnel_off.ok, false);

  const funnelOff = checkBefore(env, makeShim({ funnel: "No funnel configured\n" }));
  assert.equal(funnelOff.checks.funnel_off.ok, true);
});

// ---- the ACC mount map: exact paths and targets, no extras, exact hostname ----------------------------

test("the ACC mount map must equal the env mapping: exact paths and targets, no extras, exact hostname", () => {
  const dir = envDir();
  const before = join(dir, "before-map.json");
  writeFileSync(before, serveJson({ t3: T3 }));
  const env = writeEnv(dir, SERVE_ENTRIES.concat([["SERVE_BEFORE_JSON", toBashPath(before)]]), "map.env");

  const match = checkAfter(env, makeShim({ serve: serveJson({ hub: "localhost", acc: "59871", mounts: ACC_MOUNTS, t3: T3 }) }));
  assert.equal(match.checks.acc_serve_handlers.ok, true);
  assert.equal(match.checks.acc_serve_handlers.details.mounts_match_env, true);

  const wrongTarget = ACC_MOUNTS.map(([p, t]) => (p === "/token" ? [p, "http://127.0.0.1:9999"] : [p, t]));
  const retarget = checkAfter(env, makeShim({ serve: serveJson({ hub: "localhost", acc: "59871", mounts: wrongTarget, t3: T3 }) }));
  assert.equal(retarget.checks.acc_serve_handlers.ok, false, "a changed target must fail");

  const extra = checkAfter(env, makeShim({ serve: serveJson({ hub: "localhost", acc: "59871", mounts: ACC_MOUNTS.concat([["/extra", "http://127.0.0.1:8199"]]), t3: T3 }) }));
  assert.equal(extra.checks.acc_serve_handlers.ok, false, "an extra mount must fail");

  const hostname = checkAfter(env, makeShim({ serve: serveJson({ hub: "other.example.test", acc: "59871", mounts: ACC_MOUNTS, t3: T3 }) }));
  assert.equal(hostname.checks.acc_serve_handlers.ok, false, "the same mounts under another hostname must fail");
});

// ---- the secure-context URLs: both surfaces, on their planned routes ----------------------------------

test("check.sh runs secure-context for BOTH the Desk URL and the connected website URL on their routes", () => {
  const dir = envDir();
  const before = join(dir, "sc-before.json");
  writeFileSync(before, serveJson({ t3: T3 }));
  const env = writeEnv(dir, ACC_ENTRIES.concat([
    ["SERVE_BEFORE_JSON", toBashPath(before)],
    ["SECURE_CONTEXT_DESK_URL", "https://localhost:59871/"],
    ["SECURE_CONTEXT_WEBSITE_URL", "https://localhost:59871/azure"],
  ]), "sc.env");
  const report = checkAfter(env, makeShim({ serve: serveJson({ t3: T3, mounts: ACC_MOUNTS }) }));
  const sc = report.checks.secure_context_browser;
  assert.equal(sc.ok, false, "the browser cannot run here, so the check must fail, not pass");
  assert.equal(sc.details.desk.ran, true, "the Desk URL must be run");
  assert.equal(sc.details.website.ran, true, "the website URL must be run");
  assert.equal(sc.details.desk.isSecureContext, false);
  assert.equal(sc.details.desk.route_ok, false);
});

// ---- round 3 (Sol): marker-gated header overlay, writable journal, canonical ports, compare mode, quoted rollback

const REFRESH_SH = join(HERE, "..", "..", "refresh.sh");
const CREATE_SITE_SH = join(HERE, "..", "..", "create-site.sh");
const REPO_ROOT = join(HERE, "..", "..", "..");
const SHA_FOR_REPLAY = "9315479e370b4eb8c769ef97040fe3520fc1417d";

// The shared overlay block (BEGIN..END markers) of one deploy script, with its END line.
function overlayBlock(file) {
  const text = readFileSync(file, "utf8");
  const start = text.indexOf("# BEGIN hub-https header overlay");
  const end = text.indexOf("# END hub-https header overlay");
  assert.ok(start > 0 && end > start, `${file}: overlay block markers`);
  return text.slice(start, end) + "# END hub-https header overlay\n";
}

// Runs the overlay block with $HOME set to `home`; prints ARGS=<count> when the block does not exit.
function runOverlayBlock(file, home) {
  return spawnSync(BASH, ["-c", overlayBlock(file) + 'echo "ARGS=${#HDR_OVERLAY_ARGS[@]}"\n'], {
    encoding: "utf8",
    timeout: 30000,
    env: { ...process.env, HOME: toBashPath(home) },
  });
}

// A home directory whose name contains a space, so quoting mistakes show up.
function spacedHome() {
  return mkdtempSync(join(tmpdir(), "hub-https home "));
}

function writeMarker(home) {
  mkdirSync(join(home, "acc-hub-https"), { recursive: true });
  writeFileSync(join(home, "acc-hub-https", "header-overlay.required"), "");
}

function writeOverlay(home) {
  mkdirSync(join(home, "acc-hub-https"), { recursive: true });
  writeFileSync(join(home, "acc-hub-https", "compose.nginx-header.yaml"), "services: {}\n");
}

test("round 3 item 1: an unconfigured deployment (no marker, no overlay) proceeds without the overlay, in both scripts", () => {
  for (const file of [REFRESH_SH, CREATE_SITE_SH]) {
    const r = runOverlayBlock(file, spacedHome());
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /ARGS=0/);
    assert.doesNotMatch(r.stdout + r.stderr, /REFUSED/);
  }
});

test("round 3 item 1: an active deployment (marker present) with the overlay missing refuses before any change, in both scripts", () => {
  for (const file of [REFRESH_SH, CREATE_SITE_SH]) {
    const home = spacedHome();
    writeMarker(home);
    const r = runOverlayBlock(file, home);
    assert.notEqual(r.status, 0, `${file} must refuse`);
    assert.match(r.stderr, /REFUSED: the Hub HTTPS deployment requires the header overlay/);
    assert.doesNotMatch(r.stdout, /ARGS=/, "the script stops in the block, before any compose call");
  }
});

test("round 3 item 1: with the overlay present the block includes it and prints only the file name", () => {
  const home = spacedHome();
  writeMarker(home);
  writeOverlay(home);
  const r = runOverlayBlock(REFRESH_SH, home);
  assert.equal(r.status, 0, r.stderr);
  assert.match(r.stdout, /ARGS=2/);
  assert.match(r.stdout, /compose\.nginx-header\.yaml/);
  assert.ok(!r.stdout.includes(toBashPath(home)) && !r.stdout.includes(home), "no path is printed");
});

test("round 3 item 1: the documented rollback clears the marker and renames the overlay, then the block proceeds without it", () => {
  const md = readFileSync(RUNBOOK, "utf8");
  const blocks = [...md.matchAll(/```bash\n([\s\S]*?)```/g)].map((m) => m[1]);
  const rollback = blocks.find((b) => b.includes("header-overlay.required") && b.includes("mv "));
  assert.ok(rollback, "the runbook documents the overlay removal");
  // Only the file steps run here; the recreate line needs the owner's compose array and is not run by the test.
  // The recreate line and its STOP echo are dropped; the chain then ends at the last file step (no dangling &&).
  const fileSteps = rollback.split("\n").filter((l) => !l.includes("FRAPPE_COMPOSE") && !l.includes("STOP")).join("\n").replace(/&&\s*$/, "");
  const home = spacedHome();
  writeMarker(home);
  writeOverlay(home);
  const before = runOverlayBlock(REFRESH_SH, home);
  assert.equal(before.status, 0, before.stderr);
  assert.match(before.stdout, /ARGS=2/, "before the rollback the overlay is in use");
  const r = spawnSync(BASH, ["-c", fileSteps], { encoding: "utf8", timeout: 30000, env: { ...process.env, HOME: toBashPath(home) } });
  assert.equal(r.status, 0, r.stderr);
  assert.ok(existsSync(join(home, "acc-hub-https", "compose.nginx-header.yaml.removed")), "the overlay is renamed");
  const after = runOverlayBlock(REFRESH_SH, home);
  assert.equal(after.status, 0, after.stderr);
  assert.match(after.stdout, /ARGS=0/, "no script discovers the overlay any more");
});

test("round 3 item 2: the preflight refuses when the journal is not writable, before any Serve change", () => {
  const md = readFileSync(RUNBOOK, "utf8");
  const block = [...md.matchAll(/```bash\n([\s\S]*?)```/g)].map((m) => m[1]).find((b) => b.includes("envget()"));
  assert.ok(block, "preflight block found");
  const dir = envDir();
  const envFile = join(dir, "hub-https.env");
  writeFileSync(envFile, [...ACC_ENTRIES, ["SITE_NAME", "demo-clinic.localhost"]].map(([k, v]) => `${k}=${v}`).join("\n") + "\n");
  const snap = join(dir, "snap");
  mkdirSync(snap);
  mkdirSync(join(snap, "acc-mounts-added.txt")); // the journal path is a directory, so the test-write fails
  const script = block
    .replace(/^export ENV_FILE=.*$/m, `export ENV_FILE=${shq(envFile)}`)
    .replace(/^export SNAP_DIR=.*$/m, `export SNAP_DIR=${shq(snap)}`)
    + '\necho "PREFLIGHT_OK=$PREFLIGHT_OK"\n';
  const r = spawnSync(BASH, ["-c", script], { encoding: "utf8", cwd: REPO_ROOT, timeout: 60000, env: shimEnv(makeShim()) });
  assert.match(r.stdout, /PREFLIGHT_OK=0/, r.stderr);
  assert.match(r.stdout, /journal did not take a probe write/);
});

test("round 3 item 2: a failed journal append after a Serve add undoes that exact mount and records nothing", () => {
  const h = helperRun("acc_add_mount /new http://127.0.0.1:8102", { badJournal: true });
  assert.notEqual(h.r.status, 0);
  const lines = h.log().trim().split("\n");
  assert.equal(lines[0], "serve --bg --https=59871 --set-path /new http://127.0.0.1:8102");
  assert.equal(lines[1], "serve --https=59871 --set-path /new off", "the same mount is undone at once");
  assert.match(h.r.stderr, /undone:/);
  assert.equal(h.journal(), null, "nothing is recorded");
});

test("round 3 item 2: when the undo also fails, the helper stops with recovery instructions and runs nothing more", () => {
  const h = helperRun("acc_add_mount /new http://127.0.0.1:8102 && acc_add_mount /later http://127.0.0.1:8103", {
    badJournal: true,
    tsFail: "/new",
  });
  assert.notEqual(h.r.status, 0);
  assert.match(h.r.stderr, /STOP: the undo also failed/);
  assert.doesNotMatch(h.log(), /\/later/, "no further mount is attempted");
});

test("round 3 item 3: a leading-zero port such as 08443 is refused by the helpers, check.sh and --print-key", () => {
  const h = helperRun("acc_add_mount /ok http://127.0.0.1:8101", { port: "08443" });
  assert.notEqual(h.r.status, 0);
  assert.equal(h.log(), "", "08443 never reaches tailscale");
  const dir = envDir();
  const env = writeEnv(dir, [["ACC_HTTPS_PORT", "08443"]]);
  const occupied = makeShim({ ss: "LISTEN 0 128 127.0.0.1:8443 0.0.0.0:*\n" });
  const run = runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", env], { shimDir: occupied });
  assert.equal(run.status, 2, "an occupied 08443 is refused, not checked as 8443");
  assert.equal(run.stdout, "", "no report is written");
  const key = runBash([toBashPath(CHECK_SH), "--env", env, "--print-key", "ACC_HTTPS_PORT"]);
  assert.equal(key.status, 2);
  assert.equal(key.stdout, "");
  const worker = writeEnv(dir, [["WORKER_HANDOFF_TARGET", "http://127.0.0.1:08095"]], "worker.env");
  const wk = runBash([toBashPath(CHECK_SH), "--env", worker, "--print-key", "WORKER_HANDOFF_TARGET"]);
  assert.equal(wk.status, 2, "a leading-zero loopback port is refused too");
});

test("round 3 item 3: the rollback finds and removes a present mount on the canonical port 8443", () => {
  const status = JSON.stringify({
    TCP: { 8443: { HTTPS: true } },
    Web: { "localhost:8443": { Handlers: { "/new": { Proxy: "http://127.0.0.1:8102" } } } },
  });
  const h = helperRun("acc_remove_mounts", { port: "8443", journal: "/new\n", status });
  assert.equal(h.r.status, 0, h.r.stderr);
  assert.match(h.log(), /^serve --https=8443 --set-path \/new off$/m);
  const refused = helperRun("acc_remove_mounts", { port: "08443", journal: "/new\n", status });
  assert.notEqual(refused.r.status, 0);
  assert.equal(refused.log(), "");
});

test("round 3 item 5: check.sh --compare treats reports that differ only in generated_at as the same", () => {
  const dir = envDir();
  const base = { phase: "before", overall_ok: true, failed_checks: 0, checks: { x: { ok: true } } };
  const a = join(dir, "a.json");
  const b = join(dir, "b.json");
  writeFileSync(a, JSON.stringify({ phase: base.phase, generated_at: "2026-12-17T09:00:00Z", ...base }) + "\n");
  writeFileSync(b, JSON.stringify({ phase: base.phase, generated_at: "2026-12-17T10:30:00Z", ...base }) + "\n");
  const same = runBash([toBashPath(CHECK_SH), "--compare", toBashPath(a), toBashPath(b)]);
  assert.equal(same.status, 0, same.stderr);
  assert.equal(same.stdout.trim(), "same");
  const changed = join(dir, "c.json");
  writeFileSync(changed, JSON.stringify({ phase: base.phase, generated_at: "2026-12-17T10:30:00Z", ...base, overall_ok: false }) + "\n");
  const diff = runBash([toBashPath(CHECK_SH), "--compare", toBashPath(a), toBashPath(changed)]);
  assert.equal(diff.status, 1);
  assert.equal(diff.stdout.trim(), "different");
  const missing = runBash([toBashPath(CHECK_SH), "--compare", toBashPath(a), toBashPath(join(dir, "none.json"))]);
  assert.equal(missing.status, 2);
});

test("round 3 item 5: the runbook rollback compares its two reports with --compare, not diff", () => {
  const md = readFileSync(RUNBOOK, "utf8");
  assert.match(md, /check\.sh --compare "\$SNAP_DIR\/check-before\.json" "\$SNAP_DIR\/check-rollback\.json"/);
  assert.doesNotMatch(md, /diff "\$SNAP_DIR\/check-before\.json" "\$SNAP_DIR\/check-rollback\.json"/);
});

test("round 3 item 4: the deploy scripts print no unquoted overlay argument or FRAPPE_COMPOSE list", () => {
  const refresh = readFileSync(REFRESH_SH, "utf8");
  const rollback = refresh.split("rollback_help() {")[1].split("\n}\n")[0].replace(/"\$\{HDR_OVERLAY_ARGS\[@\]\}"/g, "");
  assert.doesNotMatch(rollback, /\$\{HDR_OVERLAY_ARGS\[@\]\}/, "printed commands quote the overlay with printf %q");
  const createSite = readFileSync(CREATE_SITE_SH, "utf8");
  assert.doesNotMatch(createSite, /\$\{FRAPPE_COMPOSE\[\*\]\}/, "printed commands quote every argument");
});

test("round 3 item 4: replaying the printed refresh rollback with the overlay enabled and a spaced HOME runs every argument intact", () => {
  const tmp = mkdtempSync(join(tmpdir(), "hub-https-rb-"));
  const home = join(tmp, "my home");
  writeOverlay(home);
  const acc = join(tmp, "acc demo");
  const snap = join(acc, "snapshots", "pre-refresh-test");
  mkdirSync(snap, { recursive: true });
  writeFileSync(join(snap, "compose.acc-demo.yaml.before"), "services: {}\n");
  writeFileSync(join(acc, "compose.acc-demo.yaml"), "services: {}\n");
  const log = join(tmp, "dc.log");
  // A stand-in dc.sh: logs every argument in brackets, skips a leading -f pair, and answers the few queries used.
  const dc = join(acc, "dc.sh");
  writeFileSync(dc, [
    "#!/usr/bin/env bash",
    `{ for a in "$@"; do printf '[%s]' "$a"; done; printf '\\n'; } >> ${shq(log)}`,
    'if [ "$1" = -f ]; then shift 2; fi',
    'case "$1" in',
    "  ps) echo cfg-1 ;;",
    "  port) echo 127.0.0.1:8090 ;;",
    "esac",
    "exit 0",
    "",
  ].join("\n"), { mode: 0o755 });
  const env = { ...process.env, HOME: toBashPath(home), ACC_DEMO_DIR: toBashPath(acc), ACC_REFRESH_SOURCE_ONLY: "1" };
  const printed = spawnSync(BASH, ["-c", `source ${shq(REFRESH_SH)} ${SHA_FOR_REPLAY}\nSNAP=${shq(toBashPath(snap))}\nPRE_BASE=pre\nrollback_help\n`], {
    encoding: "utf8",
    timeout: 60000,
    env,
  });
  assert.equal(printed.status, 0, printed.stderr);
  const lines = printed.stdout.split("\n");
  const start = lines.indexOf("     (");
  const end = lines.indexOf("     )", start);
  assert.ok(start > 0 && end > start, "the printed step 1 subshell is found");
  const steps = lines.slice(start, end + 1).join("\n");
  const replay = [
    "timeout() { shift; \"$@\"; }",
    "docker() { echo 0; }",
    "curl() { printf 200; }",
    steps,
    "",
  ].join("\n");
  const r = spawnSync(BASH, ["-c", replay], { encoding: "utf8", timeout: 60000, env });
  assert.equal(r.status, 0, r.stderr + r.stdout);
  const calls = readFileSync(log, "utf8").trim().split("\n");
  // Git Bash reports the spaced HOME under /tmp, so the overlay is matched by its suffix; it must still be ONE argument.
  const overlayArg = /\[[^\]]*\/my home\/acc-hub-https\/compose\.nginx-header\.yaml\]/;
  assert.ok(calls.some((c) => c.startsWith("[-f]") && overlayArg.test(c) && c.includes("[config][-q]")), calls.join("\n"));
  assert.equal(calls.filter((c) => overlayArg.test(c)).length, calls.length, "every compose call carries the overlay as one argument");
  assert.ok(!calls.some((c) => c.includes("[my]")), "the spaced path is never split");
});

test("round 3 item 1 (both scripts): create-site.sh and refresh.sh carry one identical overlay block", () => {
  assert.equal(overlayBlock(REFRESH_SH), overlayBlock(CREATE_SITE_SH));
  assert.equal(overlayBlock(REFRESH_SH), overlayBlock(join(REPO_ROOT, "deploy", "flow-cutover.sh")));
});

// ---- round 4 (Sol): marker must be verified before Compose, mount batch stops at the first failure, journal probe
// writes real bytes, and the rollback compare uses baseline inputs with a fresh nginx dump.

// The one runbook bash block that matches the predicate.
function runbookBlock(predicate, label) {
  const md = readFileSync(RUNBOOK, "utf8");
  const found = [...md.matchAll(/```bash\n([\s\S]*?)```/g)].map((m) => m[1]).filter(predicate);
  assert.equal(found.length, 1, `${label}: expected one runbook block, found ${found.length}`);
  return found[0];
}

// The section 4 mount batch, run as pasted (lines in order) against the helper block and a fake tailscale.
// The first add is "/" (Preview Desk). tsFail: the path whose `off` fails. journalBad: every append fails.
function batchRun(batch, { home, journalBad = false, tsFail = "" }) {
  const dir = envDir();
  const helpers = join(dir, "helpers.sh");
  writeFileSync(helpers, runbookHelperBlock());
  const journalFile = journalBad ? join(dir, "no-such-dir", "journal.txt") : join(dir, "journal.txt");
  if (!journalBad) writeFileSync(journalFile, "");
  const logFile = join(dir, "ts.log");
  const shimDir = mkdtempSync(join(tmpdir(), "hub-https-ts-"));
  writeFileSync(join(shimDir, "tailscale"), [
    "#!/usr/bin/env bash",
    `echo "$*" >> ${shq(logFile)}`,
    `if [ "$1 $2" = "serve status" ]; then echo '{}'; exit 0; fi`,
    'if [ -n "$TS_FAIL" ] && [[ "$*" == *" $TS_FAIL off"* ]]; then exit 1; fi',
    "exit 0",
    "",
  ].join("\n"), { mode: 0o755 });
  const values = ACC_ENTRIES.map(([k, v]) => `export ${k}=${shq(v)}`).join("\n");
  const script = `export PREFLIGHT_OK=1 ACC_JOURNAL=${shq(journalFile)} SNAP_DIR=${shq(toBashPath(dir))}\n${values}\n. ${shq(toBashPath(helpers))}\n${batch}\n`;
  const r = spawnSync(BASH, ["-c", script], {
    encoding: "utf8",
    timeout: 60000,
    env: shimEnv(shimDir, { TS_FAIL: tsFail, HOME: toBashPath(home) }),
  });
  return {
    r,
    log: () => (existsSync(logFile) ? readFileSync(logFile, "utf8") : ""),
  };
}

function homeWithMarker(content = "required\n") {
  const home = spacedHome();
  mkdirSync(join(home, "acc-hub-https"), { recursive: true });
  writeFileSync(join(home, "acc-hub-https", "header-overlay.required"), content);
  return home;
}

test("round 4 item 1: when the marker cannot be written, the apply block does not reach Compose", () => {
  const apply = runbookBlock(
    (b) => b.includes("header-overlay.required") && b.includes("up -d --no-deps frontend"),
    "apply",
  );
  const home = spacedHome();
  // The marker directory is a file, so writing the marker fails.
  writeFileSync(join(home, "acc-hub-https"), "not a directory");
  const dir = envDir();
  const compose = join(dir, "compose.sh");
  const log = join(dir, "compose.log");
  writeFileSync(compose, `#!/usr/bin/env bash\necho "COMPOSE $*" >> ${shq(toBashPath(log))}\n`, { mode: 0o755 });
  const script = `FRAPPE_COMPOSE=(${shq(toBashPath(compose))})\n${apply}\n`;
  spawnSync(BASH, ["-c", script], { encoding: "utf8", timeout: 30000, env: { ...process.env, HOME: toBashPath(home) } });
  assert.equal(existsSync(log) ? readFileSync(log, "utf8") : "", "", "no frontend recreate after a failed marker write");
});

test("round 4 item 1: with a verified marker the apply block recreates the frontend once, with the overlay", () => {
  const apply = runbookBlock(
    (b) => b.includes("header-overlay.required") && b.includes("up -d --no-deps frontend"),
    "apply",
  );
  const home = spacedHome();
  mkdirSync(join(home, "acc-hub-https")); // created by runbook section 3a(b) step 1
  const dir = envDir();
  const compose = join(dir, "compose.sh");
  const log = join(dir, "compose.log");
  writeFileSync(compose, `#!/usr/bin/env bash\necho "COMPOSE $*" >> ${shq(toBashPath(log))}\n`, { mode: 0o755 });
  const script = `FRAPPE_COMPOSE=(${shq(toBashPath(compose))})\n${apply}\n`;
  const r = spawnSync(BASH, ["-c", script], { encoding: "utf8", timeout: 30000, env: { ...process.env, HOME: toBashPath(home) } });
  assert.equal(r.status, 0, r.stderr);
  assert.match(readFileSync(log, "utf8"), /^COMPOSE -f .*compose\.nginx-header\.yaml up -d --no-deps frontend$/m);
  assert.equal(readFileSync(join(home, "acc-hub-https", "header-overlay.required"), "utf8").trim(), "required");
});

test("round 4 item 1: the Serve batch makes no change when the marker is missing", () => {
  const batch = runbookBlock((b) => b.includes('acc_add_mount / "$PREVIEW_DESK_TARGET"'), "mount batch");
  const run = batchRun(batch, { home: spacedHome() });
  assert.equal(run.log(), "", "no tailscale call without a verified header marker");
});

test("round 4 item 2: a journal that takes zero bytes but not a real write fails the preflight (/dev/full reproduction)", () => {
  const preflight = runbookBlock((b) => b.includes("envget()"), "preflight");
  const dir = envDir();
  const envFile = join(dir, "hub-https.env");
  writeFileSync(envFile, [...ACC_ENTRIES, ["SITE_NAME", "demo-clinic.localhost"]].map(([k, v]) => `${k}=${v}`).join("\n") + "\n");
  const snap = join(dir, "snap");
  mkdirSync(snap);
  // /dev/full accepts an empty append and rejects any byte with "no space left". The journal path is pointed at it
  // touch cannot set times on a device, so a stub stands in for it. Windows reports 755 for the 700 directory, so
  // stat answers %a with 700 and passes every other query to the real stat. The test checks the append behaviour only.
  const shim = makeShim();
  writeFileSync(join(shim, "touch"), "#!/usr/bin/env bash\nexit 0\n", { mode: 0o755 });
  writeFileSync(join(shim, "stat"), '#!/usr/bin/env bash\nif [[ "$*" == *"%a"* ]]; then echo 700; else exec /usr/bin/stat "$@"; fi\n', { mode: 0o755 });
  // The stubs are called by absolute path: the PATH entry of a shim is not reliably found by Git Bash.
  const stub = toBashPath(shim);
  const script = preflight
    .replace(/^export ENV_FILE=.*$/m, `export ENV_FILE=${shq(toBashPath(envFile))}`)
    .replace(/^export SNAP_DIR=.*$/m, `export SNAP_DIR=${shq(toBashPath(snap))}`)
    .replace(/^ACC_JOURNAL=.*$/m, "ACC_JOURNAL=/dev/full")
    .replace('touch "$ACC_JOURNAL"', `"${stub}/touch" "$ACC_JOURNAL"`)
    .replace("stat -c %a", `"${stub}/stat" -c %a`)
    + '\necho "PREFLIGHT_OK=$PREFLIGHT_OK"\n';
  const r = spawnSync(BASH, ["-c", script], { encoding: "utf8", cwd: REPO_ROOT, timeout: 60000, env: shimEnv(shim) });
  assert.match(r.stdout, /PREFLIGHT_OK=0/, r.stdout + r.stderr);
});

test("round 4 item 2: after a failed append and a failed undo, the pasted mount batch runs no second add", () => {
  const batch = runbookBlock((b) => b.includes('acc_add_mount / "$PREVIEW_DESK_TARGET"'), "mount batch");
  const run = batchRun(batch, { home: homeWithMarker(), journalBad: true, tsFail: "/" });
  assert.doesNotMatch(run.log(), /--set-path \/azure /, "the batch stops at the first failure");
  assert.doesNotMatch(run.log(), /--set-path \/(handoff|token) /, "no later add runs");
});

test("round 4 item 2: the recovery line prints the validated port and path, not the literal ACC_HTTPS_PORT", () => {
  const h = helperRun("acc_add_mount /new http://127.0.0.1:8102", { badJournal: true, tsFail: "/new" });
  assert.match(h.r.stderr, /STOP: the undo also failed/);
  assert.match(h.r.stderr, /--https=59871 --set-path \/new off/);
  assert.doesNotMatch(h.r.stderr, /ACC_HTTPS_PORT/);
});

test("round 4: the runbook states the baseline snapshot, the marker read-back and the same-HOME requirement", () => {
  const md = readFileSync(RUNBOOK, "utf8");
  assert.match(md, /hub-https\.baseline\.env/);
  assert.match(md, /same operator `HOME`/);
});

// ---- finding 6: rollback compares the nginx dumps byte for byte, and an empty or failed capture fails closed ----

// A proxy location with the /socket.io Host header as a parameter. Only the Host value differs between two dumps;
// the header counts and the identity-header lines are identical.
const SOCKETIO_DUMP = (hostValue) => `server {
  location /socket.io {
    proxy_pass http://127.0.0.1:9;
    proxy_set_header Host ${hostValue};
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header Tailscale-User-Login "";
    proxy_set_header Tailscale-User-Name "";
    proxy_set_header Tailscale-User-Profile-Pic "";
  }
}
`;

test("finding 6: --compare-dumps prints only the verdict and two sha256 hashes, and exits 0 for identical dumps", () => {
  const dir = envDir();
  const a = join(dir, "a.conf");
  const b = join(dir, "b.conf");
  writeFileSync(a, SOCKETIO_DUMP("$host"));
  writeFileSync(b, SOCKETIO_DUMP("$host"));
  const r = runBash([toBashPath(CHECK_SH), "--compare-dumps", toBashPath(a), toBashPath(b)]);
  assert.equal(r.status, 0, r.stderr);
  const lines = r.stdout.trim().split("\n");
  assert.equal(lines.length, 3);
  assert.match(lines[0], /^sha256 baseline: [0-9a-f]{64}$/);
  assert.match(lines[1], /^sha256 rollback: [0-9a-f]{64}$/);
  assert.equal(lines[2], "same");
  assert.doesNotMatch(r.stdout, /proxy_|location|server/);
});

test("finding 6: a /socket.io Host change with identical header counts passes both before checks, compares same as reports, and dumps differ", () => {
  const dir = envDir();
  const base = join(dir, "baseline.conf");
  const rolled = join(dir, "rollback.conf");
  writeFileSync(base, SOCKETIO_DUMP("$host"));
  writeFileSync(rolled, SOCKETIO_DUMP("$http_host"));
  const reportA = parseReport(runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", writeEnv(dir, [["NGINX_LIVE_CONF_FILE", toBashPath(base)]], "a.env")]));
  const reportB = parseReport(runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", writeEnv(dir, [["NGINX_LIVE_CONF_FILE", toBashPath(rolled)]], "b.env")]));
  assert.equal(reportA.checks.nginx_forwarded_for.ok, true);
  assert.equal(reportB.checks.nginx_forwarded_for.ok, true);
  assert.deepEqual(reportA.checks.nginx_forwarded_for.details, reportB.checks.nginx_forwarded_for.details);
  // The report-level compare cannot see this change (the reported counts match), which is the gap this finding named.
  const ra = join(dir, "ra.json");
  const rb = join(dir, "rb.json");
  writeFileSync(ra, JSON.stringify(reportA));
  writeFileSync(rb, JSON.stringify(reportB));
  assert.equal(runBash([toBashPath(CHECK_SH), "--compare", toBashPath(ra), toBashPath(rb)]).stdout.trim(), "same");
  // The dump compare sees it, prints differ, and exits nonzero.
  const d = runBash([toBashPath(CHECK_SH), "--compare-dumps", toBashPath(base), toBashPath(rolled)]);
  assert.equal(d.status, 1);
  assert.equal(d.stdout.trim().split("\n").pop(), "differ");
  assert.doesNotMatch(d.stdout, /proxy_set_header|http_host/);
});

test("finding 6: an empty, missing or unreadable dump makes --compare-dumps fail closed with exit 2 and no verdict", () => {
  const dir = envDir();
  const full = join(dir, "full.conf");
  const empty = join(dir, "empty.conf");
  writeFileSync(full, SOCKETIO_DUMP("$host"));
  writeFileSync(empty, "");
  const cases = [
    [empty, full],
    [full, empty],
    [empty, empty],
    [full, join(dir, "missing.conf")],
  ];
  for (const [x, y] of cases) {
    const r = runBash([toBashPath(CHECK_SH), "--compare-dumps", toBashPath(x), toBashPath(y)]);
    assert.equal(r.status, 2, `status for ${x} vs ${y}`);
    assert.doesNotMatch(r.stdout, /same|differ/);
  }
});

test("finding 6: an empty nginx dump fails the nginx check in both the before and the after phase", () => {
  const dir = envDir();
  const empty = join(dir, "empty.conf");
  writeFileSync(empty, "");
  for (const phase of ["before", "after"]) {
    const r = runBash([toBashPath(CHECK_SH), "--phase", phase, "--env", writeEnv(dir, [["NGINX_LIVE_CONF_FILE", toBashPath(empty)]], `${phase}.env`)]);
    const report = parseReport(r);
    assert.equal(report.checks.nginx_forwarded_for.ok, false, `${phase} phase must fail on an empty dump`);
    assert.equal(r.status, 1);
  }
});

// ---- finding 7 (round 6): captures are structural. A failed or empty capture writes nothing, and the runbook chain
// stops before any dependent step. The tests run the real runbook blocks against a stub `nginx -T`.

const NGINX_GOOD_DUMP = "server {\n" + GOOD_LOCATION("/a", 1) + "}\n";

// Stub for the frontend exec: prints STUB_BODY (if set) and exits STUB_EXIT. Its arguments are ignored.
function makeComposeStub(dir) {
  const stub = join(dir, "compose-stub.sh");
  writeFileSync(stub, '#!/usr/bin/env bash\nif [ -n "${STUB_BODY:-}" ]; then cat "$STUB_BODY"; fi\nexit "${STUB_EXIT:-0}"\n', { mode: 0o755 });
  return toBashPath(stub);
}

function captureRun(args, { body = "", exit = 0 } = {}) {
  const dir = envDir();
  const bodyFile = join(dir, "body.txt");
  writeFileSync(bodyFile, body);
  return spawnSync(BASH, [toBashPath(CHECK_SH), ...args], {
    encoding: "utf8",
    timeout: 60000,
    env: shimEnv(makeShim(), { STUB_BODY: toBashPath(bodyFile), STUB_EXIT: String(exit) }),
  });
}

function tempLeftovers(dir) {
  return readdirSync(dir).filter((f) => f.startsWith(".capture."));
}

// Runs one runbook block as a chain, the same way an operator pastes it: FRAPPE_COMPOSE is the stub, the SNAP_DIR
// is the test directory, and the block runs from the repository root.
function runRunbookChain(block, { snap, envFile, stub, body = "", exit = 0 }) {
  const bodyFile = join(snap, "stub-body.txt");
  writeFileSync(bodyFile, body);
  const script = [
    `FRAPPE_COMPOSE=(bash ${shq(stub)})`,
    `SNAP_DIR=${shq(toBashPath(snap))}`,
    `ENV_FILE=${shq(envFile)}`,
    "SITE_NAME=acc",
    block,
    "",
  ].join("\n");
  return spawnSync(BASH, ["-c", script], {
    encoding: "utf8",
    cwd: REPO_ROOT,
    timeout: 120000,
    env: shimEnv(makeShim(), { STUB_BODY: toBashPath(bodyFile), STUB_EXIT: String(exit) }),
  });
}

test("finding 7: a capture whose command exits 1 but writes matching stdout leaves no dump and no earlier dump", () => {
  const dir = envDir();
  const out = join(dir, "dump.conf");
  writeFileSync(out, "earlier dump\n");
  const r = captureRun(["--capture-dump", toBashPath(out), "--", "bash", makeComposeStub(dir)], { body: NGINX_GOOD_DUMP, exit: 1 });
  assert.equal(r.status, 2, r.stderr);
  assert.equal(existsSync(out), false, "no dump may be left behind");
  assert.deepEqual(tempLeftovers(dir), []);
  assert.equal(r.stdout, "", "a failed capture prints nothing on stdout");
});

test("finding 7: a capture that exits 0 but produces an empty output leaves no dump", () => {
  const dir = envDir();
  const out = join(dir, "dump.conf");
  const r = captureRun(["--capture-dump", toBashPath(out), "--", "bash", makeComposeStub(dir)], { body: "", exit: 0 });
  assert.equal(r.status, 2, r.stderr);
  assert.equal(existsSync(out), false);
  assert.deepEqual(tempLeftovers(dir), []);
});

test("finding 7: the normal success path writes the dump atomically and leaves no temp file", () => {
  const dir = envDir();
  const out = join(dir, "dump.conf");
  const r = captureRun(["--capture-dump", toBashPath(out), "--", "bash", makeComposeStub(dir)], { body: NGINX_GOOD_DUMP, exit: 0 });
  assert.equal(r.status, 0, r.stderr);
  assert.equal(r.stdout.trim(), "capture ok");
  assert.equal(readFileSync(out, "utf8"), NGINX_GOOD_DUMP);
  assert.deepEqual(tempLeftovers(dir), []);
});

test("finding 7: --capture-dump refuses a missing output path or a missing -- command, and writes nothing", () => {
  const dir = envDir();
  const out = join(dir, "dump.conf");
  const noSep = captureRun(["--capture-dump", toBashPath(out), "bash", "x"], { body: NGINX_GOOD_DUMP });
  assert.equal(noSep.status, 2);
  const noCmd = captureRun(["--capture-dump", toBashPath(out), "--"], { body: NGINX_GOOD_DUMP });
  assert.equal(noCmd.status, 2);
  assert.equal(existsSync(out), false);
});

test("finding 7: a failed capture in the section 1 chain stops it: no baseline env, no report, no verification", () => {
  const snap = envDir();
  const envFile = writeEnv(snap, ACC_ENTRIES);
  const stub = makeComposeStub(snap);
  const block = runbookBlock((b) => b.includes("nginx-effective.before.conf") && b.includes("--capture-dump") && !b.includes("rollback"), "baseline chain");
  const r = runRunbookChain(block, { snap, envFile, stub, body: NGINX_GOOD_DUMP, exit: 1 });
  assert.notEqual(r.status, 0);
  assert.equal(existsSync(join(snap, "nginx-effective.before.conf")), false);
  assert.equal(existsSync(join(snap, "hub-https.baseline.env")), false, "the baseline env must not be derived from a failed capture");
  assert.equal(existsSync(join(snap, "check-before.json")), false, "the verification must not run");
});

test("finding 7: an empty successful capture in the section 1 chain also stops it", () => {
  const snap = envDir();
  const envFile = writeEnv(snap, ACC_ENTRIES);
  const stub = makeComposeStub(snap);
  const block = runbookBlock((b) => b.includes("nginx-effective.before.conf") && b.includes("--capture-dump") && !b.includes("rollback"), "baseline chain");
  const r = runRunbookChain(block, { snap, envFile, stub, body: "", exit: 0 });
  assert.notEqual(r.status, 0);
  assert.equal(existsSync(join(snap, "nginx-effective.before.conf")), false);
  assert.equal(existsSync(join(snap, "hub-https.baseline.env")), false);
  assert.equal(existsSync(join(snap, "check-before.json")), false);
});

test("finding 7: the section 1 chain succeeds end to end on a good capture and writes the baseline env and report", () => {
  const snap = envDir();
  const envFile = writeEnv(snap, ACC_ENTRIES);
  const stub = makeComposeStub(snap);
  const block = runbookBlock((b) => b.includes("nginx-effective.before.conf") && b.includes("--capture-dump") && !b.includes("rollback"), "baseline chain");
  const r = runRunbookChain(block, { snap, envFile, stub, body: NGINX_GOOD_DUMP, exit: 0 });
  assert.equal(existsSync(join(snap, "nginx-effective.before.conf")), true, r.stderr);
  assert.equal(readFileSync(join(snap, "nginx-effective.before.conf"), "utf8"), NGINX_GOOD_DUMP);
  assert.match(readFileSync(join(snap, "hub-https.baseline.env"), "utf8"), /^NGINX_LIVE_CONF_FILE=/m);
  assert.equal(existsSync(join(snap, "check-before.json")), true, r.stderr);
});

test("finding 7: rollback R3 with a byte-different fresh dump stops at the dump compare (differ) and prints no dump contents", () => {
  const snap = envDir();
  const envFile = writeEnv(snap, ACC_ENTRIES);
  const stub = makeComposeStub(snap);
  const baseline = runbookBlock((b) => b.includes("nginx-effective.before.conf") && b.includes("--capture-dump") && !b.includes("rollback"), "baseline chain");
  const ok = runRunbookChain(baseline, { snap, envFile, stub, body: NGINX_GOOD_DUMP, exit: 0 });
  assert.equal(existsSync(join(snap, "check-before.json")), true, ok.stderr);
  const rollback = runbookBlock((b) => b.includes("nginx-effective.rollback.conf") && b.includes("hub-https.rollback.env"), "rollback chain");
  // Same report inputs, but the live dump differs in the /socket.io Host value only (identical header counts).
  const changed = NGINX_GOOD_DUMP.replace("proxy_pass http://127.0.0.1:1;", "proxy_pass http://127.0.0.1:1;\n    proxy_set_header Host $http_host;");
  const r = runRunbookChain(rollback, { snap, envFile, stub, body: changed, exit: 0 });
  assert.notEqual(r.status, 0);
  assert.equal(readFileSync(join(snap, "nginx-effective.rollback.conf"), "utf8"), changed);
  assert.doesNotMatch(r.stdout, /proxy_|Host/);
  assert.match(r.stdout, /^differ$/m, "the dump compare reached and reported differ");
  assert.doesNotMatch(r.stdout, /^same$/m);
  assert.equal(existsSync(join(snap, "hub-https.rollback.env")), false, "nothing after the dump compare may run");
  assert.equal(existsSync(join(snap, "check-rollback.json")), false, "the report verification must not run");
});

test("finding 7: rollback R3 with an identical fresh dump reaches the dump compare, which prints same", () => {
  const snap = envDir();
  const envFile = writeEnv(snap, ACC_ENTRIES);
  const stub = makeComposeStub(snap);
  const baseline = runbookBlock((b) => b.includes("nginx-effective.before.conf") && b.includes("--capture-dump") && !b.includes("rollback"), "baseline chain");
  runRunbookChain(baseline, { snap, envFile, stub, body: NGINX_GOOD_DUMP, exit: 0 });
  const rollback = runbookBlock((b) => b.includes("nginx-effective.rollback.conf") && b.includes("hub-https.rollback.env"), "rollback chain");
  const r = runRunbookChain(rollback, { snap, envFile, stub, body: NGINX_GOOD_DUMP, exit: 0 });
  // The chain may still stop later in this test environment (the before-phase report needs live services); the
  // dump verdict is what this test pins, and it is printed before anything else can stop the chain.
  assert.match(r.stdout, /^same$/m);
  assert.doesNotMatch(r.stdout, /^differ$/m);
});

test("finding 7: the runbook has no print-then-false guard and no capture written with a bare redirect", () => {
  const md = readFileSync(RUNBOOK, "utf8");
  assert.doesNotMatch(md, /;\s*false;/, "no `false` guard may follow a STOP echo");
  assert.doesNotMatch(md, /nginx -T\s*>/, "nginx -T output goes only through --capture-dump");
  assert.doesNotMatch(md, /(exec -T|tailscale (serve|funnel) status)[^\n|&]*>\s*"\$SNAP_DIR\//, "no snapshot is written by a bare redirect");
});

test("finding 7: every multi-line runbook block that captures is one && chain (each line but the last continues it)", () => {
  const md = readFileSync(RUNBOOK, "utf8");
  const blocks = [...md.matchAll(/```bash\n([\s\S]*?)```/g)].map((m) => m[1]).filter((b) => b.includes("--capture-dump") && !b.includes("|| true"));
  assert.ok(blocks.length >= 5, `expected the capture chains, found ${blocks.length}`);
  for (const block of blocks) {
    const lines = block.split("\n").map((l) => l.replace(/\s+#\s.*$/, "").trim()).filter((l) => l && !l.startsWith("#"));
    for (const line of lines.slice(0, -1)) {
      assert.match(line, /(&&|\|\|)$/, `a chained capture block has an unchained line: ${line.slice(0, 80)}`);
    }
  }
});

test("finding 7: the operator text uses different for the report compare and differ for the dump compare, and says what to do on differ", () => {
  const md = readFileSync(RUNBOOK, "utf8");
  assert.match(md, /prints `same` or `different`/);
  assert.match(md, /prints `same` or `differ`/);
  assert.match(md, /keep the rollback open/);
  assert.match(md, /Recapture with the same invocation and environment/);
  assert.match(md, /escalate the persistent mismatch to the owner/);
  assert.match(md, /byte-exact gate does not change/);
});

// ---- P-323: the recapture after a dump that differs --------------------------------------------------

test("P-323: the recapture block keeps the first rollback dump, and a second run changes nothing", () => {
  const snap = envDir();
  const envFile = writeEnv(snap, ACC_ENTRIES);
  const stub = makeComposeStub(snap);
  const block = runbookBlock((b) => b.includes("nginx-effective.rollback.first.conf"), "recapture chain");
  const read = (name) => readFileSync(join(snap, name), "utf8");
  const firstDump = NGINX_GOOD_DUMP.replace("server {", "server { # first");
  writeFileSync(join(snap, "nginx-effective.before.conf"), NGINX_GOOD_DUMP);
  writeFileSync(join(snap, "nginx-effective.rollback.conf"), firstDump);
  const once = runRunbookChain(block, { snap, envFile, stub, body: NGINX_GOOD_DUMP });
  assert.equal(once.status, 0, once.stderr);
  assert.match(once.stdout, /^same$/m);
  assert.equal(read("nginx-effective.rollback.first.conf"), firstDump);
  assert.equal(read("nginx-effective.rollback.conf"), NGINX_GOOD_DUMP);
  const twice = runRunbookChain(block, { snap, envFile, stub, body: NGINX_GOOD_DUMP.replace("server {", "server { # third") });
  assert.notEqual(twice.status, 0);
  assert.doesNotMatch(twice.stdout, /^(same|differ|capture ok)$/m, "the chain stops at its first line");
  assert.equal(read("nginx-effective.rollback.first.conf"), firstDump, "the first dump is never overwritten");
  assert.equal(read("nginx-effective.rollback.conf"), NGINX_GOOD_DUMP);
});

test("P-323: after a failed recapture block R3 still runs from the top, and the first dump stays", () => {
  const snap = envDir();
  const envFile = writeEnv(snap, ACC_ENTRIES);
  const stub = makeComposeStub(snap);
  const block = runbookBlock((b) => b.includes("nginx-effective.rollback.first.conf"), "recapture chain");
  const firstDump = NGINX_GOOD_DUMP.replace("server {", "server { # first");
  writeFileSync(join(snap, "nginx-effective.before.conf"), NGINX_GOOD_DUMP);
  writeFileSync(join(snap, "nginx-effective.rollback.conf"), firstDump);
  const failed = runRunbookChain(block, { snap, envFile, stub, exit: 1 }); // the frontend is still starting
  assert.notEqual(failed.status, 0);
  const r3 = runbookBlock((b) => b.includes("nginx-effective.rollback.conf") && b.includes("hub-https.rollback.env"), "rollback chain");
  const again = runRunbookChain(r3, { snap, envFile, stub, body: NGINX_GOOD_DUMP });
  assert.match(again.stdout, /^same$/m);
  assert.equal(readFileSync(join(snap, "nginx-effective.rollback.first.conf"), "utf8"), firstDump);
  assert.match(readFileSync(RUNBOOK, "utf8"), /run block R3 again from the top; the first dump is already safe/);
});

// ---- worker mounts: each target carries exactly the one worker route its mount may reach ---------------

const TOKEN_ROUTE = "/azure-haven/api/call-token";

function printKey(key, value) {
  const env = writeEnv(envDir(), [[key, value]]);
  return runBash([toBashPath(CHECK_SH), "--env", env, "--print-key", key]);
}

test("the worker mounts and targets as the runbook gives them are accepted", () => {
  for (const [key, value] of [
    ["WORKER_HANDOFF_PATH", "/acc-worker/handoff"],
    ["WORKER_HANDOFF_TARGET", "http://127.0.0.1:8103/handoff"],
    ["WORKER_TOKEN_PATH", TOKEN_ROUTE],
    ["WORKER_TOKEN_TARGET", `http://127.0.0.1:8103${TOKEN_ROUTE}`],
    ["WORKER_TOKEN_TARGET", `http://localhost:8103${TOKEN_ROUTE}`],
  ]) {
    const r = printKey(key, value);
    assert.equal(r.status, 0, `${key}=${value}: ${r.stderr}`);
    assert.equal(r.stdout, `${value}\n`);
  }
});

const REFUSED_WORKER_VALUES = [
  // /acc-worker alone would forward every route of the listener, the website's call-token route included.
  ["WORKER_HANDOFF_PATH", "/acc-worker"],
  ["WORKER_HANDOFF_PATH", "/acc-worker/handoff/"],
  ["WORKER_HANDOFF_PATH", "/acc-worker/otherhandoff"],
  ["WORKER_HANDOFF_TARGET", "http://127.0.0.1:8103"],
  ["WORKER_HANDOFF_TARGET", "http://127.0.0.1:8103/"],
  ["WORKER_HANDOFF_TARGET", "http://127.0.0.1:8103/handoff/"],
  ["WORKER_HANDOFF_TARGET", "http://127.0.0.1:8103//handoff"],
  ["WORKER_HANDOFF_TARGET", `http://127.0.0.1:8103${TOKEN_ROUTE}`],
  ["WORKER_TOKEN_TARGET", "http://127.0.0.1:8105"],
  ["WORKER_TOKEN_TARGET", "http://127.0.0.1:8105/"],
  ["WORKER_TOKEN_TARGET", `http://127.0.0.1:8105${TOKEN_ROUTE}/`],
  ["WORKER_TOKEN_TARGET", `http://127.0.0.1:8105/${TOKEN_ROUTE}`],
  ["WORKER_TOKEN_TARGET", "http://127.0.0.1:8105/azure-haven/api"],
  ["WORKER_TOKEN_TARGET", `http://127.0.0.1:8105/x${TOKEN_ROUTE}`],
  ["WORKER_TOKEN_TARGET", `http://127.0.0.1:8105${TOKEN_ROUTE}?x=1`],
  ["WORKER_TOKEN_TARGET", "http://127.0.0.1:8105/handoff"],
  ["WORKER_TOKEN_TARGET", `http://public.example.test:8105${TOKEN_ROUTE}`],
  ["WORKER_TOKEN_TARGET", `http://127.0.0.1:99999${TOKEN_ROUTE}`],
  ["PREVIEW_DESK_TARGET", "http://127.0.0.1:8101/handoff"],
  ["AZURE_HAVEN_TARGET", `http://127.0.0.1:8102${TOKEN_ROUTE}`],
];

test("a worker mount or target with any other path is refused, without echoing it", () => {
  for (const [key, value] of REFUSED_WORKER_VALUES) {
    const r = printKey(key, value);
    assert.equal(r.status, 2, `${key}=${value} must be refused`);
    assert.equal(r.stdout, "");
    assert.ok(!r.stderr.includes(value), "the refused value is not echoed");
  }
});

test("acc_plan fails on the same wrong worker values", () => {
  const dir = envDir();
  const planWith = (key, value, name) => checkBefore(writeEnv(dir, SERVE_ENTRIES.map(([k, v]) => (k === key ? [k, value] : [k, v])), name)).checks.acc_plan.details;
  assert.equal(planWith("WORKER_HANDOFF_PATH", "/acc-worker", "wide.env").mount_paths_valid, false);
  assert.equal(planWith("WORKER_HANDOFF_TARGET", "http://127.0.0.1:8103", "bare-handoff.env").targets_loopback, false);
  assert.equal(planWith("WORKER_TOKEN_TARGET", "http://127.0.0.1:8105", "bare-token.env").targets_loopback, false);
  assert.equal(planWith("WORKER_TOKEN_TARGET", `http://127.0.0.1:8105${TOKEN_ROUTE}/`, "slash-token.env").targets_loopback, false);
  const good = planWith("NO_SUCH_KEY", "", "good.env");
  assert.equal(good.mount_paths_valid, true);
  assert.equal(good.targets_loopback, true);
});

test("the port of a worker target with a path is still read, and a bad one is refused", () => {
  const env = writeEnv(envDir(), WORKER_ENTRIES);
  const listeners = checkBefore(env, makeShim({ ss: LOOPBACK_LISTING })).checks.listeners.details;
  assert.equal(listeners.worker_1_loopback_only, true);
  assert.equal(listeners.worker_2_loopback_only, true);
  const bad = writeEnv(envDir(), [["WORKER_TOKEN_TARGET", `http://127.0.0.1:99999${TOKEN_ROUTE}`]]);
  const r = runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", bad]);
  assert.equal(r.status, 2);
  assert.match(r.stderr, /WORKER_TOKEN_TARGET has an invalid port/);
});

test("the add helper takes a target path only when it is the worker route of that mount", () => {
  for (const [path, target] of [
    ["/acc-worker/handoff", "http://127.0.0.1:8103/handoff"],
    [TOKEN_ROUTE, `http://127.0.0.1:8103${TOKEN_ROUTE}`],
    ["/acc-probe-1a2b", `http://127.0.0.1:8109${TOKEN_ROUTE}`], // the runbook's own path probe (3a(a))
  ]) {
    const h = helperRun(`acc_add_mount ${path} ${target}`);
    assert.equal(h.r.status, 0, h.r.stderr);
    assert.ok(h.log().includes(`--set-path ${path} ${target}\n`), h.log());
  }
  for (const [path, target] of [
    ["/acc-worker", "http://127.0.0.1:8103/handoff"],
    ["/acc-worker/handoff", "http://127.0.0.1:8103"],
    ["/acc-worker/handoff", `http://127.0.0.1:8103${TOKEN_ROUTE}`],
    ["/acc-worker/handoff", "http://127.0.0.1:8103/handoff/"],
    ["/ok", "http://127.0.0.1:8103/other"],
    ["/ok", "http://127.0.0.1:8103//"],
    [TOKEN_ROUTE, `http://127.0.0.1:8103${TOKEN_ROUTE}/`],
    [TOKEN_ROUTE, "http://127.0.0.1:8103"],
    [TOKEN_ROUTE, `http://public.example.test:8103${TOKEN_ROUTE}`],
  ]) {
    const h = helperRun(`acc_add_mount ${path} ${target}`);
    assert.notEqual(h.r.status, 0, `${path} ${target} must be refused`);
    assert.equal(h.log(), "", `${path} ${target} must never reach tailscale`);
  }
});
