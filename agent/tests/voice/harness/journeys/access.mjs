// Pure access classifiers for the guest isolation checks (WJ-03). No I/O. Reasons never repeat a value.

export const GUEST_FORBIDDEN_APPS = Object.freeze(["/app", "/crm", "/insights", "/flow"]);
export const GUEST_FORBIDDEN_DOCTYPES = Object.freeze([
  "TP Call Log",
  "CRM Call Log",
  "AI Call Transcript",
  "AI Action Log",
  "AI Operation",
]);

export class AccessError extends Error {
  constructor(code) {
    super(code);
    this.name = "AccessError";
    this.code = code;
  }
}

const REFUSED_STATUSES = Object.freeze([401, 403, 404]);

// A 5xx is never proof of isolation, so it throws. A redirect to /login, /me, /help or / is a refusal.
export function classifyAppAccess({ status, finalUrl, appPath }) {
  if (REFUSED_STATUSES.includes(status)) return "refused";
  if (status >= 500) throw new AccessError("server_error");
  let pathname;
  try {
    pathname = new URL(finalUrl).pathname;
  } catch {
    return "refused";
  }
  const landedInApp = pathname === appPath || pathname.startsWith(`${appPath}/`);
  return landedInApp && !/\/login\b/.test(pathname) ? "allowed" : "refused";
}

export function classifyRecordRead({ status, rows }) {
  if (REFUSED_STATUSES.includes(status)) return "refused";
  if (status !== 200 || !Array.isArray(rows)) throw new AccessError("unexpected_status");
  return rows.length === 0 ? "empty" : "visible";
}

const STORAGE_KEY_RE = /verif|otp|confirm.?code|one.?time/i;
const SIX_DIGITS_RE = /(?<!\d)\d{6}(?!\d)/;

// Returns reason codes only. Neither the key nor the value is ever part of a reason.
export function findCodeLeaks({ storage, chatText }) {
  const reasons = new Set();
  for (const where of ["local", "session"]) {
    const bag = storage?.[where] ?? {};
    for (const [key, value] of Object.entries(bag)) {
      if (STORAGE_KEY_RE.test(key)) reasons.add(`storage_key:${where}`);
      if (SIX_DIGITS_RE.test(String(value))) reasons.add(`code_shape:storage_${where}`);
    }
  }
  if (SIX_DIGITS_RE.test(String(chatText ?? ""))) reasons.add("code_shape:chat");
  return [...reasons];
}
