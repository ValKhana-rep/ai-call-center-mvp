// Request guards for every journey context (D6). The AI receptionist's call paths are aborted, and any attempt
// is counted and fails the journey. Cross-origin requests are aborted too, but that is not a FAIL.
import { MAX_LIVE_WREN_POSTS } from "./config.mjs";

export const BLOCKED_PATHS = Object.freeze([
  "/azure-haven/api/call-token",
  "/api/method/ai_call_center.api.handoff.request_grant",
  "/api/method/ai_call_center.api.call_panel.join_config",
  "/acc-worker/",
]);
export const WREN_API_PATH = "/azure-haven/api/wren";

export class GuardError extends Error {
  constructor(code) {
    super(code);
    this.name = "GuardError";
    this.code = code;
  }
}

function parseUrl(urlString) {
  try {
    return new URL(urlString);
  } catch {
    return null;
  }
}

export function isBlockedPath(pathname) {
  return BLOCKED_PATHS.some((prefix) => pathname.startsWith(prefix));
}

// Order matters: non-http(s) schemes pass, then blocked paths, then the origin allow-list, then the Wren POST count.
export function classifyRequest(urlString, method, allowedOrigins) {
  const url = parseUrl(urlString);
  if (!url) return "external";
  if (url.protocol !== "http:" && url.protocol !== "https:") return "pass";
  if (isBlockedPath(url.pathname)) return "blocked";
  if (!allowedOrigins.has(url.origin)) return "external";
  if (String(method).toUpperCase() === "POST" && url.pathname.startsWith(WREN_API_PATH)) return "wren_post";
  return "pass";
}

// Installs the request guard on a browser context. The guard counts what it sees; it never sends a call request.
export async function installGuards(context, { allowedOrigins }) {
  const counts = { blocked: 0, external: 0, wrenPosts: 0 };
  const blockedPaths = [];
  await context.route("**/*", async (route, request) => {
    const kind = classifyRequest(request.url(), request.method(), allowedOrigins);
    if (kind === "blocked") {
      counts.blocked += 1;
      const pathname = parseUrl(request.url())?.pathname ?? "";
      if (!blockedPaths.includes(pathname)) blockedPaths.push(pathname);
      await route.abort("blockedbyclient");
      return;
    }
    if (kind === "external") {
      counts.external += 1;
      await route.abort("blockedbyclient");
      return;
    }
    if (kind === "wren_post") counts.wrenPosts += 1;
    await route.continue();
  });
  return {
    counts,
    blockedPaths,
    // `sinceBlocked` lets a journey count only its own attempts, since contexts are shared across journeys.
    assertNoCallAttempt(sinceBlocked = 0) {
      if (counts.blocked > sinceBlocked) throw new GuardError("call_attempt");
    },
  };
}

export function createWrenBudget(limit = MAX_LIVE_WREN_POSTS) {
  return {
    check(guards) {
      const used = guards.reduce((sum, guard) => sum + guard.counts.wrenPosts, 0);
      return { used, limit, ok: used <= limit };
    },
  };
}

// Runs one journey body. An unexpected throw becomes FAIL with only the error name. Any call attempt made
// through the journey's own roles during the body fails it with `call_attempt`, whatever the body returned.
export async function runJourney(id, roles, ctx, body) {
  const guards = roles.map((role) => ctx.byRole?.[role]?.guard).filter(Boolean);
  const before = guards.map((guard) => guard.counts.blocked);
  let result;
  try {
    result = await body();
  } catch (err) {
    const name = typeof err?.name === "string" && /^[A-Za-z]+$/.test(err.name) ? err.name : "Error";
    ctx.evidence?.step(id, "unexpected_error", false, { error: name });
    result = { status: "FAIL", reason: `error:${name}` };
  }
  const attempted = guards.some((guard, i) => {
    try {
      guard.assertNoCallAttempt(before[i]);
      return false;
    } catch {
      return true;
    }
  });
  if (attempted) return { id, status: "FAIL", reason: "call_attempt" };
  return { id, status: result.status, ...(result.reason ? { reason: result.reason } : {}), ...(result.variants ? { variants: result.variants } : {}) };
}
