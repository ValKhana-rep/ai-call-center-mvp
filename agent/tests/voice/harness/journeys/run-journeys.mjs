// CLI for the web-journey suite (S3-8). Default is --offline: a plan-only dry run that prints JSON and exits 0.
// --live needs ACC_JOURNEY_TARGET=preview, a round run tag and credentials from named environment variables.
// Run as: node journeys/run-journeys.mjs [--offline | --live --run-tag <tag>] [--journeys WJ-01,WJ-03] [--env-file <path>] [--out <dir>]
import { mkdirSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { debugRefusal } from "../lib/guard.mjs";
import { makeRedactor } from "../lib/redact.mjs";
import { LEAK_REFUSAL_EXIT } from "../lib/exit.mjs";
import {
  parseJourneyArgs,
  ConfigError,
  rolesFor,
  resolveLiveConfig,
  loadJourneyEnv,
  ROLE_KEYS,
  ROLES_BY_JOURNEY,
  REQUIRED_JOURNEYS,
  LIVE_ORDER,
  MAX_LIVE_WREN_POSTS,
  DEFAULT_TIMEOUT_MS,
} from "./config.mjs";
import { FLOW_PANEL } from "./flow-panel.mjs";
import { openRoleContexts, openAnonymousPage, RoleLoginError } from "./contexts.mjs";
import { createWrenBudget } from "./guards.mjs";
import { createEvidence } from "./evidence.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));

const JOURNEY_MODULES = Object.freeze({
  "WJ-01": "./wj-01.mjs",
  "WJ-02": "./wj-02.mjs",
  "WJ-03": "./wj-03.mjs",
  "WJ-04": "./wj-04.mjs",
  "WJ-05": "./wj-05.mjs",
  "WJ-06": "./wj-06.mjs",
});

export function planFor(args) {
  const roles = rolesFor(args.journeys);
  return {
    mode: "offline",
    journeys: args.journeys.map((id) => ({
      id,
      required: REQUIRED_JOURNEYS.includes(id),
      roles: [...ROLES_BY_JOURNEY[id]],
    })),
    order: LIVE_ORDER.filter((id) => args.journeys.includes(id)),
    env_keys_needed: ["ACC_JOURNEY_TARGET", "ACC_PREVIEW_FRAPPE_URL", "ACC_PREVIEW_SITE_URL", ...roles.flatMap((role) => ROLE_KEYS[role])],
    env_keys_optional: ["ACC_PREVIEW_SITE_URL_INSECURE"],
    budgets: { live_wren_posts: MAX_LIVE_WREN_POSTS, calls: 0 },
    flow_panel_ready: Boolean(FLOW_PANEL.opener && FLOW_PANEL.root && FLOW_PANEL.input),
  };
}

async function defaultLaunch(options) {
  const { chromium } = await import("playwright-core");
  return chromium.launch(options);
}

function summarizeGuards(byRole) {
  return Object.fromEntries(
    Object.entries(byRole).map(([role, entry]) => [
      role,
      { blocked: entry.guard.counts.blocked, external: entry.guard.counts.external, wren_posts: entry.guard.counts.wrenPosts },
    ]),
  );
}

async function runLive(args, { env, log, errLog, launch }) {
  let loaded;
  try {
    loaded = loadJourneyEnv(args.envFile, env);
  } catch {
    errLog("refused: env_file_unreadable");
    return 2;
  }
  let cfg;
  try {
    cfg = resolveLiveConfig(loaded, args.journeys);
  } catch (err) {
    if (err instanceof ConfigError) {
      errLog(err.message);
      return 2;
    }
    throw err;
  }

  const stamp = new Date().toISOString().replace(/\.\d+Z$/, "Z").replace(/[-:]/g, "");
  const runDir = join(args.outDir, `${args.runTag}-${stamp}`);
  mkdirSync(runDir, { recursive: true });

  const redactor = makeRedactor(
    Object.values(loaded).filter((value) => typeof value === "string"),
    { hidePaths: [runDir, args.outDir, args.envFile, HERE].filter(Boolean) },
  );
  const evidence = createEvidence({ runDir, redactor, log });

  const allowedOrigins = new Set([cfg.frappeOrigin]);
  if (cfg.insecureSiteUrl) allowedOrigins.add(new URL(cfg.insecureSiteUrl).origin);

  const browser = await launch({ headless: true, executablePath: args.chrome });
  let contexts = null;
  const results = [];
  let exitCode = 1;
  try {
    contexts = await openRoleContexts(browser, rolesFor(args.journeys), {
      frappeOrigin: cfg.frappeOrigin,
      allowedOrigins,
      creds: cfg.creds,
      timeoutMs: DEFAULT_TIMEOUT_MS,
    });
    const ctx = {
      byRole: contexts.byRole,
      cfg: { siteUrl: cfg.siteUrl, frappeOrigin: cfg.frappeOrigin, insecureSiteUrl: cfg.insecureSiteUrl, runTag: args.runTag },
      evidence,
      timeoutMs: DEFAULT_TIMEOUT_MS,
      openAnonymous: () => openAnonymousPage({ browser, allowedOrigins, timeoutMs: DEFAULT_TIMEOUT_MS }),
    };
    for (const id of LIVE_ORDER.filter((journey) => args.journeys.includes(journey))) {
      const journey = await import(JOURNEY_MODULES[id]);
      results.push(await journey.run(ctx));
    }

    const budget = createWrenBudget().check(Object.values(contexts.byRole).map((entry) => entry.guard));
    if (!budget.ok) {
      evidence.step("RUN", "wren_budget_exceeded", false, { used: budget.used, limit: budget.limit });
      for (const result of results) {
        // Only WJ-01 posts to the website chat, so the overrun is that journey's failure.
        if (result.id === "WJ-01") {
          result.status = "FAIL";
          result.reason = "wren_budget_exceeded";
        }
      }
    }

    const fin = evidence.finalize(results, {
      run_tag: args.runTag,
      mode: "live",
      budgets: { live_wren_posts: MAX_LIVE_WREN_POSTS, wren_posts_used: budget.used, calls: 0 },
      guards: summarizeGuards(contexts.byRole),
    });
    exitCode = fin.exit;
    if (fin.exit === LEAK_REFUSAL_EXIT) errLog("refused: leak check removed run files; the report was replaced by a refusal");
  } catch (err) {
    if (err instanceof RoleLoginError) {
      errLog(`refused: login_failed (${err.role})`);
      exitCode = 2;
    } else {
      errLog(`run aborted (${typeof err?.name === "string" ? err.name : "Error"})`);
    }
  } finally {
    if (contexts) await contexts.closeAll();
    await browser.close().catch(() => {});
  }

  for (const result of results) {
    log(`${result.id} ${result.status}${result.reason ? ` ${result.reason}` : ""}`);
  }
  return exitCode;
}

// Returns the process exit code. `deps` lets the tests run the offline and refusal paths without a browser.
export async function main(argv = process.argv.slice(2), deps = {}) {
  const env = deps.env ?? process.env;
  const log = deps.log ?? ((line) => console.log(line));
  const errLog = deps.errLog ?? ((line) => console.error(line));
  const launch = deps.launch ?? defaultLaunch;

  const refusal = debugRefusal(env);
  if (refusal) {
    errLog(`refused: ${refusal}`);
    return 2;
  }

  let args;
  try {
    args = parseJourneyArgs(argv, env);
  } catch (err) {
    if (err instanceof ConfigError) {
      errLog(err.message);
      return 2;
    }
    throw err;
  }

  if (args.mode === "offline") {
    log(JSON.stringify(planFor(args), null, 2));
    return 0;
  }
  return runLive(args, { env, log, errLog, launch });
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().then((code) => {
    process.exitCode = code;
  });
}
