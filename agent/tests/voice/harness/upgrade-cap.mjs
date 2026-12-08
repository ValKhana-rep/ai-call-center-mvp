#!/usr/bin/env node
// Explicit, one-way ledger cap upgrade. Reads ACC_VOICE_CALL_COUNTER only (same rule as run-call.mjs).
// Raises the cap (default: DEFAULT_CALL_CAP = 8) without resetting calls or history.
//
//   node upgrade-cap.mjs [--to 8] [--reason "owner authorized calls 4-8"]
import { DEFAULT_CALL_CAP, resolveLedgerPath, upgradeCap } from "./lib/counter.mjs";

function parseArgs(argv) {
  const out = { to: DEFAULT_CALL_CAP, reason: null };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--to") {
      const n = Number(argv[++i]);
      if (!Number.isInteger(n) || n <= 0) throw new Error("--to must be a positive integer");
      if (n > DEFAULT_CALL_CAP) throw new Error(`--to cannot exceed DEFAULT_CALL_CAP (${DEFAULT_CALL_CAP})`);
      out.to = n;
    } else if (a === "--reason") {
      out.reason = argv[++i] ?? null;
    } else {
      throw new Error(`unknown argument ${a}`);
    }
  }
  return out;
}

try {
  const args = parseArgs(process.argv.slice(2));
  const ledgerPath = resolveLedgerPath();
  const res = upgradeCap(ledgerPath, args.to, { reason: args.reason });
  console.log(`cap upgraded: ${res.previousCap} -> ${res.cap} (calls used: ${res.calls})`);
} catch (err) {
  console.error(err && err.message ? err.message : String(err));
  process.exit(2);
}
