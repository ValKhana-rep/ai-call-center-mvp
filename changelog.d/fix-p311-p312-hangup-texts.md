## Unreleased: Desk says when a Hang up was not confirmed, also after a refusal or a lost connection (P-311, P-312)

- When the server or the worker refuses a Hang up, or the connection drops while a Hang up is pending, the Desk panel now
  shows the same text as after a Hang up with no answer: the hang-up was not confirmed, the caller may still be connected,
  and the AI receptionist takes the caller back. Before, it said only "You left the call." (`desk_call_panel.js`).
- "You left the call." alone stays for a Hang up that was accepted, and when the last known room state is "ended".
- Text only: what is sent to the server, and when staff leave the room, has not changed.
