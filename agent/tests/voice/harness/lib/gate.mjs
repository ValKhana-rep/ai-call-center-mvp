// Live-mode order of operations: the baseline (pre-run) record snapshot must PASS before a call is
// reserved in the ledger, and the reservation must happen before any token is minted. Any other
// outcome throws, so nothing after this function runs.
//
// The worker log monitor (lib/container-log.mjs) latches its first failure. A latched failure is checked before the
// reservation, before the token is minted, before the token is filled and again immediately before the Connect click.
// A failure found at any of these points stops the call before the next step, so no call is reserved or dispatched
// past a lost monitor.
export function monitorFailure(monitor) {
  return monitor && typeof monitor.failure === "function" ? monitor.failure() : null;
}

export function assertMonitorHealthy(monitor, stage) {
  if (monitorFailure(monitor)) throw new Error(`worker container log monitor lost (${stage}); no call proceeds`);
}

export async function gateBeforeMint({ snapshot, reserve, monitor = null }) {
  let ok = false;
  try {
    ok = (await snapshot()) === true;
  } catch {
    ok = false;
  }
  if (!ok) throw new Error("baseline (pre-run) record snapshot did not pass; no call reserved, no token minted");
  assertMonitorHealthy(monitor, "before reservation");
  return reserve();
}

// The dispatch sequence after a reservation: mint, fill the URL, fill the token, click Connect. The monitor is rechecked
// after EVERY await and before each step that hands the call to the page, so a monitor lost at any point stops the call.
export async function dispatchGuarded({ monitor = null, mint, fillUrl, fillToken, click }) {
  assertMonitorHealthy(monitor, "before token mint");
  const token = await mint();
  assertMonitorHealthy(monitor, "after token mint");
  await fillUrl();
  assertMonitorHealthy(monitor, "before token fill");
  await fillToken(token);
  assertMonitorHealthy(monitor, "before Connect click");
  await click();
}
