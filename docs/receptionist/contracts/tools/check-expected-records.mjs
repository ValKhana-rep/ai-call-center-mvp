#!/usr/bin/env node
// Consistency check for docs/receptionist/contracts/expected-records.json (T0-2 amendment, Council R3 A-4).
//
// It fails when the expected-records matrix disagrees with the other contracts:
// - the Frappe-recorded lifecycle events of each scenario differ from the audit names of the rows its
//   call-state vector walks through (plus `call.requested`, which no table row emits);
// - the final state or end reason of that vector differs from the scenario's end reason;
// - the event list differs from events.md §2;
// - a ticket is routed to a team other than Front Desk, or its ticket type or priority does not follow
//   the category table (C1); the safety flag is not Safety + Urgent;
// - a callback ticket has no ToDo or is not counted as pending, or the MIS split does not follow the events (A-6);
// - a CRM Lead or an Email Queue row is expected (O2, no e-mail), or a call log's receiver or Contact link
//   does not follow the staff join and the verification fixture;
// - a scenario names a claim rule that is not defined.
// - the never-connected records are not all zero, or its vectors do not end through never-connected rows.
//
// Usage: node docs/receptionist/contracts/tools/check-expected-records.mjs
// Node 20+ only, no dependencies. A reference check of the contract, not product code: S2-8 loads the same
// JSON for its per-scenario assertions.

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const root = join(here, "..");
const doc = JSON.parse(readFileSync(join(root, "expected-records.json"), "utf8"));
const cs = JSON.parse(readFileSync(join(root, "call-state.vectors.json"), "utf8"));
const eventsMd = readFileSync(join(root, "events.md"), "utf8");

const failures = [];
const fail = (where, msg) => failures.push(`${where}: ${msg}`);

if (doc.contract !== cs.contract) fail("contract", `${doc.contract} differs from call-state ${cs.contract}`);

// events.md §2 "Recorded in Frappe" table.
const start = eventsMd.indexOf("**Recorded in Frappe**");
const end = eventsMd.indexOf("**Worker log only**");
const mdEvents = [...eventsMd.slice(start, end).matchAll(/^\| `([a-z_.]+)` \|/gm)].map((m) => m[1]);
const recorded = new Set(doc.frappe_recorded_events);
if (start < 0 || end < 0) fail("events.md", "section markers not found");
if (mdEvents.length !== recorded.size || mdEvents.some((e) => !recorded.has(e))) {
  fail("events.md", `Frappe-recorded events ${JSON.stringify(mdEvents)} differ from the matrix list`);
}

const rows = new Map(cs.transitions.map((r) => [r.id, r]));
const vectors = new Map(cs.vectors.map((v) => [v.id, v]));
const categories = new Map(doc.categories.map((c) => [c.tool_category, c]));
const R = doc.routing;

