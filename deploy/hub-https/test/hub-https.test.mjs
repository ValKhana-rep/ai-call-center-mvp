// Hermetic tests for deploy/hub-https: argument handling for secure-context.mjs (including the route gate, with an
// injected fake browser), the runbook's own blocks and text, and the argument,
// env-file, port, Serve, listener, nginx, service and report behaviour of check.sh. No network, no browser, no real
// Tailscale. check.sh runs against a fake `tailscale` and a fake `ss` placed first on PATH; they return fixtures.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync, existsSync, readdirSync, renameSync, rmSync } from "node:fs";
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

// Fake `tailscale` and fake `ss` (prints the fixture listing, or fails). Both live in one directory placed first on
// PATH. check.sh must never call tailscale: every call is logged in tailscale.log and refused, and the tests check that
// the log is empty. The owner's root block is the only place with Serve commands (RUNBOOK.md section 0c).
function makeShim({ ss = "", ssFail = false } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "hub-https-shim-"));
  const ssFile = join(dir, "ss.txt");
  writeFileSync(ssFile, ss);
  const tailscaleBody = `#!/usr/bin/env bash\necho "$*" >> ${shq(join(dir, "tailscale.log"))}\nexit 1\n`;
  writeFileSync(join(dir, "tailscale"), tailscaleBody, { mode: 0o755 });
  const ssBody = ssFail ? "#!/usr/bin/env bash\nexit 1\n" : `#!/usr/bin/env bash\ncat ${shq(ssFile)}\n`;
  writeFileSync(join(dir, "ss"), ssBody, { mode: 0o755 });
  return dir;
}

function tailscaleCalls(shimDir) {
  const file = join(shimDir, "tailscale.log");
  return existsSync(file) ? readFileSync(file, "utf8").split("\n").filter(Boolean) : [];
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

const ACC_ENTRIES = [
  ["HUB_TAILNET_NAME", "localhost"],
  ["ACC_HTTPS_PORT", "59871"],
  ["ACC_HTTPS_ORIGIN", "https://localhost:59871"],
  ["PREVIEW_DESK_TARGET", "http://127.0.0.1:8101"],
  ["AZURE_HAVEN_PATH", "/azure"],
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

test("check.sh never calls tailscale (before and after), is read-only, and never sources the env file", () => {
  const script = readFileSync(CHECK_SH, "utf8");
  const code = script.split("\n").filter((l) => !/^\s*#/.test(l)).join("\n");
  assert.doesNotMatch(code, /(?<![-\w])tailscale(?![-\w])/); // code lines only; the header names are tailscale-user-*
  for (const phase of ["before", "after"]) {
    const shim = makeShim();
    runBash([toBashPath(CHECK_SH), "--phase", phase, "--env", writeEnv(envDir(), ACC_ENTRIES)], { shimDir: shim });
    assert.deepEqual(tailscaleCalls(shim), [], `no tailscale call in the ${phase} phase`);
  }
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
  const good = writeEnv(dir, [["AZURE_HAVEN_PATH", "/azure"]], "good.env");
  const ok1 = runBash([toBashPath(CHECK_SH), "--env", good, "--print-key", "AZURE_HAVEN_PATH"]);
  assert.equal(ok1.stdout, "/azure\n");
});

// ---- finding 2: the nginx source is the template, snapshotted and mounted, and verified before app mounts --

test("finding 2: the runbook snapshots and mounts the real nginx template, not the rendered file", () => {
  const runbook = readFileSync(RUNBOOK, "utf8");
  assert.match(runbook, /--capture-dump "\$SNAP_DIR\/nginx-template\.before\.conf" -- "\$\{FRAPPE_COMPOSE\[@\]\}" exec -T frontend cat \/templates\/nginx\/frappe\.conf\.template/);
  assert.match(runbook, /- \$\{HOME\}\/acc-hub-https\/nginx\/frappe\.conf\.template:\/templates\/nginx\/frappe\.conf\.template:ro/);
  assert.match(runbook, /HDR_ARGS=\(-f "\$HDR_OVERLAY"\) && HDR_OK=1/);
  assert.match(runbook, /plain restart does not add a mount/);
  // The restore goes to the same source, never to the default.conf file the earlier draft used.
  assert.doesNotMatch(runbook, /default\.conf/);
  assert.match(runbook, /cp "\$SNAP_DIR\/nginx-template\.before\.conf" "\$HOME\/acc-hub-https\/nginx\/frappe\.conf\.template"/);
});

test("finding 2: the nginx dump is verified (header gate) before the first application mount", () => {
  const runbook = readFileSync(RUNBOOK, "utf8");
  const snapshot = runbook.indexOf("nginx-template.before.conf");
  const recreate = runbook.indexOf('HDR_ARGS=(-f "$HDR_OVERLAY") && HDR_OK=1');
  const dump = runbook.indexOf('--capture-dump "$NGINX_LIVE_CONF_FILE"', recreate);
  const gate = runbook.indexOf("**(d) Header gate");
  const firstAppMount = { index: runbook.indexOf("**Owner, root: apply.**") };
  assert.ok(snapshot > 0 && dump > 0 && recreate > 0 && gate > 0, "every step must exist");
  assert.ok(firstAppMount.index > 0, "the owner's apply step must exist");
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
    ["SECURE_CONTEXT_WEBSITE_URL", "https://localhost:59871/azure/"],
  ]), "desk-route.env");
  const report = checkAfter(env, makeShim());
  assert.equal(report.checks.secure_context_browser.ok, false);
  assert.equal(report.checks.secure_context_browser.details.desk.ran, false, "the Desk URL has no trailing slash, so no browser run");
  assert.equal(report.checks.secure_context_browser.details.desk.route_matches_config, false);
  assert.equal(report.checks.secure_context_browser.details.website.ran, true, "the website URL matches its route");
});

test("finding 5: a website URL without the trailing slash does not match the planned route and never runs", () => {
  const dir = envDir();
  const env = writeEnv(dir, ACC_ENTRIES.concat([
    ["SECURE_CONTEXT_DESK_URL", "https://localhost:59871/"],
    ["SECURE_CONTEXT_WEBSITE_URL", "https://localhost:59871/azure"],
  ]), "web-route.env");
  const report = checkAfter(env, makeShim());
  assert.equal(report.checks.secure_context_browser.ok, false);
  assert.equal(report.checks.secure_context_browser.details.website.ran, false);
  assert.equal(report.checks.secure_context_browser.details.desk.ran, true);
});

test("the website route is the connected copy's mount path with a trailing slash, and nothing else", () => {
  const dir = envDir();
  const env = writeEnv(dir, ACC_ENTRIES.concat([
    ["SECURE_CONTEXT_DESK_URL", "https://localhost:59871/"],
    ["SECURE_CONTEXT_WEBSITE_URL", "https://localhost:59871/azure/"],
  ]), "web-exact.env");
  const report = checkAfter(env, makeShim());
  assert.equal(report.checks.secure_context_browser.details.website.ran, true, "the planned website route runs");
});

test("AZURE_HAVEN_TARGET is no longer a setting: its mount is gone, so an env file that sets it is refused", () => {
  const env = writeEnv(envDir(), [["AZURE_HAVEN_TARGET", "http://127.0.0.1:8102"]], "old-azure.env");
  const r = runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", env]);
  assert.equal(r.status, 2);
  assert.equal(r.stdout, "");
  assert.ok(!r.stderr.includes("8102"), "the value is not echoed");
});

test("no document or template still carries an AZURE_HAVEN_TARGET mount", () => {
  for (const file of [join(HERE, "..", "RUNBOOK.md"), join(HERE, "..", "hub-https.env.example"), CHECK_SH]) {
    assert.doesNotMatch(readFileSync(file, "utf8"), /AZURE_HAVEN_TARGET/, file);
  }
});

