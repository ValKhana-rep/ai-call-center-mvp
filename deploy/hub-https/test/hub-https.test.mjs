// Hermetic tests for deploy/hub-https: argument handling for secure-context.mjs, and the
// argument, env-file and syntax behaviour of check.sh. No network, no browser, no Tailscale.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { spawn, spawnSync } from "node:child_process";
import { createServer } from "node:http";
import { parseArgs, UsageError } from "../secure-context.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const CHECK_SH = join(HERE, "..", "check.sh");
const SECURE_CONTEXT = join(HERE, "..", "secure-context.mjs");
const BASH = process.env.BASH_BIN || "bash";

function runBash(args, { env = {}, cwd } = {}) {
  return spawnSync(BASH, args, {
    encoding: "utf8",
    cwd,
    env: { ...process.env, ...env },
    timeout: 60000,
  });
}

function toBashPath(p) {
  return p.replace(/\\/g, "/");
}

// ---- secure-context.mjs argument handling ------------------------------------------------------

test("parseArgs accepts one https origin and normalises it", () => {
  const r = parseArgs(["https://example.test:8443/some/path"]);
  assert.equal(r.origin, "https://example.test:8443");
  assert.equal(r.allowHttp, false);
});

test("parseArgs rejects plain http unless --allow-http is given", () => {
  assert.throws(() => parseArgs(["http://example.test"]), UsageError);
  const r = parseArgs(["http://example.test", "--allow-http"]);
  assert.equal(r.origin, "http://example.test");
  assert.equal(r.allowHttp, true);
});

test("parseArgs rejects zero or several positional origins", () => {
  assert.throws(() => parseArgs([]), UsageError);
  assert.throws(() => parseArgs(["https://a.test", "https://b.test"]), UsageError);
});

test("parseArgs rejects unknown options and non-URL input", () => {
  assert.throws(() => parseArgs(["https://a.test", "--headed"]), UsageError);
  assert.throws(() => parseArgs(["not a url"]), UsageError);
  assert.throws(() => parseArgs(["ftp://a.test"]), UsageError);
});

test("parseArgs rejects origins that carry credentials", () => {
  assert.throws(() => parseArgs(["https://user:pass@a.test"]), UsageError);
});

test("secure-context.mjs exits 2 on a usage error and prints no argument value", () => {
  const secret = "https://marker-value.invalid";
  const r = spawnSync(process.execPath, [SECURE_CONTEXT, secret, "--bogus"], { encoding: "utf8", timeout: 30000 });
  assert.equal(r.status, 2);
  assert.equal(r.stdout, "");
  assert.ok(!r.stderr.includes("marker-value"), "usage message must not echo the origin");
});

// ---- check.sh ----------------------------------------------------------------------------------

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
  const dir = mkdtempSync(join(tmpdir(), "hub-https-test-"));
  const envFile = join(dir, "hub-https.env");
  writeFileSync(envFile, "NOT_A_KEY=marker-secret-value-123\n");
  const r = runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", toBashPath(envFile)]);
  assert.equal(r.status, 2);
  assert.ok(!r.stderr.includes("marker-secret-value-123"));
  assert.ok(!r.stdout.includes("marker-secret-value-123"));
});

