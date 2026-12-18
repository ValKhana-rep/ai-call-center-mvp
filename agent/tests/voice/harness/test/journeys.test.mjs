// Hermetic tests for the web-journey suite (S3-8). Fakes only: no browser, no network, no secrets.
// Placeholder values are deliberately not key-shaped, and no address, e-mail or workstation path appears here.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, readFileSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  parseJourneyArgs,
  ConfigError,
  resolveLiveConfig,
  loadJourneyEnv,
  rolesFor,
  BASELINE_TAG,
  SYNTHETIC_TAG,
  OUT_DIR_DEFAULT,
  JOURNEY_IDS,
  ROLES_BY_JOURNEY,
  LIVE_ORDER,
} from "../journeys/config.mjs";
import { makeDriver } from "../journeys/driver.mjs";
import { makeFrappeClient, ReadOnlyViolation } from "../journeys/frappe.mjs";
import { classifyRequest, isBlockedPath } from "../journeys/guards.mjs";
import {
  classifyAppAccess,
  classifyRecordRead,
  findCodeLeaks,
  AccessError,
} from "../journeys/access.mjs";
import { createEvidence, exitFor } from "../journeys/evidence.mjs";
import { replyMarker, tagCreated } from "../journeys/staff-leg.mjs";
import { main } from "../journeys/run-journeys.mjs";
import { makeRedactor } from "../lib/redact.mjs";
import * as wj01 from "../journeys/wj-01.mjs";
import * as wj02 from "../journeys/wj-02.mjs";
import * as wj03 from "../journeys/wj-03.mjs";
import * as wj04 from "../journeys/wj-04.mjs";
import * as wj05 from "../journeys/wj-05.mjs";
import * as wj06 from "../journeys/wj-06.mjs";

const ORIGIN = "https://frappe.example.test";
const SITE = `${ORIGIN}/`;
const INSECURE = "http://wren-site.example.test/";
const RUN_TAG = "acc-ah-protocol-r1-20261218";
const PLACEHOLDER_PASSWORD = "PLACEHOLDER_GUEST_PASSWORD";

function liveEnv(extra = {}) {
  return {
    ACC_JOURNEY_TARGET: "preview",
    ACC_PREVIEW_FRAPPE_URL: ORIGIN,
    ACC_PREVIEW_SITE_URL: SITE,
    ACC_GUEST_A_USER: "placeholder-guest-a",
    ACC_GUEST_A_PASSWORD: PLACEHOLDER_PASSWORD,
    ACC_GUEST_B_USER: "placeholder-guest-b",
    ACC_GUEST_B_PASSWORD: PLACEHOLDER_PASSWORD,
    ACC_STAFF_USER: "placeholder-staff",
    ACC_STAFF_PASSWORD: PLACEHOLDER_PASSWORD,
    ...extra,
  };
}

const tid = (testid) => `[data-testid="${testid}"]`;

// A scripted page. `els` maps a selector to { count, text, attrs, visible, enabled, box }.
function fakePage({ els = {}, body = "", gotoResult = null, evaluate = null, onClick = null } = {}) {
  const page = {
    currentUrl: "about:blank",
    clicks: [],
    routes: [],
    el(selector) {
      return els[selector] ?? { count: 0 };
    },
    getByTestId(testid) {
      return makeLocator(tid(testid));
    },
    locator(selector) {
      return makeLocator(selector);
    },
    async goto(url) {
      const result = gotoResult ? gotoResult(url) : { status: 200, finalUrl: url };
      page.currentUrl = result.finalUrl;
      return { status: () => result.status };
    },
    url() {
      return page.currentUrl;
    },
    async evaluate(fn, arg) {
      return evaluate ? evaluate(fn.toString(), arg) : null;
    },
    async route(pattern) {
      page.routes.push(pattern);
    },
    async innerText() {
      return body;
    },
    async screenshot() {},
    async close() {},
    waitForResponse() {
      return Promise.reject(new Error("timeout"));
    },
  };
  function makeLocator(selector, hasText = null) {
    const entry = () => page.el(selector);
    const locator = {
      first: () => locator,
      filter: (options = {}) => makeLocator(selector, options.hasText ?? null),
      async count() {
        return entry().count ?? 0;
      },
      async waitFor() {
        if (selector === "body" && hasText !== null) {
          if (!body.includes(hasText)) throw new Error("timeout");
          return;
        }
        const e = entry();
        if ((e.count ?? 0) === 0 || e.visible === false) throw new Error("timeout");
        if (hasText !== null && !String(e.text ?? "").includes(hasText)) throw new Error("timeout");
      },
      async click() {
        page.clicks.push(selector);
        if (onClick) onClick(selector);
      },
      async fill() {},
      async press() {},
      async textContent() {
        return entry().text ?? null;
      },
      async getAttribute(name) {
        return entry().attrs?.[name] ?? null;
      },
      async innerText() {
        return body;
      },
      async boundingBox() {
        return entry().box ?? null;
      },
      async isVisible() {
        const e = entry();
        return (e.count ?? 0) > 0 && e.visible !== false;
      },
      async isEnabled() {
        return entry().enabled !== false;
      },
    };
    return locator;
  }
  return page;
}