test("the runbook says it covers one stack, does not claim that every step runs with sudo, and names the worker prerequisites", () => {
  const runbook = readFileSync(RUNBOOK, "utf8");
  assert.match(runbook, /covers ONE stack, the Preview stack/);
  assert.doesNotMatch(runbook, /runs every step below with sudo/);
  assert.doesNotMatch(runbook, /sudo tailscale set/);
  assert.match(runbook, /\*\*`GUEST_TOKEN_ENABLED=false` for this step\*\*/);
  assert.match(runbook, /WREN_DEMO_PORT/);
});

test("the final runbook section lists the real-address steps in their fixed order, after acceptance", () => {
  const runbook = readFileSync(RUNBOOK, "utf8");
  const section = runbook.slice(runbook.indexOf("\n## 9. Real visitor addresses"));
  const marks = ["1. **Service account: HTTPS accepted.**", "2. **Service account: close the tailnet publish", "3. **Service account: only then trust the header.**", "4. **Owner, from two devices", "5. **Service account: enforce", "6. **Service account: rollback, in reverse order.**"];
  let at = -1;
  for (const mark of marks) {
    const found = section.indexOf(mark);
    assert.ok(found > at, `${mark} must follow the previous step`);
    at = found;
  }
  assert.ok(runbook.indexOf("\n## 9. Real visitor addresses") > runbook.indexOf("\n## 6. After-check"));
  assert.match(section, /ports: !override/);
});

// ---- fix round 2 (review): text checks on the runbook sections the reviewers found wrong ----------------------

// The owner's root block as the runbook has it, fence included (section 0c).
function extractRootBlock() {
  const text = readFileSync(RUNBOOK, "utf8");
  const at = text.indexOf("# OWNER ROOT BLOCK.");
  assert.ok(at >= 0, "the runbook has the owner's root block");
  const start = text.lastIndexOf("```bash\n", at);
  const end = text.indexOf("\n```", at) + "\n```".length;
  return text.slice(start, end);
}

function runbookSection(text, from, to) {
  const start = text.indexOf(from);
  assert.ok(start >= 0, `missing heading ${from}`);
  const end = to ? text.indexOf(to, start + from.length) : text.length;
  assert.ok(end > start, `missing end ${to}`);
  return text.slice(start, end);
}

