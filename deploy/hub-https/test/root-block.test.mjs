// Tests for the owner's root block in RUNBOOK.md (the "OWNER ROOT BLOCK"). The block is extracted from the runbook
// and run as a script with a fake `tailscale` (a stateful Serve config in a temp file), a fake `ss`, and a fake `id`
// placed first on PATH. The block's own values are replaced by test values at the top; nothing else in the block is
// changed. The fakes log every call, so each test can check the commands the block sent.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync, statSync, existsSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname, delimiter } from "node:path";
import { fileURLToPath } from "node:url";
import { spawnSync } from "node:child_process";

const HERE = dirname(fileURLToPath(import.meta.url));
const RUNBOOK = join(HERE, "..", "RUNBOOK.md");
const BASH = process.env.BASH_BIN || "bash";
const HUB = "acc-test-hub.tailnet.test";
const ACC = "59871";

const FAKE_TAILSCALE = `#!/usr/bin/env node
const fs = require("fs");
const args = process.argv.slice(2);
const cfgPath = process.env.FAKE_CONFIG;
const hub = process.env.FAKE_HUB;
fs.appendFileSync(process.env.FAKE_LOG, args.join(" ") + "\\n");
const counter = (name) => {
  const file = cfgPath + "." + name;
  const n = fs.existsSync(file) ? Number(fs.readFileSync(file, "utf8")) + 1 : 1;
  fs.writeFileSync(file, String(n));
  return n;
};
const load = () => JSON.parse(fs.readFileSync(cfgPath, "utf8"));
const save = (c) => fs.writeFileSync(cfgPath, JSON.stringify(c));
const mutate443 = () => { const c = load(); c.Web[hub + ":443"].Handlers["/"].Proxy = "http://127.0.0.1:9999"; save(c); };
const optValue = (name) => { const a = args.find((x) => x.startsWith(name + "=")); return a ? a.slice(name.length + 1) : null; };
const pathArg = () => args[args.indexOf("--set-path") + 1];
const counterValue = (name) => { const file = cfgPath + "." + name; return fs.existsSync(file) ? Number(fs.readFileSync(file, "utf8")) : 0; };
// Sends the named signal (SIGINT by default) to the nearest bash above this process, as the owner's terminal would.
const sigint = () => {
  let pid = process.ppid;
  for (let i = 0; i < 8 && pid > 1; i++) {
    if (fs.readFileSync("/proc/" + pid + "/comm", "utf8").trim() === "bash") { process.kill(pid, process.env.FAKE_SIGNAL_NAME || "SIGINT"); return; }
    pid = Number(fs.readFileSync("/proc/" + pid + "/stat", "utf8").split(") ")[1].split(" ")[1]);
  }
};
if (args[0] === "version") { console.log("1.104.7"); process.exit(0); }
if (args[0] === "serve" && args[1] === "status") {
  if (process.env.FAKE_STATUS === "fail") process.exit(1);
  if (process.env.FAKE_STATUS_FAIL_AFTER_ADDS && counterValue("adds") >= Number(process.env.FAKE_STATUS_FAIL_AFTER_ADDS)) process.exit(1);
  if (process.env.FAKE_STATUS === "junk") { console.log("not json"); process.exit(0); }
  process.stdout.write(fs.readFileSync(cfgPath, "utf8"));
  process.exit(0);
}
if (args[0] === "serve" && args.includes("--bg")) {
  const https = optValue("--https"); const p = pathArg(); const target = args[args.length - 1];
  if (process.env.FAKE_HANG_ADD === p) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 30000);
  if (process.env.FAKE_FAIL_ADD === p) { console.log("serve failed"); process.exit(1); }
  const c = load(); const key = hub + ":" + https;
  c.Web[key] = c.Web[key] || { Handlers: {} };
  c.Web[key].Handlers[p] = { Proxy: target };
  c.TCP[https] = { HTTPS: true };
  save(c);
  console.log("Serve started (status text, never a config)");
  const n = counter("adds");
  if (String(n) === process.env.FAKE_MUTATE_AFTER_ADDS) mutate443();
  if (String(n) === process.env.FAKE_SIGINT_AFTER_ADDS) sigint();
  if (process.env.FAKE_APPLY_EXIT1 === p) { console.log("serve failed after the change"); process.exit(1); }
  process.exit(0);
}
if (args[0] === "serve" && args.includes("off")) {
  const https = optValue("--https"); const p = pathArg();
  if (process.env.FAKE_FAIL_OFF === p) { console.log("serve failed"); process.exit(1); }
  const c = load(); const key = hub + ":" + https;
  // Like the real program: an off for a path that has no mount fails, and changes nothing.
  if (!c.Web || !c.Web[key] || !c.Web[key].Handlers[p]) { console.log("no such serve config"); process.exit(1); }
  if (c.Web[key]) {
    delete c.Web[key].Handlers[p];
    if (Object.keys(c.Web[key].Handlers).length === 0) { delete c.Web[key]; delete c.TCP[https]; }
  }
  save(c);
  const n = counter("offs");
  if (String(n) === process.env.FAKE_MUTATE_AFTER_OFFS) mutate443();
  process.exit(0);
}
process.exit(1);
`;

