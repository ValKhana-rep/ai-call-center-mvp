// Staff context for the AH protocol (S2-8, section 5, D-05). A second browser context logs in through the native Frappe
// login, finds the one live ticket in the native list, claims it, and drives Hold, Resume, Return to AI and Hang up.
// Credentials and the login body are never read into a log, a file or a verdict.
import { createPanelMonitor, DESK, probe, tid } from "./panels.mjs";

const LIST_PATH = "/app/hd-ticket?acc_call_live=1&agent_group=Front%20Desk";
const ROW_SELECTOR = '.list-row-container a[data-doctype="HD Ticket"][data-name]';
const JOIN_OPS = new Set(["join", "hold", "resume", "return_to_ai", "hang_up"]);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// Creates the staff context. The microphone is granted for the Desk origin only, the init scripts and the network
// policy are the guest's, and the native login sets the session cookie in the context. Refuses before any reservation.
export async function openStaffContext({ browser, deskOrigin, user, password, initScripts, applyPolicy, log, timezoneId = "America/Jamaica" }) {
  const context = await browser.newContext({
    permissions: ["microphone"], timezoneId, locale: "en-US", serviceWorkers: "block", viewport: { width: 1280, height: 900 },
  });
  await context.grantPermissions(["microphone"], { origin: deskOrigin });
  for (const script of initScripts) await context.addInitScript({ content: script });
  await applyPolicy(context);
  // A redirect is not followed: the login body is sent once, to this origin only, and a 3xx answer is refused below.
  const login = await context.request.post(`${deskOrigin}/api/method/login`, {
    form: { usr: user, pwd: password }, maxRedirects: 0,
  });
  const ok = login.status() === 200; // the body is never read or logged
  log.event("staff_login", { ok });
  if (!ok) {
    await context.close().catch(() => {});
    throw new Error("staff login failed");
  }
  const page = await context.newPage();
  page.setDefaultTimeout(10000);
  await page.goto(`${deskOrigin}/app`, { waitUntil: "domcontentloaded", timeout: 30000 });
  if (!new URL(page.url()).pathname.startsWith("/app")) {
    await context.close().catch(() => {});
    throw new Error("staff login failed");
  }
  return { context, page, monitor: null, ticket: null };
}

// Opens the one live ticket from the native list (section 5.3). More than one live ticket is refused.
export async function staffOpenTicket(staff, { deskOrigin, timeoutMs, log }) {
  const { page } = staff;
  const until = Date.now() + timeoutMs;
  let name = null;
  while (Date.now() < until) {
    await page.goto(`${deskOrigin}${LIST_PATH}`, { waitUntil: "domcontentloaded", timeout: 30000 });
    const names = await page.$$eval(ROW_SELECTOR, (els) => els.map((e) => e.getAttribute("data-name")));
    const distinct = [...new Set(names.filter((n) => typeof n === "string" && n !== ""))];
    if (distinct.length > 1) throw new Error("more than one live ticket");
    if (distinct.length === 1) { name = distinct[0]; break; }
    await sleep(2000);
  }
  if (name === null) throw new Error(`no live ticket within ${Math.round(timeoutMs / 1000)}s`);
  await page.goto(`${deskOrigin}/app/hd-ticket/${encodeURIComponent(name)}`, { waitUntil: "domcontentloaded", timeout: 30000 });
  await page.locator(tid(DESK.panel)).waitFor({ state: "visible", timeout: 15000 });
  staff.ticket = name;
  log.event("staff_ticket_opened", { ticket: name });
  staff.monitor = createPanelMonitor({ page, kind: "desk", role: "staff", log });
  return name;
}

// Waits for the first staff history entry at or after the staff cursor that matches `want`, then moves the cursor to it.
async function waitStaff(staff, cursors, want, timeoutS, waitFor, label) {
  let index = -1;
  await waitFor(async () => {
    const history = await staff.monitor.history(0);
    for (let i = cursors.staff; i < history.length; i++) {
      if (Object.entries(want).every(([k, v]) => history[i][k] === v)) { index = i; return true; }
    }
    return false;
  }, timeoutS, label);
  cursors.staff = index;
  return index;
}

// Join (section 5.4). `guestEscalationEpochMs` is the epoch of the guest escalation or hold, which starts the claim window.
export async function staffJoin(staff, { guestEscalationEpochMs, maxClaimS, waitFor, log, cursors }) {
  const { page } = staff;
  const t0 = guestEscalationEpochMs;
  const deadline = t0 + maxClaimS * 1000;
  let ready = false;
  while (Date.now() <= deadline) {
    const p = await probe(page, tid(DESK.join));
    if (p.visible && p.enabled) { ready = true; break; }
    await sleep(250);
  }
  if (!ready || Date.now() - t0 > maxClaimS * 1000) throw new Error(`late claim: D-05 must claim within ${maxClaimS} s of the bell`);
  const claimMs = Date.now() - t0;
  await page.click(tid(DESK.join));
  log.event("staff_action", { op: "join", claim_ms: claimMs });
  await waitStaff(staff, cursors, { state: "transferred" }, 30, waitFor, "staff transferred");
  await waitFor(async () => (await probe(page, tid(DESK.mute))).enabled, 15, "staff microphone publishing");
  log.event("staff_publishing", {});
}

async function clickReady(page, selector, waitFor, label) {
  await waitFor(async () => {
    const p = await probe(page, selector);
    return p.visible && p.enabled;
  }, 15, label);
  await page.click(selector);
}

// Operations after the join (section 5.5). The guest cursor moves with return_to_ai (the first returned_to_ai or
// ai_active after the current cursor), so the scenario's expectations can match it.
// `cursors` holds { guest, staff } indices into the two histories. `guestMonitor` is the guest's panel monitor.
export async function staffOp(staff, op, { waitFor, log, cursors, guestMonitor }) {
  if (!JOIN_OPS.has(op) || op === "join") throw new Error("unknown staff operation");
  const { page } = staff;
  if (op === "hold") {
    await clickReady(page, tid(DESK.hold), waitFor, "staff hold button");
    await waitStaff(staff, cursors, { hold: "staff" }, 15, waitFor, "staff hold");
  } else if (op === "resume") {
    await clickReady(page, tid(DESK.resume), waitFor, "staff resume button");
    await waitStaff(staff, cursors, { state: "transferred", hold: "none" }, 15, waitFor, "staff resume");
  } else if (op === "return_to_ai") {
    await clickReady(page, tid(DESK.returnToAi), waitFor, "staff return to AI button");
    // The guest moves to returned_to_ai and then ai_active; the first of the two after the guest cursor is taken.
    let index = -1;
    await waitFor(async () => {
      const history = await guestMonitor.history(0);
      for (let i = cursors.guest; i < history.length; i++) {
        if (history[i].state === "returned_to_ai" || history[i].state === "ai_active") { index = i; return true; }
      }
      return false;
    }, 15, "guest returned to AI");
    cursors.guest = index;
  } else if (op === "hang_up") {
    await clickReady(page, tid(DESK.hangup), waitFor, "staff hang up button");
    await waitFor(async () => (await probe(page, tid(DESK.hangupConfirm))).visible, 15, "hang up confirmation");
    await page.click(tid(DESK.hangupConfirmYes));
    await waitStaff(staff, cursors, { state: "ended" }, 15, waitFor, "staff ended");
  }
  log.event("staff_action", { op });
}
