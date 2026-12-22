#!/usr/bin/env node
// Autonomous voice harness (Phase 1 prep). See README.md. Synthetic data only.
//   --offline       no connect, no token, no call counter. Checks the code paths locally.
//   --scenario F    scenario YAML under scenarios/
//   --check-only   validate the scenario and exit
// Live mode (NOT run in prep): checks the pre-run record snapshot that the HUB wrote (ACC_VOICE_PRERUN_SNAPSHOT),
// reserves one call in the single ledger (ACC_VOICE_CALL_COUNTER) BEFORE minting, mints a 15-minute token
// with lk, connects caller.html to LIVEKIT_URL, runs the scenario, hangs up, seals a redacted bundle.
// No retry, no second call, no paid fallback. Record snapshots are taken ON THE HUB (hub-snapshot); this
// machine holds no record credential and runs no record program.
// A quota, rate-limit (429 / RESOURCE_EXHAUSTED) or model-access line in the worker log (ACC_WORKER_LOG)
// stops the run at once and marks the call FAILED-STOP in the ledger (lib/stoprules.mjs).
// Live inputs are explicit: --run-root (or ACC_VOICE_RUN_ROOT), --keys-file (or ACC_VOICE_ENV_FILE),
// ACC_VOICE_CALL_COUNTER, ACC_VOICE_BASELINE, ACC_VOICE_PRERUN_SNAPSHOT, ACC_WORKER_LOG.
import { createHash } from "node:crypto";
import { mkdirSync, writeFileSync, appendFileSync, readdirSync, readFileSync, statSync } from "node:fs";
import { dirname, isAbsolute, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";
import { loadNamedKeys } from "./lib/env.mjs";
import { INBOX_KEYS, openTestInbox } from "./lib/inbox.mjs";
import { makeRedactor } from "./lib/redact.mjs";
import { parseAgentState, parseRpcResult } from "./lib/state.mjs";
import { reserveCallRecord, resolveLedgerPath, settleRun, CallCapReached, DEFAULT_CALL_CAP, reserveAhCall, settleAhRun, HALTED, recordAhProviderStop, clearAhCampaignHalt, resolveHaltMarker, acceptCanary, reserveAhSharedCost, settleAhSharedCost, writeHaltMarker, durableHaltReason, recordAhProviderStopRetrying, summarizeAhLedger, haltBrief, haltFileReport, haltClearSteps, assignLegacyHaltIds } from "./lib/counter.mjs";
import { AH_CAMPAIGN, AH_SPEND, LEGACY_CAMPAIGN_ID } from "./lib/campaigns.mjs";
import { createCallUsageWatcher, measuredCallUsd, partialCallUsd, summarizeUsageEvidence } from "./lib/usage.mjs";
import { resolveChromePath, parseAllowedOrigins, restrictRunFolder } from "./lib/portable.mjs";
import { createCallClock } from "./lib/callclock.mjs";
import { createContainerLogReader } from "./lib/container-log.mjs";
import { debugRefusal, liveTokenRefusal } from "./lib/guard.mjs";
import { gateBeforeMint, dispatchGuarded } from "./lib/gate.mjs";
import { purgeLeaks, buildRefusalReport } from "./lib/leaks.mjs";
import { resolveBaselineCounts, snapshotFileProblem, snapshotFreshProblem } from "./lib/baseline.mjs";
import {
  createStopWatcher, createCallLogWatcher, createMultiWatcher, createLogTail,
  waitForCallLog, CALL_LOG_WAIT_MS, assertReadableLogFile, scanText,
} from "./lib/stoprules.mjs";
import { createBrowserShutdown, createRemoteAudioSaver, armHardClose, startTeardownNow, SHUTDOWN_GRACE } from "./lib/teardown.mjs";
import { operatorExit } from "./lib/exit.mjs";
import { mintParticipantToken, decodeClaims, deleteRoom } from "./lib/mint.mjs";
import { startStaticServer } from "./lib/server.mjs";
import { INIT_SCRIPTS } from "./lib/inject.mjs";
import { describeWav, peakOf16 } from "./lib/wavs.mjs";
import { loadScenario, assertLiveWavs } from "./lib/scenario.mjs";
import { createContextWatcher, createContextLineFeed, contextExpectationMet } from "./lib/context.mjs";
import { MIN_GAP_MS, gapRemainingMs, fetchClockSample, buildOrderingCapture, startSampleProblem, MARKER_EVENT_KINDS, waitNextMs } from "./lib/timing.mjs";
import { startFakeSite } from "./lib/fake-site.mjs";
import { openStaffContext, staffOpenTicket } from "./lib/staff.mjs";
import { createAhStepRunner, WREN_MASKS } from "./lib/ah-steps.mjs";
import { installTokenRoute } from "./lib/call-token-route.mjs";
import { mintAdmission, readAdmissionKey } from "./lib/admission.mjs";
import { createPanelMonitor, probe as elState, WREN, WREN_CHAT, tid } from "./lib/panels.mjs";
import { hasStaffSteps, liveWrenRefusal, modeRefusal } from "./lib/ah-guards.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const DEMO_DIR = resolve(HERE, "../../../demo");
const WAV_DIR = resolve(HERE, "../wavs");
const SDK_URL = "https://cdn.jsdelivr.net/npm/livekit-client@2.24.1/dist/livekit-client.umd.js";
const PORT = 5173; // the staff origin check compares against this origin (check-origin.mjs)
const RUN_ID_RE = /^[A-Za-z0-9._-]{1,140}$/; // same rule as the checker's run id (acc_voice_records.py)
// A reservation id is a UUID (lib/counter.mjs reserveAhCall). --rerun-of names one; it never picks a re-run by itself.
const RESERVATION_ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// No workstation paths here: every live input is explicit (flag or environment variable). Offline
// checks write to a repo-relative, git-ignored folder.
const OFFLINE_ROOT = join(HERE, "out-offline");
const MASKED = ["#token", "#code"];

function parseArgs(argv) {
  // No --counter: the ledger is ACC_VOICE_CALL_COUNTER only (lib/counter.mjs resolveLedgerPath).
  const out = {
    offline: false, scenario: null, runRoot: null, envFile: process.env.ACC_VOICE_ENV_FILE || null, chrome: resolveChromePath(process.env), checkOnly: false, rerunOf: null, clearHalt: null, haltId: null, operator: null,
    fakeRoom: false, fakeNeverConnect: false, wavDir: null, explicitOffline: false, explicitKeys: false,
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--offline") { out.offline = true; out.explicitOffline = true; }
    else if (a === "--fake-room") out.fakeRoom = true;
    else if (a === "--fake-never-connect") out.fakeNeverConnect = true;
    else if (a === "--wav-dir") out.wavDir = argv[++i] ?? "";
    else if (a === "--clear-campaign-halt") out.clearHalt = argv[++i] ?? ""; // operator clear only; runs nothing (see README)
    // Operator commands (S2-7 Sol r12): each runs alone and charges no call.
    else if (a === "--resolve-halt-marker") out.operator = { kind: "resolve-marker", note: argv[++i] ?? "" };
    else if (a === "--show-halts") out.operator = { kind: "show-halts" };
    else if (a === "--accept-canary") out.operator = { kind: "accept-canary", note: argv[++i] ?? "" };
    else if (a === "--reserve-shared-cost") {
      // --reserve-shared-cost <kind> <maxUsd> [<maxTokens> <ratePerMillionUsd>]: the bound is REQUIRED (F2); wren-extra adds tokens x rate.
      const sharedKind = argv[++i] ?? "";
      const maxUsd = Number(argv[++i]);
      const more = argv[i + 1] !== undefined && !String(argv[i + 1]).startsWith("--");
      const maxTokens = more ? Number(argv[++i]) : null;
      const ratePerMillionUsd = more ? Number(argv[++i]) : null;
      out.operator = { kind: "reserve-shared", sharedKind, maxUsd, maxTokens, ratePerMillionUsd };
    }
    else if (a === "--settle-shared-cost") {
      const id = argv[++i] ?? "";
      const next = argv[i + 1];
      const usd = next !== undefined && !next.startsWith("--") ? Number(argv[++i]) : null;
      if (usd === null || !Number.isFinite(usd) || usd < 0) throw new Error("--settle-shared-cost <id> <measuredUsd> needs the measured cost; refusing");
      out.operator = { kind: "settle-shared", id, usd };
    }
    else if (a === "--halt-id") out.haltId = argv[++i] ?? ""; // with --clear-campaign-halt: clear only the halt with this id
    else if (a === "--check-only") out.checkOnly = true;
    else if (a === "--scenario") out.scenario = argv[++i];
    else if (a === "--run-root") out.runRoot = argv[++i];
    else if (a === "--keys-file") { out.envFile = argv[++i]; out.explicitKeys = true; } // not --env-file: Node 24 consumes that flag itself
    else if (a === "--chrome") out.chrome = argv[++i];
    else if (a === "--rerun-of") out.rerunOf = argv[++i] ?? ""; // explicit owner-chosen re-run; never automatic
    else throw new Error(`unknown argument ${a}`);
  }
  if (out.chrome && !isAbsolute(out.chrome)) throw new Error("--chrome must be an absolute path");
  if (out.operator !== null) {
    if (out.scenario || out.offline || out.rerunOf !== null || out.checkOnly || out.clearHalt !== null) throw new Error("operator commands run alone: no scenario, offline, check, re-run or clear");
    return out;
  }
  if (out.clearHalt !== null) {
    if (out.scenario || out.offline || out.rerunOf !== null || out.checkOnly) throw new Error("--clear-campaign-halt runs alone: no scenario, offline, check or re-run");
    return out;
  }
  if (out.wavDir !== null && !isAbsolute(out.wavDir)) throw new Error("--wav-dir must be an absolute path");
  if (out.wavDir !== null && !out.fakeRoom && !out.checkOnly) throw new Error("--wav-dir is allowed only with --fake-room or --check-only");
  if (out.fakeNeverConnect && !out.fakeRoom) throw new Error("--fake-never-connect needs --fake-room");
  if (out.fakeRoom) {
    // Fake mode reserves nothing, reads no keys and makes no external request (S2-8 section 4.1).
    if (out.explicitOffline) throw new Error("--fake-room is offline by itself; do not combine it with --offline");
    if (out.explicitKeys) throw new Error("--fake-room reads no keys; do not pass --keys-file");
    if (out.runRoot !== null && !isAbsolute(out.runRoot)) throw new Error("--run-root must be an absolute path with --fake-room");
    out.offline = true;
    out.envFile = null;
  }
  if (!out.scenario) throw new Error("--scenario is required");
  if (out.rerunOf !== null) {
    if (!RESERVATION_ID_RE.test(out.rerunOf)) throw new Error("--rerun-of must name one reservation id (a UUID)");
    if (out.offline) throw new Error("--rerun-of is live only: an offline check reserves nothing");
  }
  return out;
}

// Prints the current halt and the queued ones with their ids, so --clear-campaign-halt --halt-id <id> can name the one reviewed.
function printHalts(current, pending) {
  const line = (h) => `id ${h.id ?? "none"} kind ${h.kind ?? "?"}${h.rule ? ` rule ${h.rule}` : ""}`;
  console.log(current ? `current halt: ${line(haltBrief(current))}` : "current halt: none");
  for (const h of pending ?? []) console.log(`pending halt: ${line(haltBrief(h))}`);
}

async function main(args) {
  const refusal = debugRefusal(process.env);
  if (refusal) throw new Error(refusal);
  if (args.operator !== null) {
    // Operator commands (S2-7 Sol r12). Each charges no call and runs nothing else.
    const path = resolveLedgerPath(process.env);
    const op = args.operator;
    if (op.kind === "resolve-marker") {
      const r = resolveHaltMarker(path, op.note);
      console.log(r.resolved ? "halt marker moved into the ledger as campaign_halt; clear it with --clear-campaign-halt after review" : "no halt marker present; nothing to resolve");
      if (r.resolved) printHalts(r.halt, r.pending);
      return 0;
    }
    if (op.kind === "show-halts") {
      // Legacy halts get their ids persisted first (Opus r3 halts 3). A locked ledger (a run in progress) does not stop the read.
      try { assignLegacyHaltIds(path); } catch (err) { console.log(`legacy halt ids not assigned (${redact(String(err && err.message ? err.message : "unknown"))}); run --show-halts again when the ledger is free`); }
      // Halt files beside the ledger: the marker and every sidecar (Opus r3 halts 2). Any of them blocks reservation.
      const files = haltFileReport(path);
      for (const f of files) console.log(`halt file: ${f.file} ${f.unreadable ? "unreadable" : `reason ${f.reason}${f.rule ? ` rule ${f.rule}` : ""}`}`);
      if (files.length > 0) console.log(`halt files present: ${files.length}; resolve them first with --resolve-halt-marker "<note>"`);
      const sum = summarizeAhLedger(path);
      printHalts(sum.campaign_halt_brief, sum.pending_halt_list);
      return 0;
    }
    if (op.kind === "accept-canary") {
      acceptCanary(path, op.note);
      console.log("canary accepted by the owner; reservations may proceed");
      return 0;
    }
    if (op.kind === "reserve-shared") {
      const r = reserveAhSharedCost(path, { kind: op.sharedKind, maxUsd: Number.isFinite(op.maxUsd) ? op.maxUsd : null, maxTokens: op.maxTokens, ratePerMillionUsd: op.ratePerMillionUsd });
      console.log(`shared cost reserved: ${r.id} (US$${r.usd}); the work MUST be bounded to US$${r.boundUsd} (a measured cost above it halts the campaign)`);
      return 0;
    }
    const r = settleAhSharedCost(path, op.id, { measuredUsd: op.usd });
    console.log(`shared cost settled: US$${r.charged}; total US$${r.estCostUsd}`);
    return 0;
  }
  if (args.clearHalt !== null) {
    // Operator clear of a campaign_halt (Sol r11 finding 1). Sets owner_resolution in the ledger; charges no call; runs nothing.
    const cleared = clearAhCampaignHalt(resolveLedgerPath(process.env), args.clearHalt, { haltId: args.haltId });
    console.log(cleared.cleared ? `campaign halt cleared (${cleared.halt.kind}, id ${cleared.halt.id ?? "none"}); the next reservation may proceed${cleared.promoted ? `; ANOTHER unresolved halt (${cleared.promoted.kind}, id ${cleared.promoted.id}) is now current and needs its own clear (--halt-id ${cleared.promoted.id})` : ""}` : "no campaign halt in the ledger; nothing to clear");
    return 0;
  }
  const wavDirUse = args.wavDir ?? WAV_DIR;
  const scenario = loadScenario(resolve(HERE, args.scenario), wavDirUse);
  const modeProblem = modeRefusal({ scenario, args });
  if (modeProblem) throw new Error(modeProblem);
  if (args.checkOnly) { console.log(`scenario ${scenario.id}: ${scenario.steps.length} steps, valid`); return 0; }
  // ui: wren (S2-8): the Wren/Desk runtime. Fake mode runs the offline fake room; live mode needs every input below.
  const wren = scenario.ui === "wren";
  const fake = args.fakeRoom;
  // Campaign of this scenario: the archived Phase 1 ledger, or the acc-ah-protocol ledger (lib/campaigns.mjs).
  const campaignId = scenario.campaign ?? LEGACY_CAMPAIGN_ID;
  if (args.rerunOf !== null && campaignId !== AH_CAMPAIGN.id) throw new Error(`--rerun-of applies to ${AH_CAMPAIGN.id} only; refusing`);
  // Live inputs are validated before anything else runs: no browser, no snapshot, no token.
  // The ledger is ACC_VOICE_CALL_COUNTER only; nothing is derived from the run folder.
  const ledgerPath = args.offline ? null : resolveLedgerPath(process.env);
  if (!args.offline && !args.envFile) throw new Error("live mode needs --keys-file or ACC_VOICE_ENV_FILE (absolute path to the agent env file)");
  const runRootInput = args.runRoot || (args.offline ? OFFLINE_ROOT : process.env.ACC_VOICE_RUN_ROOT);
  if (!runRootInput) throw new Error("live mode needs --run-root or ACC_VOICE_RUN_ROOT (absolute folder for evidence)");
  if (!isAbsolute(runRootInput) && !args.offline) throw new Error("the live run root must be an absolute path");
  // Live pre-run counts must match the Q14 baseline (ACC_VOICE_BASELINE). Resolved before any browser,
  // snapshot, reservation or token.
  let admissionKey = null;
  if (wren && !fake) {
    // Live ui: wren refusals, before any browser, snapshot, reservation or token (S2-8 section 4.1).
    const refusalWren = liveWrenRefusal({ env: process.env, scenario, extraOrigins: parseAllowedOrigins(process.env.ACC_ALLOWED_ORIGINS) });
    if (refusalWren) throw new Error(refusalWren);
    admissionKey = readAdmissionKey(process.env);
  }
  const baselineCounts = args.offline ? null : resolveBaselineCounts(process.env);
  if (!args.offline) assertLiveWavs(scenario, WAV_DIR); // refuses placeholder or altered WAVs
  // The stop rule needs the worker's log. Without it a quota or rate-limit error would go unseen, so live runs refuse.
  // Worker log: ACC_WORKER_LOG (an existing absolute file) OR ACC_WORKER_CONTAINER (a container whose `docker logs`
  // the harness appends to a per-run file). Exactly one is required in live mode.
  const workerContainer = args.offline ? null : (process.env.ACC_WORKER_CONTAINER || null);
  const workerLogFile = args.offline ? null : process.env.ACC_WORKER_LOG;
  if (!args.offline && workerContainer && workerLogFile) throw new Error("set ACC_WORKER_LOG or ACC_WORKER_CONTAINER, not both");
  if (!args.offline && !workerContainer && (!workerLogFile || !isAbsolute(workerLogFile))) {
    throw new Error("live mode needs ACC_WORKER_LOG (absolute path to the worker log the stop rule watches) or ACC_WORKER_CONTAINER");
  }
  // Fail closed before the keys, the snapshot, the reservation or any token: the log must be a readable file.
  if (!args.offline && workerLogFile) assertReadableLogFile(workerLogFile);
  // Ordering proof (X-10): the site's HTTP Date header gives the OMEN-to-site clock offset at run start and end.
  // Without a site URL there is no offset, so a live run refuses before any reservation.
  const siteClockUrl = process.env.ACC_SITE_CLOCK_URL;
  if (!args.offline && !isHttpUrl(siteClockUrl)) {
    throw new Error("live mode needs ACC_SITE_CLOCK_URL (absolute http or https URL of the site, for the clock offset)");
  }
  // Run id (X-10 binding): the Hub takes the same value as --run-id for both hub-snapshot files.
  // The checker refuses any capture or snapshot bound to another run. Refused before any reservation.
  const runId = args.offline ? null : process.env.ACC_VOICE_RUN_ID;
  if (!args.offline && !RUN_ID_RE.test(runId ?? "")) {
    throw new Error("live mode needs ACC_VOICE_RUN_ID (1-140 characters: letters, digits, dot, underscore, hyphen)");
  }

  // S1-3: after every input check above and before any folder, clock sample, reservation or token. A live
  // call token comes only from the worker call-token endpoint (guest_token.py). S2-10: only a ui: wren run is
  // allowed here (the site asks that endpoint and the harness mints no LiveKit token); the legacy page is retired.
  const tokenRefusal = liveTokenRefusal(args, { wren });
  if (tokenRefusal) throw new Error(tokenRefusal);
  const stamp = new Date().toISOString().replace(/[-:]/g, "").replace(/\.\d+Z$/, "Z");
  const mode = args.offline ? "offline" : "live";
  const runRoot = runRootInput;
  const runDir = join(runRoot, `${scenario.id}-${mode}-${stamp}`);
  mkdirSync(join(runDir, "audio"), { recursive: true });
  mkdirSync(join(runDir, "shots"), { recursive: true });
  // Container log: created with the stop watchers below. Its output is parsed in memory and never written to the bundle.
  let containerReader = null;
  let containerReadFailed = false;

  // A verify_code step reads the code from the simulated test inbox (BL-01), so it needs that login and the Desk origin.
  const needsInbox = scenario.steps.some((s) => s.do === "verify_code");
  // Secrets live in this object only, never in process.env, so the browser does not inherit them.
  const secrets = {};
  if (!args.offline) {
    if (!isAbsolute(args.envFile)) throw new Error("the env file path must be absolute");
    // ui: wren loads no LiveKit key: the site mints the guest token (S2-8 section 4.1). Staff steps load the D-05 login.
    const keyNames = wren
      ? ["LIVEKIT_URL", ...(hasStaffSteps(scenario) ? ["ACC_D05_USER", "ACC_D05_PASSWORD"] : []), ...(needsInbox ? INBOX_KEYS : [])]
      : ["LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", ...(needsInbox ? INBOX_KEYS : [])];
    const { loaded, empty } = loadNamedKeys(args.envFile, secrets, keyNames);
    if (empty.length || loaded.length !== keyNames.length) throw new Error(`env file lacks ${empty.join(", ") || "a LiveKit name"}`);
    if (!/^wss:\/\//.test(secrets.LIVEKIT_URL)) throw new Error("LIVEKIT_URL must be wss://");
  }
  // Operator paths never enter evidence: the ledger, run root and run folder, env file, worker log, baseline and snapshot
  // files, and the install folders are hidden by value in every file the harness writes (lib/redact.mjs).
  // The fake site (offline, 127.0.0.1 only) is started before the redactor, so its origin and host are redacted too.
  const fakeSite = fake ? await startFakeSite({ scenarioId: scenario.id, wavDir: wavDirUse, neverConnect: args.fakeNeverConnect }) : null;
  // Wren and Desk origins: their origins and hosts are secret values for the redactor (S2-8 section 4.1).
  const wrenOrigin = fake ? fakeSite.origin : (wren ? new URL(process.env.ACC_WREN_URL).origin : null);
  const deskOrigin = fake ? fakeSite.origin : ((wren && hasStaffSteps(scenario)) || (needsInbox && !args.offline) ? new URL(process.env.ACC_DESK_URL).origin : null);
  const originValues = [];
  for (const o of [wrenOrigin, deskOrigin]) {
    if (o) originValues.push(o, new URL(o).hostname);
  }
  const liveKitHost = args.offline ? null : new URL(secrets.LIVEKIT_URL).hostname;
  if (liveKitHost) originValues.push(liveKitHost);
  const expectedHost = fake ? fakeSite.livekitHost : liveKitHost;
  const hiddenPaths = [ledgerPath, runRoot, runDir, args.envFile, workerLogFile, process.env.ACC_VOICE_BASELINE, process.env.ACC_VOICE_PRERUN_SNAPSHOT, process.env.ACC_OPENROUTER_KEY_FILE, args.chrome, HERE, DEMO_DIR, WAV_DIR, args.wavDir];
  const { redact, redactObject, redactJsonText, assertClean, stats } = makeRedactor([...Object.values(secrets), ...originValues], { hidePaths: hiddenPaths });
  // Extra origins from ACC_ALLOWED_ORIGINS (https only, bare origins); refused before any browser starts.
  const extraOrigins = args.offline ? new Set() : parseAllowedOrigins(process.env.ACC_ALLOWED_ORIGINS);

  const log = new RunLog(runDir, redact, stamp, scenario.id, mode, scenario.max_seconds);
  log.event("run_start", {});
  const wavs = new Map();
  // The manifest entries of the active WAV folder: the mid-clause pause fields are read from here (ui: wren).
  const manifestWavs = wren ? JSON.parse(readFileSync(join(wavDirUse, "manifest.json"), "utf8").replace(/^\uFEFF/, "")).wavs : [];
  const wavFor = (name) => {
    if (!wavs.has(name)) {
      const d = describeWav(join(wavDirUse, name));
      wavs.set(name, { file: name, sha256: d.sha256, durationS: d.durationS, peak: peakOf16(join(wavDirUse, name)), base64: d.base64 });
    }
    return wavs.get(name);
  };

  const verdict = { scenario: scenario.id, mode, run_id: runId, started_at: new Date().toISOString(), checks: [], failures: [], steps: [], counter_ledger_used: ledgerPath !== null };
  let server = null;
  let browser = null; // connected Browser (contexts and pages)
  let browserServer = null; // BrowserServer from chromium.launchServer(): the kill handle (close, kill, process)
  // The ONE shutdown of the browser. Stop handler, monitor loss, deadline and normal teardown all call run(), which is
  // memoised: server.close() is called once, and a forced kill anywhere makes the shutdown unproven.
  const shutdown = createBrowserShutdown(() => browserServer, SHUTDOWN_GRACE);
  let page = null;
  // ui: wren state (S2-8). The call-token route, the guest panel monitor, the staff context and the step cursors.
  let tokenRoute = null;
  // ui: wren: the room is the call key from the call-token reply; bound at capture, before the page gets the token.
  const bindWrenRoom = (callKey) => {
    spendRoom = callKey;
    if (callUsageWatcher) callUsageWatcher.bindRoom(callKey);
    if (callLogWatcher) callLogWatcher.bindRoom(callKey);
  };
  let guestMonitor = null;
  let staffCtx = null;
  let testInbox = null;
  const cursors = { guest: 0, staff: 0 };
  let wrenConnected = false;
  let neverConnected = false;
  let callsUsed = null;
  let reservation = null; // { calls, reservationId }: the one IN_PROGRESS entry this run owns
  let reservedAtMs = null; // wall time of the reservation, for the AH minutes charge at settle
  let aborted = null;
  let hardTimer = null;
  let hard = null; // { timer, state }: the deadline hard close (lib/teardown.mjs armHardClose)
  // Deadline and hard close (finding 1). Armed at the reservation (live) or at the start (offline), so the scenario cap
  // is measured from there. At the end of the scenario cap the run is aborted and the room and browser are hard-closed.
  // The shutdown margin of the reserved interval is the time that remains after that close.
  let deadline = null;
  let deadlineTimer = null;
  const armDeadline = (startMs) => {
    deadline = startMs + scenario.max_seconds * 1000;
    const wait = Math.max(0, deadline - Date.now());
    deadlineTimer = setTimeout(() => { aborted = "deadline"; deleteSpendRoom(); }, wait);
    // The hard close does not depend on the graceful close: it is bounded, and it force-terminates the browser process
    // when the graceful close rejects or hangs. Its timer is cleared only after a confirmed shutdown (see finally).
    hard = armHardClose({
      shutdown,
      delayMs: wait,
      onFire: () => {
        aborted = "deadline";
        log.event("hard_close", { after_s: scenario.max_seconds });
        deleteSpendRoom();
      },
    });
    hardTimer = hard.timer;
  };
  // Remote audio: idempotent saver so both an early/post-hangup stop and normal teardown persist audio/ before browser.close().
  const saveRemoteAudio = createRemoteAudioSaver({ getPage: () => page, runDir, log });
  // Stop rule: the first quota / rate-limit / model-access line ends the run. No retry, no fallback model.
  let stopRule = null;
  let haltMarkerFailed = false; // a provider stop the halt marker could not record (exit 4)
  // Any stop observed by the run (a stop rule, or the run aborted): the dispatch gates refuse to go on (lib/gate.mjs).
  const stopObserved = () => Boolean(stopRule || aborted);
  const onStop = (rule) => {
    // S2-7 Sol r12 finding 4: for an AH live run the marker is written FIRST, before any other side effect (exclusive create,
    // no lock). The reservation re-checks it inside the lock. A marker that cannot be written makes the run exit 4.
    if (ledgerPath && campaignId === AH_CAMPAIGN.id) {
      const persisted = writeHaltMarker(ledgerPath, { reason: "provider-stop", rule, reservation_id: reservation?.reservationId ?? null, room: spendRoom, observed_at: new Date().toISOString() });
      if (!persisted) haltMarkerFailed = true;
    }
    if (stopRule) return;
    stopRule = rule;
    aborted = `stop-rule:${rule}`;
    log.event("stop_rule", { rule });
    saveRemoteAudio().finally(() => {
      shutdown.run().catch(() => {});
    });
  };
  // Refuses (throws) before any reservation unless ACC_WORKER_LOG is a readable file. Tails from EOF.
  // Reuses the same log tail for both stop rules and the post-hangup calls.log_call shutdown write.
  // Losing the worker log monitor ends the active call (finding 2): the run is aborted and the browser closes now, so no
  // call runs unobserved. Coverage is then not established, so the reservation is never finalized as DONE.
  const endCallMonitorLost = () => {
    log.event("log_monitor_lost", { reason: "worker log monitor lost" });
    if (!aborted) aborted = "worker-log-monitor-lost";
    // The shared shutdown starts directly; audio capture is started but not awaited (lib/teardown.mjs startTeardownNow).
    startTeardownNow(shutdown, saveRemoteAudio).catch(() => {});
  };
  // S2-7 Sol r12 spec 3.3: the harness ends a call whose room-bound records breach the spend cap, and deletes its room so the
  // agent disconnects even if the worker ignores its room-empty timeout. Only the AH campaign has the spend guard.
  let spendRoom = null; // the dispatched room, bound before any reservation
  let spendReason = null; // the harness-side reason that ended the call (spend:<reason>)
  let spendEnded = false;
  // Deletes the dispatched room so the agent disconnects even if the worker ignores its room-empty timeout. Used by the spend
  // stop, the deadline and the hard close alike (Opus r1 polish). Idempotent; AH live runs only (spendRoom is bound then).
  let roomDeleted = false;
  // ui: wren loads no LiveKit API key (S2-8 section 4.1), so it never deletes the room: an lk call without keys would
  // fail or fall back to an operator lk profile. Wren relies on the browser shutdown and the worker room-empty timeout.
  function deleteSpendRoom() {
    if (wren || !spendRoom || roomDeleted || campaignId !== AH_CAMPAIGN.id) return;
    roomDeleted = true;
    deleteRoom({ room: spendRoom, env: { ...process.env, LIVEKIT_URL: secrets.LIVEKIT_URL, LIVEKIT_API_KEY: secrets.LIVEKIT_API_KEY, LIVEKIT_API_SECRET: secrets.LIVEKIT_API_SECRET }, timeoutMs: 10000 }).catch(() => {});
  }
  const endCallSpend = (reason) => {
    if (spendEnded) return;
    spendEnded = true;
    spendReason = reason;
    if (!aborted) aborted = `spend:${reason}`;
    log.event("spend_guard", { reason });
    saveRemoteAudio().finally(() => {
      shutdown.run().catch(() => {});
    });
    deleteSpendRoom();
  };
  const spendHalt = (reason) => {
    if (campaignId === AH_CAMPAIGN.id) endCallSpend(reason);
  };
  const callLogWatcher = args.offline ? null : createCallLogWatcher();
  const stopLineWatcher = args.offline ? null : createStopWatcher(onStop);
  // S1-5: the seeded-context records (parsed fields only, in memory); null offline. createMultiWatcher forwards feed/flush only.
  const contextWatcher = args.offline ? null : createContextWatcher();
  // The call's usage telemetry (Sol r11 finding 2): the measured per-call bound is taken from the canary's line.
  const callUsageWatcher = args.offline ? null : createCallUsageWatcher({ onCeiling: (reason) => spendHalt(reason), onBudgetProblem: (reason) => spendHalt(reason) });
  const lineWatcher = args.offline
    ? null
    : createMultiWatcher(stopLineWatcher, callLogWatcher, callUsageWatcher, createContextLineFeed(contextWatcher));
  // Docker commit records: the call-log line and the usage line are both accepted only after a clean poll (lib/container-log.mjs).
  const dockerCommitWatcher = args.offline ? null : {
    matches: (line) => callLogWatcher.matches(line) || callUsageWatcher.matches(line),
    record(line) { callLogWatcher.record(line); callUsageWatcher.record(line); return null; },
  };
  // Container mode: docker output is parsed in memory and never copied into the bundle (finding 5). File mode: the
  // operator's ACC_WORKER_LOG is tailed in place and never copied.
  let stopWatch = null;
  if (!args.offline && workerContainer) {
    containerReader = createContainerLogReader({
      container: workerContainer,
      // Record model (lib/container-log.mjs): each docker poll yields whole records, one line of one stream (a stream's
      // unterminated tail is its own final record). A stop record acts at once; a commit record counts only after its poll exits 0.
      watcher: stopLineWatcher,
      commitWatcher: dockerCommitWatcher,
      contextWatcher, // S1-5: parsed seeded-context records only (lib/context.mjs); null offline
      startIso: new Date().toISOString(),
      pollTimeoutMs: 10000, // every docker poll is bounded from spawn; a timeout fails coverage at once
      onError: () => { containerReadFailed = true; endCallMonitorLost(); },
    });
    stopWatch = containerReader;
  } else if (!args.offline) {
    // The file tail is a monitor like the docker reader: a lost continuity latches, and ends the call (endCallMonitorLost).
    stopWatch = createLogTail(workerLogFile, lineWatcher, { onError: () => endCallMonitorLost() });
  }
  // Log coverage: true unless the worker log could not be read to its end at shutdown (set in finally).
  let logComplete = true;
  // Site clock samples for the ordering proof (lib/timing.mjs): taken before the reservation and after hangup.
  let clockStart = null;
  let clockEnd = null;
  // Pre-work failure (acc-ah-protocol): a failure after the reservation and before the first scenario step. Its reason
  // is 'infra' while the call connects (token, room, dispatch) and 'harness' otherwise. Recorded on the FAILED-STOP
  // entry as failure_reason and scenario_work_started, so only an explicit --rerun-of can repeat the call.
  let scenarioWorkStarted = false;
  let preWorkReason = "harness";
  let preWorkFailure = null;

  try {
    if (!wren) {
      server = await startStaticServer({ demoDir: DEMO_DIR, wavDir: WAV_DIR, port: PORT });
      log.event("server_up", { origin: `http://127.0.0.1:${PORT}` });
    }

    // A BrowserServer is the kill handle: launchServer() owns the browser process (process(), kill(), close()). The
    // Browser for pages is then connected to that server's endpoint. The plain browser launch returns no process handle.
    browserServer = await chromium.launchServer({
      executablePath: args.chrome ?? undefined, // unset: Playwright's managed Chromium
      headless: true,
      args: ["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream", "--autoplay-policy=no-user-gesture-required", "--disable-background-networking", "--no-first-run"],
    });
    browser = await chromium.connect(browserServer.wsEndpoint());
    const context = await browser.newContext({ permissions: ["microphone"], timezoneId: "America/Jamaica", locale: "en-US", serviceWorkers: "block", viewport: { width: 1000, height: 800 } });
    await context.grantPermissions(["microphone"], { origin: wren ? wrenOrigin : `http://127.0.0.1:${PORT}` });
    for (const script of INIT_SCRIPTS) await context.addInitScript({ content: script });

    // Network policy: 127.0.0.1 (this server), the pinned SDK URL, the LiveKit host in live mode, and (ui: wren) the Wren
    // and Desk origins only (S2-8 section 4.1).
    const blocked = new Map();
    const allowed = (u) => {
      if (u.protocol === "http:" && u.hostname === "127.0.0.1" && u.port === String(PORT)) return true;
      if (u.href === SDK_URL) return true;
      if (liveKitHost && u.hostname === liveKitHost && (u.protocol === "https:" || u.protocol === "wss:")) return true;
      if (extraOrigins.has(u.origin)) return true;
      if (wrenOrigin && u.origin === wrenOrigin) return true;
      if (deskOrigin && u.origin === deskOrigin) return true;
      return false;
    };
    const note = (key) => blocked.set(key, (blocked.get(key) || 0) + 1);
    const applyPolicy = async (target) => {
      await target.route("**/*", (route) => {
        const u = new URL(route.request().url());
        if (u.protocol === "data:" || u.protocol === "blob:" || allowed(u)) return route.continue();
        note(`${u.protocol}//${u.hostname}`); // host only: no path or query
        return route.abort("blockedbyclient");
      });
      await target.routeWebSocket(/.*/, (ws) => {
        const u = new URL(ws.url());
        if (allowed(u)) { ws.connectToServer(); return; }
        note(`ws ${u.hostname}`);
        ws.close({ code: 1008, reason: "blocked by harness" });
      });
    };
    await applyPolicy(context);

    page = await context.newPage();
    page.setDefaultTimeout(10000);
    let pageErrorCount = 0;
    page.on("pageerror", () => { pageErrorCount++; }); // message withheld: it may echo a URL

    // The call deadline is armed at the reservation (armDeadline), or at the start for an offline check.

    if (wren) {
      // ui: wren: the call-token route is installed before the page loads, so the one token request is the one we arm.
      tokenRoute = installTokenRoute(page, { expectedHost, log, onCapture: bindWrenRoom });
      const wrenPage = fake ? `${fakeSite.origin}/wren.html` : process.env.ACC_WREN_URL;
      await page.goto(wrenPage, { waitUntil: "domcontentloaded", timeout: 30000 });
      await page.locator(tid(WREN.start)).waitFor({ state: "visible", timeout: 30000 });
      guestMonitor = createPanelMonitor({ page, kind: "wren", role: "guest", log });
      log.event("page_loaded", { path: "wren" });
      if (fake) {
        const fakeOk = await page.evaluate(() => Boolean(window.__accMic && window.__accRec));
        verdict.checks.push({ name: "fake_site_loaded", ok: fakeOk, detail: "wren.html loaded with the mic shim, remote recorder and start control" });
      }
    } else {
      await page.goto(`http://127.0.0.1:${PORT}/caller.html`, { waitUntil: "domcontentloaded", timeout: 30000 });
      log.event("page_loaded", { path: "/caller.html" });
    }

    // Monitor: polls the page every 250 ms; logs transitions only.
    let snap = { agentState: null, agentPresent: false, conn: null, mic: null, err: null, verification: false, confirmation: false, rpcTop: null, tracks: 0 };
    let prev = {};
    const monitor = wren ? null : setInterval(async () => {
      try {
        const s = await page.evaluate(readPageState);
        snap = { agentState: parseAgentState(s.agent), agentPresent: !!s.agent && s.agent.includes("("), conn: s.conn, mic: s.mic, err: s.err, verification: s.verification, confirmation: s.confirmation, rpcTop: s.rpcTop, tracks: s.tracks };
        if (snap.agentState !== prev.agentState) log.event("agent_state", { state: snap.agentState });
        if (snap.conn !== prev.conn) log.event("connection", { state: snap.conn });
        if (snap.verification !== prev.verification) log.event("verification_panel", { visible: snap.verification });
        if (snap.confirmation !== prev.confirmation) log.event("confirmation_panel", { visible: snap.confirmation });
        if (snap.rpcTop && snap.rpcTop !== prev.rpcTop) log.event("rpc_result", { result: parseRpcResult(snap.rpcTop) });
        if (snap.err && snap.err !== prev.err && snap.err !== "none") log.event("page_error_shown", { text: "[page error text withheld]" });
        if (snap.tracks !== prev.tracks) log.event("remote_tracks", { count: snap.tracks });
        prev = snap;
      } catch { /* page closing */ }
    }, 250);

    const waitFor = async (pred, timeoutS, label) => {
      const until = Math.min(Date.now() + timeoutS * 1000, deadline ?? Number.POSITIVE_INFINITY);
      while (Date.now() < until) {
        if (aborted) throw new Error(`aborted: ${aborted}`);
        if (await pred()) return true;
        await sleep(100);
      }
      throw new Error(`timeout waiting for ${label}`);
    };
    const waitListening = (timeoutS, label) => {
      let since = null;
      return waitFor(() => {
        if (snap.agentState === "listening") { since ??= Date.now(); return Date.now() - since >= 800; }
        since = null;
        return false;
      }, timeoutS, label);
    };
    const waitRpc = async (method, timeoutS) => {
      let result = null;
      await waitFor(() => {
        if (snap.rpcTop && snap.rpcTop.includes(method)) { result = parseRpcResult(snap.rpcTop); return true; }
        return false;
      }, timeoutS, `rpc ${method}`);
      return result;
    };

    // The code is read from the simulated test inbox, never from the caller's page (BL-01). It is never logged.
    const inboxCode = async () => {
      if (!testInbox) throw new Error("no test inbox session: set ACC_DESK_URL and the test inbox login");
      let code = null;
      await waitFor(async () => (code = await testInbox.newestCode()) !== null, 15, "delivered code");
      return code;
    };

    const runStep = async (step) => {
      const entry = { id: step.id, do: step.do, status: "run" };
      verdict.steps.push(entry);
      log.step = step.id; // tags every event this step writes (the ordering proof reads step_id)
      if (args.offline && step.do !== "speak" && step.do !== "snapshot") {
        entry.status = "skipped_offline";
        log.event("step_skipped_offline", { id: step.id, do: step.do });
        return;
      }
      switch (step.do) {
        case "wait_agent":
          await waitFor(() => snap.agentState === step.state, step.timeout_s ?? 60, `agent ${step.state}`);
          break;
        case "speak": {
          if (!args.offline) await waitListening(60, "turn-taking precondition");
          const w = wavFor(step.wav);
          log.event("speak_start", { step: step.run_sheet_step ?? null, wav: w.file, duration_s: w.durationS, sha256_12: w.sha256.slice(0, 12) });
          const played = await withDeadline(page.evaluate(async (b64) => window.__accMic.play(b64), w.base64), deadline, "speak");
          await log.waitNextMarker();
          log.event("speak_end", { wav: w.file, played_s: Number(played).toFixed(2) });
          if (!args.offline) {
            await waitFor(() => snap.agentState !== "listening", 8, "agent response start").catch(() => {});
            await waitListening(60, "agent turn end");
          }
          break;
        }
        case "verify_code": {
          await waitFor(() => snap.verification, 30, "verification panel");
          const code = await inboxCode(); // read here, never logged
          await page.fill("#code", code); // the value stays in this process; it is never logged
          log.event("code_entered", {});
          await page.click("#submit");
          const r = await waitRpc("verification.submit", 15);
          log.event("verification_result", { result: r });
          if (r !== "verified") throw new Error(`verification result ${r}`);
          break;
        }
        case "click":
          if (step.min_gap_from) {
            // Deliberate gap (X-10): the click waits until MIN_GAP_MS (3 x T) after the named spoken utterance ended.
            const from = log.findEvent((e) => e.kind === "speak_end" && e.step_id === step.min_gap_from);
            if (!from) throw new Error(`gap reference not spoken: ${step.min_gap_from}`);
            const wait = gapRemainingMs(from.epoch_ms, Date.now(), MIN_GAP_MS);
            if (Date.now() + wait > deadline) throw new Error("gap would exceed the call limit");
            if (wait > 0) await sleep(wait);
            log.event("gap_enforced", { from: step.min_gap_from, required_ms: MIN_GAP_MS });
          }
          await waitFor(async () => !(await page.isDisabled(step.selector).catch(() => true)), 15, `enabled ${step.selector}`);
          await page.click(step.selector);
          await log.waitNextMarker();
          log.event("click", { selector: step.selector });
          break;
        case "expect_visible": {
          const want = step.check !== "hidden";
          const key = step.selector === "#confirm" || step.selector === "#decline" ? "confirmation" : "verification";
          await waitFor(() => snap[key] === want, step.timeout_s ?? 30, step.label);
          log.event("expect", { label: step.label, ok: true });
          break;
        }
        case "expect_context_used": {
          // Content-free: only the parsed seeded fields are checked (lib/context.mjs). Whether the AI re-asks a fact is an audio
          // review item, not a harness judgement.
          await waitFor(async () => {
            if (containerReader && typeof containerReader.check === "function") await containerReader.check();
            return contextExpectationMet(step, contextWatcher.seen());
          }, step.timeout_s ?? 30, step.label);
          log.event("expect", { label: step.label, ok: true, result: "seeded" });
          entry.review = "audio: the AI does not re-ask a fact already given (AH-06/AH-07)";
          break;
        }
        case "expect_rpc": {
          const r = await waitRpc(step.method, step.timeout_s ?? 30);
          log.event("expect", { label: step.label, result: r, ok: r === step.result });
          if (r !== step.result) throw new Error(`expected ${step.result}, got ${r}`);
          break;
        }
        case "snapshot":
          // Record snapshots are taken on the Hub, not here (RECORD-CHECKS-AND-CLEANUP.md). Screenshot only.
          await shot(page, runDir, step.label, log);
          break;
        case "hangup":
          await log.waitNextMarker();
          log.event("hangup", {});
          if (snap.conn !== "disconnected") {
            await page.click("#disconnect");
            await waitFor(() => snap.conn === "disconnected", 15, "disconnect");
          }
          break;
        default:
          throw new Error(`unhandled action ${step.do}`);
      }
      entry.status = "ok";
    };

    if (wren) {
      // ui: wren chat (S2-8 section 4.1): before the reservation. Only the count of characters is logged, never the text.
      for (const message of scenario.chat) {
        if (!(await elState(page, tid(WREN_CHAT.panel))).visible) await page.click(tid(WREN_CHAT.launcher));
        const before = await page.locator("[data-answer]").count();
        await page.fill(tid(WREN_CHAT.input), message);
        await page.press(tid(WREN_CHAT.input), "Enter");
        await waitFor(async () => (await page.locator("[data-answer]").count()) > before
          && (await page.locator(tid(WREN_CHAT.thinking)).count()) === 0, 60, "chat answer");
        log.event("chat_sent", { chars: message.length });
      }
      // Staff context (D-05): logged in before the reservation. A failed login spends no call.
      if (hasStaffSteps(scenario)) {
        staffCtx = await openStaffContext({
          browser,
          deskOrigin,
          user: fake ? fakeSite.staffUser : secrets.ACC_D05_USER,
          password: fake ? fakeSite.staffPassword : secrets.ACC_D05_PASSWORD,
          initScripts: INIT_SCRIPTS,
          applyPolicy,
          log,
        });
      }
    }
    // The test inbox (BL-01): logged in before the reservation. A failed login spends no call.
    if (needsInbox && deskOrigin) {
      testInbox = await openTestInbox({
        browser,
        deskOrigin,
        user: fake ? fakeSite.inboxUser : secrets.ACC_TEST_INBOX_USER,
        password: fake ? fakeSite.inboxPassword : secrets.ACC_TEST_INBOX_PASSWORD,
        log,
      });
    }
    if (args.offline) armDeadline(Date.now());
    if (!args.offline) {
      // Start clock sample, before any reservation: no offset means no ordering proof, so no call is spent.
      clockStart = await fetchClockSample(siteClockUrl, "start");
      log.event("clock_sample", { phase: "start", ok: !clockStart.error });
      // Refused before the reservation: a start sample without a Date header or over the round-trip cap spends no call.
      const startProblem = startSampleProblem(clockStart);
      if (startProblem) throw new Error(`clock offset not established: ${startProblem}`);
      // Order is fixed: baseline snapshot must PASS, then the cap slot is reserved, then the token is
      // minted. Any failure before the reservation leaves the ledger untouched and mints nothing.
      // Container log: one successful read from the run start before anything is reserved or minted. A failed or
      // unfinished read means the worker log cannot be watched for stop rules, so no call is dispatched.
      if (containerReader && !(await containerReader.initialRead({ timeoutMs: 10000 }))) {
        throw new Error("worker container log: initial read failed before dispatch; no call reserved");
      }
      // S2-7 Sol r12 finding 3: the room is bound before any reservation; every usage and call-log record must name it.
      // ui: wren binds at call-token capture instead (the room is the returned call key; room_prefix is refused for wren).
      const room = wren ? null : `${scenario.room_prefix}-${stamp.toLowerCase()}`;
      if (!wren) {
        spendRoom = room;
        if (callUsageWatcher) callUsageWatcher.bindRoom(room);
        if (callLogWatcher) callLogWatcher.bindRoom(room);
      }
      callsUsed = await gateBeforeMint({
        snapshot: () => checkPrerunSnapshot(runDir, log, verdict, baselineCounts, runId, redactJsonText),
        monitor: stopWatch, // the active monitor (docker reader or file tail): a latched failure stops the call before the reservation
        stopped: stopObserved,
        reserve: () => {
          if (stopRule) throw new Error(`stop rule ${stopRule} fired before reservation; no call reserved`);
          if (campaignId === AH_CAMPAIGN.id) {
            // acc-ah-protocol: the reserved interval is the scenario cap PLUS the shutdown margin, costed at worst case
            // before any token. Refusals record nothing.
            const reservedSeconds = scenario.max_seconds + AH_CAMPAIGN.shutdownMarginSeconds;
            reservation = reserveAhCall(ledgerPath, { callId: scenario.id, round: Number(process.env.ACC_AH_ROUND), worstCaseSeconds: reservedSeconds, rerunOf: args.rerunOf });
            reservedAtMs = Date.now();
            armDeadline(reservedAtMs);
            log.event("call_reserved", { calls_used: reservation.calls, cap: AH_CAMPAIGN.hardCalls, campaign: campaignId, worst_case_usd: reservation.worst.usd, minutes_used: reservation.minutesUsed, est_cost_usd: reservation.estCostUsd });
            return reservation.calls;
          }
          reservation = reserveCallRecord(ledgerPath, scenario.id, DEFAULT_CALL_CAP);
          reservedAtMs = Date.now();
          armDeadline(reservedAtMs);
          log.event("call_reserved", { calls_used: reservation.calls, cap: DEFAULT_CALL_CAP });
          return reservation.calls;
        },
      });
      if (wren) preWorkReason = "infra"; // ui: wren connects below (connectWren)
      if (!wren) {
      // Live connect. The token is minted in this process and handed straight to the page.
      preWorkReason = "infra"; // connect stage: token, room, join and dispatch
      // The monitor is rechecked before the mint, before the token fill and immediately before the Connect click (lib/gate.mjs).
      await dispatchGuarded({
        monitor: stopWatch,
        stopped: stopObserved,
        // F4: the durable halt state (marker file, ledger campaign_halt) is checked at every post-reservation gate.
        durableHalt: campaignId === AH_CAMPAIGN.id ? () => durableHaltReason(ledgerPath) : null,
        mint: async () => {
          const token = await mintParticipantToken({
            room,
            identity: scenario.identity,
            validFor: "15m",
            agent: "ai-receptionist",
            env: { ...process.env, LIVEKIT_URL: secrets.LIVEKIT_URL, LIVEKIT_API_KEY: secrets.LIVEKIT_API_KEY, LIVEKIT_API_SECRET: secrets.LIVEKIT_API_SECRET },
          });
          const claims = decodeClaims(token);
          log.event("token_claims", { room: claims.room, room_join: claims.roomJoin, ttl_seconds: claims.ttl_seconds, has_agent_dispatch: claims.has_agent_dispatch });
          if (claims.room !== room || !claims.roomJoin || claims.ttl_seconds > 900 || !claims.has_agent_dispatch) {
            throw new Error("token claims unexpected");
          }
          return token;
        },
        fillUrl: () => page.fill("#url", secrets.LIVEKIT_URL),
        fillToken: (token) => page.fill("#token", token),
        click: () => page.click("#connect"), // caller.js clears its own token field on Connect
      });
      await waitFor(() => snap.conn === "connected", 30, "connected");
      await waitFor(() => snap.agentPresent, 60, "agent dispatched");
      // S2-7 Sol r12 spec 3.3: the worker's budget line for this room must arrive within the deadline, or the call ends.
      if (campaignId === AH_CAMPAIGN.id && callUsageWatcher) {
        const budgetDeadline = Date.now() + AH_SPEND.budgetLineSeconds * 1000;
        while (!callUsageWatcher.evidence.budget && !aborted && Date.now() < budgetDeadline) await sleep(250);
        if (!callUsageWatcher.evidence.budget && !aborted) endCallSpend("budget-unverified");
      }
      await waitFor(() => (snap.mic || "").startsWith("on"), 15, "microphone publishing");
      log.event("connected", { agent_present: true });
      preWorkReason = "harness";
      }
    }

    // ui: wren connect (S2-8 section 4.1), live and fake. Defined here, run right after the reservation (live) or at once (fake).
    const guestReached = async (timeoutS) => {
      let hit = "timeout";
      try {
        await waitFor(async () => {
          for (const e of await guestMonitor.history(0)) {
            if (e.testid !== WREN.panel) continue;
            if (e.state === "ai_active") { hit = "ai_active"; return true; }
            if (e.state === "ended") { hit = "ended"; return true; }
          }
          return false;
        }, timeoutS, "guest connected");
      } catch (err) {
        if (String(err.message).startsWith("aborted")) throw err;
      }
      return hit;
    };
    const connectWren = async () => {
      preWorkReason = "infra";
      verdict.connected = false;
      const run = fake
        ? (process.env.ACC_AH_RUN || `acc-ah-protocol-r1-${new Date().toISOString().slice(0, 10).replace(/-/g, "")}`)
        : process.env.ACC_AH_RUN;
      const round = fake ? 1 : Number(process.env.ACC_AH_ROUND);
      await dispatchGuarded({
        monitor: stopWatch,
        stopped: stopObserved,
        durableHalt: campaignId === AH_CAMPAIGN.id && !fake ? () => durableHaltReason(ledgerPath) : null,
        mint: async () => mintAdmission({
          key: fake ? fakeSite.admissionKey : admissionKey,
          run,
          round,
          scenario: scenario.id,
          kind: args.rerunOf ? "rerun" : "protocol",
          maxCallS: scenario.max_seconds,
        }),
        fillUrl: async () => {},
        fillToken: (adm) => tokenRoute.arm(adm),
        click: () => page.click(tid(WREN.start)),
      });
      const tr = await tokenRoute.result(20000);
      if (!tr.ok) {
        // The reason names the refusal code only; no admission, token or URL is in it.
        verdict.failures.push({ step: "connect", reason: tr.error });
        return;
      }
      verdict.call_key = tr.callKey;
      verdict.ah_run = run;
      if ((await guestReached(60)) !== "ai_active") {
        neverConnected = true;
        verdict.failures.push({ step: "connect", reason: "never connected" });
        return;
      }
      wrenConnected = true;
      verdict.connected = true;
      // S2-7 spend cap: the worker budget line for this call must arrive, or the call ends (live AH only).
      if (campaignId === AH_CAMPAIGN.id && callUsageWatcher) {
        const budgetDeadline = Date.now() + AH_SPEND.budgetLineSeconds * 1000;
        while (!callUsageWatcher.evidence.budget && !aborted && Date.now() < budgetDeadline) await sleep(250);
        if (!callUsageWatcher.evidence.budget && !aborted) endCallSpend("budget-unverified");
      }
      if ((await elState(page, tid(WREN.enableAudio))).visible) await page.click(tid(WREN.enableAudio));
      await waitFor(async () => (await elState(page, tid(WREN.mute))).enabled, 15, "guest microphone control");
      preWorkReason = "harness";
      log.event("connected", { agent_present: true });
    };
    if (wren) await connectWren();

    // Offline checks (no connect): page, SDK, mic shim, injection and remote-capture code paths.
    if (args.offline && !wren) {
      const probe = await page.evaluate(() => ({ sdk: typeof window.LivekitClient !== "undefined", shims: !!(window.__accMic && window.__accRec) }));
      verdict.checks.push({ name: "page_and_shims_loaded", ok: probe.shims, detail: "caller.html loaded with the mic shim and remote recorder" });
      verdict.checks.push({ name: "livekit_sdk_loaded_with_sri", ok: probe.sdk, detail: probe.sdk ? "pinned livekit-client@2.24.1 loaded" : "SDK not loaded (network or SRI failure)" });
      const probeStep = scenario.steps.find((s) => s.do === "speak");
      if (probeStep) {
        const w = wavFor(probeStep.wav);
        const mic = await page.evaluate(async (b64) => {
          const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
          const live = stream.getAudioTracks()[0].readyState === "live";
          const rec = new MediaRecorder(stream, { mimeType: "audio/webm;codecs=opus" });
          const chunks = [];
          rec.ondataavailable = (e) => chunks.push(e.data);
          rec.start(200);
          await window.__accMic.play(b64);
          await new Promise((r) => setTimeout(r, 300));
          rec.stop();
          await new Promise((r) => rec.addEventListener("stop", r, { once: true }));
          const bytes = new Uint8Array(await new Blob(chunks, { type: "audio/webm" }).arrayBuffer());
          const decoded = await new AudioContext().decodeAudioData(bytes.buffer.slice(0));
          const ch = decoded.getChannelData(0);
          let peak = 0; for (let i = 0; i < ch.length; i++) { const v = Math.abs(ch[i]); if (v > peak) peak = v; }
          let bin = ""; for (let i = 0; i < bytes.length; i += 8192) bin += String.fromCharCode(...bytes.subarray(i, i + 8192));
          return { live, durationS: decoded.duration, peak, webmB64: btoa(bin) };
        }, w.base64);
        writeFileSync(join(runDir, "audio", "offline-mic-injection.webm"), Buffer.from(mic.webmB64, "base64"));
        verdict.checks.push({ name: "mic_track_live", ok: mic.live, detail: "getUserMedia(audio) returned a live track" });
        verdict.checks.push({ name: "mic_injection_matches_wav", ok: Math.abs(mic.durationS - w.durationS) < 0.35 && Math.abs(mic.peak - w.peak) < 0.15, detail: `${w.file}: wav ${w.durationS}s peak ${w.peak}; captured ${mic.durationS.toFixed(2)}s peak ${mic.peak.toFixed(3)}` });

        // Remote-audio path: a local <audio> element appended to #audio-sink, as caller.js does for a
        // remote track. The recorder must capture it, and the capture must match the source.
        const remote = await page.evaluate(async (file) => {
          const sink = document.getElementById("audio-sink");
          const el = document.createElement("audio");
          el.src = `/__wavs/${file}`;
          sink.appendChild(el);
          await new Promise((resolve) => { el.addEventListener("ended", resolve, { once: true }); el.addEventListener("error", resolve, { once: true }); el.play().catch(resolve); });
          const idx = Number(el.dataset.accRecIndex);
          const entry = window.__accRec.tracks[idx];
          if (!entry || !entry.recorder) return { captured: false };
          await new Promise((r) => setTimeout(r, 300));
          if (entry.recorder.state !== "inactive") await new Promise((r) => { entry.recorder.addEventListener("stop", r, { once: true }); entry.recorder.stop(); });
          const bytes = new Uint8Array(await new Blob(entry.chunks, { type: entry.mimeType || "audio/webm" }).arrayBuffer());
          const decoded = await new AudioContext().decodeAudioData(bytes.buffer.slice(0));
          const ch = decoded.getChannelData(0);
          let peak = 0; for (let i = 0; i < ch.length; i++) { const v = Math.abs(ch[i]); if (v > peak) peak = v; }
          el.remove();
          return { captured: true, durationS: decoded.duration, peak, bytes: bytes.length };
        }, probeStep.wav);
        verdict.checks.push({ name: "remote_capture_matches_source", ok: remote.captured && Math.abs(remote.durationS - w.durationS) < 0.35 && Math.abs(remote.peak - w.peak) < 0.15, detail: `captured=${remote.captured}; capture ${remote.durationS ? remote.durationS.toFixed(2) : "n/a"}s peak ${remote.peak ? remote.peak.toFixed(3) : "n/a"} vs source ${w.durationS}s peak ${w.peak}` });
      }
    }

    // ui: wren steps run through lib/ah-steps.mjs.
    const runner = wren ? createAhStepRunner({
      guest: { page, monitor: guestMonitor },
      staff: staffCtx,
      cursors,
      log,
      waitFor,
      withDeadline: (promise, label) => withDeadline(promise, deadline, label),
      wavFor: (file) => wavFor(file),
      manifestEntry: (file) => manifestWavs.find((w) => w.file === file),
      live: !fake,
      codeSource: inboxCode,
      staffOpen: async (timeoutS) => {
        if (!staffCtx) throw new Error("staff step without a staff context");
        return staffOpenTicket(staffCtx, { deskOrigin, timeoutMs: timeoutS * 1000, log });
      },
      shotDir: join(runDir, "shots"),
    }) : null;
    scenarioWorkStarted = true;
    for (const step of scenario.steps) {
      // A ui: wren connect that did not complete runs no scenario step (S2-8 section 4.7).
      if (wren && !wrenConnected) break;
      try {
        if (wren) {
          verdict.steps.push({ id: step.do, do: step.do, status: "run" });
          await runner.run(step);
          verdict.steps[verdict.steps.length - 1].status = "ok";
        } else {
          await runStep(step);
        }
      } catch (err) {
        const e = verdict.steps[verdict.steps.length - 1];
        if (e) e.status = "failed";
        // Scan the whole error text first; only the report copy is shortened.
        const fullText = String(err.message || "error");
        const rule = scanText(fullText);
        if (rule) onStop(rule);
        const reason = reasonFor(fullText, rule);
        verdict.failures.push({ step: step.id, reason });
        log.event("step_failed", { id: step.id, reason });
        break; // fail closed: no later steps after a failed step
      }
    }
    clearInterval(monitor);
    if (deadlineTimer) clearTimeout(deadlineTimer);
    if (wren) {
      if (guestMonitor) { await guestMonitor.flush(); guestMonitor.stop(); }
      if (staffCtx && staffCtx.monitor) { await staffCtx.monitor.flush(); staffCtx.monitor.stop(); }
      // The state recorder is capped (5000 entries): a run that overflowed cannot prove its expectations.
      const overflowed = await page.evaluate(() => window.__accStatesOverflow === true).catch(() => true);
      const staffOverflow = staffCtx ? await staffCtx.page.evaluate(() => window.__accStatesOverflow === true).catch(() => true) : false;
      verdict.checks.push({ name: "panel_state_history_complete", ok: !overflowed && !staffOverflow, detail: "panel state history within its cap" });
    }
    if (!args.offline) {
      // Hang up, then tail ACC_WORKER_LOG until the worker writes its shutdown TP Call Log
      // (`calls.log_call` with `status: "committed"`, typically ~20 s after room empty timeout; wait up to 90 s).
      if (wren && wrenConnected && guestMonitor && guestMonitor.current()?.state !== "ended") {
        await page.click(tid(WREN.hangup)).catch(() => {});
      }
      if (!wren && snap.conn && snap.conn !== "disconnected") await page.click("#disconnect").catch(() => {});
      let callLogWritten = false;
      let callLogMsg;
      if (stopRule) {
        callLogMsg = `call log wait skipped (stop rule fired: ${stopRule})`;
      } else {
        // The post-hangup wait is part of the reserved interval: it is bounded by the call deadline, never beyond it.
        callLogWritten = await waitForCallLog(stopWatch, callLogWatcher, { timeoutMs: Math.max(0, Math.min(CALL_LOG_WAIT_MS, deadline - Date.now())), shouldStop: () => Boolean(stopRule) || Boolean(stopWatch && stopWatch.failure()) });
        callLogMsg = callLogWritten ? "call log written; safe to stop the worker" : "call log NOT seen; do not stop the worker yet";
      }
      verdict.checks.push({ name: "worker_call_log_written", ok: callLogWritten, detail: callLogMsg });
      console.log(callLogMsg);
      // End clock sample (X-10): the second offset, after the worker's shutdown write has had time to land.
      clockEnd = await fetchClockSample(siteClockUrl, "end");
      log.event("clock_sample", { phase: "end", ok: !clockEnd.error });
      verdict.pending_hub_steps = [
        "post-hangup timeline (Hub: hub-snapshot --label post-hangup, same --run-id)",
        "record checks (Hub: check-call --call, --run-id, --expect; ordering proof and record rules)",
      ];
    }
    log.step = null;

    // Remote audio: stop each recorder, then collect one webm per track (the caller's own mic is not recorded).
    const tracks = await saveRemoteAudio();
    verdict.checks.push({ name: "remote_track_recorder_ran", ok: args.offline ? true : tracks.length > 0, detail: `${tracks.length} track recorder(s)` });
    await shot(page, runDir, "end", log, wren ? WREN_MASKS : MASKED).catch(() => {});
    verdict.checks.push({ name: "egress_policy", ok: true, detail: `requests blocked by host: ${JSON.stringify(Object.fromEntries(blocked))}; page errors: ${pageErrorCount}` });
    if (staffCtx) await staffCtx.context.close().catch(() => {});
    if (testInbox) await testInbox.close().catch(() => {});
    await context.close().catch(() => {});
  } catch (err) {
    // Scan the whole error text first; only the report copy is shortened.
    const fullText = String(err.message || "error");
    const rule = scanText(fullText);
    if (rule) onStop(rule);
    const reason = reasonFor(fullText, rule);
    verdict.failures.push({ step: "harness", reason });
    log.event("harness_error", { reason });
    if (err instanceof CallCapReached) verdict.failures.push({ step: "cap", reason: "call cap reached" });
    if (reservation && !scenarioWorkStarted) preWorkFailure = { reason: preWorkReason, scenarioWorkStarted: false };
  } finally {
    // Shutdown runs on every path, error paths included. The hard timer stays armed until the browser has closed: it is
    // the last bound on the reserved interval, so it is cleared only after the close (finding 1).
    // Persist any recorded remote audio before browser teardown closes the page.
    await saveRemoteAudio();
    // A browser close that rejects or times out is not a clean finish: coverage is then not established (below).
    // Shutdown: the deadline hard close's outcome when it has run, otherwise a graceful close, and a forced termination
    // when that fails. A forced termination is never a confirmed shutdown, so the run is not covered.
    // The same shared shutdown: a run that already started it (stop, monitor loss, deadline) awaits that one result.
    if (staffCtx) await staffCtx.context.close().catch(() => {});
    if (testInbox) await testInbox.close().catch(() => {});
    const browserShutdown = await shutdown.run();
    const browserClosed = browserShutdown.closed;
    // The hard timer is disarmed only after a confirmed shutdown; otherwise it stays armed and forces termination at the cap.
    if (browserClosed && hardTimer) clearTimeout(hardTimer);
    if (deadlineTimer) clearTimeout(deadlineTimer);
    if (!browserClosed) verdict.failures.push({ step: "browser", reason: "browser did not close cleanly at shutdown; worker log coverage is not established" });
    if (server) server.close();
    if (fakeSite) await fakeSite.close().catch(() => {});
    // Read the worker log AFTER browser teardown, so every byte written up to EOF is read before the verdict is sealed.
    // Container mode: a bounded final read (lib/container-log.mjs). File mode: a drain to EOF. Coverage that cannot be
    // established (file removed, replaced, truncated or rewritten, unreadable at EOF, a failed docker read, or a browser
    // that did not close) is a failure of the run, and the reservation is never finalized as DONE (settleRun below).
    if (containerReader) logComplete = (await containerReader.finalRead({ timeoutMs: 10000 })).complete;
    else if (stopWatch) logComplete = stopWatch.drain().complete;
    if (containerReadFailed) logComplete = false;
    if (!browserClosed) logComplete = false;
    if (!logComplete) verdict.failures.push({ step: "worker-log", reason: "worker log coverage not established: it could not be read to its end at shutdown" });
    // Counts only: the raw docker output is never stored (finding 5).
    if (containerReader) log.event("worker_log_coverage", { source: "docker", ...containerReader.stats(), complete: logComplete });
    await log.waitNextMarker();
    log.event("run_end", {});
  }
  // A stop rule marks the reserved call FAILED-STOP (still counted). Nothing is retried after this point.
  // The reservation is settled by its id: DONE only with log coverage and no stop; a stop is FAILED-STOP; otherwise
  // it is held IN_PROGRESS behind a halt marker. A ledger that cannot be written exits 4 (see operatorExit).
  let ledgerFailure = null;
  if (haltMarkerFailed) ledgerFailure = { ledgerMessage: "provider stop NOT persisted to the halt marker; do not run again until the ledger is checked", halted: false, haltMarker: null };
  if (reservation) {
    // AH: minutes = time since the reservation, capped at the reserved worst case (never an under-count).
    // The minutes are the real elapsed time, never clamped to the reservation: an overrun is HALTED by the ledger (finding 1).
    // The room-bound measured usage is charged in the SAME locked write that finalizes the entry (lib/counter.mjs settleAhRun).
    // S2-7 Sol r12: one locked write per outcome. The charge is the larger of the room-bound measured usage and the minutes, plus
    // the shared reserve; missing evidence charges the reserved worst case (lib/counter.mjs settleAhRun).
    const usageEvidence = callUsageWatcher ? callUsageWatcher.evidence : null;
    const elapsedMin = (Date.now() - reservedAtMs) / 60000;
    const measuredUsdNow = campaignId === AH_CAMPAIGN.id && usageEvidence ? measuredCallUsd(usageEvidence, elapsedMin) : null;
    const spendStop = spendReason ?? (usageEvidence && usageEvidence.workerStop ? usageEvidence.workerStop.reason : null);
    if (spendStop) verdict.spend_stop = redact(String(spendStop)).slice(0, 40);
    const evidenceSummary = summarizeUsageEvidence(usageEvidence);
    const partialUsdNow = campaignId === AH_CAMPAIGN.id && usageEvidence ? partialCallUsd(usageEvidence) : null;
    const fin = campaignId === AH_CAMPAIGN.id
      ? settleAhRun(ledgerPath, reservation.reservationId, { stopRule, logComplete, failure: preWorkFailure, minutes: elapsedMin, measuredUsd: measuredUsdNow, partialUsd: partialUsdNow, spendStop, evidence: evidenceSummary })
      : settleRun(ledgerPath, reservation.reservationId, { stopRule, logComplete });
    verdict.ledger = redact(fin.ledgerMessage); // ledger error text can name the file: path-scrubbed like every other write
    if (fin.halt) verdict.failures.push({ step: "ledger", reason: "campaign HALTED in the ledger; owner review required before any further reservation" });
    if (!fin.recorded) {
      ledgerFailure = fin;
      verdict.failures.push({ step: "ledger", reason: "reservation not finalized; campaign halted for operator review" });
    }
    if (usageEvidence) log.event("usage_settled", { foreign_usage_records: usageEvidence.foreignCount });
  } else if (stopRule) {
    // Sol r11 finding 1: a stop before any reservation is persisted as campaign_halt with no call slot charged, so a later
    // invocation refuses before Connect. Offline runs have no ledger and never observe a stop.
    if (ledgerPath && campaignId === AH_CAMPAIGN.id) {
      try {
        const rec = await recordAhProviderStopRetrying(ledgerPath, { rule: stopRule });
        verdict.ledger = `no call reserved before the stop; provider stop recorded as campaign_halt id ${rec.haltId} (no call slot charged); ${haltClearSteps(rec.haltId)}`;
      } catch (err) {
        verdict.failures.push({ step: "ledger", reason: "provider stop before reservation not recorded in the ledger; no call is refused on the next run" });
        verdict.ledger = `no call reserved before the stop; provider stop NOT recorded (${redact(String(err && err.message ? err.message : "unknown")).slice(0, 120)})`;
      }
    } else {
      verdict.ledger = "no call reserved before the stop; ledger unchanged";
    }
  }
  if (stopRule) verdict.stop_rule = stopRule;

  // Seal: verdict, transcript, events, redaction report, hashes, protected folder.
  verdict.finished_at = new Date().toISOString();
  verdict.calls_used = callsUsed;
  verdict.wavs = [...wavs.values()].map(({ base64, ...rest }) => rest);
  // Ordering capture (X-10): derived from the event log and the two clock samples, sealed with the bundle.
  // A live run whose clock offset is not OK fails here, so the evidence is never sealed as complete.
  const capture = buildOrderingCapture({
    scenario: scenario.id,
    mode,
    runId,
    events: log.events,
    clockStart,
    clockEnd,
    clockNote: args.offline ? "offline run: no clock sampled, no call placed" : null,
  });
  if (!args.offline) verdict.checks.push({ name: "site_clock_offset", ok: capture.clock.status === "OK", detail: `clock ${capture.clock.status}` });
  if (fake) {
    const flog = fakeSite.log();
    verdict.checks.push({ name: "fake_no_unexpected_actions", ok: flog.unexpected.length === 0, detail: `unexpected operations: ${flog.unexpected.length}` });
    verdict.checks.push({ name: "fake_admission_verified", ok: flog.admissions_verified === 1 && flog.token_requests === 1, detail: `admissions verified ${flog.admissions_verified}, token requests ${flog.token_requests}` });
  }
  const stepsOk = verdict.steps.every((s) => s.status === "ok" || s.status === "skipped_offline");
  const checksOk = verdict.checks.every((c) => c.ok);
  verdict.status = verdict.failures.length === 0 && stepsOk && checksOk
    ? (args.offline ? "PREP_CHECKS_PASS" : "CALL_COMPLETE_PENDING_RECORD_CHECKS")
    : "FAIL";
  if (stopRule) verdict.status = "FAILED-STOP";
  if (wren) {
    verdict.connected = wrenConnected;
    verdict.pending_hub_steps = wrenPendingHubSteps(scenario.id, neverConnected);
  }
  if (fake) {
    if (neverConnected) verdict.status = "FAKE_ROOM_NEVER_CONNECTED";
    else verdict.status = verdict.failures.length === 0 && stepsOk && checksOk ? "FAKE_ROOM_PASS" : "FAIL";
  }
  verdict.failures = verdict.failures.map((f) => ({ ...f, reason: redact(f.reason) }));
  // Structured files are redacted by value before serialisation (lib/redact.mjs), never as serialised text.
  writeFileSync(join(runDir, "verdict.json"), JSON.stringify(redactObject(verdict), null, 2) + "\n");
  writeFileSync(join(runDir, "events.jsonl"), log.events.map((e) => JSON.stringify(redactObject(e))).join("\n") + "\n");
  writeFileSync(join(runDir, "transcript.txt"), redact(readFileSync(log.path, "utf8")));
  writeFileSync(join(runDir, "ordering-capture.json"), JSON.stringify(redactObject(capture), null, 2) + "\n");
  writeFileSync(join(runDir, "redaction.json"), JSON.stringify({
    secret_values_loaded: stats().secretValues,
    replacements_applied: stats().replacements,
    masked_selectors: MASKED,
    video: "not recorded: Playwright video cannot mask the verification code field; screenshots are masked instead",
    token_in_bundle: false,
  }, null, 2) + "\n");

  // A leaking text file is deleted before the refusal. The refusal writes a FRESH minimal report
  // (status, file names, rules) built from the leak list, and scans that file; the in-memory verdict
  // is never written on this path.
  const leaks = purgeLeaks(walk(runDir), runDir, assertClean);
  if (leaks.length) {
    const verdictPath = join(runDir, "verdict.json");
    writeFileSync(verdictPath, JSON.stringify(buildRefusalReport(scenario.id, mode, leaks), null, 2) + "\n");
    const refusalLeaks = purgeLeaks([verdictPath], runDir, assertClean);
    const leakMessage = `bundle refused: ${leaks.map((l) => `${l.file} (${l.rule}, deleted)`).join("; ")}${refusalLeaks.length ? "; refusal report withheld" : ""}`;
    // A ledger that could not be finalized still wins (exit 4), and the leak is reported as well (see lib/exit.mjs).
    return operatorExit({ status: verdict.status, leakMessage, ledgerFailure });
  }
  const sums = walk(runDir).map((f) => `${createHash("sha256").update(readFileSync(f)).digest("hex")}  ${f.slice(runDir.length + 1).replaceAll("\\", "/")}`);
  writeFileSync(join(runDir, "SHA256SUMS.txt"), sums.join("\n") + "\n");
  // Portable permission step: POSIX 700/600 on the Hub; a logged no-op on Windows (lib/portable.mjs).
  const perms = restrictRunFolder(runDir);
  console.log(`${scenario.id} ${mode}: ${verdict.status}; bundle ${runDir}; permissions ${perms.status}`);
  // Exit codes: FAILED-STOP 2, FAIL 1, pass 0, ledger not finalized 4 (see lib/exit.mjs).
  return operatorExit({ status: verdict.status, ledgerFailure });
}

// ---- helpers -----------------------------------------------------------------------------------

// The Hub steps a ui: wren run leaves to acc_voice_records.py (S2-8 section 4.7). Placeholders only.
function wrenPendingHubSteps(scenarioId, neverConnectedRun) {
  const snapshot = "Hub: acc_voice_records.py ah-snapshot --label post-hangup --run-id <ACC_VOICE_RUN_ID> (after the 10-minute finalize window)";
  const check = `Hub: acc_voice_records.py ah-check --scenario ${scenarioId} --call-key <call_key> --run-id <ACC_VOICE_RUN_ID> --staff-user <staff> --runtime-user <runtime>`;
  if (neverConnectedRun) return [snapshot, `${check} (never-connected records, expected-records.md section 4.5)`];
  return [snapshot, check];
}

// The reason written to the transcript, events and verdict. A matched stop rule is reported as its rule id
// ONLY: the matching text (which may hold a URL, key fragment or model name) is never written.
function reasonFor(fullText, rule) {
  return rule ? `stop-rule:${rule}` : fullText.slice(0, 200);
}

function readPageState() {
  const t = (id) => { const e = document.getElementById(id); return e ? e.textContent : null; };
  const shown = (id) => { const e = document.getElementById(id); return !!e && !e.hidden; };
  const rpc = document.querySelector("#rpc-log li");
  return {
    agent: t("agent-state"), conn: t("conn-state"), mic: t("mic-state"), err: t("error"),
    verification: shown("verification"), confirmation: shown("confirmation"),
    rpcTop: rpc ? rpc.textContent : null,
    tracks: window.__accRec ? window.__accRec.tracks.length : 0,
  };
}

class RunLog {
  constructor(dir, redact, stamp, id, mode, maxSeconds) {
    this.redact = redact;
    // Call-relative clock: one performance.now() anchor here (run start). See lib/callclock.mjs.
    this.clock = createCallClock();
    this.clock.anchor();
    this.events = [];
    this.lastMarkerMs = null;
    this.step = null; // the scenario step running now; every event carries it as step_id
    this.path = join(dir, "transcript.txt");
    writeFileSync(this.path, `# Harness transcript. ${id} ${mode}, run ${stamp}, limit ${maxSeconds}s. Agent speech is not transcribed; review the audio.\n`);
  }
  event(kind, data = {}) {
    const stamp = this.clock.stamp();
    const epochMs = stamp.epoch_ms;
    const t = Number((stamp.t_rel_ms / 1000).toFixed(2));
    // T and t_rel_ms: call-relative offsets. epoch_ms: site clock, kept as the secondary field for the ordering proof.
    // step_id: the scenario step (lib/timing.mjs).
    this.events.push({ t_s: t, T: stamp.T, t_rel_ms: stamp.t_rel_ms, epoch_ms: epochMs, step_id: this.step, kind, ...data });
    if (MARKER_EVENT_KINDS.has(kind)) {
      this.lastMarkerMs = this.lastMarkerMs === null ? epochMs : Math.max(this.lastMarkerMs, epochMs);
    }
    const line = describe(kind, data);
    if (line) appendFileSync(this.path, `[+${t.toFixed(2)}s] ${this.redact(line)}\n`);
  }
  // Ensures real wall-clock time advances past the previous ordering-marker event before recording the next one.
  async waitNextMarker() {
    if (this.lastMarkerMs !== null) await waitNextMs(this.lastMarkerMs);
  }
  findEvent(pred) { return this.events.find(pred) ?? null; }
  eventsText() { return this.events.map((e) => JSON.stringify(e)).join("\n") + "\n"; }
}

function isHttpUrl(value) {
  if (typeof value !== "string") return false;
  try { const u = new URL(value); return u.protocol === "https:" || u.protocol === "http:"; } catch { return false; }
}

function describe(kind, d) {
  switch (kind) {
    case "run_start": return null;
    case "server_up": return `SERVER up on ${d.origin} (127.0.0.1 only)`;
    case "call_reserved": return `CALL reserved ${d.calls_used} of ${d.cap}`;
    case "page_loaded": return `PAGE ${d.path} loaded`;
    case "connected": return "CONNECTED, agent present, microphone publishing";
    case "token_claims": return `TOKEN claims: room ${d.room}, ttl ${d.ttl_seconds}s, dispatch ${d.has_agent_dispatch}`;
    case "agent_state": return `AGENT STATE ${d.state ?? "absent"}`;
    case "speak_start": return `CALLER SPEAKS ${d.wav}${d.step ? ` (run sheet step ${d.step})` : ""}, ${d.duration_s}s`;
    case "speak_end": return `CALLER DONE ${d.wav}`;
    case "click": return `CLICK ${d.selector}`;
    case "code_entered": return "CODE entered (masked)";
    case "verification_result": return `VERIFICATION result ${d.result}`;
    case "rpc_result": return `RPC result ${d.result}`;
    case "expect": return `EXPECT ${d.label}: ${d.ok ? "ok" : "FAILED"}${d.result ? ` (${d.result})` : ""}`;
    case "confirmation_panel": return `CONFIRMATION panel ${d.visible ? "shown" : "hidden"}`;
    case "verification_panel": return `VERIFICATION panel ${d.visible ? "shown" : "hidden"}`;
    case "connection": return `CONNECTION ${d.state}`;
    case "step_skipped_offline": return `SKIP (offline) ${d.id}`;
    case "snapshot_taken": return `SNAPSHOT ${d.label} (masked)`;
    case "step_failed": return `STEP FAILED ${d.id}: ${d.reason}`;
    case "harness_error": return `HARNESS ERROR: ${d.reason}`;
    case "remote_track_captured": return `REMOTE track ${d.index}: ${d.bytes} bytes`;
    case "stop_rule": return `STOP RULE ${d.rule}: run stopped, no retry, no fallback model`;
    case "record_snapshot": return `RECORD SNAPSHOT ${d.label} (${d.source ?? "local"}): ${d.valid ? "valid" : "not valid"}`;
    case "call_state": return `CALL STATE ${d.role} ${d.state} hold ${d.hold} floor ${d.floor}`;
    case "call_key_captured": return "CALL KEY captured from the call-token reply";
    case "chat_sent": return `CHAT message sent (${d.chars} characters)`;
    case "staff_login": return `STAFF login ${d.ok ? "ok" : "failed"}`;
    case "staff_ticket_opened": return "STAFF ticket opened";
    case "staff_action": return `STAFF action ${d.op}${d.claim_ms !== undefined ? ` (claim ${d.claim_ms} ms)` : ""}`;
    case "staff_publishing": return "STAFF microphone publishing";
    case "barge_in": return `BARGE-IN played (mid utterance ${d.mid_utterance})`;
    case "mid_clause_pause": return `MID-CLAUSE pause ${d.pause_ms} ms (AI spoke during pause: ${d.ai_spoke_during_pause})`;
    case "confirmation_answer": return `CONFIRMATION answered ${d.answer}`;
    case "run_end": return "RUN end";
    default: return null;
  }
}

async function shot(page, runDir, label, log, masks = MASKED) {
  const safe = label.replace(/[^A-Za-z0-9_-]/g, "_");
  await page.screenshot({ path: join(runDir, "shots", `${safe}.png`), mask: masks.map((s) => page.locator(s)) });
  await log.waitNextMarker();
  log.event("snapshot_taken", { label: safe });
}

// Pre-run record snapshot, taken ON THE HUB just before the call (acc_voice_records.py hub-snapshot, a
// read-only database read). This machine holds no record credential and runs no record program.
// The harness only reads the finished file named by ACC_VOICE_PRERUN_SNAPSHOT: it must be complete, match
// the Q14 baseline and be fresh (taken_at within the freshness window). Returns true only if all hold.
// Fixed reasons only; the file path is never echoed.
function checkPrerunSnapshot(runDir, log, verdict, baselineCounts, runId, redactCopy) {
  const raw = process.env.ACC_VOICE_PRERUN_SNAPSHOT;
  let problem = null;
  let text = null;
  if (!raw || !isAbsolute(raw)) problem = "ACC_VOICE_PRERUN_SNAPSHOT must be an absolute path to the Hub-written pre-run snapshot";
  else {
    try { text = readFileSync(raw, "utf8"); } catch { problem = "pre-run snapshot file unreadable"; }
  }
  if (text !== null) {
    problem = snapshotFileProblem(text, baselineCounts);
    if (!problem) {
      try {
        const parsed = JSON.parse(text);
        // Bound to this run: a baseline or snapshot taken for another run is refused, never copied.
        problem = snapshotFreshProblem(parsed) ?? (parsed.run_id === runId ? null : "pre-run snapshot is bound to another run");
      } catch { problem = "snapshot is not valid JSON"; }
    }
  }
  const valid = problem === null;
  if (valid) {
    const outDir = join(runDir, "record-snapshots");
    mkdirSync(outDir, { recursive: true });
    writeFileSync(join(outDir, "pre-run.json"), redactCopy(text));
  }
  log.event("record_snapshot", { label: "pre-run", source: "hub", valid });
  verdict.checks.push({ name: "record_snapshot_pre-run", ok: valid, detail: valid ? "Hub pre-run snapshot complete, matches baseline, fresh" : problem });
  return valid;
}

function walk(dir) {
  const out = [];
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) out.push(...walk(p)); else out.push(p);
  }
  return out;
}

function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }
function withTimeout(p, ms) { return Promise.race([p, new Promise((_, rej) => setTimeout(() => rej(new Error("timeout")), ms))]); }
function withDeadline(p, deadline, label) {
  return withTimeout(p, Math.max(deadline - Date.now(), 1)).catch((e) => { throw new Error(`${label}: ${e.message}`); });
}

// Entry point last: classes and helpers above are defined before main() runs.
let parsed;
try {
  parsed = parseArgs(process.argv.slice(2));
} catch (err) {
  console.error(`usage error: ${err && err.message ? err.message : "unknown"}`);
  process.exit(2);
}
main(parsed).then(
  (code) => process.exit(code),
  (err) => { console.error(`harness error: ${err && err.message ? err.message : "unknown"}`); process.exit(2); },
);