const FAKE_SS = `#!/usr/bin/env bash
[ "\${FAKE_SS_FAIL:-0}" = 1 ] && exit 1
for p in \${FAKE_SS_PORTS//,/ }; do
  case "$*" in *":$p"*) echo "LISTEN 0 128 127.0.0.1:$p 0.0.0.0:*" ;; esac
done
exit 0
`;

const FAKE_ID = `#!/usr/bin/env bash
if [ "$1" = -u ]; then echo "\${FAKE_UID:-0}"; exit 0; fi
exec /usr/bin/id "$@"
`;

// A stat that reports root as the owner (FAKE_OWNER overrides) and the real mode (FAKE_MODE overrides), for the
// owner check of the state directory's parent.
const FAKE_STAT = `#!/usr/bin/env bash
if [ "$1" = -c ] && [ "$2" = '%u %a' ]; then
  echo "\${FAKE_OWNER:-0} \${FAKE_MODE:-$(/usr/bin/stat -c %a "$3")}"
  exit 0
fi
exec /usr/bin/stat "$@"
`;

const VALUES = {
  TS_TIMEOUT: "60",
  ACC_PORT: ACC,
  HUB_NAME: HUB,
  DESK_TARGET: "http://127.0.0.1:8101",
  HANDOFF_PATH: "/acc-worker/handoff",
  HANDOFF_TARGET: "http://127.0.0.1:8103/handoff",
  TOKEN_PATH: "/azure-haven/api/call-token",
  TOKEN_TARGET: "http://127.0.0.1:8105/azure-haven/api/call-token",
  ECHO_TARGET: "http://127.0.0.1:8109",
  SCRATCH: "/acc-probe-ab12",
};
const PLAN = {
  "/": VALUES.DESK_TARGET,
  [VALUES.HANDOFF_PATH]: VALUES.HANDOFF_TARGET,
  [VALUES.TOKEN_PATH]: VALUES.TOKEN_TARGET,
};

// The initial Serve config: the T3 Code handler on 443, and nothing on the ACC port.
function initialConfig(extra = {}) {
  const base = {
    TCP: { 443: { HTTPS: true } },
    Web: { [HUB + ":443"]: { Handlers: { "/": { Proxy: "http://127.0.0.1:3000" } } } },
    AllowFunnel: {},
  };
  for (const [key, value] of Object.entries(extra)) base[key] = { ...(base[key] || {}), ...value };
  return base;
}

function extractBlock() {
  const text = readFileSync(RUNBOOK, "utf8");
  const at = text.indexOf("# OWNER ROOT BLOCK.");
  assert.ok(at >= 0, "the runbook has no OWNER ROOT BLOCK");
  const open = "```bash\n";
  const start = text.lastIndexOf(open, at) + open.length;
  const end = text.indexOf("\n```", at);
  assert.ok(end > start, "the root block is not closed");
  return text.slice(start, end) + "\n";
}

const toBash = (p) => p.replace(/\\/g, "/");

// A window is one owner window: a config, a log, a state directory and the fakes. Several runs share it.
function newWindow(initial = initialConfig()) {
  const dir = mkdtempSync(join(tmpdir(), "root-block-"));
  const bin = join(dir, "bin");
  mkdirSync(bin);
  writeFileSync(join(bin, "tailscale"), FAKE_TAILSCALE, { mode: 0o755 });
  writeFileSync(join(bin, "ss"), FAKE_SS, { mode: 0o755 });
  writeFileSync(join(bin, "id"), FAKE_ID, { mode: 0o755 });
  writeFileSync(join(bin, "stat"), FAKE_STAT, { mode: 0o755 });
  const cfg = join(dir, "config.json");
  writeFileSync(cfg, JSON.stringify(initial));
  const log = join(dir, "calls.log");
  writeFileSync(log, "");
  return { dir, bin, cfg, log, state: join(dir, "state") };
}

