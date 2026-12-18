// Live-mode order of operations: the baseline (pre-run) record snapshot must PASS before a call is
// reserved in the ledger, and the reservation must happen before any token is minted. Any other
// outcome throws, so nothing after this function runs.
//
// One monitor interface for both modes (the docker reader, lib/container-log.mjs, and the file tail, lib/stoprules.mjs):
//   check()   async. Asks the monitor to verify its source NOW (the file is re-stat'ed, the docker reader reports its state).
//   failure() sync.  The sticky latched failure (an Error), or null while the monitor is healthy.
// Every gate awaits check() and then reads failure(), so a loss between two polls is still caught before the next step.
export function monitorFailure(monitor) {
  return monitor && typeof monitor.failure === "function" ? monitor.failure() : null;
}

export async function assertMonitorHealthy(monitor, stage) {
  if (monitor && typeof monitor.check === "function") await monitor.check();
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
  await assertMonitorHealthy(monitor, "before reservation");
  return reserve();
}

// The dispatch sequence after a reservation: mint, fill the URL, fill the token, click Connect. The monitor is checked after
// EVERY await and before each step that hands the call to the page, so a loss at any point stops the call before the next step.
export async function dispatchGuarded({ monitor = null, mint, fillUrl, fillToken, click }) {
  await assertMonitorHealthy(monitor, "before token mint");
  const token = await mint();
  await assertMonitorHealthy(monitor, "after token mint");
  await fillUrl();
  await assertMonitorHealthy(monitor, "before token fill");
  await fillToken(token);
  await assertMonitorHealthy(monitor, "before Connect click");
  await click();
}
