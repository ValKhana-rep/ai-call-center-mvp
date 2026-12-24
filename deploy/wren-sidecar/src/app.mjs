// HTTP handler for the Demo Wren sidecar (S1-13). One POST route, healthz and usage. No Frappe access.
// The upstream client and the SDK timeout class are injected by main.mjs (or by the tests).
// Nothing here logs the question, the page, the answer, a header, the client address or the key.

import http from 'node:http';
import {
  actualCostMicroUsd,
  buildRequest,
  buildSystemText,
  buildUserText,
  estimateReserveMicroUsd,
  guardAnswer,
  parseModelOutput,
  parseRequestBody,
  RequestError,
} from './wren.mjs';

const ROUTE = '/azure-haven/api/wren';
const MAX_BODY_BYTES = 4096;
const MAX_IN_FLIGHT = 4;
const MICRO_PER_USD = 1e6;
const BUSY_RETRY_S = 5;

function send(res, status, body, headers = {}) {
  const payload = JSON.stringify(body);
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Content-Length': Buffer.byteLength(payload),
    ...headers,
  });
  res.end(payload);
}

// Reads at most `limit` bytes. Past the limit it stops reading and reports tooLarge.
function readBody(req, limit) {
  return new Promise((resolve) => {
    const chunks = [];
    let size = 0;
    let settled = false;
    const settle = (value) => {
      if (!settled) {
        settled = true;
        resolve(value);
      }
    };
    const onData = (chunk) => {
      size += chunk.length;
      if (size > limit) {
        req.removeListener('data', onData);
        req.pause();
        settle({ tooLarge: true });
        return;
      }
      chunks.push(chunk);
    };
    req.on('data', onData);
    req.on('end', () => settle({ text: Buffer.concat(chunks).toString('utf8') }));
    req.on('error', () => settle({ text: '' }));
  });
}

