# DOM contract for the harness (contract `acc-receptionist/1`)

The Wren call panel (website connected build, S2-4/S2-5) and the Desk ticket call panel (S2-2) expose these hooks. The harness (S2-7/S2-8) drives and reads the panels **only** through them. The legacy demo page ids (`agent/demo/caller.html`: `#audio-sink`, `#agent-state`, `#token`, `#conn-state`, `#mic-state`, `#verification`, `#confirmation`, `#rpc-log`) stay until S2-10 removes the demo after S2-8 is green against these hooks.

## 1. Rules

1. **Text only.** Every dynamic value is written with `textContent` (never `innerHTML`, `insertAdjacentHTML` or a template with interpolated values). Server and room data are never parsed as markup.
2. **Hidden, not removed.** Panels and controls listed here stay in the DOM for the life of the call panel; visibility uses the `hidden` attribute; disabled controls use the `disabled` attribute.
3. **State attributes.** Each panel root carries `data-call-state` (room-metadata `state`), `data-floor`, `data-hold` (`none`, `initial`, `staff`) and `data-epoch`, updated from room metadata only.
4. **Live regions.** Exactly one `aria-live="polite"` region per panel: the state label. Notices use `role="status"` inside it. `aria-live="assertive"` is used only for the end-of-call message and errors that stop the call. The timer is **not** in a live region (it would announce every second); it has `aria-hidden="false"` and an accessible name. Level meters and voice bars are `aria-hidden="true"`.
5. **Codes stay in their panel.** Verification codes and confirmation payloads appear only inside `wren-call-verify` / `wren-call-confirm`, are cleared on hang-up, and never appear in the chat log, `localStorage`, `sessionStorage` or the Wren sidecar (D-03).
6. **Copy keys.** Fixed copy is chosen by room-metadata `notice` and `state` (§4); no client builds copy from participant names or server free text.

## 2. Wren call panel (website)

