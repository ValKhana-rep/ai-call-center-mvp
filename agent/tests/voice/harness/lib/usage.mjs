// Measured per-call usage for the acc-ah-protocol spend cap (S2-7 Sol r12, spec sections 2.3 to 3.1). The worker writes four
// kinds of telemetry line for each call, all carrying the dispatched room as `room=`:
//   - "call budget:"      once at attach: the guard settings the worker runs with (checked against AH_SPEND);
//   - "call usage turn:"  one per metrics event: the token fields of that event and the running worker total;
//   - "call spend stop:"  when the worker's guard ends the call, with its reason;
//   - "call usage:"       once at the end: the whole-call totals (the SDK's sums, with the modality split).
// Every record names its room. A record for another room, or one whose trailing JSON room disagrees with `room=`, is dropped and
// counted (foreignCount). Nothing from a foreign record is kept. The harness costs the token fields itself, by the same rules
// as the worker, and charges the largest of its own sums and the worker's sums (measuredCallUsd).
import { AH_CAMPAIGN, AH_SPEND, LIVE_TOKEN_RATES, roundUsd, cutReserveUsd } from "./campaigns.mjs";

const FINAL_RE = /receptionist\.usage - call usage:([^\r\n]*)/;
const TURN_RE = /receptionist\.[\w.]+ - call usage turn:([^\r\n]*)/;
const BUDGET_RE = /receptionist\.[\w.]+ - call budget:([^\r\n]*)/;
const SPEND_STOP_RE = /receptionist\.[\w.]+ - call spend stop:([^\r\n]*)/;
// The logger's trailing JSON context ({"room": "..."}), appended by log_context_fields. Must agree with room= when present.
const JSON_ROOM_RE = /"room"\s*:\s*"([^"\\]*)"/;
const TURN_FIELDS = ["n", "gen", "prompt", "in_audio", "in_text", "in_cached", "in_other", "out_audio", "out_text", "out_other", "out_reasoning", "event_usd", "cum_usd"];

function parseFields(body) {
  const fields = {};
  for (const tok of body.trim().split(/\s+/)) {
    const eq = tok.indexOf("=");
    if (eq > 0) fields[tok.slice(0, eq)] = tok.slice(eq + 1);
  }
  return fields;
}

const numField = (fields, key) => {
  if (fields[key] === undefined) return null;
  const v = Number(fields[key]);
  return Number.isFinite(v) && v >= 0 ? v : null;
};

// The room a record names, and the room in its trailing JSON context (null when absent).
function roomsOf(fields, line) {
  const room = typeof fields.room === "string" && fields.room.length > 0 ? fields.room : null;
  const json = JSON_ROOM_RE.exec(line);
  return { room, jsonRoom: json ? json[1] : null };
}

// Classifies one log line: { kind, fields, room, jsonRoom } or null. `kind` is final, turn, budget or spend-stop.
function classify(line) {
  const text = String(line);
  for (const [kind, re] of [["turn", TURN_RE], ["budget", BUDGET_RE], ["spend-stop", SPEND_STOP_RE], ["final", FINAL_RE]]) {
    const m = re.exec(text);
    if (!m) continue;
    const fields = parseFields(m[1]);
    return { kind, fields, line: text, ...roomsOf(fields, text) };
  }
  return null;
}

// The whole-call usage fields of one final line, or null when the line is not one or lacks the whole-call totals. The
// modality split fields are optional: null when the line does not carry them (costed as unsplit, at the audio rate).
// `room` is the room the line names (null when none); the watcher drops a record without a room.
export function parseCallUsageLine(line) {
  const c = classify(line);
  if (!c || c.kind !== "final") return null;
  const f = c.fields;
  const llmIn = numField(f, "llm_in");
  const llmOut = numField(f, "llm_out");
  const durationS = numField(f, "duration_s");
  if (llmIn === null || llmOut === null || durationS === null) return null;
  return {
    room: c.room,
    jsonRoom: c.jsonRoom,
    llmIn,
    llmOut,
    durationS,
    llmInAudio: numField(f, "llm_in_audio"),
    llmInText: numField(f, "llm_in_text"),
    llmOutAudio: numField(f, "llm_out_audio"),
    llmOutText: numField(f, "llm_out_text"),
    llmOutReasoning: numField(f, "llm_out_reasoning"),
    guardCumUsd: numField(f, "guard_cum_usd"),
    guardEvents: numField(f, "guard_events"),
    generations: numField(f, "generations"),
    unmeteredGenerations: numField(f, "unmetered_generations"),
    unarmedUsage: numField(f, "unarmed_usage"),
    maxPrompt: numField(f, "max_prompt"),
  };
}

