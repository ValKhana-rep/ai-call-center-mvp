// WJ-02 (required; guestA, staff): a portal complaint is routed to Front Desk, answered and resolved by staff,
// and the guest sees the outcome. Uses the Complaint ticket type from S3-2 (#105) and falls back without it.
import { runJourney } from "./guards.mjs";
import { unwrap } from "./frappe.mjs";
import { tagCreated, readRouting, staffReply, staffResolve, replyMarker, STAFF_LOOP } from "./staff-leg.mjs";

export const id = "WJ-02";
export const roles = Object.freeze(["guestA", "staff"]);
export const required = true;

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

  // 1. Create the complaint through the native portal API.
  const subject = `WJ-02 complaint ${cfg.runTag}`;
  const description = `<p>Synthetic complaint for ${cfg.runTag}</p>`;
  let created = await guest.frappe.newPortalTicket({ subject, description, ticket_type: "Complaint" });
  const namesTicketType = JSON.stringify(created.data ?? {}).includes("ticket_type");
  if ((created.status === 417 || created.status === 400) && namesTicketType && !created.name) {
    evidence.step(id, "complaint_type_unavailable", true, { status: created.status });
    created = await guest.frappe.newPortalTicket({ subject, description });
  }
  const ticket = created.name;
  if (!ticket) return { status: "FAIL", reason: "ticket_not_created" };

  // 2. Staff leg: tag, routing (required), reply, resolve.
  const tag = await tagCreated(staff.frappe, ticket, cfg.runTag);
  if (!check("tagged", tag.ok, { ticket, failed: tag.failed.length })) return { status: "FAIL", reason: "tag_failed" };
  const routing = await readRouting(staff.frappe, ticket);
  if (!check("routed_front_desk", routing.team === STAFF_LOOP.team, { ticket })) {
    return { status: "FAIL", reason: "not_routed" };
  }
  const marker = replyMarker(id, cfg.runTag);
  check("staff_reply", (await staffReply(staff.frappe, ticket, marker)).ok);
  check("staff_resolve", (await staffResolve(staff.frappe, ticket)).ok);

  // 3. Guest check: the status (or, when the native read is refused, the portal page) and the reply.
  const doc = await guest.frappe.getDoc("HD Ticket", ticket, ["status"]);
  const portal = `${cfg.frappeOrigin}/help/my-tickets/${encodeURIComponent(ticket)}`;
  await d.goto(portal);
  let resolved = false;
  if (doc.status === 200) {
    resolved = STAFF_LOOP.solvedStatuses.includes(doc.data?.data?.status ?? "");
  } else if (doc.status === 403) {
    resolved = await d.waitForText("body", "Resolved", { timeoutMs });
  }
  check("guest_sees_resolved", resolved, { status: doc.status });
  check("guest_sees_reply", await d.waitForText("body", marker, { timeoutMs }));

  return allOk ? { status: "PASS" } : { status: "FAIL", reason: firstFailed };
}
