// Hermetic tests: Hub portability (ACC_CHROME_PATH, POSIX permission step, ACC_ALLOWED_ORIGINS) and the optional
// container-log reader. No docker, no browser, no network: the process spawner is a fake.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, readFileSync, mkdirSync } from "node:fs";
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
  for (const f of ["run-call.mjs", "lib/portable.mjs", "lib/container-log.mjs"]) {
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

test("container log reader appends docker output to the per-run file and never truncates it", () => {
  const root = dir();
  const outFile = join(root, "worker-container.log");
  writeFileSync(outFile, "earlier line\n");
  const calls = [];
  const reader = createContainerLogReader({
    container: "acc-worker",
    outFile,
    startIso: "2026-12-17T10:00:00.000Z",
    intervalMs: 1e9,
    spawnFn: fakeSpawn(calls),
  });
  reader.poll();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].bin, "docker");
  assert.deepEqual(calls[0].args, ["logs", "--since", "2026-12-17T10:00:00.000Z", "acc-worker"]);
  assert.equal(calls[0].opts.windowsHide, true);
  calls[0].child.stdout.emit("data", Buffer.from("line one\n"));
  calls[0].child.stderr.emit("data", Buffer.from("line two\n"));
  calls[0].child.emit("close", 0);
  reader.poll();
  calls[1].child.stdout.emit("data", Buffer.from("line three\n"));
  calls[1].child.emit("close", 0);
  reader.stop();
  assert.equal(readFileSync(outFile, "utf8"), "earlier line\nline one\nline two\nline three\n");
});

test("container log reader moves --since forward after each completed poll, and never overlaps polls", () => {
  const root = dir();
  const calls = [];
  const reader = createContainerLogReader({ container: "acc-worker", outFile: join(root, "w.log"), startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9, spawnFn: fakeSpawn(calls) });
  reader.poll();
  reader.poll();
  assert.equal(calls.length, 1, "a poll while one is running is skipped");
  calls[0].child.emit("close", 0);
  reader.poll();
  assert.equal(calls.length, 2);
  assert.notEqual(calls[1].args[2], "2026-12-17T10:00:00.000Z", "since moves past the run start");
  reader.stop();
});

test("container log reader reports a spawn error through onError and refuses a bad container name before spawning", () => {
  const root = dir();
  const calls = [];
  const errors = [];
  const reader = createContainerLogReader({
    container: "acc-worker", outFile: join(root, "w.log"), startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9,
    spawnFn: fakeSpawn(calls), onError: (e) => errors.push(e),
  });
  reader.poll();
  calls[0].child.emit("error", new Error("docker not found"));
  assert.equal(errors.length, 1);
  reader.stop();
  const refusedCalls = [];
  assert.throws(() => createContainerLogReader({ container: "bad name", outFile: join(root, "x.log"), startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9, spawnFn: fakeSpawn(refusedCalls) }), /valid container name/);
  assert.equal(refusedCalls.length, 0, "no process starts for a refused name");
});

test("container log reader: a late chunk after stop is dropped, and stop reports an in-flight poll as incomplete", () => {
  const root = dir();
  const outFile = join(root, "w.log");
  const calls = [];
  const reader = createContainerLogReader({ container: "acc-worker", outFile, startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9, spawnFn: fakeSpawn(calls) });
  reader.poll();
  const first = reader.stop();
  assert.equal(first.complete, false, "a docker call still running at stop is incomplete");
  assert.doesNotThrow(() => calls[0].child.stdout.emit("data", Buffer.from("late\n")), "a late chunk must not throw on a closed descriptor");
  assert.equal(readFileSync(outFile, "utf8"), "", "the dropped late chunk is not written");
  const idle = createContainerLogReader({ container: "acc-worker", outFile: join(root, "i.log"), startIso: "2026-12-17T10:00:00.000Z", intervalMs: 1e9, spawnFn: fakeSpawn([]) });
  assert.equal(idle.stop().complete, true, "no poll in flight at stop is complete");
});