test("the runbook has no sudo, no operator setting and no getfacl or setfacl, and no service account command reaches tailscaled", () => {
  const full = readFileSync(RUNBOOK, "utf8");
  assert.doesNotMatch(full, /\bsudo\b/);
  assert.doesNotMatch(full, /--operator|getfacl|setfacl|OperatorUser/);
  const block = extractRootBlock();
  const outside = full.replace(block, "");
  const command = /(^|[\s|;&(`$])tailscale (serve|set|funnel|version|status|up|down|debug|logout|reset)\b/m;
  const hit = outside.match(command);
  assert.equal(hit, null, "a tailscale command outside the owner's root block");
  assert.ok(block.includes("tailscale serve status --json"), "the root block is the place for it");
});

test("B1: the runbook no longer claims that a refused serve status proves the right is withdrawn, or that reading is forbidden", () => {
  const runbook = readFileSync(RUNBOOK, "utf8");
  assert.doesNotMatch(runbook, /refused again/);
  assert.doesNotMatch(runbook, /no right to read/);
});

test("B2: section 1 and section 7 build FRAPPE_COMPOSE from 0b(c), not from README section 3", () => {
  const runbook = readFileSync(RUNBOOK, "utf8");
  const section1 = runbookSection(runbook, "## 1. Before-snapshot", "## 2. Prerequisite");
  const section7 = runbookSection(runbook, "## 7. ROLLBACK", "## 8. Files");
  for (const section of [section1, section7]) {
    assert.doesNotMatch(section, /§3|section 3\b/);
  }
  assert.match(section1, /built as in 0b\(c\)/);
});

test("B2: block R2 runs in a new shell of the same service account, gets the variables back from 0a, and leaves section 1 out", () => {
  const runbook = readFileSync(RUNBOOK, "utf8");
  const section7 = runbookSection(runbook, "## 7. ROLLBACK", "## 8. Files");
  const r2 = runbookSection(section7, "**Block R2:", "**Block R3:");
  assert.match(r2, /new shell of the service account/);
  assert.match(r2, /run section 0a again/);
  assert.match(r2, /Do not repeat section 1/);
  assert.match(r2, /ENV_FILE/);
  assert.match(r2, /SNAP_DIR/);
});

test("section 4 reads the header marker in the service account step, and the apply is the owner's root block", () => {
  const runbook = readFileSync(RUNBOOK, "utf8");
  const section4 = runbookSection(runbook, "## 4. Add the Serve handlers", "## 5. Live-only");
  assert.match(section4, /header-overlay\.required/);
  assert.ok(section4.indexOf("**Service account: the gates.**") < section4.indexOf("**Owner, root: apply.**"));
  assert.match(section4, /MODE=apply/);
});

test("every numbered step of sections 1, 4, 6 and 9 says whether the owner or the service account runs it", () => {
  const runbook = readFileSync(RUNBOOK, "utf8");
  for (const [from, to] of [["## 1. Before-snapshot", "## 2. Prerequisite"], ["## 4. Add the Serve handlers", "## 5. Live-only"], ["## 6. After-check", "## 7. ROLLBACK"], ["## 9. Real visitor addresses", null]]) {
    const section = runbookSection(runbook, from, to);
    const steps = section.split("\n").filter((l) => /^\d+\. /.test(l));
    assert.ok(steps.length >= 2, `${from} has numbered steps`);
    for (const step of steps) {
      assert.match(step.slice(0, 120), /Owner|Service account|service account/, `${from}: ${step.slice(0, 80)}`);
    }
  }
});

test("B3: the socketio_port command stands after section 4 and inside section 5, not in 0b", () => {
  const runbook = readFileSync(RUNBOOK, "utf8");
  const at = runbook.indexOf("set-config -p socketio_port");
  assert.ok(at > runbook.indexOf("## 4. Add the Serve handlers"), "after section 4");
  assert.ok(at > runbook.indexOf("## 5. Live-only Hub settings"), "inside section 5 or later");
  assert.ok(at < runbook.indexOf("## 6. After-check"), "before section 6");
  const b = runbookSection(runbook, "## 0b. Prerequisites", "## 1. Before-snapshot");
  assert.doesNotMatch(b, /set-config/);
});

test("B4/B5: the loopback file is in the wrapper and the array, the render check is in 0b(a), and section 9 has a hard stop before step 3", () => {
  const runbook = readFileSync(RUNBOOK, "utf8");
  const a = runbookSection(runbook, "**(a) The frontend also publishes on loopback", "**(b) Who runs");
  assert.match(a, /stack's own wrapper/);
  assert.match(a, /config --format json/);
  const section9 = runbookSection(runbook, "## 9. Real visitor addresses", null);
  const hard = section9.indexOf("Hard stop before step 3");
  const trust = section9.indexOf("3. **Service account: only then trust the header.**");
  assert.ok(hard > 0 && trust > hard, "the hard stop is in step 2, before step 3");
  assert.ok(section9.indexOf("config --format json") < section9.indexOf("3. **Service account: only then trust the header.**"), "render check before step 3");
  assert.ok(section9.indexOf("port frontend 8080") < trust, "running-publish check before step 3");
  assert.doesNotMatch(section9, /environment:\n\s+UPSTREAM/);
});

test("B4: section 9 rollback keeps the loopback file while ACC mounts exist, and section 7 removes it only after the mounts", () => {
  const runbook = readFileSync(RUNBOOK, "utf8");
  const section9 = runbookSection(runbook, "## 9. Real visitor addresses", null);
  assert.match(section9, /stays in the wrapper's list and in `FRAPPE_COMPOSE`/);
  const section7 = runbookSection(runbook, "## 7. ROLLBACK", "## 8. Files");
  const r2 = runbookSection(section7, "**Block R2:", "**Block R3:");
  assert.ok(r2.indexOf("Part 2, the loopback file") > r2.indexOf("Part 1"), "the loopback file is removed after the header part");
  assert.match(section7, /Block R1[\s\S]*first/);
});

test("P7/P8: the runbook says refresh.sh is Demo-only and names no fixed environment file for section 9", () => {
  const runbook = readFileSync(RUNBOOK, "utf8");
  const s5 = runbookSection(runbook, "## 5. Live-only Hub settings", "## 6. After-check");
  assert.match(s5, /`refresh.sh` acts on the Demo stack only/);
  const s9 = runbookSection(runbook, "## 9. Real visitor addresses", null);
  assert.doesNotMatch(s9, /deploy\/compose\/\.env/);
  assert.doesNotMatch(s9, /ACC_FRONTEND_URL=/); // the setting is not used; the sentence that says so is allowed
  const b = runbookSection(runbook, "## 0b. Prerequisites", "## 1. Before-snapshot");
  assert.match(b, /environment_file/);
});

test("P5/P6: README section 12 names the default network as <project>_default and does not say frappe_default is picked", () => {
  const readme = readFileSync(join(HERE, "..", "..", "README.md"), "utf8");
  const section = readme.slice(readme.indexOf("\n## 12. Voice worker"), readme.indexOf("\n## 13. "));
  assert.match(section, /as `<project>_default`/);
  assert.doesNotMatch(section, /picks `frappe_default`/);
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

// ---- the ACC mount map: exact paths and targets, no extras, exact hostname ----------------------------

// ---- the secure-context URLs: both surfaces, on their planned routes ----------------------------------

test("check.sh runs secure-context for BOTH the Desk URL and the connected website URL on their routes", () => {
  const dir = envDir();
  const env = writeEnv(dir, ACC_ENTRIES.concat([
    ["SECURE_CONTEXT_DESK_URL", "https://localhost:59871/"],
    ["SECURE_CONTEXT_WEBSITE_URL", "https://localhost:59871/azure/"],
  ]), "sc.env");
  const report = checkAfter(env, makeShim());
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

test("round 3 item 3: a leading-zero port such as 08443 is refused by check.sh and --print-key", () => {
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

// ---- round 4 (Sol): marker must be verified before Compose, and the rollback compare uses baseline inputs with a
// fresh nginx dump.

// The one runbook bash block that matches the predicate.
function runbookBlock(predicate, label) {
  const md = readFileSync(RUNBOOK, "utf8");
  const found = [...md.matchAll(/```bash\n([\s\S]*?)```/g)].map((m) => m[1]).filter(predicate);
  assert.equal(found.length, 1, `${label}: expected one runbook block, found ${found.length}`);
  return found[0];
}

test("round 4 item 1: when the marker cannot be written, the apply block does not reach Compose", () => {
  const apply = runbookBlock(
    (b) => b.includes("header-overlay.required") && b.includes("--force-recreate frontend"),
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
    (b) => b.includes("header-overlay.required") && b.includes("--force-recreate frontend"),
    "apply",
  );
  const home = spacedHome();
  mkdirSync(join(home, "acc-hub-https")); // created by runbook section 3a(b) step 1
  writeFileSync(join(home, "acc-hub-https", "compose.nginx-header.yaml"), "services: {}\n"); // written in step 3
  const dir = envDir();
  const compose = join(dir, "compose.sh");
  const log = join(dir, "compose.log");
  writeFileSync(compose, `#!/usr/bin/env bash\necho "COMPOSE $*" >> ${shq(toBashPath(log))}\n`, { mode: 0o755 });
  const script = `FRAPPE_COMPOSE=(${shq(toBashPath(compose))})\n${apply}\n`;
  const r = spawnSync(BASH, ["-c", script], { encoding: "utf8", timeout: 30000, env: { ...process.env, HOME: toBashPath(home) } });
  assert.equal(r.status, 0, r.stderr);
  assert.match(readFileSync(log, "utf8"), /^COMPOSE -f .*compose\.nginx-header\.yaml up -d --no-deps --force-recreate frontend$/m);
  assert.equal(readFileSync(join(home, "acc-hub-https", "header-overlay.required"), "utf8").trim(), "required");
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


// ---- round 4 ----------------------------------------------------------------------------------------
function sectionOf(text, heading) {
  const at = text.indexOf(heading);
  assert.ok(at >= 0, `missing ${heading}`);
  return text.slice(at, text.indexOf("\n## ", at + 1) > 0 ? text.indexOf("\n## ", at + 1) : text.length);
}
function codeBlocks(text) {
  return [...text.matchAll(/```bash\n([\s\S]*?)```/g)].map((m) => m[1]);
}

test("B3: section 0a, run alone with a valid env file, sets every variable that the later service-account steps use", () => {
  const home = envDir();
  mkdirSync(join(home, "acc-hub-https"), { recursive: true });
  const entries = [...ACC_ENTRIES, ["SITE_NAME", "acc.test"], ["NGINX_LIVE_CONF_FILE", "/var/tmp/nginx-effective.conf"]];
  writeFileSync(join(home, "acc-hub-https", "hub-https.env"), entries.map(([k, v]) => `${k}=${v}`).join("\n") + "\n");
  const block = codeBlocks(sectionOf(readFileSync(RUNBOOK, "utf8"), "## 0a."))[0];
  const check = [
    `for v in HUB_TAILNET_NAME ACC_HTTPS_PORT ACC_HTTPS_ORIGIN SITE_NAME PREVIEW_DESK_TARGET WORKER_HANDOFF_PATH WORKER_HANDOFF_TARGET WORKER_TOKEN_PATH WORKER_TOKEN_TARGET AZURE_HAVEN_PATH NGINX_LIVE_CONF_FILE ENV_FILE SNAP_DIR; do`,
    `  [ -n "\${!v:-}" ] || echo "UNSET $v"`,
    "done",
    "echo checked",
  ].join("\n");
  const r = spawnSync(BASH, ["-c", `${block}\n${check}\n`], {
    encoding: "utf8",
    cwd: join(HERE, "..", "..", ".."),
    env: { ...process.env, HOME: toBashPath(home) },
    timeout: 60000,
  });
  assert.equal(r.status, 0, r.stderr);
  assert.ok(r.stdout.includes("checked"), r.stdout);
  assert.ok(!/UNSET /.test(r.stdout), r.stdout);
});

test("B3: every upper-case variable that sections 1 to 9 use is set in section 0a, or assigned in the runbook, or a standard shell variable", () => {
  const text = readFileSync(RUNBOOK, "utf8");
  const zeroA = codeBlocks(sectionOf(text, "## 0a."))[0];
  const later = text.slice(text.indexOf("## 1. Before-snapshot"));
  const set = new Set(["ENV_FILE", "SNAP_DIR"]);
  for (const m of zeroA.matchAll(/for k in ([^;]+); do/g)) for (const k of m[1].trim().split(/\s+/)) set.add(k);
  for (const m of zeroA.matchAll(/for k in ([^;]+); do/g)) void m;
  for (const m of text.matchAll(/^\s*(?:export\s+)?([A-Z][A-Z0-9_]+)=/gm)) set.add(m[1]);
  for (const m of text.matchAll(/for k in ([^;\n]+); do/g)) for (const k of m[1].trim().split(/\s+/)) set.add(k);
  for (const m of text.matchAll(/for ([A-Z][A-Z0-9_]+) in /g)) set.add(m[1]);
  for (const name of ["ACC_HTTPS_ORIGIN", "AZURE_HAVEN_PATH", "NGINX_LIVE_CONF_FILE"]) set.add(name);
  // Built by the owner in 0b(c) (FRAPPE_COMPOSE, NO_FILE from without_file) and in 0b(h) (the HDR_ variables).
  for (const name of ["FRAPPE_COMPOSE", "NO_FILE", "HDR_OK", "HDR_ARGS", "HDR_OVERLAY", "HDR_REQUIRED"]) set.add(name);
  const standard = new Set(["HOME", "PATH", "XDG_RUNTIME_DIR", "USER", "PWD"]);
  const missing = new Set();
  for (const block of codeBlocks(later)) {
    for (const m of block.matchAll(/\$\{?([A-Z][A-Z0-9_]+)/g)) {
      if (!set.has(m[1]) && !standard.has(m[1])) missing.add(m[1]);
    }
  }
  assert.deepEqual([...missing], [], "a variable is used in sections 1 to 9 and never set");
});

test("B4: every frontend recreate in a code block passes the header overlay arguments (HDR_ARGS), or follows the check that HDR_ARGS is empty", () => {
  const text = readFileSync(RUNBOOK, "utf8");
  for (const block of codeBlocks(text)) {
    const lines = block.split("\n");
    lines.forEach((line, i) => {
      if (!/--force-recreate frontend|up -d --no-deps frontend/.test(line)) return;
      const context = `${lines[i - 1] || ""}\n${line}`;
      assert.match(context, /HDR_ARGS/, `a frontend recreate does not pass the overlay arguments: ${line}`);
    });
  }
});

test("B4: section 6 reads the dump taken after the last recreate (item 0b(h)) and does not read an older one", () => {
  const text = readFileSync(RUNBOOK, "utf8");
  const six = sectionOf(text, "## 6. After-check");
  assert.match(six, /0b\(h\)/);
  assert.match(six, /OWNER_SERVE_RESULT=pass/);
  assert.ok(six.indexOf("0b(h)") < six.indexOf("--phase after"), "the dump and gate run before the after-check");
});

test("B4: section 9 steps that recreate the frontend name the overlay arguments of 0b(h) and the dump and gate after it", () => {
  const nine = sectionOf(readFileSync(RUNBOOK, "utf8"), "## 9. Real visitor addresses");
  const recreates = nine.match(/recreate[^.\n]*frontend/g) || [];
  assert.ok(recreates.length >= 4, `expected the recreates of steps 2, 3, 5 and 6, found ${recreates.length}`);
  // Steps 2, 3 and 5 name the overlay arguments on their own line; step 6 says so once for its sub-steps.
  const refs = nine.match(/0b\(h\)/g) || [];
  assert.ok(refs.length >= 5, `section 9 must refer to 0b(h) at each recreate, found ${refs.length} references`);
  assert.match(nine, /DUMP and GATE of 0b\(h\)/);
});

test("small 5: the runbook has no stale 443 comparison by check.sh and no stale 'nothing is printed' claim about section 0a", () => {
  const text = readFileSync(RUNBOOK, "utf8");
  assert.doesNotMatch(text, /443 comparison/);
  assert.doesNotMatch(text, /Nothing is printed from these values/);
  assert.match(text, /check\.sh` never reads the Serve config/);
});

test("small 6: section 7 states that section 9's step 6 comes before the owner's MODE=rollback, and the block R1 follows the rollback", () => {
  const text = readFileSync(RUNBOOK, "utf8");
  const order = text.indexOf("**Order when section 9 ran:**");
  assert.ok(order > 0, "the order note is missing");
  assert.ok(order < text.indexOf("**Block R1"), "the order note comes before block R1");
  assert.match(text.slice(order, text.indexOf("**Block R1")), /section 9 step 6 comes first[\s\S]*MODE=rollback/);
});

test("small 7: block R1 runs clear-cache, as section 5 does, and it has a guard on the values it uses", () => {
  const text = readFileSync(RUNBOOK, "utf8");
  const r1 = codeBlocks(sectionOf(text, "**Block R1"))[0] || "";
  assert.match(r1, /clear-cache/);
  assert.match(r1, /\[ -n "\$\{SITE_NAME:-\}" \]/);
});

test("small 2: section 4 says that HTTPS must already be enabled (section 3), and that each tailscale call has the TS_TIMEOUT limit", () => {
  const text = readFileSync(RUNBOOK, "utf8");
  const four = sectionOf(text, "## 4. Add the Serve handlers");
  assert.match(four, /section 3/);
  assert.match(four, /HTTPS/);
  assert.match(text, /TS_TIMEOUT/);
});

test("small 1 and 3: the runbook says which values each MODE needs, and a snapshot that stops leaves no STATE behind", () => {
  const text = readFileSync(RUNBOOK, "utf8");
  assert.match(text, /Every mode needs ACC_PORT, HUB_NAME and STATE/);
  assert.match(text, /A snapshot that stops leaves no `STATE` behind/);
});

test("the undo wording: PASS undone, STOP mounts-may-remain and the recovery rules are in section 0c, and no 'already undone' wording is left", () => {
  const text = readFileSync(RUNBOOK, "utf8");
  for (const phrase of ["PASS undone", "STOP mounts-may-remain", "config-changed-since-snapshot", "acc-port-not-empty"]) {
    assert.ok(text.includes(phrase), `missing ${phrase}`);
  }
  assert.doesNotMatch(text, /already undone/);
  assert.doesNotMatch(text, /not-restored/);
});

test("small 8: --print-key refuses a hub name and a site name of the wrong form, without echoing them, and prints the valid ones", () => {
  const dir = envDir();
  for (const [key, value] of [
    ["HUB_TAILNET_NAME", "Not Valid!"],
    ["HUB_TAILNET_NAME", "-leading-dash.test"],
    ["HUB_TAILNET_NAME", "UPPER.Case.test"],
    ["HUB_TAILNET_NAME", "a..b.test"],
    ["SITE_NAME", "../escape"],
    ["SITE_NAME", "site name"],
    ["SITE_NAME", "-dash"],
    ["SITE_NAME", "a..b"],
  ]) {
    const env = writeEnv(dir, [[key, value]], `bad-${key}-${value.replace(/\W/g, "")}.env`);
    const r = runBash([toBashPath(CHECK_SH), "--env", env, "--print-key", key]);
    assert.equal(r.status, 2, `${key}=${value} must exit 2`);
    assert.equal(r.stdout, "", `${key}=${value} must print nothing`);
    assert.ok(!r.stderr.includes(value), `${key}: the refused value is not echoed`);
  }
  for (const [key, value] of [["HUB_TAILNET_NAME", "acc-hub.tailnet.test"], ["HUB_TAILNET_NAME", "localhost"], ["SITE_NAME", "acc.test"], ["SITE_NAME", "site_1-b"]]) {
    const env = writeEnv(dir, [[key, value]], `ok-${key}-${value.replace(/\W/g, "")}.env`);
    const r = runBash([toBashPath(CHECK_SH), "--env", env, "--print-key", key]);
    assert.equal(r.status, 0, `${key}=${value} must be printed: ${r.stderr}`);
    assert.equal(r.stdout, `${value}\n`);
  }
});

// ---- round 5: the DUMP and GATE parts of 0b(h), run with the real check.sh and fakes for ss, curl and compose.
function sectionH() {
  const text = readFileSync(RUNBOOK, "utf8");
  const at = text.indexOf("**(h) The header overlay");
  assert.ok(at > 0, "0b(h) is missing");
  return text.slice(at, text.indexOf("\n## 0c", at));
}
function hPart(kind) {
  const found = codeBlocks(sectionH()).filter((b) =>
    kind === "HDR" ? b.includes("HDR_OVERLAY=") : kind === "DUMP" ? b.includes("--capture-dump") : b.includes("header_gate()"),
  );
  assert.equal(found.length, 1, `0b(h) ${kind}: expected one block, found ${found.length}`);
  return found[0];
}
const PATCHED_DUMP = [
  "http {",
  "  server {",
  "    location /api/ {",
  "      proxy_pass http://backend:8000;",
  "      proxy_set_header X-Forwarded-For $remote_addr;",
  '      proxy_set_header Tailscale-User-Login "";',
  '      proxy_set_header Tailscale-User-Name "";',
  '      proxy_set_header Tailscale-User-Profile-Pic "";',
  "    }",
  "    location / {",
  "      proxy_pass http://frontend:8080;",
  "      proxy_set_header X-Forwarded-For $remote_addr;",
  '      proxy_set_header Tailscale-User-Login "";',
  '      proxy_set_header Tailscale-User-Name "";',
  '      proxy_set_header Tailscale-User-Profile-Pic "";',
  "    }",
  "  }",
  "}",
  "",
].join("\n");
const ORIGINAL_DUMP = [
  "http {",
  "  server {",
  "    location / {",
  "      proxy_pass http://frontend:8080;",
  "      proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;",
  "    }",
  "  }",
  "}",
  "",
].join("\n");
const ACC = "59871";
const FAKE_SS_R5 = `#!/usr/bin/env bash
case " \${FAKE_SS_PORTS:-} " in *" ${ACC} "*) echo "LISTEN 0 128 127.0.0.1:${ACC} 0.0.0.0:*" ;; esac
exit 0
`;
const FAKE_CURL_R5 = "#!/usr/bin/env bash\nexit 7\n";
// `docker inspect` of the frontend container: when it started.
const FAKE_DOCKER_R6 = `#!/usr/bin/env bash
echo "\${FAKE_STARTED:-2000-01-01T00:00:00.5Z}"
`;
const FAKE_COMPOSE_R5 = `#!/usr/bin/env bash
case " $* " in *" ps -q "*) echo cid-frontend ;; *" nginx "*) if [ -n "\${FAKE_DUMP:-}" ] && [ -f "$FAKE_DUMP" ]; then cat "$FAKE_DUMP"; exit 0; fi; exit 1 ;; esac
exit 0
`;

// Runs 0a, the HDR and DUMP parts, and the GATE part, in one shell with HOME set to a temp home.
// dump: the nginx text the frontend prints (null: the frontend fails); env: overrides for the env file entries.
function gateRun({ dump = PATCHED_DUMP, ssPorts = "", envOver = {}, snapFiles = {}, skipDump = false, gateTimes = 1 } = {}) {
  const home = envDir();
  const acc = join(home, "acc-hub-https");
  mkdirSync(acc, { recursive: true });
  const bin = join(home, "bin");
  mkdirSync(bin);
  writeFileSync(join(bin, "ss"), FAKE_SS_R5, { mode: 0o755 });
  writeFileSync(join(bin, "curl"), FAKE_CURL_R5, { mode: 0o755 });
  writeFileSync(join(bin, "docker"), FAKE_DOCKER_R6, { mode: 0o755 });
  const compose = join(bin, "compose");
  writeFileSync(compose, FAKE_COMPOSE_R5, { mode: 0o755 });
  const dumpSrc = join(home, "frontend-nginx-T.txt");
  if (dump !== null) writeFileSync(dumpSrc, dump);
  const entries = new Map([
    ...ACC_ENTRIES,
    ["SITE_NAME", "acc.test"],
    ["NGINX_LIVE_CONF_FILE", join(acc, "nginx-effective.conf")],
  ]);
  for (const [k, v] of Object.entries(envOver)) entries.set(k, v);
  writeFileSync(join(acc, "hub-https.env"), [...entries].map(([k, v]) => `${k}=${v}`).join("\n") + "\n");
  const snap = join(acc, "snapshot");
  if (Object.keys(snapFiles).length) {
    mkdirSync(snap, { recursive: true });
    for (const [name, body] of Object.entries(snapFiles)) writeFileSync(join(snap, name), body);
  }
  const zeroA = codeBlocks(sectionOf(readFileSync(RUNBOOK, "utf8"), "## 0a."))[0];
  const script = [
    zeroA,
    `FRAPPE_COMPOSE=(${shq(toBashPath(compose))})`,
    hPart("HDR"),
    skipDump ? "" : hPart("DUMP"),
    ...Array.from({ length: gateTimes }, () => hPart("GATE")),
    'echo "RC=$?"',
  ].join("\n");
  const r = spawnSync(BASH, ["-c", script], {
    encoding: "utf8",
    cwd: join(HERE, "..", "..", ".."),
    timeout: 120000,
    env: {
      ...process.env,
      HOME: toBashPath(home),
      PATH: toBashPath(bin) + delimiter + (process.env.PATH || ""),
      FAKE_DUMP: toBashPath(dumpSrc),
      FAKE_SS_PORTS: ssPorts,
    },
  });
  const out = r.stdout || "";
  const rc = Number((out.match(/^RC=(\d+)$/m) || [])[1]);
  const gateLines = out.split("\n").filter((l) => /^(PASS|STOP) header-gate/.test(l));
  return { out, rc, gateLines, snap, home, stderr: r.stderr };
}

test("round 5 B1: the gate passes on the patched template with the ACC port off", () => {
  const g = gateRun();
  assert.equal(g.rc, 0, g.out + g.stderr);
  assert.equal(g.gateLines.length, 1, g.out);
  assert.match(g.gateLines[0], /^PASS header-gate proxy_locations=2 proxy_locations_failing=0 identity_headers_logged=false$/);
});

test("round 5 B1: the gate passes on the patched template while the ACC port is listening, because check.sh's listener result is not the gate", () => {
  const g = gateRun({ ssPorts: ACC });
  assert.equal(g.rc, 0, g.out);
  assert.match(g.gateLines[0] || "", /^PASS header-gate/);
});

test("round 5 B1: the gate STOPs on the original template, with one STOP line and a non-zero status", () => {
  const g = gateRun({ dump: ORIGINAL_DUMP });
  assert.notEqual(g.rc, 0, g.out);
  assert.deepEqual(g.gateLines, ["STOP header-gate proxy_locations_failing is not 0"], g.out);
});

test("round 5 B1: the gate STOPs when the frontend prints no dump, and when the dump is empty", () => {
  for (const dump of [null, ""]) {
    const g = gateRun({ dump });
    assert.notEqual(g.rc, 0, g.out);
    assert.deepEqual(g.gateLines, ["STOP header-gate the dump is not newer than the running frontend (run DUMP again)"], g.out);
  }
});

test("round 5 B1: the gate STOPs when identity headers are logged", () => {
  const g = gateRun({ dump: PATCHED_DUMP + "log_format x '$http_tailscale_user_login';\n" });
  assert.notEqual(g.rc, 0, g.out);
  assert.deepEqual(g.gateLines, ["STOP header-gate identity headers are logged"], g.out);
});

test("round 5 B1: the gate STOPs when proxy_locations is 0", () => {
  const g = gateRun({ dump: "http {\n  server {\n  }\n}\n" });
  assert.notEqual(g.rc, 0, g.out);
  assert.deepEqual(g.gateLines, ["STOP header-gate proxy_locations is 0"], g.out);
});

test("round 5 B1: a stale good report from an earlier run never satisfies the gate when this run writes no report", () => {
  const stale = '{"checks":{"nginx_forwarded_for":{"ok":true,"details":{"readable":true,"proxy_locations":2,"proxy_locations_failing":0,"identity_headers_logged":false}}}}\n';
  // ACC_HTTPS_PORT 443 makes check.sh refuse its configuration before it writes any report.
  const g = gateRun({ envOver: { ACC_HTTPS_PORT: "443" }, snapFiles: { "check-header-gate.json": stale, "check-header-gate.OLD1": stale } });
  assert.notEqual(g.rc, 0, g.out);
  assert.deepEqual(g.gateLines, ["STOP header-gate the nginx values are missing from the report"], g.out);
  assert.equal(readFileSync(join(g.snap, "check-header-gate.json"), "utf8"), stale, "the old report is untouched");
});

test("round 5 B1: every gate run writes a new report file, so an old report is never read", () => {
  const home = envDir();
  // Two gate runs in one shell: each writes its own report, and both pass on their own report.
  const g = gateRun({ gateTimes: 2 });
  assert.equal(g.rc, 0, g.out);
  assert.equal(g.gateLines.length, 2, g.out);
  const reports = readdirSync(g.snap).filter((n) => n.startsWith("check-header-gate."));
  assert.equal(reports.length, 2, `two runs, two new reports: ${reports}`);
  void home;
});

test("round 5 B1: the GATE part is one function that ends the subshell with a single STOP line, and never reads the old fixed report name", () => {
  const gate = hPart("GATE");
  assert.match(gate, /header_gate\(\) \(/);
  assert.match(gate, /mktemp "\$SNAP_DIR\/check-header-gate\./);
  assert.doesNotMatch(gate, /check-header-gate\.json/);
  assert.match(gate, /exit 1/);
});

const asksGate = (s) => /DUMP and GATE|DUMP and the header gate|GATE of (section )?0b\(h\)/.test(s);
// Which part each section asks for. DUMP is needed after every recreate or restart of the frontend. GATE is needed
// only while the patched template with the overlay is in use.
function sectionText(from, to) {
  const text = readFileSync(RUNBOOK, "utf8");
  const a = text.indexOf(from);
  assert.ok(a >= 0, `missing ${from}`);
  const b = to ? text.indexOf(to, a + 1) : -1;
  return text.slice(a, b > 0 ? b : undefined);
}
test("round 5 parts: 0b(a) and R1 ask for DUMP only, and no GATE (the template is not patched there)", () => {
  const a = sectionText("**(a) The frontend also publishes on loopback", "**(b) Who runs the steps");
  assert.match(a, /DUMP/);
  assert.equal(asksGate(a), false, "0b(a) asks for DUMP only");
  const r1 = sectionText("**Block R1", "**Block R2");
  assert.match(r1, /DUMP/);
  assert.equal(asksGate(r1), false, "R1 asks for DUMP only");
});
test("round 5 parts: 3a(b) asks for DUMP only, and 3a(d) asks for the GATE", () => {
  const b = sectionText("**(b) Patch the nginx template", "**(c) Identity headers");
  assert.match(b, /DUMP/);
  assert.equal(asksGate(b), false, "3a(b) asks for DUMP only");
  const d = sectionText("**(d) Header gate", "**(e) Rate-limit");
  assert.match(d, /DUMP and then GATE|header_gate/);
});
test("round 5 parts: section 4 step 1 asks for DUMP and GATE", () => {
  const four = sectionText("1. **Service account: the gates.**", "2. **Owner, root: apply.**");
  assert.match(four, /DUMP/);
  assert.match(four, /GATE/);
});
test("round 5 parts: section 5 and section 6 step 1 ask for DUMP and GATE", () => {
  const five = sectionText("The restart is the services list", "**Open:**");
  assert.match(five, /DUMP and GATE of section 0b\(h\)/);
  const six = sectionText("1. **Owner, root: verify.**", "2. **Service account: secure-context");
  assert.match(six, /DUMP and GATE of section 0b\(h\)/);
});
test("round 5 parts: each section 9 step that recreates the frontend asks for the right part; step 6 asks for DUMP and GATE for steps 5, 3 and 2 only", () => {
  const nine = sectionText("## 9. Real visitor addresses", null);
  const step2 = nine.slice(nine.indexOf("2. **Service account: close"), nine.indexOf("3. **Service account: only then"));
  assert.match(step2, /DUMP and GATE of 0b\(h\)/);
  const step3 = nine.slice(nine.indexOf("3. **Service account: only then"), nine.indexOf("4. **Owner, from two devices"));
  assert.match(step3, /DUMP and GATE of 0b\(h\)/);
  const step5 = nine.slice(nine.indexOf("5. **Service account: enforce"), nine.indexOf("6. **Service account: rollback"));
  assert.match(step5, /DUMP and GATE of 0b\(h\)/);
  const step6 = nine.slice(nine.indexOf("6. **Service account: rollback"));
  assert.match(step6, /steps? \(5\), \(3\) and \(2\)[^.]*GATE|\(5\), \(3\) and \(2\)[^.]*DUMP and GATE/);
  assert.match(step6, /After \(1\), run DUMP of 0b\(h\) only/);
});

// ---- round 6: one window as the operator pastes it, with the real check.sh and fakes for ss, curl, docker and compose.
const FAKE_CURL_OK = "#!/usr/bin/env bash\nprintf 200\n";
const FAKE_SS_R6 = `#!/usr/bin/env bash
printf 'LISTEN 0 128 127.0.0.1:8103 0.0.0.0:*\\nLISTEN 0 128 127.0.0.1:8105 0.0.0.0:*\\n'
`;
const FAKE_COMPOSE_R6 = `#!/usr/bin/env bash
case " $* " in
  *" ps -q "*) echo cid-frontend ;;
  *" nginx -T "*) cat "$FAKE_DUMP" || exit 1 ;;
  *" cat "*) cat "$FAKE_DUMP" ;;
esac
exit 0
`;

function windowHome() {
  const home = envDir();
  const acc = join(home, "acc-hub-https");
  mkdirSync(acc, { recursive: true });
  const bin = join(home, "bin");
  mkdirSync(bin);
  for (const [name, body] of [["ss", FAKE_SS_R6], ["curl", FAKE_CURL_OK], ["docker", FAKE_DOCKER_R6], ["compose", FAKE_COMPOSE_R6]]) {
    writeFileSync(join(bin, name), body, { mode: 0o755 });
  }
  const entries = [
    ...ACC_ENTRIES,
    ["SITE_NAME", "acc.test"],
    ["HTTP_SERVICES", "svc|http://127.0.0.1:8101/x"],
    ["NGINX_LIVE_CONF_FILE", join(acc, "nginx-effective.conf")],
  ];
  writeFileSync(join(acc, "hub-https.env"), entries.map(([k, v]) => `${k}=${v}`).join("\n") + "\n");
  writeFileSync(join(home, "original.conf"), ORIGINAL_DUMP);
  writeFileSync(join(home, "patched.conf"), PATCHED_DUMP);
  writeFileSync(join(home, "live.conf"), ORIGINAL_DUMP);
  return { home, snap: join(acc, "snapshot"), acc };
}

// The frontend now prints the given dump ("original" or "patched").
const frontendNow = (w, which) => `cp ${shq(toBashPath(join(w.home, `${which}.conf`)))} ${shq(toBashPath(join(w.home, "live.conf")))}`;

// 0a, the compose array and the HDR part, then the given steps, in one shell.
function windowRun(w, steps, env = {}) {
  const zeroA = codeBlocks(sectionOf(readFileSync(RUNBOOK, "utf8"), "## 0a."))[0];
  const script = [zeroA, `FRAPPE_COMPOSE=(${shq(toBashPath(join(w.home, "bin", "compose")))})`, hPart("HDR"), ...steps].join("\n");
  return spawnSync(BASH, ["-c", script], {
    encoding: "utf8",
    cwd: REPO_ROOT,
    timeout: 120000,
    env: {
      ...process.env,
      HOME: toBashPath(w.home),
      PATH: toBashPath(join(w.home, "bin")) + delimiter + (process.env.PATH || ""),
      FAKE_DUMP: toBashPath(join(w.home, "live.conf")),
      ...env,
    },
  });
}

const baselineChain = () => runbookBlock((b) => b.includes("nginx-effective.before.conf") && b.includes("--capture-dump") && !b.includes("rollback"), "baseline chain");
const sourceChain = () => runbookBlock((b) => b.includes("site_config.before.json") && b.includes("--capture-dump"), "source chain");
const beforeApply = () => runbookBlock((b) => b.includes("check-before-apply.json"), "section 4 before-check");
const rollbackChain = () => runbookBlock((b) => b.includes("nginx-effective.rollback.conf") && b.includes("hub-https.rollback.env"), "rollback chain");
const snapshotOf = (w, names) => names.map((n) => readFileSync(join(w.snap, n), "utf8"));

test("round 6 B1: section 1 step 2 run twice refuses the second time and keeps the baseline", () => {
  const w = windowHome();
  const names = ["nginx-effective.before.conf", "hub-https.baseline.env", "check-before.json"];
  const once = windowRun(w, [baselineChain()]);
  assert.equal(once.status, 0, once.stdout + once.stderr);
  const kept = snapshotOf(w, names);
  const twice = windowRun(w, [frontendNow(w, "patched"), baselineChain()]);
  assert.notEqual(twice.status, 0, twice.stdout);
  assert.match(twice.stderr, /STOP captures-exist/);
  assert.doesNotMatch(twice.stdout, /capture ok/);
  assert.deepEqual(snapshotOf(w, names), kept, "the baseline is unchanged");
});

test("round 6 B1: section 1 step 3 run twice refuses the second time and keeps the source snapshots", () => {
  const w = windowHome();
  const names = ["site_config.before.json", "common_site_config.before.json", "nginx-template.before.conf", "nginx-rendered.before.conf"];
  const once = windowRun(w, [sourceChain()]);
  assert.equal(once.status, 0, once.stdout + once.stderr);
  const kept = snapshotOf(w, names);
  const twice = windowRun(w, [frontendNow(w, "patched"), sourceChain()]);
  assert.notEqual(twice.status, 0, twice.stdout);
  assert.match(twice.stderr, /STOP captures-exist/);
  assert.deepEqual(snapshotOf(w, names), kept);
});

test("round 6 B1: 1.2, patched template, 4.1, original template, R3 prints same twice", () => {
  const w = windowHome();
  const r = windowRun(w, [
    baselineChain(),
    'cp "$SNAP_DIR/check-before.json" "$HOME/check-before.kept"',
    frontendNow(w, "patched"),
    hPart("DUMP"),
    hPart("GATE"),
    beforeApply(),
    'cmp "$SNAP_DIR/check-before.json" "$HOME/check-before.kept" && echo BASELINE-KEPT',
    frontendNow(w, "original"),
    "echo R3-FOLLOWS",
    rollbackChain(),
  ]);
  assert.equal(r.status, 0, r.stdout + r.stderr);
  for (const value of ['"acc_plan":{"ok":true', '"listeners":{"ok":true', '"socket_table_readable":true', '"acc_https_listening":false']) {
    assert.ok(r.stdout.includes(`\n${value}\n`), `section 4 step 1 prints ${value}: ${r.stdout}`);
  }
  assert.match(r.stdout, /^BASELINE-KEPT$/m);
  assert.equal(r.stdout.split("R3-FOLLOWS")[1].match(/^same$/gm).length, 2, r.stdout);
});

test("round 6 B1: section 4 step 1 never shows the values of an older report when this run writes none", () => {
  const w = windowHome();
  mkdirSync(w.snap, { recursive: true, mode: 0o700 });
  writeFileSync(join(w.snap, "check-before-apply.json"), '{"checks":{"acc_plan":{"ok":true,"details":{}}}}\n');
  const r = windowRun(w, ["ENV_FILE=/nonexistent", beforeApply()]);
  assert.doesNotMatch(r.stdout, /"acc_plan"/);
});

const STALE = "STOP header-gate the dump is not newer than the running frontend (run DUMP again)";
const gateOutput = (r) => r.stdout.split("\n").filter((l) => /^(PASS|STOP) header-gate/.test(l));

test("round 6 P5: the gate refuses a dump that is older than the running frontend container", () => {
  const w = windowHome();
  const r = windowRun(w, [frontendNow(w, "patched"), hPart("DUMP"), hPart("GATE")], { FAKE_STARTED: "2999-01-01T00:00:00.5Z" });
  assert.deepEqual(gateOutput(r), [STALE], r.stdout + r.stderr);
});

test("round 6 P5: a skipped DUMP leaves no older dump, and the gate needs HDR_OK=1", () => {
  const w = windowHome();
  const dump = join(w.acc, "nginx-effective.conf");
  writeFileSync(dump, PATCHED_DUMP);
  const skipped = windowRun(w, ["HDR_OK=0", hPart("DUMP"), hPart("GATE")]);
  assert.equal(existsSync(dump), false, "DUMP removes the older dump first");
  assert.deepEqual(gateOutput(skipped), ["STOP header-gate HDR_OK is not 1 (run the HDR part of 0b(h))"]);
  writeFileSync(dump, PATCHED_DUMP);
  const noDumpRun = windowRun(w, ["HDR_OK=0", hPart("GATE")]);
  assert.deepEqual(gateOutput(noDumpRun), ["STOP header-gate HDR_OK is not 1 (run the HDR part of 0b(h))"]);
});

test("round 6 P6: a marker without the overlay file has a way out before R1, and the way out keeps an existing overlay's marker", () => {
  const wayOut = runbookBlock((b) => b.includes("rm -f") && b.includes("header-overlay.required") && !b.includes("mv "), "way out");
  const w = windowHome();
  const marker = join(w.acc, "header-overlay.required");
  writeFileSync(marker, "required\n");
  const r = windowRun(w, ['echo "BEFORE=$HDR_OK"', wayOut, hPart("HDR"), 'echo "AFTER=$HDR_OK"']);
  assert.match(r.stdout, /^BEFORE=0$/m);
  assert.match(r.stdout, /^AFTER=1$/m);
  assert.equal(existsSync(marker), false);
  writeFileSync(marker, "required\n");
  writeFileSync(join(w.acc, "compose.nginx-header.yaml"), "services: {}\n");
  windowRun(w, [wayOut]);
  assert.equal(existsSync(marker), true, "with the overlay file present the marker stays");
});

test("round 6 P1-P3: README section 12 names no removed helper or fixed report name, and 0c says what Ctrl-C can do", () => {
  const readme = readFileSync(join(HERE, "..", "..", "README.md"), "utf8");
  assert.doesNotMatch(readme, /acc_remove_mounts|mount helper block|check-header-gate\.json/);
  assert.match(readme, /DUMP and GATE of[^.]*0b\(h\)/);
  assert.match(readFileSync(RUNBOOK, "utf8"), /Ctrl-C can be swallowed[^\n]*`PASS apply-proved`[^\n]*`STOP add-failed`/);
});

test("round 7 B1: section 1 takes no baseline on top of a window that ran 3a(b), and runs again after its complete rollback", () => {
  const w = windowHome();
  const overlay = join(w.acc, "compose.nginx-header.yaml");
  const marker = join(w.acc, "header-overlay.required");
  const block = (predicate, label) => runbookBlock(predicate, label);
  const workingCopy = block((b) => b.includes('cp "$SNAP_DIR/nginx-template.before.conf"') && b.includes("chmod 644"), "3a(b) step 1");
  const apply = block((b) => b.includes("header-overlay.required") && b.includes("--force-recreate frontend"), "3a(b) recreate");
  const withoutFile = block((b) => b.includes("without_file() {"), "without_file");
  const r1 = block((b) => b.includes("clear-cache") && b.includes("site_config.before.json"), "R1");
  const r2 = block((b) => b.includes("header-overlay.required") && b.includes("mv "), "R2 part 1");

  const first = windowRun(w, [baselineChain(), sourceChain(), workingCopy, `echo "services: {}" > ${shq(toBashPath(overlay))}`, apply]);
  assert.equal(first.status, 0, first.stdout + first.stderr);
  assert.ok(existsSync(marker), "3a(b) ran");

  const kept = `${w.snap}.kept`;
  renameSync(w.snap, kept);
  // The marker and the overlay together, then each one alone.
  for (const present of [[marker, overlay], [marker], [overlay]]) {
    for (const file of [marker, overlay]) rmSync(file, { force: true });
    for (const file of present) writeFileSync(file, "required\n");
    for (const chain of [baselineChain(), sourceChain()]) {
      const again = windowRun(w, [chain]);
      assert.notEqual(again.status, 0, again.stdout);
      assert.match(again.stderr, /STOP earlier-window-open/);
      assert.deepEqual(readdirSync(w.snap), [], "nothing is written");
    }
  }

  // The complete rollback, with the window's own snapshot directory.
  writeFileSync(marker, "required\n");
  rmSync(w.snap, { recursive: true });
  renameSync(kept, w.snap);
  const back = windowRun(w, [withoutFile, r1, r2, hPart("HDR"), frontendNow(w, "original"), "echo R3-FOLLOWS", rollbackChain()]);
  assert.equal(back.status, 0, back.stdout + back.stderr);
  assert.equal(back.stdout.split("R3-FOLLOWS")[1].match(/^same$/gm).length, 2, back.stdout);

  renameSync(w.snap, kept);
  const next = windowRun(w, [baselineChain(), sourceChain()]);
  assert.equal(next.status, 0, next.stdout + next.stderr);
  assert.equal(readFileSync(join(w.snap, "nginx-effective.before.conf"), "utf8"), ORIGINAL_DUMP);
});

// ---- section 6 step 4: the list of expected differences, held against two real reports of check.sh ------
const FAKE_SS_AFTER = FAKE_SS_R6 + "printf 'LISTEN 0 128 127.0.0.1:59871 0.0.0.0:*\\n'\n";
const FAKE_CURL_AFTER = `#!/usr/bin/env bash
case "$*" in *socket.io*) printf '0{"sid":"a","pingInterval":1}' ;; *) printf 200 ;; esac
`;
const FAKE_OPENSSL = `#!/usr/bin/env bash
case "$*" in
  *-enddate*) cat >/dev/null; echo "notAfter=Jan  1 00:00:00 2099 GMT" ;;
  *subjectAltName*) cat >/dev/null; echo "DNS:localhost" ;;
  *) echo CERT ;;
