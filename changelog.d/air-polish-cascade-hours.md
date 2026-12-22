## Unreleased: The Cascade accepts requests at its closing time

- Fix (P-58). `ticket.create_ticket` dining requests for The Cascade now accept a time equal to the published closing time (22:30). The bound was exclusive, so 22:30 was refused with `outside_outlet_hours` while the guest prompt says "to 10:30 pm". A 22:31 request is still refused. Test: `test_cascade_accepts_its_closing_minute_and_refuses_the_next` in `apps/ai_call_center/ai_call_center/tests/test_s3_1_service_catalogue.py`.
- Reuse. `REUSE.toml` adds `changelog.d/**` to the first annotation path list, so new changelog entries are covered by the licence map.
