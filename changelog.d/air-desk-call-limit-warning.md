## Unreleased: the Desk warns staff before the call limit

- The Desk call panel shows "This call will end soon. Offer the caller a callback." when two minutes or less are left before the call's own limit. It reads `max_call_in_ms` from the room metadata clock, which the worker already sends. No limit changes, and nothing changes on the worker.
- The warning comes once per Join, from the admission on. Staff who join with less than two minutes left see it at once. A re-render, a hold or a metadata update does not repeat it. It stays readable until the staff member is out of the call. A missing or null limit shows nothing.
- The panel no longer takes the metadata of the last call for a new one when both use the same epoch number. This also applied to the hold timer and the shown call state.
