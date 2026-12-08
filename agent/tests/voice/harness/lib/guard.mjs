// Refusals that keep credentials out of debug output. Returns a reason, or null when the run may go on.
// DEBUG (Playwright) and NODE_DEBUG for http, https, net or tls (Node's own socket logging) can echo
// request headers, tokens or keys, so either one stops the run before any secret is read.
export function debugRefusal(env = process.env) {
  if (env.DEBUG) return "DEBUG is set; Playwright debug logging can echo secrets. Unset it.";
  const nodeDebug = String(env.NODE_DEBUG || "").toLowerCase();
  if (/http|net|tls/.test(nodeDebug)) {
    return "NODE_DEBUG enables http/https/net/tls logging, which can echo credentials. Unset it.";
  }
  return null;
}
