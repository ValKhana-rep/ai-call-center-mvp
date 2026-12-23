# Dining request ticket

Status: **not driven yet**.

## What it is

`request_table` sends staff a Helpdesk dining request for later confirmation. It calls
`ticket.create_ticket` with a dining request block, which records a booking-category `HD Ticket`; nothing
is reserved. The ticket API is in `apps/ai_call_center/ai_call_center/api/ticket.py`. The full `ah-check`
expects a dining ticket as part of the AH-04 records.

## Gotcha: the lane doesn't drive this yet

The current lane does not exercise `request_table` or the full `ah-check`. No module in `agent/lane/`
creates, reads or asserts a dining request ticket. The HD Ticket rows the lane touches are the
warm-transfer handoff tickets (`staff-handoff.md`, `recovery-after-escalation.md`, and the guard stop in
`guard-stop-pending-escalation.md`, which also escalates) and the unknown name
`HD-LANE-UNKNOWN`, which the AH-04 checks use to test a refusal. Those are not dining requests. A green
lane run says nothing about dining.

The ticket comes in a later lane PR, together with the full `ah-check`. Until then, do not cite a lane
PASS as dining evidence.
