// Narrow adapter over a Playwright page. Journeys use only this adapter and the frappe client. `raw` is for
// guards.mjs and evidence.mjs. Selectors for the website use Playwright's default data-testid attribute
// (dom-contract.md section 5). The extra selector helpers are for the Flow panel selectors (WJ-06, OQ-3).
import { DEFAULT_TIMEOUT_MS } from "./config.mjs";

const testidSelector = (testid) => `[data-testid="${testid}"]`;

export function makeDriver(page, { timeoutMs = DEFAULT_TIMEOUT_MS } = {}) {
  const locatorFor = (testid) => page.getByTestId(testid);
  return {
    async goto(url) {
      const response = await page.goto(url, { waitUntil: "domcontentloaded", timeout: timeoutMs });
      return { status: response ? response.status() : 0, finalUrl: page.url() };
    },
    async click(testid) {
      await locatorFor(testid).click({ timeout: timeoutMs });
    },
    async fill(testid, value) {
      await locatorFor(testid).fill(value, { timeout: timeoutMs });
    },
    async press(testid, key) {
      await locatorFor(testid).press(key, { timeout: timeoutMs });
    },
    async text(testid) {
      const locator = locatorFor(testid);
      if ((await locator.count()) === 0) return null;
      const text = await locator.first().textContent({ timeout: timeoutMs });
      return text === null ? null : text.trim();
    },
    async attr(testid, name) {
      const locator = locatorFor(testid);
      if ((await locator.count()) === 0) return null;
      return locator.first().getAttribute(name, { timeout: timeoutMs });
    },
    async count(selector) {
      return page.locator(selector).count();
    },
    async waitFor(selector, { state = "visible", timeoutMs: wait = timeoutMs } = {}) {
      try {
        await page.locator(selector).first().waitFor({ state, timeout: wait });
        return true;
      } catch {
        return false;
      }
    },
    async waitForText(selector, needle, { timeoutMs: wait = timeoutMs } = {}) {
      try {
        await page.locator(selector).filter({ hasText: needle }).first().waitFor({ timeout: wait });
        return true;
      } catch {
        return false;
      }
    },
    async bodyText() {
      return page.locator("body").innerText({ timeout: timeoutMs });
    },
    async evaluate(fn, arg) {
      return page.evaluate(fn, arg);
    },
    async box(selector) {
      const locator = page.locator(selector);
      if ((await locator.count()) === 0) return null;
      return locator.first().boundingBox();
    },
    // Visibility and enabled state of a CSS selector (Flow panel only).
    async visible(selector) {
      return page.locator(selector).first().isVisible();
    },
    async enabled(selector) {
      return page.locator(selector).first().isEnabled();
    },
    async clickSelector(selector) {
      await page.locator(selector).first().click({ timeout: timeoutMs });
    },
    // Registers a page route. Used only for the fixtures WJ-04 and WJ-06 describe; the guard is unaffected.
    async route(pattern, handler) {
      await page.route(pattern, handler);
    },
    // The caller arms the listener BEFORE the action: `const armed = d.waitForResponseJson(x).arm(); await click; await armed`.
    // A timeout resolves to { status: 0, json: null } instead of throwing, so the caller decides what it means.
    waitForResponseJson(urlPart, { method = "POST", timeoutMs: wait = timeoutMs } = {}) {
      return {
        arm() {
          const pending = page.waitForResponse(
            (response) => response.url().includes(urlPart) && response.request().method() === method,
            { timeout: wait },
          );
          const settled = pending.then(async (response) => {
            let json = null;
            try {
              json = await response.json();
            } catch {
              json = null;
            }
            return { status: response.status(), json };
          }, () => ({ status: 0, json: null }));
          return settled;
        },
      };
    },
    raw: page,
  };
}

// Reads localStorage, sessionStorage and the Wren turn text for the code-leak check. Values stay in memory only.
export async function readClientState(driver) {
  return driver.evaluate(() => {
    const dump = (store) => {
      const out = {};
      if (!store) return out;
      for (let i = 0; i < store.length; i += 1) {
        const key = store.key(i);
        out[key] = store.getItem(key);
      }
      return out;
    };
    const history = window.AccWrenHistory;
    const turns = history && typeof history.snapshot === "function" ? history.snapshot() : [];
    const chatText = Array.isArray(turns)
      ? turns.map((turn) => (typeof turn === "string" ? turn : (turn && turn.text) || "")).join("\n")
      : "";
    return {
      storage: { local: dump(window.localStorage), session: dump(window.sessionStorage) },
      chatText,
    };
  });
}

export { testidSelector };