// A scripted Frappe REST peer: handler({ method, url, opts }) returns { status, body }.
function fakeRequest(handler) {
  const calls = [];
  const make = (method) => async (url, opts = {}) => {
    calls.push({ method, url });
    const reply = await handler({ method, url, opts });
    return {
      status: () => reply.status,
      json: async () => {
        if (reply.body === undefined) throw new Error("no json");
        return reply.body;
      },
    };
  };
  return { calls, get: make("GET"), post: make("POST"), put: make("PUT"), delete: make("DELETE") };
}

function fakeGuard({ blocked = 0, blockedPaths = [], wrenPosts = 0 } = {}) {
  const counts = { blocked, external: 0, wrenPosts };
  return {
    counts,
    blockedPaths,
    assertNoCallAttempt(since = 0) {
      if (counts.blocked > since) throw new Error("call_attempt");
    },
  };
}

function fakeEvidence() {
  const steps = [];
  return {
    steps,
    step(journey, name, ok, detail) {
      steps.push({ journey, name, ok, detail });
    },
    async shot() {},
  };
}

function roleEntry({ page, request = fakeRequest(() => ({ status: 403, body: {} })), guard = fakeGuard(), origin = ORIGIN, readOnly = false }) {
  return {
    context: { request, newPage: async () => page },
    page,
    driver: makeDriver(page, { timeoutMs: 50 }),
    frappe: makeFrappeClient(request, origin, { readOnly }),
    guard,
  };
}

function makeCtx(byRole, extra = {}) {
  return {
    byRole,
    cfg: { siteUrl: SITE, frappeOrigin: ORIGIN, insecureSiteUrl: null, runTag: RUN_TAG, ...extra.cfg },
    evidence: fakeEvidence(),
    timeoutMs: 50,
    openAnonymous: extra.openAnonymous,
  };
}

test("parseJourneyArgs defaults to offline with all six journeys", () => {
  const args = parseJourneyArgs([]);
  assert.equal(args.mode, "offline");
  assert.deepEqual(args.journeys, [...JOURNEY_IDS]);
  assert.equal(args.runTag, null);
  assert.equal(args.outDir, OUT_DIR_DEFAULT);
});

test("parseJourneyArgs refuses --live without --run-tag", () => {
  assert.throws(() => parseJourneyArgs(["--live"]), (err) => err instanceof ConfigError && err.code === "run_tag_required");
});

test("parseJourneyArgs refuses a run tag that is the baseline or synthetic tag", () => {
  for (const tag of [BASELINE_TAG, SYNTHETIC_TAG]) {
    assert.throws(() => parseJourneyArgs(["--live", "--run-tag", tag]), (err) => err.code === "run_tag_invalid");
  }
  assert.throws(() => parseJourneyArgs(["--run-tag", "acc-ah-protocol-rX-20261218"]), (err) => err.code === "run_tag_invalid");
  assert.equal(parseJourneyArgs(["--live", "--run-tag", RUN_TAG]).runTag, RUN_TAG);
});

test("parseJourneyArgs refuses unknown and duplicate journeys", () => {
  assert.throws(() => parseJourneyArgs(["--frobnicate"]), (err) => err.code === "unknown_flag");
  assert.throws(() => parseJourneyArgs(["--journeys", "WJ-09"]), (err) => err.code === "unknown_journey");
  assert.throws(() => parseJourneyArgs(["--journeys", "WJ-01,WJ-01"]), (err) => err.code === "duplicate_journey");
  assert.throws(() => parseJourneyArgs(["--offline", "--live"]), (err) => err.code === "mode_conflict");
});

