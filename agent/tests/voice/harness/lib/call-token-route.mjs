// Call-token interception for the AH protocol (S2-8, section 4.2). The browser's POST to the site's call-token route
// gets the admission injected, exactly one request is allowed per run, and only the call key is kept.
// Never returns or logs the participant token or the server URL.

export const CALL_TOKEN_PATH = "/azure-haven/api/call-token";
export const CALL_KEY_RE = /^acc-call-[0-9a-hjkmnp-tv-z]{26}$/;
const ROOM_RE = CALL_KEY_RE;
const GUEST_IDENTITY_RE = /^guest-[0-9a-hjkmnp-tv-z]{26}$/;
const ERROR_CODE_RE = /^[a-z_]{1,40}$/;

export function injectAdmission(bodyText, admission) {
  let obj;
  try {
    obj = JSON.parse(bodyText);
  } catch {
    throw new Error("token request body is not JSON");
  }
  if (obj === null || typeof obj !== "object" || Array.isArray(obj) || obj.v !== 1) {
    throw new Error("token request must be a version 1 object");
  }
  if (Object.prototype.hasOwnProperty.call(obj, "admission")) throw new Error("token request already carries an admission");
  return JSON.stringify({ ...obj, admission });
}

export function parseTokenReply(status, bodyText, expectedHost) {
  let body;
  try {
    body = JSON.parse(bodyText);
  } catch {
    return { ok: false, error: "unreadable" };
  }
  if (status !== 201) {
    const code = body && typeof body === "object" && typeof body.error === "string" ? body.error : "";
    return { ok: false, error: ERROR_CODE_RE.test(code) ? code : "unreadable" };
  }
  const invalid = { ok: false, error: "reply_invalid" };
  if (!body || typeof body !== "object") return invalid;
  if (typeof body.room_name !== "string" || typeof body.call_key !== "string") return invalid;
  if (!ROOM_RE.test(body.room_name) || !ROOM_RE.test(body.call_key) || body.room_name !== body.call_key) return invalid;
  if (typeof body.participant_identity !== "string" || !GUEST_IDENTITY_RE.test(body.participant_identity)) return invalid;
  if (body.contract !== "acc-receptionist/1") return invalid;
  let url;
  try {
    url = new URL(body.server_url);
  } catch {
    return invalid;
  }
  if (url.protocol !== "wss:" || url.hostname !== expectedHost) return invalid;
  return { ok: true, callKey: body.call_key };
}

// Installs the single-use route on a Playwright page. Returns arm(admission), result(timeoutMs) and failure().
export function installTokenRoute(page, { expectedHost, log, onCapture = null }) {
  let armed = null;
  let used = false;
  const failures = [];
  let resolveResult;
  let rejectResult;
  const outcome = new Promise((res, rej) => { resolveResult = res; rejectResult = rej; });
  const finish = (value) => { resolveResult(value); };
  const handler = async (route, request) => {
    if (request.method() !== "POST") {
      await route.continue();
      return;
    }
    if (used || armed === null) {
      failures.push(used ? "second token request" : "token request before dispatch");
      await route.abort("blockedbyclient");
      return;
    }
    const adm = armed;
    armed = null;
    used = true;
    try {
      const postData = injectAdmission(request.postData() ?? "", adm);
      const resp = await route.fetch({ postData, maxRedirects: 0 });
      // A redirect is never followed with the admission: the page is not handed a 3xx to follow either.
      if (resp.status() >= 300 && resp.status() < 400) {
        await route.abort("blockedbyclient");
        finish({ ok: false, error: "call-token refused: redirect" });
        return;
      }
      const text = await resp.text();
      const parsed = parseTokenReply(resp.status(), text, expectedHost);
      // The call key is bound before the page receives the token, so no worker record can arrive unbound.
      if (parsed.ok && onCapture) onCapture(parsed.callKey);
      await route.fulfill({ response: resp, body: text });
      if (parsed.ok) {
        log.event("call_key_captured", { call_key: parsed.callKey });
        finish(parsed);
      } else {
        finish({ ok: false, error: `call-token refused: ${parsed.error}` });
      }
    } catch {
      finish({ ok: false, error: "call-token request failed" });
    }
  };
  page.route((url) => new URL(url).pathname === CALL_TOKEN_PATH, handler);
  return {
    arm(admission) { armed = admission; },
    async result(timeoutMs) {
      let timer;
      const timeout = new Promise((_, rej) => { timer = setTimeout(() => rej(new Error("call-token result timed out")), timeoutMs); });
      try {
        return await Promise.race([outcome, timeout]);
      } finally {
        clearTimeout(timer);
      }
    },
    failure: () => failures[0] ?? null,
  };
}
