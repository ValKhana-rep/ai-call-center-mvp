// Hermetic tests for deploy/hub-https: argument handling for secure-context.mjs, and the argument, env-file,
// port, Serve, nginx, service and report behaviour of check.sh. No network, no browser, no real Tailscale.
// check.sh runs against a fake `tailscale` placed first on PATH; the fake returns fixture JSON.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname, delimiter } from "node:path";
import { fileURLToPath } from "node:url";
import { spawn, spawnSync } from "node:child_process";
import { createServer } from "node:http";
import { parseArgs, UsageError } from "../secure-context.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const CHECK_SH = join(HERE, "..", "check.sh");
const SECURE_CONTEXT = join(HERE, "..", "secure-context.mjs");
const BASH = process.env.BASH_BIN || "bash";

function toBashPath(p) {
  return p.replace(/\\/g, "/");
}

const shq = (p) => `'${toBashPath(p)}'`;

// Fake `tailscale`: `serve status` and `funnel status` only. Any other call fails, so nothing is mutated.
function makeShim({ serve = "{}", serveFail = false, funnel = "", funnelFail = false } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "hub-https-shim-"));
  const serveFile = join(dir, "serve.json");
  const funnelFile = join(dir, "funnel.txt");
  writeFileSync(serveFile, serve);
  writeFileSync(funnelFile, funnel);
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
  return dir;
}

function shimEnv(shimDir) {
  const env = { ...process.env };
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

// Serve status JSON as tailscale reports it: Web keys are "host:port" and handlers map path -> { Proxy }.
function serveJson({ hub = "localhost", acc = "59871", mounts = null, t3 = null } = {}) {
  const web = {};
  if (mounts) {
    const handlers = {};
    for (const [p, target] of mounts) handlers[p] = { Proxy: target };
    web[`${hub}:${acc}`] = { Handlers: handlers };
  }
  if (t3) web[`${t3.host}:443`] = { Handlers: { "/": { Proxy: t3.target } } };
  const tcp = t3 ? { 443: { HTTPS: true } } : {};
  return JSON.stringify({ TCP: tcp, Web: web, AllowFunnel: {} });
}

const ACC_MOUNTS = [
  ["/", "http://127.0.0.1:8101"],
  ["/azure", "http://127.0.0.1:8102"],
  ["/handoff", "http://127.0.0.1:8103"],
  ["/hold", "http://127.0.0.1:8104"],
  ["/token", "http://127.0.0.1:8105"],
];

const ACC_ENTRIES = [
  ["HUB_TAILNET_NAME", "localhost"],
  ["ACC_HTTPS_PORT", "59871"],
  ["ACC_HTTPS_ORIGIN", "https://localhost:59871"],
  ["PREVIEW_DESK_TARGET", "http://127.0.0.1:8101"],
  ["AZURE_HAVEN_PATH", "/azure"],
  ["AZURE_HAVEN_TARGET", "http://127.0.0.1:8102"],
  ["WORKER_HANDOFF_PATH", "/handoff"],
  ["WORKER_HANDOFF_TARGET", "http://127.0.0.1:8103"],
  ["WORKER_HOLD_PATH", "/hold"],
  ["WORKER_HOLD_TARGET", "http://127.0.0.1:8104"],
  ["WORKER_TOKEN_PATH", "/token"],
  ["WORKER_TOKEN_TARGET", "http://127.0.0.1:8105"],
];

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
    const ok = /CHANGE_ME/.test(value) || value === "" || /^(not-run|443|14)$/.test(value);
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

// ---- check.sh report behaviour ----------------------------------------------------------------------

test("check.sh emits valid JSON when ACC_HTTPS_PORT is empty and other port lists are set", () => {
  const dir = envDir();
  const env = writeEnv(dir, [
    ["ACC_HTTPS_PORT", ""],
    ["PLAIN_HTTP_PORTS", "8090,8091"],
    ["WORKER_LOOPBACK_PORTS", "8095"],
  ]);
  const report = checkBefore(env);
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
    ["WORKER_LOOPBACK_PORTS", "8095"],
  ]);
  const report = checkBefore(env);
  assert.equal(report.checks.listeners.details.acc_https_listening, false);
  assert.equal(typeof report.checks.listeners.details.plain_http_1_listening, "boolean");
});

