#!/usr/bin/env node
// Reference model and checker for docs/receptionist/contracts/call-state.vectors.json (T0-2).
//
// It replays every fake-clock vector against the transition table in the same file and fails
// when a step reaches a different row, state, floor, metadata epoch, side effect or audit event
// than the vector expects, when a timer fires that the vector did not list, or when a listed
// timer is not armed for that instant. It also fails when a table row is covered by no vector,
// or when a hang-up of either role is missing for some state. Static rules: staff publishing is granted
// only into a staff floor and never into staff_hold; a never-connected end writes no call log and no
// transcript; every other end confirms its final writes (worker.await_finalization) before end_session;
// the room is deleted (and the job shut down) only after finalization.done or the finalize_window
// backstop, never at the flush, which only removes the participants. A vector step may mark a
// timer input `queued: true` (it fired before the previous input was consumed and carries a stale stamp).
//
// Usage: node docs/receptionist/contracts/tools/check-call-state.mjs [path/to/vectors.json]
// Node 20+ only, no dependencies. This is a reference model for the contract, not product code:
// the worker (S1-4) implements the same table in Python and runs the same vectors.

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const path = process.argv[2] || join(here, "..", "call-state.vectors.json");
const doc = JSON.parse(readFileSync(path, "utf8"));
const S0 = doc.settings.production;
const RECOVERY = new Set(["ai_recovery", "returned_to_ai"]);
const PRE_ADMISSION = new Set(["escalation_requested", "initial_hold", "staff_admitting"]);

const failures = [];
const covered = new Set();
const fail = (where, msg) => failures.push(`${where}: ${msg}`);

function matchesFrom(row, state) {
  if (row.from === "*") return state !== "ended";
  return row.from.includes(state);
}

function matchesEvent(row, event) {
  if (row.event === "*") return true;
  if (row.event === event) return true;
  return row.event === "cap" && event.startsWith("cap.");
}

function remainingWindow(ctx, s, now) {
  return ctx.connected_at + s.max_call_ms - s.recovery_reserve_ms - now;
}

const GUARDS = {
  cap_expired: (c, e) => e.claims === "expired",
  cap_claims_stale: (c, e) => e.claims === "stale",
  finalized: (c) => c.finalized,
  not_finalized: (c) => !c.finalized,
  flushed: (c) => c.flushed && !c.room_deleted,
  not_flushed: (c) => !c.flushed,
  verify_stale: (c, e) => c.verify === "none" || e.check !== c.verify_seq,
  cap_epoch_stale: (c, e) => e.epoch !== c.epoch,
  sid_stale: (c, e, name) => {
    const party = name.startsWith("guest") ? c.guest : c.staff;
    return e.sid !== undefined && party.sid !== null && e.sid !== party.sid;
  },
  duplicate_identity: (c, e) => e.reason === "duplicate_identity",
  client_initiated: (c, e) => e.reason === "client_initiated",
  transient: (c, e) => ["connection_timeout", "signal_close", "unknown"].includes(e.reason),
  live_with_recipients: (c, e, n, s) => e.live === true && e.recipients > 0 && c.escalations < s.max_escalations,
  live_no_recipients: (c, e, n, s) => e.live === true && e.recipients === 0 && c.escalations < s.max_escalations,
  at_cap: (c, e, n, s) => e.live === true && c.escalations >= s.max_escalations,
  not_live: (c, e) => e.live === false,
  verify_ai: (c) => c.verify === "ai",
  verify_staff_post: (c) => c.verify === "staff" && c.recovery_origin === "post",
  verify_staff_pre: (c) => c.verify === "staff" && c.recovery_origin === "pre",
  verify_staff_hold: (c) => c.verify === "staff_hold",
  verify_done: (c) => c.verify === "none",
  verify_pending: (c) => c.verify !== "none",
  floor_staff: (c) => c.floor === "staff",
  floor_not_staff: (c) => c.floor !== "staff",
  hold_window_ok: (c, e, n, s, now) => remainingWindow(c, s, now) > 0,
  hold_window_exhausted: (c, e, n, s, now) => remainingWindow(c, s, now) <= 0,
  retry_left: (c, e, n, s) => c.recovery_attempt < s.recovery_start_attempts,
  no_retry_left: (c, e, n, s) => c.recovery_attempt >= s.recovery_start_attempts,
  rejoin_allowed: (c, e) => !c.staff.present && c.timers.staff_grace !== undefined && e.identity === c.staff.identity && c.rejoins < 2,
};

