## Unreleased: retire the legacy voice harness scenarios and WAV set (S2-10b)

- Deleted the Windows speech clips and their manifest entries, their generator, the call-2 run params, `SCENARIOS-4-8.md` and the legacy scenarios `call1` to `call8` (including `call7b`) from the voice harness. `wavs/manifest.json` stays with no entries; AH clip resolution is unchanged.
- Removed the legacy caller route and its token mint path, the static server module, the legacy call-state parser and the legacy scenario loader branch from the voice harness. Only `ui: wren` scenarios load.
- `ordering-dry-run.mjs` now requires a scenario argument.
- The S1-5 context-used step (`expect_context_used`) can no longer be written in a scenario: only the retired legacy loader and step loop accepted it, and no AH scenario used it. Its loader test is removed; `validateContextStep` and the context watcher tests stay. The log-tail order test now checks the AH reservation, the only one left.
