// Process entry for the Demo Wren sidecar (S1-13). The only module that imports the Anthropic SDK.
// Listens on 0.0.0.0:8787 inside the container. The port is fixed.

import fs from 'node:fs';
import Anthropic from '@anthropic-ai/sdk';
import { loadConfig } from './config.mjs';
import { createServer } from './app.mjs';
import { createLedger } from './ledger.mjs';
import { createRateLimiter } from './limits.mjs';
import { ConfigError } from './wren.mjs';

const PORT = 8787;
const HOST = '0.0.0.0';

function writeLine(stream, obj) {
  stream.write(`${JSON.stringify(obj)}\n`);
}

let config;
try {
  config = loadConfig(process.env, fs.readFileSync);
} catch (err) {
  if (err instanceof ConfigError) {
    process.stderr.write(
      `${JSON.stringify({ event: 'wren_config_error', name: err.configName })}\n`,
      () => process.exit(1),
    );
  } else {
    throw err;
  }
}

if (config) {
  const clock = () => Date.now();
  const log = (obj) => writeLine(process.stdout, obj);
  const ledger = createLedger({
    stateDir: config.stateDir,
    capMicroUsd: config.capMicroUsd,
    now: clock,
    log,
  });
  ledger.load();
  const limiter = createRateLimiter({ perMinute: config.perMinute, now: clock });
  const client = new Anthropic({
    apiKey: config.apiKey,
    maxRetries: 0,
    timeout: config.upstreamTimeoutMs,
  });
  const server = createServer({
    config,
    ledger,
    limiter,
    client,
    log,
    now: clock,
    TimeoutError: Anthropic.APIConnectionTimeoutError,
  });

  const shutdown = () => {
    server.close(() => process.exit(0));
    server.closeAllConnections();
  };
  process.on('SIGTERM', shutdown);
  process.on('SIGINT', shutdown);

  server.listen(PORT, HOST, () => {
    log({
      event: 'wren_start',
      model: config.model,
      cap_usd: config.dailyCapUsd,
      per_minute: config.perMinute,
      per_day: config.perDay,
    });
  });
}