function timerDeadline(name, ctx, s, now) {
  switch (name) {
    case "connect_timeout": return now + s.connect_timeout_ms;
    case "max_call": return now + s.max_call_ms;
    case "transition_line": return now + s.transition_line_max_ms;
    case "invite_renotify": return now + s.invite_renotify_ms;
    case "initial_hold_max": return now + s.initial_hold_max_ms;
    case "staff_hold_hard": return now + Math.min(s.staff_hold_hard_max_ms, remainingWindow(ctx, s, now));
    case "staff_hold_soft": {
      const hard = now + Math.min(s.staff_hold_hard_max_ms, remainingWindow(ctx, s, now));
      const soft = now + s.staff_hold_soft_ms;
      return soft < hard ? soft : null; // not armed when the hard limit comes first
    }
    case "staff_grace": return now + s.staff_grace_ms;
    case "guest_grace": return now + s.guest_grace_ms;
    case "floor_verify": return now + s.floor_verify_ms;
    case "recovery_start": return now + s.recovery_start_ms;
    case "end_flush": return now + s.end_flush_ms;
    case "finalize_window": return now + s.finalize_window_ms;
    default: throw new Error(`unknown timer ${name}`);
  }
}

function metadata(ctx) {
  const grace = [];
  if (ctx.timers.guest_grace !== undefined) grace.push("guest");
  if (ctx.timers.staff_grace !== undefined) grace.push("staff");
  return JSON.stringify({
    state: ctx.state,
    floor: ctx.floor,
    hold: ctx.hold,
    agent_phase: ctx.agent_phase,
    notice: ctx.notice,
    escalations: ctx.escalations,
    invite_attempt: PRE_ADMISSION.has(ctx.state) ? ctx.invite_attempt : null,
    recovery_reason: RECOVERY.has(ctx.state) ? ctx.recovery_reason : null,
    end: ctx.state === "ended" ? { reason: ctx.end_reason, by: ctx.end_by } : null,
    grace,
    staff_present: ctx.staff.present,
  });
}

function applyCtx(op, ctx, e) {
  if (op === "escalations+1") ctx.escalations += 1;
  else if (op.startsWith("invite_attempt=")) ctx.invite_attempt = Number(op.split("=")[1]);
  else if (op === "answered=false") ctx.answered = false;
  else if (op === "answered=true") ctx.answered = true;
  else if (op === "recovery_attempt=0") ctx.recovery_attempt = 0;
  else if (op === "recovery_attempt+1") ctx.recovery_attempt += 1;
  else if (op.startsWith("verify=")) {
    ctx.verify = op.split("=")[1];
    if (ctx.verify !== "none") ctx.verify_seq += 1; // each silence check gets a new stamp
  }
  else if (op === "connected_at=now") ctx.connected_at = ctx.now;
  else if (op === "rejoins+1") ctx.rejoins += 1;
  else if (op === "room_deleted") ctx.room_deleted = true;
  else if (op === "flushed") ctx.flushed = true;
  else if (op === "finalized") ctx.finalized = true;
  else if (op === "guest_present") { ctx.guest.present = true; if (e.sid) ctx.guest.sid = e.sid; }
  else if (op === "guest_absent") ctx.guest.present = false;
  else if (op === "staff_present") {
    ctx.staff.present = true;
    if (e.sid) ctx.staff.sid = e.sid;
    if (e.identity) ctx.staff.identity = e.identity;
  } else if (op === "staff_absent") ctx.staff.present = false;
  else throw new Error(`unknown ctx op ${op}`);
}

function step(ctx, s, ev, where) {
  const name = ev.event;
  const row = doc.transitions.find(
    (r) => matchesFrom(r, ctx.state) && matchesEvent(r, name) &&
      (r.guard === null || GUARDS[r.guard](ctx, ev, name, s, ctx.now)),
  );
  if (!row) { fail(where, `no row for ${name} in ${ctx.state}`); return null; }
  covered.add(row.id);
  const before = metadata(ctx);
  if (row.to !== "=") ctx.state = row.to;
  if (row.floor !== "=") ctx.floor = row.floor;
  if (row.hold !== "=") ctx.hold = row.hold;
  if (row.agent_phase !== "=") ctx.agent_phase = row.agent_phase;
  if (row.notice !== "=") ctx.notice = row.notice;
  if (row.recovery_reason) { ctx.recovery_reason = row.recovery_reason; ctx.recovery_origin = row.recovery_origin; }
  if (row.end_reason) { ctx.end_reason = row.end_reason; ctx.end_by = row.end_by; }
  for (const op of row.ctx || []) applyCtx(op, ctx, ev);
  for (const t of row.timers?.cancel || []) {
    if (t === "*") { Object.assign(ctx.cancelled, ctx.timers); ctx.timers = {}; }
    else { if (ctx.timers[t] !== undefined) ctx.cancelled[t] = ctx.timers[t]; delete ctx.timers[t]; }
  }
  for (const t of row.timers?.start || []) {
    const at = timerDeadline(t, ctx, s, ctx.now);
    if (at !== null) ctx.timers[t] = at;
  }
  if (metadata(ctx) !== before) ctx.epoch += 1;
  return row;
}