test("ConfigError messages never contain the offending value", () => {
  assert.throws(
    () => parseJourneyArgs(["--run-tag", "SECRETISH-VALUE-123"]),
    (err) => {
      assert.equal(err.code, "run_tag_invalid");
      assert.equal(err.message.includes("SECRETISH"), false);
      assert.equal(err.message.includes("VALUE-123"), false);
      return true;
    },
  );
});

test("resolveLiveConfig refuses a target other than preview", () => {
  assert.throws(
    () => resolveLiveConfig(liveEnv({ ACC_JOURNEY_TARGET: "production" }), ["WJ-01"]),
    (err) => err.code === "target_not_preview",
  );
});

test("resolveLiveConfig refuses URLs with credentials, query or hash, and a site origin that differs from Frappe", () => {
  const withCreds = new URL(ORIGIN);
  withCreds.username = "placeholder-user";
  withCreds.password = "placeholder-pass";
  assert.throws(
    () => resolveLiveConfig(liveEnv({ ACC_PREVIEW_FRAPPE_URL: withCreds.toString() }), ["WJ-01"]),
    (err) => err.code === "url_invalid" && err.message.includes("ACC_PREVIEW_FRAPPE_URL") && !err.message.includes("placeholder"),
  );
  assert.throws(() => resolveLiveConfig(liveEnv({ ACC_PREVIEW_SITE_URL: `${SITE}?x=1` }), ["WJ-01"]), (err) => err.code === "url_invalid");
  assert.throws(() => resolveLiveConfig(liveEnv({ ACC_PREVIEW_SITE_URL: `${SITE}#frag` }), ["WJ-01"]), (err) => err.code === "url_invalid");
  assert.throws(() => resolveLiveConfig(liveEnv({ ACC_PREVIEW_SITE_URL: "ftp://frappe.example.test/" }), ["WJ-01"]), (err) => err.code === "url_invalid");
  assert.throws(
    () => resolveLiveConfig(liveEnv({ ACC_PREVIEW_SITE_URL: "https://elsewhere.example.test/" }), ["WJ-01"]),
    (err) => err.code === "site_origin_mismatch" && !err.message.includes("elsewhere"),
  );
});

test("resolveLiveConfig refuses an https or localhost insecure URL", () => {
  assert.throws(
    () => resolveLiveConfig(liveEnv({ ACC_PREVIEW_SITE_URL_INSECURE: "https://wren-site.example.test/" }), ["WJ-05"]),
    (err) => err.code === "insecure_url_invalid",
  );
  assert.throws(
    () => resolveLiveConfig(liveEnv({ ACC_PREVIEW_SITE_URL_INSECURE: "http://localhost:8080/" }), ["WJ-05"]),
    (err) => err.code === "insecure_url_invalid",
  );
  const ok = resolveLiveConfig(liveEnv({ ACC_PREVIEW_SITE_URL_INSECURE: INSECURE }), ["WJ-05"]);
  assert.equal(ok.insecureSiteUrl, INSECURE);
});

test("resolveLiveConfig requires credentials only for the selected journeys' roles", () => {
  const env = liveEnv();
  delete env.ACC_GUEST_B_USER;
  delete env.ACC_GUEST_B_PASSWORD;
  delete env.ACC_STAFF_USER;
  delete env.ACC_STAFF_PASSWORD;
  const cfg = resolveLiveConfig(env, ["WJ-04"]);
  assert.deepEqual(Object.keys(cfg.creds), ["guestA"]);
  assert.deepEqual(rolesFor(["WJ-04"]), ["guestA"]);
  assert.throws(
    () => resolveLiveConfig(env, ["WJ-01"]),
    (err) => err.code === "missing_env" && err.message.includes("ACC_STAFF_USER") && !err.message.includes(PLACEHOLDER_PASSWORD),
  );
  const loaded = loadJourneyEnv(null, liveEnv());
  assert.equal(loaded.ACC_STAFF_USER, "placeholder-staff");
});

test("classifyRequest blocks call-token, request_grant, join_config and the worker path", () => {
  const allowed = new Set([ORIGIN]);
  const urls = [
    `${ORIGIN}/azure-haven/api/call-token?room=x`,
    `${ORIGIN}/api/method/ai_call_center.api.handoff.request_grant`,
    `${ORIGIN}/api/method/ai_call_center.api.call_panel.join_config`,
    `${ORIGIN}/acc-worker/start`,
  ];
  for (const url of urls) {
    assert.equal(classifyRequest(url, "POST", allowed), "blocked", url);
    assert.equal(classifyRequest(url, "GET", allowed), "blocked", url);
  }
  assert.equal(isBlockedPath("/azure-haven/api/call-token"), true);
  assert.equal(isBlockedPath("/azure-haven/api/wren"), false);
});

