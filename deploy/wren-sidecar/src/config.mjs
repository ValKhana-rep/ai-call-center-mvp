// Container environment for the Demo Wren sidecar (S1-13). Errors name the variable, never its value.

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

// Optional comma-separated list of exact origins (scheme://host[:port]) that may call the route.
// 'null' is refused: a sandboxed or opaque origin is never a site this service serves.
function allowedOrigins(env) {
  const name = 'WREN_ALLOWED_ORIGINS';
  const text = rawValue(env, name);
  if (text === '') return Object.freeze([]);
  const list = text.split(',').map((entry) => entry.trim());
  for (const origin of list) {
    let parsed;
    try {
      parsed = new URL(origin);
    } catch {
      throw new ConfigError(name, 'has an entry that is not an origin');
    }
    if (!['http:', 'https:'].includes(parsed.protocol) || parsed.origin !== origin) {
      throw new ConfigError(name, 'has an entry that is not an origin');
    }
  }
  return Object.freeze(list);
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
  const origins = allowedOrigins(env);
  const apiKey = loadApiKey(env, readFileSync);
  const knowledgePath = requiredString(env, 'WREN_KNOWLEDGE_FILE');
  const knowledgeText = loadKnowledge(
    readConfigFile('WREN_KNOWLEDGE_FILE', knowledgePath, readFileSync),
  );
  const stateDir = requiredString(env, 'WREN_STATE_DIR');

  return Object.freeze({
    model,
    prices: Object.freeze({ inputPerMTok, outputPerMTok }),
    dailyCapUsd,
    capMicroUsd: Math.round(dailyCapUsd * MICRO_PER_USD),
    perMinute,
    perDay,
    maxOutputTokens,
    upstreamTimeoutMs,
    allowedOrigins: origins,
    apiKey,
    knowledgeText,
    stateDir,
  });
}
