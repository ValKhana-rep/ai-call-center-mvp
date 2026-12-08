// Live-mode order of operations: the baseline (pre-run) record snapshot must PASS before a call is
// reserved in the ledger, and the reservation must happen before any token is minted. Any other
// outcome throws, so nothing after this function runs.
export async function gateBeforeMint({ snapshot, reserve }) {
  let ok = false;
  try {
    ok = (await snapshot()) === true;
  } catch {
    ok = false;
  }
  if (!ok) throw new Error("baseline (pre-run) record snapshot did not pass; no call reserved, no token minted");
  return reserve();
}
