// Pure refusals for the AH protocol runs (S2-8, section 4.1). Each returns a fixed message or null, and never echoes a
// value: the caller refuses before any browser, snapshot, reservation, token or key read.

export const WREN_CHAT_REFUSAL = "Wren chat steps need ACC_AH_WREN_CHAT=allow (TESTING-PLAN-v2 Q-E)";
export const OFFLINE_ONLY_REFUSAL = "AH scenarios run offline only with --fake-room";
export const RUN_ID_RE = /^acc-ah-protocol-r([1-4])-(\d{8})$/;

export function hasStaffSteps(scenario) {
  return scenario.steps.some((s) => ["staff_open", "staff_join", "staff_hold", "staff_resume", "staff_return_to_ai", "staff_hangup"].includes(s.do));
}

// A verify_code step reads the code from the simulated test inbox (BL-01), so the run sends that login to the Desk origin.
export function needsTestInbox(scenario) {
  return scenario.steps.some((s) => s.do === "verify_code");
}

// Why the run sends a login to ACC_DESK_URL, or null when it sends none.
function deskLoginReason(scenario) {
  if (hasStaffSteps(scenario)) return "the scenario has staff steps";
  return needsTestInbox(scenario) ? "the scenario reads the test inbox" : null;
}

// An https origin in the extra-origin set (ACC_ALLOWED_ORIGINS), bare: no path, query or credentials.
export function allowedHttpsOrigin(raw, allowed) {
  if (typeof raw !== "string" || raw === "") return false;
  let u;
  try { u = new URL(raw); } catch { return false; }
  if (u.protocol !== "https:" || u.username || u.password) return false;
  return allowed.has(u.origin);
}

// Live ui: wren refusals (section 4.1). Returns the first refusal message, or null. `env` is the process environment,
// `extraOrigins` the parsed ACC_ALLOWED_ORIGINS set, `round` the ACC_AH_ROUND value as a number.
export function liveWrenRefusal({ env, scenario, extraOrigins }) {
  if (!allowedHttpsOrigin(env.ACC_WREN_URL, extraOrigins)) return "ACC_WREN_URL must be an https origin listed in ACC_ALLOWED_ORIGINS";
  const deskLogin = deskLoginReason(scenario);
  if (deskLogin && !allowedHttpsOrigin(env.ACC_DESK_URL, extraOrigins)) {
    return `ACC_DESK_URL must be an https origin listed in ACC_ALLOWED_ORIGINS (${deskLogin})`;
  }
  const m = RUN_ID_RE.exec(env.ACC_AH_RUN ?? "");
  if (!m) return "ACC_AH_RUN must match acc-ah-protocol-r<N>-<YYYYMMDD>";
  if (String(Number(m[1])) !== String(Number(env.ACC_AH_ROUND))) return "ACC_AH_ROUND must equal the round digit of ACC_AH_RUN";
  if (!env.ACC_ADMISSION_KEY_FILE) return "ACC_ADMISSION_KEY_FILE must be an absolute path to the admission key file";
  if (scenario.chat.length > 0 && env.ACC_AH_WREN_CHAT !== "allow") return WREN_CHAT_REFUSAL;
  return null;
}

// Mode guards for every run (section 4.1): ui wren needs --fake-room offline; --fake-room needs ui wren.
export function modeRefusal({ scenario, args }) {
  if (scenario.ui === "wren" && !args.fakeRoom && args.offline) return OFFLINE_ONLY_REFUSAL;
  if (args.fakeRoom && scenario.ui !== "wren") return "--fake-room runs only ui: wren scenarios";
  if (args.wavDir !== null && args.wavDir !== undefined && !args.fakeRoom && !args.checkOnly) {
    return "--wav-dir is allowed only with --fake-room or --check-only";
  }
  if (args.fakeNeverConnect && !args.fakeRoom) return "--fake-never-connect needs --fake-room";
  return null;
}
