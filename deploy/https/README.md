# HTTPS for the staff screen-share context (template, Gate B prep)

These files are a **template**. Nothing here is executed by CI, by the Hub, or by any script in the
repository. The owner decided screen share with **no public access** (2026-12-08). See
[docs/16](../../docs/16_STAFF_DESK_AND_SECURE_CONTEXT.md) for the reasoning and the open questions.

- `tailscale-serve.example.sh`: exposes the Desk site and the staff join page to the tailnet over HTTPS
  with `tailscale serve`. It never enables Funnel. Verify the `tailscale` syntax for the installed
  version before use.

Checklist before any operator runs it:

1. Owner approval for the Hub or workstation change (Gate A sign-off first).
2. `HANDOFF_STAFF_ORIGIN` in the worker environment equals the exact `https://<host>:8443` origin.
3. `HANDOFF_ENDPOINT_HOST` stays a loopback address; the worker is not bound to a public interface.
4. `tailscale funnel status` shows no public entry.
5. A real browser on the staff device confirms microphone access on the https origin (see the open
   questions in docs/16 about the loopback endpoint from an https page).
