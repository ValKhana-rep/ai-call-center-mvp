// Global sliding 60-second request limiter for the Demo Wren sidecar (S1-13).
// Every client reaches the sidecar through one ingress address, so the limit is global by design.

const WINDOW_MS = 60000;

export function createRateLimiter({ perMinute, now }) {
  const stamps = [];

  return {
    tryTake() {
      const t = now();
      while (stamps.length > 0 && stamps[0] <= t - WINDOW_MS) {
        stamps.shift();
      }
      if (stamps.length < perMinute) {
        stamps.push(t);
        return { ok: true };
      }
      const retryAfterS = Math.max(1, Math.ceil((stamps[0] + WINDOW_MS - t) / 1000));
      return { ok: false, retryAfterS };
    },
  };
}
