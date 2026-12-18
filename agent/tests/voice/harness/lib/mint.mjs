// Mints a short-lived participant token with the installed `lk` CLI (local JWT signing; no network
// call is made by this helper itself). The token is returned to the caller only. Never print it.
import { spawn } from "node:child_process";
import { debugRefusal } from "./guard.mjs";

const JWT_SHAPE = /^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/;

export function mintParticipantToken({ room, identity, validFor = "15m", agent, env, lkBin = "lk" }) {
  // Guard at the mint itself, so no entry point can mint with debug logging on.
  const refusal = debugRefusal(process.env);
  if (refusal) return Promise.reject(new Error(refusal));
  const args = ["token", "create", "--join", "--room", room, "--identity", identity, "--valid-for", validFor, "--token-only"];
  if (agent) args.push("--agent", agent);
  return new Promise((resolve, reject) => {
    const child = spawn(lkBin, args, { env, windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
    let out = "";
    let err = "";
    child.stdout.on("data", (d) => { out += d; });
    child.stderr.on("data", (d) => { err += d; });
    child.on("error", (e) => reject(new Error(`lk not runnable: ${e.code || "error"}`)));
    child.on("close", (code) => {
      const token = out.trim();
      if (code !== 0 || !JWT_SHAPE.test(token)) {
        // stderr is never echoed: it may contain the key name or an argument value.
        reject(new Error(`lk token create failed (exit ${code}); stderr withheld`));
        return;
      }
      resolve(token);
    });
  });
}

// Non-secret claims only: room, identity (sub), lifetime and dispatch flag. The signature and the
// token itself are never returned.
export function decodeClaims(token) {
  const payload = JSON.parse(Buffer.from(token.split(".")[1], "base64url").toString("utf8"));
  const start = payload.nbf ?? payload.iat;
  return {
    room: payload.video?.room ?? null,
    roomJoin: payload.video?.roomJoin === true,
    identity: payload.sub ?? null,
    ttl_seconds: payload.exp - start,
    has_agent_dispatch: Array.isArray(payload.roomConfig?.agents) && payload.roomConfig.agents.length > 0,
  };
}

// Deletes a room with the installed `lk` CLI (S2-7 Sol r12, spec 3.3). The spend guard uses it so a room the worker ignores is
// disconnected. Bounded by timeoutMs. Output is discarded: stderr may name the room or a key, so it is never echoed.
export function deleteRoom({ room, env, lkBin = "lk", timeoutMs = 10000 }) {
  return new Promise((resolve) => {
    const child = spawn(lkBin, ["room", "delete", room], { env, windowsHide: true, stdio: ["ignore", "ignore", "ignore"] });
    const timer = setTimeout(() => { child.kill(); resolve({ deleted: false, reason: "timeout" }); }, timeoutMs);
    child.on("error", () => { clearTimeout(timer); resolve({ deleted: false, reason: "not-runnable" }); });
    child.on("close", (code) => { clearTimeout(timer); resolve({ deleted: code === 0, reason: code === 0 ? null : "exit" }); });
  });
}
