// Browser teardown for a live run. The browser is the caller's writer of the call: once its close has settled,
// the worker log can be drained as the run's last word. A close that rejects, or does not settle in time, means
// the run cannot prove it has finished, so the caller must treat log coverage as NOT established (never DONE).
// Returns true only for a close that resolved in time (or for no browser at all).
export async function closeBrowserForCoverage(browser, timeoutMs) {
  if (!browser) return true;
  let timer;
  const timedOut = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error("browser close timed out")), timeoutMs);
  });
  try {
    await Promise.race([browser.close(), timedOut]);
    return true;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}
