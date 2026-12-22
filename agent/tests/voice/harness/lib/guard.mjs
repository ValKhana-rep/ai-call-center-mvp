// Refusals that keep credentials out of debug output. Returns a reason, or null when the run may go on.
// DEBUG (Playwright) can echo request headers and tokens. NODE_DEBUG is refused for ANY value: Node's
// own logging (http, https, net, tls, child_process) can echo request data, socket data or the lk
// argument list that carries the room and identity. The reason never repeats the value.
export function debugRefusal(env = process.env) {
  if (env.DEBUG) return "DEBUG is set; Playwright debug logging can echo secrets. Unset it.";
  if (env.NODE_DEBUG) return "NODE_DEBUG is set; Node debug logging (http, net, tls, child_process) can echo credentials. Unset it.";
  return null;
}

// S1-3: a live call token comes only from the worker call-token endpoint. A live ui: wren run (S2-8) never
// mints: the site asks the call-token endpoint and the harness injects only the campaign admission, so it
// passes { wren: true }. S2-10: the legacy caller page is retired, so every other run (live or offline) is
// refused; an offline legacy run gets LEGACY_PAGE_REFUSAL, a live one keeps LIVE_TOKEN_REFUSAL.
// Returns the reason for a refused run, or null when the run may go on.
export const LIVE_TOKEN_REFUSAL = "live tokens come from the worker call-token endpoint";
export const LEGACY_PAGE_REFUSAL = "the legacy caller page is retired; only ui: wren calls started from the call chip run";
export function liveTokenRefusal(args, { wren = false } = {}) {
  if (wren === true) return null;
  return args && args.offline ? LEGACY_PAGE_REFUSAL : LIVE_TOKEN_REFUSAL;
}