test("classifyRequest counts a POST to the Wren API and passes a GET", () => {
  const allowed = new Set([ORIGIN]);
  assert.equal(classifyRequest(`${ORIGIN}/azure-haven/api/wren`, "POST", allowed), "wren_post");
  assert.equal(classifyRequest(`${ORIGIN}/azure-haven/api/wren`, "GET", allowed), "pass");
});

test("classifyRequest marks other origins as external and passes data: URLs", () => {
  const allowed = new Set([ORIGIN]);
  assert.equal(classifyRequest("data:text/plain,hello", "GET", allowed), "pass");
  assert.equal(classifyRequest("https://other.example.test/x", "GET", allowed), "external");
});

test("classifyAppAccess treats a redirect to /login or /me as refused and a 5xx as an error", () => {
  assert.equal(classifyAppAccess({ status: 200, finalUrl: `${ORIGIN}/login`, appPath: "/app" }), "refused");
  assert.equal(classifyAppAccess({ status: 200, finalUrl: `${ORIGIN}/me`, appPath: "/app" }), "refused");
  assert.equal(classifyAppAccess({ status: 200, finalUrl: `${ORIGIN}/app/hd-ticket`, appPath: "/app" }), "allowed");
  assert.throws(() => classifyAppAccess({ status: 500, finalUrl: ORIGIN, appPath: "/app" }), (err) => err instanceof AccessError && err.code === "server_error");
});

test("classifyRecordRead maps 403/404 to refused, [] to empty, rows to visible", () => {
  assert.equal(classifyRecordRead({ status: 403, rows: [] }), "refused");
  assert.equal(classifyRecordRead({ status: 404, rows: [] }), "refused");
  assert.equal(classifyRecordRead({ status: 200, rows: [] }), "empty");
  assert.equal(classifyRecordRead({ status: 200, rows: [{ name: "x" }] }), "visible");
});

test("findCodeLeaks flags a six-digit value and an otp key but returns no values", () => {
  const reasons = findCodeLeaks({
    storage: { local: { otp_cache: "x" }, session: { a: "482910" } },
    chatText: "Your code is 482910",
  });
  assert.ok(reasons.includes("storage_key:local"));
  assert.ok(reasons.includes("code_shape:storage_session"));
  assert.ok(reasons.includes("code_shape:chat"));
  for (const reason of reasons) assert.equal(/\d/.test(reason), false, reason);
  assert.equal(JSON.stringify(reasons).includes("482910"), false);
});

test("findCodeLeaks ignores dates and phone numbers", () => {
  const reasons = findCodeLeaks({
    storage: { local: { stamp: "20261218" }, session: {} },
    chatText: "Call 8768995492 on 20261218",
  });
  assert.deepEqual(reasons, []);
});

test("replyMarker is unique per journey and run tag and holds no @", () => {
  const a = replyMarker("WJ-01", RUN_TAG);
  const b = replyMarker("WJ-02", RUN_TAG);
  const c = replyMarker("WJ-01", "acc-ah-protocol-r2-20261219");
  assert.notEqual(a, b);
  assert.notEqual(a, c);
  assert.equal(a.includes("@"), false);
});

test("tagCreated never writes the baseline tag", async () => {
  const calls = [];
  const staff = {
    addTag: async (doctype, name, tag) => {
      calls.push(tag);
      return { status: 200 };
    },
  };
  const result = await tagCreated(staff, "HD-T-1", RUN_TAG);
  assert.deepEqual(calls, [SYNTHETIC_TAG, RUN_TAG]);
  assert.equal(calls.includes(BASELINE_TAG), false);
  assert.equal(result.ok, true);
});

test("read-only frappe client throws before sending a POST", async () => {
  const request = fakeRequest(() => ({ status: 200, body: {} }));
  const client = makeFrappeClient(request, ORIGIN, { readOnly: true });
  await assert.rejects(client.setValue("HD Ticket", "HD-T-1", { status: "Open" }), (err) => err instanceof ReadOnlyViolation);
  assert.equal(request.calls.length, 0);
});

