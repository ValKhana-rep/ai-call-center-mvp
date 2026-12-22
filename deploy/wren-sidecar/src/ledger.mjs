// Daily spend ledger for the Demo Wren sidecar (S1-13). Integer micro-USD, UTC day, fails closed.
// Only <stateDir>/wren-spend.json is ever written. Open reservations are persisted as reservedMicroUsd;
// on load they count as spent, so a call cut short by a restart is never free.

import fs from 'node:fs';
import path from 'node:path';

const STATE_FILE = 'wren-spend.json';
const DAY_RE = /^\d{4}-\d{2}-\d{2}$/;

function isNonNegativeInteger(value) {
  return Number.isInteger(value) && value >= 0;
}

export function createLedger({ stateDir, capMicroUsd, now, log }) {
  const file = path.join(stateDir, STATE_FILE);
  const tmpFile = `${file}.tmp`;
  const open = new Map();
  let nextId = 1;
  let day = '';
  let spentMicroUsd = 0;
  let reservedMicroUsd = 0;
  let requests = 0;
  let locked = false;

  function dayKey() {
    return new Date(now()).toISOString().slice(0, 10);
  }

  function rollover() {
    if (locked) return;
    const today = dayKey();
    if (today !== day) {
      day = today;
      spentMicroUsd = 0;
      requests = 0;
      reservedMicroUsd = 0;
      // Reservations belong to the day they were taken on; a late settle must not touch today.
      open.clear();
    }
  }

  function lock(event) {
    locked = true;
    log({ event });
  }

  function persist() {
    if (locked) return false;
    const body = JSON.stringify({ v: 1, day, spentMicroUsd, reservedMicroUsd, requests });
    try {
      fs.writeFileSync(tmpFile, body, { mode: 0o600 });
      fs.renameSync(tmpFile, file);
      return true;
    } catch {
      lock('wren_ledger_write_failed');
      return false;
    }
  }

  function load() {
    let raw;
    try {
      raw = fs.readFileSync(file, 'utf8');
    } catch (err) {
      if (err && err.code === 'ENOENT') {
        day = dayKey();
        return;
      }
      lock('wren_ledger_unreadable');
      return;
    }
    let data;
    try {
      data = JSON.parse(raw);
    } catch {
      lock('wren_ledger_unreadable');
      return;
    }
    const valid =
      data !== null &&
      typeof data === 'object' &&
      data.v === 1 &&
      typeof data.day === 'string' &&
      DAY_RE.test(data.day) &&
      isNonNegativeInteger(data.spentMicroUsd) &&
      isNonNegativeInteger(data.requests) &&
      (data.reservedMicroUsd === undefined || isNonNegativeInteger(data.reservedMicroUsd));
    if (!valid) {
      lock('wren_ledger_unreadable');
      return;
    }
    day = data.day;
    // A saved open reservation is spend for that day: the call may have reached the upstream.
    // A file written before reservedMicroUsd existed has no field and counts as 0.
    spentMicroUsd = data.spentMicroUsd + (data.reservedMicroUsd ?? 0);
    requests = data.requests;
    reservedMicroUsd = 0;
  }

  function reserve(microUsd) {
    if (locked) return null;
    rollover();
    if (spentMicroUsd + reservedMicroUsd + microUsd > capMicroUsd) return null;
    const token = { id: nextId, microUsd };
    nextId += 1;
    reservedMicroUsd += microUsd;
    requests += 1;
    open.set(token.id, token);
    if (!persist()) {
      open.delete(token.id);
      reservedMicroUsd -= microUsd;
      requests -= 1;
      return null;
    }
    return token;
  }

  function settle(token, actualMicroUsd) {
    rollover();
    const entry = open.get(token.id);
    if (!entry) return;
    open.delete(token.id);
    reservedMicroUsd = Math.max(0, reservedMicroUsd - entry.microUsd);
    const actual = Number.isFinite(actualMicroUsd) ? Math.max(0, Math.ceil(actualMicroUsd)) : entry.microUsd;
    spentMicroUsd += actual;
    if (actual > entry.microUsd) log({ event: 'wren_over_reserve' });
    persist();
  }

  function snapshot() {
    rollover();
    return {
      day,
      spentMicroUsd,
      reservedMicroUsd,
      capMicroUsd,
      requests,
      locked,
    };
  }

  return { load, reserve, settle, snapshot };
}
