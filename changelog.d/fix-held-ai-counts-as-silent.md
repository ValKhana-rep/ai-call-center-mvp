## Unreleased: staff who join a call get the floor

- A transfer to a staff member no longer ends the call about 2 seconds after they join. While the
  caller waits, the AI is silent but its audio track stays in the room, so that it can speak again
  when nobody answers. The check before the staff microphone is switched on took that track for a
  voice, and the call ended as `floor_unverifiable`. It now sees that a held AI is silent.
- The staff microphone still stays off while anything of the AI could be heard: a rest of its
  speech, another audio track, a session being started, or a state that cannot be read. Just before
  the microphone is switched on the check is made once more.
