#!/usr/bin/env node
// Secure-context and microphone check for the Hub HTTPS origin (D-01, W1).
//
//   node deploy/hub-https/secure-context.mjs <url> [--allow-http]
//
// Opens the FULL url (path included) in headless Chromium (playwright-core). The route gate runs first: the
// response must be 2xx (a 404 or a redirect fails), and the page must still be at the same URL afterwards (a
// login redirect fails). Only then are window.isSecureContext and getUserMedia({ audio: true }) checked, with
// Chromium's fake-device flags. Exits 0 only if the route and both browser checks succeed.
// check.sh runs it once for the Preview Desk URL and once for the connected website URL.
// Prints one JSON line of booleans and fixed codes. It never prints the URL, page content, or error
// messages (only the error name, from a fixed set).
//
// Prerequisite: Chromium. Run `npm install` and `npx playwright-core install chromium` in deploy/hub-https/, or
// set CHROMIUM_EXECUTABLE_PATH to an existing Chromium binary.
//
// Usage errors exit 2. A failed check exits 1.

import { pathToFileURL } from "node:url";

export class UsageError extends Error {}

// Parses argv (without node and script path). Returns { url, origin, allowHttp } or throws UsageError.
// url keeps the path (fragment dropped); origin is used only for the microphone permission grant.
export function parseArgs(argv) {
  const positional = [];
  let allowHttp = false;
  for (const arg of argv) {
    if (arg === "--allow-http") {
      allowHttp = true;
    } else if (arg.startsWith("--")) {
      throw new UsageError("unknown option");
    } else {
      positional.push(arg);
    }
  }
  if (positional.length !== 1) {
    throw new UsageError("expected exactly one origin argument");
  }
  let url;
  try {
    url = new URL(positional[0]);
  } catch {
    throw new UsageError("origin is not a valid URL");
  }
  if (url.protocol !== "https:" && !(allowHttp && url.protocol === "http:")) {
    throw new UsageError("origin must use https");
  }
  if (url.username || url.password) {
    throw new UsageError("url must not carry credentials");
  }
  url.hash = "";
  return { url: url.href, origin: url.origin, allowHttp };
}

const FAKE_MEDIA_ARGS = [
  "--use-fake-ui-for-media-stream",
  "--use-fake-device-for-media-stream",
];

// routeMatches: true only for a 2xx response (so never a 404, a 3xx or an auth error) whose final URL is exactly
// the expected URL (so a redirect to a login page, or any other path, is refused).
export function routeMatches({ expectedUrl, status, finalUrl }) {
  return Number.isInteger(status) && status >= 200 && status <= 299 && finalUrl === expectedUrl;
}

// runCheck(url, { chromiumPath, chromium }): `chromium` may be injected (tests); by default playwright-core is loaded.
export async function runCheck(url, { chromiumPath, chromium: injected } = {}) {
  const chromium = injected || (await import("playwright-core")).chromium;
  const browser = await chromium.launch({
    headless: true,
    args: FAKE_MEDIA_ARGS,
    executablePath: chromiumPath || undefined,
  });
  try {
    const context = await browser.newContext();
    await context.grantPermissions(["microphone"], { origin: new URL(url).origin });
    const page = await context.newPage();
    const response = await page.goto(url, { waitUntil: "domcontentloaded", timeout: 30000 });
    const status = response ? response.status() : 0;
    // The route gate runs BEFORE the secure-context and microphone checks.
    if (!routeMatches({ expectedUrl: url, status, finalUrl: page.url() })) {
      return { routeOk: false, isSecureContext: false, getUserMedia: false, errorName: "" };
    }
    const result = await page.evaluate(async () => {
      const isSecureContext = window.isSecureContext === true;
      let getUserMedia = false;
      let errorName = "";
      try {
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        getUserMedia = stream.getAudioTracks().length > 0;
        stream.getTracks().forEach((t) => t.stop());
      } catch (err) {
        errorName = String((err && err.name) || "UnknownError").slice(0, 40);
      }
      return { isSecureContext, getUserMedia, errorName };
    });
    return { routeOk: true, ...result };
  } finally {
    await browser.close();
  }
}

async function main() {
  let parsed;
  try {
    parsed = parseArgs(process.argv.slice(2));
  } catch (err) {
    if (err instanceof UsageError) {
      process.stderr.write(`secure-context: ${err.message}\n`);
      process.stderr.write("usage: node secure-context.mjs <url> [--allow-http]\n");
      return 2;
    }
    throw err;
  }
  let result;
  try {
    result = await runCheck(parsed.url, { chromiumPath: process.env.CHROMIUM_EXECUTABLE_PATH });
  } catch {
    console.log(JSON.stringify({ ok: false, routeOk: false, isSecureContext: false, getUserMedia: false, error: "browser-launch-or-navigation" }));
    return 1;
  }
  const ok = result.routeOk === true && result.isSecureContext === true && result.getUserMedia === true;
  const line = {
    ok,
    routeOk: result.routeOk === true,
    isSecureContext: result.isSecureContext,
    getUserMedia: result.getUserMedia,
  };
  if (result.errorName) line.getUserMediaError = result.errorName;
  console.log(JSON.stringify(line));
  return ok ? 0 : 1;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().then((code) => {
    process.exitCode = code;
  });
}
