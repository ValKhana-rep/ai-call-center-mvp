// Hermetic tests: Hub portability (ACC_CHROME_PATH, POSIX permission step, ACC_ALLOWED_ORIGINS) and the optional
// container-log reader. No docker, no browser, no network: the process spawner is a fake.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, readFileSync, mkdirSync, readdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, isAbsolute } from "node:path";
import { EventEmitter } from "node:events";
import { resolveChromePath, parseAllowedOrigins, restrictRunFolder, walkTree } from "../lib/portable.mjs";
import { containerLogArgs, createContainerLogReader } from "../lib/container-log.mjs";

const dir = () => mkdtempSync(join(tmpdir(), "acc-portable-"));
const ABS = process.platform === "win32" ? "C:\\tools\\chrome\\chrome.exe" : "/opt/chromium/chrome";

test("ACC_CHROME_PATH unset or empty uses Playwright's managed Chromium (undefined path)", () => {
  assert.equal(resolveChromePath({}), undefined);
  assert.equal(resolveChromePath({ ACC_CHROME_PATH: "" }), undefined);
});

test("ACC_CHROME_PATH set to an absolute path is used as given; a relative value is refused", () => {
  assert.equal(resolveChromePath({ ACC_CHROME_PATH: ABS }), ABS);
  assert.throws(() => resolveChromePath({ ACC_CHROME_PATH: "chrome.exe" }), /absolute path/);
  assert.throws(() => resolveChromePath({ ACC_CHROME_PATH: "./chrome" }), /absolute path/);
});

test("no workstation path is hard-coded in run-call.mjs or the portable helpers", async () => {
  const { readFileSync: read } = await import("node:fs");
  const harness = new URL("..", import.meta.url);
  for (const f of ["run-call.mjs", "lib/portable.mjs", "lib/container-log.mjs", "lib/panels.mjs", "lib/admission.mjs", "lib/call-token-route.mjs", "lib/round-manifest.mjs", "round-manifest.mjs", "lib/staff.mjs", "lib/ah-steps.mjs", "lib/ah-guards.mjs", "lib/fake-site.mjs", "fake-site/fake-panels.js", "fake-site/wren.html", "fake-site/desk.html"]) {
    const src = read(new URL(f, harness), "utf8");
    assert.doesNotMatch(src, /LOCALAPPDATA|ms-playwright|chrome-win64|icacls|C:\\\\Users/, `${f} carries a host path`);
  }
});

test("allowed origins: empty is no extra origin; bare https origins and local http are accepted", () => {
  assert.equal(parseAllowedOrigins(undefined).size, 0);
  assert.equal(parseAllowedOrigins("  ").size, 0);
  const set = parseAllowedOrigins("https://hub.example.test/, http://127.0.0.1:5173, http://localhost:9000");
  assert.deepEqual([...set].sort(), ["http://127.0.0.1:5173", "http://localhost:9000", "https://hub.example.test"].sort());
});

test("allowed origins refuse wildcards, plain http, paths, queries, credentials and non-URLs", () => {
  assert.throws(() => parseAllowedOrigins("https://*.example.test"), /wildcards/);
  assert.throws(() => parseAllowedOrigins("http://hub.example.test"), /must be https/);
  assert.throws(() => parseAllowedOrigins("https://hub.example.test/path"), /bare origins/);
  assert.throws(() => parseAllowedOrigins("https://hub.example.test/?x=1"), /bare origins/);
  assert.throws(() => parseAllowedOrigins("https://user:pw@hub.example.test"), /credentials/);
  assert.throws(() => parseAllowedOrigins("not a url"), /not a URL/);
});

test("permission step on Windows is a logged no-op: no chmod is called", () => {
  const calls = [];
  const notes = [];
  const out = restrictRunFolder("E:\\runs\\x", {
    platform: "win32",
    log: (m) => notes.push(m),
    chmod: () => calls.push("chmod"),
    walk: () => { throw new Error("walk must not run on Windows"); },
  });
  assert.equal(out.status, "skipped-windows");
  assert.equal(calls.length, 0);
  assert.equal(notes.length, 1);
  assert.match(notes[0], /skipped on Windows/);
});

test("permission step on POSIX sets directories 700 and files 600, recursively, and the root 700", () => {
  const modes = new Map();
  const tree = [
    { path: "/run/audio", isDir: true },
    { path: "/run/audio/a.wav", isDir: false },
    { path: "/run/verdict.json", isDir: false },
  ];
  const out = restrictRunFolder("/run", {
    platform: "linux",
    log: () => {},
    walk: () => tree,
    chmod: (p, mode) => modes.set(p, mode),
  });
  assert.equal(out.status, "posix-600-700");
  assert.equal(out.files, 2);
  assert.equal(out.dirs, 1);
  assert.equal(modes.get("/run/audio"), 0o700);
  assert.equal(modes.get("/run/audio/a.wav"), 0o600);
  assert.equal(modes.get("/run/verdict.json"), 0o600);
  assert.equal(modes.get("/run"), 0o700);
});

