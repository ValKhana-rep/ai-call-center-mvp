// Shared test helpers for the Demo Wren sidecar (S1-13). Stub upstream on 127.0.0.1, temp dirs,
// fixed clock and synthetic fixture knowledge only. No real key: the key file holds a test string.

import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import Anthropic from '@anthropic-ai/sdk';
import { loadConfig } from '../src/config.mjs';
import { createServer } from '../src/app.mjs';
import { createLedger } from '../src/ledger.mjs';
import { createRateLimiter } from '../src/limits.mjs';

export const TEST_KEY = 'TESTKEY-not-a-secret';
export const START_MS = Date.parse('2026-12-18T12:00:00Z');

// Synthetic facts only: example.com addresses and 555 numbers.
export const FIXTURE_KNOWLEDGE = JSON.stringify({
  generatedFrom: 'content/site-data.mjs',
  contact: { phone: '+1 876 555 0100', email: 'stay@example.com' },
  stays: [{ name: 'Garden Suite', summary: 'Synthetic one-bedroom suite for testing.' }],
  faq: [{ q: 'Is breakfast included?', a: 'Synthetic answer for testing only.' }],
});

export function okMessage({ text = '', usage, stop_reason: stopReason } = {}) {
  return {
    id: 'msg_test',
    type: 'message',
    role: 'assistant',
    model: 'claude-haiku-5-5',
    content: [{ type: 'text', text }],
    stop_reason: stopReason ?? 'end_turn',
    stop_sequence: null,
    usage: usage ?? {
      input_tokens: 1000,
      output_tokens: 50,
      cache_creation_input_tokens: 0,
      cache_read_input_tokens: 0,
    },
  };
}

export function answerJson(answer, onTopic = true, topics = ['stays']) {
  return JSON.stringify({ answer, on_topic: onTopic, topics });
}

export function replyJson(res, status, body) {
  const payload = JSON.stringify(body);
  res.writeHead(status, {
    'Content-Type': 'application/json',
    'Content-Length': Buffer.byteLength(payload),
  });
  res.end(payload);
}

export function defaultUpstream(req, res) {
  replyJson(res, 200, okMessage({ text: answerJson('Check-in is at 3 pm.') }));
}

// Stub upstream. Records method, path, headers and parsed JSON body of every request.
export async function startStub(handler = defaultUpstream) {
  const requests = [];
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf8');
      let body = null;
      try {
        body = JSON.parse(raw);
      } catch {
        body = raw;
      }
      requests.push({ method: req.method, path: req.url, headers: { ...req.headers }, body });
      handler(req, res, body, requests.length - 1);
    });
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  return {
    url: `http://127.0.0.1:${port}`,
    requests,
    close: () =>
      new Promise((resolve) => {
        server.closeAllConnections();
        server.close(() => resolve());
      }),
  };
}

export async function waitUntil(check, timeoutMs = 3000) {
  const deadline = Date.now() + timeoutMs;
  while (!check()) {
    if (Date.now() > deadline) throw new Error('waitUntil timed out');
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
}

export function makeTempDir(prefix = 'wren-test-') {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

export function removeDir(dir) {
  fs.rmSync(dir, { recursive: true, force: true });
}

// Hosts the test app accepts besides its own 127.0.0.1:<port>. Synthetic names, never resolved.
export const TEST_ALLOWED_HOSTS = 'wren.example.test:8787,site.example.test';

// Builds config, ledger, limiter, SDK client (pointed at the stub) and starts the real createServer from
// src/app.mjs. The server reads config.allowedHosts per request. That list is a plain array in a copy of the
// config, and the port the server really bound is appended to it before makeApp returns, so no request can
// see a list without it. overrides.env merges into the container env; a WREN_ALLOWED_HOSTS given there is used
// as it is (no bound port is added); overrides.state preloads wren-spend.json; overrides.upstream sets the
// stub handler; overrides.start sets the clock.
export async function makeApp(overrides = {}) {
  const stub = await startStub(overrides.upstream ?? defaultUpstream);
  const dir = makeTempDir();
  const stateDir = path.join(dir, 'state');
  fs.mkdirSync(stateDir);
  const keyPath = path.join(dir, 'key.txt');
  const knowledgePath = path.join(dir, 'knowledge.json');
  fs.writeFileSync(keyPath, `${TEST_KEY}\n`);
  fs.writeFileSync(knowledgePath, FIXTURE_KNOWLEDGE);
  if (overrides.state) {
    fs.writeFileSync(path.join(stateDir, 'wren-spend.json'), JSON.stringify(overrides.state));
  }
  const env = {
    WREN_MODEL: 'claude-haiku-5-5',
    WREN_PRICE_INPUT_USD_PER_MTOK: '0.10',
    WREN_PRICE_OUTPUT_USD_PER_MTOK: '0.50',
    WREN_API_KEY_FILE: keyPath,
    WREN_KNOWLEDGE_FILE: knowledgePath,
    WREN_STATE_DIR: stateDir,
    WREN_ALLOWED_HOSTS: TEST_ALLOWED_HOSTS,
    ...(overrides.env ?? {}),
  };
  const ownBoundHost = overrides.env?.WREN_ALLOWED_HOSTS === undefined;
  const loaded = loadConfig(env, fs.readFileSync);
  const config = { ...loaded, allowedHosts: [...loaded.allowedHosts] };
  const logs = [];
  const log = (entry) => logs.push(entry);
  const clock = { t: overrides.start ?? START_MS };
  const now = () => clock.t;
  const ledger = createLedger({ stateDir, capMicroUsd: config.capMicroUsd, now, log });
  ledger.load();
  const limiter = createRateLimiter({ perMinute: config.perMinute, now });
  const client = new Anthropic({
    apiKey: config.apiKey,
    baseURL: stub.url,
    maxRetries: 0,
    timeout: config.upstreamTimeoutMs,
  });
  const server = createServer({
    config,
    ledger,
    limiter,
    client,
    log,
    now,
    TimeoutError: Anthropic.APIConnectionTimeoutError,
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  const { port } = server.address();
  if (ownBoundHost) config.allowedHosts.push(`127.0.0.1:${port}`);
  const url = `http://127.0.0.1:${port}`;
  return {
    url,
    stub,
    logs,
    ledger,
    config,
    server,
    stateDir,
    advance: (ms) => {
      clock.t += ms;
    },
    close: async () => {
      server.closeAllConnections();
      await new Promise((resolve) => server.close(() => resolve()));
      await stub.close();
      removeDir(dir);
    },
  };
}

export function postWren(url, body, headers = {}) {
  return fetch(`${url}/azure-haven/api/wren`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...headers },
    body: typeof body === 'string' ? body : JSON.stringify(body),
  });
}
