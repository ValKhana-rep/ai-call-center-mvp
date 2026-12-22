// The simulated test inbox (BL-01). The verification code never reaches the caller's page: a person with the AI Test Inbox
// role reads it in Desk, and the harness does the same as a dedicated user, through the same method. The login, the
// response body and the code are never written to a log, a file or a verdict.
export const INBOX_KEYS = Object.freeze(["ACC_TEST_INBOX_USER", "ACC_TEST_INBOX_PASSWORD"]);
const LIST_PATH = "/api/method/ai_call_center.api.verification.list_test_messages";
const CODE_RE = /^\d{4,8}$/;

// Its own browser context: the session cookie is never shared with the guest or the staff pages. Each read consumes the
// pending messages, so the newest one is the challenge of the live call. Redirects are refused.
export async function openTestInbox({ browser, deskOrigin, user, password, log }) {
  const context = await browser.newContext({ serviceWorkers: "block" });
  const login = await context.request.post(`${deskOrigin}/api/method/login`, { form: { usr: user, pwd: password }, maxRedirects: 0 });
  const ok = login.status() === 200; // the body is never read or logged
  log.event("test_inbox_login", { ok });
  if (!ok) {
    await context.close().catch(() => {});
    throw new Error("test inbox login failed");
  }
  return {
    // The newest pending code, or null when the inbox is empty.
    async newestCode() {
      const res = await context.request.post(`${deskOrigin}${LIST_PATH}`, { data: {}, maxRedirects: 0 });
      if (res.status() !== 200) throw new Error(`test inbox refused: HTTP ${res.status()}`);
      const code = (await res.json())?.message?.data?.messages?.[0]?.code;
      return typeof code === "string" && CODE_RE.test(code) ? code : null;
    },
    close: () => context.close(),
  };
}
