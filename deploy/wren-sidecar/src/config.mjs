// Container environment for the Demo Wren sidecar (S1-13). Errors name the variable, never its value.

import { isIPv6 } from 'node:net';
import { ConfigError, loadKnowledge } from './wren.mjs';

const MODEL_RE = /^claude-[a-z0-9-]{3,60}$/;
const DECIMAL_RE = /^\d+(\.\d+)?$/;
const INTEGER_RE = /^\d+$/;
const DAILY_CAP_CEILING_USD = 1.0;
const PRICE_INPUT_MAX = 100;
const PRICE_OUTPUT_MAX = 500;
const MICRO_PER_USD = 1e6;

function rawValue(env, name) {
  const value = env[name];
  return typeof value === 'string' ? value.trim() : '';
}

function requiredString(env, name) {
  const value = rawValue(env, name);
  if (value === '') throw new ConfigError(name, 'is missing or empty');
  return value;
}

function requiredDecimal(env, name, max) {
  const text = rawValue(env, name);
  if (text === '') throw new ConfigError(name, 'is missing');
  return decimalFrom(name, text, (v) => v > 0 && v <= max);
}

function decimalFrom(name, text, inRange) {
  if (!DECIMAL_RE.test(text)) throw new ConfigError(name, 'is not a number');
  const value = Number(text);
  if (!Number.isFinite(value) || !inRange(value)) throw new ConfigError(name, 'is out of range');
  return value;
}

function decimalWithDefault(env, name, fallback, inRange) {
  const text = rawValue(env, name);
  return decimalFrom(name, text === '' ? fallback : text, inRange);
}

function integerWithDefault(env, name, fallback, min, max) {
  const text = rawValue(env, name);
  const value = text === '' ? fallback : text;
  if (!INTEGER_RE.test(value)) throw new ConfigError(name, 'is not an integer');
  const number = Number(value);
  if (number < min || number > max) throw new ConfigError(name, 'is out of range');
  return number;
}

// Exact Host header values the chat route accepts (L-70): host or host:port, IPv6 in brackets, lower-cased,
// de-duplicated. Each entry is checked on its own. Errors name the variable, never an entry.
const HOST_ENTRY_RE = /^(\[[^\]]*\]|[^:[\]]+)(?::([^:]*))?$/;
const PORT_RE = /^[1-9]\d{0,4}$/;
const LABEL_RE = /^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$/;

// A bracketed host must be an IPv6 address. Any other host is dot-separated labels, each letters, digits and
// inner hyphens, so "." , "a..b", a leading or trailing dot, and a label starting or ending in a hyphen are refused.
function validHost(host) {
  if (host.startsWith('[')) return isIPv6(host.slice(1, -1));
  return host.split('.').every((label) => LABEL_RE.test(label));
}

function hostEntry(entry) {
  const name = 'WREN_ALLOWED_HOSTS';
  if (entry === '') throw new ConfigError(name, 'has an empty entry');
  if (/\s/.test(entry)) throw new ConfigError(name, 'has an entry with whitespace');
  if (entry.includes('*')) throw new ConfigError(name, 'has a wildcard entry; list exact hosts');
  if (entry.includes('://')) throw new ConfigError(name, 'has an entry with a scheme');
  if (/[/?#]/.test(entry)) throw new ConfigError(name, 'has an entry with a path or query');
  if (entry.includes('@')) throw new ConfigError(name, 'has an entry with user info');
  const lower = entry.toLowerCase();
  const match = HOST_ENTRY_RE.exec(lower);
  if (match === null || !validHost(match[1])) {
    throw new ConfigError(name, 'has an entry that is not a host or host:port');
  }
  const port = match[2];
  if (port !== undefined && (!PORT_RE.test(port) || Number(port) > 65535)) {
    throw new ConfigError(name, 'has an entry with an invalid port');
  }
  return lower;
}

function allowedHosts(env) {
  const name = 'WREN_ALLOWED_HOSTS';
  const text = typeof env[name] === 'string' ? env[name] : '';
  if (text.trim() === '') throw new ConfigError(name, 'is missing or empty');
  const hosts = new Set(text.split(',').map(hostEntry));
  return Object.freeze([...hosts]);
}

function readConfigFile(name, path, readFileSync) {
  try {
    return readFileSync(path, 'utf8');
  } catch {
    throw new ConfigError(name, 'could not be read');
  }
}

function loadApiKey(env, readFileSync) {
  const name = 'WREN_API_KEY_FILE';
  const path = requiredString(env, name);
  const key = readConfigFile(name, path, readFileSync).trim();
  if (key === '' || /\s/.test(key)) throw new ConfigError(name, 'is missing or empty');
  return key;
}

export function loadConfig(env, readFileSync) {
  const model = requiredString(env, 'WREN_MODEL');
  if (!MODEL_RE.test(model)) throw new ConfigError('WREN_MODEL', 'is not a valid model id');
  const inputPerMTok = requiredDecimal(env, 'WREN_PRICE_INPUT_USD_PER_MTOK', PRICE_INPUT_MAX);
  const outputPerMTok = requiredDecimal(env, 'WREN_PRICE_OUTPUT_USD_PER_MTOK', PRICE_OUTPUT_MAX);
  const dailyCapUsd = decimalWithDefault(
    env,
    'WREN_DAILY_CAP_USD',
    '1.00',
    (v) => v > 0 && v <= DAILY_CAP_CEILING_USD,
  );
  const perMinute = integerWithDefault(env, 'WREN_RATE_PER_MINUTE', 30, 1, 30);
  const perDay = integerWithDefault(env, 'WREN_RATE_PER_DAY', 1000, 1, 1000);
  const maxOutputTokens = integerWithDefault(env, 'WREN_MAX_OUTPUT_TOKENS', 1024, 256, 2048);
  const upstreamTimeoutMs = integerWithDefault(env, 'WREN_UPSTREAM_TIMEOUT_MS', 6500, 1000, 7000);
  const apiKey = loadApiKey(env, readFileSync);
  const knowledgePath = requiredString(env, 'WREN_KNOWLEDGE_FILE');
  const knowledgeText = loadKnowledge(
    readConfigFile('WREN_KNOWLEDGE_FILE', knowledgePath, readFileSync),
  );
  const stateDir = requiredString(env, 'WREN_STATE_DIR');
  const hosts = allowedHosts(env);

  return Object.freeze({
    model,
    allowedHosts: hosts,
    prices: Object.freeze({ inputPerMTok, outputPerMTok }),
    dailyCapUsd,
    capMicroUsd: Math.round(dailyCapUsd * MICRO_PER_USD),
    perMinute,
    perDay,
    maxOutputTokens,
    upstreamTimeoutMs,
    apiKey,
    knowledgeText,
    stateDir,
  });
}