// Runs the block once with the given mode and values, and returns the output, the new config and the calls.
// Every run is also checked for the rules that hold for all runs (see assertRules).
function runRoot(win, { mode, values = {}, env = {} }) {
  let text = extractBlock();
  writeFileSync(win.log, ""); // the calls of this run only
  const all = { ...VALUES, STATE: win.state, ...values, MODE: mode };
  for (const [key, value] of Object.entries(all)) {
    const line = new RegExp(`^${key}=.*$`, "m");
    assert.match(text, line, `the block has no top value ${key}`);
    text = text.replace(line, `${key}=${value}`);
  }
  const script = join(win.dir, `block-${Math.random().toString(36).slice(2)}.sh`);
  writeFileSync(script, text);
  const r = spawnSync(BASH, [toBash(script)], {
    encoding: "utf8",
    timeout: 60000,
    env: {
      ...process.env,
      PATH: win.bin + delimiter + (process.env.PATH || ""),
      FAKE_CONFIG: win.cfg,
      FAKE_LOG: win.log,
      FAKE_HUB: HUB,
      FAKE_SS_PORTS: "",
      ...env,
    },
  });
  const result = {
    status: r.status,
    stdout: r.stdout,
    stderr: r.stderr,
    calls: readFileSync(win.log, "utf8").split("\n").filter(Boolean),
    config: JSON.parse(readFileSync(win.cfg, "utf8")),
  };
  assertRules(result);
  return result;
}

// The rules for every run: fixed output lines only, no name, address, target or port in the output, no reset, no
// funnel change, no command for 443, and every off names its path.
function assertRules(result) {
  const out = result.stdout + result.stderr;
  for (const line of result.stdout.split("\n").filter(Boolean)) {
    assert.match(line, /^(PASS|FAIL|STOP) [a-z0-9-]+$/, `output line is not a fixed token: ${line}`);
  }
  assert.equal(result.stderr, "", "nothing on stderr");
  for (const forbidden of [HUB, "127.0.0.1", "8101", "8103", "8105", "8109", ACC, "acc-probe"]) {
    assert.ok(!out.includes(forbidden), `output must not contain ${forbidden}`);
  }
  for (const call of result.calls) {
    assert.ok(!/(^| )reset( |$)/.test(call), `no reset: ${call}`);
    assert.ok(!/funnel/.test(call), `no funnel command: ${call}`);
    assert.ok(!/--https=443( |$)/.test(call), `no command for 443: ${call}`);
    if (/ off$/.test(call)) assert.ok(/--set-path /.test(call), `an off must name its path: ${call}`);
  }
}

function lines(result) {
  return result.stdout.split("\n").filter(Boolean);
}

function mount(config, port = ACC) {
  const key = HUB + ":" + port;
  return Object.fromEntries(Object.entries(((config.Web || {})[key] || {}).Handlers || {}).map(([p, v]) => [p, v.Proxy]));
}

function offPaths(result) {
  return result.calls.filter((c) => / off$/.test(c)).map((c) => c.split("--set-path ")[1]);
}

function runWith(win, mode, options = {}) {
  return runRoot(win, { mode, ...options });
}

test("root block: snapshot saves the config root-only, and prints only PASS snapshot-saved", () => {
  const win = newWindow();
  const r = runWith(win, "snapshot");
  assert.equal(r.status, 0, r.stdout);
  assert.deepEqual(lines(r), ["PASS snapshot-saved"]);
  assert.equal(statSync(win.state).mode & 0o777, 0o700);
  assert.equal(statSync(join(win.state, "serve-before.json")).mode & 0o777, 0o600);
  assert.deepEqual(r.calls, ["serve status --json"], "snapshot only reads");
});

test("root block: a second snapshot in the same window is refused and changes nothing", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  const again = runWith(win, "snapshot");
  assert.equal(again.status, 1);
  assert.deepEqual(lines(again), ["STOP state-exists"]);
  assert.deepEqual(again.calls, []);
});

test("root block: apply adds exactly the planned mounts, keeps 443 and proves the result", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  const r = runWith(win, "apply");
  assert.equal(r.status, 0, r.stdout);
  assert.deepEqual(lines(r), ["PASS add-1", "PASS add-2", "PASS add-3", "PASS apply-proved"]);
  assert.deepEqual(mount(r.config), PLAN);
  assert.equal(r.config.Web[HUB + ":443"].Handlers["/"].Proxy, "http://127.0.0.1:3000", "443 is unchanged");
  assert.equal(r.calls.filter((c) => c.startsWith("serve --bg")).length, 3);
});

test("root block: verify passes after apply and fails when 443 changes afterwards", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  runWith(win, "apply");
  const ok = runWith(win, "verify");
  assert.equal(ok.status, 0, ok.stdout);
  assert.deepEqual(lines(ok), ["PASS verify-proved"]);
  const c = JSON.parse(readFileSync(win.cfg, "utf8"));
  c.Web[HUB + ":443"].Handlers["/"].Proxy = "http://127.0.0.1:9999";
  writeFileSync(win.cfg, JSON.stringify(c));
  const bad = runWith(win, "verify");
  assert.equal(bad.status, 1);
  assert.deepEqual(lines(bad), ["STOP config-changed-outside-acc"]);
});

