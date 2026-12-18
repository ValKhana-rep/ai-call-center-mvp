// WJ-06 (nice to have; staff): the Flow side panel sits beside the call panel without overlap. No call, no Flow turn.
// The join view is faked in the browser only (D8); acc-call-join is never clicked. BLOCKED until the Flow selectors
// are pinned (OQ-3) and a run ticket exists (WJ-01 or WJ-02 must run first).
import { runJourney } from "./guards.mjs";
import { FLOW_PANEL } from "./flow-panel.mjs";

export const id = "WJ-06";
export const roles = Object.freeze(["staff"]);
export const required = false;

const JOIN_VIEW_PATTERN = "**/api/method/ai_call_center.api.call_panel.join_view*";
const CALL_PANEL = '[data-testid="acc-call-panel"]';

function boxesSeparate(a, b) {
  if (!a || !b) return false;
  return a.x + a.width <= b.x || b.x + b.width <= a.x || a.y + a.height <= b.y || b.y + b.height <= a.y;
}

export async function run(ctx) {
  return runJourney(id, roles, ctx, () => body(ctx));
}

async function body(ctx) {
  const { byRole, cfg, evidence, timeoutMs } = ctx;
  if (!FLOW_PANEL.opener || !FLOW_PANEL.root || !FLOW_PANEL.input) {
    return { status: "BLOCKED", reason: "flow_selector_pending" };
  }
  const staff = byRole.staff;
  const d = staff.driver;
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

  // 1. A run ticket: created by WJ-01 or WJ-02, tagged with the run tag.
  const found = await staff.frappe.list("HD Ticket", {
    filters: [["_user_tags", "like", `%${cfg.runTag}%`]],
    fields: ["name"],
    limit: 1,
  });
  const rows = Array.isArray(found.data?.data) ? found.data.data : [];
  if (rows.length === 0) return { status: "BLOCKED", reason: "no_run_ticket" };
  const ticket = String(rows[0].name);

  // 2. Fake the call view in the browser only. Nothing reaches the backend and no call is started.
  await d.route(JOIN_VIEW_PATTERN, (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        message: {
          ticket_id: ticket,
          subject: "WJ-06",
          status: "Open",
          priority: "Medium",
          team: "Front Desk",
          customer: null,
          display_name: "Synthetic guest",
          call: { phase: "waiting", call_key: "fixture view", n: 1, admitted: false },
        },
      }),
    }),
  );

  // 3. The call panel renders from the fake view.
  await d.goto(`${cfg.frappeOrigin}/app/hd-ticket/${encodeURIComponent(ticket)}`);
  check("call_panel_visible", await d.waitFor(CALL_PANEL, { timeoutMs }));
  check("call_panel_has_state", (await d.attr("acc-call-panel", "data-call-state")) !== null);

  // 4. The Flow panel opens beside the call panel. Nothing is typed or sent.
  await d.clickSelector(FLOW_PANEL.opener);
  check("flow_root_visible", await d.waitFor(FLOW_PANEL.root, { timeoutMs }));
  const flowBox = await d.box(FLOW_PANEL.root);
  const callBox = await d.box(CALL_PANEL);
  check("panels_do_not_overlap", boxesSeparate(flowBox, callBox));
  check("call_panel_still_visible", await d.waitFor(CALL_PANEL, { timeoutMs }));
  const inputReady = (await d.waitFor(FLOW_PANEL.input, { timeoutMs })) && (await d.enabled(FLOW_PANEL.input));
  check("flow_input_ready", inputReady);

  return allOk ? { status: "PASS" } : { status: "FAIL", reason: firstFailed };
}
