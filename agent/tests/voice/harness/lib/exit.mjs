// The operator's exit decision after the verdict is sealed. Pure: the caller passes what happened, and the
// log function receives the operator lines. Precedence: a ledger that could not be finalized (4) wins over the
// leak refusal (3) and over the run status. The leak is still reported in that case.
import { exitCodeForStatus } from "./stoprules.mjs";

export const LEAK_REFUSAL_EXIT = 3;
export const LEDGER_NOT_FINALIZED_EXIT = 4;

export function ledgerFailureLines(fin) {
  return [
    "LEDGER NOT FINALIZED – operator action required",
    fin.ledgerMessage,
    fin.halted ? `campaign halted by halt marker: ${fin.haltMarker}` : "campaign halt marker NOT written; the ledger entry stays IN_PROGRESS",
  ];
}

export function operatorExit({ status, leakMessage = null, ledgerFailure = null, log = (line) => console.error(line) }) {
  if (leakMessage) log(leakMessage);
  if (ledgerFailure) {
    for (const line of ledgerFailureLines(ledgerFailure)) log(line);
    return LEDGER_NOT_FINALIZED_EXIT;
  }
  if (leakMessage) return LEAK_REFUSAL_EXIT;
  // A fake-room run that never connected is a failed check of the harness, never a pass (S2-8 section 4.7).
  if (status === "FAKE_ROOM_NEVER_CONNECTED") return 1;
  return exitCodeForStatus(status);
}