// A site where guest A is refused on everything and guest B owns one ticket.
function isolatedSite({ guestAReadsB = false, guestBTickets = [{ name: "HD-TICKET-B1", subject: "Synthetic subject B" }] } = {}) {
  const requestB = fakeRequest(({ url }) => {
    if (url.includes("/api/resource/HD%20Ticket?")) return { status: 200, body: { data: guestBTickets } };
    return { status: 403, body: {} };
  });
  const requestA = fakeRequest(({ url }) => {
    if (guestAReadsB && url.includes("/api/resource/HD%20Ticket/HD-TICKET-B1")) {
      return { status: 200, body: { data: { name: "HD-TICKET-B1", subject: "Synthetic subject B" } } };
    }
    return { status: 403, body: {} };
  });
  const pageA = fakePage({
    body: "My tickets",
    gotoResult: (url) => (url.includes("/help/my-tickets/") ? { status: 200, finalUrl: url } : { status: 403, finalUrl: url }),
  });
  const pageB = fakePage({ body: "My tickets" });
  return {
    byRole: {
      guestA: roleEntry({ page: pageA, request: requestA, guard: fakeGuard() }),
      guestB: roleEntry({ page: pageB, request: requestB, guard: fakeGuard() }),
    },
  };
}

test("WJ-03 passes against a fake site that refuses every cross-guest read", async () => {
  const site = isolatedSite();
  const result = await wj03.run(makeCtx(site.byRole));
  assert.equal(result.status, "PASS", result.reason);
});

test("WJ-03 fails when guest A can read guest B's ticket", async () => {
  const site = isolatedSite({ guestAReadsB: true });
  const result = await wj03.run(makeCtx(site.byRole));
  assert.equal(result.status, "FAIL");
  assert.equal(result.reason, "fwd-doc_refused");
});

test("WJ-03 is BLOCKED when guest B has no ticket", async () => {
  const site = isolatedSite({ guestBTickets: [] });
  const result = await wj03.run(makeCtx(site.byRole));
  assert.equal(result.status, "BLOCKED");
  assert.equal(result.reason, "guest_b_has_no_ticket");
});

// A fake insecure page for WJ-05: the chip shows, the error copy shows, a phone link exists, and the secure-context check is false.
function insecurePage({ errorText = "Calling needs a secure connection. Please phone the front desk." } = {}) {
  return fakePage({
    els: {
      [tid("wren-call-start")]: { count: 1, visible: true },
      [tid("wren-call-error")]: { count: 1, text: errorText, visible: true },
      'a[href^="tel:"]': { count: 1 },
    },
    evaluate: (source) => {
      if (source.includes("isSecureContext")) return false;
      if (source.includes("localStorage")) return { storage: { local: {}, session: {} }, chatText: "" };
      return null;
    },
  });
}

function wj05Ctx({ page, guard = fakeGuard() }) {
  const entry = roleEntry({ page, guard });
  return makeCtx({ guestA: entry }, { cfg: { insecureSiteUrl: INSECURE } });
}

test("WJ-05 passes on an insecure fake page with an error, no token request and a tel link", async () => {
  const ctx = wj05Ctx({ page: insecurePage() });
  const result = await wj05.run(ctx);
  assert.equal(result.status, "PASS", result.reason);
  assert.equal(result.variants.insecure.copy_mentions_phone, true);
});

test("WJ-05 fails when the call-token path was attempted", async () => {
  const guard = fakeGuard();
  const pageWithAttempt = fakePage({
    els: {
      [tid("wren-call-start")]: { count: 1, visible: true },
      [tid("wren-call-error")]: { count: 1, text: "Please phone the front desk.", visible: true },
      'a[href^="tel:"]': { count: 1 },
    },
    evaluate: (source) => (source.includes("isSecureContext") ? false : null),
    onClick: () => {
      guard.counts.blocked += 1;
      guard.blockedPaths.push("/azure-haven/api/call-token");
    },
  });
  const result = await wj05.run(wj05Ctx({ page: pageWithAttempt, guard }));
  assert.equal(result.status, "FAIL");
  assert.equal(result.reason, "call_attempt");
});

test("WJ-05 marks mic_denied NOT_REACHABLE", async () => {
  const result = await wj05.run(wj05Ctx({ page: insecurePage() }));
  assert.equal(result.variants.mic_denied.status, "NOT_REACHABLE");
  assert.equal(result.variants.mic_denied.reason, "token_before_mic");
});

test("WJ-06 is BLOCKED while the Flow selectors are null", async () => {
  const staff = roleEntry({ page: fakePage(), request: fakeRequest(() => ({ status: 200, body: { data: [] } })) });
  const result = await wj06.run(makeCtx({ staff }));
  assert.equal(result.status, "BLOCKED");
  assert.equal(result.reason, "flow_selector_pending");
});

