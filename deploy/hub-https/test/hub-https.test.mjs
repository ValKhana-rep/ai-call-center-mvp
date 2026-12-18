// Hermetic tests for deploy/hub-https: argument handling for secure-context.mjs, and the
// argument, env-file and syntax behaviour of check.sh. No network, no browser, no Tailscale.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { spawnSync } from "node:child_process";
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
