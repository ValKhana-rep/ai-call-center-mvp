// Live-mode order of operations: the baseline (pre-run) record snapshot must PASS before a call is
// reserved in the ledger, and the reservation must happen before any token is minted. Any other
// outcome throws, so nothing after this function runs.
//
// One monitor interface for both modes (the docker reader, lib/container-log.mjs, and the file tail, lib/stoprules.mjs):
//   check()   async. Reads the source NOW and latches any loss. The file tail re-verifies the file's identity, size and
//             consumed bytes, then reads the new lines. The docker reader runs a bounded read (after any in-flight poll), and
//             resolves only after every record of that read, stream tails included, has been matched. So a stop written, or a
//             source lost, between two timer polls is caught here.
//   failure() sync.  The sticky latched failure (an Error), or null while the monitor is healthy.
// A stop observed by the run (a stop rule read from the worker output, or the run being aborted) is passed as `stopped`,
// a function. Every gate checks, in order: check(), then the stop, then the latched failure. The gates run after the mint,
// after the URL fill, before the token fill and immediately before Connect, so nothing reaches the page after a loss or a stop.
export function monitorFailure(monitor) {
  return monitor && typeof monitor.failure === "function" ? monitor.failure() : null;
}

// `durableHalt` (F4) is a function returning a reason string when the DURABLE halt state (the halt marker file, or an unresolved
// campaign_halt in the ledger) is set, else null. It sees a stop another runner persisted after this runner's reservation, which
// the process-local `stopped` predicate cannot.
export async function assertMonitorHealthy(monitor, stage, stopped = null, durableHalt = null) {
  if (monitor && typeof monitor.check === "function") await monitor.check();
  if (stopped && stopped()) throw new Error(`stop rule observed (${stage}); no call proceeds`);
  const durable = durableHalt ? durableHalt() : null;
  if (durable) throw new Error(`campaign halted (${durable}) (${stage}); no call proceeds`);
  if (monitorFailure(monitor)) throw new Error(`worker container log monitor lost (${stage}); no call proceeds`);
}

export async function gateBeforeMint({ snapshot, reserve, monitor = null, stopped = null }) {
  let ok = false;
  try {
    ok = (await snapshot()) === true;
  } catch {
    ok = false;
  }
  if (!ok) throw new Error("baseline (pre-run) record snapshot did not pass; no call reserved, no token minted");
  await assertMonitorHealthy(monitor, "before reservation", stopped);
  return reserve();
}

// The dispatch sequence after a reservation: mint, fill the URL, fill the token, click Connect. Every step is preceded by the
// gate (lib/gate.mjs assertMonitorHealthy), so a stop or a loss at any point stops the call before the next step.
export async function dispatchGuarded({ monitor = null, stopped = null, durableHalt = null, mint, fillUrl, fillToken, click }) {
  await assertMonitorHealthy(monitor, "before token mint", stopped, durableHalt);
  const token = await mint();
  await assertMonitorHealthy(monitor, "after token mint", stopped, durableHalt);
  await fillUrl();
  await assertMonitorHealthy(monitor, "before token fill", stopped, durableHalt);
  await fillToken(token);
  await assertMonitorHealthy(monitor, "before Connect click", stopped, durableHalt);
  await click();
}
