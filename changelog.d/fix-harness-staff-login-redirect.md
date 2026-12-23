## Unreleased: voice harness credential requests do not follow redirects

- The staff login in the voice test harness no longer follows a redirect. A 3xx answer is refused, and the login body is not sent to another address.
- The Frappe client used by the journey checks and the call-token relay no longer follow redirects either. A call-token redirect is refused, and the admission is not re-sent.
- Regression tests cover a 307 and a 308 from the login path, and a 200 control case, on loopback only.