test("before phase skips origin-dependent checks when the ACC origin is not active", () => {
  const dir = envDir();
  // Port 59871 is not listening; the origin is a reserved .invalid name, so no network is needed or used.
  const env = writeEnv(dir, [
    ["ACC_HTTPS_PORT", "59871"],
    ["ACC_HTTPS_ORIGIN", "https://acc-origin.invalid:59871"],
    ["SAME_ORIGIN_PATHS", "/handoff|200,/hold|200"],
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
  const report = checkAfter(env);
  assert.equal(report.checks.t3_443_unchanged.ok, false);
  assert.equal(report.checks.t3_443_unchanged.details.matches_before_snapshot, "missing-before-snapshot");
});

test("after phase fails t3_443_unchanged when SERVE_BEFORE_JSON is not set", () => {
  const dir = envDir();
  const env = writeEnv(dir, [["SERVE_BEFORE_JSON", ""]]);
  const report = checkAfter(env);
  assert.equal(report.checks.t3_443_unchanged.ok, false);
});

test("before phase reports t3_443_unchanged as n/a-before and passes", () => {
  const dir = envDir();
  const env = writeEnv(dir, [["SERVE_BEFORE_JSON", ""]]);
  const report = checkBefore(env);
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

// ---- findings 1 and 2: ACC port validation, used port, plan, and the 443 hostname ---------------

test("ACC port 443, non-numeric, out of range and equal-to-T3 ports are refused with exit 2", () => {
  const dir = envDir();
  for (const [entries, label] of [
    [[["ACC_HTTPS_PORT", "443"]], "443"],
    [[["ACC_HTTPS_PORT", "abc"]], "non-numeric"],
    [[["ACC_HTTPS_PORT", "70000"]], "out of range"],
    [[["ACC_HTTPS_PORT", "8443"], ["T3_HTTPS_PORT", "8443"]], "same as T3"],
    [[["T3_HTTPS_PORT", "x443"]], "invalid T3"],
  ]) {
    const r = runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", writeEnv(dir, entries, `${label.replace(/\W/g, "")}.env`)]);
    assert.equal(r.status, 2, `${label} must exit 2`);
    assert.equal(r.stdout, "", `${label} must print no report`);
  }
});

test("a used ACC port fails the before phase (existing Serve handler)", () => {
  const dir = envDir();
  const env = writeEnv(dir, ACC_ENTRIES);
  const shim = makeShim({ serve: serveJson({ hub: "localhost", acc: "59871", mounts: [["/", "http://127.0.0.1:9"]] }) });
  const report = checkBefore(env, shim);
  assert.equal(report.checks.acc_serve_handlers.ok, false);
  assert.equal(report.checks.acc_serve_handlers.details.acc_port_handlers, 1);
  assert.equal(report.overall_ok, false);
});

test("acc_plan requires distinct, normalised mount paths and a loopback origin matching the hub name", () => {
  const dir = envDir();
  const dup = checkBefore(writeEnv(dir, ACC_ENTRIES.map(([k, v]) => (k === "WORKER_HOLD_PATH" ? [k, "/handoff"] : [k, v])), "dup.env"));
  assert.equal(dup.checks.acc_plan.ok, false);
  assert.equal(dup.checks.acc_plan.details.mount_paths_distinct, false);

  const trailing = checkBefore(writeEnv(dir, ACC_ENTRIES.map(([k, v]) => (k === "WORKER_TOKEN_PATH" ? [k, "/token/"] : [k, v])), "slash.env"));
  assert.equal(trailing.checks.acc_plan.details.mount_paths_valid, false);

  const otherHub = checkBefore(writeEnv(dir, ACC_ENTRIES.map(([k, v]) => (k === "HUB_TAILNET_NAME" ? [k, "other.example.test"] : [k, v])), "hub.env"));
  assert.equal(otherHub.checks.acc_plan.details.origin_matches_hub, false);

  const publicTarget = checkBefore(writeEnv(dir, ACC_ENTRIES.map(([k, v]) => (k === "WORKER_HOLD_TARGET" ? [k, "http://public.example.test:8104"] : [k, v])), "pub.env"));
  assert.equal(publicTarget.checks.acc_plan.details.targets_loopback, false);
});

test("a 443 handler under a different hostname fails t3_443_unchanged", () => {
  const dir = envDir();
  const before = join(dir, "before-443.json");
  writeFileSync(before, serveJson({ t3: { host: "old.example.test", target: "http://127.0.0.1:3000" } }));
  const env = writeEnv(dir, [["SERVE_BEFORE_JSON", toBashPath(before)]]);

  const renamed = checkAfter(env, makeShim({ serve: serveJson({ t3: { host: "new.example.test", target: "http://127.0.0.1:3000" } }) }));
  assert.equal(renamed.checks.t3_443_unchanged.ok, false, "a handler identical under another hostname must fail");
  assert.equal(renamed.checks.t3_443_unchanged.details.matches_before_snapshot, false);

  const same = checkAfter(env, makeShim({ serve: serveJson({ t3: { host: "old.example.test", target: "http://127.0.0.1:3000" } }) }));
  assert.equal(same.checks.t3_443_unchanged.ok, true);
  assert.equal(same.checks.t3_443_unchanged.details.matches_before_snapshot, true);
});

// ---- finding 3: every nginx proxy location, identity headers, access log ---------------------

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

// ---- findings 4 and 5: numeric validation, valid JSON on failure, fail-closed Serve and Funnel ----

test("numeric configuration is validated before arithmetic and an invalid value exits 2", () => {
  const dir = envDir();
  for (const [entries, label] of [
    [[["CERT_MIN_DAYS", "x1"]], "cert-days"],
    [[["PLAIN_HTTP_PORTS", "80a"]], "plain-port"],
    [[["WORKER_LOOPBACK_PORTS", "99999"]], "worker-port"],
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
  const env = writeEnv(dir, ACC_ENTRIES.concat([["SERVE_BEFORE_JSON", toBashPath(join(dir, "missing.json"))]]), "unreadable.env");
  const failing = makeShim({ serveFail: true });
  const after = checkAfter(env, failing);
  assert.equal(after.checks.serve_status.ok, false);
  assert.equal(after.checks.funnel_off.ok, false, "funnel must not default to off");
  assert.equal(after.checks.t3_443_unchanged.ok, false);
  assert.equal(after.checks.acc_serve_handlers.ok, false);

  const before = checkBefore(writeEnv(dir, ACC_ENTRIES, "unreadable-before.env"), makeShim({ serve: "not json at all" }));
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

// ---- finding 5: mapping comparison ---------------------------------------------------------------

test("the ACC mount map must equal the env mapping: exact paths and targets, no extras, exact hostname", () => {
  const dir = envDir();
  const before = join(dir, "before-map.json");
  writeFileSync(before, "{}");
  const env = writeEnv(dir, ACC_ENTRIES.concat([["SERVE_BEFORE_JSON", toBashPath(before)]]), "map.env");

  const match = checkAfter(env, makeShim({ serve: serveJson({ hub: "localhost", acc: "59871", mounts: ACC_MOUNTS }) }));
  assert.equal(match.checks.acc_serve_handlers.ok, true);
  assert.equal(match.checks.acc_serve_handlers.details.mounts_match_env, true);

  const wrongTarget = ACC_MOUNTS.map(([p, t]) => (p === "/hold" ? [p, "http://127.0.0.1:9999"] : [p, t]));
  const retarget = checkAfter(env, makeShim({ serve: serveJson({ hub: "localhost", acc: "59871", mounts: wrongTarget }) }));
  assert.equal(retarget.checks.acc_serve_handlers.ok, false, "a changed target must fail");

  const extra = checkAfter(env, makeShim({ serve: serveJson({ hub: "localhost", acc: "59871", mounts: ACC_MOUNTS.concat([["/extra", "http://127.0.0.1:8199"]]) }) }));
  assert.equal(extra.checks.acc_serve_handlers.ok, false, "an extra mount must fail");

  const hostname = checkAfter(env, makeShim({ serve: serveJson({ hub: "other.example.test", acc: "59871", mounts: ACC_MOUNTS }) }));
  assert.equal(hostname.checks.acc_serve_handlers.ok, false, "the same mounts under another hostname must fail");
});

// ---- finding 6: both secure-context URLs, full paths ----------------------------------------------

test("check.sh runs secure-context for BOTH the Desk URL and the connected website URL", () => {
  const dir = envDir();
  const before = join(dir, "sc-before.json");
  writeFileSync(before, "{}");
  const env = writeEnv(dir, ACC_ENTRIES.concat([
    ["SERVE_BEFORE_JSON", toBashPath(before)],
    ["SECURE_CONTEXT_DESK_URL", "https://desk.example.test/"],
    ["SECURE_CONTEXT_WEBSITE_URL", "https://site.example.test/azure"],
  ]), "sc.env");
  const report = checkAfter(env, makeShim({ serve: serveJson({ hub: "localhost", acc: "59871", mounts: ACC_MOUNTS }) }));
  const sc = report.checks.secure_context_browser;
  assert.equal(sc.ok, false, "the browser cannot run here, so the check must fail, not pass");
  assert.equal(sc.details.desk.ran, true, "the Desk URL must be run");
  assert.equal(sc.details.website.ran, true, "the website URL must be run");
  assert.equal(sc.details.desk.isSecureContext, false);
});

test("acceptance lines and the static checks cover both surfaces in the runbook", () => {
  const runbook = readFileSync(join(HERE, "..", "RUNBOOK.md"), "utf8");
  assert.match(runbook, /Both secure-context URLs pass/);
  assert.match(runbook, /public build is inert/);
  assert.match(runbook, /plain-HTTP ports expose no worker entry point/);
  assert.match(runbook, /\*\*A rename is not part of this runbook\.\*\*/);
  assert.doesNotMatch(runbook, /set -a; \. "\$ENV_FILE"/);
  assert.doesNotMatch(runbook, /--https="\$ACC_HTTPS_PORT" off\n/);
});
