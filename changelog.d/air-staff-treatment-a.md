## Unreleased: staff pick the treatment on an Appointment

- A "Treatment" field on the Desk Appointment form (catalogue names, or "Other (30 minutes)"). The form requires it on a new booking; quick entry is off for Appointment so the rule cannot be skipped. Blank behaves as before and existing rows are not backfilled.
- The treatment's length now holds capacity for staff bookings. A longer treatment is capacity-checked again; a treatment running past closing time warns and saves.
- Staff cannot set it on an AI booking (403 and an audit row). The AI never reschedules a booking staff made; it can still cancel one.
- The calendar Event of a staff booking with a treatment ends at start plus the treatment's length: on creation, on a move and on a treatment change. This builds on the Event end fix for AI bookings (#163). Clearing the treatment removes the end. Bookings with no treatment behave as natively. A new Event made after the link was cleared also gets the end, for AI bookings too.
