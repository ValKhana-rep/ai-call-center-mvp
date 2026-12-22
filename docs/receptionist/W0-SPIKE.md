# W0 spike: AI receptionist integration (task T0-1)

Date of research: 2026-12-18. Base: ACC main `e9e06a8`. Research and documentation only; no product code was changed and no credentialed or live API call was made. Sources are package source read from the registry artefacts at the versions this repo pins, plus public documentation.

Verdict key: CONFIRMED (read in source or official doc), REFUTED, STILL UNVERIFIED (needs a live run, or the documentation is silent).

Pinned versions used (from `agent/pyproject.toml` and `agent/uv.lock`): `livekit-agents==1.8.12`, `livekit-plugins-google==1.8.12`, `livekit-api 1.2.3`, `livekit-protocol 1.1.32`; Helpdesk `v16.3.0` (`937f42f4`) and Frappe `v16.65.0` (`314dec45`) from `deploy/pins.json`. Paths below are relative to the package root inside the wheel (`livekit/agents/...` for livekit-agents, and so on). Line numbers refer to those exact releases.

## Decision summary

| Question | Result |
| --- | --- |
| B-prime (resident supervisor) feasible on livekit-agents 1.8.12? | **Feasible by source; not proven.** Choose B-prime, keep Option B as fallback. The Council B′ items are reported individually: (1) a second `AgentSession` after `aclose()` in the same job, (2) the job staying connected with no session, and (3) `RoomIO` rebinding to the pinned identity are each **confirmed by source; offline same-job restart/rebind probe pending in W8a** (no probe was run). (4) Gemini accepting seeded history: **plugin sends history: confirmed by source; provider acceptance: OPEN pending the first live call.** Dispatch metadata is a separate item (1.d), not one of the four. The W8a probe must prove items 1 to 3 with the SDK's own test harness. |
| Seeded context accepted by Gemini Live? | Plugin sends history: confirmed by source. Provider acceptance: OPEN pending the first live call (`gemini-3.8-live`). |
| Plan-changing findings | (1) A second `AgentSession` is non-primary, so job shutdown will not close it unless the supervisor registers its own shutdown callback. (2) `gemini-3.8-live` is labelled "previous-generation" by Google and its connection limit is not stated; Google documents about 10 minutes for earlier models, and `voice.py` sets no compression, so a 15-minute production call crosses both limits. (3) The Helpdesk bell rewrite is avoided by leaving `document_type`/`document_name` empty and using the built-in `Alert` notification type, which Frappe already excludes from e-mail; the Helpdesk SPA bell is a separate surface (see 6.c). (4) Cost: the US$0.023/min figure is an audio-only estimate, not a bound, because Live models reprocess and bill prior context on each turn. The owner's 2026-12-18 ruling sets a US$7.50 hard cap, stop-and-report at US$6.50, and 300 Gemini-active minutes. The hard-cap verdict is OPEN until a defensible per-call upper bound is measured on the first counted call (see section 7). |

## 1. livekit-agents 1.8.12 (B-prime items)

### 1.a Second `AgentSession` after `aclose()` of the first, same job: confirmed by source; offline same-job restart/rebind probe pending in W8a

Evidence:
- `voice/agent_session.py:950-951`: `start()` returns immediately only `if self._started`. `_aclose_impl` sets `self._started = False` (`:1365`, and again in `finally` at `:1382`) and nulls `_room_io` (`:1379`). A fresh `AgentSession` instance is not blocked by the closed one.
- `voice/agent_session.py:969-985`: the job context keeps `_primary_agent_session`. It is set only when `None` or `self`, and is never cleared on close (the only writes are `job.py:251` init and `agent_session.py:970`). The second session is therefore **non-primary** (`is_primary = False`). It raises only if recording is enabled and `record=` was passed explicitly (`:975`). The repo's `RECORD_POLICY` (`session_policy.py:27-33`) has audio, traces, logs and transcript all `False`, so `recording_enabled` (`types.py:83-84`) is false and nothing raises.
- Non-primary means no `SessionHost` (`:992`, `hosting = is_primary and ...`); the repo already passes `session_host=False`.

