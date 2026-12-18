// Staff-side fixture shared by WJ-01 and WJ-02 (and S3-11 on the ACC side). The constants mirror S3-11
// (test_s3_11_staff_loop.py): Front Desk routing and the Helpdesk default SLA. The two share a contract,
// not an import, because the languages differ. See section 1 of expected-records.md.
import { FRONT_DESK_TEAM, SYNTHETIC_TAG, BASELINE_TAG } from "./config.mjs";
import { unwrap } from "./frappe.mjs";

export const STAFF_LOOP = Object.freeze({ team: FRONT_DESK_TEAM, solvedStatuses: ["Resolved", "Closed"] });

// Unique per journey and per run. Plain text only, so no personal data can reach the marker.
export function replyMarker(journeyId, runTag) {
  return `${journeyId} reply ${runTag}`;
}

// The journey tag is the run tag, never the baseline tag (D5): the S3-6 reset must be able to remove these tickets.
export async function tagCreated(staffFrappe, ticket, runTag) {
  if (runTag === BASELINE_TAG) throw new Error("baseline_tag_refused");
  const failed = [];
  for (const [tag, label] of [[SYNTHETIC_TAG, "synthetic"], [runTag, "run_tag"]]) {
    const res = await staffFrappe.addTag("HD Ticket", ticket, tag);
    if (res.status !== 200) failed.push(label);
  }
  return { ok: failed.length === 0, failed };
}

export async function staffReply(staffFrappe, ticket, marker) {
  const res = await staffFrappe.docMethod("HD Ticket", ticket, "reply_via_agent", { message: `<p>${marker}</p>` });
  return { ok: res.status === 200, status: res.status };
}

export async function staffResolve(staffFrappe, ticket) {
  const res = await staffFrappe.setValue("HD Ticket", ticket, { status: "Resolved" });
  return { ok: res.status === 200, status: res.status };
}

export async function readRouting(staffFrappe, ticket) {
  const res = await staffFrappe.getDoc("HD Ticket", ticket, ["agent_group", "status", "ticket_type"]);
  const doc = res.status === 200 ? unwrap(res) : null;
  return {
    team: doc?.agent_group ?? null,
    status: doc?.status ?? null,
    ticket_type: doc?.ticket_type ?? null,
  };
}
