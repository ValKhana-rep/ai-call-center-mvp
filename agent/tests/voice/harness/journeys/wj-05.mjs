// WJ-05 (required; guestA): the insecure-context variant. The call chip shows, the call is refused before any token
// request, the error copy is shown and a phone link exists. No call is started (D6, D7).
// The mic-denied variant is NOT_REACHABLE: in the S2-4 code the token is requested before the microphone prompt,
// so it cannot be reached without a call (token_before_mic; logged in POLISH-BACKLOG Limitations).
import { runJourney } from "./guards.mjs";
import { readClientState } from "./driver.mjs";
import { findCodeLeaks } from "./access.mjs";
import { openFreshPage } from "./contexts.mjs";
import { isLoopbackHost } from "./config.mjs";

export const id = "WJ-05";
export const roles = Object.freeze(["guestA"]);
export const required = true;

const PHONE_COPY_RE = /phone|call us|\+?\d[\d\s-]{6,}/i;
const CALL_TOKEN_PATH = "/azure-haven/api/call-token";
const CHIP_TIMEOUT_MS = 5000;
const ERROR_TIMEOUT_MS = 5000;

export async function run(ctx) {
  return runJourney(id, roles, ctx, () => body(ctx));
}

async function body(ctx) {
  const insecure = await insecureVariant(ctx);
  return {
    status: insecure.status,
    ...(insecure.reason ? { reason: insecure.reason } : {}),
    variants: {
      insecure: insecure.detail,
      mic_denied: { status: "NOT_REACHABLE", reason: "token_before_mic" },
    },
  };
}

function baseInsecureUrl(cfg) {
  if (cfg.insecureSiteUrl) return cfg.insecureSiteUrl;
  const url = new URL(cfg.siteUrl);
  return url.protocol === "http:" && !isLoopbackHost(url.hostname) ? cfg.siteUrl : null;
}

async function insecureVariant(ctx) {
  const { cfg, byRole, evidence, timeoutMs } = ctx;
  const base = baseInsecureUrl(cfg);
  if (!base) return { status: "BLOCKED", reason: "no_insecure_url", detail: { status: "BLOCKED" } };

  const guestA = byRole.guestA;
  const page = await openFreshPage(guestA, timeoutMs);
  try {
    const d = page.driver;
    await d.goto(base);
    if ((await d.evaluate(() => window.isSecureContext)) === true) {
      return { status: "BLOCKED", reason: "context_secure", detail: { status: "BLOCKED" } };
    }
    if (!(await d.waitFor('[data-testid="wren-call-start"]', { timeoutMs: CHIP_TIMEOUT_MS }))) {
      return { status: "FAIL", reason: "call_chip_missing", detail: { status: "FAIL" } };
    }

    const attemptsBefore = guestA.guard.counts.blocked;
    await d.click("wren-call-start");
    const errorShown = await d.waitFor('[data-testid="wren-call-error"]', { timeoutMs: ERROR_TIMEOUT_MS });
    const errorText = errorShown ? (await d.text("wren-call-error")) ?? "" : "";
    const callState = await d.evaluate(() => {
      const panel = document.querySelector('[data-testid="wren-call-panel"]');
      return panel ? panel.getAttribute("data-call-state") : null;
    });
    const telLinks = await d.count('a[href^="tel:"]');
    const tokenAttempted = guestA.guard.blockedPaths.includes(CALL_TOKEN_PATH) || guestA.guard.counts.blocked > attemptsBefore;
    const copyMentionsPhone = PHONE_COPY_RE.test(errorText);
    const leaks = findCodeLeaks(await readClientState(d));

    let reason = null;
    if (tokenAttempted) reason = "token_attempted";
    else if (!errorShown || errorText.trim().length === 0) reason = "call_error_missing";
    else if (!(callState === null || callState === "idle" || callState === "ended")) reason = "call_state_unexpected";
    else if (telLinks < 1) reason = "phone_fallback_missing";
    else if (leaks.length > 0) reason = "code_leak";

    const detail = {
      status: reason ? "FAIL" : "PASS",
      ...(reason ? { reason } : {}),
      copy_mentions_phone: copyMentionsPhone,
      ...(copyMentionsPhone ? {} : { polish: "WJ-05 error copy has no phone pointer" }),
    };
    evidence.step(id, "insecure_call_refused", reason === null, { tel_links: telLinks, token_attempted: tokenAttempted });
    return reason ? { status: "FAIL", reason, detail } : { status: "PASS", detail };
  } finally {
    await page.close();
  }
}
