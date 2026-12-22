## Unreleased: ERPNext 16.64.0 (Desk appointment save fix)

- Tests: `tests/test_erpnext_appointment_desk_save.py` saves an Appointment that has a calendar event through the Desk `savedocs` route (a plain field edit and a staff move to a free time). On ERPNext 16.63.0 both fail with `AttributeError` for `_assign`; upstream commit 46313d13 ("read appointment assignees from the database on save", in v16.64.0) fixes it.
- Pin: ERPNext v16.63.0 -> v16.64.0 (`d22758970c61af330a666f1e2720eb8ed78750c4`) in [deploy/pins.json](../deploy/pins.json) and `deploy/compose/.env.example`; current-pin mentions in docs updated. v16.64.0 also refuses a hand-set `Appointment.calendar_event` and adds one patch (`delete_orphan_mint_rule_link_fields`). No deployment.
