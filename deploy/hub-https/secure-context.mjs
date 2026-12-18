#!/usr/bin/env node
// Secure-context and microphone check for the Hub HTTPS origin (D-01, W1).
//
//   node deploy/hub-https/secure-context.mjs <url> [--allow-http]
//
// Opens the FULL url (path included) in headless Chromium (playwright-core), asserts window.isSecureContext,
// and calls getUserMedia({ audio: true }) with Chromium's fake-device flags. Exits 0 only if both succeed.
// check.sh runs it once for the Preview Desk URL and once for the connected website URL.
// Prints one JSON line of booleans and fixed codes. It never prints the URL, page content, or error
// messages (only the error name, from a fixed set).
//
// Usage errors exit 2. A failed check exits 1. CHROMIUM_EXECUTABLE_PATH may name a Chromium binary.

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

export async function runCheck(url, { chromiumPath } = {}) {
  const { chromium } = await import("playwright-core");
  const browser = await chromium.launch({
    headless: true,
    args: FAKE_MEDIA_ARGS,
    executablePath: chromiumPath || undefined,
  });
  try {
    const context = await browser.newContext();
    await context.grantPermissions(["microphone"], { origin: new URL(url).origin });
    const page = await context.newPage();
    await page.goto(url, { waitUntil: "domcontentloaded", timeout: 30000 });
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
    return result;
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
    console.log(JSON.stringify({ ok: false, isSecureContext: false, getUserMedia: false, error: "browser-launch-or-navigation" }));
    return 1;
  }
  const ok = result.isSecureContext === true && result.getUserMedia === true;
  const line = {
    ok,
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