for (const sc of doc.scenarios) {
  const where = sc.id;
  for (const t of doc.record_types) if (!(t in sc.records)) fail(where, `record type ${t} missing`);
  for (const c of sc.claims) if (!(c in doc.claim_rules)) fail(where, `claim rule ${c} is not defined`);

  // Lifecycle events from the vector's rows.
  const v = vectors.get(sc.call_vector);
  if (!v) { fail(where, `call vector ${sc.call_vector} not in call-state.vectors.json`); continue; }
  const counts = {};
  for (const e of doc.events_not_from_table) counts[e] = 1;
  let lastRow = null;
  for (const st of v.steps) {
    const row = rows.get(st.expect?.rule);
    if (!row) { fail(where, `vector step ${st.event} @${st.at} names no table row`); continue; }
    lastRow = row;
    for (const a of row.audit) if (recorded.has(a)) counts[a] = (counts[a] || 0) + 1;
  }
  const want = sc.lifecycle_events;
  for (const k of new Set([...Object.keys(counts), ...Object.keys(want)])) {
    if ((counts[k] || 0) !== (want[k] || 0)) fail(where, `lifecycle ${k}: vector gives ${counts[k] || 0}, matrix says ${want[k] || 0}`);
  }
  // check-call-state.mjs proves each step reaches the expected state and end reason; here the vector
  // must end the call with the scenario's end reason.
  const lastExpect = v.steps[v.steps.length - 1].expect || {};
  if (!lastRow || lastRow.to !== "ended" || lastExpect.state !== "ended") fail(where, `vector ${v.id} does not end the call`);
  if (lastExpect.end_reason !== sc.end_reason) fail(where, `end reason ${lastExpect.end_reason}, matrix says ${sc.end_reason}`);

  // Routing and category (C1).
  const t = sc.records["HD Ticket"];
  const escalated = (want["escalation.requested"] || 0) > 0;
  if (t.count > 0) {
    if (t.team !== R.team) fail(where, `team ${t.team}, every AI ticket goes to ${R.team}`);
    if (R.never_targets.includes(t.team)) fail(where, `team ${t.team} is never a routing target`);
    const cat = sc.fixture.critical_terms ? categories.get("critical_terms") : categories.get(sc.fixture.category);
    if (!cat) fail(where, `category ${sc.fixture.category} not in the category table`);
    else {
      if (t.ticket_type !== cat.ticket_type) fail(where, `ticket type ${t.ticket_type}, category table says ${cat.ticket_type}`);
      const p = sc.fixture.request_type ? cat.escalate_priority : cat.create_priority;
      if (t.priority !== p) fail(where, `priority ${t.priority}, category table says ${p}`);
    }
    if (sc.fixture.critical_terms && !(t.ticket_type === R.safety_flag.ticket_type && t.priority === R.safety_flag.priority)) {
      fail(where, "safety flag must be Safety + Urgent");
    }
    if (t.contact_link !== sc.fixture.verified) fail(where, "ticket Contact link must follow the verification fixture");
    if (escalated !== Boolean(sc.fixture.request_type)) fail(where, "escalation events and request type disagree");
  } else if (escalated) fail(where, "an escalation needs a ticket");

  // Callback ownership (C4) and the MIS split (A-6).
  const joined = want["staff.joined"] || 0;
  const callback = t.ai_handoff_type === R.callback_flag.ai_handoff_type;
  if (callback) {
    if (t.ai_handoff_status !== R.callback_flag.ai_handoff_status || t.status !== R.callback_flag.status) fail(where, "callback flag incomplete");
    if (sc.records["ToDo (HD Ticket)"].count !== 1) fail(where, "a callback ticket has exactly one ToDo");
    if (!v.steps.some((st) => st.expect?.rule === "T31" || st.expect?.rule === "T11")) fail(where, "callback without an unanswered or no-recipient recovery");
  } else if (sc.records["ToDo (HD Ticket)"].count !== 0) fail(where, "only a callback ticket is assigned");
  const mis = sc.mis;
  if (mis.escalated_joined !== joined) fail(where, `escalated_joined ${mis.escalated_joined}, events give ${joined}`);
  if (mis.escalated_unanswered !== (want["escalation.requested"] || 0) - joined) fail(where, "escalated_unanswered must be escalations without a join");
  if (mis.callbacks_pending !== (callback ? 1 : 0)) fail(where, "callbacks_pending must count the callback flag");

  // Notifications, CRM, e-mail and call logs.
  const alert = sc.records["Notification Log (Alert)"];
  if (escalated !== (alert.count === "recipients")) fail(where, "Alert rows exist exactly for a live escalation (one per eligible recipient)");
  if (escalated && (alert.subject === "unanswered") !== ((want["escalation.unanswered"] || 0) > 0)) fail(where, "Alert subject must follow escalation.unanswered");
  if (sc.records["CRM Lead"].count !== 0) fail(where, "no CRM Lead is ever created (O2)");
  if (sc.records["Email Queue"].count !== 0) fail(where, "no Email Queue row");
  for (const log of ["TP Call Log", "CRM Call Log"]) {
    const l = sc.records[log];
    if (l.count !== 1) fail(where, `${log}: exactly one row per call`);
    if (l.receiver !== (joined > 0 ? "staff" : "runtime")) fail(where, `${log}: receiver must be the staff user who joined, else the runtime`);
    if (l.contact_link !== sc.fixture.verified) fail(where, `${log}: Contact link must follow the verification fixture`);
  }
  if (sc.records["TP Call Log"].ticket_links !== t.count) fail(where, "TP Call Log links the call's ticket");
  if (sc.fixture.request_kind === "room_stay" && sc.records.Appointment.new !== 0) fail(where, "a room stay creates no Appointment (C2)");
}

// Never-connected calls (call-state rows T02-T05): no call log, no transcript, no ticket or notification.
const nc = doc.never_connected;
if (!nc) fail("never_connected", "section missing");
else {
  for (const t of doc.record_types) if (!(t in nc.records)) fail("never_connected", `record type ${t} missing`);
  for (const t of doc.record_types) {
    if (t === "AI Session") continue;
    const r = nc.records[t] || {};
    if (Object.values(r).some((n) => typeof n === "number" && n !== 0)) fail("never_connected", `${t} must be 0`);
  }
  const reasons = new Set();
  for (const id of nc.call_vectors) {
    const v = vectors.get(id);
    if (!v) { fail("never_connected", `call vector ${id} not in call-state.vectors.json`); continue; }
    const last = v.steps.filter((st) => rows.get(st.expect?.rule)?.to === "ended").pop();
    const row = last && rows.get(last.expect.rule);
    if (!row || !row.never_connected) fail("never_connected", `vector ${id} does not end through a never-connected row`);
    else reasons.add(row.end_reason);
    if (v.steps.some((st) => st.expect?.rule === "T01")) fail("never_connected", `vector ${id} connects`);
  }
  for (const r of nc.end_reasons) if (!reasons.has(r)) fail("never_connected", `end reason ${r} has no vector`);
  for (const row of cs.transitions.filter((r) => r.never_connected)) {
    if (!nc.end_reasons.includes(row.end_reason)) fail("never_connected", `row ${row.id} end reason ${row.end_reason} not listed`);
    const audit = row.audit.filter((e) => recorded.has(e));
    for (const e of audit) if (!(e in nc.lifecycle_events.session_started)) fail("never_connected", `row ${row.id} records ${e}, not in the matrix`);
  }
}

const ids = doc.scenarios.map((s) => s.id).join(",");
if (ids !== "AH-01,AH-02,AH-03,AH-04,AH-05,AH-06,AH-07,AH-08") fail("scenarios", `expected AH-01..AH-08 in order, got ${ids}`);

if (failures.length) {
  console.error(failures.join("\n"));
  console.error(`\n${failures.length} failure(s)`);
  process.exit(1);
}
console.log(`ok: ${doc.scenarios.length} scenarios, ${doc.record_types.length} record types, lifecycle events match the call-state vectors`);