function subsequence(expected, actual) {
  let i = 0;
  for (const a of actual) if (i < expected.length && a === expected[i]) i += 1;
  return i === expected.length;
}

function runVector(v) {
  const s = { ...S0, ...(v.settings || {}) };
  const ctx = {
    now: 0, state: "connecting", floor: "none", hold: null, agent_phase: "starting", notice: null,
    epoch: 1, escalations: 0, invite_attempt: 0, answered: false, recovery_reason: null,
    recovery_origin: null, recovery_attempt: 0, verify: "none", verify_seq: 0, end_reason: null, end_by: null,
    connected_at: 0, rejoins: 0, finalized: false, flushed: false, room_deleted: false, cancelled: {},
    guest: { present: false, sid: null }, staff: { present: false, sid: null, identity: null },
    timers: { connect_timeout: s.connect_timeout_ms },
  };
  for (const [k, val] of Object.entries(v.initial || {})) {
    if (k === "timers") Object.assign(ctx.timers, val);
    else if (k === "guest" || k === "staff") Object.assign(ctx[k], val);
    else ctx[k] = val;
  }
  v.steps.forEach((st, i) => {
    const where = `${v.id} step ${i + 1} (${st.event} @${st.at})`;
    if (st.at < ctx.now) fail(where, "time goes backwards");
    const due = Object.entries(ctx.timers).filter(([, at]) => at < st.at).map(([n]) => n);
    if (due.length) fail(where, `unlisted timer(s) would fire first: ${due.join(", ")}`);
    if (st.event.startsWith("timer.") && st.queued) {
      // A timer input that fired and was queued before the previous input was consumed: its timer was
      // cancelled by that input, at or after its deadline. It must carry a stale stamp.
      const t = st.event.slice("timer.".length);
      if (ctx.cancelled[t] === undefined || ctx.cancelled[t] > st.at) fail(where, `queued timer ${t} was not cancelled at or after its deadline`);
      if (st.check !== "stale") fail(where, "a queued timer input behind its cancellation must be stale");
      delete ctx.cancelled[t];
    } else if (st.event.startsWith("timer.")) {
      const t = st.event.slice("timer.".length);
      if (ctx.timers[t] !== st.at) fail(where, `timer ${t} armed for ${ctx.timers[t]}, vector says ${st.at}`);
      delete ctx.timers[t];
    }
    ctx.now = st.at;
    const input = { ...st };
    if (input.event.startsWith("cap.")) {
      if (input.epoch === "current") input.epoch = ctx.epoch;
      else if (input.epoch === "stale") input.epoch = ctx.epoch - 1;
      if (input.claims === undefined) input.claims = "current";
    }
    if (input.event === "floor.verified" || input.event === "timer.floor_verify") {
      // A silence-check result carries the stamp of the check it answers: "current" or "stale".
      input.check = input.check === "stale" ? ctx.verify_seq - 1 : ctx.verify_seq;
    }
    const row = step(ctx, s, input, where);
    if (!row) return;
    const x = st.expect || {};
    if (x.rule && x.rule !== row.id) fail(where, `rule ${row.id}, expected ${x.rule}`);
    if (x.state && x.state !== ctx.state) fail(where, `state ${ctx.state}, expected ${x.state}`);
    if (x.floor && x.floor !== ctx.floor) fail(where, `floor ${ctx.floor}, expected ${x.floor}`);
    if (x.epoch !== undefined && x.epoch !== ctx.epoch) fail(where, `epoch ${ctx.epoch}, expected ${x.epoch}`);
    if (x.notice !== undefined && x.notice !== ctx.notice) fail(where, `notice ${ctx.notice}, expected ${x.notice}`);
    if (x.hold !== undefined && x.hold !== ctx.hold) fail(where, `hold ${ctx.hold}, expected ${x.hold}`);
    if (x.escalations !== undefined && x.escalations !== ctx.escalations) fail(where, `escalations ${ctx.escalations}, expected ${x.escalations}`);
    if (x.end_reason !== undefined && x.end_reason !== ctx.end_reason) fail(where, `end_reason ${ctx.end_reason}, expected ${x.end_reason}`);
    if (x.effects && !subsequence(x.effects, row.effects)) fail(where, `effects ${JSON.stringify(row.effects)} do not contain ${JSON.stringify(x.effects)} in order`);
    if (x.audit && !subsequence(x.audit, row.audit)) fail(where, `audit ${JSON.stringify(row.audit)} does not contain ${JSON.stringify(x.audit)}`);
    if (x.timers_armed) for (const [t, at] of Object.entries(x.timers_armed)) {
      if (ctx.timers[t] !== at) fail(where, `timer ${t} at ${ctx.timers[t]}, expected ${at}`);
    }
    if (x.timers_absent) for (const t of x.timers_absent) {
      if (ctx.timers[t] !== undefined) fail(where, `timer ${t} still armed at ${ctx.timers[t]}`);
    }
  });
}

