## Unreleased: Portal ticket creation rate limit

- A Website User may create at most 10 HD Tickets per hour (site config `ai_call_center_ticket_rate_limit`). The count sits on the HD Ticket `before_insert` event, so every HTTP insert path is covered; the (N+1)th insert returns 429.
- Staff (System User), AI service role holders, and background or inbound-mail inserts are not limited.
