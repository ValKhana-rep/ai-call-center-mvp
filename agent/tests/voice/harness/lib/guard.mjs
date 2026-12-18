// Refusals that keep credentials out of debug output. Returns a reason, or null when the run may go on.
// DEBUG (Playwright) can echo request headers and tokens. NODE_DEBUG is refused for ANY value: Node's
// own logging (http, https, net, tls, child_process) can echo request data, socket data or the lk
// argument list that carries the room and identity. The reason never repeats the value.
export function debugRefusal(env = process.env) {
  if (env.DEBUG) return "DEBUG is set; Playwright debug logging can echo secrets. Unset it.";
  if (env.NODE_DEBUG) return "NODE_DEBUG is set; Node debug logging (http, net, tls, child_process) can echo credentials. Unset it.";
  return null;
}

// S1-3: a live call token comes only from the worker call-token endpoint. Returns the reason for a live
// run, or null for an offline run (which may mint with the lk CLI for local checks only).
export const LIVE_TOKEN_REFUSAL = "live tokens come from the worker call-token endpoint";
export function liveTokenRefusal(args) {
  return args && args.offline ? null : LIVE_TOKEN_REFUSAL;
}
