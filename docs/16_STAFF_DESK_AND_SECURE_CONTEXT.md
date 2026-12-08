# 16 — Staff Desk controls, separate launch windows and secure context

**Status: technical prep only (Gate B).** Built on `feat/gate-b-technical-prep`. Not deployed. Deployment
waits for owner sign-off of Gate A. Synthetic data only. Website pages, branding and visual design are
**on hold** and are not part of this document.

Owner decisions this follows: Nod opens in a **separate window** from a launcher and is not embedded
(2026-12-06); Frappe Desk is the staff surface, not a new call console; FastAPI is not reintroduced; the
ERPNext `Customer` and `Contact` stay the customer records; screen share is used with **no public access**
(2026-12-08).

## 1. Join call (Desk)

- A "Join call" button appears under **AI** on an `HD Ticket` whose `ai_handoff_status` is `requested` or
  `queued` (a pending handoff). It is shown only when the staff join URL is configured (section 2).
- The button calls the **existing** boundary-covered method `ai_call_center.api.handoff.request_grant`. It
  is not a new endpoint and adds no role. The server decides: staff roles `Agent` or `Agent Manager`, native
  write permission on the ticket, a pending handoff, an active AI session, and a live-transfer request
  type. A refusal is the same response as before and is audited by the boundary.
- The single-use token is shown **once** in a dialog with a copy button and a button that opens the staff
  join page in a separate window. Desk does not store it, log it, put it in a URL, or keep it after the
  dialog closes. It expires with the grant (5 minutes).
- The staff member pastes the token into the staff join page, which sends it once to the worker (see
  section 3). Completion is still recorded only by `handoff.complete`.

Code: `apps/ai_call_center/ai_call_center/public/js/acc_desk.js`, registered by `app_include_js` in
`hooks.py`.

## 2. Launch targets (Nod and the staff join page)

Site config keys (`site_config.json`). Each is optional. A refused value disables only its own button and
is logged once by rule code; the value is never echoed.

| Key | Meaning | Accepted |
|---|---|---|
| `acc_nod_launch_url` | "Open Nod" opens this URL in a separate window | `https://…`, `http://127.0.0.1`/`localhost`, or a custom scheme listed in `acc_nod_launch_schemes` |
| `acc_nod_launch_schemes` | Desktop custom schemes allowed for Nod, for example `["nod-app"]` | list; `http`, `https`, `javascript`, `data`, `file`, `blob`, `vbscript`, `about`, `ftp` are never allowed |
| `acc_staff_join_url` | "Join call" opens the staff join page | `https://…` or `http://127.0.0.1`/`localhost` only |

Every URL is refused if it carries userinfo (`user:pass@`), a fragment, control or whitespace characters, or
a query parameter whose name looks like a credential (`token`, `secret`, `key`, `pass`, `grant`, `handoff`,
`session`, `sid`, `auth`, `cred`). So configuration cannot place a credential in a launch link. Windows open
with `noopener,noreferrer`.

Code: `apps/ai_call_center/ai_call_center/launchers.py` (pure rules, no Frappe import) and
`desk_boot.py` (`extend_bootinfo`, which adds `frappe.boot.acc_launchers` for logged-in users only).

## 3. Room tokens (worker): already scoped, unchanged in this branch

The LiveKit room token is minted **only by the worker**, which holds the LiveKit API secret. Frappe site
config and the browser never see it. The minter is `LiveKitTokenMinter` in
`agent/src/receptionist/handoff.py`:

- one room (the call's room), `room_join` only;
- one identity: the staff user, validated server-side by `handoff.validate`/`complete`;
- publish: the microphone source only (`can_publish_sources=["microphone"]`); no data publishing, so no
  RPC to the caller channel; no admin, create, list, record, hidden or agent grants;
- time to live: `min(time left on the grant, 5 minutes)`; no token is minted with under 2 seconds left.

These properties are already pinned by `agent/tests/test_handoff.py` (the minted token's claims, including
the 300-second lifetime) and `agent/tests/test_review_round2.py`. This branch adds no new minting code.

The staff join page (`agent/demo/staff.html`) is still a paste page, not a call console. It holds no
credentials.

## 4. HTTPS and the secure context

Browsers give microphone access (`getUserMedia`) and screen share (`getDisplayMedia`) only in a **secure
context**: `https://`, `http://127.0.0.1` or `http://localhost`. Plain `http://` on another host, including
a tailnet IP, does not get microphone access (`agent/README.md`, the secure-context note).

Approach (template only, `deploy/https/`):

1. Use **Tailscale Serve** for the tailnet host only. Serve gives an HTTPS origin with a tailnet
   certificate and proxies to a loopback port. **Funnel stays off**; Funnel is public exposure and is not
   used.
2. Desk on the Hub: HTTPS on the tailnet name, proxying the Frappe site's loopback port. Hub configuration
   is **not changed** by this branch.
3. Staff join page: its own HTTPS origin. `HANDOFF_STAFF_ORIGIN` must equal that origin exactly. The worker
   endpoint stays bound to loopback (`HANDOFF_ENDPOINT_HOST`, never a wildcard).
4. Nothing listens on a public interface. No port forwarding.

Open point, to verify in a real browser before relying on it: whether the https staff page may call the
worker endpoint on `http://127.0.0.1`. If not, serve the endpoint through Serve on its own HTTPS port (the
template already has that second port).

## 5. Tests

- `tests/test_desk_launchers.py` (root suite, runs locally): the URL rules, accepted and refused cases by
  rule code, `desk_launchers` behaviour, the Desk script's wiring (one covered method, no storage, no
  logging, no token in a URL, separate-window flags), `node --check` on the script, and the hook
  registration.
- `apps/ai_call_center/ai_call_center/tests/test_desk_launchers.py` (3 tests, Frappe, **CI only**): boot
  carries validated URLs only, Guests get none, and the script and boot hook are registered. Listed in
  `ci/frappe_shards.json`; `ci/frappe_min_tests.txt` is the shard sum.

## 6. Open questions for review

1. Should "Join call" also be offered on `Appointment` or `Customer`, or stay on the ticket that carries the
   handoff? (This branch: ticket only.)
2. Is a dialog-shown token acceptable for the single-use grant, or should the staff join page be opened
   directly from Desk with the token entered there? (This branch: dialog, because a URL cannot carry the
   token.)
3. Loopback endpoint from an HTTPS staff page: see section 4.
4. Custom Nod desktop scheme: the scheme name is not yet known; the mechanism is in place, the value is not.