// Input tokens in US$. With a modality split, audio tokens cost the audio rate and text tokens the text rate; any input the
// split does not account for, and every input token of an unsplit line, costs the audio rate (the higher one).
export function inputTokenUsd(u) {
  const { inputAudioPerMillion: audio, inputTextPerMillion: text } = LIVE_TOKEN_RATES;
  if (u.llmInAudio === null && u.llmInText === null) return (u.llmIn * audio) / 1e6;
  const audioTokens = u.llmInAudio ?? 0;
  const textTokens = u.llmInText ?? 0;
  const unaccounted = Math.max(0, u.llmIn - audioTokens - textTokens);
  return ((audioTokens + unaccounted) * audio + textTokens * text) / 1e6;
}

// Output tokens in US$, same rule as input. Reasoning tokens are added at the audio output rate.
export function outputTokenUsd(u) {
  const { outputAudioPerMillion: audio, outputTextPerMillion: text } = LIVE_TOKEN_RATES;
  let usd;
  if (u.llmOutAudio === null && u.llmOutText === null) {
    usd = (u.llmOut * audio) / 1e6;
  } else {
    const audioTokens = u.llmOutAudio ?? 0;
    const textTokens = u.llmOutText ?? 0;
    const unaccounted = Math.max(0, u.llmOut - audioTokens - textTokens);
    usd = ((audioTokens + unaccounted) * audio + textTokens * text) / 1e6;
  }
  return usd + ((u.llmOutReasoning ?? 0) * audio) / 1e6;
}

// The cost of ONE metrics event from its per-turn token fields (the same rules as the worker's spend.py): input audio, cached
// and unaccounted input at the audio rate; input text at the text rate; output audio and unaccounted output at the audio rate;
// output text at the text rate; reasoning tokens at the audio output rate on top.
export function turnTokenUsd(f) {
  const r = LIVE_TOKEN_RATES;
  const inUsd = (f.in_audio + f.in_cached + f.in_other) * r.inputAudioPerMillion + f.in_text * r.inputTextPerMillion;
  const outUsd = (f.out_audio + f.out_other + f.out_reasoning) * r.outputAudioPerMillion + f.out_text * r.outputTextPerMillion;
  return (inUsd + outUsd) / 1e6;
}

// The cost of the token fields of the whole-call usage line alone (the final line's own rules).
export function finalTokenUsd(usage) {
  return inputTokenUsd(usage) + outputTokenUsd(usage);
}

const TURN_EPS = 1e-9;
const budgetProblem = (b) => {
  if (b.guard !== "on") return "budget-mismatch";
  if (!(b.ceiling <= AH_SPEND.perCallCeilingUsd + TURN_EPS)) return "budget-mismatch";
  if (!(b.reserve >= cutReserveUsd() - TURN_EPS)) return "budget-mismatch";
  if (!(b.contextCap <= AH_SPEND.contextCapTokens)) return "budget-mismatch";
  if (!(b.maxOutput <= AH_SPEND.maxOutputTokens)) return "budget-mismatch";
  if (AH_SPEND.modelContextTokens === null || b.modelContext !== AH_SPEND.modelContextTokens) return "budget-mismatch";
  if (!(b.maxCallS <= AH_SPEND.maxCallSeconds)) return "budget-mismatch";
  return null;
};

