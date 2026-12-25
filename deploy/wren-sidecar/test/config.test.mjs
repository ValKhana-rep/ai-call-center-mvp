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
    WREN_ALLOWED_HOSTS: 'wren.example.test:8787',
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
    assert.deepEqual(config.allowedHosts, ['wren.example.test:8787']);
    assert.equal(Object.isFrozen(config), true);
    assert.equal(Object.isFrozen(config.allowedHosts), true);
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

// WREN_ALLOWED_HOSTS (L-70): the exact Host values the sidecar accepts on its chat route.
describe('config WREN_ALLOWED_HOSTS', () => {
  const refused = (value) => () =>
    loadConfig(baseEnv({ WREN_ALLOWED_HOSTS: value }), fakeFiles(baseFiles()));

  it('refuses a missing variable, naming it', () => {
    assert.throws(refused(undefined), /WREN_ALLOWED_HOSTS/);
  });

  it('refuses an empty or blank variable', () => {
    assert.throws(refused(''), /WREN_ALLOWED_HOSTS/);
    assert.throws(refused('   '), /WREN_ALLOWED_HOSTS/);
  });

  it('refuses an empty entry: a double comma, a leading or trailing comma', () => {
    assert.throws(refused('a.example.test,,b.example.test'), /WREN_ALLOWED_HOSTS/);
    assert.throws(refused(',a.example.test'), /WREN_ALLOWED_HOSTS/);
    assert.throws(refused('a.example.test,'), /WREN_ALLOWED_HOSTS/);
  });

  it('refuses a wildcard, alone or inside an entry', () => {
    assert.throws(refused('*'), /WREN_ALLOWED_HOSTS/);
    assert.throws(refused('*.example.test'), /WREN_ALLOWED_HOSTS/);
    assert.throws(refused('a.example.test,*:8787'), /WREN_ALLOWED_HOSTS/);
  });

  it('refuses a scheme, a path, a query, user info and whitespace', () => {
    assert.throws(refused('https://a.example.test'), /WREN_ALLOWED_HOSTS/);
    assert.throws(refused('a.example.test/wren'), /WREN_ALLOWED_HOSTS/);
    assert.throws(refused('a.example.test?x=1'), /WREN_ALLOWED_HOSTS/);
    assert.throws(refused('user@a.example.test'), /WREN_ALLOWED_HOSTS/);
    assert.throws(refused('a.example.test b.example.test'), /WREN_ALLOWED_HOSTS/);
    assert.throws(refused('a.example.test, b.example.test'), /WREN_ALLOWED_HOSTS/);
  });

  it('refuses an invalid port: zero, above 65535, not a number, or missing', () => {
    assert.throws(refused('a.example.test:0'), /WREN_ALLOWED_HOSTS/);
    assert.throws(refused('a.example.test:70000'), /WREN_ALLOWED_HOSTS/);
    assert.throws(refused('a.example.test:abc'), /WREN_ALLOWED_HOSTS/);
    assert.throws(refused('a.example.test:'), /WREN_ALLOWED_HOSTS/);
    assert.throws(refused('[::1]:'), /WREN_ALLOWED_HOSTS/);
  });

  it('error message names the variable and never the entry value', () => {
    let message = '';
    try {
      refused('secret-probe.example.test:70000')();
    } catch (err) {
      message = String(err.message);
    }
    assert.match(message, /WREN_ALLOWED_HOSTS/);
    assert.equal(message.includes('secret-probe'), false);
  });

  it('accepts a host, a host with a port, and a bracketed IPv6 host with a port', () => {
    const config = loadConfig(
      baseEnv({ WREN_ALLOWED_HOSTS: 'a.example.test,b.example.test:8787,[::1]:8787' }),
      fakeFiles(baseFiles()),
    );
    assert.deepEqual(config.allowedHosts, ['a.example.test', 'b.example.test:8787', '[::1]:8787']);
  });

  it('lower-cases and de-duplicates, keeping the first position', () => {
    const config = loadConfig(
      baseEnv({ WREN_ALLOWED_HOSTS: 'WREN.Example.Test:8787,a.example.test,wren.example.test:8787' }),
      fakeFiles(baseFiles()),
    );
    assert.deepEqual(config.allowedHosts, ['wren.example.test:8787', 'a.example.test']);
  });

  it('refuses a name that is not letters, digits and inner hyphens joined by single dots', () => {
    for (const value of ['.', '-', 'a..b', '.example.test', 'example.test.', 'a-.example.test', '-a.example.test', 'a_b.example.test']) {
      assert.throws(refused(value), /WREN_ALLOWED_HOSTS/, value);
    }
  });

  it('refuses a bracketed entry that is not a valid IPv6 address', () => {
    for (const value of ['[:::]', '[1:2:3]', '[]', '[::1]x', '[gggg::1]:8787']) {
      assert.throws(refused(value), /WREN_ALLOWED_HOSTS/, value);
    }
  });

  it('accepts names and addresses a real Host header can carry', () => {
    const config = loadConfig(
      baseEnv({
        WREN_ALLOWED_HOSTS: 'localhost,wren,127.0.0.1:8787,[::1]:8787,[::ffff:127.0.0.1]:8787,WREN.Example.Test:8787,a1-b2.example.test',
      }),
      fakeFiles(baseFiles()),
    );
    assert.deepEqual(config.allowedHosts, [
      'localhost',
      'wren',
      '127.0.0.1:8787',
      '[::1]:8787',
      '[::ffff:127.0.0.1]:8787',
      'wren.example.test:8787',
      'a1-b2.example.test',
    ]);
  });
});
