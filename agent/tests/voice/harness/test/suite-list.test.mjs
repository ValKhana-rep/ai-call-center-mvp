// Hermetic guard (S3-13): every test/*.test.mjs file must be listed in the package.json "test" script,
// because the explicit list (no glob: older node on CI runners) is what the CI agent and root-checks
// jobs run. A file missing from the list would never run in CI and nothing would report it.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const HARNESS = join(HERE, "..");
const TEST_FILE = /^test\/[^\s"']+\.test\.mjs$/;

// Returns every test/*.test.mjs token of a `node --test <files>` script, in order.
export function listedTestFiles(script) {
  if (typeof script !== "string" || !script.trim().startsWith("node --test ")) {
    throw new Error("test script must be 'node --test <files>'");
  }
  return script
    .trim()
    .split(/\s+/)
    .filter((token) => TEST_FILE.test(token));
}

function readPackage() {
  return JSON.parse(readFileSync(join(HARNESS, "package.json"), "utf8"));
}

function onDiskTestFiles() {
  return readdirSync(join(HARNESS, "test"))
    .filter((name) => name.endsWith(".test.mjs"))
    .map((name) => `test/${name}`)
    .sort();
}

test("the package.json test script lists every test/*.test.mjs file", () => {
  const actual = onDiskTestFiles();
  const listed = listedTestFiles(readPackage().scripts.test).sort();
  const missing = actual.filter((file) => !listed.includes(file));
  const extra = listed.filter((file) => !actual.includes(file));
  for (const file of missing) {
    assert.fail(`add ${file} to the package.json test script`);
  }
  assert.deepEqual(listed, actual, `listed test files differ from disk; extra: ${extra.join(", ")}`);
});

test("the test script lists no file twice", () => {
  const listed = listedTestFiles(readPackage().scripts.test);
  assert.equal(new Set(listed).size, listed.length);
});

test("the test script includes this guard itself", () => {
  const listed = listedTestFiles(readPackage().scripts.test);
  assert.ok(listed.includes("test/suite-list.test.mjs"));
});

test("listedTestFiles parses only node --test file arguments", () => {
  assert.deepEqual(
    listedTestFiles("node --test test/a.test.mjs test/b.test.mjs"),
    ["test/a.test.mjs", "test/b.test.mjs"],
  );
  assert.deepEqual(
    listedTestFiles("node --test test/a.test.mjs --test-reporter=spec"),
    ["test/a.test.mjs"],
  );
  assert.throws(() => listedTestFiles("vitest run"));
  assert.throws(() => listedTestFiles(undefined));
});
