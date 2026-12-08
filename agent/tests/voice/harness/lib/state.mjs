// Parses the agent state shown by caller.js in #agent-state.
// caller.js writes "<identity> (<lk.agent.state>)" when an agent participant is present, and
// "not in the room ..." or a sentence without a trailing "(state)" otherwise.
export function parseAgentState(text) {
  if (typeof text !== "string") return null;
  const m = /\(([a-z_]+)\)\s*$/i.exec(text.trim());
  return m ? m[1].toLowerCase() : null;
}

export function parseRpcResult(line) {
  // "10:01:02 AM  receptionist.verification.submit  verified" -> "verified"
  if (typeof line !== "string") return null;
  const parts = line.trim().split(/\s{2,}/);
  return parts.length >= 3 ? parts[parts.length - 1] : null;
}
