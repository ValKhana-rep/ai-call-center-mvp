import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { afterEach, beforeEach, describe, it } from 'node:test';
import { createLedger } from '../src/ledger.mjs';
import { makeTempDir, removeDir, START_MS } from './helpers.mjs';

const CAP = 1000000;

describe('ledger', () => {
  let dir;
  let clock;
  let logs;
  const now = () => clock;
  const log = (entry) => logs.push(entry);

  beforeEach(() => {
    dir = makeTempDir('wren-ledger-');
    clock = START_MS;
    logs = [];
  });

  afterEach(() => {
    removeDir(dir);
  });

  function open(stateDir = dir) {
    const ledger = createLedger({ stateDir, capMicroUsd: CAP, now, log });
    ledger.load();
    return ledger;
  }

  it('fresh ledger reserves up to the cap and refuses beyond', () => {
    const ledger = open();
    assert.notEqual(ledger.reserve(600000), null);
    assert.notEqual(ledger.reserve(400000), null);
    assert.equal(ledger.reserve(1), null);
  });

  it('settle moves reserved to spent and double settle is a no-op', () => {
    const ledger = open();
    const token = ledger.reserve(600);
    ledger.settle(token, 500);
    let snap = ledger.snapshot();
    assert.equal(snap.spentMicroUsd, 500);
    assert.equal(snap.reservedMicroUsd, 0);
    ledger.settle(token, 500);
    snap = ledger.snapshot();
    assert.equal(snap.spentMicroUsd, 500);
    assert.equal(snap.reservedMicroUsd, 0);
  });

  it('persists and reloads spent and requests', () => {
    const first = open();
    first.settle(first.reserve(700), 650);
    const before = first.snapshot();
    const second = open();
    const after = second.snapshot();
    assert.equal(after.day, before.day);
    assert.equal(after.spentMicroUsd, 650);
    assert.equal(after.requests, 1);
    assert.equal(after.requests, before.requests);
  });

  it('rolls over at UTC midnight', () => {
    clock = Date.parse('2026-12-18T23:59:00Z');
    const ledger = open();
    ledger.settle(ledger.reserve(100), 100);
    assert.equal(ledger.snapshot().requests, 1);
    clock += 120000;
    const snap = ledger.snapshot();
    assert.equal(snap.day, '2026-12-19');
    assert.equal(snap.spentMicroUsd, 0);
    assert.equal(snap.requests, 0);
  });

  it('corrupt file locks the ledger and reserve returns null', () => {
    fs.writeFileSync(path.join(dir, 'wren-spend.json'), '{not json');
    const ledger = open();
    assert.equal(ledger.snapshot().locked, true);
    assert.equal(ledger.reserve(1), null);
    assert.ok(logs.some((e) => e.event === 'wren_ledger_unreadable'));
  });

  it('negative or non-integer stored values lock the ledger', () => {
    const day = '2026-12-18';
    const cases = [
      { v: 1, day, spentMicroUsd: -1, requests: 0 },
      { v: 1, day, spentMicroUsd: 1.5, requests: 0 },
      { v: 1, day, spentMicroUsd: 0, requests: -2 },
      { v: 2, day, spentMicroUsd: 0, requests: 0 },
    ];
    for (const data of cases) {
      const sub = makeTempDir('wren-ledger-case-');
      try {
        fs.writeFileSync(path.join(sub, 'wren-spend.json'), JSON.stringify(data));
        const ledger = open(sub);
        assert.equal(ledger.snapshot().locked, true, JSON.stringify(data));
        assert.equal(ledger.reserve(1), null);
      } finally {
        removeDir(sub);
      }
    }
  });

  it('state file is written with mode 0600', () => {
    const ledger = open();
    ledger.settle(ledger.reserve(10), 10);
    if (process.platform !== 'win32') {
      const mode = fs.statSync(path.join(dir, 'wren-spend.json')).mode & 0o777;
      assert.equal(mode, 0o600);
    }
  });

  it('restart with an open reservation counts it as spent', () => {
    const first = open();
    const token = first.reserve(600);
    assert.notEqual(token, null);
    const stored = JSON.parse(fs.readFileSync(path.join(dir, 'wren-spend.json'), 'utf8'));
    assert.equal(stored.reservedMicroUsd, 600);
    const second = open();
    const snap = second.snapshot();
    assert.equal(snap.spentMicroUsd, 600);
    assert.equal(snap.reservedMicroUsd, 0);
    assert.equal(snap.requests, 1);
    assert.equal(snap.locked, false);
    assert.equal(second.reserve(CAP - 600 + 1), null);
    assert.notEqual(second.reserve(CAP - 600), null);
  });

  it('old file format without reservedMicroUsd still loads', () => {
    fs.writeFileSync(
      path.join(dir, 'wren-spend.json'),
      JSON.stringify({ v: 1, day: '2026-12-18', spentMicroUsd: 250, requests: 2 }),
    );
    const ledger = open();
    const snap = ledger.snapshot();
    assert.equal(snap.locked, false);
    assert.equal(snap.spentMicroUsd, 250);
    assert.equal(snap.reservedMicroUsd, 0);
    assert.equal(snap.requests, 2);
  });

  it('a negative or non-integer stored reservation locks the ledger', () => {
    for (const reservedMicroUsd of [-5, 2.5, 'x']) {
      const sub = makeTempDir('wren-ledger-case-');
      try {
        fs.writeFileSync(
          path.join(sub, 'wren-spend.json'),
          JSON.stringify({ v: 1, day: '2026-12-18', spentMicroUsd: 0, requests: 0, reservedMicroUsd }),
        );
        const ledger = open(sub);
        assert.equal(ledger.snapshot().locked, true, String(reservedMicroUsd));
      } finally {
        removeDir(sub);
      }
    }
  });

  it('a settle that lands after midnight cannot touch the new day', () => {
    clock = Date.parse('2026-12-18T23:59:00Z');
    const ledger = open();
    const token = ledger.reserve(300);
    assert.notEqual(token, null);
    clock += 120000;
    ledger.settle(token, 300);
    const snap = ledger.snapshot();
    assert.equal(snap.day, '2026-12-19');
    assert.equal(snap.spentMicroUsd, 0);
    assert.equal(snap.reservedMicroUsd, 0);
    assert.equal(snap.requests, 0);
  });

  it('over-reserve is logged without amounts', () => {
    const ledger = open();
    ledger.settle(ledger.reserve(100), 150);
    const entries = logs.filter((e) => e.event === 'wren_over_reserve');
    assert.equal(entries.length, 1);
    assert.deepEqual(entries[0], { event: 'wren_over_reserve' });
    assert.equal(ledger.snapshot().spentMicroUsd, 150);
  });
});
