// Measured per-call usage for the acc-ah-protocol spend gate (Sol r11 finding 2). The worker writes one telemetry line per call
// (agent/src/receptionist/usage.py, "call usage: k=v ..."), with the modality split of its token totals (llm_in_audio,
// llm_in_text, llm_out_audio, llm_out_text, llm_out_reasoning; the whole-call llm_in and llm_out are the sums the SDK reports,
// so prior context re-billed on each turn is included). The harness reads the line from the same worker log as the stop rules.
import { AH_CAMPAIGN, LIVE_TOKEN_RATES, roundUsd } from "./campaigns.mjs";

const USAGE_LINE = /receptionist\.usage - call usage:([^\r\n]*)/;

// The usage fields of one line, or null when the line is not a usage line or lacks the whole-call totals. The modality
// split fields are optional: null when the line does not carry them (costed as unsplit, at the audio rate).
export function parseCallUsageLine(line) {
  const m = USAGE_LINE.exec(String(line));
  if (!m) return null;
  const fields = {};
  for (const tok of m[1].trim().split(/\s+/)) {
    const eq = tok.indexOf("=");
    if (eq > 0) fields[tok.slice(0, eq)] = tok.slice(eq + 1);
  }
  const num = (key) => {
    if (fields[key] === undefined) return null;
    const v = Number(fields[key]);
    return Number.isFinite(v) && v >= 0 ? v : null;
  };
  const llmIn = num("llm_in");
  const llmOut = num("llm_out");
  const durationS = num("duration_s");
  if (llmIn === null || llmOut === null || durationS === null) return null;
  return {
    llmIn,
    llmOut,
    durationS,
    llmInAudio: num("llm_in_audio"),
    llmInText: num("llm_in_text"),
    llmOutAudio: num("llm_out_audio"),
    llmOutText: num("llm_out_text"),
    llmOutReasoning: num("llm_out_reasoning"),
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

// The measured cost of one call, in US$: the LARGER of the token cost and the audio-minute cost. The minute cost uses the
// longer of the worker's duration and the harness's own elapsed time, at the planning minute rate. The larger, not the sum,
// is taken, so audio already priced as tokens is never counted twice and an under-count is never chosen.
export function measuredCallUsd(usage, harnessMinutes = 0) {
  const tokenUsd = inputTokenUsd(usage) + outputTokenUsd(usage);
  const minutes = Math.max(usage.durationS / 60, Number.isFinite(harnessMinutes) ? harnessMinutes : 0);
  const minuteUsd = minutes * AH_CAMPAIGN.usdPerActiveMinute;
  return roundUsd(Math.max(tokenUsd, minuteUsd));
}

// A monitor-shaped watcher that keeps the LAST usage line of the call. It never stops a run (feed/flush return null).
// It follows the commit-record interface too (matches/record), so the docker reader accepts it only after a clean poll.
export function createCallUsageWatcher() {
  let pending = "";
  let usage = null;
  const accept = (line) => {
    const parsed = parseCallUsageLine(line);
    if (parsed) usage = parsed;
  };
  return {
    matches: (line) => parseCallUsageLine(line) !== null,
    record(line) { accept(String(line)); return null; },
    feed(chunk) {
      pending += String(chunk);
      const lines = pending.split(/\r?\n/);
      pending = lines.pop();
      for (const line of lines) accept(line);
      return null;
    },
    flush() {
      if (pending) { accept(pending); pending = ""; }
      return null;
    },
    get stopped() { return null; },
    get usage() { return usage; },
  };
}