test("walkTree lists nested files and directories and skips nothing that is a regular file", () => {
  const root = dir();
  mkdirSync(join(root, "audio"));
  writeFileSync(join(root, "audio", "a.wav"), "x");
  writeFileSync(join(root, "verdict.json"), "{}");
  const entries = walkTree(root).map((e) => `${e.isDir ? "d" : "f"}:${e.path.slice(root.length + 1).replaceAll("\\", "/")}`).sort();
  assert.deepEqual(entries, ["d:audio", "f:audio/a.wav", "f:verdict.json"]);
});

test("container log args: a valid name and an RFC 3339 or duration since value build the docker argv", () => {
  assert.deepEqual(containerLogArgs({ container: "acc-worker_1", since: "2026-12-17T10:00:00.000Z" }), ["logs", "--since", "2026-12-17T10:00:00.000Z", "acc-worker_1"]);
  assert.deepEqual(containerLogArgs({ container: "acc-worker", since: "90s" }), ["logs", "--since", "90s", "acc-worker"]);
});

test("container log args refuse shell metacharacters, option-like names and a malformed since value", () => {
  assert.throws(() => containerLogArgs({ container: "acc;rm -rf", since: "90s" }), /valid container name/);
  assert.throws(() => containerLogArgs({ container: "-f", since: "90s" }), /valid container name/);
  assert.throws(() => containerLogArgs({ container: "acc-worker", since: "2026-12-17 10:00" }), /since/);
  assert.throws(() => containerLogArgs({ container: "acc-worker", since: "--tail=all" }), /since/);
});

// A fake child process: stdout/stderr are emitters the test drives.
function fakeSpawn(calls) {
  return (bin, args, opts) => {
    const child = new EventEmitter();
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    calls.push({ bin, args, opts, child });
    return child;
  };
}
// A watcher that records every whole record it is given. It stands in for the stop-rule matcher (record model).
function recordingWatcher() {
  const fed = [];
  return { fed, record(line) { fed.push(String(line)); return null; }, stopped: null };
}

test("container log reader feeds docker output to the watcher in memory and writes NO file (finding 5)", async () => {
  const root = dir();
  const calls = [];
  const watcher = recordingWatcher();
  const reader = createContainerLogReader({ container: "acc-worker", watcher, startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9, spawnFn: fakeSpawn(calls) });
  const initial = reader.initialRead();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].bin, "docker");
  assert.deepEqual(calls[0].args, ["logs", "--since", "2026-12-17T10:00:00.000Z", "acc-worker"]);
  assert.equal(calls[0].opts.windowsHide, true);
  calls[0].child.stdout.emit("data", Buffer.from("line one\n"));
  calls[0].child.stderr.emit("data", Buffer.from("line two\n"));
  calls[0].child.emit("close", 0);
  assert.equal(await initial, true);
  const second = reader.tick();
  calls[1].child.stdout.emit("data", Buffer.from("line three\n"));
  calls[1].child.emit("close", 0);
  assert.equal(await second, true);
  const finalP = reader.finalRead();
  assert.equal(calls.length, 3, "the bounded final read is a third docker call, started at teardown");
  calls[2].child.stdout.emit("data", Buffer.from("line four\n"));
  calls[2].child.emit("close", 0);
  const verdict = await finalP;
  assert.deepEqual(watcher.fed, ["line one", "line two", "line three", "line four"], "one whole record per line, line endings removed");
  assert.equal(verdict.complete, true, "initial read, no failed poll and a successful final read: covered");
  assert.deepEqual(readdirSync(root), [], "nothing is written under the run folder");
});

test("container log reader: no successful initial read means not covered, and the caller must not dispatch", async () => {
  const calls = [];
  const reader = createContainerLogReader({ container: "acc-worker", watcher: recordingWatcher(), startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9, spawnFn: fakeSpawn(calls) });
  const initial = reader.initialRead({ timeoutMs: 1000 });
  calls[0].child.emit("close", 2);
  assert.equal(await initial, false, "a failed initial read: the caller must not reserve or mint");
  const finalP = reader.finalRead();
  calls[1].child.emit("close", 0);
  assert.equal((await finalP).complete, false, "a successful final read does not cover a run whose initial read failed");
});

