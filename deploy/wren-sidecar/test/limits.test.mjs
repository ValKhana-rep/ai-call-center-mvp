import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import { createRateLimiter } from '../src/limits.mjs';

describe('limiter', () => {
  it('allows perMinute then refuses with retryAfterS >= 1', () => {
    let t = 1000000;
    const limiter = createRateLimiter({ perMinute: 3, now: () => t });
    assert.deepEqual(limiter.tryTake(), { ok: true });
    assert.deepEqual(limiter.tryTake(), { ok: true });
    assert.deepEqual(limiter.tryTake(), { ok: true });
    const refused = limiter.tryTake();
    assert.equal(refused.ok, false);
    assert.ok(refused.retryAfterS >= 1);
    assert.equal(refused.retryAfterS, 60);
    t += 30000;
    const still = limiter.tryTake();
    assert.equal(still.ok, false);
    assert.equal(still.retryAfterS, 30);
  });

  it('window slides after 60 s', () => {
    let t = 0;
    const limiter = createRateLimiter({ perMinute: 2, now: () => t });
    assert.equal(limiter.tryTake().ok, true);
    t += 10000;
    assert.equal(limiter.tryTake().ok, true);
    assert.equal(limiter.tryTake().ok, false);
    t += 50000;
    assert.equal(limiter.tryTake().ok, true);
    assert.equal(limiter.tryTake().ok, false);
    t += 10000;
    assert.equal(limiter.tryTake().ok, true);
  });
});
