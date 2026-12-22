import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import { loadConfig } from '../src/config.mjs';
import { FIXTURE_KNOWLEDGE, TEST_KEY } from './helpers.mjs';

const KEY_PATH = '/cfg/key.txt';
const KNOWLEDGE_PATH = '/cfg/knowledge.json';
const STATE_PATH = '/cfg/state';

function fakeFiles(files) {
  return (path) => {
    if (!(path in files)) throw new Error(`no such file: ${path}`);
    return files[path];
  };
}

function baseEnv(extra = {}) {
  return {
    WREN_MODEL: 'claude-haiku-5-5',
    WREN_PRICE_INPUT_USD_PER_MTOK: '0.10',
    WREN_PRICE_OUTPUT_USD_PER_MTOK: '0.50',
    WREN_API_KEY_FILE: KEY_PATH,
    WREN_KNOWLEDGE_FILE: KNOWLEDGE_PATH,
    WREN_STATE_DIR: STATE_PATH,
    ...extra,
  };
}

function baseFiles(keyText = `${TEST_KEY}\n`) {
  return { [KEY_PATH]: keyText, [KNOWLEDGE_PATH]: FIXTURE_KNOWLEDGE };
}

describe('config', () => {
  it('loads a full valid env', () => {
    const env = baseEnv({
      WREN_DAILY_CAP_USD: '0.50',
      WREN_RATE_PER_MINUTE: '10',
      WREN_RATE_PER_DAY: '500',
      WREN_MAX_OUTPUT_TOKENS: '512',
      WREN_UPSTREAM_TIMEOUT_MS: '5000',
    });
    const config = loadConfig(env, fakeFiles(baseFiles()));
    assert.equal(config.model, 'claude-haiku-5-5');
    assert.equal(config.prices.inputPerMTok, 0.1);
    assert.equal(config.prices.outputPerMTok, 0.5);
    assert.equal(config.dailyCapUsd, 0.5);
    assert.equal(config.capMicroUsd, 500000);
    assert.equal(config.perMinute, 10);
    assert.equal(config.perDay, 500);
    assert.equal(config.maxOutputTokens, 512);
    assert.equal(config.upstreamTimeoutMs, 5000);
    assert.equal(config.apiKey, TEST_KEY);
    assert.equal(config.stateDir, STATE_PATH);
    assert.equal(Object.isFrozen(config), true);
  });

  it('defaults cap to 1.00 and limits to 30/1000', () => {
    const config = loadConfig(baseEnv(), fakeFiles(baseFiles()));
    assert.equal(config.dailyCapUsd, 1);
    assert.equal(config.capMicroUsd, 1000000);
    assert.equal(config.perMinute, 30);
    assert.equal(config.perDay, 1000);
    assert.equal(config.maxOutputTokens, 1024);
    assert.equal(config.upstreamTimeoutMs, 6500);
  });

  it('refuses a daily cap above 1.00', () => {
    assert.throws(
      () => loadConfig(baseEnv({ WREN_DAILY_CAP_USD: '1.01' }), fakeFiles(baseFiles())),
      /WREN_DAILY_CAP_USD/,
    );
  });

  it('refuses a missing or non-numeric price', () => {
    assert.throws(
      () =>
        loadConfig(
          baseEnv({ WREN_PRICE_INPUT_USD_PER_MTOK: undefined }),
          fakeFiles(baseFiles()),
        ),
      /WREN_PRICE_INPUT_USD_PER_MTOK/,
    );
    assert.throws(
      () =>
        loadConfig(
          baseEnv({ WREN_PRICE_OUTPUT_USD_PER_MTOK: 'abc' }),
          fakeFiles(baseFiles()),
        ),
      /WREN_PRICE_OUTPUT_USD_PER_MTOK/,
    );
  });

  it('refuses a bad model id', () => {
    assert.throws(
      () => loadConfig(baseEnv({ WREN_MODEL: 'gpt-4' }), fakeFiles(baseFiles())),
      /WREN_MODEL/,
    );
  });

  it('refuses an empty key file', () => {
    assert.throws(
      () => loadConfig(baseEnv(), fakeFiles(baseFiles('   \n'))),
      /WREN_API_KEY_FILE/,
    );
  });

  it('allowed origins default to an empty list and parse a comma list', () => {
    assert.deepEqual(loadConfig(baseEnv(), fakeFiles(baseFiles())).allowedOrigins, []);
    const config = loadConfig(
      baseEnv({ WREN_ALLOWED_ORIGINS: 'https://site.example, http://127.0.0.1:8080' }),
      fakeFiles(baseFiles()),
    );
    assert.deepEqual(config.allowedOrigins, ['https://site.example', 'http://127.0.0.1:8080']);
  });

  it('refuses an allowed-origin entry that is not a plain origin, including null', () => {
    for (const value of ['null', 'https://site.example/', 'ftp://site.example', 'site.example', 'https://a.example,']) {
      assert.throws(
        () => loadConfig(baseEnv({ WREN_ALLOWED_ORIGINS: value }), fakeFiles(baseFiles())),
        /WREN_ALLOWED_ORIGINS/,
        value,
      );
    }
  });

  it('error message names the variable and never the key value', () => {
    let message = '';
    try {
      loadConfig(baseEnv(), fakeFiles(baseFiles(`${TEST_KEY} x`)));
    } catch (err) {
      message = String(err.message);
    }
    assert.match(message, /WREN_API_KEY_FILE/);
    assert.equal(message.includes('TESTKEY'), false);
  });
});
