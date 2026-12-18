// WJ-01 (required; guestA, staff): browse, ask the website chat, reserve through the connected form, portal ticket,
// staff reply, guest sees it. The reserve leg needs website PR #28 and ACC #110 (S3-9, Level 2) on Preview (D4);
// when the form is absent the journey is BLOCKED with s3_9_not_deployed, never FAIL.
import { runJourney } from "./guards.mjs";
import { readClientState } from "./driver.mjs";
import { unwrap } from "./frappe.mjs";
import { findCodeLeaks } from "./access.mjs";
import { tagCreated, readRouting, staffReply, replyMarker, STAFF_LOOP } from "./staff-leg.mjs";

export const id = "WJ-01";
export const roles = Object.freeze(["guestA", "staff"]);
export const required = true;

const RESERVE_FORM_TIMEOUT_MS = 10000;
const MAX_NEXT_CLICKS = 4;

function daysAhead(days) {
  return new Date(Date.now() + days * 86400000).toISOString().slice(0, 10);
}

async function submitEnabled(driver) {
  return driver.evaluate((selector) => {
    const el = document.querySelector(selector);
    return Boolean(el) && !el.disabled;
  }, '[data-testid="submit"]');
}

export async function run(ctx) {
  return runJourney(id, roles, ctx, () => body(ctx));
}

async function body(ctx) {
  const { byRole, cfg, evidence, timeoutMs } = ctx;
  const guest = byRole.guestA;
  const staff = byRole.staff;
  const d = guest.driver;
  let allOk = true;
  let firstFailed = null;
  const check = (name, ok, detail = {}) => {
    evidence.step(id, name, ok, detail);
    if (!ok) {
      allOk = false;
      if (firstFailed === null) firstFailed = name;
    }
    return ok;
  };

  // 1. Ask the website chat. Either an AI or a local answer passes; this is the run's single live Wren POST.
  await d.goto(cfg.siteUrl);
  await d.click("wren-launcher");
  await d.fill("wren-input", "Is there wifi?");
  await d.press("wren-input", "Enter");
  check("wren_answered", await d.waitFor("[data-answer]", { timeoutMs }));
  await evidence.shot(d, id, "wren-answer");

  // 2. Fill the reserve form (website PR #28 testids).
  await d.goto(`${cfg.siteUrl}reserve.html?kind=stay`);
  const formReady = await d.waitFor('[data-testid="submit"]', { timeoutMs: RESERVE_FORM_TIMEOUT_MS });
  if (!formReady) return { status: "BLOCKED", reason: "s3_9_not_deployed" };

  const email = await d.evaluate((selector) => {
    const el = document.querySelector(selector);
    return el ? { value: String(el.value || ""), required: Boolean(el.required) } : null;
  }, '[data-testid="email"]');
  // Never type a user identity into the form (OQ-6).
  if (email && email.required && email.value === "") return { status: "BLOCKED", reason: "reserve_email_required" };

  await d.fill("arrive", daysAhead(30));
  await d.fill("depart", daysAhead(32));
  await d.fill("guests", "2");
  await d.fill("name", "WJ Synthetic Guest");
  await d.click("ack");
  for (let i = 0; i < MAX_NEXT_CLICKS; i += 1) {
    if (await submitEnabled(d)) break;
    if ((await d.count('[data-testid="next"]')) === 0) break;
    await d.click("next");
  }
  check("form_ready_to_submit", await submitEnabled(d));

  const armed = d.waitForResponseJson("helpdesk.helpdesk.doctype.hd_ticket.api.new").arm();
  await d.click("submit");
  const response = await armed;

  // 3. Get the ticket name: the response first, then the reserve page's reference through the native lookup.
  let ticket = response.json?.message?.name ?? null;
  if (!ticket) {
    const ref = await d.evaluate(() => {
      const el = document.querySelector("[data-reserve-state]");
      return el ? el.getAttribute("data-ref") : null;
    });
    if (typeof ref === "string" && ref.length > 0) {
      const found = await guest.frappe.call("ai_call_center.api.ticket_ref.find_my_ticket", { ref }, { http: "GET" });
      ticket = unwrap(found)?.data?.ticket ?? null;
    }
  }
  if (!ticket) return { status: "FAIL", reason: "ticket_not_created" };
  check("reserve_sent", await d.waitFor('[data-reserve-state="sent"]', { timeoutMs }), { ticket });
  await evidence.shot(d, id, "ticket");

  // 4. Staff leg: tag, routing, reply.
  const tag = await tagCreated(staff.frappe, ticket, cfg.runTag);
  if (!check("tagged", tag.ok, { ticket, failed: tag.failed.length })) return { status: "FAIL", reason: "tag_failed" };
  const routing = await readRouting(staff.frappe, ticket);
  check("routed_front_desk", routing.team === STAFF_LOOP.team);
  check("booking_type", routing.ticket_type === "Booking");
  const marker = replyMarker(id, cfg.runTag);
  const reply = await staffReply(staff.frappe, ticket, marker);
  check("staff_reply", reply.ok, { status: reply.status });

  // 5. The guest sees the reply on the portal page.
  await d.goto(`${cfg.frappeOrigin}/help/my-tickets/${encodeURIComponent(ticket)}`);
  check("guest_sees_reply", await d.waitForText("body", marker, { timeoutMs }));
  await evidence.shot(d, id, "guest-reply");

  // 6. No one-time code in browser storage or the chat text.
  const leaks = findCodeLeaks(await readClientState(d));
  if (leaks.length > 0) {
    check("code_check", false);
    return { status: "FAIL", reason: "code_leak" };
  }
  check("code_check", true);

  return allOk ? { status: "PASS" } : { status: "FAIL", reason: firstFailed };
}