test("root block: rollback removes only the planned mounts and proves the config equals the snapshot", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  runWith(win, "apply");
  const r = runWith(win, "rollback");
  assert.equal(r.status, 0, r.stdout);
  assert.deepEqual(lines(r), ["PASS off-rollback", "PASS off-rollback", "PASS off-rollback", "PASS rollback-proved"]);
  assert.deepEqual(r.config, initialConfig());
  assert.deepEqual(offPaths(r), ["/ off", `${VALUES.HANDOFF_PATH} off`, `${VALUES.TOKEN_PATH} off`]);
});

test("root block: rollback refuses a foreign mount on the ACC port and removes nothing", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  runWith(win, "apply");
  const c = JSON.parse(readFileSync(win.cfg, "utf8"));
  c.Web[HUB + ":" + ACC].Handlers["/foreign"] = { Proxy: "http://127.0.0.1:8199" };
  writeFileSync(win.cfg, JSON.stringify(c));
  const r = runWith(win, "rollback");
  assert.equal(r.status, 1);
  assert.deepEqual(lines(r), ["STOP unexpected-acc-mount"]);
  assert.deepEqual(offPaths(r), [], "no off was sent");
});

test("root block: a change to 443 during the rollback stops it, and 443 is not touched", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  runWith(win, "apply");
  const r = runWith(win, "rollback", { env: { FAKE_MUTATE_AFTER_OFFS: "1" } });
  assert.equal(r.status, 1);
  assert.deepEqual(lines(r), ["PASS off-rollback", "PASS off-rollback", "PASS off-rollback", "STOP config-changed-outside-acc"]);
  assert.equal(r.config.Web[HUB + ":443"].Handlers["/"].Proxy, "http://127.0.0.1:9999", "the foreign 443 value stays as it is");
  assert.ok(!r.calls.some((x) => x.includes("--https=443")));
});

test("root block: a second apply in the same window is refused, because the ACC port is in use", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  runWith(win, "apply");
  const r = runWith(win, "apply");
  assert.equal(r.status, 1);
  assert.deepEqual(lines(r), ["STOP acc-port-in-use"]);
  assert.ok(!r.calls.some((x) => x.startsWith("serve --bg")), "no add was sent");
});

const USED_FORMS = [
  ["a Web entry on the ACC port", { Web: { [HUB + ":" + ACC]: { Handlers: { "/x": { Proxy: "http://127.0.0.1:1" } } } } }],
  ["a TCP entry on the ACC port", { TCP: { 443: { HTTPS: true }, [ACC]: { HTTPS: true } } }],
  ["a foreground Web entry on the ACC port", { Foreground: { sess: { Web: { [HUB + ":" + ACC]: { Handlers: { "/x": { Proxy: "http://127.0.0.1:1" } } } } } } }],
  ["a services entry on the ACC port", { Services: { svc: { TCP: { [ACC]: { HTTPS: true } } } } }],
  ["an AllowFunnel key on the ACC port (off)", { AllowFunnel: { [HUB + ":" + ACC]: false } }],
];
for (const [label, extra] of USED_FORMS) {
  test(`root block: ${label} stops the snapshot and nothing is added`, () => {
    const win = newWindow(initialConfig(extra));
    const r = runWith(win, "snapshot");
    assert.equal(r.status, 1);
    assert.deepEqual(lines(r), ["STOP acc-port-in-use"]);
    assert.ok(!r.calls.some((x) => x.startsWith("serve --bg")));
  });
}

test("root block: a listener already on the ACC port stops the snapshot", () => {
  const win = newWindow();
  const r = runWith(win, "snapshot", { env: { FAKE_SS_PORTS: ACC } });
  assert.equal(r.status, 1);
  assert.deepEqual(lines(r), ["STOP acc-port-listening"]);
});

test("root block: Funnel on for any entry stops the snapshot", () => {
  const win = newWindow(initialConfig({ AllowFunnel: { [HUB + ":443"]: true } }));
  const r = runWith(win, "snapshot");
  assert.deepEqual(lines(r), ["STOP funnel-on"]);
});

test("root block: a missing 443 handler stops the snapshot", () => {
  const win = newWindow({ TCP: {}, Web: {}, AllowFunnel: {} });
  const r = runWith(win, "snapshot");
  assert.deepEqual(lines(r), ["STOP 443-missing"]);
});

test("root block: an unreadable status stops before any change", () => {
  const win = newWindow();
  const r = runWith(win, "snapshot", { env: { FAKE_STATUS: "fail" } });
  assert.deepEqual(lines(r), ["STOP status-unreadable"]);
  assert.ok(!existsSync(join(win.state, "serve-before.json")));
});

test("root block: a status that is not JSON stops the snapshot", () => {
  const win = newWindow();
  const r = runWith(win, "snapshot", { env: { FAKE_STATUS: "junk" } });
  assert.deepEqual(lines(r), ["STOP config-unparseable"]);
});

