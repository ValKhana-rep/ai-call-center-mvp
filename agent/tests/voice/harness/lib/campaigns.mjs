// Campaign constants. Pure data, no I/O. lib/counter.mjs and lib/scenario.mjs read these.
//
// `acc-voice-phase1` is the archived Phase 1 campaign (cap 8, call1 recorded first). It stays valid for its
// archived ledger and is never changed by the acc-ah-protocol rules below.
//
// `acc-ah-protocol` is the Azure Haven 32-call protocol (TESTING-PLAN-v2 section 4; PACKET section 3.3).
// Its planning rate is the worst case measured in air-t0-1 W0-SPIKE: US$0.023 per Gemini-active minute.
// The spike shows the US$6.00 hard cap is reached at 260.9 minutes at that rate, so reservations are
// costed at the worst case and the ledger is never allowed to pass the stop line.

export const LEGACY_CAMPAIGN_ID = "acc-voice-phase1";
export const LEGACY_MAX_CALL_SECONDS = 180;

export const AH_CAMPAIGN = Object.freeze({
  id: "acc-ah-protocol",
  hardCalls: 32,            // total dispatches, AH-01 canary included, failed stops included
  roundSubCap: 8,           // calls per round for rounds 1-3; round 4 may use the remainder of the hard cap
  rounds: 4,
  geminiMinutesCap: 260,    // Gemini-active minutes, cumulative
  stopAndReportUsd: 5,      // reservations that would reach this line are refused: stop and report
  hardStopUsd: 6,           // absolute ceiling; never reached through a reservation
  usdPerActiveMinute: 0.023,
  minCallSeconds: 360,      // 6 minutes, the smallest scenario cap in PACKET 3.2
  maxCallSeconds: 600,      // 10 minutes, the largest scenario cap and the worker maximum
});

export const AH_COST_EPSILON = 1e-9;

// Rounds money and minutes to a stable precision so the ledger does not accumulate float noise.
export const roundUsd = (v) => Math.round(v * 1e6) / 1e6;
export const roundMinutes = (v) => Math.round(v * 1e6) / 1e6;
