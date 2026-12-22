## Unreleased: retire the legacy caller and staff join pages (S2-10)

- Retired the legacy caller page (`agent/demo/caller.html`, `caller.js`) and the staff join page (`www/ai-call-center/join`, `public/js/staff_join.js`) with their server helpers and tests (S2-10). The voice harness now refuses every run that is not `ui: wren`.
