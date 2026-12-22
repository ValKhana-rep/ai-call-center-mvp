## Unreleased: ci: lint the Frappe app with its own ruff config (P-103)

- CI `root-checks` (Lint step) now also runs `ruff check --config apps/ai_call_center/pyproject.toml apps/ai_call_center`, so the Frappe app's Python is linted; the root config excludes `apps/`. Lint only: no format or mypy for `apps/`.
- The 14 existing issues are fixed: 11 safe ruff fixes (import order, unused `noqa`, a needless `encode` argument) and three by hand in tests: a `%` format becomes an f-string (`test_s1_8_transcripts.py`), and `zip(x, x[1:])` becomes `itertools.pairwise(x)` (`test_s3_11_staff_loop.py`; same pairs, no `strict=` needed).
- The same step belongs in Main's pre-PR script; that change is made on Main, not in this repository.