esac
`;

test("section 6 step 4 names every field that a normal success changes between the before and the after report", () => {
  const w = windowHome();
  const bin = join(w.home, "bin");
  const reportsEnv = (extra, dump) => {
    const base = readFileSync(join(w.acc, "hub-https.env"), "utf8").replace(/^NGINX_LIVE_CONF_FILE=.*$/m, `NGINX_LIVE_CONF_FILE=${join(w.home, dump)}`);
    const origin = "https://localhost:59871";
    const more = [`SAME_ORIGIN_PATHS=/x|200`, `SECURE_CONTEXT_DESK_URL=${origin}/`, `SECURE_CONTEXT_WEBSITE_URL=${origin}/azure/`, "PLAIN_HTTP_PORTS=8103", ...extra];
    const file = join(w.home, `${dump}.env`);
    writeFileSync(file, base + more.join("\n") + "\n");
    return file;
  };
  const report = (phase, envFile) => {
    const r = spawnSync(BASH, [toBashPath(CHECK_SH), "--phase", phase, "--env", toBashPath(envFile)], {
      encoding: "utf8",
      timeout: 120000,
      env: { ...process.env, PATH: toBashPath(bin) + delimiter + (process.env.PATH || "") },
    });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    return JSON.parse(r.stdout);
  };
  writeFileSync(join(bin, "openssl"), FAKE_OPENSSL, { mode: 0o755 });
  writeFileSync(join(bin, "node"), "#!/usr/bin/env bash\nexit 1\n", { mode: 0o755 });
  const before = report("before", reportsEnv([], "original.conf"));
  writeFileSync(join(bin, "ss"), FAKE_SS_AFTER, { mode: 0o755 });
  writeFileSync(join(bin, "curl"), FAKE_CURL_AFTER, { mode: 0o755 });
  writeFileSync(join(bin, "node"), `#!/usr/bin/env bash\necho '{"routeOk":true,"isSecureContext":true,"getUserMedia":true}'\n`, { mode: 0o755 });
  const passed = ["OWNER_SERVE_RESULT", "OFF_TAILNET_RESULT", "UNAUTH_TAILNET_RESULT", "SPOOF_FORWARD_RESULT"].map((k) => `${k}=pass`);
  const after = report("after", reportsEnv(passed, "patched.conf"));

  const differing = (a, b, path = []) => {
    if (JSON.stringify(a) === JSON.stringify(b)) return [];
    if (a && b && typeof a === "object" && typeof b === "object") {
      return [...new Set([...Object.keys(a), ...Object.keys(b)])].flatMap((k) => differing(a[k], b[k], [...path, k]));
    }
    return [path.join(".")];
  };
  const group = (path) => path.replace(/^checks\./, "").replace(/\.(ok|details\..*)$/, "");
  const found = [...new Set(differing(before, after).filter((p) => p !== "generated_at").map(group))].sort();
  assert.deepEqual(found, [
    "certificate", "listeners", "nginx_forwarded_for", "off_tailnet_probe", "owner_serve_blocks", "phase",
    "same_origin_paths", "secure_context_browser", "socketio_https", "spoofed_forwarding_probe", "unauthorised_tailnet_probe",
  ]);
  assert.deepEqual(differing(before.checks.listeners, after.checks.listeners), ["details.acc_https_listening"]);
  const list = readFileSync(RUNBOOK, "utf8").split("\n").find((l) => l.includes("Expected differences:"));
  for (const name of ["acc_https_listening", "off_tailnet_probe", "unauthorised_tailnet_probe", "spoofed_forwarding_probe", "owner_serve_blocks", "overall_ok", "failed_checks"]) {
    assert.ok(list.includes(`\`${name}\``), `section 6 step 4 names ${name}`);
  }
});

test("the runbook names the port refusal among the recovery rules, and keeps guest calls off", () => {
  const text = readFileSync(RUNBOOK, "utf8");
  assert.match(sectionText("**Recovery, by the last line:**", "Order of the modes"), /`STOP acc-port-not-snapshot`/);
  assert.match(text, /Guest calls stay off[^\n]*`GUEST_TOKEN_ENABLED=false`[^\n]*separate owner approval/);
});

test("section 7 orders a rollback after section 9: trust off, then the plain publish, then the mounts", () => {
  const seven = sectionText("**Order when section 9 ran:**", "**Block R1");
  assert.match(seven, /trust in the forwarded address goes off first \(3\), then the plain publish opens again \(2\), and only then are the mounts removed/);
  assert.doesNotMatch(seven, /reopen nothing/);
});