// Parses the budget line's fields (null when a field is missing or malformed: a mismatch).
function budgetFrom(f) {
  const num = (key) => numField(f, key);
  const b = {
    guard: f.guard ?? null,
    ceiling: num("ceiling_usd"),
    reserve: num("reserve_usd"),
    contextCap: num("context_cap_tokens"),
    maxOutput: num("max_output_tokens"),
    modelContext: num("model_context_tokens"),
    maxCallS: num("max_call_s"),
  };
  return Object.values(b).every((v) => v !== null) ? b : { ...b, malformed: true };
}

// The streaming watcher for one call. It is bound to one room (bindRoom) before the call is dispatched, and sees every log line
// of the worker. onCeiling("spend-ceiling" | "context-breach") and onBudgetProblem(reason) fire at most once per reason.
export function createCallUsageWatcher({ onCeiling = () => {}, onBudgetProblem = () => {} } = {}) {
  let pending = "";
  let boundRoom = null;
  let foreignCount = 0;
  let unboundCount = 0;
  let malformedCount = 0;
  let budget = null;
  let budgetSeen = false;
  let budgetDuplicate = false;
  let finals = 0;
  let final = null;
  let ambiguous = false;
  const seenTurns = new Set();
  let turns = 0;
  let harnessCum = 0;
  let workerCum = 0;
  let maxPrompt = 0;
  let workerStop = null;
  let ceilingFired = false;

  const problem = (reason) => onBudgetProblem(reason);

  const checkCeiling = () => {
    if (ceilingFired) return;
    if (maxPrompt > AH_SPEND.contextCapTokens) {
      ceilingFired = true;
      onCeiling("context-breach");
      return;
    }
    const reach = Math.max(harnessCum, workerCum) + cutReserveUsd();
    if (reach >= AH_SPEND.perCallCeilingUsd - TURN_EPS) {
      ceilingFired = true;
      onCeiling("spend-ceiling");
    }
  };

  const accept = (c) => {
    if (c.kind === "turn") {
      const f = {};
      for (const key of TURN_FIELDS) {
        const v = numField(c.fields, key);
        if (v === null) { malformedCount += 1; return; }
        f[key] = v;
      }
      if (seenTurns.has(f.n)) return;
      seenTurns.add(f.n);
      turns += 1;
      harnessCum = roundUsd(harnessCum + turnTokenUsd(f));
      workerCum = Math.max(workerCum, f.cum_usd);
      maxPrompt = Math.max(maxPrompt, f.prompt);
      checkCeiling();
      return;
    }
    if (c.kind === "budget") {
      if (budgetSeen) { budgetDuplicate = true; problem("duplicate-dispatch"); return; }
      budgetSeen = true;
      const parsed = budgetFrom(c.fields);
      const why = parsed.malformed ? "budget-mismatch" : budgetProblem(parsed);
      if (why) { problem(why); return; }
      budget = parsed; // evidence only when the settings match AH_SPEND
      return;
    }
    if (c.kind === "spend-stop") {
      if (workerStop === null) workerStop = { reason: c.fields.reason ?? "unknown", cumUsd: numField(c.fields, "cum_usd") };
      return;
    }
    if (c.kind === "final") {
      finals += 1;
      if (finals > 1) { ambiguous = true; return; }
      final = parseCallUsageLine(c.line);
    }
  };

  const record = (line) => {
    const c = classify(line);
    if (!c) return;
    if (boundRoom === null) { unboundCount += 1; return; }
    if (c.room !== boundRoom || (c.jsonRoom !== null && c.jsonRoom !== boundRoom)) { foreignCount += 1; return; }
    accept(c);
  };

  return {
    // Binds the call to its room before the mint. Called once; a second binding is refused.
    bindRoom(room) {
      if (typeof room !== "string" || room.length === 0) throw new Error("room is required to bind the usage watcher");
      if (boundRoom !== null) throw new Error("usage watcher is already bound to a room");
      boundRoom = room;
    },
    matches: (line) => classify(line) !== null,
    record(line) { record(String(line)); return null; },
    feed(chunk) {
      pending += String(chunk);
      const lines = pending.split(/\r?\n/);
      pending = lines.pop();
      for (const line of lines) record(line);
      return null;
    },
    flush() {
      if (pending) { record(pending); pending = ""; }
      return null;
    },
    get stopped() { return null; },
    // The last accepted whole-call usage (legacy view for tests and the run summary).
    get usage() { return final; },
    get evidence() {
      return {
        room: boundRoom,
        budget,
        budgetDuplicate,
        final,
        turns,
        harnessCum,
        workerCum,
        maxPrompt,
        workerStop,
        foreignCount,
        unboundCount,
        malformedCount,
        ambiguous,
      };
    },
  };
}

