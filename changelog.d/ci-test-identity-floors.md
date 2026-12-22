## Unreleased: test floors check test identities

- The pull-request test floor check now compares test identities (module, class, method), not only per-module counts. A same-module swap, a rename, or a move between modules fails unless the old module has a `Test-removal: <module>: <reason>` trailer.
- Identities come from the same discovery as the test counts, so the two always agree. Inherited methods are counted once, at their definition, and parametrised or `subTest` changes do not change identity.
- The check still runs on `pull_request` only and no workflow file changed.
