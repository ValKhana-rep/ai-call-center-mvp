// Campaign constants. Pure data, no I/O. lib/counter.mjs and lib/scenario.mjs read these.
//
// `acc-voice-phase1` is the archived Phase 1 campaign (cap 8, call1 recorded first). It stays valid for its
// archived ledger and is never changed by the acc-ah-protocol rules below.
//
// `acc-ah-protocol` is the Azure Haven 32-call protocol (TESTING-PLAN-v2 section 4; PACKET section 3.3)
// plus a re-run reserve of 2 (owner ruling 2026-12-18). Dispatches are capped at 34 in total; FAILED-STOP
// calls count. Its planning rate is the worst case measured in air-t0-1 W0-SPIKE: US$0.023 per
// Gemini-active minute. Owner budget 2026-12-18: stop-and-report at US$6.50, hard stop at US$7.50,
// 300 Gemini-active minutes. Reservations are costed at the worst case and the ledger is never allowed
// to pass the stop line.

export const LEGACY_CAMPAIGN_ID = "acc-voice-phase1";
export const LEGACY_MAX_CALL_SECONDS = 180;

export const AH_CAMPAIGN = Object.freeze({
  id: "acc-ah-protocol",
  hardCalls: 34,            // absolute maximum dispatches: 32 protocol calls + 2 re-runs; failed stops included
  protocolCalls: 32,        // protocol calls (AH-01 canary included); a non-re-run reservation is refused beyond this
  rerunReserve: 2,          // re-runs allowed, each only for an infra/harness failure with no scenario work
  roundSubCap: 8,           // protocol calls per round, enforced on every round 1-4 (lib/counter.mjs); the hard cap applies on top
  rounds: 4,
  geminiMinutesCap: 300,    // Gemini-active minutes, cumulative
  stopAndReportUsd: 6.5,    // reservations that would reach this line are refused: stop and report
  hardStopUsd: 7.5,         // absolute ceiling; never reached through a reservation
  usdPerActiveMinute: 0.023,
  // The counted canary (round 1). Its recorded usage is the only source of the measured per-call bound; every later call
  // is refused until that bound is in the ledger.
  canaryCallId: "AH-01",
  minCallSeconds: 360,      // 6 minutes, the smallest scenario cap in PACKET 3.2
  maxCallSeconds: 600,      // 10 minutes, the largest scenario cap and the worker maximum
  // Shutdown margin (finding 1, 2026-12-18). A reservation covers the scenario cap PLUS this margin. The harness
  // hard-closes the room and browser at the end of the scenario cap, so the margin is left for shutdown only.
  // The reserved interval is therefore at most maxCallSeconds + shutdownMarginSeconds (630 s).
  shutdownMarginSeconds: 30,
});

// Live-model rates, paid tier, USD per 1M tokens, from docs/receptionist/PRICING-2026-12-18.md (the "Paid Tier, per 1M tokens"
// table, lines 11-12): input "$0.75 (text)" and "$3.00 or $0.005/min (audio)"; output "$4.50 (text)" and
// "$12.00 or $0.018/min (audio)". Used only by the MEASURED per-call bound (lib/usage.mjs). The worker's usage line splits
// tokens by modality (llm_in_audio / llm_in_text, llm_out_audio / llm_out_text); a split the line does not give is costed at
// the AUDIO rate (the higher one). Reasoning tokens are costed at the audio output rate on top (conservative: the line does
// not say whether llm_out already includes them).
export const LIVE_TOKEN_RATES = Object.freeze({
  inputAudioPerMillion: 3.0,
  inputTextPerMillion: 0.75,
  outputAudioPerMillion: 12.0,
  outputTextPerMillion: 4.5,
});

export const AH_COST_EPSILON = 1e-9;

// Rounds money and minutes to a stable precision so the ledger does not accumulate float noise.
export const roundUsd = (v) => Math.round(v * 1e6) / 1e6;
export const roundMinutes = (v) => Math.round(v * 1e6) / 1e6;

// ---- Spend cap (S2-7 Sol r12; spec S2-7-SOL-R12-SPEC.md section 1) ----------------------------------------------------------
// Every acc-ah-protocol reservation is R = C + shared, where C is the per-call Gemini ceiling enforced inside the worker and
// again by the harness, and `shared` is the Wren chat reserve plus the TTS reserve. Admission requires
//   est + R < stopAndReportUsd            (the stop-and-report line, on the reserved worst case), and
//   est + R + A <= hardStopUsd            (the hard cap, with the breach allowance A).
// A is two turns at the model's full input window (the only way a call passes C while the premises in the harness README hold).
// modelContextTokens is REQUIRED and unconfirmed: null refuses every reservation until the model's documented input token
// limit is cited here. Nothing in this file is a provider price; the rates are LIVE_TOKEN_RATES above.
export const AH_SPEND = Object.freeze({
  perCallCeilingUsd: 1.54,      // C: contract section 6 formula at the 630 s reserved interval (0.2415 + 40 x 10k x $3/M + 40 x 500 x $4.50/M = 1.5315, rounded up)
  contextTriggerTokens: 10000,  // Gemini sliding-window compression trigger (contract section 6)
  contextCapTokens: 16384,      // a per-turn prompt above this is a breach: the call ends at once
  maxOutputTokens: 2048,        // generation_config max_output_tokens (thinking included, premise P2)
  // gemini-3.8-live "Input token limit" 131,072 and "Output token limit" 65,536, from
  // https://aistudio.google.com/docs/models/gemini-3.8-live (read 2026-12-18 via WebFetch; the page gives no
  // separate context-window figure). Re-check the live page before any live call; null refuses every reservation.
  modelContextTokens: 131072,
  maxModelTurns: 40,
  maxCallSeconds: 630,          // the worker's own timer = scenario max (600) + shutdown margin (30)
  usageWatchdogSeconds: 10,     // a model turn with no usage event in this time ends the call
  budgetLineSeconds: 20,        // the harness must see the room's budget line within this time of agent_present
  wrenReservePerRunUsd: 0.02,   // contract section 6 default; kept unless the Wren sidecar exposes a per-request token cap (README)
  ttsReservePerRunUsd: 0,       // caller TTS is fish-audio/s3-pro:free; worker fallback TTS is refused before reservation
});

// The cost of one model turn with a prompt of `promptTokens` input tokens and a full output cap, at the audio rates.
export const turnUsd = (promptTokens) => roundUsd((promptTokens * LIVE_TOKEN_RATES.inputAudioPerMillion + AH_SPEND.maxOutputTokens * LIVE_TOKEN_RATES.outputAudioPerMillion) / 1e6);
// The worker and harness cut a call when cum + two worst-case turns at the compression cap reach C.
export const cutReserveUsd = () => roundUsd(2 * turnUsd(AH_SPEND.contextCapTokens));
export const sharedReserveUsd = () => roundUsd(AH_SPEND.wrenReservePerRunUsd + AH_SPEND.ttsReservePerRunUsd);
// The breach allowance A: two turns at the full model input window. Null while the window is unconfirmed.
export const breachAllowanceUsd = (contextTokens = AH_SPEND.modelContextTokens) => (
  Number.isInteger(contextTokens) && contextTokens > 0 ? roundUsd(2 * turnUsd(contextTokens)) : null
);
// The reservation R = C + shared (US$1.56 with the defaults).
export const reservedCallUsd = () => roundUsd(AH_SPEND.perCallCeilingUsd + sharedReserveUsd());