test("root block: an add that fails in the middle is undone for our mounts only, and the config is the snapshot again", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  const r = runWith(win, "apply", { env: { FAKE_FAIL_ADD: VALUES.TOKEN_PATH } });
  assert.equal(r.status, 1);
  assert.deepEqual(lines(r), ["PASS add-1", "PASS add-2", "FAIL add-failed", "PASS undone", "STOP add-failed"]);
  assert.deepEqual(r.config, initialConfig());
  assert.deepEqual(offPaths(r), ["/ off", `${VALUES.HANDOFF_PATH} off`]);
});

test("root block: a removal that fails during the undo is reported, the undo goes on, and the last line is mounts-may-remain", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  const r = runWith(win, "apply", { env: { FAKE_FAIL_ADD: VALUES.TOKEN_PATH, FAKE_FAIL_OFF: "/" } });
  assert.equal(r.status, 1);
  assert.deepEqual(lines(r), ["PASS add-1", "PASS add-2", "FAIL add-failed", "FAIL off-failed", "STOP mounts-may-remain"]);
  assert.deepEqual(offPaths(r), ["/ off", `${VALUES.HANDOFF_PATH} off`], "the removal after the failed one was still tried");
  assert.deepEqual(Object.keys(mount(r.config)), ["/"], "only the mount whose removal failed is left");
  assert.ok(!r.stdout.includes("PASS undone"));
});

test("root block: a change to 443 during the apply removes only our mounts, does not touch 443, and says the undo is not provable", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  const r = runWith(win, "apply", { env: { FAKE_MUTATE_AFTER_ADDS: "2" } });
  assert.equal(r.status, 1);
  assert.deepEqual(lines(r), ["PASS add-1", "PASS add-2", "PASS add-3", "FAIL config-changed-outside-acc", "STOP mounts-may-remain"]);
  assert.equal(r.config.Web[HUB + ":443"].Handlers["/"].Proxy, "http://127.0.0.1:9999", "443 keeps the foreign change");
  assert.deepEqual(Object.keys(mount(r.config)), [], "our three mounts are removed");
  const offs = r.calls.filter((c) => / off$/.test(c));
  assert.equal(offs.length, 3);
  assert.ok(!r.calls.some((c) => c.includes("--https=443")));
});

test("root block: trial adds the two scratch mounts, and trial-off removes them again", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  const t = runWith(win, "trial");
  assert.equal(t.status, 0, t.stdout);
  assert.deepEqual(lines(t), ["PASS add-1", "PASS add-2", "PASS trial-proved"]);
  assert.equal(Object.keys(mount(t.config)).length, 2);
  assert.ok(existsSync(join(win.state, "version.txt")), "the tailscale version is recorded in the state directory");
  const off = runWith(win, "trial-off");
  assert.equal(off.status, 0, off.stdout);
  assert.deepEqual(off.config, initialConfig());
});

test("root block: a placeholder or an invalid value stops before any tailscale call", () => {
  const cases = [
    [{ ACC_PORT: "443" }, "value-acc-port"],
    [{ ACC_PORT: "abc" }, "value-acc-port"],
    [{ ACC_PORT: "70000" }, "value-acc-port"],
    [{ ACC_PORT: "08443" }, "value-acc-port"],
    [{ HUB_NAME: "CHANGE_ME" }, "value-hub-name"],
    [{ DESK_TARGET: "http://127.0.0.1:8101/" }, "value-desk-target"],
    [{ DESK_TARGET: "http://public.example.test:8101" }, "value-desk-target"],
    [{ HANDOFF_PATH: "/acc-worker" }, "value-handoff-path"],
    [{ HANDOFF_TARGET: "http://127.0.0.1:8103" }, "value-handoff-target"],
    [{ TOKEN_TARGET: "http://127.0.0.1:8105/azure-haven/api" }, "value-token-target"],
    [{ TOKEN_PATH: "/" }, "value-token-path"],
    [{ ECHO_TARGET: "http://127.0.0.1:8109/" }, "value-echo-target"],
    [{ SCRATCH: "/acc-probe-x" }, "value-scratch"],
  ];
  // Each value is checked in the modes that use it: the plan values in apply, the trial values in trial.
  const modeFor = (values) => {
    if (Object.keys(values).some((k) => ["SCRATCH", "ECHO_TARGET"].includes(k))) return "trial";
    if (Object.keys(values).some((k) => ["DESK_TARGET", "HANDOFF_PATH", "HANDOFF_TARGET", "TOKEN_PATH", "TOKEN_TARGET"].includes(k))) return "apply";
    return "snapshot";
  };
  for (const [values, token] of cases) {
    const win = newWindow();
    const r = runWith(win, modeFor(values), { values });
    assert.equal(r.status, 1, JSON.stringify(values));
    assert.deepEqual(lines(r), [`STOP ${token}`], JSON.stringify(values));
    assert.deepEqual(r.calls, [], JSON.stringify(values));
  }
});

