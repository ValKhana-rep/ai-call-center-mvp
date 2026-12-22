# Dining request ticket

Status: **not driven yet**.

## What it is

A dining request is a Helpdesk ticket (`HD Ticket`) created by `ticket.create_ticket` with a dining
request block. The tool is in `apps/ai_call_center/ai_call_center/api/ticket.py`. The full `ah-check`
expects a dining ticket as part of the AH-04 records.

## Gotcha: the lane doesn't drive this yet

The lane in `agent/lane/test_ah04_lane.py` does not create, read or assert a dining request ticket.
Its checks are limited to the spa booking records listed in `spa-booking.md`. A green lane run says
nothing about dining.

The ticket comes in a later lane PR, together with the full `ah-check`. Until then, do not cite a lane
PASS as dining evidence.