Consequences:
- **Shutdown gap (important).** `ipc/job_proc_lazy_main.py:489-490` closes only `_job_ctx._primary_agent_session`, which is the first session and is already closed; `_aclose_impl` returns at once when not started (`agent_session.py:1346-1347`). The SDK therefore never closes a second session at job end. The supervisor registers one shutdown callback (`ctx.add_shutdown_callback`, `job.py:644`) that runs this ordered cleanup path:
  1. close the active session, which may be non-primary;
  2. aggregate `CallUsage` across all sessions, not only the first (the existing usage line in the shutdown callback at `agent.py:619-640` must read the live session);
  3. close the shared clients.

  The pinned SDK disconnects the room before it runs shutdown callbacks, and separate callbacks run concurrently. Separate callbacks could therefore race ACC's usage and cleanup callback, so all three steps stay in this single callback. The offline probe W8a must run asserts this order.
- `ctx.make_session_report` and `_on_session_end` (`job.py:354,461`) look at the primary session only. The repo does not use them (recording is off); keep it that way.
- Every per-session object the repo builds around the session (`CallUsage`, the `closing` watch, `ConversationHold`, caller-channel `guard_notify`) must be rebuilt per session. RPC handlers registered on `ctx.room.local_participant` persist across sessions and must be re-pointed rather than registered twice in W8a.
- `agent.py:610-612` calls `ctx.shutdown` on a voice-provider error. Under B-prime a provider error in the second session must route into the supervisor's recovery-failed path instead.

### 1.b Job stays connected to the room with no `AgentSession` and without `ctx.shutdown`: confirmed by source; offline same-job restart/rebind probe pending in W8a

Evidence:
- The job ends only through `_shutdown_fut` (awaited at `ipc/job_proc_lazy_main.py:450`), which is set by: room `disconnected` (`:315-319`), `ctx.shutdown` (`:335-339`), a parent shutdown message (`:272-274`), or an entrypoint crash (`:411-440`). An entrypoint that returns only logs a warning if neither `connect` nor `shutdown` was called (`:438-446`). Here `ctx.connect()` is called (`agent.py:661`), so there is no warning and no shutdown.
- Closing a session does not touch the room connection: `RoomIO.aclose` (`voice/room_io/room_io.py:217-266`) only unregisters its own handlers and closes its streams. `delete_room_on_close` defaults to `False` (`room_io/types.py:131`).
- After close the `lk.agent.state` attribute on the agent participant is **left at its last value**: `RoomIO` detaches its state listener (`room_io.py:222`) and the session resets only its private `_agent_state` (`agent_session.py:1385`). The supervisor must publish its own phase attribute (for example `acc.agent.phase`) and the client must not treat a stale `lk.agent.state=speaking` as live audio.
- Today's handoff path ends the job: `agent.py:700` passes `leave=lambda: ctx.shutdown(...)`. B-prime removes that call; the supervisor ends the job (`delete_room` or `ctx.shutdown`) at the real end of the call.
- Caution: an entrypoint that returns is permitted, but background tasks must be anchored. Safest is for the entrypoint to `await` the supervisor's done future, so an unhandled exception fails the job closed (`:411-440`).

### 1.c `RoomIO` / room input bound to a specific participant identity for the new session: confirmed by source; offline same-job restart/rebind probe pending in W8a

Evidence:
- Pre-binding at start: `RoomOptions.participant_identity` (`voice/room_io/types.py:125`; deprecated input options at `:260`), consumed in `RoomIO.__init__` (`room_io.py:63-69`). Candidates are filtered by it in `_on_participant_connected` (`:435-454`, identity check at `:439-441`).
- Re-binding at runtime: `RoomIO.set_participant(identity)` (`room_io.py:312-347`); the repo's `bind_input_to_caller` (`session_policy.py:93-108`) already uses it. `unset_participant` is at `:349`.
- `close_on_disconnect` defaults to `True` and closes the session when the linked participant leaves for `CLIENT_INITIATED`, `ROOM_DELETED` or `USER_REJECTED` (`room_io/types.py:17-21,128`; `room_io.py:457-486`). For the second session set `close_on_disconnect=False` and let the supervisor own caller-leave handling and the 20 s guest grace.
- Staff are never the model's input when the session starts with `participant_identity=<mint-time guest identity>` and the default `participant_kinds`.