Prefix `wren-call-` (following the site's `wren-*` test ids).

| `data-testid` | Element | Contract |
|---|---|---|
| `wren-call-start` | button | "Call front desk" chip, always visible in the connected build; absent in the public build |
| `wren-call-panel` | section | panel root with the state attributes of §1.3 |
| `wren-call-state` | text | state label; the only `aria-live="polite"` region |
| `wren-call-notice` | text, `role="status"` | copy for `notice` (§4) |
| `wren-call-timer` | text | `mm:ss` from `clock.call_elapsed_ms` (drift-free, [room-metadata.md](room-metadata.md) §2) |
| `wren-call-mute` | button | `aria-pressed` reflects the local microphone mute |
| `wren-call-hangup` | button | ends the call for the guest (disconnects; no confirmation in the MVP) |
| `wren-call-enable-audio` | button | shown when `room.canPlaybackAudio` is false; calls `startAudio()` |
| `wren-call-hold-banner` | section | shown while `hold` is not `none`; contains `wren-call-hold-timer` (hold elapsed) |
| `wren-call-voice` | element | voice bars (or a static dot under `prefers-reduced-motion`); `aria-hidden="true"`; `data-active` = `true` while the remote speaker's level is above the threshold |
| `wren-call-verify` | section | D-03 verification panel (hidden unless the caller channel reports a pending code) |
| `wren-call-verify-input` | input | code entry, `autocomplete="one-time-code"`, `inputmode="numeric"` |
| `wren-call-verify-submit` | button | `receptionist.verification.submit` |
| `wren-call-verify-expires` | text | expiry countdown |
| `wren-call-verify-result` | text | fixed result copy (no hints) |
| `wren-call-confirm` | section | D-03 confirmation panel |
| `wren-call-confirm-summary` | text | the proposal summary from the caller channel (text only) |
| `wren-call-confirm-yes` / `wren-call-confirm-no` | buttons | `receptionist.confirmation.answer` |
| `wren-call-ended` | text | end message (from `end.reason`), `aria-live="assertive"` |

`#audio-sink`: a `<div id="audio-sink" data-testid="wren-call-audio-sink" hidden>` that holds every remote `<audio>` element the core attaches. The harness recorder hooks this element exactly as on the demo page (`run-call.mjs:417-420`). Kept as an id for that reason.

## 3. Desk ticket call panel

Prefix `acc-call-`. Rendered inside the HD Ticket Desk form (`doctype_js`), visible while `call_panel.join_view` reports a call, while a Join is under way and while the call is live. Hold, Resume, Return to AI and Hang up wait at most 20 s for an answer; then a message is shown and the buttons work again. A Hang up that is not confirmed leaves locally, and `acc-call-ended` says that the caller may still be connected.

| `data-testid` | Element | Contract |
|---|---|---|
| `acc-call-panel` | section | panel root with the §1.3 attributes |
| `acc-call-join` | button | `handoff.request_grant(ticket, call_key, n)` with the `call_key` and `n` of the last `join_view` response, then the room-token request; enabled only while that response is `waiting`; on `409 conflict` from `request_grant` (the server's not-live refusal, audited as `call_not_live`) it re-reads `join_view` and re-renders instead of retrying, with no error text; any other refusal, or a grant or token answer that does not arrive within 20 s, shows the error, releases the grant and re-reads `join_view`; an answer that arrives after its limit is released or never connected; shown in `initial_hold` and `escalation_requested`; **disabled** while `join_view` reports `call.phase = "preparing"` (escalation committed, worker not yet at T10; [notifications.md](notifications.md) §2) |
| `acc-call-leave` | button | leave before admission completes (`handoff.release`); shown from the grant until the metadata says `transferred` or `staff_hold`, also when the audio is already connected; `acc-call-hangup` takes over from then |
| `acc-call-state` | text | state label, `aria-live="polite"` |
| `acc-call-notice` | text, `role="status"` | notices, including the hold soft warning |
| `acc-call-timer` | text | call timer |
| `acc-call-mute` | button | local mute (UX only; the server floor is authoritative). The panel joins with publishing disabled ([tokens.md](tokens.md) §3): it publishes the microphone, and enables this button, only after `ParticipantPermissionsChanged` reports `canPublish` (the T40, T56 or T70 grant); it is disabled again on hold |
| `acc-call-hold` | button | requests a `hold` capability; shown in `transferred` |
| `acc-call-resume` | button | `resume`; shown in `staff_hold` |
| `acc-call-return-to-ai` | button | `return_to_ai`; shown in `transferred` and `staff_hold` |
| `acc-call-hangup` | button | opens `acc-call-hangup-confirm`; shown in `transferred` and `staff_hold` |
| `acc-call-hangup-confirm` | dialog | "End the call for the guest?" with `acc-call-hangup-confirm-yes` (requests `hang_up`) and `acc-call-hangup-confirm-no` |
| `acc-call-hold-timer` | text | hold elapsed and the time left before the AI takes the call back |
| `acc-call-limit-warning` | text, `role="status"` | "This call will end soon. Offer the caller a callback."; empty until 120 s or less are left by the metadata clock's `max_call_in_ms`; from the admission on, once per Join, then it stays until the staff member is out of the call; a missing or null limit shows nothing |
| `acc-call-voice` | element | guest level meter, `aria-hidden="true"` |
| `acc-call-audio-sink` | div | remote audio elements |
| `acc-call-ended` | text | end or hand-back message, `aria-live="assertive"` |

The Desk panel's visibility keys off the call state from `join_view` and room metadata, not `ai_handoff_status` (RESEARCH-native-reuse S2-2: the old predicate hid the button at `transferred`).

## 4. Copy keys

| `notice` or state | Guest panel | Desk panel |
|---|---|---|
| `escalation_requested`, `initial_hold` | "Connecting you with a team member. Please hold." | "Caller waiting. Join to take the call." |
| `staff_admitting` | "A team member is joining." | "Joining..." |
| `staff_joined` | "A team member has joined." | "You are connected." |
| `hold` = `staff` | "You're on hold." | "Caller on hold." |
| `hold_soft_warning` | (none) | "The caller has been on hold for 3 minutes." |
| `staff_reconnecting` | "Reconnecting the team member..." | "Reconnecting..." |
| `no_recipients` | "No one is free right now. The receptionist will help you." | (none) |
| `unanswered` | "No one could take the call. The receptionist will help you." | "Missed: the caller was returned to the AI receptionist." |
| `staff_left`, `hold_limit` | "The receptionist is back with you." | "The call went back to the AI receptionist." |
| `returning_to_ai` | "Returning you to the receptionist." | "Handed back to the AI receptionist." |
| `end.reason` = `staff_hangup` | "The team member ended the call." | "Call ended." |
| other `end.reason` | "Call ended." | "Call ended." |

The guest hears the matching pre-rendered client cues ("colleague joined", reassurance every 30 s on hold) from the website's own audio assets; they are triggered by these metadata changes, never by the AI.

## 5. Harness reads

- State: `[data-testid=wren-call-panel]` and `[data-testid=acc-call-panel]` attributes; labels via `textContent`.
- Recording: `#audio-sink` (guest) and `[data-testid=acc-call-audio-sink]` (staff), per-track recorders as today.
- The harness refuses to start a call not started from `wren-call-start` (U1, S2-10).