test("root block: a run by an account that is not root stops before anything", () => {
  const win = newWindow();
  const r = runWith(win, "snapshot", { env: { FAKE_UID: "1000" } });
  assert.deepEqual(lines(r), ["STOP not-root"]);
  assert.deepEqual(r.calls, []);
});

test("root block: the block names no file of a checkout and runs python only as /usr/bin/python3 -I", () => {
  const block = extractBlock();
  assert.doesNotMatch(block, /deploy\/|check\.sh|\$HOME|\bsource\b|\.env\b/);
  const pythons = block.match(/[\w/.-]*python3\b[^\n]{0,4}/g) || [];
  assert.ok(pythons.length >= 2);
  for (const p of pythons) assert.match(p, /^\/usr\/bin\/python3 -I/, p);
  assert.doesNotMatch(block, /tailscale (set|up|down|logout|reset|funnel)\b/);
});

// Cases that the removed check.sh Serve checks covered; each one is a verify or snapshot run on a changed config.
function applied() {
  const win = newWindow();
  runWith(win, "snapshot");
  runWith(win, "apply");
  return win;
}
function editConfig(win, edit) {
  const c = JSON.parse(readFileSync(win.cfg, "utf8"));
  edit(c);
  writeFileSync(win.cfg, JSON.stringify(c));
}

test("root block: verify fails on a foreground entry on the ACC port", () => {
  const win = applied();
  editConfig(win, (c) => {
    c.Foreground = { sess: { Web: { [HUB + ":" + ACC]: { Handlers: { "/x": { Proxy: "http://127.0.0.1:1" } } } } } };
  });
  const r = runWith(win, "verify");
  assert.deepEqual(lines(r), ["STOP acc-mounts-differ"]);
});

test("root block: verify fails when the ACC port is a TCP forward, or has no HTTPS listener entry", () => {
  const forward = applied();
  editConfig(forward, (c) => { c.TCP[ACC] = { TCPForward: "127.0.0.1:1" }; });
  assert.deepEqual(lines(runWith(forward, "verify")), ["STOP acc-mounts-differ"]);
  const nolistener = applied();
  editConfig(nolistener, (c) => { delete c.TCP[ACC]; });
  assert.deepEqual(lines(runWith(nolistener, "verify")), ["STOP acc-mounts-differ"]);
});

test("root block: verify fails on a wrong target, an extra mount, or the same mounts under another hostname", () => {
  const wrong = applied();
  editConfig(wrong, (c) => { c.Web[HUB + ":" + ACC].Handlers[VALUES.TOKEN_PATH].Proxy = "http://127.0.0.1:9999"; });
  assert.deepEqual(lines(runWith(wrong, "verify")), ["STOP acc-mounts-differ"]);
  const extra = applied();
  editConfig(extra, (c) => { c.Web[HUB + ":" + ACC].Handlers["/extra"] = { Proxy: "http://127.0.0.1:8199" }; });
  assert.deepEqual(lines(runWith(extra, "verify")), ["STOP acc-mounts-differ"]);
  const host = applied();
  editConfig(host, (c) => { c.Web["other.tailnet.test:" + ACC] = c.Web[HUB + ":" + ACC]; delete c.Web[HUB + ":" + ACC]; });
  assert.deepEqual(lines(runWith(host, "verify")), ["STOP acc-mounts-differ"]);
});

test("root block: verify fails when 443 is missing", () => {
  const win = applied();
  editConfig(win, (c) => { delete c.Web[HUB + ":443"]; delete c.TCP["443"]; });
  assert.deepEqual(lines(runWith(win, "verify")), ["STOP acc-mounts-differ"]);
});

test("root block: a 443 handler under another hostname stops the snapshot", () => {
  const win = newWindow({ TCP: { 443: { HTTPS: true } }, Web: { "other.tailnet.test:443": { Handlers: { "/": { Proxy: "http://127.0.0.1:3000" } } } }, AllowFunnel: {} });
  assert.deepEqual(lines(runWith(win, "snapshot")), ["STOP 443-missing"]);
});

test("root block: rollback, verify and apply refuse to run in a window without a snapshot", () => {
  for (const mode of ["rollback", "verify", "apply"]) {
    const win = newWindow();
    const r = runWith(win, mode);
    assert.equal(r.status, 1, mode);
    assert.deepEqual(lines(r), ["STOP no-snapshot"], mode);
    assert.deepEqual(r.calls, [], mode);
  }
});

// ---- round 4: the undo is one attempt-by-attempt undo with a whole-config proof; the values are checked per mode.

test("root block: a third add that is applied but exits 1 is removed with its TCP entry, and the config is the snapshot again", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  const r = runWith(win, "apply", { env: { FAKE_APPLY_EXIT1: VALUES.TOKEN_PATH } });
  assert.equal(r.status, 1);
  assert.deepEqual(lines(r), ["PASS add-1", "PASS add-2", "FAIL add-failed", "PASS undone", "STOP add-failed"]);
  assert.deepEqual(r.config, initialConfig(), "the mount and the TCP entry of the third add are gone");
});