test("WJ-01 is BLOCKED when the reserve submit button is absent", async () => {
  const guestA = roleEntry({ page: fakePage() });
  const staff = roleEntry({ page: fakePage() });
  const result = await wj01.run(makeCtx({ guestA, staff }));
  assert.equal(result.status, "BLOCKED");
  assert.equal(result.reason, "s3_9_not_deployed");
});

test("WJ-02 fails when the ticket is not routed to Front Desk", async () => {
  const guestRequest = fakeRequest(({ url }) => {
    if (url.includes("hd_ticket.api.new")) return { status: 200, body: { message: { name: "HD-T-2" } } };
    return { status: 403, body: {} };
  });
  const staffRequest = fakeRequest(({ url }) => {
    if (url.includes("add_tag")) return { status: 200, body: { message: "ok" } };
    if (url.includes("/HD-T-2")) {
      return { status: 200, body: { data: { agent_group: "Tier Two", status: "Open", ticket_type: "Complaint" } } };
    }
    return { status: 403, body: {} };
  });
  const guestA = roleEntry({ page: fakePage(), request: guestRequest });
  const staff = roleEntry({ page: fakePage(), request: staffRequest });
  const result = await wj02.run(makeCtx({ guestA, staff }));
  assert.equal(result.status, "FAIL");
  assert.equal(result.reason, "not_routed");
});

test("exitFor returns 1 on any FAIL, 5 when a required journey is BLOCKED, 0 otherwise", () => {
  assert.equal(exitFor([{ id: "WJ-01", status: "FAIL" }]), 1);
  assert.equal(exitFor([{ id: "WJ-01", status: "BLOCKED" }]), 5);
  assert.equal(exitFor([{ id: "WJ-06", status: "BLOCKED" }]), 0);
  assert.equal(exitFor([{ id: "WJ-01", status: "PASS" }, { id: "WJ-06", status: "FAIL" }]), 1);
  assert.equal(exitFor([{ id: "WJ-02", status: "PASS" }]), 0);
});

test("evidence.finalize deletes a leaking file and writes only the refusal report", () => {
  const dir = mkdtempSync(join(tmpdir(), "wj-evidence-"));
  writeFileSync(join(dir, "leak.txt"), "value PLACEHOLDER_SECRET_VALUE here");
  const redactor = makeRedactor(["PLACEHOLDER_SECRET_VALUE"]);
  const evidence = createEvidence({ runDir: dir, redactor, log: () => {} });
  const fin = evidence.finalize([]);
  assert.equal(fin.exit, 3);
  assert.equal(existsSync(join(dir, "leak.txt")), false);
  const report = JSON.parse(readFileSync(join(dir, "report.json"), "utf8"));
  assert.equal(report.status, "REFUSED_LEAK");
  assert.equal(report.results, undefined);
});

test("main --offline prints the plan and launches no browser", async () => {
  const lines = [];
  let launched = false;
  const code = await main(["--offline"], {
    env: {},
    log: (line) => lines.push(line),
    errLog: (line) => lines.push(line),
    launch: async () => {
      launched = true;
      throw new Error("must not launch");
    },
  });
  assert.equal(code, 0);
  assert.equal(launched, false);
  const plan = JSON.parse(lines.join("\n"));
  assert.equal(plan.journeys.length, 6);
  assert.equal(plan.budgets.calls, 0);
  assert.equal(plan.mode, "offline");
});

test("main refuses when DEBUG is set", async () => {
  const errors = [];
  let launched = false;
  const code = await main(["--offline"], {
    env: { DEBUG: "1" },
    log: () => {},
    errLog: (line) => errors.push(line),
    launch: async () => {
      launched = true;
      throw new Error("must not launch");
    },
  });
  assert.equal(code, 2);
  assert.equal(launched, false);
  assert.ok(errors[0].startsWith("refused:"));
});

test("the live order puts WJ-03 first and WJ-06 last", () => {
  assert.equal(LIVE_ORDER[0], "WJ-03");
  assert.equal(LIVE_ORDER[LIVE_ORDER.length - 1], "WJ-06");
});

test("journey role exports match the config table", () => {
  const modules = { "WJ-01": wj01, "WJ-02": wj02, "WJ-03": wj03, "WJ-04": wj04, "WJ-05": wj05, "WJ-06": wj06 };
  for (const id of JOURNEY_IDS) {
    assert.deepEqual([...modules[id].roles], [...ROLES_BY_JOURNEY[id]], id);
    assert.equal(modules[id].id, id);
  }
});
