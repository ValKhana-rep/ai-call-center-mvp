// Hermetic tests for the S1-5 recovery context check (lib/context.mjs). No network, no browser, no worker.
import { test, after } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, rmSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import {
  CONTEXT_LINE_RE, parseContextLine, createContextWatcher, contextExpectationMet, validateContextStep,
  createContextLineFeed,
} from "../lib/context.mjs";
import { stopRuleForLine, createStopWatcher } from "../lib/stoprules.mjs";
import { loadScenario } from "../lib/scenario.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const SAMPLE = " - INFO receptionist.recovery - recovery.seeded origin=post reason=unanswered turns=4 goal=1 booking=0 staff_marker=1 verification=verified seed_bytes=1234";
const LINE = `2026-12-18 10:00:00,000${SAMPLE}`;
const TMP = mkdtempSync(join(tmpdir(), "ctx-test-"));
after(() => rmSync(TMP, { recursive: true, force: true }));

test("parses a well-formed seeded line", () => {
  assert.ok(CONTEXT_LINE_RE.test(LINE));
  assert.deepEqual(parseContextLine(LINE), {
    origin: "post", reason: "unanswered", turns: 4, goal: true, booking: false,
    staff_marker: true, verification: "verified", seed_bytes: 1234,
  });
});

test("rejects lines with missing, duplicate or invalid fields, and lines from another logger", () => {
  const missing = LINE.replace(" seed_bytes=1234", "");
  const duplicate = LINE.replace("seed_bytes=1234", "seed_bytes=1234 turns=2");
  const badVerification = LINE.replace("verification=verified", "verification=maybe");
  const badReason = LINE.replace("reason=unanswered", "reason=none_of_these");
  const badBool = LINE.replace("goal=1", "goal=yes");
  const extra = LINE.replace("seed_bytes=1234", "seed_bytes=1234 guest=x");
  const otherLogger = LINE.replace("receptionist.recovery", "receptionist.agent");
  for (const bad of [missing, duplicate, badVerification, badReason, badBool, extra, otherLogger]) {
    assert.equal(parseContextLine(bad), null, bad);
  }
  assert.equal(parseContextLine("no seeded line here"), null);
});

test("the seeded line is not a stop line", () => {
  assert.equal(stopRuleForLine(LINE), null);
  const watcher = createStopWatcher(() => assert.fail("a seeded line must not stop the call"));
  watcher.feed(`${LINE}\n`);
  assert.equal(watcher.stopped, null);
});

test("watcher records only matching lines and seen() returns parsed records", () => {
  const watcher = createContextWatcher();
  watcher.record("unrelated worker line");
  watcher.record(LINE);
  assert.equal(watcher.matches(LINE), true);
  assert.equal(watcher.matches("unrelated worker line"), false);
  const seen = watcher.seen();
  assert.equal(seen.length, 1);
  assert.equal(seen[0].origin, "post");
  assert.equal(Object.isFrozen(seen), true);
});

test("the feed adapter records complete lines and the unfinished tail on flush", () => {
  const watcher = createContextWatcher();
  const feed = createContextLineFeed(watcher);
  feed.feed(`${LINE.slice(0, 20)}`);
  assert.equal(watcher.seen().length, 0);
  feed.feed(`${LINE.slice(20)}\n`);
  assert.equal(watcher.seen().length, 1);
  feed.feed(LINE);
  assert.equal(feed.flush(), null);
  assert.equal(watcher.seen().length, 2);
});

test("container mode hands seeded records to the context watcher without touching the stop watcher", () => {
  const harness = resolve(HERE, "..");
  const reader = readFileSync(join(harness, "lib", "container-log.mjs"), "utf8");
  const runCall = readFileSync(join(harness, "run-call.mjs"), "utf8");
  assert.match(reader, /if \(contextWatcher\) contextWatcher\.record\(rec\);/);
  assert.match(runCall, /watcher: stopLineWatcher,\s*commitWatcher: dockerCommitWatcher,\s*contextWatcher,/);
});

test("expectation: origin, reason, goal, verification, min_turns and staff_marker, matching and mismatch", () => {
  const seen = [parseContextLine(LINE)];
  assert.equal(contextExpectationMet({ label: "a", origin: "post" }, seen), true);
  assert.equal(contextExpectationMet({ label: "a", origin: "pre" }, seen), false);
  assert.equal(contextExpectationMet({ label: "a", origin: "post", reason: "unanswered" }, seen), true);
  assert.equal(contextExpectationMet({ label: "a", origin: "post", reason: "staff_left" }, seen), false);
  assert.equal(contextExpectationMet({ label: "a", origin: "post", goal: true }, seen), true);
  assert.equal(contextExpectationMet({ label: "a", origin: "post", goal: false }, seen), false);
  assert.equal(contextExpectationMet({ label: "a", origin: "post", verification: "verified" }, seen), true);
  assert.equal(contextExpectationMet({ label: "a", origin: "post", verification: "lapsed" }, seen), false);
  assert.equal(contextExpectationMet({ label: "a", origin: "post", min_turns: 4 }, seen), true);
  assert.equal(contextExpectationMet({ label: "a", origin: "post", min_turns: 5 }, seen), false);
  assert.equal(contextExpectationMet({ label: "a", origin: "post", staff_marker: true }, seen), true);
  assert.equal(contextExpectationMet({ label: "a", origin: "post", staff_marker: false }, seen), false);
  assert.equal(contextExpectationMet({ label: "a", origin: "post" }, []), false);
});

test("validateContextStep: valid step, origin pre refused, bad verification, unknown key, min_turns 9", () => {
  assert.deepEqual(validateContextStep({ do: "expect_context_used", id: "c1", label: "seeded", origin: "post", min_turns: 2, timeout_s: 30 }), []);
  assert.ok(validateContextStep({ do: "expect_context_used", label: "x", origin: "pre" }).length > 0);
  assert.ok(validateContextStep({ do: "expect_context_used", label: "x", origin: "post", verification: "maybe" }).length > 0);
  assert.ok(validateContextStep({ do: "expect_context_used", label: "x", origin: "post", guest_text: "hi" }).length > 0);
  assert.ok(validateContextStep({ do: "expect_context_used", label: "x", origin: "post", min_turns: 9 }).length > 0);
  assert.ok(validateContextStep({ do: "expect_context_used", label: "", origin: "post" }).length > 0);
});

test("loadScenario accepts a scenario with expect_context_used and rejects an invalid one", () => {
  const wavDir = join(TMP, "wavs");
  mkdirSync(wavDir, { recursive: true });
  writeFileSync(join(wavDir, "manifest.json"), JSON.stringify({ wavs: [] }));
  const good = join(TMP, "good.yaml");
  const bad = join(TMP, "bad.yaml");
  const body = (origin) => [
    "id: s1-5-context-check",
    "max_seconds: 60",
    "steps:",
    "  - id: seeded",
    "    do: expect_context_used",
    "    label: recovery seeded after staff",
    `    origin: ${origin}`,
    "",
  ].join("\n");
  writeFileSync(good, body("post"));
  writeFileSync(bad, body("pre"));
  const doc = loadScenario(good, wavDir);
  assert.equal(doc.steps[0].do, "expect_context_used");
  assert.throws(() => loadScenario(bad, wavDir), /origin must be post/);
});