test("check.sh rejects a malformed env line without echoing it", () => {
  const dir = mkdtempSync(join(tmpdir(), "hub-https-test-"));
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

// ---- check.sh report behaviour (findings 1, 3, 4, 5 and the nginx header check) -----------------

const CHECK_FN_SAN = /^san_has_dns\(\) \{[\s\S]*?^\}$/m;

function envDir() {
  return mkdtempSync(join(tmpdir(), "hub-https-test-"));
}

function writeEnv(dir, entries, name = "hub-https.env") {
  const file = join(dir, name);
  writeFileSync(file, entries.map(([k, v]) => `${k}=${v}`).join("\n") + "\n");
  return toBashPath(file);
}

// Async spawn: the http server used by one test lives in this process and must keep serving while bash runs.
function runCheckAsync(args) {
  return new Promise((resolve, reject) => {
    const child = spawn(BASH, [toBashPath(CHECK_SH), ...args], { env: { ...process.env } });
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

function parseReport(r) {
  assert.ok(r.stdout.trim().length > 0, `no report on stdout; stderr length ${r.stderr.length}`);
  return JSON.parse(r.stdout); // throws (fails the test) on invalid JSON
}

test("check.sh emits valid JSON when ACC_HTTPS_PORT is empty and other port lists are set", () => {
  const dir = envDir();
  const env = writeEnv(dir, [
    ["ACC_HTTPS_PORT", ""],
    ["PLAIN_HTTP_PORTS", "8090,8091"],
    ["WORKER_LOOPBACK_PORTS", "8095"],
  ]);
  const r = runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", env]);
  const report = parseReport(r);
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
  const report = parseReport(runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", env]));
  assert.equal(report.checks.listeners.details.acc_https_listening, false);
  assert.equal(typeof report.checks.listeners.details.plain_http_1_listening, "boolean");
});

test("before phase skips origin-dependent checks when the ACC origin is not active", () => {
  const dir = envDir();
  // Port 59871 is not listening; the origin is a reserved .invalid name, so no network is needed or used.
  const env = writeEnv(dir, [
    ["ACC_HTTPS_PORT", "59871"],
    ["ACC_HTTPS_ORIGIN", "https://acc-origin.invalid:59871"],
    ["SAME_ORIGIN_PATHS", "/handoff,/hold"],
  ]);
  const report = parseReport(runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", env]));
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
  const report = parseReport(runBash([toBashPath(CHECK_SH), "--phase", "after", "--env", env]));
  assert.equal(report.checks.t3_443_unchanged.ok, false);
  assert.equal(report.checks.t3_443_unchanged.details.matches_before_snapshot, "missing-before-snapshot");
});

test("after phase fails t3_443_unchanged when SERVE_BEFORE_JSON is not set", () => {
  const dir = envDir();
  const env = writeEnv(dir, [["SERVE_BEFORE_JSON", ""]]);
  const report = parseReport(runBash([toBashPath(CHECK_SH), "--phase", "after", "--env", env]));
  assert.equal(report.checks.t3_443_unchanged.ok, false);
});

test("before phase reports t3_443_unchanged as n/a-before and passes", () => {
  const dir = envDir();
  const env = writeEnv(dir, [["SERVE_BEFORE_JSON", ""]]);
  const report = parseReport(runBash([toBashPath(CHECK_SH), "--phase", "before", "--env", env]));
  assert.equal(report.checks.t3_443_unchanged.ok, true);
  assert.equal(report.checks.t3_443_unchanged.details.matches_before_snapshot, "n/a-before");
});

test("san_has_dns accepts only an exact DNS entry", () => {
  const script = readFileSync(CHECK_SH, "utf8");
  const fn = script.match(CHECK_FN_SAN);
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

test("after phase same-origin paths fail on a 500 and pass on 200", async () => {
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
      ["SAME_ORIGIN_PATHS", "/ok,/boom"],
    ]);
    const failing = parseReport(await runCheckAsync(["--phase", "after", "--env", failEnv]));
    assert.equal(failing.checks.same_origin_paths.ok, false);
    assert.equal(failing.checks.same_origin_paths.details.path_2, 500);

    const passEnv = writeEnv(dir, [
      ["ACC_HTTPS_ORIGIN", origin],
      ["SAME_ORIGIN_PATHS", "/ok"],
    ], "pass.env");
    const passing = parseReport(await runCheckAsync(["--phase", "after", "--env", passEnv]));
    assert.equal(passing.checks.same_origin_paths.ok, true);
  } finally {
    server.close();
  }
});

test("nginx X-Forwarded-For check fails when the live config appends, passes when it overwrites", () => {
  const dir = envDir();
  const appendConf = join(dir, "append.conf");
  const overwriteConf = join(dir, "overwrite.conf");
  writeFileSync(appendConf, "location / {\n  proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n}\n");
  writeFileSync(overwriteConf, "location / {\n  proxy_set_header X-Forwarded-For $remote_addr;\n}\n");
  const bad = parseReport(runBash([toBashPath(CHECK_SH), "--phase", "after", "--env", writeEnv(dir, [["NGINX_LIVE_CONF_FILE", toBashPath(appendConf)]])]));
  assert.equal(bad.checks.nginx_forwarded_for.ok, false);
  assert.equal(bad.checks.nginx_forwarded_for.details.appends_forwarded_for, true);
  const good = parseReport(runBash([toBashPath(CHECK_SH), "--phase", "after", "--env", writeEnv(dir, [["NGINX_LIVE_CONF_FILE", toBashPath(overwriteConf)]], "good.env")]));
  assert.equal(good.checks.nginx_forwarded_for.ok, true);
});
