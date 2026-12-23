# Staff handoff: ask, live, claim, complete

Status: **partly driven**. Test: `agent/lane/test_handoff_lane.py`
(`test_handoff_lane_ask_live_claim_complete_over_the_real_frappe_site`), in the same `acc-lane` job.

## What the lane drives

- The receptionist asks for a person (`tools.escalate`, warm transfer). The ticket and the number of the
  escalation come from the trusted result only.
- The staff principal (`lane.agent@example.test`, a Front Desk member) calls the site as an API user:
  `join_view` shows the call as `preparing`, and a grant is refused with 409 before the escalation is live.
- The worker's real `frappe.call_live_set` handler activates the escalation. `join_view` then shows
  `waiting`, and the staff grant returns a handoff token.
- `handoff.validate` and `handoff.complete` run as the trusted runtime. The HD Ticket must read
  `transferred`.
- Capability: the lane writes a random key into `ACC_LANE_CALL_ACTION_KEY_FILE` (mode 600), the site issues
  a `hold` capability, and the worker's verifier accepts it once and refuses the second use.
- The real clear runs. A late live-on with a new key is answered `escalation_closed`.

## Not driven or still fake

- No audio and no room. The room name is made up, in the `acc-call-<ulid>` form the site accepts.
- The worker's effect handlers are real, but the supervisor is a stub: it reports the metadata as written
  at once and is never ended.
- The staff user is the lane's own test agent. Its calls are plain API calls, not Desk clicks.
- Nothing is printed: each check records an id and a boolean. The pytest failure lists the failed ids.

Required ids: `REQUIRED_CHECKS` in `test_handoff_lane.py`.
