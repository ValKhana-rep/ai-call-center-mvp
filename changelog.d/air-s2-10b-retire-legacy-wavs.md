## Unreleased: retire the legacy voice harness scenarios and WAV set (S2-10b)

### Removed

- Deleted the Windows speech clip set, its generator and manifest, the call-2 run params, `SCENARIOS-4-8.md` and the legacy scenarios `call1` to `call8` (including `call7b`) from the voice harness (S2-10b). The AH clips are rendered into an evidence folder outside the repository (`wavs/gen_wavs.mjs`).
- Removed the legacy caller route and its token mint path, the static server module, the legacy call-state parser and the legacy scenario loader branch from the voice harness. Only `ui: wren` scenarios load (S2-10b).