test("root block: an add that hangs past the timeout counts as failed, and is undone", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  const r = runWith(win, "apply", { values: { TS_TIMEOUT: "1" }, env: { FAKE_HANG_ADD: VALUES.TOKEN_PATH } });
  assert.equal(r.status, 1);
  assert.deepEqual(lines(r), ["PASS add-1", "PASS add-2", "FAIL add-failed", "PASS undone", "STOP add-failed"]);
  assert.deepEqual(r.config, initialConfig());
});

test("root block: an interrupt during an add undoes the attempted mounts, then stops on the interrupt", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  const r = runWith(win, "apply", { env: { FAKE_SIGINT_AFTER_ADDS: "2" } });
  assert.equal(r.status, 1);
  assert.deepEqual(lines(r), ["PASS add-1", "PASS undone", "STOP interrupted"]);
  assert.deepEqual(r.config, initialConfig());
});

test("root block: a status that is unreadable after the adds is not reported as undone", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  const r = runWith(win, "apply", { env: { FAKE_STATUS_FAIL_AFTER_ADDS: "3" } });
  assert.equal(r.status, 1);
  assert.deepEqual(lines(r), ["PASS add-1", "PASS add-2", "PASS add-3", "STOP mounts-may-remain"]);
  assert.deepEqual(offPaths(r), ["/ off", `${VALUES.HANDOFF_PATH} off`, `${VALUES.TOKEN_PATH} off`], "each attempted path was tried");
});

test("root block: a failed snapshot leaves no state directory, so the snapshot can be run again", () => {
  const win = newWindow();
  const r = runWith(win, "snapshot", { env: { FAKE_SS_PORTS: ACC } });
  assert.deepEqual(lines(r), ["STOP acc-port-listening"]);
  assert.ok(!existsSync(win.state), "no state directory is left");
  const again = runWith(win, "snapshot");
  assert.deepEqual(lines(again), ["PASS snapshot-saved"]);
});

test("root block: a status file that cannot be written stops the trial before any tailscale call", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  mkdirSync(join(win.state, "serve-now.json.tmp"));
  const r = runWith(win, "trial");
  assert.equal(r.status, 1);
  assert.deepEqual(lines(r), ["STOP status-unreadable"]);
  assert.deepEqual(r.calls, [], "no tailscale call: the status file could not be opened, so the status was not run");
});

test("root block: a foreground handler on 443 stops the snapshot", () => {
  const win = newWindow(initialConfig({ Foreground: { sess: { Web: { [HUB + ":443"]: { Handlers: { "/": { Proxy: "http://127.0.0.1:1" } } } } } } }));
  const r = runWith(win, "snapshot");
  assert.deepEqual(lines(r), ["STOP 443-in-foreground"]);
  assert.ok(!existsSync(join(win.state, "serve-before.json")));
});

test("root block: rollback with an orphan TCP entry on the ACC port stops, and removes nothing", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  editConfig(win, (c) => {
    c.TCP[ACC] = { HTTPS: true };
  });
  const r = runWith(win, "rollback");
  assert.equal(r.status, 1);
  assert.deepEqual(lines(r), ["STOP acc-port-not-empty"]);
  assert.deepEqual(offPaths(r), []);
});

test("root block: rollback refuses an AllowFunnel key on the ACC port and removes nothing", () => {
  const win = applied();
  editConfig(win, (c) => {
    c.AllowFunnel = { [HUB + ":" + ACC]: true };
  });
  const r = runWith(win, "rollback");
  assert.deepEqual(lines(r), ["STOP unexpected-acc-mount"]);
  assert.deepEqual(offPaths(r), []);
});

test("root block: trial-off with another valid scratch path stops while the trial mounts are live, and removes nothing", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  assert.deepEqual(lines(runWith(win, "trial")), ["PASS add-1", "PASS add-2", "PASS trial-proved"]);
  const r = runWith(win, "trial-off", { values: { SCRATCH: "/acc-probe-zz99" } });
  assert.deepEqual(lines(r), ["STOP unexpected-acc-mount"]);
  assert.deepEqual(offPaths(r), []);
  assert.equal(Object.keys(mount(r.config)).length, 2, "the trial mounts are still there");
});

test("root block: a state directory whose parent is writable by others, or not owned by root, stops before any call", () => {
  for (const env of [{ FAKE_MODE: "777" }, { FAKE_OWNER: "1000" }]) {
    const win = newWindow();
    const r = runWith(win, "snapshot", { env, values: { STATE: join(win.dir, "acc-state") } });
    assert.deepEqual(lines(r), ["STOP value-state-parent"], JSON.stringify(env));
    assert.deepEqual(r.calls, [], JSON.stringify(env));
  }
});