Consequence: the mint-time identity replaces `pin_caller` (`agent.py:557`) exactly as SYNTHESIS section 3 states; no SDK change is needed.

### 1.d `ctx.job.metadata` carries dispatch metadata: CONFIRMED (proto and docs); runtime read STILL UNVERIFIED

Evidence:
- `JobContext.job` returns the `agent.Job` proto (`job.py:517-519`). `Job.metadata: str` exists in `livekit-protocol 1.1.32` (`livekit/protocol/agent.pyi:54,83`). `CreateAgentDispatchRequest.metadata` and `RoomAgentDispatch.metadata` exist (`agent_dispatch.pyi:30,55`); `livekit-api 1.2.3` `agent_dispatch_service.py:39` is `create_dispatch`.
- Doc (https://docs.livekit.io/agents/server/agent-dispatch/, retrieved 2026-12-18): metadata "limited to 512 KiB"; explicit dispatch metadata is "available in the `JobContext`". Token-borne dispatch (`roomConfig.agents`) applies only when the room is first created: "If the room already exists, the token's dispatch configuration is ignored."
- Distinct from `JobAcceptArguments.metadata` (`job.py:148`), which is the agent participant's own metadata. The repo reads neither today.

Consequence: pass only an opaque context reference in dispatch metadata (Q18). `ctx.job.metadata` is an opaque string: `json.loads` gives no integrity or authorization, so the server must resolve the context reference and validate it against the admitted room and call before use (LiveKit agent dispatch API: https://docs.livekit.io/reference/agents/agent-dispatch-service-api/). Do not rely on token-embedded dispatch for a second dispatch into an existing room (Option B or any re-dispatch must call `create_dispatch`). B-prime needs no second dispatch.

### 1.e `lk.agent.state` attribute: CONFIRMED (source)

- Name: `ATTRIBUTE_AGENT_STATE = "lk.agent.state"` (`types.py:31`). Set on the agent's local participant by `RoomIO._on_agent_state_changed` (`room_io.py:502-509`), only while the room is connected.
- Values: `AgentState = Literal["initializing", "idle", "listening", "thinking", "speaking"]` (`voice/events.py:328`).
- Not written after the session closes (see 1.b). Client rule: use it only while an `acc.*` phase says the AI session is live.

### Decision: B-prime or B

**B-prime (resident supervisor) is feasible; adopt it, with Option B as the fallback.** Reasons:
1. The four SYNTHESIS section 3 items are confirmed by source, with live or offline proof still pending: second `AgentSession` (1.a), job stays with no session (1.b), `RoomIO` re-bind to a pinned identity (1.c; offline probe pending in W8a), and seeded context (2.c; provider acceptance OPEN until the first live call).
2. It is the only design where something server-side outlives the AI session to enforce grace, hold limits, maximum duration and the final call log.
3. Fallback trigger: a W8a CI probe fails (second session start under `livekit/agents/testing.py`), or Gemini rejects seeded history on the first counted live call (round-1 AH-01). Under B the long-lived worker HTTP process owns the timers.
4. Residual risks to carry into W8a: shutdown callback for the second session and its ordered cleanup path (1.a), stale `lk.agent.state` (1.b), per-session objects rebuilt (1.a), `close_on_disconnect` interplay (1.c), and the `ctx.shutdown` calls at `agent.py:612,700` rerouted.

## 2. Gemini Live via livekit-plugins-google 1.8.12, model `gemini-3.8-live`

Model status (official, retrieved 2026-12-18, https://aistudio.google.com/docs/models): `gemini-3.8-live`, status "Stable", description "Previous-generation Live API model for low-latency voice agent experiences. We recommend updating to Gemini Live 1." The plugin lists it in `KNOWN_GEMINI_API_MODELS` (`realtime/realtime_api.py:79-85`); `gemini-live-1` is not in that list.

### 2.a Session and connection lifetime limits: STILL UNVERIFIED for `gemini-3.8-live` specifically

- Google's session-management page (https://aistudio.google.com/docs/live-api/session-management, retrieved 2026-12-18): `gemini-live-1` and `gemini-4-live` WebSocket "around 60 minutes", GoAway "around 57 minutes"; "Earlier conversational Live models have a connection limit of around 10 minutes." Without compression, audio-only sessions "15 minutes", audio+video "2 minutes"; compression can extend this to "an unlimited amount of time". **`gemini-3.8-live` is not named on that page.** As an earlier-generation model, assume the 10-minute connection and 15-minute audio-only limits. Firebase AI Logic (https://firebase.google.com/docs/ai-logic/live-api/sessions) states the 10-minute connection and the 15/2-minute session limits and applies the context-window limit to "All Live API models".
- Plugin behaviour: on `go_away` it only sets `_session_should_close` and logs a warning with the comment "this isn't a seamless reconnection just yet" (`realtime_api.py:1444-1445,1872-1877`); `_main_task` then reconnects (`:1056-1110`).
- This repo (`agent/src/receptionist/voice.py:63-82`) passes **no** `context_window_compression`, though the plugin supports it (`realtime_api.py:200,1522`).

Consequence: the 6 to 10 minute scenario caps and the 15-minute production maximum sit on or past the documented 10-minute connection and 15-minute audio-only limits. Before round 1: enable sliding-window compression and rely on resumption (2.b). There is no separate canary. Connection-longevity evidence comes only from the planned scenarios within their existing 6 to 10 minute caps, and the ledger counts each reconnect as part of the same call. Behaviour beyond 10 minutes stays UNVERIFIED under this protocol, because no scenario is capped above 10 minutes of Gemini-active time, and any longer test needs separate owner approval. B-prime splits Gemini time at the staff segment but does not remove the need.

### 2.b Session resumption: CONFIRMED (source); window per provider doc

- The plugin always sends `SessionResumptionConfig(handle=...)` in the connect config (`realtime_api.py:1511-1513`), stores each `session_resumption_update` handle when `resumable` (`:1420-1426`), clears it only when a fresh session is needed (`:1056-1061`), and on reconnect with a handle re-sends current instructions and tools and syncs only newer chat context (`:1074-1115`). A starting handle can be supplied (`:586-589`).
- Validity: Google says handles are "valid for 2 hours after the last session's termination" (`gemini-4-live` and earlier); Firebase gives 2 hours for the Gemini Developer API.
- Consequence for B-prime: do not reuse a handle across the AI/staff boundary. A resumed session would restore pre-transfer model state, including verification context, rather than the server-read state plus redacted summary the Council requires. Seed a fresh session (2.c).

### 2.c Seeding a new session with prior context or instructions: plugin sends history confirmed by source; provider acceptance OPEN pending the first live call

- Instructions: `Agent(instructions=...)` becomes `system_instruction` in the connect config (`realtime_api.py:1496-1498`). The plugin drops `system`/`developer` roles from chat history and says to use instructions instead (`update_chat_ctx` `:726-740`, initial context `:1111-1127`). Put the fenced redacted summary in the instructions or as a `user`-role first turn, not as a `system` chat message.
- Prior turns: on a fresh connect the plugin sends the chat context as client content (`send_client_content`, `realtime_api.py:1176-1182`) after `to_provider_format` with `inject_dummy_user_message=False` (`:1150-1160`). For Gemini API models other than 2.5 it enables `history_config.initial_history_in_client_content` and replays tool history (`:582-585`, `:1473-1477`). Google's session page notes `send_client_content` with `turn_complete=False` "appends background context without changing the preamble or starting a turn".
- Mid-session `send_context_update` is Vertex-only for `3.8` in this plugin (`_supports_context_update`, `:110-111`); this repo uses `vertexai=False` (`voice.py:68`). A change needs a new session, which B-prime does anyway.
- Consequence: build the seed as a LiveKit `ChatContext` with only the roles `user` and `assistant` (last N turns), because the Google formatter maps `assistant` to `model`, plus the fenced summary in the instructions. Verify on the first counted call (round-1 AH-01). There are no separate canaries; that call is one of the 34 dispatches.

## 3. LiveKit access tokens (livekit-api 1.2.3, Python)

CONFIRMED from `livekit/api/access_token.py` and the official token doc (https://docs.livekit.io/frontends/authentication/tokens/, retrieved 2026-12-18), except where marked.

- Attributes in the token: `Claims.attributes: Optional[dict[str,str]]` (`access_token.py:162`), set with `AccessToken.with_attributes({...})` (`:254-256`). Doc: token field `attributes` = "Participant attributes (key/value pairs of strings)". So `{"acc.role": "guest"}` is set server-side at join. Metadata: `with_metadata` (`:250`).
- Grant names (Python field, JWT camelCase; `VideoGrants` `:32-75`): `can_publish` (default true), `can_subscribe` (true), `can_publish_data` (`:49`; doc default "Value of `canPublish`"), `can_publish_sources: Optional[List[str]]` (`:54`; doc: "Requires `canPublish` to be true. When set, only listed sources can be published. (camera, microphone, screen_share, screen_share_audio)"), `can_update_own_metadata: Optional[bool]` (`:57`; doc default `false`), `hidden` (`:63`), `agent` (`:69`), `can_manage_agent_session` (`:72`). The serializer drops `None` and empty values (`:167-174`).
- Microphone-only guest: `can_publish=True, can_publish_sources=["microphone"], can_publish_data=False`, which is what `handoff.py:205-214` already mints for staff.
- **Attribute trust (action):** LiveKit documents that a participant needs `canUpdateOwnMetadata` to call `setAttributes`, and that if attributes define permissions the participant "must not have canUpdateOwnMetadata or roomAdmin". The API-keys reference describes unset as allowed, which conflicts with the token doc's `false` default (https://docs.livekit.io/transport/data/state/participant-attributes/ and the API reference, via search summary). `handoff.py:205-214` leaves it unset. **Set `can_update_own_metadata=False` explicitly for guest and staff tokens**, and keep authorisation on the server side.
- Room configuration and dispatch in the token: `AccessToken.with_room_config(RoomConfiguration(agents=[RoomAgentDispatch(agent_name=..., metadata=...)]))` (`access_token.py:266-268`, serialised as `roomConfig` at `:175-176`). Doc: applied "only when the room is first created".
- STILL UNVERIFIED: whether the guest's room RPC (caller channel, code entry) works with `can_publish_data=False`. Staff already mint with `False`; confirm the guest requirement against a LiveKit server in the W3 test before fixing the guest grant set. If RPC needs data publish, the guest needs `can_publish_data=True` and the data surface must be limited another way.

## 4. livekit-client (JS) pin

**Chosen: `livekit-client@2.26.2`**, published 2026-12-02T08:29:22Z (16 days before 2026-12-18, registry `time` field). Rejected: 2.26.3 (2026-12-08, only 10 days old) and 2.26.0/2.26.1 (superseded within two days). Fallback if the owner wants more soak: `2.24.1` (2026-11-14, 34 days old, already used by the demo pages `agent/demo/caller.html:78`).

- Tarball: `https://registry.npmjs.org/livekit-client/-/livekit-client-2.26.2.tgz`
- `dist.integrity`: `sha512-SfY8Z/chzonpng1fyRxrzBOwJXeOMf2eDdlaTvKa8Bm8E35c8hPEzDCRT2YiUqQr1lWXPFiW3nWTlhrWWB2TjQ==` (recomputed from the downloaded tarball: matches)
- `dist.shasum` (SHA-1): `4313770cb0995ae8f77f783cd24380ec174e0ab9` (recomputed: matches)
- License: Apache-2.0 (package `LICENSE` SHA-256 `09e8a9bcec8067104652c168685ab0931e7868f9c8284b66f5ae6edae5f1130b`); vendoring needs the licence text and a REUSE entry. The registry publishes an SLSA provenance attestation for this version.
- SHA-256 of files inside the tarball (extracted from the registry tarball, `sha256sum`):
  - `package/dist/livekit-client.umd.js` (647,526 bytes): `98f28b9999472f45fb933b1ee566fefb6abed399f8154345642fce8de4aa2494`
  - `package/dist/livekit-client.esm.mjs` (1,543,869 bytes): `c4b7c368fd22a78658b8682b56e0c3c9d363aaa009191418a826c976f2ca6574`
  - not to be vendored: `livekit-client.umd.js.map` `b09c583706f8ea675ea7ac6884b3089291415ac644f469876abccad594c0e973`
- Both bundles are self-contained: the ESM file has no `import` statements; the UMD exposes the global `LivekitClient`.
- `createAudioAnalyser`: CONFIRMED. Exported (`dist/src/exports.d.ts:33,61`); signature at `dist/src/room/utils.d.ts:234`: `createAudioAnalyser(track: LocalAudioTrack | RemoteAudioTrack, options?: AudioAnalyserOptions): { calculateVolume: () => number; analyser: AnalyserNode; cleanup: () => Promise<void> }`. Present in both bundles.
- `RoomEvent` names, all nine CONFIRMED in `dist/src/room/events.d.ts`:

| Plan name | Enum member and string value | Line |
| --- | --- | --- |
| ParticipantConnected | `participantConnected` | 68 |
| ParticipantDisconnected | `participantDisconnected` | 75 |
| ActiveSpeakersChanged | `activeSpeakersChanged` | 156 |
| RoomMetadataChanged | `roomMetadataChanged` | 195 |
| Reconnecting | `reconnecting` | 19 |
| Reconnected | `reconnected` | 29 |
| Disconnected | `disconnected` | 41 |
| AudioPlaybackStatusChanged | `audioPlaybackChanged` (value differs from the member name) | 261 |
| ParticipantAttributesChanged | `participantAttributesChanged` | 180 |

Consequence: vendor the two files verbatim with a pinned-hash check in CI; use `RoomEvent.AudioPlaybackStatusChanged`, never the string `audioPlaybackStatusChanged`. Re-run the hash step when the files are actually vendored.

## 5. Tailscale Serve

Sources: https://tailscale.com/kb/1312/serve (identity headers), https://tailscale.com/kb/1242/tailscale-serve (CLI), https://tailscale.com/kb/1080/cli, and the CLI source `cmd/tailscale/cli/serve_v2.go` on upstream `main` (all retrieved 2026-12-18; not the version installed on the Hub).

- Identity headers (CONFIRMED, doc): `Tailscale-User-Login` (login name), `Tailscale-User-Name` (display name), `Tailscale-User-Profile-Pic` (picture URL, if the identity provider supplies one). Sent for Serve traffic from the tailnet; "Funnel traffic, which is publicly available, does not include identity headers"; "not populated for traffic originating from tagged devices", including users who accepted a device share. Serve removes these headers if found on an incoming request "to avoid header spoofing"; the doc recommends the backend listen on localhost only. `Tailscale-Headers-Info` is not documented on that page (STILL UNVERIFIED). A Serve-forwarded real client address header (the Council's trusted `real_ip`) is also not documented there (STILL UNVERIFIED); the W1 check script must capture the forwarded headers with a local echo and record the result.
- Consequence: never authorise on these headers (tagged devices and shared users carry none); strip them at the worker boundary and do not log them, as the Council ruling says.
- HTTPS listener on a non-443 port without touching 443 (CONFIRMED in upstream source; STILL UNVERIFIED on the installed version): `--https` is `fs.UintVar(&e.https, "https", 0, "Expose an HTTPS server at the specified port (default mode)")`; the only port check is `v > math.MaxUint16`; the default with no flag is HTTPS 443. The 443/8443/10000 restriction applies to Funnel (`verifyFunnelEnabled`), not to plain Serve. Form: `tailscale serve --bg --https=<port> [--set-path=<path>] <target>`. The doc states "The same port number cannot be used for Serve ... and Funnel", which is no issue here (no Funnel).
- Remove only one handler (CONFIRMED, doc and source): append `off` to the command that created it, "the original flags are required": `tailscale serve --https=<port> [--set-path=<path>] <target> off` (`target` optional). Source: `turnOff := len(args) > 0 && "off" == args[len(args)-1]`, then `unsetServe(... srvType, srvPort, mount ...)` dispatching to `removeWebServe`. **Never `tailscale serve reset`** ("Reset current serve config": it clears everything, including the T3 Code 443 route).
- Snapshot and verify: `tailscale serve status --json` before and after. The doc warns that `status` and `status --json` return different information, so use `--json` for the diff and assert the 443 entry is unchanged.
- Consequence for W1: the runbook records the installed `tailscale version`, adds the `--https=<port>` handler, verifies the 443 JSON entry is byte-identical, and rolls back only with the exact `off` command. Serving a file or directory needs root; forwarding a port does not (doc), so the owner-run step can forward to a loopback port.

## 6. Helpdesk `v16.3.0`: bell link and notification without e-mail

### 6.a Does `helpdesk/extends/notification_log.py` rewrite the link? CONFIRMED

`helpdesk/extends/notification_log.py` at `937f42f4`, lines 4 to 6:
```
def before_insert(doc, method=None):
    if doc.document_type == "HD Ticket" and doc.document_name:
        doc.link = frappe.utils.get_url("/helpdesk/tickets/" + str(doc.document_name))
```
Registered by `helpdesk/hooks.py:157-159` (`doc_events["Notification Log"]["before_insert"]`). It overwrites `link` only when **both** `document_type == "HD Ticket"` and `document_name` are set. (SYNTHESIS cites `:5-6`: the `if` and the assignment; the `def` is line 4.)

### 6.b Least invasive ACC-owned route to the Desk form

No Helpdesk or Frappe change. Create the Notification Log with:
- `type = "Alert"`, `for_user`, `from_user`, `subject`/`title`, optional `email_content`/`description`;
- `link = "/app/hd-ticket/<name>"` (relative path: no host in the record or the repo);
- `document_type` and `document_name` left **empty**; reference the ticket through `source_doctype = "HD Ticket"` and `source_name = <name>` (both fields exist, `notification_log.py:34-35`), so Helpdesk's hook never matches.

Desk uses the link as is: `get_item_link` returns `notification_doc.link` when set (`frappe/public/js/frappe/ui/notifications/notifications.js:424-426`); only without a link does it build a form route from `document_type`/`document_name` (`:428-443`). Contingency only (not primary, because the bell would briefly carry the wrong link): an ACC-owned `doc_events["Notification Log"]["after_insert"]` that restores the link with `frappe.db.set_value(..., update_modified=False)`.

Acceptance test on the pinned version: insert through the ACC helper, read back `link`, assert `/app/hd-ticket/<name>`; then a Playwright bell click opens the Desk form (the SYNTHESIS acceptance gate).

### 6.c Insert a Notification Log without sending e-mail

`NotificationLog.after_insert` (`frappe/desk/doctype/notification_log/notification_log.py:60-69`) publishes the realtime event, marks the user unseen, and calls `send_notification_email` only if `is_email_notifications_enabled_for_type(for_user, type)` and an outgoing account exists. That function returns `False` early when the type is in `get_skip_email_types()` (`notification_settings.py:83-85`), which reads the hook `notification_skip_email_types` (`notification_log.py:95-97`). **Frappe's own `hooks.py:104` sets `notification_skip_email_types = ["Alert"]`** (and `notification_self_notify_types = ["Alert"]` at `:109`). So `type="Alert"` never e-mails, whatever the per-user preference, which meets the Council's "must not depend on a per-user preference". `Alert` is a built-in Notification Type that cannot be deleted (`notification_type.py:14-21,40`).
- Use a synchronous `frappe.get_doc({...}).insert(ignore_permissions=True)` from the ACC method (one per eligible recipient) rather than `enqueue_create_notification` (`notification_log.py:133-163`), which defers to a background job and silently skips users with notifications disabled (`_get_user_ids`, `:194-198`). Decide in W7 whether skipping disabled users is wanted and check `is_notifications_enabled` explicitly.
- Keep the planned Email Queue backstop test: it guards against a later Frappe change that removes the skip.
- Helpdesk SPA bell (`/helpdesk`): it has its own click handler. It ignores `link` and needs both ticket reference fields (`document_type` and `document_name`), which this design leaves empty. So clicking the alert in the SPA bell cannot open the Desk form. The O-5 acceptance gate uses the Desk bell. The SPA bell's behaviour is to be verified in the W7 Playwright pass and recorded there; this spike did not verify it.

## 7. Pricing and cost model

Full quotations and arithmetic are in `PRICING-2026-12-18.md`. Owner ruling of 2026-12-18, newer than the pricing capture: the live-call budget is a US$7.50 hard cap, stop-and-report at US$6.50, and 300 Gemini-active minutes. This replaces US$6 and 260. Protocol: 32 protocol calls, plus up to 2 pre-authorised re-runs only for infrastructure or harness failures, so 34 is the absolute maximum. There are no separate canary calls; round-1 AH-01 is the counted canary.

| Quantity | Value |
| --- | --- |
| Paid rate, audio in | US$0.005 per min (Google, retrieved 2026-12-18) |
| Paid rate, audio out | US$0.018 per min |
| Audio-only estimate, model speaks the whole time | US$0.023 per min (estimate, not a bound) |
| 300 min at the audio-only estimate | US$6.90 |
| Minutes at which the US$6.50 stop-and-report line is reached at US$0.023 | 282.6 |
| Minutes at which the US$7.50 hard cap is reached at US$0.023 | 326.1 |
| Expected, AI speaking 40 to 60 percent (audio-only) | US$3.66 to US$4.74 for 300 min |
| Ceiling of 34 calls at 10 min each | 340 min, above 300, so the 300-minute cap binds |
| Prior-context re-billing per Live turn | not in the audio-only figure; unmeasured |

Does the cap hold? **OPEN.** The US$0.023 figure is an audio-only estimate. Live models reprocess and bill prior context on each turn (https://aistudio.google.com/docs/live-api/best-practices#pricing-billing; pricing: https://aistudio.google.com/docs/pricing#gemini-3.8-live). The ledger reservation must therefore account for cumulative token usage plus the other shared-ledger costs: Wren chat, pre-rendered-line TTS, and any fallback TTS. Reserve before each turn, reconcile to measured usage, and keep stop-and-report at US$6.50. The hard-cap verdict stays OPEN until a defensible per-call upper bound is measured on the first counted call (round-1 AH-01).

`gemini-3.8-live` is "previous-generation"; the recommended successor `gemini-live-1` has the same paid per-minute figures, so a model change would not move the audio-only cost. Whether a model change would alter prior-context billing is not stated on the pricing page: STILL UNVERIFIED.

LiveKit Cloud Build: 5 concurrent agent sessions, 100 participants, hard caps with no overage ("After you exceed it, new requests fail rather than incurring overage charges"). Agent-session minutes are defined as time for "an agent deployed to LiveKit Cloud"; whether a self-hosted worker's time is metered is STILL UNVERIFIED, but even if it is counted, 300 call minutes plus up to 34 short sessions (10 s minimum each) stay well under 1,000. Participant minutes: about 3 participants x 300 min = 900, under 5,000.

## Open items

1. W8a first test: a second-session probe under the SDK testing harness, which also asserts the ordered cleanup path in 1.a (close the active session, aggregate usage across all sessions, then close the shared clients); failure means Option B.
2. Gemini: enable context-window compression; no separate canary: behaviour beyond 10 minutes stays unverified under this protocol, and any longer test needs owner approval. Or decide with the owner to move to `gemini-live-1` (needs a plugin allow-list check, since it is not in `KNOWN_GEMINI_API_MODELS`).
3. Guest RPC versus `can_publish_data=False`: verify in W3.
4. Set `can_update_own_metadata=False` explicitly in all minted tokens.
5. Tailscale: confirm the installed version supports the non-443 HTTPS listener and capture forwarded headers.
