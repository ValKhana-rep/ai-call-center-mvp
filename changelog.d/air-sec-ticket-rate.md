### Security

- Portal ticket creation is rate limited per user: a Website User may create at most 10 HD Tickets per hour (site config `ai_call_center_ticket_rate_limit`). The count sits on the HD Ticket `before_insert` event, so every HTTP path is covered; staff, AI principals and background inserts are not limited. The (N+1)th insert returns 429.