// True when the Origin is an http or https URL whose host and port (url.host keeps a non-default port)
// equal the request's Host header. Host is compared case-insensitively. A missing Host never matches.
function originIsOwnHost(origin, hostHeader) {
  if (typeof hostHeader !== 'string' || hostHeader === '') return false;
  let url;
  try {
    url = new URL(origin);
  } catch {
    return false;
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return false;
  return url.host.toLowerCase() === hostHeader.toLowerCase();
}

// Browser fetch metadata. A request that declares Sec-Fetch-Site other than same-origin is refused, and so
// is Origin 'null'. Browsers send Sec-Fetch-Site only to trustworthy origins (HTTPS or localhost), so a Hub
// page on plain HTTP sends an Origin and no Sec-Fetch-Site. Its own POST is accepted when the Origin's host
// and port equal the Host header (the ingress passes the client's Host through). Any other Origin is refused
// unless Sec-Fetch-Site says same-origin. This is same-origin only: there is no allow-list of other sites.
// A request with neither header (curl, server-side callers, older clients) is allowed here; the rate limits
// still apply to it.
// The Host header must be one of WREN_ALLOWED_HOSTS (L-70), compared lower-cased. A missing Host never matches.
// This runs first, so a DNS-rebinding page (attacker name in Host, Origin and Sec-Fetch-Site) is refused too.
function hostAllowed(hostHeader, allowedHosts) {
  return typeof hostHeader === 'string' && allowedHosts.includes(hostHeader.toLowerCase());
}

function originRefused(headers) {
  const site = headers['sec-fetch-site'];
  if (site !== undefined && site !== 'same-origin') return true;
  const origin = headers.origin;
  if (origin === undefined) return false;
  if (typeof origin !== 'string' || origin === 'null') return true;
  if (site === 'same-origin') return false;
  return !originIsOwnHost(origin, headers.host);
}

export function createHandler({ config, ledger, limiter, client, log, now, TimeoutError }) {
  const systemText = buildSystemText(config.knowledgeText);
  const state = { inFlight: 0 };

  function secondsToMidnight() {
    const t = now();
    const d = new Date(t);
    const nextMidnight = Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate() + 1);
    return Math.max(1, Math.ceil((nextMidnight - t) / 1000));
  }

  async function handleWren(req, res) {
    const started = performance.now();
    const finish = (status, outcome, body, headers = {}, costMicroUsd = 0) => {
      send(res, status, body, headers);
      const snap = ledger.snapshot();
      log({
        ts: new Date(now()).toISOString(),
        event: 'wren_request',
        status,
        outcome,
        cost_usd: costMicroUsd / MICRO_PER_USD,
        day_spent_usd: snap.spentMicroUsd / MICRO_PER_USD,
        day_requests: snap.requests,
        latency_ms: Math.round(performance.now() - started),
      });
    };

    if (!hostAllowed(req.headers.host, config.allowedHosts)) {
      return finish(403, 'host_refused', { error: 'host_refused' }, { Connection: 'close' });
    }

    if (originRefused(req.headers)) {
      return finish(403, 'origin_refused', { error: 'origin_refused' }, { Connection: 'close' });
    }

    const contentType = typeof req.headers['content-type'] === 'string'
      ? req.headers['content-type'].toLowerCase()
      : '';
    if (!contentType.startsWith('application/json')) {
      return finish(415, 'unsupported_media_type', { error: 'unsupported_media_type' }, {
        Connection: 'close',
      });
    }

    const read = await readBody(req, MAX_BODY_BYTES);
    if (read.tooLarge) {
      return finish(413, 'too_large', { error: 'too_large' }, { Connection: 'close' });
    }

    let input;
    try {
      input = parseRequestBody(read.text);
    } catch (err) {
      const reason = err instanceof RequestError ? err.code : 'invalid_json';
      return finish(400, 'bad_request', { error: 'bad_request', reason });
    }

    if (state.inFlight >= MAX_IN_FLIGHT) {
      return finish(503, 'busy', { error: 'busy' }, { 'Retry-After': String(BUSY_RETRY_S) });
    }

    const before = ledger.snapshot();
    if (before.locked) {
      return finish(503, 'unavailable', { error: 'unavailable' });
    }
    if (before.requests >= config.perDay) {
      return finish(429, 'daily_limit', { error: 'daily_limit' }, {
        'Retry-After': String(secondsToMidnight()),
      });
    }

    // Only a request that passed every check above takes a rate slot, so junk never uses up the minute.
    const rate = limiter.tryTake();
    if (!rate.ok) {
      return finish(429, 'rate_limited', { error: 'rate_limited' }, {
        'Retry-After': String(rate.retryAfterS),
      });
    }

    const userText = buildUserText(input.question, input.page);
    const reserve = estimateReserveMicroUsd({
      systemText,
      userText,
      maxTokens: config.maxOutputTokens,
      prices: config.prices,
    });
    const token = ledger.reserve(reserve);
    if (token === null) {
      return finish(503, 'cap', { error: 'daily_cap_reached' }, {
        'Retry-After': String(secondsToMidnight()),
      });
    }

    state.inFlight += 1;
    let response;
    try {
      response = await client.messages.create(
        buildRequest({
          model: config.model,
          maxTokens: config.maxOutputTokens,
          systemText,
          userText,
        }),
      );
    } catch (err) {
      state.inFlight -= 1;
      ledger.settle(token, reserve);
      if (TimeoutError && err instanceof TimeoutError) {
        return finish(504, 'upstream_timeout', { error: 'upstream_timeout' }, {}, reserve);
      }
      return finish(502, 'upstream', { error: 'upstream' }, {}, reserve);
    }
    state.inFlight -= 1;

    const usage = response && typeof response === 'object' ? response.usage : undefined;
    const cost = usage && typeof usage === 'object'
      ? actualCostMicroUsd(usage, config.prices)
      : reserve;
    ledger.settle(token, cost);

    if (!response || response.stop_reason !== 'end_turn') {
      return finish(502, 'upstream', { error: 'upstream' }, {}, cost);
    }

    let parsed;
    try {
      parsed = parseModelOutput(response);
    } catch {
      return finish(502, 'upstream', { error: 'upstream' }, {}, cost);
    }

    const result = guardAnswer(parsed, {
      question: input.question,
      knowledgeText: config.knowledgeText,
    });
    return finish(
      200,
      result.guarded ? 'guarded' : 'ok',
      { answer: result.answer, sources: result.sources },
      {},
      cost,
    );
  }

  return function handle(req, res) {
    const path = (req.url || '/').split('?')[0];
    if (path === ROUTE) {
      if (req.method !== 'POST') {
        send(res, 405, { error: 'method_not_allowed' }, { Allow: 'POST' });
        return;
      }
      handleWren(req, res).catch(() => {
        if (!res.headersSent) {
          send(res, 503, { error: 'unavailable' });
        }
      });
      return;
    }
    if (path === '/healthz' && req.method === 'GET') {
      const locked = ledger.snapshot().locked;
      send(res, locked ? 503 : 200, { ok: !locked });
      return;
    }
    if (path === '/usage' && req.method === 'GET') {
      const snap = ledger.snapshot();
      send(res, 200, {
        day: snap.day,
        spent_usd: snap.spentMicroUsd / MICRO_PER_USD,
        reserved_usd: snap.reservedMicroUsd / MICRO_PER_USD,
        cap_usd: config.dailyCapUsd,
        requests: snap.requests,
        per_day_limit: config.perDay,
        locked: snap.locked,
        model: config.model,
      });
      return;
    }
    send(res, 404, { error: 'not_found' });
  };
}

export function createServer(deps) {
  const server = http.createServer({ maxHeaderSize: 8192 }, createHandler(deps));
  server.requestTimeout = 10000;
  server.headersTimeout = 5000;
  server.keepAliveTimeout = 5000;
  return server;
}