test("container log reader: a run that never read is not covered", async () => {
  const calls = [];
  const reader = createContainerLogReader({ container: "acc-worker", watcher: recordingWatcher(), startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9, spawnFn: fakeSpawn(calls) });
  const finalP = reader.finalRead();
  calls[0].child.emit("close", 0);
  assert.equal((await finalP).complete, false, "polls without an initial read are never complete");
});

test("container log reader: the final read must succeed, and a hung final read is bounded and not covered", async () => {
  const calls = [];
  const watcher = recordingWatcher();
  const reader = createContainerLogReader({ container: "acc-worker", watcher, startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9, spawnFn: fakeSpawn(calls) });
  const initial = reader.initialRead({ timeoutMs: 1000 });
  calls[0].child.emit("close", 0);
  assert.equal(await initial, true);
  // The final read never exits: the bounded read kills the child and reports failure.
  const verdict = await reader.finalRead({ timeoutMs: 20 });
  assert.equal(calls.length, 2);
  assert.equal(verdict.complete, false);
});

test("container log reader decodes a multi-byte character split across chunks", async () => {
  const calls = [];
  const watcher = recordingWatcher();
  const reader = createContainerLogReader({ container: "acc-worker", watcher, startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9, spawnFn: fakeSpawn(calls) });
  const initial = reader.initialRead({ timeoutMs: 1000 });
  const bytes = Buffer.from("caf\u00e9\n", "utf8");
  calls[0].child.stdout.emit("data", bytes.subarray(0, 4));
  calls[0].child.stdout.emit("data", bytes.subarray(4));
  calls[0].child.emit("close", 0);
  assert.equal(await initial, true);
  await reader.finalRead({ timeoutMs: 20 });
  assert.deepEqual(watcher.fed, ["caf\u00e9"]);
});

test("container log reader moves --since forward after each completed poll, and never overlaps polls", async () => {
  const calls = [];
  const reader = createContainerLogReader({ container: "acc-worker", watcher: recordingWatcher(), startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9, spawnFn: fakeSpawn(calls) });
  const first = reader.tick();
  const overlapped = reader.tick();
  assert.equal(calls.length, 1, "a poll while one is running is skipped");
  assert.equal(await overlapped, false);
  calls[0].child.emit("close", 0);
  assert.equal(await first, true);
  const second = reader.tick();
  assert.equal(calls.length, 2);
  assert.notEqual(calls[1].args[2], "2026-12-17T10:00:00.000Z", "since moves past the run start");
  calls[1].child.emit("close", 0);
  await second;
  await reader.finalRead({ timeoutMs: 20 });
});

test("container log reader reports a spawn error through onError and refuses a bad container name before spawning", async () => {
  const calls = [];
  const errors = [];
  const reader = createContainerLogReader({
    container: "acc-worker", watcher: recordingWatcher(), startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9,
    spawnFn: fakeSpawn(calls), onError: (e) => errors.push(e),
  });
  const initial = reader.initialRead({ timeoutMs: 1000 });
  calls[0].child.emit("error", new Error("docker not found"));
  assert.equal(await initial, false);
  assert.equal(errors.length, 1);
  assert.equal((await reader.finalRead({ timeoutMs: 20 })).complete, false, "a run with a failed poll is never covered");
  const refusedCalls = [];
  assert.throws(() => createContainerLogReader({ container: "bad name", watcher: recordingWatcher(), startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9, spawnFn: fakeSpawn(refusedCalls) }), /valid container name/);
  assert.equal(refusedCalls.length, 0, "no process starts for a refused name");
});

test("container log reader refuses to start without a line watcher", () => {
  assert.throws(() => createContainerLogReader({ container: "acc-worker", startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9, spawnFn: fakeSpawn([]) }), /line watcher/);
});

test("container log reader: a late chunk after the final read is dropped, and an in-flight poll that never finishes is incomplete", async () => {
  const calls = [];
  const watcher = recordingWatcher();
  const reader = createContainerLogReader({ container: "acc-worker", watcher, startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9, spawnFn: fakeSpawn(calls) });
  reader.tick();
  const first = await reader.finalRead({ timeoutMs: 20 });
  assert.equal(first.complete, false, "a docker call still running at teardown, never finished, is incomplete");
  assert.doesNotThrow(() => calls[0].child.stdout.emit("data", Buffer.from("late\n")), "a late chunk must not throw");
  assert.deepEqual(watcher.fed, [], "the dropped late chunk never reaches the watcher");
  const idle = createContainerLogReader({ container: "acc-worker", watcher: recordingWatcher(), startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9, spawnFn: fakeSpawn([]) });
  assert.equal((await idle.finalRead({ timeoutMs: 20 })).complete, false, "no initial read: never complete, even with a clean final read");
});

