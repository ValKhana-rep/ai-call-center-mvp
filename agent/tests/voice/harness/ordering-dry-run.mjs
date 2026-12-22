#!/usr/bin/env node
// Offline dry run of the ordering capture (council X-10). Writes out-offline/ordering-dry-run/<scenario>/ordering-capture.json.
//
// Synthetic only: a walk of the scenario's steps with made-up durations, and clock responses whose Date headers are
// built from a known offset. It imports no Playwright, never calls fetch, reads no env file and no keys, opens no
// ledger and mints no token. It cannot dial. The capture has the same shape a live run seals (lib/timing.mjs).
//
//   node ordering-dry-run.mjs <scenario.yaml>   (required; path relative to this folder, e.g. test/fixtures/ah-quiet.yaml)
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { loadScenario } from "./lib/scenario.mjs";
import { buildOrderingCapture, offsetSample, MIN_GAP_MS } from "./lib/timing.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const WAV_DIR = resolve(HERE, "../wavs");
const OUT_ROOT = join(HERE, "out-offline", "ordering-dry-run");
const SYNTHETIC_SERVER_OFFSET_MS = 1200; // the made-up site clock is 1.2 s ahead of the harness clock
const SYNTHETIC_START_EPOCH = Date.parse("2026-12-09T14:00:00Z");

// Walks the scenario and returns a synthetic event log in the shape RunLog writes (kind, epoch_ms, step_id, ...).
export function synthesizeEvents(scenario, startMs = SYNTHETIC_START_EPOCH) {
  const events = [];
  let t = startMs;
  let stepId = null;
  const push = (kind, data = {}) => events.push({ kind, epoch_ms: t, step_id: stepId, ...data });
  push("run_start");
  for (const step of scenario.steps) {
    stepId = step.id;
    push("step_start", { do: step.do });
    switch (step.do) {
      case "wait_agent":
        t += 1000;
        break;
      case "speak":
        push("speak_start", { wav: step.wav });
        t += 4000;
        push("speak_end", { wav: step.wav });
        break;
      case "verify_code":
        t += 2000;
        break;
      case "expect_visible":
        if (step.selector === "#confirm" && step.check !== "hidden") push("confirmation_panel", { visible: true });
        t += 1000;
        break;
      case "expect_rpc":
        t += 1000;
        break;
      case "click": {
        if (step.min_gap_from) {
          const from = [...events].reverse().find((e) => e.kind === "speak_end" && e.step_id === step.min_gap_from);
          if (!from) throw new Error(`dry run: gap reference ${step.min_gap_from} not spoken`);
          t = Math.max(t, from.epoch_ms + MIN_GAP_MS);
          push("gap_enforced", { from: step.min_gap_from, required_ms: MIN_GAP_MS });
        }
        push("click", { selector: step.selector });
        t += 500;
        break;
      }
      case "snapshot":
        push("snapshot_taken", { label: step.label });
        t += 1000;
        break;
      case "hangup":
        push("hangup");
        t += 1000;
        break;
      default:
        throw new Error(`dry run: unhandled action ${step.do}`);
    }
  }
  stepId = null;
  // A stand-in shutdown window. A live run waits up to 90 s (CALL_LOG_WAIT_MS) for the call-log write instead.
  t += 5000;
  push("run_end");
  return events;
}

// A clock sample whose Date header is what a site 1.2 s ahead of the harness would send (whole seconds).
export function syntheticSample(phase, harnessMidMs, { driftMs = 0 } = {}) {
  const tSendMs = harnessMidMs - 40;
  const tRecvMs = harnessMidMs + 40;
  const serverMs = Math.floor((harnessMidMs + SYNTHETIC_SERVER_OFFSET_MS + driftMs) / 1000) * 1000;
  return offsetSample({ phase, tSendMs, tRecvMs, dateHeader: new Date(serverMs).toUTCString() });
}

function main() {
  if (!process.argv[2]) {
    console.error("ordering-dry-run: a scenario argument is required: node ordering-dry-run.mjs <scenario.yaml>");
    return 2;
  }
  const scenarioPath = resolve(HERE, process.argv[2]);
  const scenario = loadScenario(scenarioPath, WAV_DIR);
  const events = synthesizeEvents(scenario);
  const endEvent = events[events.length - 1];
  const clockStart = syntheticSample("start", SYNTHETIC_START_EPOCH - 500);
  const clockEnd = syntheticSample("end", endEvent.epoch_ms - 2500);
  const capture = buildOrderingCapture({ scenario: scenario.id, mode: "dry-run", runId: `node-dry-run-${scenario.id}`, events, clockStart, clockEnd });
  const dir = join(OUT_ROOT, scenario.id);
  mkdirSync(dir, { recursive: true });
  writeFileSync(join(dir, "ordering-capture.json"), JSON.stringify(capture, null, 2) + "\n");
  const m = capture.markers;
  const gap = m.yes_end !== null && m.confirm_click !== null ? m.confirm_click - m.yes_end : null;
  console.log(`${scenario.id} dry run: clock ${capture.clock.status}, yes-to-click gap ${gap ?? "n/a"} ms (min ${MIN_GAP_MS}); wrote ${join(dir, "ordering-capture.json")}`);
  return 0;
}

// Runs only when this file is executed directly, so an importer can call synthesizeEvents or syntheticSample without
// writing anything. No test imports this file at present.
if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  process.exit(main());
}
