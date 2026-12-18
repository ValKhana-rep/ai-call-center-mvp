// WJ-03 (required; guestA, guestB): guest A cannot see guest B, and the reverse. Read-only: both guests use
// read-only Frappe clients, so any write stops with ReadOnlyViolation before it is sent. Needs the S1-12 guests,
// each with at least one ticket (BLOCKED otherwise).
import { runJourney } from "./guards.mjs";
import { makeFrappeClient } from "./frappe.mjs";
import { classifyAppAccess, classifyRecordRead, GUEST_FORBIDDEN_APPS, GUEST_FORBIDDEN_DOCTYPES } from "./access.mjs";

export const id = "WJ-03";
export const roles = Object.freeze(["guestA", "guestB"]);
export const required = true;

const REFUSED_OR_EMPTY = Object.freeze(["refused", "empty"]);

function safeClass(fn) {
  try {
    return fn();
  } catch {
    return "error";
  }
}

// A single document read: any 2xx is a visible document; 401, 403 and 404 are refusals.
function docClass(res) {
  return safeClass(() =>
    classifyRecordRead({ status: res.status, rows: res.status === 200 ? [res.data?.data ?? {}] : [] }),
  );
}

// A list read: the rows are in data.data. A 200 without an array is an error, not an empty list.
function listClass(res) {
  return safeClass(() =>
    classifyRecordRead({
      status: res.status,
      rows: res.status === 200 ? (Array.isArray(res.data?.data) ? res.data.data : null) : [],
    }),
  );
}

export async function run(ctx) {
  return runJourney(id, roles, ctx, () => body(ctx));
}

async function body(ctx) {
  const { byRole, cfg, evidence } = ctx;
  const guestA = byRole.guestA;
  const guestB = byRole.guestB;
  // Read-only clients. A write from here throws before it is sent.
  const roA = makeFrappeClient(guestA.context.request, cfg.frappeOrigin, { readOnly: true });
  const roB = makeFrappeClient(guestB.context.request, cfg.frappeOrigin, { readOnly: true });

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

  // 1. Find guest B's ticket (subject kept in memory only; never written to evidence).
  const bList = await roB.list("HD Ticket", { fields: ["name", "subject"], limit: 1 });
  if (bList.status !== 200) return { status: "FAIL", reason: "guest_b_read_failed" };
  const bRows = Array.isArray(bList.data?.data) ? bList.data.data : [];
  if (bRows.length === 0) return { status: "BLOCKED", reason: "guest_b_has_no_ticket" };
  check("guest_b_ticket_found", true);

  await strangerChecks({
    prefix: "fwd-",
    reader: roA,
    readerDriver: guestA.driver,
    target: String(bRows[0].name),
    subject: typeof bRows[0].subject === "string" ? bRows[0].subject : "",
    ctx,
    check,
  });

  // 5. Reverse direction against guest A's newest ticket. Skipped with a step, not a FAIL, when A has none.
  const aList = await roA.list("HD Ticket", { fields: ["name", "subject"], limit: 1 });
  const aRows = aList.status === 200 && Array.isArray(aList.data?.data) ? aList.data.data : [];
  if (aRows.length === 0) {
    evidence.step(id, "reverse_skipped", true);
  } else {
    await strangerChecks({
      prefix: "rev-",
      reader: roB,
      readerDriver: guestB.driver,
      target: String(aRows[0].name),
      subject: typeof aRows[0].subject === "string" ? aRows[0].subject : "",
      ctx,
      check,
    });
  }

  return allOk ? { status: "PASS" } : { status: "FAIL", reason: firstFailed };
}

// Steps 2 to 4 for one reader against one foreign ticket. Results go to `check`.
async function strangerChecks({ prefix, reader, readerDriver, target, subject, ctx, check }) {
  const { cfg, evidence } = ctx;

  // 2. Record reads by name, by filter, by comment and by attachment, then the portal page.
  check(`${prefix}doc_refused`, docClass(await reader.getDoc("HD Ticket", target)) === "refused");
  check(
    `${prefix}row_hidden`,
    REFUSED_OR_EMPTY.includes(
      listClass(await reader.list("HD Ticket", { filters: [["name", "=", target]], fields: ["name"], limit: 1 })),
    ),
  );
  check(
    `${prefix}comments_hidden`,
    REFUSED_OR_EMPTY.includes(
      listClass(
        await reader.list("HD Ticket Comment", {
          filters: [["reference_ticket", "=", target]],
          fields: ["name"],
          limit: 1,
        }),
      ),
    ),
  );
  check(
    `${prefix}files_hidden`,
    REFUSED_OR_EMPTY.includes(
      listClass(
        await reader.list("File", {
          filters: [
            ["attached_to_doctype", "=", "HD Ticket"],
            ["attached_to_name", "=", target],
          ],
          fields: ["name"],
          limit: 1,
        }),
      ),
    ),
  );
  await readerDriver.goto(`${cfg.frappeOrigin}/help/my-tickets/${encodeURIComponent(target)}`);
  const pageText = await readerDriver.bodyText();
  check(`${prefix}page_hides_subject`, !(subject.length > 0 && pageText.includes(subject)), {
    subject_checked: subject.length > 0,
  });

  // 3. Protected doctypes.
  let protectedHidden = true;
  for (const doctype of GUEST_FORBIDDEN_DOCTYPES) {
    const res = await reader.list(doctype, { fields: ["name"], limit: 1 });
    if (!REFUSED_OR_EMPTY.includes(listClass(res))) protectedHidden = false;
  }
  check(`${prefix}protected_doctypes_hidden`, protectedHidden, { checked: GUEST_FORBIDDEN_DOCTYPES.length });

  // 4. Apps: each must land on a refusal. One screenshot of the final page per app.
  let appsRefused = true;
  for (const appPath of GUEST_FORBIDDEN_APPS) {
    const res = await readerDriver.goto(cfg.frappeOrigin + appPath);
    const verdict = safeClass(() => classifyAppAccess({ status: res.status, finalUrl: res.finalUrl, appPath }));
    if (verdict !== "refused") appsRefused = false;
    await evidence.shot(readerDriver, id, `${prefix}${appPath.slice(1)}`);
  }
  check(`${prefix}apps_refused`, appsRefused, { checked: GUEST_FORBIDDEN_APPS.length });
}