test("container log reader: a non-zero docker exit is reported, and since does not move past the failed poll", async () => {
  const calls = [];
  const errors = [];
  const reader = createContainerLogReader({
    container: "acc-worker", watcher: recordingWatcher(), startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9,
    spawnFn: fakeSpawn(calls), onError: (e) => errors.push(e),
  });
  reader.tick();
  calls[0].child.emit("close", 1, null);
  assert.equal(errors.length, 1);
  assert.match(errors[0].message, /docker logs exited with 1/);
  reader.tick();
  assert.equal(calls[1].args[2], "2026-12-17T10:00:00.000Z", "the failed poll did not advance since");
  calls[1].child.emit("close", 0, null);
  assert.equal(errors.length, 1, "a clean poll after the failure adds no error");
  assert.equal((await reader.finalRead({ timeoutMs: 20 })).complete, false, "a failed poll during the run keeps coverage not established, even if a later poll is clean");
});

test("container log reader: a signal the harness did not send is a read failure; the kill at stop is not", async () => {
  const calls = [];
  const errors = [];
  const reader = createContainerLogReader({
    container: "acc-worker", watcher: recordingWatcher(), startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9,
    spawnFn: fakeSpawn(calls), onError: (e) => errors.push(e),
  });
  reader.tick();
  calls[0].child.emit("close", null, "SIGTERM");
  assert.equal(errors.length, 1, "an unrequested signal is reported");
  assert.match(errors[0].message, /SIGTERM/);
  assert.equal((await reader.finalRead({ timeoutMs: 20 })).complete, false, "the poll ended, but the failure keeps coverage not established");

  const errors2 = [];
  const calls2 = [];
  const killed = createContainerLogReader({
    container: "acc-worker", watcher: recordingWatcher(), startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9,
    spawnFn: fakeSpawn(calls2), onError: (e) => errors2.push(e),
  });
  killed.tick();
  const finalP = killed.finalRead({ timeoutMs: 20 });
  assert.equal((await finalP).complete, false, "teardown while a poll runs is incomplete");
  calls2[0].child.emit("close", null, "SIGTERM"); // the harness's own kill at stop
  assert.equal(errors2.length, 0, "the kill at stop is not reported as a read failure");
});

// Finding 2: a hung docker poll is bounded from spawn. The timeout fails coverage at once and signals the caller, the
// hung child is killed, and no further poll starts until that child has exited.
test("container log reader: a hung poll fails at once, is killed, and blocks the next poll until the child exits", async () => {
  const calls = [];
  const errors = [];
  const reader = createContainerLogReader({
    container: "acc-worker", watcher: recordingWatcher(), startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9,
    pollTimeoutMs: 15, spawnFn: fakeSpawn(calls), onError: (e) => errors.push(e),
  });
  const kills = [];
  const first = reader.tick();
  calls[0].child.kill = () => { kills.push("kill"); };
  assert.equal(await first, false, "the timed-out poll resolves false");
  assert.equal(errors.length, 1, "the timeout is recorded at once, not at teardown");
  assert.match(errors[0].message, /timed out after 15 ms/);
  assert.deepEqual(kills, ["kill"], "the hung docker child is killed");
  assert.equal(await reader.tick(), false, "no poll starts while the killed child has not exited");
  assert.equal(calls.length, 1);
  calls[0].child.emit("close", null, "SIGKILL");
  const next = reader.tick();
  assert.equal(calls.length, 2, "the next poll starts once the child has exited");
  calls[1].child.emit("close", 0);
  assert.equal(await next, true);
  assert.equal((await reader.finalRead({ timeoutMs: 20 })).complete, false, "a run with a timed-out poll is never covered");
  assert.equal(errors.length, 2, "the timed-out final read is reported as well");
});

// Round 4, item 2: a latched monitor failure is sticky. initialRead() cannot clear it, and no poll starts after it.
test("container log monitor failure latches: initialRead cannot clear it, and no poll starts", async () => {
  const calls = [];
  const reader = createContainerLogReader({
    container: "acc-worker", watcher: recordingWatcher(), startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9,
    pollTimeoutMs: 15, spawnFn: fakeSpawn(calls),
  });
  const first = reader.tick();
  calls[0].child.emit("close", 2);
  assert.equal(await first, false);
  assert.ok(reader.failure(), "the failure is latched");
  const before = calls.length;
  assert.equal(await reader.initialRead({ timeoutMs: 1000 }), false, "a latched monitor is never initially read ok");
  assert.equal(calls.length, before, "a latched monitor starts no poll");
  assert.ok(reader.failure(), "the latch survives a later read");
});