doc.vectors.forEach(runVector);

// Static rules on the table.
const GRANT = "lk.grant_publish:staff:microphone";
const FINAL_WRITES = ["frappe.call_log_end", "frappe.store_transcript"];
for (const row of doc.transitions) {
  const where = `row ${row.id}`;
  if (row.effects.includes(GRANT)) {
    if (row.floor !== "staff") fail(where, "grants staff publishing without giving the floor to staff");
    if (row.to === "staff_hold" || (row.to === "=" && row.from.includes?.("staff_hold"))) fail(where, "grants staff publishing during staff_hold");
  }
  if (row.to !== "ended") continue;
  if (row.never_connected) {
    if (!Array.isArray(row.from) || row.from.join() !== "connecting") fail(where, "never_connected applies only from connecting");
    for (const e of [...FINAL_WRITES, "frappe.call_log_start", "frappe.end_session"]) if (row.effects.includes(e)) fail(where, `never-connected end must not run ${e}`);
    if (!row.effects.includes("frappe.end_session_if_started")) fail(where, "never-connected end must close an AI Session that was started");
  } else {
    const at = (e) => row.effects.indexOf(e);
    for (const e of FINAL_WRITES) if (at(e) < 0 || at(e) > at("worker.await_finalization")) fail(where, `${e} must run before worker.await_finalization`);
    if (at("worker.await_finalization") < 0 || at("frappe.end_session") !== row.effects.length - 1 || at("worker.await_finalization") !== row.effects.length - 2) {
      fail(where, "end_session must be the last effect, right after worker.await_finalization");
    }
  }
}
for (const row of doc.transitions) {
  // The room is deleted (which makes the SDK end the job) only when the finalization reported done or
  // its window ran out, and never before the participants were removed; job.shutdown follows it.
  const del = row.effects.indexOf("lk.delete_room");
  if (del >= 0) {
    // A lost room is deleted at once: nobody may stay in it without the worker.
    const lost = row.event === "room.lost";
    const ok = lost || (row.guard === "finalized" && row.event === "timer.end_flush") ||
      (row.guard === "flushed" && row.event === "finalization.done") || row.event === "timer.finalize_window";
    if (!ok) fail(`row ${row.id}`, "lk.delete_room only after finalization.done or the finalize_window backstop, and after the flush");
    if (!lost && row.effects[del + 1] !== "job.shutdown") fail(`row ${row.id}`, "job.shutdown must follow lk.delete_room");
  } else if (row.effects.includes("job.shutdown")) fail(`row ${row.id}`, "job.shutdown without lk.delete_room");
  if (row.to === "ended" && !(row.timers.start || []).includes("finalize_window")) fail(`row ${row.id}`, "an end must arm the finalize_window backstop");
}
for (const row of doc.transitions) {
  if (row.from === "*" || !row.from.includes("connecting") || row.to !== "ended") continue;
  if (!row.never_connected) fail(`row ${row.id}`, "an end from connecting is a never-connected end");
}

for (const row of doc.transitions) if (!covered.has(row.id)) fail("coverage", `row ${row.id} is not exercised by any vector`);
const states = doc.states.filter((st) => st !== "ended");
for (const st of states) {
  const tag = (role) => doc.vectors.some((v) => (v.covers_hangup || []).some((h) => h.state === st && h.role === role));
  if (!tag("guest")) fail("coverage", `no guest hang-up vector for state ${st}`);
  if (!tag("staff")) fail("coverage", `no staff hang-up vector for state ${st}`);
}
for (const race of doc.required_races) {
  if (!doc.vectors.some((v) => (v.races || []).includes(race))) fail("coverage", `race ${race} has no vector`);
}

if (failures.length) {
  console.error(failures.join("\n"));
  console.error(`\n${failures.length} failure(s)`);
  process.exit(1);
}
console.log(`ok: ${doc.vectors.length} vectors, ${doc.transitions.length} rows covered, hang-ups covered for ${states.length} states, ${doc.required_races.length} races`);
