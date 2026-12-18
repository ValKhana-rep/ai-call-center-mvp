// Step runner for ui: wren scenarios (S2-8, section 4.3 to 4.6). Guest steps drive the Wren panel, staff steps drive the
// Desk panel through lib/staff.mjs. Every expectation reads the panel history recorded in the page (inject.mjs stateRecorder),
// so a transition between two harness polls is still seen. Nothing here logs a code, a token or a URL.
import { join } from "node:path";
import { agentStateOf, probe, voiceActiveInWindow, wrongCode, WREN, WREN_PROVISIONAL, tid } from "./panels.mjs";
import { staffJoin, staffOp } from "./staff.mjs";

const STAFF_OP = Object.freeze({ staff_hold: "hold", staff_resume: "resume", staff_return_to_ai: "return_to_ai", staff_hangup: "hang_up" });
const EXPECT_FIELDS = Object.freeze(["state", "hold", "floor", "notice"]);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// The masks for guest screenshots (section 4.6). The staff page has none.
export const WREN_MASKS = Object.freeze([tid(WREN.verifyInput), tid(WREN_PROVISIONAL.verifyDelivered)]);

// ctx: { guest: {page, monitor}, staff: {page, monitor, ticket} | null, cursors: {guest, staff}, log, waitFor(pred, timeoutS, label),
//        withDeadline(promise, label), wavFor(file) -> {file, base64, durationS, sha256}, manifestEntry(file), live: boolean,
//        codeSource: async () => string, staffOpen(timeoutMs), shotDir }
export function createAhStepRunner(ctx) {
  const { guest, log, waitFor, withDeadline, wavFor, manifestEntry, cursors, shotDir } = ctx;
  const page = guest.page;
  const monitor = guest.monitor;

  const staffOf = () => {
    if (!ctx.staff) throw new Error("staff step without a staff context");
    return ctx.staff;
  };

  const waitListening = (timeoutS) => {
    let since = null;
    return waitFor(() => {
      if (agentStateOf(monitor.current() ?? {}) === "listening") {
        since ??= Date.now();
        return Date.now() - since >= 800;
      }
      since = null;
      return false;
    }, timeoutS, "agent listening");
  };

  const speak = async (step) => {
    const w = wavFor(step.wav);
    const entry = manifestEntry(step.wav) ?? {};
    if (ctx.live) await waitListening(60);
    const t0 = await page.evaluate(() => performance.now());
    log.event("speak_start", { wav: w.file, duration_s: w.durationS, sha256_12: w.sha256.slice(0, 12) });
    await withDeadline(page.evaluate(async (b64) => window.__accMic.play(b64), w.base64), "speak");
    if (typeof entry.pause_ms === "number" && typeof entry.pause_at_s === "number") {
      const history = await monitor.history(0);
      const start = t0 + entry.pause_at_s * 1000;
      log.event("mid_clause_pause", {
        wav: w.file,
        pause_ms: entry.pause_ms,
        ai_spoke_during_pause: voiceActiveInWindow(history, start, start + entry.pause_ms),
      });
    }
    log.event("speak_end", { wav: w.file });
    if (ctx.live) {
      await waitFor(() => agentStateOf(monitor.current() ?? {}) !== "listening", 8, "agent response start").catch(() => {});
      await waitListening(60);
    }
  };

  const speakOver = async (step) => {
    const w = wavFor(step.wav);
    const onset = step.onset_delay_ms ?? 400;
    await waitFor(() => monitor.current()?.voiceActive === true, step.timeout_s ?? 60, "agent speaking before barge-in");
    await sleep(onset);
    const midUtterance = monitor.current()?.voiceActive === true;
    log.event("barge_in", { wav: w.file, mid_utterance: midUtterance, onset_delay_ms: onset });
    await withDeadline(page.evaluate(async (b64) => window.__accMic.play(b64), w.base64), "barge-in speak");
  };

  const verifyCode = async (step) => {
    await waitFor(async () => (await probe(page, tid(WREN.verify))).visible, 60, "verification panel");
    const code = await ctx.codeSource(); // read here, never logged
    if (step.wrong_first) {
      const before = (await page.textContent(tid(WREN.verifyResult))) ?? "";
      await page.fill(tid(WREN.verifyInput), wrongCode(code));
      await page.click(tid(WREN.verifySubmit));
      await waitFor(async () => {
        const now = ((await page.textContent(tid(WREN.verifyResult))) ?? "").trim();
        return now !== "" && now !== before.trim() && (await probe(page, tid(WREN.verify))).visible;
      }, 15, "verification refusal");
      log.event("verification_result", { result: "refused" });
    }
    await page.fill(tid(WREN.verifyInput), code);
    await page.click(tid(WREN.verifySubmit));
    await waitFor(async () => !(await probe(page, tid(WREN.verify))).visible, 15, "verification hidden").catch(() => {
      throw new Error("verification not accepted");
    });
    log.event("verification_result", { result: "verified" });
  };

  const confirm = async (step) => {
    await waitFor(async () => (await probe(page, tid(WREN.confirm))).visible, 60, "confirmation panel");
    await page.click(tid(step.answer === "yes" ? WREN.confirmYes : WREN.confirmNo));
    await waitFor(async () => !(await probe(page, tid(WREN.confirm))).visible, 15, "confirmation hidden");
    log.event("confirmation_answer", { answer: step.answer });
  };

  const expectState = async (step) => {
    const target = step.target;
    const want = {};
    for (const k of EXPECT_FIELDS) if (step[k] !== undefined) want[k] = step[k];
    const mon = target === "guest" ? monitor : staffOf().monitor;
    const timeoutS = step.timeout_s ?? 60;
    const label = `${target} ${JSON.stringify(want)}`;
    let found = -1;
    try {
      await waitFor(async () => {
        const history = await mon.history(0);
        for (let i = cursors[target]; i < history.length; i++) {
          if (Object.entries(want).every(([k, v]) => history[i][k] === v)) { found = i; return true; }
        }
        return false;
      }, timeoutS, label);
    } catch (err) {
      if (String(err.message).startsWith("aborted")) throw err;
      throw new Error(`expected ${label} not seen within ${timeoutS}s`);
    }
    cursors[target] = found;
    log.event("expect", { label, ok: true });
  };

  const staffJoinStep = async (step) => {
    const escalation = log.findEvent((e) => e.kind === "call_state" && e.role === "guest"
      && (e.state === "escalation_requested" || e.state === "initial_hold"));
    if (!escalation) throw new Error("staff join before any guest escalation");
    await staffJoin(staffOf(), {
      guestEscalationEpochMs: escalation.epoch_ms,
      maxClaimS: step.max_claim_s ?? 20,
      waitFor,
      log,
      cursors,
    });
  };

  const snapshot = async (step) => {
    const label = step.label;
    await withDeadline(page.screenshot({ path: join(shotDir, `${label}-guest.png`), mask: WREN_MASKS.map((s) => page.locator(s)) }), "snapshot guest");
    if (ctx.staff) await withDeadline(ctx.staff.page.screenshot({ path: join(shotDir, `${label}-staff.png`) }), "snapshot staff");
    log.event("snapshot_taken", { label });
  };

  const waitEnded = async (timeoutS) => {
    await waitFor(() => {
      const c = monitor.current();
      return Boolean(c && c.state === "ended" && c.ended);
    }, timeoutS, "guest call ended");
  };

  // Runs one step. Throws on a failed expectation; the caller fails the run closed.
  const run = async (step) => {
    switch (step.do) {
      case "speak": return speak(step);
      case "speak_over": return speakOver(step);
      case "verify_code": return verifyCode(step);
      case "confirm": return confirm(step);
      case "expect_state": return expectState(step);
      case "staff_open": {
        await ctx.staffOpen(step.timeout_s ?? 15);
        return undefined;
      }
      case "staff_join": return staffJoinStep(step);
      case "staff_hold":
      case "staff_resume":
      case "staff_return_to_ai":
      case "staff_hangup":
        return staffOp(staffOf(), STAFF_OP[step.do], { waitFor, log, cursors, guestMonitor: monitor });
      case "snapshot": return snapshot(step);
      case "wait_ended": return waitEnded(step.timeout_s ?? 30);
      case "hangup": {
        const c = monitor.current();
        if (!c || c.state !== "ended") {
          await page.click(tid(WREN.hangup));
          await waitFor(() => monitor.current()?.state === "ended", 15, "guest ended after hang up");
        }
        log.event("hangup", {});
        return undefined;
      }
      default:
        throw new Error(`unhandled action ${step.do}`);
    }
  };

  return { run };
}
