// CONVERGE(S2-8): S3-8's own two-context helper. S2-8 has no branch yet, so this file fixes the interface the
// journeys use. When S2-8 lands, one helper must adopt the other's interface (OQ-2). run-call.mjs is not touched.
// Session cookies stay in the browser context. Nothing here calls context.storageState or writes a file.
import { makeDriver } from "./driver.mjs";
import { makeFrappeClient } from "./frappe.mjs";
import { installGuards } from "./guards.mjs";
import { DEFAULT_TIMEOUT_MS } from "./config.mjs";

// Fixed order so the logs are deterministic.
const ROLE_ORDER = Object.freeze(["staff", "guestA", "guestB"]);

export class RoleLoginError extends Error {
  constructor(role) {
    super(`login failed for role ${role}`);
    this.name = "RoleLoginError";
    this.role = role;
  }
}

const CONTEXT_OPTIONS = Object.freeze({
  serviceWorkers: "block",
  acceptDownloads: false,
  permissions: [],
});

async function readCsrf(page) {
  const token = await page.evaluate(() => window.csrf_token || (window.frappe && window.frappe.csrf_token) || null);
  return typeof token === "string" && token.length > 0 ? token : null;
}

export async function openRoleContexts(browser, roles, { frappeOrigin, allowedOrigins, creds, timeoutMs = DEFAULT_TIMEOUT_MS, guards }) {
  const install = guards?.install ?? installGuards;
  const wanted = new Set(roles);
  const byRole = {};
  const opened = [];

  const closeAll = async () => {
    for (const entry of opened) {
      try {
        await entry.context.close();
      } catch {
        // one failed close must not mask another
      }
    }
  };

  try {
    for (const role of ROLE_ORDER) {
      if (!wanted.has(role)) continue;
      const context = await browser.newContext({ ...CONTEXT_OPTIONS });
      opened.push({ context });
      const guard = await install(context, { allowedOrigins });
      const page = await context.newPage();
      const driver = makeDriver(page, { timeoutMs });
      const request = context.request;
      const frappe = makeFrappeClient(request, frappeOrigin);

      const login = await frappe.login(creds[role].user, creds[role].password);
      if (login.status !== 200) throw new RoleLoginError(role);
      const who = await frappe.whoami();
      if (who.status !== 200) throw new RoleLoginError(role);

      await driver.goto(frappeOrigin + (role === "staff" ? "/app" : "/help"));
      const token = await readCsrf(page);
      if (token) frappe.setCsrf(token);

      byRole[role] = { context, page, driver, frappe, guard };
    }
  } catch (err) {
    await closeAll();
    throw err;
  }

  return { byRole, closeAll };
}

// A fresh page in its own context, not logged in (WJ-04). The guard is installed like the role contexts.
export async function openAnonymousPage({ browser, allowedOrigins, timeoutMs = DEFAULT_TIMEOUT_MS, guards }) {
  const install = guards?.install ?? installGuards;
  const context = await browser.newContext({ ...CONTEXT_OPTIONS });
  try {
    const guard = await install(context, { allowedOrigins });
    const page = await context.newPage();
    return {
      driver: makeDriver(page, { timeoutMs }),
      guard,
      close: async () => {
        try {
          await context.close();
        } catch {
          // ignored: closing is best effort
        }
      },
    };
  } catch (err) {
    try {
      await context.close();
    } catch {
      // ignored
    }
    throw err;
  }
}

// A second page in an existing role context (WJ-05, WJ-06 use the role's cookies and guard).
export async function openFreshPage(entry, timeoutMs = DEFAULT_TIMEOUT_MS) {
  const page = await entry.context.newPage();
  return {
    driver: makeDriver(page, { timeoutMs }),
    close: async () => {
      try {
        await page.close();
      } catch {
        // ignored
      }
    },
  };
}
