// Offline fake room for the AH protocol (S2-8, section 8). Node only, 127.0.0.1 only, no external request.
// It serves contract-conforming fake panels (wren.html, desk pages), verifies the campaign admission the way the real
// site must, mints a fake room with a real-shaped call key, and replays the call-state vectors: action events wait for
// the matching operation, every other event fires autoStepMs after the previous one. The fake checks the harness
// against the contract. It does not test the website or the Desk code (limitation L-d).
import { createHmac, randomBytes, randomInt, timingSafeEqual } from "node:crypto";
import { createServer } from "node:http";
import { existsSync, readFileSync, statSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { CALL_TOKEN_PATH } from "./call-token-route.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const PAGES = resolve(HERE, "../fake-site");
const CONTRACTS = resolve(HERE, "../../../../../docs/receptionist/contracts");
const VECTORS = join(CONTRACTS, "call-state.vectors.json");
const EXPECTED = join(CONTRACTS, "expected-records.json");

export const FAKE_STAFF_USER = "staff.fake@example.test";
export const FAKE_STAFF_PASSWORD = "fake-desk-pass";
export const FAKE_INBOX_USER = "inbox.fake@example.test";
export const FAKE_INBOX_PASSWORD = "fake-inbox-pass";
const LIST_MESSAGES_PATH = "/api/method/ai_call_center.api.verification.list_test_messages";
export const FAKE_LIVEKIT_HOST = "livekit.example.test";
export const FAKE_TICKET = "9001";
const ULID_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"; // Crockford base32, lower case
const WAV_NAME_RE = /^[A-Za-z0-9._-]+\.wav$/;
const JTI_RE = /^[A-Za-z0-9_-]{22,64}$/;
const MAX_BODY = 65536;

// Scenario to call-state vector (section 8.2). The never-connect run replays V16a.
const VECTOR_FOR = Object.freeze({
  "AH-01": "AH-A", "AH-02": "AH-A", "AH-03": "AH-A", "AH-04": "AH-A",
  "AH-05": "AH-05", "AH-06": "AH-06", "AH-07": "AH-07", "AH-08": "AH-08",
});
// Action-triggered events and the operation that fires each one.
const ACTION_OP = Object.freeze({
  "call.connected": "connect", "staff.claimed": "join", "cap.hold": "hold", "cap.resume": "resume",
  "cap.return_to_ai": "return_to_ai", "cap.hang_up": "hang_up", "guest.disconnected": "hangup",
});
const ROLE_OF = Object.freeze({
  connect: "guest", hangup: "guest", join: "staff", hold: "staff", resume: "staff", return_to_ai: "staff", hang_up: "staff",
});
// Guest operations outside the vector: always accepted.
const GUEST_FREE = new Set(["chat", "speak", "verify_submit", "confirm"]);
const VERIFY_AND_CONFIRM = new Set(["AH-03", "AH-04"]);
const PHASE_STATES = { escalation_requested: "preparing", initial_hold: "waiting" };
const TRANSFERRED_STATES = new Set(["staff_admitting", "transferred", "staff_hold"]);

export function phaseOf(state) {
  if (PHASE_STATES[state]) return PHASE_STATES[state];
  return TRANSFERRED_STATES.has(state) ? "transferred" : "none";
}

// The vector steps for one scenario, from call-state.vectors.json (read once, never mutated).
export function vectorSteps(scenarioId, neverConnect, vectorsPath = VECTORS) {
  const id = neverConnect ? "V16a" : VECTOR_FOR[scenarioId];
  if (!id) throw new Error(`no call-state vector for ${scenarioId}`);
  const doc = JSON.parse(readFileSync(vectorsPath, "utf8"));
  const vector = doc.vectors.find((v) => v.id === id);
  if (!vector) throw new Error(`vector ${id} is missing`);
  return vector.steps.map((s) => ({ ...s }));
}

// The fixture of one scenario from expected-records.json (verified, barge_in).
export function scenarioFixture(scenarioId, expectedPath = EXPECTED) {
  const doc = JSON.parse(readFileSync(expectedPath, "utf8"));
  const sc = doc.scenarios.find((s) => s.id === scenarioId);
  if (!sc) throw new Error(`no expected scenario ${scenarioId}`);
  return sc.fixture;
}

function ulid() {
  let out = "";
  const bytes = randomBytes(26);
  for (let i = 0; i < 26; i++) out += ULID_ALPHABET[bytes[i] % 32];
  return out;
}

function b64urlJson(part) {
  return JSON.parse(Buffer.from(part, "base64url").toString("utf8"));
}

// Verifies the HS256 admission. Returns the claims, or throws admission_invalid. Never echoes the value.
function verifyAdmission(token, key, scenarioId) {
  const parts = typeof token === "string" ? token.split(".") : [];
  if (parts.length !== 3) throw new Error("admission_invalid");
  const want = createHmac("sha256", key).update(`${parts[0]}.${parts[1]}`).digest();
  const got = Buffer.from(parts[2], "base64url");
  if (got.length !== want.length || !timingSafeEqual(got, want)) throw new Error("admission_invalid");
  let header;
  let claims;
  try {
    header = b64urlJson(parts[0]);
    claims = b64urlJson(parts[1]);
  } catch {
    throw new Error("admission_invalid");
  }
  const now = Math.floor(Date.now() / 1000);
  const ok = header.alg === "HS256"
    && claims.iss === "acc-harness" && claims.aud === "acc-call-admission"
    && Number.isInteger(claims.exp) && claims.exp > now
    && Number.isInteger(claims.nbf) && claims.nbf <= now + 5
    && typeof claims.jti === "string" && JTI_RE.test(claims.jti)
    && claims.scenario === scenarioId
    && Number.isInteger(claims.max_call_s);
  if (!ok) throw new Error("admission_invalid");
  return claims;
}

function send(res, status, body, type = "application/json") {
  const text = typeof body === "string" || Buffer.isBuffer(body) ? body : JSON.stringify(body);
  res.writeHead(status, { "content-type": type, "cache-control": "no-store" });
  res.end(text);
}

function readBody(req) {
  return new Promise((resolveBody, reject) => {
    const chunks = [];
    let size = 0;
    req.on("data", (c) => {
      size += c.length;
      if (size > MAX_BODY) { reject(new Error("body too large")); req.destroy(); return; }
      chunks.push(c);
    });
    req.on("end", () => resolveBody(Buffer.concat(chunks).toString("utf8")));
    req.on("error", reject);
  });
}

function listRows(ticketLive) {
  return ticketLive
    ? `<div class="list-row-container"><a data-doctype="HD Ticket" data-name="${FAKE_TICKET}" href="/app/hd-ticket/${FAKE_TICKET}">${FAKE_TICKET}</a></div>`
    : "";
}

export async function startFakeSite({ scenarioId, vectorsPath = VECTORS, expectedPath = EXPECTED, wavDir, autoStepMs = 150, neverConnect = false }) {
  if (!/^AH-0[1-8]$/.test(scenarioId)) throw new Error("fake site needs an AH scenario id");
  const admissionKey = randomBytes(32);
  const steps = vectorSteps(scenarioId, neverConnect, vectorsPath);
  const fixture = scenarioFixture(scenarioId, expectedPath);
  const pages = {
    wren: readFileSync(join(PAGES, "wren.html"), "utf8"),
    desk: readFileSync(join(PAGES, "desk.html"), "utf8"),
    home: readFileSync(join(PAGES, "desk-home.html"), "utf8"),
    list: readFileSync(join(PAGES, "list.html"), "utf8"),
    panels: readFileSync(join(PAGES, "fake-panels.js"), "utf8"),
  };
  const S = {
    meta: { state: "connecting", floor: "none", hold: "none", notice: "", epoch: 0 },
    endReason: null,
    cursor: 0,
    started: false,
    roomIssued: false,
    timer: null,
    verifyArmed: false,
    codeUnread: false, // the simulated inbox holds the code until it is read once
    verify: { visible: false, code: "", result: "" },
    confirm: { visible: false, summary: "" },
    applied: [],
    unexpected: [],
    usedJti: new Set(),
    admissionsVerified: 0,
    tokenRequests: 0,
  };

  const schedule = () => {
    clearTimeout(S.timer);
    S.timer = null;
    if (!S.started || S.cursor >= steps.length) return;
    if (ACTION_OP[steps[S.cursor].event]) return; // waits for its operation
    S.timer = setTimeout(fire, autoStepMs);
  };

  const apply = (step) => {
    const e = step.expect ?? {};
    const before = { ...S.meta };
    if (e.state !== undefined) {
      S.meta.state = e.state;
      S.meta.hold = e.hold === undefined || e.hold === null ? "none" : String(e.hold);
      S.meta.notice = e.notice ?? "";
    } else if (e.hold !== undefined) {
      S.meta.hold = e.hold === null ? "none" : String(e.hold);
    }
    if (e.floor !== undefined) S.meta.floor = e.floor;
    if (e.notice !== undefined) S.meta.notice = e.notice;
    if (e.end_reason) S.endReason = e.end_reason;
    if (["state", "floor", "hold", "notice"].some((k) => before[k] !== S.meta[k])) S.meta.epoch += 1;
    if (e.state === "ai_active" && fixture.verified && !S.verifyArmed) {
      S.verifyArmed = true;
      setTimeout(() => {
        S.verify = { visible: true, code: String(randomInt(100000, 1000000)), result: "" };
        S.codeUnread = true;
      }, 300);
    }
  };

  // Applies the next vector step. Action steps are called from the operation handler, others from the timer.
  const fire = () => {
    const step = steps[S.cursor];
    S.cursor += 1;
    apply(step);
    S.applied.push(step.event);
    schedule();
  };

  const stateFor = () => {
    const meta = { ...S.meta, end: S.endReason ? { reason: S.endReason } : null };
    const phase = phaseOf(S.meta.state);
    const ticketLive = phase !== "none";
    return {
      metadata: meta,
      phase,
      ticketLive,
      ticket: ticketLive ? FAKE_TICKET : null,
      verify: {
        visible: S.verify.visible,
        result: S.verify.result,
      },
      confirm: { visible: S.confirm.visible, summary: S.confirm.visible ? "Spa treatment proposal" : "" },
      // The agent voice flag toggles every 600 ms while a call is live.
      voiceActive: S.meta.state !== "connecting" && S.meta.state !== "ended" && Math.floor(Date.now() / 600) % 2 === 0,
    };
  };

  const handleToken = async (raw, res) => {
    S.tokenRequests += 1;
    let body;
    try { body = JSON.parse(raw); } catch { return send(res, 400, { error: "bad_request" }); }
    let claims;
    try {
      if (!body || typeof body !== "object" || body.v !== 1) throw new Error("admission_invalid");
      claims = verifyAdmission(body.admission, admissionKey, scenarioId);
    } catch {
      return send(res, 403, { error: "admission_invalid" });
    }
    if (S.usedJti.has(claims.jti)) return send(res, 403, { error: "admission_used" });
    if (S.roomIssued) return send(res, 503, { error: "capacity" });
    S.usedJti.add(claims.jti);
    S.admissionsVerified += 1;
    S.roomIssued = true;
    const room = `acc-call-${ulid()}`; // the same shape the contract requires (CALL_KEY_RE)
    S.started = true;
    schedule();
    return send(res, 201, {
      server_url: `wss://${FAKE_LIVEKIT_HOST}`,
      participant_token: "fake-not-a-token",
      room_name: room,
      participant_identity: `guest-${room.slice("acc-call-".length)}`,
      call_key: room,
      expires_in_s: 120,
      max_call_s: claims.max_call_s,
      contract: "acc-receptionist/1",
    });
  };

  const handleAction = (raw, res) => {
    let body;
    try { body = JSON.parse(raw); } catch { return send(res, 400, { error: "bad_request" }); }
    const role = body.role;
    const op = body.op;
    if (role === "guest" && GUEST_FREE.has(op)) {
      if (op === "verify_submit") {
        if (S.verify.visible && String(body.value ?? "") === S.verify.code) {
          S.verify = { visible: false, code: S.verify.code, result: "Verified." };
          if (VERIFY_AND_CONFIRM.has(scenarioId)) S.confirm = { visible: true, summary: "Spa treatment proposal" };
        } else if (S.verify.visible) {
          S.verify = { ...S.verify, result: "That code did not match." };
        }
      }
      if (op === "confirm") S.confirm = { visible: false, summary: "" };
      return send(res, 200, { ok: true });
    }
    if (neverConnect && role === "guest" && op === "connect") return send(res, 200, { ok: true });
    // The operation is accepted when it is the next action step. Automatic steps still pending before that action fire first
    // (a harness click can land within one automatic interval of the state it reacts to).
    let target = -1;
    for (let k = S.cursor; k < steps.length; k++) {
      if (ACTION_OP[steps[k].event]) {
        if (ACTION_OP[steps[k].event] === op && ROLE_OF[op] === role) target = k;
        break;
      }
    }
    if (target >= 0) {
      clearTimeout(S.timer);
      S.timer = null;
      while (S.cursor < target) {
        const pending = steps[S.cursor];
        S.cursor += 1;
        apply(pending);
        S.applied.push(pending.event);
      }
      fire();
      return send(res, 200, { ok: true });
    }
    S.unexpected.push(`${String(role)}:${String(op)}`);
    return send(res, 409, { error: "unexpected_action" });
  };

  const handleLogin = (raw, res) => {
    const form = new URLSearchParams(raw);
    if (form.get("usr") === FAKE_STAFF_USER && form.get("pwd") === FAKE_STAFF_PASSWORD) {
      res.writeHead(200, { "content-type": "application/json", "set-cookie": "sid=fake-session; Path=/; HttpOnly" });
      res.end(JSON.stringify({ message: "Logged In" }));
      return;
    }
    if (form.get("usr") === FAKE_INBOX_USER && form.get("pwd") === FAKE_INBOX_PASSWORD) {
      res.writeHead(200, { "content-type": "application/json", "set-cookie": "sid=fake-inbox; Path=/; HttpOnly" });
      res.end(JSON.stringify({ message: "Logged In" }));
      return;
    }
    send(res, 401, { error: "login_failed" });
  };

  // The simulated test inbox (BL-01): each code once, to the inbox login only. The guest page never gets it.
  const handleListMessages = (req, res) => {
    if (!/(^|;\s*)sid=fake-inbox(;|$)/.test(req.headers.cookie ?? "")) return send(res, 403, { error: "forbidden" });
    const messages = S.codeUnread ? [{ challenge_id: "fake-challenge", contact_hint: "***", code: S.verify.code }] : [];
    S.codeUnread = false;
    return send(res, 200, { message: { status: "ok", data: { messages } } });
  };

  const loggedIn = (req) => /(^|;\s*)sid=fake-session(;|$)/.test(req.headers.cookie ?? "");

  const server = createServer(async (req, res) => {
    try {
      const url = new URL(req.url ?? "/", "http://127.0.0.1");
      const path = url.pathname;
      if (req.method === "POST" && path === CALL_TOKEN_PATH) return await handleToken(await readBody(req), res);
      if (req.method === "POST" && path === "/api/method/login") return handleLogin(await readBody(req), res);
      if (req.method === "POST" && path === LIST_MESSAGES_PATH) return handleListMessages(req, res);
      if (req.method === "POST" && path === "/__fake/action") return handleAction(await readBody(req), res);
      if (req.method !== "GET") return send(res, 405, { error: "method" });
      if (path === "/wren.html") return send(res, 200, pages.wren, "text/html; charset=utf-8");
      if (path === "/fake-panels.js") return send(res, 200, pages.panels, "text/javascript; charset=utf-8");
      if (path.startsWith("/__wavs/")) {
        const name = path.slice("/__wavs/".length);
        const file = join(wavDir, name);
        if (!WAV_NAME_RE.test(name) || !existsSync(file) || !statSync(file).isFile()) return send(res, 404, { error: "not_found" });
        return send(res, 200, readFileSync(file), "audio/wav");
      }
      if (path === "/__fake/state") {
        return send(res, 200, stateFor());
      }
      if (path === "/__fake/log") {
        return send(res, 200, { applied: [...S.applied], unexpected: [...S.unexpected], admissions_verified: S.admissionsVerified, token_requests: S.tokenRequests });
      }
      if (path === "/app" || path.startsWith("/app/")) {
        if (!loggedIn(req)) { res.writeHead(302, { location: "/login" }); return res.end(); }
        if (path === "/app") return send(res, 200, pages.home, "text/html; charset=utf-8");
        if (path === "/app/hd-ticket") return send(res, 200, pages.list.replace("<!--ROWS-->", listRows(phaseOf(S.meta.state) !== "none")), "text/html; charset=utf-8");
        if (path.startsWith("/app/hd-ticket/")) return send(res, 200, pages.desk, "text/html; charset=utf-8");
      }
      return send(res, 404, { error: "not_found" });
    } catch {
      return send(res, 500, { error: "internal" });
    }
  });

  await new Promise((resolveListen) => server.listen(0, "127.0.0.1", resolveListen));
  const { port } = server.address();
  const origin = `http://127.0.0.1:${port}`;
  return {
    origin,
    admissionKey,
    staffUser: FAKE_STAFF_USER,
    staffPassword: FAKE_STAFF_PASSWORD,
    inboxUser: FAKE_INBOX_USER,
    inboxPassword: FAKE_INBOX_PASSWORD,
    livekitHost: FAKE_LIVEKIT_HOST,
    neverConnect,
    log: () => ({
      applied: [...S.applied],
      unexpected: [...S.unexpected],
      admissions_verified: S.admissionsVerified,
      token_requests: S.tokenRequests,
    }),
    close: () => new Promise((resolveClose) => {
      clearTimeout(S.timer);
      server.close(() => resolveClose());
    }),
  };
}