// The measured cost of one call, in US$, from the room-bound evidence. Null when the whole-call line or the budget line is
// missing, when two whole-call lines arrived, when the final line lacks unmetered_generations or unarmed_usage (a stale worker image),
// or when any turn line of the room is malformed (missing evidence: the caller
// charges the reserved worst case). Otherwise the LARGEST of: the final line's token cost, the worker's guard total, the
// harness's own turn sum, the worker's maximum running total, and the audio-minute cost (AH_CAMPAIGN.usdPerActiveMinute, at the
// longer of the worker's duration and the harness's elapsed time). The larger, never the sum, is taken.
export function measuredCallUsd(evidence, harnessMinutes = 0) {
  if (!evidence || !evidence.final || !evidence.budget || evidence.ambiguous || evidence.malformedCount > 0) return null;
  const f = evidence.final;
  // A final line without numeric unmetered_generations and unarmed_usage comes from a worker image that predates the close()
  // accounting: its unmetered turns are neither charged nor flagged, so the line is missing evidence (the caller charges R).
  if (!Number.isFinite(f.unmeteredGenerations) || !Number.isFinite(f.unarmedUsage)) return null;
  const minutes = Math.max(f.durationS / 60, Number.isFinite(harnessMinutes) ? harnessMinutes : 0);
  const candidates = [
    finalTokenUsd(f),
    f.guardCumUsd ?? 0,
    evidence.harnessCum ?? 0,
    evidence.workerCum ?? 0,
    Number.isFinite(evidence.workerStop?.cumUsd) ? evidence.workerStop.cumUsd : 0,
    minutes * AH_CAMPAIGN.usdPerActiveMinute,
  ];
  return roundUsd(Math.max(...candidates));
}

// The token-based spend the room-bound evidence shows WITHOUT the minute floor and without needing the final line: the largest of the
// harness's own turn sum, the worker's maximum running total and the worker stop's total. Used as a lower bound on true spend when the
// whole-call line is missing or coverage is unproven (charged as max(R, this + shared); a value above C is a ceiling breach).
export function partialCallUsd(evidence) {
  if (!evidence) return 0;
  const stop = Number.isFinite(evidence.workerStop?.cumUsd) ? evidence.workerStop.cumUsd : 0;
  return roundUsd(Math.max(evidence.harnessCum ?? 0, evidence.workerCum ?? 0, stop));
}

// The evidence summary the ledger settlement takes (run-call.mjs passes exactly this). The canary needs TOKEN-based evidence
// from it: harnessCumUsd, finalTokenUsd or guardCumUsd, and llmIn, never the minute floor.
export function summarizeUsageEvidence(evidence) {
  if (!evidence) return null;
  const f = evidence.final ?? null;
  return {
    maxPrompt: evidence.maxPrompt,
    generations: f ? f.generations : null,
    events: evidence.turns,
    budgetSeen: Boolean(evidence.budget),
    foreignRecords: evidence.foreignCount,
    harnessCumUsd: evidence.harnessCum ?? 0,
    finalTokenUsd: f ? finalTokenUsd(f) : 0,
    guardCumUsd: f ? (f.guardCumUsd ?? 0) : 0,
    llmIn: f ? f.llmIn : 0,
    // The worker's close() count of generations that never reported usage (charged at the full window in guard_cum_usd).
    unmeteredGenerations: f ? (f.unmeteredGenerations ?? 0) : 0,
    unarmedUsage: f ? (f.unarmedUsage ?? 0) : 0,
  };
}