test("root block: a state path that still has the placeholder stops before any call", () => {
  const win = newWindow();
  const r = runWith(win, "snapshot", { values: { STATE: "/root/acc-serve-CHANGE_ME" } });
  assert.deepEqual(lines(r), ["STOP value-state-path"]);
  assert.deepEqual(r.calls, []);
});

test("root block: each mode checks only the values it uses", () => {
  const win = newWindow();
  const placeholders = { DESK_TARGET: "CHANGE_ME", HANDOFF_PATH: "CHANGE_ME", HANDOFF_TARGET: "CHANGE_ME", TOKEN_PATH: "CHANGE_ME", TOKEN_TARGET: "CHANGE_ME" };
  assert.deepEqual(lines(runWith(win, "snapshot", { values: placeholders })), ["PASS snapshot-saved"]);
  assert.deepEqual(lines(runWith(win, "trial", { values: placeholders })), ["PASS add-1", "PASS add-2", "PASS trial-proved"]);
  const off = runWith(win, "trial-off", { values: placeholders });
  assert.deepEqual(lines(off), ["PASS off-trial-off", "PASS off-trial-off", "PASS trial-off-proved"]);
});

test("round 5 P2: a QUIT during an add (Ctrl-\\) is handled like an interrupt: the attempted mounts are undone and the last line is the cause", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  const r = runWith(win, "apply", { env: { FAKE_SIGINT_AFTER_ADDS: "2", FAKE_SIGNAL_NAME: "SIGQUIT" } });
  assert.equal(r.status, 1);
  assert.deepEqual(lines(r), ["PASS add-1", "PASS undone", "STOP interrupted"]);
  assert.deepEqual(r.config, initialConfig());
});

test("round 5 P2: a stop signal (TSTP, Ctrl-Z) during the run is ignored, so the run reaches its last line", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  const r = runWith(win, "apply", { env: { FAKE_SIGINT_AFTER_ADDS: "2", FAKE_SIGNAL_NAME: "SIGTSTP" } });
  assert.equal(r.status, 0, r.stdout);
  assert.deepEqual(lines(r), ["PASS add-1", "PASS add-2", "PASS add-3", "PASS apply-proved"]);
  assert.deepEqual(mount(r.config), PLAN);
});

test("round 5 P1: every tailscale call in the block reads stdin from /dev/null, so an interactive shell does not feed it", () => {
  const calls = extractBlock().split("\n").filter((l) => /^\s*(\S.*\s)?tailscale (serve|version)\b/.test(l) && !l.trimStart().startsWith("#"));
  assert.ok(calls.length >= 4, `found ${calls.length} tailscale lines`);
  for (const l of calls) assert.match(l, /<\/dev\/null/, l);
});

// ---- the port of the snapshot: every later mode refuses another one --------------------------------
const OTHER = "59999";
// An older window's "/" mount on another port, with the same Desk target as this window's plan.
const OLDER = {
  TCP: { 443: { HTTPS: true }, [OTHER]: { HTTPS: true } },
  Web: { [HUB + ":" + OTHER]: { Handlers: { "/": { Proxy: VALUES.DESK_TARGET } } } },
};

function assertPortRefused(win, mode, values) {
  const before = readFileSync(win.cfg, "utf8");
  const r = runWith(win, mode, { values });
  assert.equal(r.status, 1, `${mode}: ${r.stdout}`);
  assert.deepEqual(lines(r), ["STOP acc-port-not-snapshot"], mode);
  assert.deepEqual(r.calls, [], `${mode}: no tailscale call`);
  assert.equal(readFileSync(win.cfg, "utf8"), before, `${mode}: nothing is changed`);
}

test("root block: rollback with another port than the snapshot's removes no older mount with the same target", () => {
  const win = newWindow(initialConfig(OLDER));
  assert.deepEqual(lines(runWith(win, "snapshot")), ["PASS snapshot-saved"]);
  assertPortRefused(win, "rollback", { ACC_PORT: OTHER });
  assert.deepEqual(mount(JSON.parse(readFileSync(win.cfg, "utf8")), OTHER), { "/": VALUES.DESK_TARGET });
});

test("root block: apply, trial, trial-off and verify refuse another port than the snapshot's", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  for (const mode of ["apply", "trial", "trial-off", "verify"]) assertPortRefused(win, mode, { ACC_PORT: OTHER });
});

test("root block: the snapshot saves its port root-only, and a STATE without a readable saved port is refused", () => {
  const win = newWindow();
  runWith(win, "snapshot");
  const saved = join(win.state, "acc-port");
  assert.equal(statSync(saved).mode & 0o777, 0o600);
  assert.equal(readFileSync(saved, "utf8"), ACC + "\n");
  for (const content of ["", "x\n", null]) {
    if (content === null) rmSync(saved);
    else writeFileSync(saved, content);
    for (const mode of ["apply", "trial", "trial-off", "verify", "rollback"]) assertPortRefused(win, mode, {});
  }
});
