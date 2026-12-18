// WJ-04 (nice to have; guestA): the website chat falls back to its local answer when the AI backend is down.
// Uses a fresh, not-logged-in page. The page route answers before the context guard sees the request, so the
// live Wren POST count must stay 0 (asserted per variant).
import { runJourney, WREN_API_PATH } from "./guards.mjs";

export const id = "WJ-04";
export const roles = Object.freeze(["guestA"]);
export const required = false;

const VARIANTS = Object.freeze([
  ["abort", (route) => route.abort("failed")],
  ["http503", (route) => route.fulfill({ status: 503, contentType: "application/json", body: '{"error":"unavailable"}' })],
]);

export async function run(ctx) {
  return runJourney(id, roles, ctx, () => body(ctx));
}

async function body(ctx) {
  const variants = {};
  let allOk = true;
  for (const [name, handler] of VARIANTS) {
    const result = await runVariant(ctx, name, handler);
    variants[name] = result;
    if (!result.ok) allOk = false;
  }
  return allOk ? { status: "PASS", variants } : { status: "FAIL", reason: "fallback_missing", variants };
}

async function runVariant(ctx, name, handler) {
  const { cfg, evidence, timeoutMs } = ctx;
  const page = await ctx.openAnonymous();
  try {
    const d = page.driver;
    await d.route(`**${WREN_API_PATH}*`, handler);
    const postsBefore = page.guard.counts.wrenPosts;
    await d.goto(cfg.siteUrl);
    await d.click("wren-launcher");
    await d.fill("wren-input", "Is there wifi?");
    await d.press("wren-input", "Enter");
    const fallbackShown = await d.waitFor('[data-answer="wifi-and-work"]', { timeoutMs });
    const aiAnswers = await d.count('[data-answer="ai"]');
    const thinking = await d.count('[data-testid="wren-thinking"]');
    const sendEnabled = await d.evaluate(() => {
      const el = document.querySelector('[data-testid="wren-send"]');
      return Boolean(el) && !el.disabled;
    });
    const wrenPosts = page.guard.counts.wrenPosts - postsBefore;
    const callAttempts = page.guard.counts.blocked;
    const ok = fallbackShown && aiAnswers === 0 && thinking === 0 && sendEnabled && wrenPosts === 0 && callAttempts === 0;
    evidence.step(id, `fallback_${name}`, ok, {
      fallback_shown: fallbackShown,
      ai_answers: aiAnswers,
      thinking,
      send_enabled: sendEnabled,
      wren_posts: wrenPosts,
      call_attempts: callAttempts,
    });
    return { ok, fallback_shown: fallbackShown, ai_answers: aiAnswers, thinking, send_enabled: sendEnabled, wren_posts: wrenPosts };
  } finally {
    await page.close();
  }
}
